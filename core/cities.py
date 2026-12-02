"""Города Казахстана: центры (для тестовых данных) и ссылки на 2ГИС."""

from __future__ import annotations

from typing import Any

# Ключ — название города, как оно хранится в объявлениях и в предпочтениях.
# slug — часть адреса на 2gis.kz; lat/lon — центр города.
CITY_INFO: dict[str, dict[str, Any]] = {
    "Алматы": {"slug": "almaty", "lat": 43.2389, "lon": 76.8897},
    "Астана": {"slug": "astana", "lat": 51.1694, "lon": 71.4491},
    "Шымкент": {"slug": "shymkent", "lat": 42.3417, "lon": 69.5901},
    "Караганда": {"slug": "karaganda", "lat": 49.8047, "lon": 73.1094},
}


def canonical_city(name: str) -> str:
    """'алматы' -> 'Алматы'; неизвестный город приводится к виду 'Усть-Каменогорск'."""
    wanted = name.strip().casefold()
    return next((city for city in CITY_INFO if city.casefold() == wanted), name.strip().title())


def twogis_url(city: Any, lat: Any = None, lon: Any = None) -> str | None:
    """Ссылка на 2ГИС для города объявления; для неизвестного города — None.

    С координатами открывает карту на точке объекта: https://2gis.kz/almaty?m=76.92,43.22/16
    Без координат — карту города: https://2gis.kz/almaty
    """
    info = CITY_INFO.get(city) if isinstance(city, str) else None
    if info is None:
        return None
    url = f"https://2gis.kz/{info['slug']}"
    numeric = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (lat, lon))
    if numeric:
        url += f"?m={lon:.6f},{lat:.6f}/16"
    return url
