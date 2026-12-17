"""Anthropic's Messages API. https://docs.anthropic.com/en/api/messages"""

from __future__ import annotations

import json

from .errors import LLMError
from .http import request_json
from .spec import Image, ModelInfo, Spec

API_VERSION = "2023-06-01"
LIST_TIMEOUT = 20
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")   # `output_config.effort`
MAX_TOKENS = 1024
MAX_TOKENS_THINKING = 16000   # room for the thinking an effort level asks for, besides the answer


class Anthropic:
    name = "anthropic"

    def __init__(self, url: str, model: str, key: str | None = None, effort: str = "") -> None:
        self.url = url.rstrip("/")
        self.model = model
        self.key = key or ""
        self.effort = effort if effort in EFFORT_LEVELS else ""

    def _headers(self) -> dict:
        return {"x-api-key": self.key, "anthropic-version": API_VERSION}

    def sees_images(self) -> bool:
        """Every Claude model from Claude 3 on reads images; Claude 2 and Instant did not."""
        model = self.model.lower()
        return model.startswith("claude") and not model.startswith(("claude-2", "claude-instant"))

    def complete(self, system: str, user: str, json_schema: dict | None = None,
                 images: list[Image] | None = None) -> str:
        if json_schema is not None:
            system += ("\n\nAnswer with a single JSON object matching this schema and nothing else:\n"
                       + json.dumps(json_schema))
        body: dict = {
            "model": self.model,
            "max_tokens": MAX_TOKENS,
            "temperature": 0.2,
            "system": system,
            "messages": [{"role": "user", "content": _content(user, images)}],
        }
        if self.effort:
            # Effort steers how much the model thinks; such models refuse a sampling temperature.
            body["output_config"] = {"effort": self.effort}
            body["max_tokens"] = MAX_TOKENS_THINKING
            del body["temperature"]
        answer = request_json(f"{self.url}/v1/messages", body, self._headers())
        blocks = answer.get("content") if isinstance(answer, dict) else None
        text = "".join(b.get("text", "") for b in (blocks or []) if b.get("type") == "text").strip()
        if not text:
            raise LLMError(f"{self.model} answered nothing")
        return text

    def models(self) -> list[ModelInfo]:
        answer = request_json(f"{self.url}/v1/models?limit=1000", headers=self._headers(), timeout=LIST_TIMEOUT)
        rows = answer.get("data") if isinstance(answer, dict) else None
        return [ModelInfo(m["id"], str(m.get("display_name") or ""), _efforts(m))
                for m in (rows or []) if isinstance(m, dict) and m.get("id")]

    def check(self) -> str:
        ids = [m.id for m in self.models()]
        if ids and self.model not in ids:
            raise LLMError(f"Anthropic lists {len(ids)} models but not {self.model}")
        return f"Anthropic lists {self.model}" if ids else "Anthropic is reachable"


def _content(user: str, images: list[Image] | None):
    if not images:
        return user
    return [*({"type": "image", "source": {"type": "base64", "media_type": i.media_type, "data": i.base64}}
              for i in images), {"type": "text", "text": user}]


def _efforts(model: dict) -> tuple[str, ...]:
    """The effort levels the Models API says the model takes (its `capabilities` tree)."""
    effort = (model.get("capabilities") or {}).get("effort")
    if not isinstance(effort, dict) or not effort.get("supported"):
        return ()
    return tuple(level for level in EFFORT_LEVELS
                 if isinstance(effort.get(level), dict) and effort[level].get("supported"))


SPEC = Spec(key="anthropic", title="Anthropic", default_url="https://api.anthropic.com",
            default_model="claude-haiku-4-5-20251001", needs_key=True, factory=Anthropic)
