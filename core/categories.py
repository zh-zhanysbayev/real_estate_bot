"""Единый список категорий недвижимости и полей объявления.

Ключ категории = имя файла промпта prompts/categories/{key}.md = ключ в config/models.json.
Новая категория: добавить сюда + создать файл промпта (модель при необходимости задать в models.json,
иначе используется "default").
"""

from __future__ import annotations

CATEGORY_LABELS: dict[str, str] = {
    "apartment": "Квартира",
    "house": "Дом",
    "land": "Участок",
    "commercial": "Коммерция",
    "garage": "Гараж",
}

CATEGORIES: tuple[str, ...] = tuple(CATEGORY_LABELS)

# Поля объявления, которые видят модели (Аналитик и контролёр чек-листа); пустые пропускаются.
# image_url передаётся отдельно, lat/lon нужны только для ссылки на карту.
LISTING_FIELDS_FOR_LLM: tuple[str, ...] = (
    "id",
    "category",
    "city",
    "price",
    "avg_market_price",
    "calculated_discount",
    "title",
    "description",
    "material",
    "rooms",
    "area",
    "kitchen_area",
    "floor",
    "floors_total",
    "year_built",
    "condition",
    "heating",
    "purpose",
)
