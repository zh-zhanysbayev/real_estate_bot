"""Точка входа: Telegram-бот (aiogram polling) + планировщик (apscheduler).

Раз в scan_interval_hours (config/settings.json, по умолчанию 6) запускается конвейер:
    Сканер -> Аналитик -> рассылка новых карточек подписчикам.

Запуск:
    python main.py          # первый конвейер через scan_interval_hours
    python main.py --now    # и сразу один прогон конвейера при старте
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv

from agents.analyst import Analyst
from agents.manager import Manager
from agents.scraper import run_scanner
from core.llm import LLMHub
from core.settings import load_settings

logger = logging.getLogger("main")

PROJECT_ROOT = Path(__file__).resolve().parent


_refresh_lock = asyncio.Lock()  # плановый прогон и /text_search не должны писать файлы одновременно


async def refresh_listings(analyst: Analyst) -> None:
    """Сканер -> Аналитик (без рассылки)."""
    async with _refresh_lock:
        await run_scanner()
        await analyst.process_listings()
        if analyst.last_run_failed:
            raise RuntimeError("no listing was analyzed (LLM unavailable)")


async def run_pipeline(analyst: Analyst, manager: Manager, bot: Bot) -> None:
    """Один прогон: Сканер -> Аналитик -> рассылка. Ошибка не должна останавливать планировщик."""
    logger.info("Pipeline started")
    try:
        await refresh_listings(analyst)
        await manager.broadcast_new_cards(bot)
    except Exception:
        logger.exception("Pipeline failed")
        return
    logger.info("Pipeline finished")


async def main(run_now: bool) -> None:
    load_dotenv(PROJECT_ROOT / ".env")
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if not token:
        sys.exit("TELEGRAM_BOT_TOKEN is not set (add it to .env)")

    settings = load_settings()
    hub = LLMHub()
    analyst = Analyst(hub, min_rating=settings["min_rating"])
    manager = Manager(hub, settings, refresh=lambda: refresh_listings(analyst))

    bot = Bot(token=token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(manager.router)

    scheduler = AsyncIOScheduler()
    job_options = {}
    if run_now:  # без next_run_time первый запуск будет через интервал
        job_options["next_run_time"] = datetime.now(timezone.utc)
    scheduler.add_job(
        run_pipeline,
        "interval",
        hours=settings["scan_interval_hours"],
        args=[analyst, manager, bot],
        id="pipeline",
        max_instances=1,  # не запускать новый прогон, пока идёт предыдущий
        coalesce=True,
        **job_options,
    )
    scheduler.start()
    logger.info(
        "Scheduler started: pipeline every %sh, min_rating=%s",
        settings["scan_interval_hours"],
        settings["min_rating"],
    )

    try:
        await dp.start_polling(bot)
    finally:
        scheduler.shutdown(wait=False)
        await bot.session.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        asyncio.run(main(run_now="--now" in sys.argv))
    except KeyboardInterrupt:
        logger.info("Stopped")
