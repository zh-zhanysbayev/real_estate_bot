"""Загрузка config/settings.json с безопасными значениями по умолчанию."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SETTINGS_PATH = PROJECT_ROOT / "config" / "settings.json"

DEFAULT_SETTINGS: dict[str, Any] = {
    "min_rating": 6,  # объявления с рейтингом ниже отсеиваются
    "scan_interval_hours": 6,  # период запуска Сканер -> Аналитик
    "checklist_enabled": True,  # проверять карточки по prompts/skill_checklist.md
}


def load_settings(path: Path = SETTINGS_PATH) -> dict[str, Any]:
    """Читает настройки; недостающие ключи берутся из DEFAULT_SETTINGS."""
    settings = dict(DEFAULT_SETTINGS)
    try:
        with open(path, encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise ValueError("settings.json must contain a JSON object")
        settings.update(loaded)
    except (OSError, ValueError) as e:  # JSONDecodeError — подкласс ValueError
        logger.error("Cannot load %s (%s); using defaults", path, e)
    return settings
