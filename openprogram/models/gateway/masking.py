"""An agent's request masked before the gateway routes it, unless request redaction is off.

After yetone/magpie ``internal/gateway/redact_phase.go`` (MIT License,
Copyright (c) yetone): magpie masks each request through its gateway
(Settings, Privacy) before routing it, and its watch counts the time toward
neither limit (``noteRedacting``, ``noteMasking``). Here the masking is
OpenProgram's request redaction (``privacy.redact_requests``,
``models/providers/request_hygiene/redaction.py``), which every
model call of OpenProgram applies: every key, token and password in the
request becomes a placeholder, and the reply's events, the tool calls the
agent runs included, get the real values back (:func:`restored`). It runs off the event
loop as one known wait of the held turn (``unrouted.note_masking``), so a
large request is never stopped for it. Off, nothing is done.

Requests the gateway doesn't read as a conversation are masked as JSON
(:func:`masked_json`): a provider's own API, ChatGPT's own models for Codex, a
remote compaction, embeddings, images, videos, speech and decisions.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping, Optional

from .unrouted import note_masking


async def masked(context: Any, agent: str = "") -> tuple[Any, Optional[Any]]:
    """``context`` as it goes upstream, and the vault its real values are
    kept in; the context as it came and ``None`` when redaction is off or
    there was nothing to mask. What was hidden is noted for ``agent``."""
    from openprogram.models.providers.request_hygiene.redaction import (
        new_vault,
        note_hidden,
        redact_context,
        redaction_enabled,
    )
    if not redaction_enabled():
        return context, None

    def work() -> tuple[Any, Any]:
        vault = new_vault(agent=agent or "gateway")
        out = redact_context(context, vault)
        note_hidden(vault, context, agent=agent or "gateway")
        return out, vault
    done = note_masking()
    try:
        out, vault = await asyncio.to_thread(work)
    finally:
        done()
    return (out, vault) if vault else (context, None)


def restored(events: Any, vault: Optional[Any]) -> Any:
    """A provider's events for a masked request, with the real values back."""
    if vault is None:
        return events
    from openprogram.models.providers.request_hygiene.redaction import restoring_stream
    return restoring_stream(events, vault)


async def masked_json(body: Any, agent: str, *, note: str = "", keep: bool = False) -> tuple[Any, Optional[Any]]:
    """A JSON body the gateway sends on in the provider's own protocol, masked
    as :func:`masked` masks a conversation: a turn passed on as the agent
    wrote it, an embedding, an image, a speech, a decision. ``note``: the
    turn's protocol, whose instructions tell the model of the placeholders."""
    def work() -> tuple[Any, Any]:
        from openprogram.models.providers.request_hygiene.raw_requests import hide

        return hide(body, note=note, agent=agent or "gateway", keep=keep)
    done = note_masking()
    try:
        return await asyncio.to_thread(work)
    finally:
        done()


def protocol_of(path: str) -> str:
    """The protocol of a turn at a provider's own ``path``; ``""`` for
    another call (an embedding, an upload), which takes no instructions."""
    path = path.split("?", 1)[0].rstrip("/")
    if path.endswith("/responses"):
        return "responses"
    if path.endswith("/chat/completions"):
        return "chat"
    if path.endswith("/messages"):
        return "anthropic"
    if path.endswith((":generateContent", ":streamGenerateContent")):
        return "gemini"
    return ""


def _refusal() -> tuple[bool, type[Exception]]:
    """Whether redaction is on, and the error a body that cannot be read is refused with."""
    from openprogram.models.providers.request_hygiene.redaction import redaction_enabled

    from .conversion import GatewayError
    return redaction_enabled(), GatewayError


async def masked_bytes(body: bytes, headers: Mapping[str, str], agent: str, *, note: str = "",
                       keep: bool = False) -> tuple[bytes, dict[str, str], Optional[Any]]:
    """:func:`masked_json` of a body not read yet, and the headers it goes out
    with: both as they came when the body is no JSON or holds nothing to mask.
    A body in an encoding not read here is refused while redaction is on, since
    nobody could tell what it holds."""
    sent = dict(headers)
    if not body:
        return body, sent, None
    encoding = next((value for name, value in sent.items() if name.lower() == "content-encoding"), "")
    try:
        plain = await asyncio.to_thread(decoded, body, encoding)
    except Exception as exc:  # noqa: BLE001 - another encoding, or a damaged body
        enabled, GatewayError = await asyncio.to_thread(_refusal)
        if not enabled:
            return body, sent, None
        raise GatewayError(415, "invalid_request", (
            f"OpenProgram cannot read this request's Content-Encoding {encoding!r}, so it cannot hide the secrets in it "
            "and did not send it. Send it uncompressed or as gzip, deflate or zstd, or turn off "
            "'Redact secrets in requests' in Settings.")) from exc
    try:
        data = json.loads(plain)
    except ValueError:  # a file or a form
        return body, sent, None
    out, vault = await masked_json(data, agent, note=note, keep=keep)
    if vault:
        body = json.dumps(out, ensure_ascii=False).encode("utf-8")
        sent = {name: value for name, value in sent.items() if name.lower() not in ("content-encoding", "content-length")}
    return body, sent, vault


def decoded(body: bytes, encoding: str) -> bytes:
    """A request body as it was before its ``Content-Encoding``: Codex sends a
    ChatGPT turn zstd-compressed (``request_compression.py``)."""
    encoding = (encoding or "").strip().lower()
    if encoding in ("", "identity"):
        return body
    if encoding == "zstd":
        import zstandard
        return zstandard.ZstdDecompressor().decompressobj().decompress(body)
    if encoding == "gzip":
        import gzip
        return gzip.decompress(body)
    if encoding == "deflate":
        import zlib
        return zlib.decompress(body)
    raise ValueError(f"a body in {encoding!r} is not one the gateway reads")


def restored_json(body: bytes, vault: Optional[Any]) -> bytes:
    """A provider's whole answer to a masked JSON body, with the real values."""
    if vault is None:
        return body
    from openprogram.models.providers.request_hygiene import raw_requests
    return raw_requests.restored_json(body, vault)


def restored_bytes(chunks: Any, content_type: str, vault: Optional[Any]) -> Any:
    """A provider's answer to a masked JSON body as it streams back, with the real values."""
    if vault is None:
        return chunks
    from openprogram.models.providers.request_hygiene import raw_requests
    return raw_requests.restored_bytes(chunks, content_type, vault)


__all__ = ["decoded", "masked", "masked_bytes", "masked_json", "protocol_of", "restored", "restored_bytes",
           "restored_json"]
