"""Агент 3 — Куратор (Telegram, aiogram 3).

Берёт data/filtered_listings.json, проверяет каждую карточку по чек-листу
(prompts/skill_checklist.md) и присылает её пользователю с кнопками:
  ✅ В избранное  -> data/favorites.json
  ❌ Отклонить    -> бот спрашивает причину -> data/user_preferences.txt

/text_search — поиск по свободному тексту: LLM извлекает параметры в JSON (core/search_query.py),
код сохраняет их строкой критериев и сразу запускает поиск.

/settings — пошаговая анкета (город, категория, параметры категории) с кнопками «Пропустить»
и «Назад»; итог — одна строка критериев в data/user_preferences.txt.

Состояние (рядом с остальными данными, всё в data/):
  subscribers.json   — чаты, нажавшие /start
  sent_listings.json — уже отправленные карточки по чатам (не шлём повторно; из него же
                       берутся данные для кнопок, т.к. filtered_listings.json перезаписывается)
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import os
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

import aiofiles
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.categories import CATEGORY_LABELS
from core.checklist import CardChecker
from core.cities import CITY_INFO, canonical_city, twogis_url
from core.images import local_image_path
from core.llm import LLMError, LLMHub
from core.preferences import active_category, criteria_category, filter_by_category, is_criteria_line
from core.pricing import categorize_deal, format_money_short, format_percent, sort_by_discount
from core.search_query import SearchParams, build_search_line, matches_query, parse_search_query
from core.settings import load_settings

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

CAPTION_LIMIT = 1024  # лимит подписи к фото в Telegram
MAX_REASON_LENGTH = 300
MAX_CITY_LENGTH = 40

REJECT_PROMPT = "Почему отклонили? Напиши причину (например: 'нет балкона', 'первый этаж')"


# Что бот перестаёт присылать после отказа от карточки чужой категории (винительный падеж).
CATEGORY_REJECT_NAMES = {
    "apartment": "квартиры",
    "house": "дома",
    "land": "участки",
    "commercial": "коммерческую недвижимость",
    "garage": "гаражи",
}


TEXT_SEARCH_PROMPT = "Напиши, что ты ищешь (например: двушка в Алматы до 40 млн с балконом)"
MAX_QUERY_LENGTH = 500
OFF_TOPIC_REPLY = (
    "Я помогаю только с поиском недвижимости и другие задачи не выполняю. "
    "Опиши, какое жильё или объект ищешь: /text_search"
)
SEARCH_REFRESH_TIMEOUT = 300  # секунд на «Сканер -> Аналитик» внутри /text_search


class TextSearchFlow(StatesGroup):
    waiting_query = State()


class RejectFlow(StatesGroup):
    waiting_reason = State()


class SettingsFlow(StatesGroup):
    step = State()  # текущий шаг и ответы лежат в данных FSM: {"answers": {...}, "idx": 0}


# --------------------------------------------------------------------------- #
# /settings: варианты ответов и шаги анкеты
# --------------------------------------------------------------------------- #
# Ключ идёт в callback_data, подпись — на кнопке и в файле предпочтений.
# Для шагов с кнопками ключ словаря = Step.key.
SETTINGS_OPTIONS: dict[str, dict[str, str]] = {
    "city": {**{info["slug"]: name for name, info in CITY_INFO.items()}, "other": "Другой"},
    "category": CATEGORY_LABELS,
    # Квартира
    "apt_material": {
        "brick": "Кирпич",
        "panel": "Панель",
        "monolith": "Монолит",
        "block": "Блок",
        "wood": "Дерево",
        "any": "Не важно",
    },
    "apt_balcony": {"yes": "Да", "no": "Нет"},
    "apt_bathroom": {"yes": "Да", "no": "Нет"},
    # Быстрые кнопки года постройки; ключ = подпись = сам год (можно ввести и своё число текстом).
    "apt_year": {"1970": "1970", "1980": "1980", "1990": "1990", "2000": "2000", "2010": "2010"},
    # Дом / Дача
    "house_type": {"house": "Дом", "part": "Часть дома", "dacha": "Дача"},
    "house_material": {
        "brick": "Кирпич",
        "monolith": "Монолит",
        "wood": "Дерево",
        "panel": "Панель",
        "adobe": "Саман",
        "aerated": "Газоблок",
    },
    "house_condition": {
        "fresh": "Свежий ремонт",
        "cosmetic": "Косметика",
        "needs_repair": "Нужен ремонт",
        "rough": "Черновая",
        "demolition": "Под снос",
    },
    "house_heating": {
        "central": "Центральное",
        "gas": "Газ",
        "solid": "Твердое",
        "liquid": "Жидкое",
        "electric": "Электричество",
    },
    "house_area": {"100": "от 100 м²", "150": "от 150 м²", "200": "от 200 м²"},
    "house_plot": {"5": "от 5 соток", "10": "от 10 соток", "15": "от 15 соток"},
    # Участок
    "land_area": {"5": "от 5 соток", "10": "от 10 соток", "15": "от 15 соток", "20": "от 20 соток"},
    "land_purpose": {
        "izhs": "ИЖС",
        "garden": "Садоводство",
        "commercial": "Коммерческое",
        "dacha": "Дачное",
    },
    # Коммерция
    "com_purpose": {
        "office": "Офис",
        "shop": "Магазин/Бутик",
        "warehouse": "Склад",
        "food": "Общепит",
        "free": "Свободное",
    },
    "com_placement": {
        "business_center": "Бизнес-центр",
        "residential": "Жилой дом/ЖК",
        "standalone": "Отдельностоящее",
    },
    "com_area": {"50": "от 50 м²", "100": "от 100 м²", "200": "от 200 м²"},
    # Гараж
    "garage_type": {"garage": "Гараж", "parking": "Паркинг"},
    "garage_area": {"15": "от 15 м²", "20": "от 20 м²"},
}


@dataclass(frozen=True)
class Step:
    key: str  # ключ ответа в FSM и в callback_data
    label: str  # название параметра в строке файла ("Материал")
    question: str
    # "choice" — кнопки, "number" — число текстом, "text" — произвольный текст,
    # "number_choice" — быстрые кнопки с числами и ввод своего числа текстом
    kind: str = "choice"
    can_skip: bool = True


CHOICE_KINDS = ("choice", "number_choice")  # шаги, у которых есть кнопки вариантов

STEP_CITY = Step("city", "Город", "Город?")
STEP_CITY_NAME = Step("city_name", "Город", "Введите название города", kind="text")
STEP_CATEGORY = Step("category", "Категория", "Категория недвижимости?", can_skip=False)

# Шаги после выбора категории (порядок = порядок параметров в строке файла).
CATEGORY_STEPS: dict[str, list[Step]] = {
    "apartment": [
        Step("apt_material", "Материал", "Материал дома?"),
        Step("apt_area", "Минимальная площадь", "Минимальная площадь (м2)?", kind="number"),
        Step("apt_balcony", "Балкон", "Обязателен ли балкон?"),
        Step("apt_bathroom", "Раздельный санузел", "Раздельный санузел?"),
        Step("apt_year", "Год постройки от", "Год постройки от?", kind="number_choice"),
        Step("apt_kitchen", "Площадь кухни от", "Площадь кухни от (м²)?", kind="number"),
    ],
    "house": [
        Step("house_type", "Тип", "Тип?"),
        Step("house_material", "Материал", "Материал?"),
        Step("house_condition", "Состояние", "Состояние?"),
        Step("house_heating", "Отопление", "Отопление?"),
        Step("house_area", "Площадь дома", "Площадь дома?"),
        Step("house_plot", "Площадь участка", "Площадь участка?"),
    ],
    "land": [
        Step("land_area", "Площадь", "Площадь участка?"),
        Step("land_purpose", "Назначение", "Назначение?"),
    ],
    "commercial": [
        Step("com_purpose", "Назначение", "Назначение?"),
        Step("com_placement", "Где размещён", "Где размещён объект?"),
        Step("com_area", "Площадь", "Площадь?"),
    ],
    "garage": [
        Step("garage_type", "Тип", "Тип?"),
        Step("garage_area", "Площадь", "Площадь?"),
    ],
}


def steps_for(answers: dict[str, Any]) -> list[Step]:
    """Список шагов под текущие ответы: город [-> название города] -> категория -> шаги категории."""
    steps = [STEP_CITY]
    if answers.get("city") == "other":
        steps.append(STEP_CITY_NAME)
    steps.append(STEP_CATEGORY)
    steps += CATEGORY_STEPS.get(answers.get("category") or "", [])
    return steps


_AREA_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:м2|м²|кв\.?\s*м\.?|m2)?")
_CITY_NAME_RE = re.compile(r"[^\W\d_]{2}")  # хотя бы две буквы подряд


def parse_area(text: str) -> str | None:
    """'50', '50 м2', '45,5' -> '50' / '45.5'; не число -> None."""
    match = _AREA_RE.fullmatch(text.strip().lower())
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    return str(int(value)) if value.is_integer() else str(value)


MIN_YEAR = 1800
MAX_YEAR = 2100


def parse_year(text: str) -> str | None:
    """'1985' -> '1985'; не четырёхзначное число или год вне 1800-2100 -> None."""
    cleaned = text.strip().lower().removesuffix("года").removesuffix("г.").removesuffix("г").strip()
    if not re.fullmatch(r"\d{4}", cleaned) or not MIN_YEAR <= int(cleaned) <= MAX_YEAR:
        return None
    return cleaned


def clean_city_name(text: str) -> str | None:
    """Название города из свободного текста: без точек и переносов, 'алматы' -> 'Алматы'."""
    name = " ".join(text.replace(".", " ").split())[:MAX_CITY_LENGTH].strip()
    if not _CITY_NAME_RE.search(name):
        return None
    return canonical_city(name)


def match_option(kind: str, text: str) -> str | None:
    """Ключ варианта по набранной подписи ('кирпич' -> 'brick'); если не нашли — None."""
    wanted = text.strip().casefold()
    return next((k for k, label in SETTINGS_OPTIONS[kind].items() if label.casefold() == wanted), None)


def step_keyboard(step: Step, idx: int) -> InlineKeyboardMarkup:
    """Кнопки вариантов шага + «Пропустить» и «Назад» (на первом шаге «Назад» нет)."""
    rows: list[list[InlineKeyboardButton]] = []
    if step.kind in CHOICE_KINDS:
        options = SETTINGS_OPTIONS[step.key]
        buttons = [
            InlineKeyboardButton(text=label, callback_data=f"set:{step.key}:{key}")
            for key, label in options.items()
        ]
        per_row = 2 if any(len(label) > 12 for label in options.values()) else 3
        rows += [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]
    nav = []
    if step.can_skip:
        nav.append(InlineKeyboardButton(text="⏭ Пропустить", callback_data=f"set:{step.key}:__skip"))
    if idx > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"set:{step.key}:__back"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _city_from_answers(answers: dict[str, Any]) -> str | None:
    key = answers.get("city")
    if key == "other":
        return answers.get("city_name") or None
    return SETTINGS_OPTIONS["city"].get(key) if key else None


def build_criteria_line(answers: dict[str, Any]) -> str:
    """Строка критериев для user_preferences.txt; пропущенные шаги в неё не попадают.

    Дом:      "Город: Алматы. Категория: Дом. Тип: Дача. Состояние: Свежий ремонт. Отопление: Газ."
    Квартира: "Город: Астана. Категория: Квартира. Материал: Монолит. Минимальная площадь: 50. Балкон: Да."
    """
    category = answers["category"]
    parts = []
    city = _city_from_answers(answers)
    if city:
        parts.append(f"Город: {city}")
    parts.append(f"Категория: {CATEGORY_LABELS[category]}")
    for step in CATEGORY_STEPS[category]:
        value = answers.get(step.key)
        if not value:
            continue  # шаг пропущен
        text = SETTINGS_OPTIONS[step.key].get(value, value) if step.kind in CHOICE_KINDS else value
        parts.append(f"{step.label}: {text}")
    return ". ".join(parts) + "."


# --------------------------------------------------------------------------- #
# Карточка
# --------------------------------------------------------------------------- #
DEAL_GROUP_MONITORING = "monitoring"
MONITORING_HEADER = "ТРЕБУЕТ МОНИТОРИНГА (год постройки старше)"


def listing_key(listing_id: str) -> str:
    """Ключ для callback_data (лимит Telegram — 64 байта вместе с префиксом 'fav:')."""
    return listing_id if len(listing_id.encode()) <= 56 else hashlib.sha1(listing_id.encode()).hexdigest()[:16]


def format_price(price: Any) -> str:
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return str(price) if price else "не указана"
    return f"{price:,.0f}".replace(",", " ")


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def render_card(listing: dict[str, Any], *, html_mode: bool = True) -> str:
    """Текст карточки в Telegram HTML (<b>, <i>, <a href>).

    html_mode=False — простой текст без тегов (его получает контролёр чек-листа).
    Числа выгодности (скидка, статус) приходят готовыми из кода (core/pricing.py), здесь они только
    форматируются.
    """
    esc = html.escape if html_mode else (lambda s: s)
    bold = (lambda s: f"<b>{s}</b>") if html_mode else (lambda s: s)
    ital = (lambda s: f"<i>{s}</i>") if html_mode else (lambda s: s)

    title = esc(str(listing.get("title") or "Без названия"))
    city = esc(str(listing.get("city") or "не указан"))
    summary = esc(str(listing.get("reasoning_summary") or "")[:1500])
    flags = [esc(str(f)) for f in (listing.get("flags") or [])]
    layout = listing.get("layout_analysis")  # есть только если анализировалось фото
    map_url = twogis_url(listing.get("city"), listing.get("lat"), listing.get("lon"))
    discount = listing.get("calculated_discount")

    lines = []
    if listing.get("deal_group") == DEAL_GROUP_MONITORING:  # год постройки старше желаемого
        lines += [f"⚠️ {bold(MONITORING_HEADER)}", ""]
    lines += [
        f"📌 {bold(title)}",
        f"🏙 {bold('Город:')} {city}",
        f"💰 {bold('Цена:')} {esc(format_price(listing.get('price')))}",
    ]

    if _number(discount):  # строка выгодности: «🔥 Супер-цена: 12.7% ниже рынка (Средняя: 55 млн)»
        status = esc(listing.get("deal_status") or categorize_deal(discount) or "")
        if discount > 0:
            verdict = f"{format_percent(discount)}% ниже рынка"
        elif discount < 0:
            verdict = f"{format_percent(-discount)}% выше рынка"
        else:
            verdict = "на уровне рынка"
        avg = ital(f"Средняя: {format_money_short(listing.get('avg_market_price'))}")
        lines.append(f"{bold(status + ':')} {verdict} ({avg})")

        reason = listing.get("deal_reason")
        if discount > 0 and isinstance(reason, str) and reason.strip():
            reason = reason.strip()
            lines.append(f"💡 {bold('Почему дешево:')} {ital(esc(reason[:1].upper() + reason[1:]))}")

    lines.append(f"⭐ {bold('Рейтинг:')} {listing.get('rating')}/10")
    if isinstance(layout, str) and layout.strip():
        lines.append(f"🏠 {bold('Планировка:')} {esc(layout.strip())}")
    if map_url:  # только для городов, для которых известна ссылка 2ГИС
        if html_mode:
            lines.append(f'🗺 <a href="{html.escape(map_url, quote=True)}">Открыть в 2ГИС</a>')
        else:
            lines.append(f"🗺 2ГИС: {map_url}")

    lines += ["", summary]
    if flags:
        lines += ["", f"⚠️ {bold('Флаги:')}"]
        lines += [f"• {f}" for f in flags]
    return "\n".join(lines)


def ru_plural(n: int, one: str, few: str, many: str) -> str:
    """1 объявление, 2 объявления, 5 объявлений."""
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _short_descriptor(listing: dict[str, Any]) -> str:
    """'2-комн, панель, Алматы' — для строк сводного отчёта."""
    rooms = re.search(r"(\d+)\s*-?\s*комн", str(listing.get("title") or "").lower())
    kind = f"{rooms.group(1)}-комн" if rooms else CATEGORY_LABELS.get(str(listing.get("category")), "Объект")
    parts = [kind]
    if listing.get("material"):
        parts.append(str(listing["material"]).lower())
    if listing.get("city"):
        parts.append(str(listing["city"]))
    return ", ".join(parts)


def build_market_report(listings: list[dict[str, Any]]) -> str:
    """Сводный HTML-отчёт для /show: сколько объявлений, лучшая скидка, топ-3 выгодных."""
    discounts = [l["calculated_discount"] for l in listings if _number(l.get("calculated_discount"))]
    best = max(discounts, default=None)
    best_text = f"{format_percent(best)}%" if best is not None and best > 0 else "нет"
    total = len(listings)

    lines = [
        f"📊 <b>Анализ рынка:</b> Найдено {total} {ru_plural(total, 'объявление', 'объявления', 'объявлений')}. "
        f"Лучшая скидка: {best_text}."
    ]
    top = [l for l in sort_by_discount(listings) if _number(l.get("calculated_discount")) and l["calculated_discount"] > 0][:3]
    if not top:
        lines += ["", "🔥 <b>Предложений ниже рынка пока нет.</b>"]
        return "\n".join(lines)

    lines += ["", "🔥 <b>Топ-3 выгодных предложения:</b>" if len(top) == 3 else "🔥 <b>Выгодные предложения:</b>"]
    for i, item in enumerate(top, 1):
        lines.append(
            f"{i}. <b>{html.escape(format_money_short(item.get('price')))}</b> "
            f"(скидка {format_percent(item['calculated_discount'])}%) - {html.escape(_short_descriptor(item))}"
        )
    return "\n".join(lines)


def card_keyboard(key: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ В избранное", callback_data=f"fav:{key}"),
                InlineKeyboardButton(text="❌ Отклонить", callback_data=f"rej:{key}"),
            ]
        ]
    )


class Manager:
    def __init__(
        self,
        hub: LLMHub | None = None,
        settings: dict[str, Any] | None = None,
        data_dir: Path = DATA_DIR,
        checker: CardChecker | None = None,
        refresh: Callable[[], Awaitable[Any]] | None = None,
    ) -> None:
        # refresh — «Сканер -> Аналитик», передаётся из main.py; без него /text_search ищет
        # по уже готовому filtered_listings.json.
        self.refresh = refresh
        self.settings = settings or load_settings()
        self.hub = hub or LLMHub()
        self.checker = checker or (CardChecker(self.hub) if self.settings["checklist_enabled"] else None)

        self.filtered_path = data_dir / "filtered_listings.json"
        self.favorites_path = data_dir / "favorites.json"
        self.preferences_path = data_dir / "user_preferences.txt"
        self.raw_path = data_dir / "raw_listings.json"
        self.sent_path = data_dir / "sent_listings.json"
        self.subscribers_path = data_dir / "subscribers.json"

        self._file_lock = asyncio.Lock()  # все чтения-записи файлов состояния
        self._send_lock = asyncio.Lock()  # один рассыльщик за раз (нет дублей при /show во время рассылки)

        self.router = Router(name="manager")
        self.router.message.register(self.on_start, CommandStart())
        self.router.message.register(self.on_show, Command("show"))
        self.router.message.register(self.on_settings, Command("settings"))
        self.router.message.register(self.on_text_search, Command("text_search"))
        self.router.callback_query.register(self.on_favorite, F.data.startswith("fav:"))
        self.router.callback_query.register(self.on_reject, F.data.startswith("rej:"))
        # Ответы в диалогах: команды (/show, /start, ...) сюда не попадают и отменяют диалог.
        not_command = ~F.text.startswith("/")
        self.router.message.register(self.on_reject_reason, RejectFlow.waiting_reason, F.text, not_command)
        self.router.message.register(self.on_text_search_query, TextSearchFlow.waiting_query, F.text, not_command)
        self.router.callback_query.register(self.on_settings_button, SettingsFlow.step, F.data.startswith("set:"))
        self.router.message.register(self.on_settings_text, SettingsFlow.step, F.text, not_command)

    # ------------------------------------------------------------ file helpers
    async def _read_json(self, path: Path, default: Any) -> Any:
        try:
            async with aiofiles.open(path, encoding="utf-8") as f:
                return json.loads(await f.read())
        except FileNotFoundError:
            return default
        except (OSError, json.JSONDecodeError) as e:
            logger.error("Cannot read %s: %s", path, e)
            return default

    async def _write_json(self, path: Path, data: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        async with aiofiles.open(tmp, "w", encoding="utf-8") as f:
            await f.write(json.dumps(data, ensure_ascii=False, indent=2))
        os.replace(tmp, path)  # атомарно: файл не остаётся полузаписанным

    # ----------------------------------------------------------------- storage
    async def _subscribe(self, chat_id: int) -> None:
        async with self._file_lock:
            chats = await self._read_json(self.subscribers_path, [])
            if chat_id not in chats:
                await self._write_json(self.subscribers_path, chats + [chat_id])

    async def _unsubscribe(self, chat_id: int) -> None:
        async with self._file_lock:
            chats = await self._read_json(self.subscribers_path, [])
            if chat_id in chats:
                await self._write_json(self.subscribers_path, [c for c in chats if c != chat_id])

    async def _mark_sent(self, chat_id: int, listing: dict[str, Any]) -> None:
        async with self._file_lock:
            sent = await self._read_json(self.sent_path, {})
            sent.setdefault(str(chat_id), {})[listing_key(str(listing["id"]))] = listing
            await self._write_json(self.sent_path, sent)

    async def _get_sent(self, chat_id: int, key: str) -> dict[str, Any] | None:
        async with self._file_lock:
            sent = await self._read_json(self.sent_path, {})
        return sent.get(str(chat_id), {}).get(key)

    async def _add_favorite(self, chat_id: int, listing: dict[str, Any]) -> bool:
        """True — добавлено, False — уже было в избранном."""
        async with self._file_lock:
            favorites = await self._read_json(self.favorites_path, [])
            if any(f.get("chat_id") == chat_id and f.get("id") == listing["id"] for f in favorites):
                return False
            favorites.append(
                {**listing, "chat_id": chat_id, "added_at": datetime.now(timezone.utc).isoformat()}
            )
            await self._write_json(self.favorites_path, favorites)
            return True

    async def _append_preference(self, reason: str) -> None:
        """Одна причина — одна строка; файл потом подмешивается в промпт Аналитика."""
        async with self._file_lock:
            self.preferences_path.parent.mkdir(parents=True, exist_ok=True)
            async with aiofiles.open(self.preferences_path, "a", encoding="utf-8") as f:
                await f.write(f"- {reason}\n")

    async def _save_criteria(self, category: str, line: str) -> None:
        """Сохраняет критерии категории в user_preferences.txt.

        Заменяет прежнюю строку этой же категории (в том числе старого формата); критерии других
        категорий и причины отказов ("- ...") остаются. Критерии идут первыми, причины — после них.
        """
        label = CATEGORY_LABELS[category]
        async with self._file_lock:
            self.preferences_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                async with aiofiles.open(self.preferences_path, encoding="utf-8") as f:
                    old_lines = [ln for ln in (await f.read()).splitlines() if ln.strip()]
            except FileNotFoundError:
                old_lines = []
            criteria = [ln for ln in old_lines if is_criteria_line(ln) and criteria_category(ln) != label]
            reasons = [ln for ln in old_lines if not is_criteria_line(ln)]
            lines = criteria + [line] + reasons
            tmp = self.preferences_path.with_suffix(".txt.tmp")
            async with aiofiles.open(tmp, "w", encoding="utf-8") as f:
                await f.write("\n".join(lines) + "\n")
            os.replace(tmp, self.preferences_path)

    async def _active_category(self) -> str | None:
        """Категория, которую пользователь ищет сейчас: из последней строки критериев (None — не задана)."""
        async with self._file_lock:
            try:
                async with aiofiles.open(self.preferences_path, encoding="utf-8") as f:
                    return active_category(await f.read())
            except FileNotFoundError:
                return None
            except OSError as e:
                logger.warning("Cannot read %s: %s", self.preferences_path, e)
                return None

    async def _listings_for_user(self) -> tuple[list[dict[str, Any]], str | None]:
        """filtered_listings.json, оставленные только в категории пользователя, и сама категория."""
        listings = [l for l in await self._read_json(self.filtered_path, []) if isinstance(l, dict)]
        category = await self._active_category()
        return filter_by_category(listings, category), category

    # ------------------------------------------------------------ card sending
    async def _passes_checklist(self, listing: dict[str, Any]) -> bool:
        """Проверка карточки по чек-листу. Если сам контролёр недоступен — не блокируем отправку."""
        if self.checker is None:
            return True
        try:
            result = await self.checker.check(listing, render_card(listing, html_mode=False))
        except LLMError as e:
            logger.warning("[%s] checklist unavailable (%s); sending without check", listing["id"], e)
            return True
        if not result.passed:
            logger.warning("[%s] card NOT sent, failed checklist: %s", listing["id"], result.failed_items)
        return result.passed

    async def _send_card(self, bot: Bot, chat_id: int, listing: dict[str, Any]) -> bool:
        if not await self._passes_checklist(listing):
            return False

        text = render_card(listing)
        keyboard = card_keyboard(listing_key(str(listing["id"])))
        image_url = listing.get("image_url")
        try:
            sent_with_photo = False
            photo = None
            if isinstance(image_url, str) and image_url.startswith(("http://", "https://")):
                photo = image_url
            elif path := local_image_path(image_url):  # фото из data/images отправляется файлом
                photo = FSInputFile(path)
            if photo is not None:
                try:
                    if len(text) <= CAPTION_LIMIT:
                        await bot.send_photo(chat_id, photo, caption=text, reply_markup=keyboard)
                    else:
                        await bot.send_photo(chat_id, photo)
                        await bot.send_message(chat_id, text, reply_markup=keyboard)
                    sent_with_photo = True
                except TelegramBadRequest as e:  # Telegram не смог скачать фото по ссылке
                    logger.warning("[%s] photo not sent (%s); sending text only", listing["id"], e)
            if not sent_with_photo:
                await bot.send_message(chat_id, text, reply_markup=keyboard)
        except TelegramForbiddenError:
            logger.warning("chat %s blocked the bot; unsubscribing", chat_id)
            await self._unsubscribe(chat_id)
            return False
        except TelegramAPIError as e:
            logger.error("[%s] cannot send card to chat %s: %s", listing["id"], chat_id, e)
            return False

        await self._mark_sent(chat_id, listing)
        return True

    async def send_new_cards(self, bot: Bot, chat_id: int) -> int:
        """Отправляет карточки, которых этот чат ещё не получал. Возвращает число отправленных."""
        async with self._send_lock:
            listings, _ = await self._listings_for_user()  # только категория из /settings
            async with self._file_lock:
                already = set((await self._read_json(self.sent_path, {})).get(str(chat_id), {}))
            new = [
                item for item in listings
                if isinstance(item, dict) and "id" in item and listing_key(str(item["id"])) not in already
            ]
            new = sort_by_discount(new)  # самые выгодные (большая скидка к рынку) — первыми

            count = 0
            for item in new:
                if await self._send_card(bot, chat_id, item):
                    count += 1
            return count

    async def broadcast_new_cards(self, bot: Bot) -> None:
        """Рассылает новые карточки всем подписчикам (вызывается после работы Аналитика)."""
        async with self._file_lock:
            chats = await self._read_json(self.subscribers_path, [])
        for chat_id in chats:
            try:
                sent = await self.send_new_cards(bot, chat_id)
                logger.info("chat %s: %d new cards", chat_id, sent)
            except Exception:
                logger.exception("broadcast to chat %s failed", chat_id)

    # ---------------------------------------------------------------- handlers
    async def on_start(self, message: Message, state: FSMContext) -> None:
        await state.clear()
        await self._subscribe(message.chat.id)
        await message.answer(
            "Привет! Я присылаю подходящие объявления о недвижимости.\n"
            "Новые карточки приходят автоматически. /show — показать новые прямо сейчас.\n"
            "/settings — задать, что именно вы ищете.\n"
            "/text_search — описать поиск своими словами."
        )

    async def on_show(self, message: Message, bot: Bot, state: FSMContext) -> None:
        await state.clear()  # команда отменяет ожидание причины отказа и анкету
        await self._subscribe(message.chat.id)
        listings, category = await self._listings_for_user()  # только категория из /settings
        if not listings:
            if category:
                await message.answer(
                    f"В категории «{CATEGORY_LABELS[category]}» подходящих объявлений пока нет. "
                    "Сменить категорию можно в /settings."
                )
            else:
                await message.answer("Объявлений пока нет.")
            return
        await message.answer(build_market_report(listings))  # сначала сводка, потом карточки
        count = await self.send_new_cards(bot, message.chat.id)
        if count == 0:
            await message.answer("Новых карточек пока нет.")

    # -- /text_search: поиск по свободному тексту ----------------------------
    async def on_text_search(self, message: Message, state: FSMContext) -> None:
        await state.clear()
        await self._subscribe(message.chat.id)
        await state.set_state(TextSearchFlow.waiting_query)
        await message.answer(TEXT_SEARCH_PROMPT)

    async def on_text_search_query(self, message: Message, bot: Bot, state: FSMContext) -> None:
        query = " ".join((message.text or "").split())[:MAX_QUERY_LENGTH]
        if not query:
            return
        await state.clear()
        try:
            parsed = await parse_search_query(self.hub, query)  # текст -> JSON (LLM)
        except LLMError as e:
            logger.warning("text search: cannot parse %r: %s", query, e)
            await message.answer("Не получилось разобрать запрос. Попробуй ещё раз: /text_search")
            return
        if parsed.off_topic:
            await message.answer(OFF_TOPIC_REPLY)
            return
        if parsed.conflict:
            await message.answer(
                f"Не могу искать: условия исключают друг друга ({html.escape(parsed.conflict)}). "
                "Уточни, что именно нужно: /text_search"
            )
            return
        params = parsed.params
        if params is None:
            await message.answer("Не понял, что искать. Назови город, комнаты, цену или балкон: /text_search")
            return

        line = build_search_line(params)
        await self._save_criteria(params.category, line)  # строка становится последней = активной
        notes = [f"Понял так: {html.escape(line)}"]
        if parsed.district:
            notes.append(f"Район («{html.escape(parsed.district)}») не фильтрую: в объявлениях нет такого поля.")
        if params.price_max is None:
            notes.append("Бюджет не указан, поэтому цену не ограничиваю. Можно уточнить, например: «до 50 млн».")
        notes.append("Ищу, это может занять пару минут…")
        await message.answer("\n".join(notes))
        await self._run_search(message, bot, params)

    async def _run_search(self, message: Message, bot: Bot, params: SearchParams) -> None:
        """Обновляет объявления и показывает подходящие под запрос (в том числе уже присланные раньше)."""
        if self.refresh is not None:
            try:
                await asyncio.wait_for(self.refresh(), SEARCH_REFRESH_TIMEOUT)
            except Exception:  # в том числе таймаут
                logger.exception("text search: refresh failed")
                await message.answer("Не удалось обновить объявления, ищу среди ранее найденных.")

        listings, _ = await self._listings_for_user()
        found = sort_by_discount([item for item in listings if "id" in item and matches_query(item, params)])
        if not found:
            await message.answer(await self._explain_empty(params))
            return
        await message.answer(build_market_report(found))
        async with self._send_lock:
            sent = 0
            for item in found:
                if await self._send_card(bot, message.chat.id, item):
                    sent += 1
        if sent == 0:
            await message.answer("Объявления нашлись, но карточки не прошли проверку перед отправкой.")

    async def _explain_empty(self, params: SearchParams) -> str:
        """Почему ничего не нашлось. Считается кодом по собранным объявлениям, модель не участвует."""
        reply = "По этому запросу подходящих объявлений пока нет."
        raw = [item for item in await self._read_json(self.raw_path, []) if isinstance(item, dict)]
        if not raw:
            return reply
        without_budget = replace(params, price_max=None)
        candidates = [
            item for item in raw if matches_query(item, without_budget) and _number(item.get("price"))
        ]
        if not candidates:
            return f"{reply} В базе нет объявлений с такими параметрами ни по какой цене."
        in_budget = [i for i in candidates if params.price_max is None or i["price"] <= params.price_max]
        if not in_budget:
            return (
                f"{reply} За {format_price(params.price_max)} с такими параметрами в базе ничего нет: "
                f"самое дешёвое объявление стоит {format_price(min(i['price'] for i in candidates))}."
            )
        return (
            f"{reply} Объявлений с такими параметрами в базе: {len(in_budget)}, но они не прошли проверку "
            "(низкий рейтинг: например, текст расходится с фото)."
        )

    # -- /settings: анкета ---------------------------------------------------
    async def on_settings(self, message: Message, state: FSMContext) -> None:
        await state.clear()
        await state.set_state(SettingsFlow.step)
        await state.update_data(answers={}, idx=0)
        await self._ask(message, state)

    async def _ask(self, target: Message, state: FSMContext) -> None:
        """Задаёт вопрос текущего шага с кнопками."""
        data = await state.get_data()
        idx = data["idx"]
        step = steps_for(data["answers"])[idx]
        await target.answer(step.question, reply_markup=step_keyboard(step, idx))

    async def _apply_answer(self, target: Message, state: FSMContext, value: str | None) -> None:
        """Записывает ответ (None = пропуск) и переходит к следующему шагу или завершает анкету."""
        data = await state.get_data()
        answers, idx = dict(data["answers"]), data["idx"]
        answers[steps_for(answers)[idx].key] = value
        idx += 1
        if idx >= len(steps_for(answers)):  # шаги пересчитываются: ответ мог добавить новые
            line = build_criteria_line(answers)
            await self._save_criteria(answers["category"], line)
            await state.clear()
            await target.answer(f"Сохранил: {line}")
            return
        await state.update_data(answers=answers, idx=idx)
        await self._ask(target, state)

    async def _go_back(self, target: Message, state: FSMContext) -> None:
        data = await state.get_data()
        if data["idx"] > 0:
            await state.update_data(idx=data["idx"] - 1)
            await self._ask(target, state)

    async def on_settings_button(self, callback: CallbackQuery, state: FSMContext) -> None:
        if not isinstance(callback.message, Message) or not callback.data:
            await callback.answer()
            return
        _, step_key, action = callback.data.split(":", 2)
        data = await state.get_data()
        steps = steps_for(data.get("answers", {}))
        idx = data.get("idx", 0)
        if idx >= len(steps) or steps[idx].key != step_key:  # кнопка от прошлого шага
            await callback.answer("Эта кнопка уже неактуальна")
            await self._remove_buttons(callback)
            return
        step = steps[idx]

        if action == "__back":
            if idx == 0:
                await callback.answer()
                return
            await callback.answer()
            await self._remove_buttons(callback)
            await self._go_back(callback.message, state)
        elif action == "__skip":
            if not step.can_skip:
                await callback.answer("Этот шаг пропустить нельзя", show_alert=True)
                return
            await callback.answer()
            await self._remove_buttons(callback)
            await self._apply_answer(callback.message, state, None)
        elif step.kind in CHOICE_KINDS and action in SETTINGS_OPTIONS[step.key]:
            await callback.answer()
            await self._remove_buttons(callback)
            await self._apply_answer(callback.message, state, action)
        else:
            await callback.answer()

    async def on_settings_text(self, message: Message, state: FSMContext) -> None:
        """Ответ текстом: число, название города или подпись кнопки («кирпич»)."""
        data = await state.get_data()
        steps = steps_for(data.get("answers", {}))
        idx = data.get("idx", 0)
        if idx >= len(steps):
            return
        step, text = steps[idx], message.text or ""

        if step.kind == "number":
            value = parse_area(text)
            error = "Введите число, например: 50"
        elif step.kind == "number_choice":  # кнопка с числом или своё число (год: 1960, 1995, ...)
            value = parse_year(text)
            error = f"Введите год числом от {MIN_YEAR} до {MAX_YEAR}, например: 1985"
        elif step.kind == "text":
            value = clean_city_name(text)
            error = "Введите название города буквами"
        else:
            value = match_option(step.key, text)
            error = "Выберите вариант кнопкой ниже"

        if value is None:
            await message.answer(error, reply_markup=step_keyboard(step, idx))
            return
        await self._apply_answer(message, state, value)

    @staticmethod
    async def _remove_buttons(callback: CallbackQuery) -> None:
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass  # сообщение устарело или кнопки уже убраны

    # -- карточки ------------------------------------------------------------
    async def on_favorite(self, callback: CallbackQuery) -> None:
        if not isinstance(callback.message, Message) or not callback.data:
            await callback.answer()
            return
        chat_id = callback.message.chat.id
        listing = await self._get_sent(chat_id, callback.data.split(":", 1)[1])
        if listing is None:
            await callback.answer("Объявление не найдено", show_alert=True)
            return
        added = await self._add_favorite(chat_id, listing)
        await callback.answer("Добавлено в избранное ⭐" if added else "Уже в избранном")
        await self._remove_buttons(callback)

    async def on_reject(self, callback: CallbackQuery, state: FSMContext) -> None:
        if not isinstance(callback.message, Message):
            await callback.answer()
            return
        await callback.answer()
        await self._remove_buttons(callback)
        await state.set_state(RejectFlow.waiting_reason)
        await state.update_data(rejected_key=(callback.data or "").split(":", 1)[-1])  # какую карточку отклонили
        await callback.message.answer(REJECT_PROMPT)

    async def on_reject_reason(self, message: Message, state: FSMContext) -> None:
        reason = " ".join((message.text or "").split())[:MAX_REASON_LENGTH]
        if not reason:
            return
        data = await state.get_data()
        await self._append_preference(reason)
        await state.clear()

        # Отказ от карточки не той категории, которую ищет пользователь: говорим, что такого больше не будет
        # (это правда: /show и рассылка отдают только категорию из последней строки критериев).
        rejected = await self._get_sent(message.chat.id, data.get("rejected_key") or "")
        rejected_category = rejected.get("category") if rejected else None
        searched = await self._active_category()
        if searched and rejected_category in CATEGORY_REJECT_NAMES and rejected_category != searched:
            await message.answer(
                f"Понял, больше не буду присылать {CATEGORY_REJECT_NAMES[rejected_category]}. Записал ваш отказ."
            )
            return
        await message.answer(f"Записал: «{reason}». Спасибо!")
