"""Агент 3 — Куратор (Telegram, aiogram 3).

Берёт data/filtered_listings.json, проверяет каждую карточку по чек-листу
(prompts/skill_checklist.md) и присылает её пользователю с кнопками:
  ✅ В избранное  -> data/favorites.json
  ❌ Отклонить    -> бот спрашивает причину -> data/user_preferences.txt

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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiofiles
from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from core.categories import CATEGORY_LABELS
from core.checklist import CardChecker
from core.llm import LLMError, LLMHub
from core.settings import load_settings

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"

CAPTION_LIMIT = 1024  # лимит подписи к фото в Telegram
MAX_REASON_LENGTH = 300

REJECT_PROMPT = "Почему отклонили? Напиши причину (например: 'нет балкона', 'первый этаж')"


class RejectFlow(StatesGroup):
    waiting_reason = State()


class SettingsFlow(StatesGroup):
    category = State()
    material = State()  # только для квартиры
    area = State()
    balcony = State()  # только для квартиры
    bathroom = State()  # только для квартиры


# Варианты ответов в диалоге /settings. Ключ идёт в callback_data, подпись — на кнопке и в файле.
SETTINGS_OPTIONS: dict[str, dict[str, str]] = {
    "category": CATEGORY_LABELS,
    "material": {
        "brick": "Кирпич",
        "panel": "Панель",
        "monolith": "Монолит",
        "block": "Блок",
        "wood": "Дерево",
        "any": "Не важно",
    },
}

# data/user_preferences.txt: по одной строке критериев на категорию ("Категория: Квартира. ...")
# и строки с причинами отказов ("- ..."). Старый формат без категории ("Минимальная площадь: ...")
# считается критериями квартиры и заменяется при её сохранении.
CATEGORY_LINE_PREFIX = "Категория:"
LEGACY_CRITERIA_PREFIX = "Минимальная площадь:"

_AREA_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(?:м2|м²|кв\.?\s*м\.?|m2)?")
_YES = {"да", "д", "yes", "y", "+", "нужен", "обязателен"}
_NO = {"нет", "н", "no", "n", "-", "не нужен", "не обязателен"}


def parse_area(text: str) -> str | None:
    """'50', '50 м2', '45,5' -> '50' / '45.5'; не число -> None."""
    match = _AREA_RE.fullmatch(text.strip().lower())
    if not match:
        return None
    value = float(match.group(1).replace(",", "."))
    return str(int(value)) if value.is_integer() else str(value)


def parse_yes_no(text: str) -> str | None:
    answer = text.strip().lower().rstrip("!. ")
    if answer in _YES:
        return "да"
    if answer in _NO:
        return "нет"
    return None


def options_keyboard(kind: str, per_row: int = 3) -> InlineKeyboardMarkup:
    """Кнопки вариантов из SETTINGS_OPTIONS[kind]; callback_data = 'set:<kind>:<key>'."""
    buttons = [
        InlineKeyboardButton(text=label, callback_data=f"set:{kind}:{key}")
        for key, label in SETTINGS_OPTIONS[kind].items()
    ]
    rows = [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def match_option(kind: str, text: str) -> str | None:
    """Ключ варианта по набранной подписи ('кирпич' -> 'brick'); если не нашли — None."""
    wanted = text.strip().casefold()
    return next((k for k, label in SETTINGS_OPTIONS[kind].items() if label.casefold() == wanted), None)


def build_criteria_line(data: dict[str, Any]) -> str:
    """Строка критериев для user_preferences.txt.

    Квартира: "Категория: Квартира. Материал: Монолит. Минимальная площадь: 50. Балкон: да. Раздельный санузел: да."
    Остальные категории: "Категория: Дом. Минимальная площадь: 100."
    """
    category = data["category"]
    parts = [f"{CATEGORY_LINE_PREFIX} {CATEGORY_LABELS[category]}"]
    if category == "apartment":
        parts.append(f"Материал: {SETTINGS_OPTIONS['material'][data['material']]}")
    parts.append(f"Минимальная площадь: {data['area']}")
    if category == "apartment":
        parts.append(f"Балкон: {data['balcony']}")
        parts.append(f"Раздельный санузел: {data['bathroom']}")
    return ". ".join(parts) + "."


def listing_key(listing_id: str) -> str:
    """Ключ для callback_data (лимит Telegram — 64 байта вместе с префиксом 'fav:')."""
    return listing_id if len(listing_id.encode()) <= 56 else hashlib.sha1(listing_id.encode()).hexdigest()[:16]


def format_price(price: Any) -> str:
    if isinstance(price, bool) or not isinstance(price, (int, float)):
        return str(price) if price else "не указана"
    return f"{price:,.0f}".replace(",", " ")


def render_card(listing: dict[str, Any], *, html_mode: bool = True) -> str:
    """Текст карточки. html_mode=False — простой текст (его получает контролёр чек-листа)."""
    esc = html.escape if html_mode else (lambda s: s)
    title = esc(str(listing.get("title") or "Без названия"))
    summary = esc(str(listing.get("reasoning_summary") or "")[:1500])
    flags = [esc(str(f)) for f in (listing.get("flags") or [])]

    layout = listing.get("layout_analysis")  # есть только если анализировалось фото

    lines = [
        f"📌 <b>{title}</b>" if html_mode else f"📌 {title}",
        f"💰 Цена: {esc(format_price(listing.get('price')))}",
        f"⭐ Рейтинг: {listing.get('rating')}/10",
    ]
    if isinstance(layout, str) and layout.strip():
        label = "<b>Планировка:</b>" if html_mode else "Планировка:"
        lines.append(f"🏠 {label} {esc(layout.strip())}")
    lines += ["", summary]
    if flags:
        lines += ["", "⚠️ <b>Флаги:</b>" if html_mode else "⚠️ Флаги:"]
        lines += [f"• {f}" for f in flags]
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
    ) -> None:
        self.settings = settings or load_settings()
        self.hub = hub or LLMHub()
        self.checker = checker or (CardChecker(self.hub) if self.settings["checklist_enabled"] else None)

        self.filtered_path = data_dir / "filtered_listings.json"
        self.favorites_path = data_dir / "favorites.json"
        self.preferences_path = data_dir / "user_preferences.txt"
        self.sent_path = data_dir / "sent_listings.json"
        self.subscribers_path = data_dir / "subscribers.json"

        self._file_lock = asyncio.Lock()  # все чтения-записи файлов состояния
        self._send_lock = asyncio.Lock()  # один рассыльщик за раз (нет дублей при /show во время рассылки)

        self.router = Router(name="manager")
        self.router.message.register(self.on_start, CommandStart())
        self.router.message.register(self.on_show, Command("show"))
        self.router.message.register(self.on_settings, Command("settings"))
        self.router.callback_query.register(self.on_favorite, F.data.startswith("fav:"))
        self.router.callback_query.register(self.on_reject, F.data.startswith("rej:"))
        # Ответы в диалогах: команды (/show, /start, ...) сюда не попадают и отменяют диалог.
        not_command = ~F.text.startswith("/")
        self.router.message.register(self.on_reject_reason, RejectFlow.waiting_reason, F.text, not_command)
        self.router.callback_query.register(
            self.on_settings_category, SettingsFlow.category, F.data.startswith("set:category:")
        )
        self.router.callback_query.register(
            self.on_settings_material, SettingsFlow.material, F.data.startswith("set:material:")
        )
        # Если вместо кнопки пользователь набрал текст (например, "кирпич").
        self.router.message.register(self.on_settings_category_text, SettingsFlow.category, F.text, not_command)
        self.router.message.register(self.on_settings_material_text, SettingsFlow.material, F.text, not_command)
        self.router.message.register(self.on_settings_area, SettingsFlow.area, F.text, not_command)
        self.router.message.register(self.on_settings_balcony, SettingsFlow.balcony, F.text, not_command)
        self.router.message.register(self.on_settings_bathroom, SettingsFlow.bathroom, F.text, not_command)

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

        Заменяет прежнюю строку этой же категории; критерии других категорий и причины отказов
        ("- ...") остаются. Критерии идут первыми, причины отказов — после них.
        """
        own_prefix = f"{CATEGORY_LINE_PREFIX} {CATEGORY_LABELS[category]}."

        def is_criteria(ln: str) -> bool:
            return ln.startswith(CATEGORY_LINE_PREFIX) or ln.startswith(LEGACY_CRITERIA_PREFIX)

        def is_replaced(ln: str) -> bool:
            return ln.startswith(own_prefix) or (category == "apartment" and ln.startswith(LEGACY_CRITERIA_PREFIX))

        async with self._file_lock:
            self.preferences_path.parent.mkdir(parents=True, exist_ok=True)
            try:
                async with aiofiles.open(self.preferences_path, encoding="utf-8") as f:
                    old_lines = [ln for ln in (await f.read()).splitlines() if ln.strip()]
            except FileNotFoundError:
                old_lines = []
            criteria = [ln for ln in old_lines if is_criteria(ln) and not is_replaced(ln)] + [line]
            reasons = [ln for ln in old_lines if not is_criteria(ln)]
            lines = criteria + reasons
            tmp = self.preferences_path.with_suffix(".txt.tmp")
            async with aiofiles.open(tmp, "w", encoding="utf-8") as f:
                await f.write("\n".join(lines) + "\n")
            os.replace(tmp, self.preferences_path)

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
            if isinstance(image_url, str) and image_url.startswith(("http://", "https://")):
                try:
                    if len(text) <= CAPTION_LIMIT:
                        await bot.send_photo(chat_id, image_url, caption=text, reply_markup=keyboard)
                    else:
                        await bot.send_photo(chat_id, image_url)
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
            listings = await self._read_json(self.filtered_path, [])
            async with self._file_lock:
                already = set((await self._read_json(self.sent_path, {})).get(str(chat_id), {}))
            new = [
                item for item in listings
                if isinstance(item, dict) and "id" in item and listing_key(str(item["id"])) not in already
            ]
            new.sort(key=lambda item: item.get("rating", 0), reverse=True)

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
            "/settings — задать, что именно вы ищете."
        )

    async def on_show(self, message: Message, bot: Bot, state: FSMContext) -> None:
        await state.clear()  # команда отменяет ожидание причины отказа
        await self._subscribe(message.chat.id)
        count = await self.send_new_cards(bot, message.chat.id)
        if count == 0:
            await message.answer("Новых объявлений пока нет.")

    async def on_settings(self, message: Message, state: FSMContext) -> None:
        await state.clear()
        await state.set_state(SettingsFlow.category)
        await message.answer("Категория недвижимости?", reply_markup=options_keyboard("category"))

    async def _choose_category(self, target: Message, state: FSMContext, key: str) -> None:
        await state.update_data(category=key)
        if key == "apartment":  # ветка «Квартира»: материал -> площадь -> балкон -> санузел
            await state.set_state(SettingsFlow.material)
            await target.answer("Материал дома?", reply_markup=options_keyboard("material"))
        else:  # остальные категории: только минимальная площадь
            await state.set_state(SettingsFlow.area)
            await target.answer("Минимальная площадь (м2)?")

    async def _choose_material(self, target: Message, state: FSMContext, key: str) -> None:
        await state.update_data(material=key)
        await state.set_state(SettingsFlow.area)
        await target.answer("Минимальная площадь (м2)?")

    async def on_settings_category(self, callback: CallbackQuery, state: FSMContext) -> None:
        key = (callback.data or "").split(":", 2)[-1]
        if key not in SETTINGS_OPTIONS["category"] or not isinstance(callback.message, Message):
            await callback.answer()
            return
        await callback.answer()
        await self._remove_buttons(callback)
        await self._choose_category(callback.message, state, key)

    async def on_settings_material(self, callback: CallbackQuery, state: FSMContext) -> None:
        key = (callback.data or "").split(":", 2)[-1]
        if key not in SETTINGS_OPTIONS["material"] or not isinstance(callback.message, Message):
            await callback.answer()
            return
        await callback.answer()
        await self._remove_buttons(callback)
        await self._choose_material(callback.message, state, key)

    async def on_settings_category_text(self, message: Message, state: FSMContext) -> None:
        key = match_option("category", message.text or "")
        if key is None:
            await message.answer("Выберите категорию кнопкой ниже", reply_markup=options_keyboard("category"))
            return
        await self._choose_category(message, state, key)

    async def on_settings_material_text(self, message: Message, state: FSMContext) -> None:
        key = match_option("material", message.text or "")
        if key is None:
            await message.answer("Выберите материал кнопкой ниже", reply_markup=options_keyboard("material"))
            return
        await self._choose_material(message, state, key)

    async def _finish_settings(self, message: Message, state: FSMContext, data: dict[str, Any]) -> None:
        line = build_criteria_line(data)
        await self._save_criteria(data["category"], line)
        await state.clear()
        await message.answer(f"Сохранил: {line}")

    async def on_settings_area(self, message: Message, state: FSMContext) -> None:
        area = parse_area(message.text or "")
        if area is None:
            await message.answer("Введите число, например: 50")
            return
        await state.update_data(area=area)
        data = await state.get_data()
        if data.get("category") != "apartment":
            await self._finish_settings(message, state, data)
            return
        await state.set_state(SettingsFlow.balcony)
        await message.answer("Обязателен ли балкон (да/нет)?")

    async def on_settings_balcony(self, message: Message, state: FSMContext) -> None:
        answer = parse_yes_no(message.text or "")
        if answer is None:
            await message.answer("Ответьте «да» или «нет»")
            return
        await state.update_data(balcony=answer)
        await state.set_state(SettingsFlow.bathroom)
        await message.answer("Раздельный санузел (да/нет)?")

    async def on_settings_bathroom(self, message: Message, state: FSMContext) -> None:
        answer = parse_yes_no(message.text or "")
        if answer is None:
            await message.answer("Ответьте «да» или «нет»")
            return
        await state.update_data(bathroom=answer)
        await self._finish_settings(message, state, await state.get_data())

    @staticmethod
    async def _remove_buttons(callback: CallbackQuery) -> None:
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass  # сообщение устарело или кнопки уже убраны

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
        await callback.message.answer(REJECT_PROMPT)

    async def on_reject_reason(self, message: Message, state: FSMContext) -> None:
        reason = " ".join((message.text or "").split())[:MAX_REASON_LENGTH]
        if not reason:
            return
        await self._append_preference(reason)
        await state.clear()
        await message.answer(f"Записал: «{reason}». Спасибо!")
