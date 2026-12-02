"""Формат data/user_preferences.txt и разбор его строк.

В файле лежат:
  - по одной строке критериев на категорию:
      "Город: Алматы. Категория: Дом. Тип: Дача. Состояние: Свежий ремонт. Отопление: Газ."
  - строки с причинами отказов: "- нет балкона"
Старые форматы тоже понимаются: "Категория: Квартира. ..." (без города) и
"Минимальная площадь: 50. ..." (считается критериями квартиры).
"""

from __future__ import annotations

import re

from core.categories import CATEGORY_LABELS

CRITERIA_PREFIXES = ("Город:", "Категория:", "Минимальная площадь:")
_LEGACY_APARTMENT_PREFIX = "Минимальная площадь:"
_CATEGORY_RE = re.compile(r"Категория: ([^.]+)\.")
_CITY_RE = re.compile(r"^Город: ([^.]+)\.")


def is_criteria_line(line: str) -> bool:
    return line.startswith(CRITERIA_PREFIXES)


def criteria_category(line: str) -> str | None:
    """Название категории в строке критериев ('Квартира') или None, если это не строка критериев."""
    if line.startswith(_LEGACY_APARTMENT_PREFIX):
        return CATEGORY_LABELS["apartment"]
    if not is_criteria_line(line):
        return None
    match = _CATEGORY_RE.search(line)
    return match.group(1) if match else None


def filter_for_category(text: str, category: str) -> str:
    """Оставляет причины отказов и критерии только своей категории (критерии дома не влияют на квартиру)."""
    own = CATEGORY_LABELS.get(category)
    kept = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if is_criteria_line(line) and criteria_category(line) != own:
            continue
        kept.append(line)
    return "\n".join(kept)


def cities_from_text(text: str) -> list[str]:
    """Города из строк критериев без повторов, в порядке появления."""
    cities: list[str] = []
    for line in text.splitlines():
        match = _CITY_RE.match(line.strip())
        if match and match.group(1) not in cities:
            cities.append(match.group(1))
    return cities
