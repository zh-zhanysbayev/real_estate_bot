"""Агент 1 — Сканер объявлений.

Сейчас работает в режиме генерации тестовых данных: создаёт 8 объявлений
(5 квартир, дом, участок, коммерция) из разных городов и сохраняет их в data/raw_listings.json.
Реальные источники (сайты через Playwright, Instagram) подключаются позже
без изменения формата выходного файла.

Города поиска берутся из data/user_preferences.txt (шаг «Город» в /settings).

Запуск:  python -m agents.scraper
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

import aiofiles

from core.preferences import cities_from_text

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_LISTINGS_PATH = PROJECT_ROOT / "data" / "raw_listings.json"
PREFERENCES_PATH = PROJECT_ROOT / "data" / "user_preferences.txt"

Category = Literal["apartment", "house", "land", "commercial", "garage"]


class Listing(TypedDict):
    id: str
    category: Category  # ключ для выбора промпта и модели
    city: str  # название города: Алматы, Астана, ...
    lat: float  # координаты объекта (для ссылки на карту 2ГИС)
    lon: float
    price: int  # цена объекта, целое число
    avg_market_price: NotRequired[int]  # средняя цена по рынку для такого же объекта
    title: str
    description: str
    image_url: str
    material: NotRequired[str]  # материал дома (пока только у квартир): Кирпич, Панель, Монолит...
    rooms: NotRequired[int]  # квартира: число комнат
    area: NotRequired[float]  # квартира: общая площадь, м²
    kitchen_area: NotRequired[float]  # квартира: площадь кухни, м²
    floor: NotRequired[int]  # квартира: этаж
    floors_total: NotRequired[int]  # квартира: этажей в доме
    year_built: NotRequired[int]  # квартира: год постройки дома
    condition: NotRequired[str]  # состояние (у домов): Свежий ремонт, Косметика, ...
    heating: NotRequired[str]  # отопление (у домов): Газ, Центральное, ...
    purpose: NotRequired[str]  # назначение (у коммерции): Магазин/Бутик, Офис, ...


# --------------------------------------------------------------------------- #
# Тестовые данные
# --------------------------------------------------------------------------- #
def generate_test_listings() -> list[Listing]:
    """Возвращает 8 тестовых объявлений: 6 из Алматы и 2 из Астаны.

    У каждого есть avg_market_price. Скидка к средней у разных объявлений разная, чтобы покрыть все
    статусы: 12.7%, 13.3%, 11.2% (супер), 6%, 6.7%, 9.1% (хорошая), 0% (рыночная), -6.7% (дорого).

    Города намеренно перемешаны, и фильтрации по городу пользователя здесь нет: так можно
    проверить, что Аналитик ставит рейтинг 1 объявлениям из «чужого» города. Часть данных
    тоже намеренно не указана (категория земель, аренда у коммерции, площадь у второй квартиры),
    чтобы проверять, что аналитик не выдумывает факты. Координаты приблизительные.
    """
    return [
        {
            "id": "test-apt-001",
            "category": "apartment",
            "city": "Алматы",
            "lat": 43.2280,
            "lon": 76.9286,
            "price": 48_000_000,
            "avg_market_price": 55_000_000,
            "title": "2-комнатная квартира, 54 м², 5/9 этаж",
            "rooms": 2,
            "description": (
                "Продаётся панельная 2-комнатная квартира в доме 1989 года. Площадь 54 м², "
                "5 этаж из 9. Свежий косметический ремонт, пластиковые окна, раздельный санузел. "
                "Во дворе детская площадка, рядом школа и остановка транспорта. "
                "Документы готовы к сделке."
            ),
            "image_url": "https://picsum.photos/seed/apt001/800/600",
            "material": "Панель",
        },
        {
            "id": "test-apt-002",
            "category": "apartment",
            "city": "Астана",
            "lat": 51.1282,
            "lon": 71.4304,
            "price": 26_000_000,
            "avg_market_price": 30_000_000,
            "title": "1-комнатная квартира, 1 этаж, требуется ремонт",
            "rooms": 1,
            "description": (
                "Продаётся однокомнатная квартира в кирпичном доме, первый этаж. Требуется полный ремонт. "
                "Площадь и год постройки дома в объявлении не указаны. "
                "Срочная продажа, торг уместен."
            ),
            "image_url": "https://picsum.photos/seed/apt002/800/600",
            "material": "Кирпич",
        },
        {
            "id": "test-house-001",
            "category": "house",
            "city": "Алматы",
            "lat": 43.1850,
            "lon": 76.9580,
            "price": 94_000_000,
            "avg_market_price": 100_000_000,
            "title": "Кирпичный дом 140 м² на участке 8 соток",
            "description": (
                "Двухэтажный кирпичный дом 140 м², построен в 2012 году, участок 8 соток. "
                "Центральная вода и электричество, отопление газовым котлом. "
                "Гараж на одну машину, во дворе беседка. Состояние хорошее, "
                "в доме можно жить сразу."
            ),
            "image_url": "https://picsum.photos/seed/house001/800/600",
            "material": "Кирпич",
            "condition": "Свежий ремонт",
            "heating": "Газ",
        },
        {
            "id": "test-land-001",
            "category": "land",
            "city": "Астана",
            "lat": 51.0850,
            "lon": 71.3600,
            "price": 18_000_000,
            "avg_market_price": 18_000_000,
            "title": "Земельный участок 10 соток",
            "description": (
                "Продаётся ровный участок 10 соток, подъезд по грунтовой дороге. "
                "Электричество рядом с границей участка. "
                "Категория земель и вид разрешённого использования не указаны."
            ),
            "image_url": "https://picsum.photos/seed/land001/800/600",
        },
        {
            "id": "test-com-001",
            "category": "commercial",
            "city": "Алматы",
            "lat": 43.2389,
            "lon": 76.9455,
            "price": 160_000_000,
            "avg_market_price": 150_000_000,
            "title": "Торговое помещение 75 м² на первой линии",
            "description": (
                "Торговое помещение 75 м² на первом этаже жилого дома, первая линия, "
                "отдельный вход, витринные окна. Сдаётся в аренду, арендатор — продуктовый магазин. "
                "Размер арендной платы в объявлении не указан."
            ),
            "image_url": "https://picsum.photos/seed/com001/800/600",
            "purpose": "Магазин/Бутик",
        },
        {
            # Тест связки Vision Agent + Logic Agent: «идеальное» по тексту объявление
            # (кирпич, 80 м², хорошая цена), но на фото панельный дом (Wikimedia Commons,
            # Tööstuse tänav, Таллин, CC BY-SA 4.0). Для фильтра «Кирпич» Logic Agent должен
            # снизить рейтинг и записать в flags «Фильтр: Кирпич. Фото: Панель».
            "id": "test-apt-003",
            "category": "apartment",
            "city": "Алматы",
            "lat": 43.2567,
            "lon": 76.9286,
            "price": 71_000_000,
            "avg_market_price": 80_000_000,
            "title": "3-комнатная квартира, 80 м², кирпичный дом",
            "rooms": 3,
            "description": (
                "Продаётся просторная 3-комнатная квартира 80 м² в кирпичном доме 2015 года, "
                "7 этаж из 10. Евроремонт, раздельный санузел, застеклённая лоджия, "
                "закрытый двор с парковкой, рядом школа, детский сад и парк. "
                "Документы готовы к сделке."
            ),
            "image_url": (
                "https://upload.wikimedia.org/wikipedia/commons/thumb/5/5f/"
                "T%C3%B6%C3%B6stuse_Street_%28Tallinn%29%2C_plattenbau_%282020-05-06%29.jpg/"
                "960px-T%C3%B6%C3%B6stuse_Street_%28Tallinn%29%2C_plattenbau_%282020-05-06%29.jpg"
            ),
            "material": "Кирпич",
        },
        {
            # «Идеальная» квартира: кирпич, изолированные комнаты, газовая плита, раздельный
            # санузел, два балкона, гардеробная. Фото кирпичного дома (Wikimedia Commons,
            # Bellevue Apartment Building, Madison, CC BY-SA 2.0). deal_group: standard.
            "id": "test-apt-004",
            "category": "apartment",
            "city": "Алматы",
            "lat": 43.2420,
            "lon": 76.9450,
            "price": 42_000_000,
            "avg_market_price": 45_000_000,
            "title": "2-комнатная квартира, 65 м², 3/5 этаж, кирпичный дом",
            "description": (
                "Продается 2-комнатная квартира. Комнаты изолированы, газовая плита, "
                "раздельный санузел. Два балкона (один в спальне, один на кухне). "
                "Имеется вместительная теплая гардеробная."
            ),
            "image_url": (
                "https://upload.wikimedia.org/wikipedia/commons/thumb/e/ee/"
                "Bellevue_Apartment_Building%2C_Wilson_Street_and_Pinckney_Street%2C_Madison%2C_WI_"
                "%2852745464310%29.jpg/960px-Bellevue_Apartment_Building%2C_Wilson_Street_and_"
                "Pinckney_Street%2C_Madison%2C_WI_%2852745464310%29.jpg"
            ),
            "material": "Кирпич",
            "rooms": 2,
            "area": 65,
            "kitchen_area": 9,
            "floor": 3,
            "floors_total": 5,
            "year_built": 1985,
        },
        {
            # «Кандидат в мониторинг»: по параметрам почти копия предыдущей, но дом 1972 года
            # (старше 1975). При фильтре «Год постройки от» новее Logic Agent должен не отсеять
            # её, а выдать deal_group = monitoring. Фото: тот же дом, другой ракурс.
            "id": "test-apt-005",
            "category": "apartment",
            "city": "Алматы",
            "lat": 43.2150,
            "lon": 76.8800,
            "price": 40_000_000,
            "avg_market_price": 44_000_000,
            "title": "2-комнатная квартира, 64 м², 4/4 этаж, кирпичный дом",
            "description": (
                "Квартира с изолированными комнатами, газовой плитой, раздельным санузлом "
                "и двумя балконами. Требует косметического ремонта."
            ),
            "image_url": (
                "https://upload.wikimedia.org/wikipedia/commons/thumb/6/6b/"
                "Bellevue_Apartment_Building%2C_Wilson_Street_and_Pinckney_Street%2C_Madison%2C_WI_"
                "%2852744531787%29.jpg/960px-Bellevue_Apartment_Building%2C_Wilson_Street_and_"
                "Pinckney_Street%2C_Madison%2C_WI_%2852744531787%29.jpg"
            ),
            "material": "Кирпич",
            "rooms": 2,
            "area": 64,
            "kitchen_area": 8.5,
            "floor": 4,
            "floors_total": 4,
            "year_built": 1972,
        },
    ]


# --------------------------------------------------------------------------- #
# Реальные источники (на будущее)
# --------------------------------------------------------------------------- #
async def fetch_page_html(url: str, *, headless: bool = True, timeout_ms: int = 30_000) -> str:
    """Загружает страницу через Playwright и возвращает отрендеренный HTML.

    Базовый строительный блок для будущих парсеров сайтов с объявлениями.
    Playwright импортируется лениво, чтобы генератор тестовых данных работал
    даже без установленных браузеров (`playwright install chromium`).
    """
    from playwright.async_api import async_playwright

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=headless)
        try:
            page = await browser.new_page()
            await page.goto(url, timeout=timeout_ms, wait_until="domcontentloaded")
            return await page.content()
        finally:
            await browser.close()


async def parse_instagram(profile_url: str) -> list[Listing]:
    """Заглушка: парсинг объявлений из Instagram (будет реализован позже)."""
    pass


# --------------------------------------------------------------------------- #
# Сохранение и запуск
# --------------------------------------------------------------------------- #
async def save_listings(listings: list[Listing], path: Path = RAW_LISTINGS_PATH) -> None:
    """Сохраняет объявления в JSON (UTF-8, кириллица читаемая)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(listings, ensure_ascii=False, indent=2)
    async with aiofiles.open(path, "w", encoding="utf-8") as f:
        await f.write(payload)
    logger.info("Saved %d listings to %s", len(listings), path)


async def load_search_cities(path: Path = PREFERENCES_PATH) -> list[str]:
    """Города, выбранные пользователем в /settings (пустой список, если предпочтений нет)."""
    try:
        async with aiofiles.open(path, encoding="utf-8") as f:
            return cities_from_text(await f.read())
    except FileNotFoundError:
        return []
    except OSError as e:
        logger.warning("Cannot read %s: %s", path, e)
        return []


async def run_scanner(cities: list[str] | None = None) -> list[Listing]:
    """Точка входа агента: собирает объявления и сохраняет их в raw_listings.json.

    cities — где искать; если не задано, берётся из предпочтений пользователя. Реальные
    источники будут использовать этот список как параметр поиска. Тестовый генератор его
    не применяет (см. generate_test_listings).
    """
    if cities is None:
        cities = await load_search_cities()
    logger.info("Scanner: search cities: %s", ", ".join(cities) if cities else "not set")

    listings = generate_test_listings()
    await save_listings(listings)
    return listings


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    result = asyncio.run(run_scanner())
    print(f"Готово: сохранено {len(result)} объявлений -> {RAW_LISTINGS_PATH}")
