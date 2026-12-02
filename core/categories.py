"""Единый список категорий недвижимости.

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
