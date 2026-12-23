"""OpenProgram's image and video generation as an MCP server of the gateway's own.

After yetone/magpie ``internal/gateway/image_mcp.go`` (``imageMCPTools``,
``imageMCPCall``, ``imageDraw``, ``imageMCPDrawn``, ``imageMCPFilm``,
``imageMCPVideo``, ``imageMCPResult``, ``imageMCPStart``,
``imageMCPAwait``, ``imageMCPKeepFile``, ``imageFileToken``,
``imageMCPSaid``), ``internal/gateway/image_mcp_models.go``
(``mediaModels``, ``mediaModelProp``, ``pickMediaModel``,
``MediaModelMethod``), ``internal/gateway/mcp_calls.go``
(``imageMCPCalled``) and ``internal/gateway/draw_tier.go`` (``ImageTier``,
``PixelsOf``, ``PixelsSaid``) (MIT License, Copyright (c) yetone).

Streamable HTTP at ``/gateway/mcp/openprogram/image`` (``mcp_serve``), with
three tools:

* ``generate_image`` draws with the image model OpenProgram draws with by
  default (``image_models.drawer``) or the one ``model`` names, through the
  gateway's own images API (``media.draw``, OpenProgram's key for the
  provider, counted as the agent's); ``reference_images`` make it an edit.
  The gateway can't write into the agent's project, so each image comes
  back in the answer as MCP image content (up to :data:`INLINE` bytes) and
  at a URL the gateway keeps it at for an hour
  (``/gateway/mcp/openprogram/image/files/<name>?t=<token>``, which opens
  without a key while its token holds, in a browser too); at most
  :data:`FILES_MOST` bytes are kept, the oldest going first, in
  ``<gateway>/image-mcp``, emptied when this process first uses it.
* ``generate_video`` starts a video on the model ``model`` names, else the
  first video model set up (``videos.create``), and answers with the URL of
  the gateway's ``/gateway/openai/v1/videos/<id>/content`` once it is made.
* ``generation_result`` waits on an image or video still being made.

A call answers within :data:`WITHIN` seconds, as agents give a tool call as
little as 30: an image still drawing, or a video still being made, is
answered with an id to wait on with ``generation_result``, and goes on
without the call. A drawing is given :data:`JOB_MOST` at most; a job, and
its result, is kept an hour, and only the agent that started it gets it.

The ``model`` argument lists the models to pick from (an enum, up to
:data:`ENUM_MOST`); one not set up is refused with the list. A reference
image is a URL, a data URL, or a file path for an agent on this computer
(``mcp_vision.image_source``).
"""
from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextvars
import hashlib
import hmac
import logging
import os
import secrets
import shutil
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from . import serve as mcp_serve
from .serve import Call, ToolFailed

_log = logging.getLogger(__name__)

NAME = "image"
GENERATE_IMAGE = "generate_image"
GENERATE_VIDEO = "generate_video"
GENERATION_RESULT = "generation_result"
#: Asked by a client that names a model, for the one it would draw with
#: (magpie ``MediaModelMethod``): ``{"tool", "model"}`` → ``{"model"}``.
MEDIA_MODEL_METHOD = "openprogram/media_model"
#: Told by a server an agent runs of a tool call it answered (magpie
#: ``MCPCalledMethod``): ``{"tool", "ms", "model"?, "error"?}``.
CALLED_METHOD = "openprogram/toolCalled"
#: Under these keys of a result's ``_meta`` the server tells a client that
#: saves what it made the id to wait on, and each file made.
PENDING_META = "openprogram.io/pending"
FILES_META = "openprogram.io/files"

#: How long a call waits for its image or video before answering with an id.
WITHIN = 20.0
#: How often a call asks after its video (magpie ``videoBusyFirst``).
POLL = 5.0
#: How long an image's file, and a job, is kept.
KEEP = 3600.0
#: How many bytes of images are kept at once.
FILES_MOST = 256 << 20
#: The largest image put in the answer itself.
INLINE = 5 << 20
#: How long a drawing may go on.
JOB_MOST = 15 * 60.0
#: The most models the ``model`` argument lists as an enum.
ENUM_MOST = 40
#: The longest message the server takes: reference images come in it.
BODY = 32 << 20
#: Where a file's URL is served, under the server's path.
FILES = "files/"
TOKEN_PARAM = "t"

_FROM = "an http(s) URL or a data URL (data:image/png;base64,...); an absolute file path only for an agent on the " \
        "computer OpenProgram runs on"


# Models

def media_models(video: bool) -> tuple[list[str], str]:
    """The image (or video) models that may be asked for, the default first,
    and the default; ``([], "")`` when none is set up (magpie ``mediaModels``)."""
    from .. import media
    if video:
        found = [model["id"] for model in media.media_models("video")]
        default = found[0] if found else ""
    else:
        from ..image_models import drawer
        found = [model["id"] for model in media.media_models("image")]
        default = drawer()
    if not default:
        return [], ""
    return [default, *[ref for ref in found if ref != default]], default


def model_prop(video: bool, shown: list[str], default: str) -> dict[str, Any]:
    """The ``model`` argument as the tools list gives it (magpie ``mediaModelProp``)."""
    what = "video" if video else "image"
    said = f"The {what} model to use, as provider/model."
    if not default:
        said += " Leave it out: none is set up in OpenProgram."
    elif video:
        said += f" Leave it out to use the video model set up in OpenProgram (now {default})."
    else:
        said += f" Leave it out to use the one OpenProgram draws with (now {default})."
    prop: dict[str, Any] = {"type": "string"}
    if len(shown) > ENUM_MOST:
        said += (f" One of the {len(shown)} {what} models set up in OpenProgram, such as {', '.join(shown[:3])}; "
                 "an unknown one is refused with the full list.")
    elif shown:
        prop["enum"] = list(shown)
    prop["description"] = said
    return prop


def pick_model(tool: str, asked: str, video: bool) -> str:
    """The model ``asked`` names for ``tool``, or :class:`ToolFailed` with
    the ones that may be asked for (magpie ``pickMediaModel``)."""
    every, default = media_models(video)
    asked = (asked or "").strip()
    if asked in every:
        return asked
    if asked and "/" not in asked:
        same = [ref for ref in every if ref.split("/", 1)[1] == asked]
        if len(same) == 1:
            return same[0]
        if len(same) > 1:
            raise ToolFailed(f"{tool}: more than one provider has {asked!r}; name it with its provider: "
                             + ", ".join(same))
    what, a = ("video", "a video") if video else ("image", "an image")
    if not default:
        raise ToolFailed(f"{tool}: no {what} model is set up in OpenProgram")
    listed = every[:100]
    more = f", and {len(every) - 100} more" if len(every) > 100 else ""
    raise ToolFailed(f"{tool}: {asked!r} isn't {a} model that can be used here. Pick one of: {', '.join(listed)}"
                     f"{more}; or leave model out to use the default ({default})")


def tools() -> list[dict[str, Any]]:
    """The server's tools (magpie ``imageMCPTools``)."""
    def schema(props: dict[str, Any], video: bool) -> dict[str, Any]:
        shown, default = media_models(video)
        return {"type": "object", "properties": {**props, "model": model_prop(video, shown, default)},
                "required": ["prompt"]}
    image_props = {
        "prompt": {"type": "string", "description": "What to draw, or how to change the reference images."},
        "size": {"type": "string", "description": "WIDTHxHEIGHT (1024x1024, 1536x1024, 1024x1536) or an aspect ratio "
                                                  "(16:9). Default: the model's."},
        "n": {"type": "integer", "minimum": 1, "maximum": 4, "description": "How many images (default 1)."},
        "reference_images": {"type": "array", "items": {"type": "string"},
                             "description": f"Images to edit or draw from: {_FROM}s."},
        "quality": {"type": "string", "description": "low, medium, high, xhigh, max or auto, for models that take it."},
        "complexity": {"type": "string", "description": "low, medium or high: how much detail GPT Image 2.6 and "
                                                        "later put in (default high)."},
        "background": {"type": "string", "description": "transparent, opaque or auto, for models that take it."},
        "resolution": {"type": "string", "enum": ["1K", "2K", "4K", "auto"],
                       "description": "How large to draw: 1K, 2K or 4K on the long side, with size's aspect ratio, "
                                      "for models that take it; auto for the model's own."},
    }
    video_props = {
        "prompt": {"type": "string", "description": "What happens in the video: the subject, its motion, the camera."},
        "seconds": {"type": "integer", "minimum": 1, "maximum": 15,
                    "description": "Length in whole seconds (1-15). Default: the model's (about 8)."},
        "size": {"type": "string", "description": "An aspect ratio (16:9, 9:16, 1:1, 4:3, 3:4, 3:2, 2:3) or "
                                                  "WIDTHxHEIGHT (1280x720). Default: the model's."},
        "image": {"type": "string", "description": f"An image to animate, the video's first frame: {_FROM}."},
        "reference_images": {"type": "array", "items": {"type": "string"},
                             "description": f"Images the video's subjects are drawn from: {_FROM}s."},
    }
    return [
        {"name": GENERATE_IMAGE, "title": "Generate image",
         "description": ("Generate an image from a text prompt, or edit/combine images given as reference_images, "
                         "with the image model OpenProgram draws with or the one model names. The image comes back "
                         "in the answer and at a URL OpenProgram keeps it at for an hour (the link opens without a "
                         "header, in a browser too, until it expires); nothing is saved in your project, so save it "
                         "there yourself if you need it. When it is not ready within about 20 seconds, the answer "
                         f"is an id to wait on with {GENERATION_RESULT} instead. Write a detailed prompt: subject, "
                         "style, composition, colours, any text to render exactly."),
         "inputSchema": schema(image_props, False),
         "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}},
        {"name": GENERATE_VIDEO, "title": "Generate video",
         "description": ("Generate a short video from a text prompt, optionally starting from an image to animate, "
                         "with a video model set up in OpenProgram (the one model names, else the default). It "
                         "takes from ten seconds to a few minutes; the answer is the URL to download the mp4 from "
                         "(with the same Authorization header this server is called with), or, when it is not "
                         f"ready within about 20 seconds, an id to wait on with {GENERATION_RESULT}. Nothing is "
                         "saved in your project. Describe the subject, the motion and the camera."),
         "inputSchema": schema(video_props, True),
         "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}},
        {"name": GENERATION_RESULT, "title": "Generation result",
         "description": (f"Wait for an image or video that {GENERATE_IMAGE} or {GENERATE_VIDEO} said is still being "
                         f"made, by the id it gave, and get it. It answers within about {int(WITHIN)} seconds: if "
                         "it is still not ready, call this again with the same id (don't generate it again)."),
         "inputSchema": {"type": "object", "properties": {"id": {
             "type": "string", "description": f"The id {GENERATE_IMAGE} or {GENERATE_VIDEO} answered with."}},
             "required": ["id"]},
         "annotations": {"readOnlyHint": True, "openWorldHint": False}},
    ]


# Sizes

def tier(resolution: str) -> str:
    """The resolution asked, ``""`` for the model's own (magpie ``ImageTier``)."""
    value = (resolution or "").strip()
    if not value or value.lower() == "auto":
        return ""
    if value.upper() in ("1K", "2K", "4K"):
        return value.upper()
    raise ToolFailed(f"resolution is 1K, 2K or 4K (or auto for the model's own), not {value!r}")


def pixels_of(raw: bytes) -> str:
    """An image's ``WIDTHxHEIGHT``; ``""`` when it can't be read (magpie ``PixelsOf``)."""
    try:
        if raw.startswith(b"\x89PNG\r\n\x1a\n") and len(raw) >= 24:
            width, height = struct.unpack(">II", raw[16:24])
        elif raw[:6] in (b"GIF87a", b"GIF89a"):
            width, height = struct.unpack("<HH", raw[6:10])
        elif raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
            chunk = raw[12:16]
            if chunk == b"VP8X":
                width = int.from_bytes(raw[24:27], "little") + 1
                height = int.from_bytes(raw[27:30], "little") + 1
            elif chunk == b"VP8L":
                bits = int.from_bytes(raw[21:25], "little")
                width, height = (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
            else:
                width, height = struct.unpack("<HH", raw[26:30])
                width, height = width & 0x3FFF, height & 0x3FFF
        elif raw.startswith(b"\xff\xd8"):
            at = 2
            width = height = 0
            while at + 9 < len(raw):
                if raw[at] != 0xFF:
                    break
                marker = raw[at + 1]
                length = struct.unpack(">H", raw[at + 2:at + 4])[0]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    height, width = struct.unpack(">HH", raw[at + 5:at + 9])
                    break
                at += 2 + length
        else:
            return ""
    except (struct.error, IndexError, ValueError):
        return ""
    return f"{width}x{height}" if width > 0 and height > 0 else ""


def _edge(asked: str) -> int:
    return {"1K": 1024, "2K": 2048, "4K": 4096}.get(asked, 0)


def pixels_said(sizes: list[str], asked: str) -> str:
    """The line saying the images' sizes, and when one is well under the
    resolution asked, that the model drew it at its own (magpie ``PixelsSaid``)."""
    known = [px for px in sizes if px]
    if not known:
        return ""
    small = False
    for px in known:
        width, _, height = px.partition("x")
        edge = _edge(asked)
        if edge and max(int(width or 0), int(height or 0)) < edge * 3 // 4:
            small = True
    line = f"{'The images are' if len(sizes) > 1 else 'The image is'} {', '.join(known)} pixels"
    if small:
        line += f": smaller than the {asked} asked, as the model drew at its own size"
    return line + ".\n"


def said_of(error: Any) -> str:
    """What a failure says, cut to 500 characters (magpie ``imageMCPSaid``)."""
    text = str(getattr(error, "message", "") or error).strip()
    return text[:500] + "…" if len(text) > 500 else text


# Jobs and files

@dataclass
class Job:
    id: str
    agent: str
    started: float
    task: Optional[concurrent.futures.Future] = None
    result: Optional[dict[str, Any]] = None
    use: Optional[mcp_serve.Use] = None


@dataclass
class _File:
    path: str
    size: int
    mime: str
    agent: str
    made: float
    mem: bytes = b""


@dataclass
class _Store:
    jobs: dict[str, Job] = field(default_factory=dict)
    files: dict[str, _File] = field(default_factory=dict)
    order: list[str] = field(default_factory=list)
    bytes: int = 0
    secret: bytes = b""
    folder: Optional[Path] = None


_store = _Store()


def _folder() -> Path:
    """Where kept images are written, emptied the first time this process
    uses it: the store is lost at a restart, and its URLs with it."""
    if _store.folder is None:
        from ..keys import gateway_dir
        folder = gateway_dir() / "image-mcp"
        shutil.rmtree(folder, ignore_errors=True)
        _store.folder = folder
    return _store.folder


def file_token(name: str, agent: str, expires: int) -> str:
    """The token that opens a kept file until ``expires`` (magpie ``imageFileToken``)."""
    if not _store.secret:
        _store.secret = secrets.token_bytes(32)
    mac = hmac.new(_store.secret, f"{name}\n{agent}\n{expires}".encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{expires}.{mac}"


def _drop(name: str) -> None:
    kept = _store.files.pop(name, None)
    if kept is None:
        return
    _store.bytes -= kept.size
    if name in _store.order:
        _store.order.remove(name)
    if kept.path:
        try:
            os.remove(kept.path)
        except OSError:
            pass


def _sweep() -> None:
    """Files past the hour, or past :data:`FILES_MOST` bytes kept, go, the oldest first."""
    now = time.time()
    while _store.order and (now - _store.files[_store.order[0]].made > KEEP
                            or (_store.bytes > FILES_MOST and len(_store.order) > 1)):
        _drop(_store.order[0])


def keep_file(raw: bytes, mime: str, agent: str) -> str:
    """Keeps an image for an hour: its name with the token that opens it."""
    extension = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}.get(mime, "")
    name = secrets.token_hex(16) + extension
    made = time.time()
    path = ""
    try:
        folder = _folder()
        folder.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
        target = folder / name
        target.write_bytes(raw)
        os.chmod(target, 0o600)
        path = str(target)
    except OSError:
        path = ""
    _store.files[name] = _File(path=path, size=len(raw), mime=mime, agent=agent, made=made,
                               mem=b"" if path else raw)
    _store.order.append(name)
    _store.bytes += len(raw)
    _sweep()
    return f"{name}?{TOKEN_PARAM}={file_token(name, agent, int(made + KEEP))}"


def opens(name: str, token: str) -> bool:
    """Whether ``token`` opens the kept file called ``name`` now."""
    kept = _store.files.get(name)
    expires, _, _ = (token or "").partition(".")
    if kept is None or not expires.isdigit() or int(expires) < time.time() or not _store.secret:
        return False
    return hmac.compare_digest(token, file_token(name, kept.agent, int(expires)))


def read_file(name: str, token: str) -> Optional[tuple[bytes, str]]:
    """A kept file's bytes and type, when ``token`` opens it."""
    _sweep()
    if not opens(name, token):
        return None
    kept = _store.files[name]
    if kept.mem:
        return kept.mem, kept.mime
    try:
        return Path(kept.path).read_bytes(), kept.mime
    except OSError:
        return None


def base_of(request: Any) -> str:
    """The gateway's address as the caller reached it, to name URLs by."""
    host = request.headers.get("host") or f"{request.url.hostname}:{request.url.port}"
    return f"{request.url.scheme}://{host}"


def _sweep_jobs() -> None:
    now = time.time()
    for ident, job in list(_store.jobs.items()):
        if job.result is not None and now - job.started > KEEP:
            _store.jobs.pop(ident, None)


def _start(agent: str, use: Optional[mcp_serve.Use], draw) -> Job:
    """A job drawing on after the call that started it answered (magpie ``imageMCPStart``)."""
    _sweep_jobs()
    job = Job(id="img_" + secrets.token_hex(12), agent=agent, started=time.time(), use=use)

    async def run() -> None:
        try:
            job.result = await asyncio.wait_for(draw(), JOB_MOST)
        except asyncio.TimeoutError:
            job.result = mcp_serve.tool_result(f"no image: it wasn't drawn in {int(JOB_MOST // 60)} minutes", True)
        except ToolFailed as failed:
            job.result = mcp_serve.tool_result(str(failed), True)
        except Exception as exc:  # noqa: BLE001 - the drawing's failure is its result
            job.result = mcp_serve.tool_result("no image: " + said_of(exc), True)
    # the call's context goes with it: its usage label and its call log row
    context = contextvars.copy_context()
    loop = _jobs_loop()
    done: concurrent.futures.Future = concurrent.futures.Future()

    def start() -> None:
        task = loop.create_task(run(), context=context)
        task.add_done_callback(lambda _: done.set_result(None))
    loop.call_soon_threadsafe(start)
    job.task = done
    _store.jobs[job.id] = job
    return job


_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_lock = threading.Lock()


def _jobs_loop() -> asyncio.AbstractEventLoop:
    """The loop the drawings run on, in a thread of their own: a job goes on
    after the request that started it, whatever becomes of that request's
    loop (magpie runs each in a goroutine of its own)."""
    global _loop
    with _loop_lock:
        if _loop is None or _loop.is_closed():
            loop = asyncio.new_event_loop()
            threading.Thread(target=loop.run_forever, name="gateway-image-mcp", daemon=True).start()
            _loop = loop
        return _loop


def _meta(result: dict[str, Any], key: str, value: Any) -> dict[str, Any]:
    result["_meta"] = {key: value}
    return result


async def _await(call: Call, job: Job) -> dict[str, Any]:
    """The job's result, or, while it draws on past :data:`WITHIN`, its id (magpie ``imageMCPAwait``)."""
    if job.task is not None and not job.task.done():
        try:
            await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(job.task)), WITHIN)
        except asyncio.TimeoutError:
            pass
    if job.result is not None:
        use = mcp_serve.current_use()
        if use is not None and job.use is not None and job.use is not use:
            use.used(job.use.provider, job.use.model)
        return job.result
    return _meta(mcp_serve.tool_result(
        f"The image is still being made ({int(time.time() - job.started)} s so far; it can take a few minutes). "
        f"It goes on without this call. Don't ask for it again: call {GENERATION_RESULT} with id {job.id!r} to wait "
        "for it and get it.\n"), PENDING_META, job.id)


# The tools

def _drawn(reply: dict[str, Any], agent: str, base: str, asked: str) -> dict[str, Any]:
    """What a drawing made, as the tool answers it (magpie ``imageMCPDrawn``)."""
    content: list[dict[str, Any]] = []
    urls, lost, revised, sizes, files = [], [], [], [], []
    for i, image in enumerate(reply.get("data") or [], 1):
        if not isinstance(image, dict):
            continue
        raw = b""
        mime = str(image.get("mime_type") or "")
        if image.get("b64_json"):
            try:
                raw = base64.b64decode(image["b64_json"])
            except ValueError as exc:
                lost.append(f"image {i} came back broken: {exc}")
                continue
        elif image.get("url"):
            lost.append(f"image {i} was drawn at {image['url']}, which its vendor keeps for a while: download it "
                        "from there")
            continue
        else:
            continue
        from .vision import sniff
        mime = sniff(raw) or (mime if mime.startswith("image/") else "image/png")
        sizes.append(pixels_of(raw))
        url = base + mcp_serve.PATH + NAME + "/" + FILES + keep_file(raw, mime, agent)
        urls.append(url)
        inline = len(raw) <= INLINE
        if inline:
            content.append({"type": "image", "data": base64.b64encode(raw).decode("ascii"), "mimeType": mime})
        files.append({"url": url, "inline": inline} if inline else {"url": url})
        if image.get("revised_prompt"):
            revised.append(str(image["revised_prompt"]))
    if not urls:
        return mcp_serve.tool_result("\n".join(lost) or "no image came back", True)
    what = "The images are" if len(urls) > 1 else "The image is"
    text = (f"Generated with {reply.get('model') or 'the image model'}. {what} in this answer and can be downloaded "
            "for an hour from (the link opens without a header, in a browser too, until it expires; whoever has it "
            "can open the image):\n" + "".join(f"- {url}\n" for url in urls))
    text += pixels_said(sizes, asked)
    if len(content) < len(urls):
        text += f"Images over {INLINE >> 20} MB are only at their URL.\n"
    text += "".join(f"Not saved: {line}\n" for line in lost)
    if revised:
        text += f"The model drew from this prompt: {revised[0]}\n"
    if str(reply.get("text") or "").strip():
        text += f"The model said: {str(reply['text']).strip()}\n"
    return _meta({"content": [{"type": "text", "text": text}, *content], "isError": False}, FILES_META, files)


async def draw(call: Call) -> dict[str, Any]:
    """``generate_image`` (magpie ``imageMCPDraw``/``imageDraw``)."""
    args = call.arguments
    prompt = str(args.get("prompt") or "")
    if not prompt.strip():
        raise ToolFailed(f"{GENERATE_IMAGE} needs a prompt")
    asked = tier(str(args.get("resolution") or ""))
    from .. import media
    try:
        n = int(args.get("n") or 1)
    except (TypeError, ValueError):
        n = 1
    body: dict[str, Any] = {"prompt": prompt, "n": max(1, min(n, media.MAX_DRAWINGS)), "response_format": "b64_json"}
    if str(args.get("model") or "").strip():
        body["model"] = pick_model(GENERATE_IMAGE, str(args["model"]), False)
    else:
        _, default = media_models(False)
        if not default:
            raise ToolFailed(f"{GENERATE_IMAGE}: no image model is set up in OpenProgram")
        body["model"] = default
    for key in ("size", "quality", "complexity", "background"):
        if str(args.get(key) or "").strip():
            body[key] = str(args[key]).strip()
    if asked:
        body["resolution"] = asked
    references = args.get("reference_images")
    if isinstance(references, str):
        references = [references]
    if isinstance(references, list) and references:
        body["images"] = [mcp_vision_source(call, str(ref).strip(), GENERATE_IMAGE) for ref in references]
    base = base_of(call.request)
    agent = call.agent
    use = mcp_serve.current_use() or call.use
    if use is not None:
        use.used_ref(body["model"])

    async def drawing() -> dict[str, Any]:
        from ..conversion import GatewayError
        try:
            reply = await media.draw(body, harness=agent or "mcp")
        except GatewayError as error:
            return mcp_serve.tool_result("no image: " + said_of(error), True)
        return _drawn(reply, agent, base, asked or _tier_of_size(str(body.get("size") or "")))
    return await _await(call, _start(agent, use, drawing))


def _tier_of_size(size: str) -> str:
    """The resolution a WIDTHxHEIGHT size names (magpie ``AskedTier``)."""
    width, _, height = size.lower().partition("x")
    if not (width.isdigit() and height.isdigit()):
        return ""
    edge = max(int(width), int(height))
    return "4K" if edge >= 3072 else "2K" if edge >= 1536 else "1K" if edge >= 768 else ""


def mcp_vision_source(call: Call, image: str, tool: str) -> str:
    from .vision import image_source
    return image_source(call, image, tool)


def _seconds(value: Any) -> Optional[str]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ToolFailed("seconds is a whole number from 1 to 15")
    try:
        number = float(value.strip()) if isinstance(value, str) else float(value)
    except (TypeError, ValueError):
        raise ToolFailed("seconds is a whole number from 1 to 15") from None
    if number != int(number) or not 1 <= number <= 15:
        raise ToolFailed("seconds is a whole number from 1 to 15")
    return str(int(number))


async def film(call: Call) -> dict[str, Any]:
    """``generate_video`` (magpie ``imageMCPFilm``)."""
    args = call.arguments
    prompt = str(args.get("prompt") or "")
    if not prompt.strip():
        raise ToolFailed(f"{GENERATE_VIDEO} needs a prompt")
    fields: dict[str, Any] = {"prompt": prompt}
    if str(args.get("model") or "").strip():
        fields["model"] = pick_model(GENERATE_VIDEO, str(args["model"]), True)
    else:
        _, default = media_models(True)
        if not default:
            raise ToolFailed(f"{GENERATE_VIDEO}: no video model is set up in OpenProgram")
        fields["model"] = default
    seconds = _seconds(args.get("seconds"))
    if seconds:
        fields["seconds"] = seconds
    if str(args.get("size") or "").strip():
        fields["size"] = str(args["size"]).strip()
    if str(args.get("image") or "").strip():
        fields["input_reference"] = mcp_vision_source(call, str(args["image"]).strip(), GENERATE_VIDEO)
    references = args.get("reference_images")
    if isinstance(references, str):
        references = [references]
    if isinstance(references, list) and references:
        fields["reference_images"] = [mcp_vision_source(call, str(ref).strip(), GENERATE_VIDEO) for ref in references]
    from .. import videos
    from ..conversion import GatewayError
    try:
        started = await videos.create(fields, [], harness=call.agent or "mcp")
    except GatewayError as error:
        raise ToolFailed("no video: " + said_of(error)) from None
    ident = str(started.get("id") or "")
    if not ident:
        raise ToolFailed("no video: the answer has no id")
    return await video(call, ident)


async def video(call: Call, ident: str) -> dict[str, Any]:
    """How the video goes, asked after until :data:`WITHIN` has passed
    (magpie ``imageMCPVideo``)."""
    from .. import videos
    from ..conversion import GatewayError
    deadline = time.monotonic() + WITHIN
    began = time.monotonic()
    while True:
        try:
            state = await videos.get(ident)
        except GatewayError as error:
            if error.status == 429 and time.monotonic() + POLL < deadline:
                await asyncio.sleep(POLL)
                continue
            raise ToolFailed(f"asking after the video ({ident}): {said_of(error)}") from None
        model = str(state.get("model") or "")
        use = mcp_serve.current_use()
        if use is not None:
            use.used_ref(model)
        status = str(state.get("status") or "")
        if status == "completed":
            length = f"{state['seconds']}-second " if state.get("seconds") else ""
            at = base_of(call.request) + "/gateway/openai/v1/videos/" + ident + "/content"
            return _meta(mcp_serve.tool_result(
                f"Generated a {length}video with {model}. Download the mp4 from (with the same Authorization header "
                f"as this server):\n- {at}\n"), FILES_META, [{"url": at}])
        if status == "failed":
            error = state.get("error") if isinstance(state.get("error"), dict) else {}
            raise ToolFailed("the video failed: " + (str(error.get("message") or "") or "it gave no reason"))
        if time.monotonic() + POLL >= deadline:
            return _meta(mcp_serve.tool_result(
                f"The video is still being made ({status or 'queued'}, {int(time.monotonic() - began)} s so far; it "
                "can take a few minutes). It goes on without this call. Don't ask for it again: call "
                f"{GENERATION_RESULT} with id {ident!r} to wait for it and get where to download it.\n"),
                PENDING_META, ident)
        await asyncio.sleep(POLL)


async def result(call: Call, ident: str) -> dict[str, Any]:
    """``generation_result`` (magpie ``imageMCPResult``)."""
    if not ident:
        raise ToolFailed(f"{GENERATION_RESULT} needs the id {GENERATE_IMAGE} or {GENERATE_VIDEO} answered with")
    if ident.startswith("video_"):
        return await video(call, ident)
    job = _store.jobs.get(ident)
    if job is None or job.agent != call.agent:
        raise ToolFailed(f"no image is being made as {ident!r} (OpenProgram may have been restarted, or it was made "
                         "over an hour ago): generate it again")
    return await _await(call, job)


def _called(call: Call) -> tuple[Any, Optional[dict[str, Any]]]:
    """A tool call a server an agent runs answered, written to the call log
    (magpie ``imageMCPCalled``)."""
    params = call.params if isinstance(call.params, dict) else {}
    tool = str(params.get("tool") or "")
    if tool not in (GENERATE_IMAGE, GENERATE_VIDEO, GENERATION_RESULT):
        return mcp_serve.invalid(f"no tool {tool} is OpenProgram Image's")
    try:
        millis = max(int(params.get("ms") or 0), 0)
    except (TypeError, ValueError):
        millis = 0
    provider, _, model = str(params.get("model") or "").partition("/")
    mcp_serve.note_call(agent=call.agent, server=NAME, tool=tool, provider=provider if model else "", model=model,
                        started=time.time() - millis / 1000, millis=millis, error=str(params.get("error") or ""),
                        endpoint="stdio")
    return {}, None


async def handle(call: Call) -> tuple[Any, Optional[dict[str, Any]]]:
    if call.method == "initialize":
        return mcp_serve.initialize(
            call, "openprogram-image", "OpenProgram Image",
            f"{GENERATE_IMAGE} draws with the image model OpenProgram draws with and {GENERATE_VIDEO} makes a short "
            "video; images come back in the answer and at a URL, videos at a URL, nothing is saved in your "
            "project."), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": tools()}, None
    if call.method == MEDIA_MODEL_METHOD:
        params = call.params if isinstance(call.params, dict) else {}
        tool = str(params.get("tool") or "")
        if tool not in (GENERATE_IMAGE, GENERATE_VIDEO):
            return mcp_serve.invalid(f"no tool {tool} takes a model")
        try:
            return {"model": pick_model(tool, str(params.get("model") or ""), tool == GENERATE_VIDEO)}, None
        except ToolFailed as failed:
            return mcp_serve.invalid(str(failed))
    if call.method == CALLED_METHOD:
        return _called(call)
    if call.method == "tools/call":
        if call.tool == GENERATE_IMAGE:
            return await draw(call), None
        if call.tool == GENERATE_VIDEO:
            return await film(call), None
        if call.tool == GENERATION_RESULT:
            return await result(call, str(call.arguments.get("id") or "").strip()), None
        return mcp_serve.invalid(f"unknown tool {call.tool}: this server has {GENERATE_IMAGE}, {GENERATE_VIDEO} "
                                 f"and {GENERATION_RESULT}")
    return mcp_serve.not_found(call.method)


def get(request: Any, sub: str):
    """``GET …/image/files/<name>?t=<token>``: a kept image, while its token holds."""
    from fastapi.responses import PlainTextResponse, Response
    name = sub[len(FILES):] if sub.startswith(FILES) else ""
    found = read_file(name, request.query_params.get(TOKEN_PARAM) or "") if name else None
    if found is None:
        return PlainTextResponse("no such image: it is kept for an hour, and this link has expired or is "
                                 "not one\n", status_code=404)
    raw, mime = found
    return Response(raw, media_type=mime, headers={"Cache-Control": "private, max-age=3600",
                                                    "X-Content-Type-Options": "nosniff"})


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's image generation", handle, BODY, get=get))

__all__ = ["CALLED_METHOD", "FILES_META", "GENERATE_IMAGE", "GENERATE_VIDEO", "GENERATION_RESULT", "MEDIA_MODEL_METHOD",
           "NAME", "PENDING_META", "SERVER", "draw", "file_token", "film", "keep_file", "media_models", "model_prop",
           "opens", "pick_model", "pixels_of", "pixels_said", "read_file", "result", "tier", "tools", "video"]
