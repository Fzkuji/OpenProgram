"""OpenProgram's image recognition as an MCP server of the gateway's own.

After yetone/magpie ``internal/gateway/vision_mcp.go`` (``visionMCP``,
``visionMCPCall``, ``visionMCPRun``, ``visionAskSystem``,
``mcpImageSrc``) and ``internal/gateway/vision.go`` (``seer``,
``AutoVision``'s ranking, ``visionSystem``) (MIT License, Copyright (c)
yetone).

An agent on a model that can't see, or any agent at all, can mount it as an
``analyze_image`` tool: streamable HTTP at
``/gateway/mcp/openprogram/vision`` (``mcp_serve``). The image is looked at
by one of the models enabled in OpenProgram that takes images
(:func:`seer`: the cheapest by its input price, a priced one before one
with no price, then in the enabled models' order), with OpenProgram's own
key for its provider, and the answer comes back as text: what ``prompt``
asks of it, or with no prompt a full description, its text transcribed.

The image is an http(s) URL, a data URL of an image in base64, or an
absolute file path (``~/`` and ``file://`` taken), read only for an agent on
this computer, as another computer's path names no file here; a file is
read up to :data:`FILE_MOST` bytes and must be an image (PNG, JPEG, GIF or
WebP). An URL's image is downloaded from public addresses only
(``tool.image_result.download``), as a caller's image is.
"""
from __future__ import annotations

import base64
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.filesystem import file_uri_path, written_file_uri_path
from openprogram.models.providers.shared.image_scaling import mime_of

from . import serve as mcp_serve
from .serve import Call, ToolFailed

NAME = "vision"
TOOL = "analyze_image"
#: The longest message the server takes: an image comes in it as a data URL.
BODY = 32 << 20
#: The largest image file the tool reads from a path, or downloads.
FILE_MOST = 20 << 20
#: The images that can be looked at. One no model takes is converted where the
#: request is sent (``providers/shared/refused_images.py``).
_KINDS = "PNG, JPEG, GIF, WebP, BMP, TIFF, AVIF, or on macOS HEIC"

#: What the model is told when the agent asks nothing (magpie ``visionSystem``).
SYSTEM = """You describe images for an AI model that cannot see them. It will answer the user from your description alone, so leave nothing out that it may need.
- Transcribe all text exactly as written, keeping its layout: code, terminal output, error messages, logs, UI labels, menus, file names, numbers.
- For a screenshot of an app or page: which app or page it is, its layout, and the state of what is on it (selected, disabled, checked, highlighted, error states).
- For a chart or table: its kind, axes and labels, and every value you can read.
- For a diagram: its elements and how they are connected.
- For a photo or drawing: what it shows, with the details that matter.
Describe only what is there. Don't guess at what can't be read, say it can't be read. Don't answer questions or give advice. No preamble."""

#: What it is told when the agent asks something of the image (magpie ``visionAskSystem``).
ASK_SYSTEM = """You look at an image for an AI agent that cannot see it, and answer what it asks about the image from what the image shows.
- Transcribe text exactly as written wherever the answer needs it: code, terminal output, error messages, UI labels, numbers.
- Say so when what is asked can't be read or isn't in the image; don't guess.
No preamble."""

SCHEMA = {
    "type": "object",
    "properties": {
        "image": {"type": "string", "description": (
            "The image: an absolute path to an image file on this computer (" + _KINDS + "), an http(s) "
            "URL, or a data URL (data:image/png;base64,...).")},
        "prompt": {"type": "string", "description": (
            "What to find out about the image. Without it the image is described in full: its text transcribed, "
            "its layout, charts and diagrams.")},
    },
    "required": ["image"],
}


# The image

def sniff(raw: bytes) -> str:
    """An image's type by its first bytes; ``""`` for none of the kinds read."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return ""


def image_source(call: Call, image: str, tool: str, kind: Callable[[bytes], str | None] = sniff,
                 kinds: str = "PNG, JPEG, GIF or WebP") -> str:
    """An image an MCP tool (``tool``, which names it in what it says) was
    given, as the gateway's own APIs take it: a URL or data URL as it is, a
    file read into a data URL (magpie ``mcpImageSrc``). ``kind`` tells the types
    the tool reads by their first bytes, and ``kinds`` names them. Raises
    :class:`ToolFailed` saying why it can't be taken."""
    low = image.lower()
    if low.startswith("data:"):
        if not low.startswith("data:image/") or ";base64," not in low[:64]:
            raise ToolFailed(f"{tool} takes a data URL of an image in base64 (data:image/png;base64,...)")
        return image
    if low.startswith(("http://", "https://")):
        return image
    path = image
    if low.startswith("file://"):
        path = image[len("file://"):]  # file://~/pic.png is taken too
        if not path.startswith("~/"):
            # Files here are looked up only for a caller on this computer.
            path = (written_file_uri_path if call.local else file_uri_path)(image) or path
    if path.startswith("~/"):
        path = str(Path.home() / path[2:])
    if not os.path.isabs(path):
        raise ToolFailed(f"{tool} takes an absolute file path (the gateway doesn't know your agent's working "
                         f"folder), an http(s) URL or a data URL: {image} is none of them")
    if not call.local:
        raise ToolFailed(f"{tool} reads a file only for an agent on the computer OpenProgram runs on: from another "
                         "computer, send the image as a data URL (data:image/png;base64,...) or an http(s) URL")
    target = Path(path)
    try:
        if target.is_dir():
            raise ToolFailed(f"{path} is a folder, not an image")
        size = target.stat().st_size
        if size > FILE_MOST:
            raise ToolFailed(f"{path} is {size >> 20} MB: {tool} reads images up to {FILE_MOST >> 20} MB")
        with target.open("rb") as handle:
            raw = handle.read(FILE_MOST + 1)
    except OSError as exc:
        raise ToolFailed(f"{tool} couldn't read {path}: {exc.strerror or exc}") from None
    if len(raw) > FILE_MOST:
        raise ToolFailed(f"{path} is over {FILE_MOST >> 20} MB: {tool} reads images up to {FILE_MOST >> 20} MB")
    mime = kind(raw)
    if not mime:
        raise ToolFailed(f"{path} isn't an image {tool} can read ({kinds})")
    return f"data:{mime};base64,{base64.b64encode(raw).decode('ascii')}"


async def image_bytes(src: str) -> tuple[bytes, str]:
    """The bytes and type of :func:`image_source`'s answer: a data URL
    decoded, an http(s) URL downloaded from public addresses."""
    if src.lower().startswith("data:"):
        head, _, data = src.partition(",")
        try:
            raw = base64.b64decode(data, validate=False)
        except ValueError:
            raise ToolFailed("the data URL's base64 can't be read") from None
        return raw, mime_of(raw) or head[5:].split(";", 1)[0] or "image/png"
    import httpx

    from openprogram.host.security.safe_http import safe_async_client
    try:
        async with safe_async_client("tool.image_result.download", timeout=httpx.Timeout(120.0, connect=30.0),
                                     overall_timeout=180.0) as client:
            reply = await client.get(src, headers={"Accept": "image/*"})
    except Exception as exc:  # noqa: BLE001 - why the image wasn't downloaded is the call's answer
        raise ToolFailed(f"couldn't download the image at {src}: {exc}") from None
    if reply.status_code >= 400:
        raise ToolFailed(f"couldn't download the image at {src}: it answered {reply.status_code}")
    raw = reply.content
    if len(raw) > FILE_MOST:
        raise ToolFailed(f"the image at {src} is over {FILE_MOST >> 20} MB")
    mime = mime_of(raw) or (reply.headers.get("content-type") or "").split(";", 1)[0].strip()
    if not mime.startswith("image/"):
        raise ToolFailed(f"{src} isn't an image (it reads as {mime or 'nothing known'})")
    return raw, mime


# The model that looks

def _sees(row: dict[str, Any]) -> bool:
    return bool(row.get("vision")) or "image" in (row.get("input") or [])


def seer() -> str:
    """The model images are looked at with, ``provider/model``; ``""`` when
    no enabled model takes images (magpie ``seer``/``AutoVision``: the
    cheapest that sees)."""
    from ..conversion import enabled_model_refs
    try:
        rows = [row for row in enabled_model_refs() if _sees(row)]
    except Exception:  # noqa: BLE001 - no catalog: nothing sees
        return ""
    if not rows:
        return ""

    def rank(pair: tuple[int, dict[str, Any]]) -> tuple[int, float, int]:
        order, row = pair
        price = row.get("price") or {}
        cost = price.get("input") if isinstance(price, dict) else None
        if isinstance(cost, (int, float)):
            return 0, float(cost) + float(price.get("output") or 0) / 4, order
        return 1, 0.0, order
    return min(enumerate(rows), key=rank)[1]["id"]


async def look(call: Call, image: str, prompt: str) -> str:
    """The image looked at, as :data:`TOOL` answers (magpie ``visionMCPRun``)."""
    if not image:
        raise ToolFailed(f"{TOOL} needs an image: a file path, an http(s) URL or a data URL")
    src = image_source(call, image, TOOL, mime_of, _KINDS)
    model_ref = seer()
    if not model_ref:
        raise ToolFailed("OpenProgram has no model that sees images: enable one that takes images "
                         "in Settings → Models")
    raw, mime = await image_bytes(src)
    from openprogram.models.providers.types import (
        Context,
        ImageContent,
        SimpleStreamOptions,
        TextContent,
        UserMessage,
    )

    from ..conversion import GatewayError, resolve_model
    from ..stream import UpstreamCall
    ask = prompt or "Describe this image."
    context = Context(system_prompt=ASK_SYSTEM if prompt else SYSTEM, messages=[UserMessage(
        content=[ImageContent(data=base64.b64encode(raw).decode("ascii"), mime_type=mime), TextContent(text=ask)],
        timestamp=int(time.time() * 1000))])
    use = mcp_serve.current_use() or call.use
    if use is not None:
        use.used_ref(model_ref)
    try:
        model = resolve_model(model_ref)
        upstream = await UpstreamCall.open(model, context, SimpleStreamOptions(), harness=call.agent or "mcp")
        reply = await upstream.final()
    except GatewayError as exc:
        raise ToolFailed(f"OpenProgram couldn't look at the image with {model_ref}: {exc.message}") from None
    except Exception as exc:  # noqa: BLE001 - the model's failure is the call's answer
        raise ToolFailed(f"OpenProgram couldn't look at the image with {model_ref}: {exc}") from None
    text = "".join(block.text for block in reply.content if isinstance(block, TextContent)).strip()
    if not text:
        raise ToolFailed(f"{model_ref} said nothing of the image")
    return text


async def handle(call: Call) -> tuple[Any, Optional[dict[str, Any]]]:
    if call.method == "initialize":
        return mcp_serve.initialize(
            call, "openprogram-vision", "OpenProgram Image Recognition",
            f"{TOOL} looks at an image with a model enabled in OpenProgram that sees images and answers in text: "
            "for a model or agent that can't see images, or to read a screenshot, chart or diagram."), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": [{
            "name": TOOL,
            "title": "Analyze image",
            "description": ("Looks at an image and answers in text: what the prompt asks of it, or, with no prompt, "
                            "a full description with all its text transcribed. Use it to read screenshots, error "
                            "dialogs, charts, diagrams and photos when you can't see images yourself."),
            "inputSchema": SCHEMA,
            "annotations": {"readOnlyHint": True, "openWorldHint": False},
        }]}, None
    if call.method == "tools/call":
        if call.tool != TOOL:
            return mcp_serve.invalid(f"unknown tool {call.tool}: this server has {TOOL}")
        args = call.arguments
        said = await look(call, str(args.get("image") or "").strip(), str(args.get("prompt") or "").strip())
        return mcp_serve.tool_result(said), None
    return mcp_serve.not_found(call.method)


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's image recognition", handle, BODY))

__all__ = ["ASK_SYSTEM", "BODY", "FILE_MOST", "NAME", "SERVER", "SYSTEM", "TOOL", "image_bytes", "image_source",
           "look", "seer", "sniff"]
