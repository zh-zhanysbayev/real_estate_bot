"""Агент 1 — Сканер объявлений.

Сейчас работает в режиме генерации тестовых данных: создаёт 5 объявлений
(2 квартиры, дом, участок, коммерция) и сохраняет их в data/raw_listings.json.
Реальные источники (сайты через Playwright, Instagram) подключаются позже
без изменения формата выходного файла.

Запуск:  python -m agents.scraper
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

import aiofiles

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
RAW_LISTINGS_PATH = PROJECT_ROOT / "data" / "raw_listings.json"

Category = Literal["apartment", "house", "land", "commercial", "garage"]


class Listing(TypedDict):
    id: str
    category: Category  # ключ для выбора промпта и модели
    price: int  # цена объекта, целое число
    title: str
    description: str
    image_url: str
    material: NotRequired[str]  # материал дома (пока только у квартир): Кирпич, Панель, Монолит...


# --------------------------------------------------------------------------- #
# Тестовые данные
# --------------------------------------------------------------------------- #
def generate_test_listings() -> list[Listing]:
    """Возвращает 5 тестовых объявлений: 2 квартиры, дом, участок, коммерция.

    Часть данных намеренно не указана в описаниях (например, категория земель
    у участка), чтобы проверять, что аналитик не выдумывает факты.
    """
    return [
        {
            "id": "test-apt-001",
            "category": "apartment",
            "price": 125_000,
            "title": "2-комнатная квартира, 54 м², 5/9 этаж",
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
            "price": 89_500,
            "title": "1-комнатная квартира, 1 этаж, требуется ремонт",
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
            "price": 210_000,
            "title": "Кирпичный дом 140 м² на участке 8 соток",
            "description": (
                "Двухэтажный кирпичный дом 140 м², построен в 2012 году, участок 8 соток. "
                "Центральная вода и электричество, отопление газовым котлом. "
                "Гараж на одну машину, во дворе беседка. Состояние хорошее, "
                "в доме можно жить сразу."
            ),
            "image_url": "https://picsum.photos/seed/house001/800/600",
        },
        {
            "id": "test-land-001",
            "category": "land",
            "price": 35_000,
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
            "price": 340_000,
            "title": "Торговое помещение 75 м² на первой линии",
            "description": (
                "Торговое помещение 75 м² на первом этаже жилого дома, первая линия, "
                "отдельный вход, витринные окна. Сдаётся в аренду, арендатор — продуктовый магазин. "
                "Размер арендной платы в объявлении не указан."
            ),
            "image_url": "https://picsum.photos/seed/com001/800/600",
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


async def run_scanner() -> list[Listing]:
    """Точка входа агента: собирает объявления и сохраняет их в raw_listings.json."""
    listings = generate_test_listings()
    await save_listings(listings)
    return listings


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    result = asyncio.run(run_scanner())
    print(f"Готово: сохранено {len(result)} объявлений -> {RAW_LISTINGS_PATH}")
