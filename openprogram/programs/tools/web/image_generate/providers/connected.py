"""Image models of the providers connected in Settings.

The other backends of this tool each know one service and its key. This one
draws with any image model a connected provider lists, through the images
API the gateway serves to outside agents (``models.gateway.media.draw``):
OpenAI, Gemini, OpenRouter, xAI, MiniMax, DashScope, ModelScope and
OpenAI-compatible endpoints. It is also the only one that edits: the images
to work from go with the prompt.

Only API keys are sent on this API, never a sign-in token.
"""

from __future__ import annotations

import base64
import re
import time
from dataclasses import dataclass, field
from typing import Any

from ..registry import GeneratedImage

#: How long the list of image models is reused: whether the tool is offered
#: is asked at every turn.
_LIST_SECONDS = 30.0

#: Models known to take an image, for a list that does not say so.
_EDITS = re.compile(r"gpt-image|chatgpt-image|gpt-[\d.]+-image|gemini.*image|nano-banana|kontext|seedream|[-_]edit\b"
                    r"|qwen-image|grok.*image|imagine-image")

#: This tool's names for a provider, where the provider list has another.
_PROVIDER_NAMES = {"gemini": "google"}

_listed: tuple[float, list[dict[str, Any]]] | None = None


def forget() -> None:
    """Read the list again at the next question."""
    global _listed
    _listed = None


def _has_key(provider: str) -> bool:
    from openprogram.models.gateway import media
    try:
        media._key(provider)
        return True
    except Exception:  # noqa: BLE001 - signed in without an API key, or unreadable
        return False


def models(*, edits: bool = False, provider: str | None = None) -> list[dict[str, Any]]:
    """``{"id": "provider/model", "name", "images"}`` of each image model an
    API key is held for, the default one first; with ``edits`` those that
    take an image to work from."""
    global _listed
    now = time.monotonic()
    if _listed is None or now - _listed[0] > _LIST_SECONDS:
        from openprogram.models.gateway.image_models import image_models
        keys: dict[str, bool] = {}
        found = []
        for row in image_models():
            owner = row["id"].split("/", 1)[0]
            if owner not in keys:
                keys[owner] = _has_key(owner)
            if keys[owner]:
                found.append(row)
        _listed = (now, found)
    rows = _listed[1]
    if edits:
        rows = [row for row in rows if row["images"] or _EDITS.search(row["id"].lower())]
    if provider and provider != ConnectedProvider.name:
        owner = _PROVIDER_NAMES.get(provider, provider)
        rows = [row for row in rows if row["id"].split("/", 1)[0] == owner]
    return rows


def _pick(model: str | None, *, edits: bool, provider: str | None) -> str:
    rows = models(edits=edits, provider=provider)
    if model:
        named = next((row["id"] for row in models() if model in (row["id"], row["id"].split("/", 1)[1])), None)
        if named or "/" in model:
            return named or model
    if not rows:
        what = "edits images" if edits else "makes images"
        others = models(edits=edits) if provider else []
        if others:
            raise LookupError(f"no connected provider is named {provider!r} and has a model that {what}; there are: "
                              + ", ".join(row["id"] for row in others[:8]))
        raise LookupError(f"no connected provider has a model that {what}. Add an API key of one that does "
                          "(OpenAI, Gemini, OpenRouter, xAI) in Settings > Model Services")
    if model:
        raise LookupError(f"no connected image model is named {model!r}; there are: "
                          + ", ".join(row["id"] for row in rows[:8]))
    return rows[0]["id"]


def _run(body: dict[str, Any], pictures: list[dict[str, Any]], mask: dict[str, Any] | None) -> dict[str, Any]:
    """One request on an event loop of its own: a tool runs in a worker
    thread, and a direct caller may have a loop running already."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from contextvars import copy_context

    from openprogram.models.gateway import media

    async def call() -> dict[str, Any]:
        return await media.draw(body, harness="image_generate", pictures=pictures, mask=mask)

    with ThreadPoolExecutor(max_workers=1) as pool:
        # The context carries the turn the usage is counted to.
        return pool.submit(copy_context().run, lambda: asyncio.run(call())).result()


@dataclass
class ConnectedProvider:
    name: str = "connected"
    # After the backends with a key of their own, which keep their defaults.
    priority: int = 40
    requires_env: tuple = ()
    supported_models: list[str] = field(default_factory=list)

    def is_available(self) -> bool:
        return bool(models())

    def unavailable_reason(self) -> str:
        return "no connected provider with an API key lists an image model"

    def generate(self, prompt: str, *, model: str | None = None, size: str | None = "1024x1024",
                 n: int = 1) -> list[GeneratedImage]:
        return self.edit(prompt, [], model=model, size=size, n=n)

    def edit(self, prompt: str, pictures: list[dict[str, Any]], *, mask: dict[str, Any] | None = None,
             model: str | None = None, size: str | None = None, n: int = 1,
             provider: str | None = None) -> list[GeneratedImage]:
        """Images made from ``prompt`` and ``pictures`` (``{"mime", "data"}``
        each); ``mask``'s transparent part is what may change."""
        ref = _pick(model, edits=bool(pictures), provider=provider)
        body: dict[str, Any] = {"model": ref, "prompt": prompt, "n": max(1, min(int(n), 4)),
                                "response_format": "b64_json"}
        if size:
            body["size"] = size
        reply = _run(body, pictures, mask)
        out = []
        for image in reply.get("data") or []:
            raw = base64.b64decode(image["b64_json"]) if image.get("b64_json") else b""
            url = "" if raw else str(image.get("url") or "")
            if raw or url:
                out.append(GeneratedImage(
                    data=raw, url=url, mime=str(image.get("mime_type") or "image/png"),
                    revised_prompt=str(image.get("revised_prompt") or prompt),
                    extras={"model": str(reply.get("model") or ref)}))
        return out


__all__ = ["ConnectedProvider", "forget", "models"]
