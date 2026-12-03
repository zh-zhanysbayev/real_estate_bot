"""Общий слой работы с LLM: выбор модели из config/models.json, клиенты, разбор <json>.

Любой агент (Аналитик, Куратор и т.д.) берёт модель по паре (роль, категория):
    hub.resolve("analyst", "land")  ->  {"provider": ..., "model_name": ..., "api_key_env": ...}
Провайдеры работают через openai SDK, меняется только base_url.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from openai import AsyncOpenAI

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODELS_CONFIG_PATH = PROJECT_ROOT / "config" / "models.json"

# Жёсткий лимит ответа модели для всех запросов (защита от лимитов/расходов на бесплатных моделях).
MAX_TOKENS = 8000

# Внутри не допускается второй <json>: если модель упомянула "<json>" в рассуждении,
# совпадение начнётся с настоящего тега, а не с упоминания.
_JSON_TAG_RE = re.compile(r"<json>((?:(?!<json>).)*?)</json>", re.DOTALL | re.IGNORECASE)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)


class LLMError(Exception):
    """Любая проблема с моделью: конфиг, ключ, запрос, формат ответа."""


def _find_bare_json(text: str) -> str | None:
    """Последний JSON-объект в тексте без тегов (ответ вида «Верни только JSON»)."""
    decoder = json.JSONDecoder()
    found: str | None = None
    pos = text.find("{")
    while pos != -1:
        try:
            _, end = decoder.raw_decode(text, pos)
        except json.JSONDecodeError:
            pos = text.find("{", pos + 1)
            continue
        found = text[pos:end]
        pos = text.find("{", end)
    return found


def extract_json_object(text: str | None, allow_bare: bool = False) -> dict[str, Any]:
    """Достаёт JSON-объект из тега <json>...</json>; всё остальное (рассуждения) игнорируется.

    allow_bare=True — если тега нет, берётся последний JSON-объект из текста (в том числе
    в ```json-обёртке). Нужен агентам, которых просят вернуть «только JSON».
    """
    if not text:
        raise LLMError("empty response from model")
    matches = _JSON_TAG_RE.findall(text)
    if matches:
        raw = _CODE_FENCE_RE.sub("", matches[-1].strip())  # на случай ```json внутри тега
    else:
        raw = _find_bare_json(text) if allow_bare else None
        if raw is None:
            raise LLMError("no <json>...</json> block in response")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise LLMError(f"invalid JSON: {e}") from e
    if not isinstance(data, dict):
        raise LLMError("JSON is not an object")
    return data


def extract_tag(text: str, tag: str) -> str | None:
    """Содержимое последнего блока <tag>...</tag> или None, если блока нет."""
    pattern = rf"<{tag}>((?:(?!<{tag}>).)*?)</{tag}>"
    matches = re.findall(pattern, text, re.DOTALL | re.IGNORECASE)
    return matches[-1].strip() if matches else None


def log_reasoning(listing_id: str, content: str | None) -> None:
    """Печатает в консоль рассуждения модели из тега <размышление> (в данные и карточку они не попадают)."""
    text = extract_tag(content or "", "размышление")
    if text is None:
        logger.info("[%s] model returned no <размышление> block", listing_id)
        return
    message = f"=== REASONING [{listing_id}] ===\n{text}\n=================="
    try:
        print(message, flush=True)
    except UnicodeEncodeError:  # вывод перенаправлен в файл с узкой кодировкой (cp1251 не знает «²»)
        encoding = sys.stdout.encoding or "ascii"
        print(message.encode(encoding, errors="replace").decode(encoding), flush=True)


class LLMHub:
    """Читает models.json, кэширует клиентов и выполняет запросы к моделям."""

    def __init__(self, config_path: Path = MODELS_CONFIG_PATH, concurrency: int = 3) -> None:
        load_dotenv(PROJECT_ROOT / ".env")
        self._semaphore = asyncio.Semaphore(concurrency)
        self._clients: dict[tuple[str, str], AsyncOpenAI] = {}

        with open(config_path, encoding="utf-8") as f:
            config = json.load(f)
        self.providers: dict[str, dict[str, str]] = config["providers"]
        # Все остальные секции — роли ("analyst", "vision", "checker", ...).
        self.roles: dict[str, dict[str, dict[str, str]]] = {
            role: models for role, models in config.items() if role != "providers"
        }
        self._validate()

    def _validate(self) -> None:
        """Ошибки конфига ловим при старте, а не на середине обработки."""
        for role, models in self.roles.items():
            for key, cfg in models.items():
                for field in ("provider", "model_name", "api_key_env"):
                    if field not in cfg:
                        raise ValueError(f"models.json: {role}.{key} has no '{field}'")
                if cfg["provider"] not in self.providers:
                    raise ValueError(
                        f"models.json: {role}.{key} uses unknown provider '{cfg['provider']}'"
                    )

    def resolve(self, role: str, category: str = "default") -> dict[str, str]:
        """Настройки модели для роли и категории; нет отдельной — берётся "default"."""
        models = self.roles.get(role)
        if models is None:
            raise LLMError(f"models.json has no section '{role}'")
        cfg = models.get(category) or models.get("default")
        if cfg is None:
            raise LLMError(f"no model for {role}/{category} and no {role}/default")
        return cfg

    def _client(self, model_cfg: dict[str, str]) -> AsyncOpenAI:
        provider, key_env = model_cfg["provider"], model_cfg["api_key_env"]
        cache_key = (provider, key_env)
        if cache_key not in self._clients:
            api_key = os.getenv(key_env)
            if not api_key:
                raise LLMError(f"environment variable {key_env} is not set")
            self._clients[cache_key] = AsyncOpenAI(
                api_key=api_key,
                base_url=self.providers[provider]["base_url"],
                timeout=90.0,
                max_retries=2,
            )
        return self._clients[cache_key]

    async def complete(
        self, model_cfg: dict[str, str], messages: list[dict[str, Any]], temperature: float = 0
    ) -> str | None:
        """Один запрос chat.completions. Любой сбой превращается в LLMError."""
        client = self._client(model_cfg)
        async with self._semaphore:
            try:
                response = await client.chat.completions.create(
                    model=model_cfg["model_name"],
                    messages=messages,
                    temperature=temperature,
                    max_tokens=MAX_TOKENS,
                )
            except Exception as e:  # сеть, лимиты, неверный ключ, неизвестная модель и т.д.
                raise LLMError(f"LLM request failed: {type(e).__name__}: {e}") from e
        if not response.choices:
            return None
        choice = response.choices[0]
        if choice.finish_reason == "length":
            logger.warning(
                "%s: response cut off at max_tokens=%d, the <json> block may be missing",
                model_cfg["model_name"],
                MAX_TOKENS,
            )
        return choice.message.content
