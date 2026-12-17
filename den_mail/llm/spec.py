"""What a provider looks like from the outside: the protocol and its registry entry."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Protocol

EFFORTS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")   # every level any provider knows


@dataclass(frozen=True)
class Image:
    """A picture for a model that sees them: its media type (image/jpeg, image/png, image/gif
    or image/webp) and its bytes, already scaled to a size the providers take."""

    media_type: str
    data: bytes

    @property
    def base64(self) -> str:
        import base64

        return base64.b64encode(self.data).decode("ascii")


@dataclass(frozen=True)
class ModelInfo:
    """One entry of a provider's model list, as Preferences offers it."""

    id: str                                  # what goes into the request (and the config)
    label: str = ""                          # a friendlier name, when the server has one
    efforts: tuple[str, ...] = field(default=())   # the effort levels it takes; () = no effort setting

    @property
    def title(self) -> str:
        return self.label if self.label and self.label != self.id else self.id


class Provider(Protocol):
    """One call is all a feature gets. `json_schema` asks for a JSON object of
    that shape when the server can promise it; the caller still parses."""

    name: str

    def complete(self, system: str, user: str, json_schema: dict | None = None,
                 images: list[Image] | None = None) -> str:
        """The model's answer as text; LLMError when the server could not or would not.
        `images` go with the user text; pass them only when `sees_images()` said yes."""

    def sees_images(self) -> bool:
        """Whether the configured model takes images; False when that cannot be told."""

    def check(self) -> str:
        """Reach the server without spending a request; a one-line verdict or LLMError."""

    def models(self) -> list[ModelInfo]:
        """The models the server offers, without spending a request; LLMError when it cannot say."""


@dataclass(frozen=True)
class Spec:
    """A registry entry: what Preferences needs to know to offer the provider."""

    key: str            # in the config file
    title: str          # in the Preferences combo
    default_url: str
    default_model: str
    needs_key: bool     # a key is required unless the server is on this machine
    factory: Callable[..., Provider]   # (url, model, key, effort="")
