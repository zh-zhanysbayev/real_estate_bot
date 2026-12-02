"""Проверка карточки перед отправкой по чек-листу prompts/skill_checklist.md."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.categories import LISTING_FIELDS_FOR_LLM
from core.llm import LLMError, LLMHub, extract_json_object

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CHECKLIST_PATH = PROJECT_ROOT / "prompts" / "skill_checklist.md"

OUTPUT_FORMAT_INSTRUCTIONS = """\
# Формат ответа (строго)

Сначала пройди чек-лист по пунктам в теге <размышление>...</размышление>.
Затем выдай итог в теге <json>...</json>.

Верни только JSON, без лишнего текста: внутри тега <json> один JSON-объект \
без markdown-обёрток, а вне двух тегов ничего писать не нужно.

{
  "passed": <true, если все пункты пройдены, иначе false>,
  "failed_items": ["<номер и краткая суть проваленного пункта>"]
}

Если всё в порядке, "failed_items" — пустой массив [].
"""


@dataclass
class CheckResult:
    passed: bool
    failed_items: list[str] = field(default_factory=list)


class CardChecker:
    """LLM-контролёр: сверяет текст карточки с исходным объявлением по чек-листу."""

    def __init__(self, hub: LLMHub, checklist_path: Path = CHECKLIST_PATH) -> None:
        self.hub = hub
        checklist = checklist_path.read_text(encoding="utf-8").strip()
        self._system_prompt = f"{checklist}\n\n{OUTPUT_FORMAT_INSTRUCTIONS}"

    async def check(self, listing: dict[str, Any], card_text: str) -> CheckResult:
        """Возвращает результат проверки. Если проверить не удалось — бросает LLMError."""
        # Те же поля, что видел Аналитик (в том числе город, который выводится в карточке).
        source = {k: listing[k] for k in LISTING_FIELDS_FOR_LLM if listing.get(k) is not None}
        user = (
            "Исходное объявление:\n"
            + json.dumps(source, ensure_ascii=False, indent=2)
            + "\n\nТекст карточки:\n"
            + card_text
        )
        messages = [
            {"role": "system", "content": self._system_prompt},
            {"role": "user", "content": user},
        ]
        model_cfg = self.hub.resolve("checker")
        data = extract_json_object(await self.hub.complete(model_cfg, messages))

        passed, failed = data.get("passed"), data.get("failed_items")
        if not isinstance(passed, bool):
            raise LLMError(f"'passed' is not a boolean: {passed!r}")
        if not isinstance(failed, list) or not all(isinstance(i, str) for i in failed):
            raise LLMError("'failed_items' is not a list of strings")
        # Если модель противоречит себе (passed=true, но пункты перечислены), считаем карточку проваленной.
        return CheckResult(passed=passed and not failed, failed_items=failed)
