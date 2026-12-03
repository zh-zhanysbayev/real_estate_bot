"""Локальные фото объявлений из data/images/."""

from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
IMAGES_DIR = PROJECT_ROOT / "data" / "images"
IMAGE_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp"}


def local_image_path(ref: object) -> Path | None:
    """'data/images/x.jpg' -> путь к файлу; всё вне data/images, не картинки и ссылки -> None.

    Значение приходит из объявления, поэтому читать разрешено только файлы внутри data/images:
    иначе «фото» вида '.env' или '../..' ушло бы в модель и в Telegram.
    """
    if not isinstance(ref, str) or not ref.strip() or "://" in ref or ref.startswith("data:"):
        return None
    try:
        path = (PROJECT_ROOT / ref.strip()).resolve()
        if not path.is_relative_to(IMAGES_DIR.resolve()) or not path.is_file():
            return None
    except (OSError, ValueError):
        return None
    return path if path.suffix.lower() in IMAGE_TYPES else None
