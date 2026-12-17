"""Ollama: a local server, `/api/chat`, no key. https://github.com/ollama/ollama/blob/main/docs/api.md"""

from __future__ import annotations

import re

from .errors import LLMError
from .http import request_json
from .spec import Image, ModelInfo, Spec

LIST_TIMEOUT = 10
# What a model is called when the server is too old to list its capabilities (before 0.6.4).
VISION_NAMES = re.compile(r"llava|bakllava|moondream|minicpm-v|vision|gemma3|llama4|-vl|qwen2\.5vl|qwen3-vl|"
                          r"mistral-small3\.[12]|granite3\.2-vision")


class Ollama:
    name = "ollama"

    def __init__(self, url: str, model: str, key: str | None = None, effort: str = "") -> None:
        self.url = url.rstrip("/")
        self.model = model
        self._sees_images: bool | None = None

    def sees_images(self) -> bool:
        """What the server says of the model (`capabilities` of /api/show, Ollama 0.6.4+),
        else what its name suggests. Asked once per provider object."""
        if self._sees_images is None:
            try:
                answer = request_json(f"{self.url}/api/show", {"model": self.model}, timeout=LIST_TIMEOUT)
                caps = answer.get("capabilities") if isinstance(answer, dict) else None
            except LLMError:
                caps = None
            self._sees_images = ("vision" in caps if isinstance(caps, list)
                                 else bool(VISION_NAMES.search(self.model.lower())))
        return self._sees_images

    def complete(self, system: str, user: str, json_schema: dict | None = None,
                 images: list[Image] | None = None) -> str:
        message: dict = {"role": "user", "content": user}
        if images:
            message["images"] = [i.base64 for i in images]
        body: dict = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, message],
            "stream": False,
            "think": False,   # thinking models (Qwen3, DeepSeek-R1 …) would answer with reasoning only (#98)
            "options": {"temperature": 0.2, "num_predict": 1024},
        }
        if json_schema is not None:
            body["format"] = json_schema   # structured output, Ollama 0.5+
        answer = request_json(f"{self.url}/api/chat", body)
        text = ((answer.get("message") or {}).get("content") or "").strip() if isinstance(answer, dict) else ""
        if not text:
            raise LLMError(f"{self.model} answered nothing")
        return text

    def models(self) -> list[ModelInfo]:
        """The models pulled on the server. No effort setting: thinking stays off (#98)."""
        answer = request_json(f"{self.url}/api/tags", timeout=LIST_TIMEOUT)
        rows = answer.get("models") if isinstance(answer, dict) else None
        return [ModelInfo(str(m["name"])) for m in sorted(
            (m for m in (rows or []) if isinstance(m, dict) and m.get("name")), key=lambda m: m["name"])]

    def check(self) -> str:
        """Names the models the server has; the configured one must be among them."""
        names = [m.id for m in self.models()]
        if not names:
            raise LLMError(f"Ollama at {self.url} has no models yet; run `ollama pull {self.model}`")
        if self.model not in names and f"{self.model}:latest" not in names:
            raise LLMError(f"Ollama at {self.url} has no model {self.model}; it has {', '.join(sorted(names))}")
        return f"Ollama at {self.url} has {self.model}"


SPEC = Spec(key="ollama", title="Ollama (local)", default_url="http://localhost:11434",
            default_model="llama3.2", needs_key=False, factory=Ollama)
