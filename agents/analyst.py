"""Агент 2 — Аналитик: конвейер из двух узких специалистов.

Обработка одного объявления — два отдельных запроса к LLM:

  Шаг 1. VisionAgent  (модель из секции "vision" в config/models.json)
         Смотрит ТОЛЬКО на фото и возвращает JSON {layout, visual_material, condition}.
         Нет фото или ошибка -> None, конвейер продолжается без отчёта по фото.

  Шаг 2. LogicAgent   (модель из секции "analyst")
         Получает текст объявления, предпочтения пользователя (user_preferences.txt)
         и отчёт Vision Agent, сверяет их и возвращает rating, deal_reason и flags.
         Самого фото Logic Agent не видит.

Математику выгодности (скидка к средней цене, статус) считает код (core/pricing.py).
Результат: data/filtered_listings.json, туда попадают объявления с rating >= min_rating.

Запуск:  python -m agents.analyst
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import sys
from pathlib import Path
from typing import Any

import aiofiles
import aiohttp
from yarl import URL

from core.categories import CATEGORIES, LISTING_FIELDS_FOR_LLM
from core.llm import LLMError, LLMHub, extract_json_object, extract_tag
from core.preferences import filter_for_category
from core.pricing import calculate_discount, categorize_deal, sort_by_discount
from core.settings import load_settings

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
PROMPTS_DIR = PROJECT_ROOT / "prompts"
RAW_LISTINGS_PATH = PROJECT_ROOT / "data" / "raw_listings.json"
FILTERED_LISTINGS_PATH = PROJECT_ROOT / "data" / "filtered_listings.json"
PREFERENCES_PATH = PROJECT_ROOT / "data" / "user_preferences.txt"

# --- Vision Agent -------------------------------------------------------------
VISION_USER_REQUEST = "Проанализируй приложенное фото объекта недвижимости и верни JSON."
VISION_REQUEST_INTERVAL = 1.5  # секунд между стартами запросов к Vision Agent
IMAGE_DOWNLOAD_TIMEOUT = 30.0
IMAGE_DOWNLOAD_ATTEMPTS = 3
MAX_IMAGE_BYTES = 8_000_000
IMAGE_USER_AGENT = "real-estate-bot/0.1 (listing photo fetch)"
VISION_UNKNOWN = "Не определить"
VISION_MATERIALS = ("Кирпич", "Панель", "Монолит", "Дерево")
VISION_CONDITIONS = ("Требует ремонта", "Косметический ремонт", "Хороший ремонт")
VISION_FIELDS = ("layout", "visual_material", "condition")
MAX_LAYOUT_LENGTH = 150
LAYOUT_NOT_RECOGNIZED = "Не удалось распознать планировку по фото"  # показывается в карточке

# --- Logic Agent --------------------------------------------------------------
PREFERENCES_TEMPLATE = """\
# Фильтр: предпочтения пользователя

{preferences}

Оценивай объявление с учетом этих предпочтений. Если оно не подходит под критерии, ставь низкий рейтинг."""

# Группа объявления (поле deal_group в ответе Logic Agent):
#   standard   — обычное объявление;
#   monitoring — идеальное по всем параметрам, кроме года постройки (старше желаемого): не отсеивать;
#   reject     — нарушает «не допускается» из промпта категории: рейтинг 1.
DEAL_GROUPS = ("standard", "monitoring", "reject")
DEFAULT_DEAL_GROUP = "standard"

LOGIC_ATTEMPTS = 2  # повторный запрос только если ответ пустой или не разобрался (reasoning-модели)
MAX_DEAL_REASON_LENGTH = 200


class AnalysisError(LLMError):
    """Ошибка анализа одного объявления: оно пропускается, остальные продолжают обрабатываться."""


class PromptLoader:
    """Читает промпты из prompts/ и кэширует неизменяемые файлы."""

    def __init__(self, prompts_dir: Path = PROMPTS_DIR) -> None:
        self.prompts_dir = prompts_dir
        self._cache: dict[str, str] = {}

    def read(self, relative_path: str) -> str:
        if relative_path not in self._cache:
            path = self.prompts_dir / relative_path
            try:
                self._cache[relative_path] = path.read_text(encoding="utf-8").strip()
            except OSError as e:
                raise AnalysisError(f"cannot read prompt {path}: {e}") from e
        return self._cache[relative_path]


def valid_image_url(listing: dict[str, Any]) -> str | None:
    """URL фото из объявления, если он пригоден для отправки в модель."""
    url = listing.get("image_url")
    if not isinstance(url, str) or not url.strip():
        return None
    url = url.strip()
    if url.startswith(("http://", "https://", "data:image/")):
        return url
    logger.warning("[%s] ignoring unsupported image_url: %.60s", listing.get("id"), url)
    return None


def log_reasoning(listing_id: str, content: str | None) -> None:
    """Печатает в консоль рассуждения модели из тега <размышление> (в данные и карточку они не попадают)."""
    text = extract_tag(content or "", "размышление")
    if text is None:
        logger.info("[%s] model returned no <размышление> block", listing_id)
        return
    message = f"=== REASONING [{listing_id}] ===\n{text}\n=================="
    try:
        print(message, flush=True)
    except UnicodeEncodeError:  # вывод перенаправлен в файл с узкой кодировкой (cp1251 не знает «²»)
        encoding = sys.stdout.encoding or "ascii"
        print(message.encode(encoding, errors="replace").decode(encoding), flush=True)


# =============================================================================
# Шаг 1. Vision Agent
# =============================================================================
async def _download_image(url: str) -> tuple[str, bytes]:
    timeout = aiohttp.ClientTimeout(total=IMAGE_DOWNLOAD_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout, headers={"User-Agent": IMAGE_USER_AGENT}) as session:
        # encoded=True: не перекодировать URL (aiohttp превращает %2C, %28 в , и (, а Wikimedia на такие
        # ссылки отвечает 429); редиректы aiohttp выполняет сам.
        async with session.get(URL(url, encoded=True)) as response:
            response.raise_for_status()
            mime = response.content_type.lower()
            if not mime.startswith("image/"):
                raise LLMError(f"image URL returned content-type {mime!r}")
            data = bytearray()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_IMAGE_BYTES:
                    raise LLMError(f"image is larger than {MAX_IMAGE_BYTES // 1_000_000} MB")
            return mime, bytes(data)


async def fetch_image_as_data_url(url: str) -> str:
    """Скачивает фото и возвращает data:-URL для отправки в модель.

    Провайдеры (например, Google) часто не могут сами скачать картинку по ссылке
    («Cannot fetch content from the provided URL»), поэтому скачиваем её сами.
    На 429 и 5xx (например, лимиты Wikimedia) повторяем с нарастающей паузой.
    """
    if url.startswith("data:image/"):
        return url
    for attempt in range(1, IMAGE_DOWNLOAD_ATTEMPTS + 1):
        try:
            mime, data = await _download_image(url)
            break
        except aiohttp.ClientResponseError as e:
            retryable = e.status == 429 or e.status >= 500
            if retryable and attempt < IMAGE_DOWNLOAD_ATTEMPTS:
                await asyncio.sleep(2.0 * attempt)
                continue
            raise LLMError(f"cannot download image: HTTP {e.status}") from e
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            if attempt < IMAGE_DOWNLOAD_ATTEMPTS:
                await asyncio.sleep(2.0 * attempt)
                continue
            raise LLMError(f"cannot download image: {type(e).__name__}: {e}") from e
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


class VisionAgent:
    """Смотрит только на фото: планировка, материал дома, состояние ремонта."""

    def __init__(
        self, hub: LLMHub, prompts: PromptLoader, request_interval: float = VISION_REQUEST_INTERVAL
    ) -> None:
        self.hub = hub
        self.prompts = prompts
        self.request_interval = request_interval
        self._throttle_lock = asyncio.Lock()
        self._last_request = float("-inf")

    async def _throttle(self) -> None:
        """Выдерживает паузу между стартами запросов к Vision (защита от лимитов 429).

        Объявления обрабатываются параллельно, поэтому простого sleep в каждой задаче мало:
        все они проспали бы одно и то же время и ушли пачкой. Здесь запросы выстраиваются
        в очередь, и между двумя соседними проходит не меньше request_interval секунд.
        """
        async with self._throttle_lock:
            loop = asyncio.get_running_loop()
            wait = self._last_request + self.request_interval - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request = loop.time()

    @staticmethod
    def _pick(value: Any, allowed: tuple[str, ...]) -> str:
        """Значение из списка допустимых (без учёта регистра) или «Не определить»."""
        if isinstance(value, str):
            for option in allowed:
                if value.strip().lower() == option.lower():
                    return option
        return VISION_UNKNOWN

    @classmethod
    def parse_response(cls, text: str | None) -> dict[str, str]:
        """Строгий JSON {layout, visual_material, condition}; лишние поля отбрасываются."""
        data = extract_json_object(text, allow_bare=True)
        if not any(field in data for field in VISION_FIELDS):
            raise LLMError(f"vision JSON has none of the fields {VISION_FIELDS}")

        layout = data.get("layout")
        layout = " ".join(layout.split()) if isinstance(layout, str) else ""
        if len(layout) > MAX_LAYOUT_LENGTH:
            layout = layout[: MAX_LAYOUT_LENGTH - 1].rstrip() + "…"
        return {
            "layout": layout or VISION_UNKNOWN,
            "visual_material": cls._pick(data.get("visual_material"), VISION_MATERIALS),
            "condition": cls._pick(data.get("condition"), VISION_CONDITIONS),
        }

    async def analyze(self, listing: dict[str, Any], category: str) -> dict[str, str] | None:
        """Отчёт по фото или None (нет фото / ошибка). Никогда не бросает LLMError."""
        listing_id = listing.get("id", "<no id>")
        image_url = valid_image_url(listing)
        if not image_url:
            return None
        try:
            image_data_url = await fetch_image_as_data_url(image_url)
            messages = [
                {"role": "system", "content": self.prompts.read("vision/photo_analysis.md")},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": VISION_USER_REQUEST},
                        {"type": "image_url", "image_url": {"url": image_data_url}},
                    ],
                },
            ]
            await self._throttle()
            content = await self.hub.complete(self.hub.resolve("vision", category), messages)
            report = self.parse_response(content)
        except LLMError as e:
            # Фото не загрузилось, модель не умеет в картинки и т.д.: оцениваем по тексту.
            logger.warning("[%s] vision agent failed (%s); continuing without photo report", listing_id, e)
            return None
        logger.info("[%s] vision: %s", listing_id, report)
        return report


# =============================================================================
# Шаг 2. Logic Agent
# =============================================================================
class LogicAgent:
    """Аудитор: сверяет текст объявления, фильтр пользователя и отчёт Vision Agent."""

    def __init__(self, hub: LLMHub, prompts: PromptLoader, preferences_path: Path) -> None:
        self.hub = hub
        self.prompts = prompts
        self.preferences_path = preferences_path

    async def _load_preferences(self, category: str) -> str:
        """Предпочтения из data/user_preferences.txt ("" если файла нет).

        Строки критериев других категорий отбрасываются: условия для дома не должны влиять
        на оценку квартиры. Причины отказов остаются.
        """
        try:
            async with aiofiles.open(self.preferences_path, encoding="utf-8") as f:
                text = await f.read()
        except FileNotFoundError:
            return ""
        except OSError as e:
            logger.warning("Cannot read %s: %s", self.preferences_path, e)
            return ""
        return filter_for_category(text, category)

    def build_system_prompt(self, category: str, preferences: str = "") -> str:
        if category not in CATEGORIES:
            raise AnalysisError(f"unknown category '{category}'")
        sections = [
            self.prompts.read("system_base.md"),
            self.prompts.read(f"categories/{category}.md"),
            self.prompts.read("logic_agent.md"),
        ]
        if preferences:  # файл меняется во время работы бота, поэтому читается при каждом запросе
            sections.append(PREFERENCES_TEMPLATE.format(preferences=preferences))
        return "\n\n".join(sections)

    @staticmethod
    def build_user_content(listing: dict[str, Any], vision_report: dict[str, str] | None) -> str:
        data = {k: listing[k] for k in LISTING_FIELDS_FOR_LLM if listing.get(k) is not None}
        text = "Оцени это объявление:\n\n" + json.dumps(data, ensure_ascii=False, indent=2)
        if vision_report is None:
            report = "Отчёта Vision Agent нет: фото отсутствует или его не удалось проанализировать."
        else:
            report = json.dumps(vision_report, ensure_ascii=False, indent=2)
        return f"{text}\n\nОтчёт Vision Agent по фото:\n{report}"

    @staticmethod
    def _extract_deal_reason(data: dict[str, Any]) -> str | None:
        """Причина скидки: короткая строка или None. Мусор в поле не ломает оценку."""
        value = data.get("deal_reason")
        if not isinstance(value, str):
            return None
        value = " ".join(value.split())
        if not value:
            return None
        if len(value) > MAX_DEAL_REASON_LENGTH:
            value = value[: MAX_DEAL_REASON_LENGTH - 1].rstrip() + "…"
        return value

    @staticmethod
    def parse_response(text: str | None, listing_id: str) -> dict[str, Any]:
        """Достаёт JSON из тега <json> и проверяет поля. Рассуждения игнорируются."""
        try:
            data = extract_json_object(text, allow_bare=True)
        except LLMError as e:
            raise AnalysisError(str(e)) from e

        rating = data.get("rating")
        if isinstance(rating, bool) or not isinstance(rating, (int, float)):
            raise AnalysisError(f"'rating' is not a number: {rating!r}")
        rating = round(rating)
        if not 1 <= rating <= 10:
            raise AnalysisError(f"'rating' out of range 1-10: {rating}")

        summary = data.get("reasoning_summary")
        if not isinstance(summary, str) or not summary.strip():
            raise AnalysisError("'reasoning_summary' is missing or not a string")

        flags = data.get("flags")
        if not isinstance(flags, list) or not all(isinstance(f, str) for f in flags):
            raise AnalysisError("'flags' is not a list of strings")

        if data.get("id") != listing_id:
            logger.warning(
                "[%s] model returned id %r, using the listing's own id", listing_id, data.get("id")
            )

        deal_group = data.get("deal_group")
        deal_group = deal_group.strip().lower() if isinstance(deal_group, str) else None
        if deal_group not in DEAL_GROUPS:
            if deal_group is not None:
                logger.warning("[%s] unknown deal_group %r, using %r", listing_id, deal_group, DEFAULT_DEAL_GROUP)
            deal_group = DEFAULT_DEAL_GROUP
        if deal_group == "reject":  # запрещённое объявление всегда получает рейтинг 1
            rating = 1

        # id всегда берём из исходного объявления, а не из ответа модели.
        return {
            "id": listing_id,
            "rating": rating,
            "deal_group": deal_group,
            "reasoning_summary": summary.strip(),
            "flags": flags,
            "deal_reason": LogicAgent._extract_deal_reason(data),
        }

    async def evaluate(
        self, listing: dict[str, Any], category: str, vision_report: dict[str, str] | None
    ) -> dict[str, Any]:
        """Финальная оценка. При любой проблеме бросает AnalysisError."""
        listing_id = str(listing.get("id", "<no id>"))
        model_cfg = self.hub.resolve("analyst", category)
        messages = [
            {
                "role": "system",
                "content": self.build_system_prompt(category, await self._load_preferences(category)),
            },
            {"role": "user", "content": self.build_user_content(listing, vision_report)},
        ]
        last_error: AnalysisError | None = None
        for attempt in range(1, LOGIC_ATTEMPTS + 1):
            content = await self.hub.complete(model_cfg, messages)
            log_reasoning(listing_id, content)  # до разбора: мысли видны, даже если JSON битый
            try:
                return self.parse_response(content, listing_id)
            except AnalysisError as e:
                last_error = e
                logger.warning("[%s] logic agent attempt %d/%d: %s", listing_id, attempt, LOGIC_ATTEMPTS, e)
        assert last_error is not None
        raise last_error


# =============================================================================
# Конвейер
# =============================================================================
class Analyst:
    def __init__(
        self,
        hub: LLMHub | None = None,
        min_rating: int | None = None,
        prompts_dir: Path = PROMPTS_DIR,
        preferences_path: Path = PREFERENCES_PATH,
    ) -> None:
        self.hub = hub or LLMHub()
        self.min_rating = int(min_rating if min_rating is not None else load_settings()["min_rating"])
        prompts = PromptLoader(prompts_dir)
        self.vision_agent = VisionAgent(self.hub, prompts)
        self.logic_agent = LogicAgent(self.hub, prompts, preferences_path)
        self.last_run_failed = False  # True — в последнем прогоне не оценилось ни одно объявление

    async def analyze_listing(self, listing: dict[str, Any]) -> dict[str, Any]:
        """Два шага для одного объявления. При проблеме Logic Agent бросает LLMError (AnalysisError)."""
        category = listing.get("category")
        if not isinstance(category, str):
            raise AnalysisError("listing has no category")

        # Математику выгодности считает код, а не модель: Logic Agent получает готовую скидку.
        discount = calculate_discount(listing.get("price"), listing.get("avg_market_price"))
        listing = {**listing, "calculated_discount": discount}

        # Шаг 1: Vision Agent (None, если фото нет или оно не разобралось).
        vision_report = await self.vision_agent.analyze(listing, category)
        # Шаг 2: Logic Agent: текст + предпочтения + отчёт Vision Agent.
        analysis = await self.logic_agent.evaluate(listing, category, vision_report)

        if vision_report is None:
            analysis["layout_analysis"] = None
        else:
            layout = vision_report["layout"]
            analysis["layout_analysis"] = LAYOUT_NOT_RECOGNIZED if layout == VISION_UNKNOWN else layout
        analysis["vision_report"] = vision_report
        analysis["calculated_discount"] = discount
        analysis["deal_status"] = categorize_deal(discount)
        return analysis

    async def _safe_analyze(self, listing: dict[str, Any]) -> dict[str, Any] | None:
        """Обёртка: ошибка одного объявления не должна ронять весь пакет."""
        listing_id = listing.get("id", "<no id>")
        try:
            analysis = await self.analyze_listing(listing)
        except LLMError as e:
            logger.error("[%s] skipped: %s", listing_id, e)
            return None
        except Exception:
            logger.exception("[%s] skipped: unexpected error", listing_id)
            return None
        logger.info("[%s] rating=%s flags=%s", listing_id, analysis["rating"], analysis["flags"])
        return {**listing, **analysis}

    async def process_listings(
        self,
        input_path: Path = RAW_LISTINGS_PATH,
        output_path: Path = FILTERED_LISTINGS_PATH,
    ) -> list[dict[str, Any]]:
        """raw_listings.json -> Vision Agent -> Logic Agent -> фильтр -> filtered_listings.json.

        В результат попадают исходные поля объявления плюс rating, reasoning_summary, flags,
        deal_reason, layout_analysis, vision_report и поля выгодности. Объявления, которые
        не удалось оценить, пропускаются.
        """
        try:
            async with aiofiles.open(input_path, encoding="utf-8") as f:
                listings = json.loads(await f.read())
        except (OSError, json.JSONDecodeError) as e:
            logger.error("Cannot read %s: %s", input_path, e)
            return []
        if not isinstance(listings, list):
            logger.error("%s must contain a JSON array", input_path)
            return []

        # Каждое объявление идёт через analyze_listing: Vision Agent -> Logic Agent.
        # Объявления обрабатываются параллельно; общий лимит запросов держит LLMHub.
        outcomes = await asyncio.gather(*(self._safe_analyze(item) for item in listings))
        analyzed = [r for r in outcomes if r is not None]
        self.last_run_failed = bool(listings) and not analyzed
        if self.last_run_failed:  # модели недоступны: не затираем прошлые результаты пустым списком
            logger.error("No listing was analyzed; keeping previous %s", output_path)
            return []
        # Самые выгодные (наибольшая скидка к рынку) — в начале файла.
        # «monitoring» проходит независимо от рейтинга: объявление идеально по всему, кроме года.
        kept = sort_by_discount(
            [
                r
                for r in analyzed
                if r["deal_group"] != "reject"
                and (r["rating"] >= self.min_rating or r["deal_group"] == "monitoring")
            ]
        )

        output_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiofiles.open(output_path, "w", encoding="utf-8") as f:
            await f.write(json.dumps(kept, ensure_ascii=False, indent=2))

        logger.info(
            "Done: %d listings, %d analyzed, %d failed, %d below min_rating=%d, %d saved to %s",
            len(listings),
            len(analyzed),
            len(listings) - len(analyzed),
            len(analyzed) - len(kept),
            self.min_rating,
            len(kept),
            output_path,
        )
        return kept


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    asyncio.run(Analyst().process_listings())
