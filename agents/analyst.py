"""Агент 2 — Аналитик.

Читает data/raw_listings.json, оценивает каждое объявление через LLM по промпту его
категории (если есть фото — вместе с фото) и сохраняет в data/filtered_listings.json
только те, у кого rating >= min_rating (config/settings.json).

Модель и провайдер выбираются в config/models.json:
  - есть фото  -> секция "vision" (модель должна уметь работать с изображениями);
  - нет фото   -> секция "analyst".

Запуск:  python -m agents.analyst
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

import aiofiles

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

PREFERENCES_TEMPLATE = """\
# Предпочтения пользователя

{preferences}

Оценивай объявление с учетом этих предпочтений пользователя. \
Если оно не подходит под критерии, ставь низкий рейтинг.
Сверяй материал объекта с предпочтениями пользователя.
Если город в объявлении не совпадает с городом в предпочтениях пользователя — ставь рейтинг 1. \
Если в объявлении город не указан, не выдумывай его и отметь это в flags."""

OUTPUT_FORMAT_INSTRUCTIONS = """\
# Формат ответа (строго)

Сначала подумай и запиши рассуждения в теге <размышление>...</размышление>. \
Пиши рассуждения кратко: длина ответа ограничена.
Затем выдай итог в теге <json>...</json>.

Верни только JSON, без лишнего текста: внутри тега <json> должен быть один JSON-объект \
без markdown-обёрток и комментариев, а вне двух тегов ничего писать не нужно.

Структура JSON-объекта:
{
  "id": "<id объявления из входных данных>",
  "rating": <целое число от 1 до 10>,
  "reasoning_summary": "<краткая причина оценки, 1-3 предложения>",
  "flags": ["<проблема 1>", "<проблема 2>"]
}

"flags" — массив коротких формулировок проблем и рисков (например: "нет площади", \
"подозрительно дёшево"). Если проблем нет, верни пустой массив []. \
Опирайся только на данные из объявления и не выдумывай недостающие факты.
"""

# Добавляется к формату ответа только когда к запросу приложено фото.
LAYOUT_FORMAT_INSTRUCTIONS = """\
# Планировка (к объявлению приложено фото)

Между </размышление> и <json> добавь блок <layout_analysis>...</layout_analysis> \
с описанием планировки по фото (2-4 предложения). Это единственный дополнительный тег.
В JSON-объект добавь ещё одно поле:
  "layout_analysis": "<краткое описание планировки одной строкой, до 150 символов>"
Если планировку по фото определить нельзя, значение поля — ровно \
"Не удалось распознать планировку по фото". На рейтинг это не влияет.
"""

LAYOUT_USER_REQUEST = (
    "К объявлению приложено фото. Проанализируй планировку по инструкции: опиши её в блоке "
    "<layout_analysis> и верни краткую версию в поле layout_analysis JSON."
)
MAX_LAYOUT_LENGTH = 300

# Добавляется к формату ответа, когда у объявления есть средняя рыночная цена.
# Саму скидку считает код (core/pricing.py); модель только объясняет причину.
DEAL_FORMAT_INSTRUCTIONS = """\
# Выгодность цены

В данных объявления есть avg_market_price (средняя цена по рынку) и calculated_discount \
(скидка к средней в процентах, уже посчитана программой; не пересчитывай её. \
Положительное значение — цена ниже средней).
Если цена ниже средней, проанализируй описание и фото и укажи предполагаемую ПРИЧИНУ скидки \
(например: "последний этаж", "нужен ремонт", "срочная продажа"). Сохрани причину в поле "deal_reason" \
JSON-объекта короткой фразой.
Если причину по описанию и фото определить нельзя, не выдумывай её: "deal_reason": null. \
Если цена не ниже средней, тоже "deal_reason": null.
"""
MAX_DEAL_REASON_LENGTH = 200


class AnalysisError(LLMError):
    """Ошибка анализа одного объявления: оно пропускается, остальные продолжают обрабатываться."""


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
        self.prompts_dir = prompts_dir
        self.preferences_path = preferences_path
        self._system_prompts: dict[tuple[str, bool], str] = {}

    # ----------------------------------------------------------------- prompts
    def _read_prompt(self, relative_path: str) -> str:
        path = self.prompts_dir / relative_path
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError as e:
            raise AnalysisError(f"cannot read prompt {path}: {e}") from e

    async def _load_preferences(self, category: str) -> str:
        """Предпочтения пользователя из data/user_preferences.txt ("" если файла нет).

        Строки критериев других категорий ("Город: Алматы. Категория: Дом. ...") отбрасываются:
        условия для дома не должны влиять на оценку квартиры. Причины отказов остаются.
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

    def _build_system_prompt(
        self, category: str, with_image: bool, preferences: str = "", with_deal: bool = False
    ) -> str:
        if category not in CATEGORIES:
            raise AnalysisError(f"unknown category '{category}'")
        key = (category, with_image)
        if key not in self._system_prompts:  # кэшируется только неизменная часть промпта
            parts = [self._read_prompt("system_base.md"), self._read_prompt(f"categories/{category}.md")]
            if with_image:
                parts.append(self._read_prompt("vision/photo_analysis.md"))
            self._system_prompts[key] = "\n\n".join(parts)

        sections = [self._system_prompts[key]]
        if preferences:  # файл меняется во время работы бота, поэтому подмешиваем при каждом запросе
            sections.append(PREFERENCES_TEMPLATE.format(preferences=preferences))
        sections.append(OUTPUT_FORMAT_INSTRUCTIONS)
        if with_image:
            sections.append(LAYOUT_FORMAT_INSTRUCTIONS)
        if with_deal:
            sections.append(DEAL_FORMAT_INSTRUCTIONS)
        return "\n\n".join(sections)

    @staticmethod
    def _build_user_content(listing: dict[str, Any], image_url: str | None) -> str | list[dict[str, Any]]:
        data = {k: listing[k] for k in LISTING_FIELDS_FOR_LLM if listing.get(k) is not None}
        text = "Оцени это объявление:\n\n" + json.dumps(data, ensure_ascii=False, indent=2)
        if not image_url:
            return text
        # Мультимодальный формат OpenAI API: текст + картинка, в тексте — просьба разобрать планировку.
        return [
            {"type": "text", "text": f"{text}\n\n{LAYOUT_USER_REQUEST}"},
            {"type": "image_url", "image_url": {"url": image_url}},
        ]

    @staticmethod
    def _valid_image_url(listing: dict[str, Any]) -> str | None:
        url = listing.get("image_url")
        if not isinstance(url, str) or not url.strip():
            return None
        url = url.strip()
        if url.startswith(("http://", "https://", "data:image/")):
            return url
        logger.warning("[%s] ignoring unsupported image_url: %.60s", listing.get("id"), url)
        return None

    # ----------------------------------------------------------------- parsing
    @staticmethod
    def _extract_layout(data: dict[str, Any], text: str | None) -> str | None:
        """Планировка: поле JSON, а если его нет — содержимое блока <layout_analysis>.

        Никогда не бросает исключений: проблемы с планировкой не должны ломать оценку.
        """
        value = data.get("layout_analysis")
        if not isinstance(value, str) or not value.strip():
            value = extract_tag(text or "", "layout_analysis")
        if not value:
            return None
        value = " ".join(value.split())
        if len(value) > MAX_LAYOUT_LENGTH:
            value = value[: MAX_LAYOUT_LENGTH - 1].rstrip() + "…"
        return value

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
    def parse_response(
        text: str | None, listing_id: str, expect_layout: bool = False
    ) -> dict[str, Any]:
        """Достаёт JSON из тега <json> и проверяет поля. Рассуждения игнорируются.

        expect_layout=True — к запросу было приложено фото, ищем layout_analysis.
        """
        try:
            data = extract_json_object(text)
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

        # id всегда берём из исходного объявления, а не из ответа модели.
        return {
            "id": listing_id,
            "rating": rating,
            "reasoning_summary": summary.strip(),
            "flags": flags,
            "layout_analysis": Analyst._extract_layout(data, text) if expect_layout else None,
            "deal_reason": Analyst._extract_deal_reason(data),
        }

    # ---------------------------------------------------------------- analysis
    async def _analyze(
        self, listing: dict[str, Any], category: str, image_url: str | None
    ) -> dict[str, Any]:
        role = "vision" if image_url else "analyst"
        model_cfg = self.hub.resolve(role, category)
        preferences = await self._load_preferences(category)
        messages = [
            {
                "role": "system",
                "content": self._build_system_prompt(
                    category,
                    bool(image_url),
                    preferences,
                    with_deal=listing.get("calculated_discount") is not None,
                ),
            },
            {"role": "user", "content": self._build_user_content(listing, image_url)},
        ]
        content = await self.hub.complete(model_cfg, messages)
        return self.parse_response(
            content, str(listing.get("id", "<no id>")), expect_layout=bool(image_url)
        )

    async def analyze_listing(self, listing: dict[str, Any]) -> dict[str, Any]:
        """Оценивает одно объявление. При любой проблеме бросает LLMError (AnalysisError)."""
        listing_id = str(listing.get("id", "<no id>"))
        category = listing.get("category")
        if not isinstance(category, str):
            raise AnalysisError("listing has no category")

        # Математику выгодности считает код, а не модель: модель получает готовую скидку.
        discount = calculate_discount(listing.get("price"), listing.get("avg_market_price"))
        listing = {**listing, "calculated_discount": discount}

        analysis = None
        image_url = self._valid_image_url(listing)
        if image_url:
            try:
                analysis = await self._analyze(listing, category, image_url)
            except LLMError as e:
                # Фото может не загрузиться или модель не поддерживает картинки — не теряем объявление.
                logger.warning("[%s] analysis with photo failed (%s); retrying text-only", listing_id, e)
        if analysis is None:
            analysis = await self._analyze(listing, category, None)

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
        """raw_listings.json -> оценка -> фильтр rating >= min_rating -> filtered_listings.json.

        В результат попадают исходные поля объявления плюс rating, reasoning_summary, flags.
        Объявления, которые не удалось оценить, пропускаются.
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

        outcomes = await asyncio.gather(*(self._safe_analyze(item) for item in listings))
        analyzed = [r for r in outcomes if r is not None]
        # Самые выгодные (наибольшая скидка к рынку) — в начале файла.
        kept = sort_by_discount([r for r in analyzed if r["rating"] >= self.min_rating])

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
