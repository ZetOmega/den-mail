"""Any OpenAI-compatible server: OpenAI itself, Mistral, Groq, OpenRouter, LM Studio,
llama.cpp's server, vLLM and most others speak `/chat/completions`."""

from __future__ import annotations

import re

from .errors import LLMError
from .http import is_local_url, request_json
from .spec import Image, ModelInfo, Spec

MAX_TOKENS = 1024   # a summary is a few lines; this stops a runaway model
MAX_TOKENS_REASONING = 16000   # a reasoning model spends tokens on thinking before the answer
LIST_TIMEOUT = 20
EFFORT_LEVELS = ("low", "medium", "high")   # `reasoning_effort`, which every reasoning model takes
# OpenAI's reasoning models; other servers' ids say nothing, so they get no effort setting.
REASONING_MODEL = re.compile(r"^(o\d+|gpt-5)([-.:].*)?$")
# Models known to read images. OpenAI's own, and the open families other servers carry; an id
# that says nothing is taken to be text-only, so a text model never gets a request it refuses.
VISION_MODEL = re.compile(
    r"(^|[/:_-])(gpt-4o|chatgpt-4o|gpt-4\.1|gpt-4\.5|gpt-4-turbo|gpt-5|o1(?!-mini)|o3|o4|claude|gemini|pixtral|"
    r"llava|bakllava|moondream|minicpm-v|gemma-?3|llama-?4|llama-?3\.2-(11|90)b-vision)"
    r"|vision|[-_.]vl\b|[-_.]vl[-_.:0-9]|qwen\d?(\.\d)?-?vl|mistral-small-3\.[12]|mistral-medium-3")


class OpenAICompatible:
    name = "openai"

    def __init__(self, url: str, model: str, key: str | None = None, effort: str = "") -> None:
        self.url = url.rstrip("/")
        self.model = model
        self.key = key or ""
        self.effort = effort if effort in EFFORT_LEVELS and is_reasoning_model(model) else ""

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.key}"} if self.key else {}

    def sees_images(self) -> bool:
        return is_vision_model(self.model)

    def complete(self, system: str, user: str, json_schema: dict | None = None,
                 images: list[Image] | None = None) -> str:
        content: str | list = user
        if images:
            content = [{"type": "text", "text": user},
                       *({"type": "image_url", "image_url": {"url": f"data:{i.media_type};base64,{i.base64}"}}
                         for i in images)]
        body: dict = {
            "model": self.model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}],
            "temperature": 0.2,
            "max_tokens": MAX_TOKENS,
        }
        if self.effort:
            # Reasoning models take no temperature and count thinking against max_completion_tokens.
            body["reasoning_effort"] = self.effort
            body["max_completion_tokens"] = MAX_TOKENS_REASONING
            del body["temperature"], body["max_tokens"]
        if json_schema is not None:
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "answer", "schema": json_schema}}
        if is_local_url(self.url):
            # llama.cpp, LM Studio and friends: a thinking model (Qwen3 …) would otherwise spend
            # the whole answer on hidden reasoning and hand back empty content (#98). Remote
            # APIs may reject unknown fields, so only local servers get it.
            body["chat_template_kwargs"] = {"enable_thinking": False}
        answer = request_json(f"{self.url}/chat/completions", body, self._headers())
        try:
            message = answer["choices"][0]["message"]
            text = (message.get("content") or "").strip()
        except (KeyError, IndexError, TypeError) as e:
            raise LLMError(f"{self.model} sent an answer without a message") from e
        if not text:
            if (message.get("reasoning_content") or message.get("reasoning") or "").strip():
                raise LLMError(f"{self.model} spent its whole answer on thinking; pick a model without a thinking "
                               "mode, or a server that lets it be turned off")
            raise LLMError(f"{self.model} answered nothing")
        return text

    def models(self) -> list[ModelInfo]:
        answer = request_json(f"{self.url}/models", headers=self._headers(), timeout=LIST_TIMEOUT)
        rows = answer.get("data") if isinstance(answer, dict) else None
        ids = sorted({str(m["id"]) for m in (rows or []) if isinstance(m, dict) and m.get("id")})
        return [ModelInfo(i, efforts=EFFORT_LEVELS if is_reasoning_model(i) else ()) for i in ids]

    def check(self) -> str:
        ids = [m.id for m in self.models()]
        if ids and self.model not in ids:
            raise LLMError(f"{self.url} lists {len(ids)} models but not {self.model}")
        return (f"{self.url} lists {self.model}" if ids else
                f"{self.url} is reachable (it lists no models; {self.model} is not verified)")


def is_vision_model(model: str) -> bool:
    return bool(VISION_MODEL.search(model.lower()))


def is_reasoning_model(model: str) -> bool:
    return bool(REASONING_MODEL.match(model.rsplit("/", 1)[-1].lower()))


SPEC = Spec(key="openai", title="OpenAI-compatible", default_url="https://api.openai.com/v1",
            default_model="gpt-4o-mini", needs_key=True, factory=OpenAICompatible)
