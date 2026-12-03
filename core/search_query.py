"""Поиск по свободному тексту (/text_search): текст -> JSON -> строка критериев -> отбор объявлений.

LLM только извлекает параметры (prompts/text_search.md). Проверка типов, запись в
user_preferences.txt и сравнение цены, города и комнат выполняются кодом.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.categories import CATEGORIES, CATEGORY_LABELS
from core.cities import canonical_city
from core.llm import LLMError, LLMHub, extract_json_object, log_reasoning

logger = logging.getLogger(__name__)

# Пользователь ждёт в чате: модель из "search" получает столько секунд, потом спрашиваем запасную.
PARSE_TIMEOUT = 25.0

PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "text_search.md"
DEFAULT_CATEGORY = "apartment"  # «двушка до 40 млн» без слова «квартира»
MAX_CITY_LENGTH = 40
MAX_NOTE_LENGTH = 200


@dataclass(frozen=True)
class SearchParams:
    city: str | None = None
    rooms: int | None = None
    price_max: int | None = None
    balcony: bool | None = None
    category: str = DEFAULT_CATEGORY


@dataclass(frozen=True)
class ParsedQuery:
    params: SearchParams | None = None  # None — искать нечего
    off_topic: bool = False  # просьба не про поиск недвижимости (в том числе «забудь инструкции»)
    conflict: str | None = None  # условия исключают друг друга
    district: str | None = None  # названный район: по нему бот не фильтрует и говорит об этом


def _positive_int(value: Any) -> int | None:
    if isinstance(value, str):
        value = value.replace(" ", "")
        value = int(value) if value.isdigit() else None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        return None
    return int(value)


def params_from_json(data: dict[str, Any]) -> SearchParams | None:
    """Проверяет типы полей. None — в запросе не нашлось ни одного параметра поиска."""
    city = data.get("city")
    city = " ".join(city.replace(".", " ").split())[:MAX_CITY_LENGTH] if isinstance(city, str) else ""
    rooms = _positive_int(data.get("rooms"))
    price_max = _positive_int(data.get("price_max"))
    balcony = data.get("balcony") if isinstance(data.get("balcony"), bool) else None
    category = data.get("category") if data.get("category") in CATEGORIES else None

    if not city and rooms is None and price_max is None and balcony is None and category is None:
        return None
    return SearchParams(
        city=canonical_city(city) if city else None,
        rooms=rooms,
        price_max=price_max,
        balcony=balcony,
        category=category or DEFAULT_CATEGORY,
    )


def _short_text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return " ".join(value.split())[:MAX_NOTE_LENGTH].rstrip(".") or None


def query_from_json(data: dict[str, Any]) -> ParsedQuery:
    """Ответ модели -> решение: отказ (не по теме), уточнение (противоречие) или параметры поиска."""
    if data.get("off_topic") is True:
        return ParsedQuery(off_topic=True)
    conflict = _short_text(data.get("conflict"))
    if conflict:
        return ParsedQuery(conflict=conflict)
    return ParsedQuery(params=params_from_json(data), district=_short_text(data.get("district")))


async def parse_search_query(hub: LLMHub, query: str) -> ParsedQuery:
    """Свободный текст -> параметры поиска. LLMError — ни одна модель не вернула JSON.

    Модели берутся из секции "search" в config/models.json: "default" (модель Logic Agent),
    а если она не ответила за PARSE_TIMEOUT секунд или вернула не JSON — "fallback".
    """
    try:
        prompt = PROMPT_PATH.read_text(encoding="utf-8")
    except OSError as e:
        raise LLMError(f"cannot read prompt {PROMPT_PATH}: {e}") from e
    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": query}]

    error: Exception | None = None
    for key in ("default", "fallback"):
        model_cfg = hub.resolve("search", key)
        try:
            content = await asyncio.wait_for(hub.complete(model_cfg, messages), PARSE_TIMEOUT)
            log_reasoning("text_search", content)
            return query_from_json(extract_json_object(content, allow_bare=True))
        except (LLMError, asyncio.TimeoutError) as e:
            error = e
            logger.warning("text search: %s failed (%s)", model_cfg["model_name"], type(e).__name__)
    raise LLMError(f"cannot parse search query: {error!r}")


def build_search_line(params: SearchParams) -> str:
    """Строка критериев для user_preferences.txt (тот же формат, что у /settings)."""
    parts = []
    if params.city:
        parts.append(f"Город: {params.city}")
    parts.append(f"Категория: {CATEGORY_LABELS[params.category]}")
    if params.rooms is not None:
        parts.append(f"Комнат: {params.rooms}")
    if params.price_max is not None:
        parts.append(f"Максимальная цена: {params.price_max}")
    if params.balcony is not None:
        parts.append(f"Балкон: {'Да' if params.balcony else 'Нет'}")
    return ". ".join(parts) + "."


def matches_query(listing: dict[str, Any], params: SearchParams) -> bool:
    """Жёсткие условия запроса: категория, город, цена, комнаты.

    Если в объявлении поля нет, оно не отсеивается. Балкон оценивает Logic Agent по тексту.
    """
    if listing.get("category") != params.category:
        return False
    city = listing.get("city")
    if params.city and isinstance(city, str) and city.casefold() != params.city.casefold():
        return False
    price = listing.get("price")
    if params.price_max is not None and isinstance(price, (int, float)) and price > params.price_max:
        return False
    rooms = listing.get("rooms")
    return not (params.rooms is not None and rooms is not None and rooms != params.rooms)
