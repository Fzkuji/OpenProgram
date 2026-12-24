"""The images of a tool result, in the size the model sees, before they are sent and kept.

Every tool's images come through here (``read``, MCP servers, ``computer_use``,
programs), so each is scaled once (``shared.image_scaling``) and the history
sends the bytes its turn sent. The original of a scaled image is kept in the
conversation's ``tool_results/`` folder, as the whole text of a long result is,
and a line names it.
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
from typing import Any

from openprogram.models.providers.shared import image_scaling
from openprogram.models.providers.types import AgentToolResult, ImageContent, TextContent

_log = logging.getLogger(__name__)

_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp",
               "image/bmp": ".bmp", "image/tiff": ".tiff", "image/x-icon": ".ico", "image/avif": ".avif",
               "image/heic": ".heic"}


def _bytes_of(block: ImageContent) -> bytes:
    try:
        return base64.b64decode(block.data or "")
    except (binascii.Error, ValueError):
        return b""


def _keep(raw: bytes) -> str | None:
    """Where the original is kept, or None when it cannot be."""
    from openprogram.runtime.agent.tool_execution import persist_result_file

    try:
        return str(persist_result_file(raw, _EXTENSIONS.get(image_scaling.mime_of(raw[:32]) or "", ".bin")))
    except OSError:
        _log.warning("original of a scaled image not kept", exc_info=True)
        return None


def _fitted(block: ImageContent, raw: bytes) -> list[Any]:
    try:
        image = image_scaling.fit(raw)
    except image_scaling.Unreadable as exc:
        path = _keep(raw) if raw else None
        return [TextContent(text=f"[An image of type {block.mime_type} is not shown: {exc}."
                                 + (f" It is kept at {path}.]" if path else "]"))]
    if not image.changed:
        # What the bytes are; a provider refuses an image under another type.
        return [block if block.mime_type == image.mime else block.model_copy(update={"mime_type": image.mime})]
    sent = block.model_copy(update={"data": base64.b64encode(image.data).decode("ascii"), "mime_type": image.mime})
    note = image_scaling.note(image, _keep(raw)) if image.scaled else ""
    return [sent, TextContent(text=f"[{note}]")] if note else [sent]


def _fit_all(result: AgentToolResult, raws: dict[int, bytes]) -> AgentToolResult:
    content: list[Any] = []
    for index, block in enumerate(result.content or []):
        blocks = _fitted(block, raws[index]) if index in raws else [block]
        if len(raws) > 1 and isinstance(blocks[-1], TextContent) and index in raws:
            number = list(raws).index(index) + 1
            blocks[-1] = TextContent(text=f"[Image {number}: {blocks[-1].text[1:]}")
        content += blocks
    return result.model_copy(update={"content": content})


async def fit_images(result: AgentToolResult) -> AgentToolResult:
    """``result`` with each image as it is sent. An image that needs work gets
    it on a thread; one that fits costs the decoding of its base64."""
    raws = {index: _bytes_of(block) for index, block in enumerate(result.content or [])
            if isinstance(block, ImageContent)}
    if not raws:
        return result
    if all(image_scaling.fits(raw) and image_scaling.mime_of(raw[:32]) == result.content[index].mime_type
           for index, raw in raws.items()):
        return result
    return await asyncio.to_thread(_fit_all, result, raws)


__all__ = ["fit_images"]
