"""OpenAI's Videos API at each vendor's own: ``/v1/videos`` and its content.

After yetone/magpie ``internal/gateway/video.go`` (``readFilming``,
``videosCreate``, ``startVideo``, ``videoStatus``, ``videoObject``,
``videosGet``, ``videosContent``, ``customVideoID``, ``grokVideoBody``,
``volcengineVideoBody``, ``arkVideoSize``, ``videoResolution``) and
``video_minimax.go`` (``minimaxVideoBody``, ``minimaxVideoStatus``,
``minimaxSaid``, ``minimaxWhy``) and ``video_dashscope.go`` (through
``dashscope.py``) (MIT License, Copyright (c) yetone).

``POST /v1/videos`` takes OpenAI's request, JSON or the multipart form
(``prompt``, ``model``, ``seconds``, ``size``, the frame to start from as
``input_reference``, the last frame as ``last_frame``, the subjects to draw
from as ``reference_images``), and starts the video where the model's
provider makes it, with OpenProgram's own API key for it:

* a model at an OpenAI-shaped videos API (Sora): ``<base>/videos``, the
  request as it came, the model id the provider's own;
* an xAI key's ``grok-imagine-video*``: ``/v1/videos/generations``, the
  duration in whole seconds, an aspect ratio and a resolution for the size;
* a Volcengine Ark (or BytePlus ModelArk) key's Seedance:
  ``/contents/generations/tasks``, the prompt and frames as ``content`` with
  their roles, Ark's own fields (``generate_audio``, ``seed``…) as sent;
* a MiniMax key's H3 models: ``/v2/video_generation``, with MiniMax's
  limits on length and resolution, and its refusals told in words;
* a DashScope Token Plan's Wan 3.0 and HappyHorse: DashScope's
  asynchronous video-synthesis, the prompt and frames as ``input`` with
  their types, the resolution and ratio from the size, DashScope's own
  fields (``watermark``, ``prompt_extend``, ``seed``…) as sent.

The answer is at once, with the video's id, which says the provider, the
vendor's id for the video, when it started and a mark of the key that
started it (a vendor keeps a video for that key), so the gateway keeps
nothing. ``GET /v1/videos/{id}`` asks the vendor how it goes and answers in
OpenAI's shape; ``GET /v1/videos/{id}/content`` sends the video. Not
served: WorkBuddy's videos, a signed-in WorkBuddy plan's, which OpenProgram
holds no credential for.
"""
from __future__ import annotations

import base64
import json
import math
import re
import time
from typing import Any, Optional
from urllib.parse import quote, urlparse

from . import dashscope, media
from .conversion import GatewayError

#: How long a vendor is given to answer each of a video's calls.
VIDEO_SECONDS = 300.0
#: The ratios Grok's video API takes (magpie ``grokVideoAspects``).
GROK_ASPECTS = ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3")
#: The ratios Seedance takes (magpie ``arkVideoRatios``).
ARK_RATIOS = ("16:9", "4:3", "1:1", "3:4", "9:16", "21:9")
#: Seedance's resolutions by the pixels of a 16:9 frame of each (magpie ``arkVideoTiers``).
ARK_TIERS = (("480p", 864 * 480), ("720p", 1280 * 720), ("1080p", 1920 * 1080), ("4k", 3840 * 2160))
#: Ark's create-task fields that are text, kept as text from a form.
ARK_TEXT_FIELDS = ("model", "ratio", "resolution", "safety_identifier", "callback_url", "service_tier",
                   "output_format", "omni_reference_task_type")
#: An Ark task's fields a video of OpenAI's shape has its own of.
ARK_OWN_FIELDS = ("id", "object", "model", "status", "progress", "created_at", "updated_at", "error", "prompt",
                  "size", "seconds")
#: Each MiniMax video model's resolutions and shortest length (magpie ``minimaxVideoLimits``).
MINIMAX_LIMITS = {"MiniMax-H3": (("768P", "2K"), 4), "MiniMax-H3-Highspeed": (("768P",), 4),
                  "MiniMax-H3-Lite": (("768P", "480P"), 4), "MiniMax-H3-Max": (("768P", "480P"), 5)}
MINIMAX_RATIOS = ("21:9", "16:9", "4:3", "1:1", "3:4", "9:16")
#: The fields of a videos request read here (magpie ``filmingRead``).
FILMING_READ = ("model", "prompt", "seconds", "size", "input_reference", "last_frame", "reference_images",
                "reference_images[]")
_ID_PART = re.compile(r"^[A-Za-z0-9_-]+$")


# A videos request

class Filming:
    """One videos request, whichever shape it came in (magpie ``filming``)."""

    def __init__(self) -> None:
        self.model = self.prompt = self.seconds = self.size = ""
        self.start: Optional[dict[str, Any]] = None
        self.end: Optional[dict[str, Any]] = None
        self.references: list[dict[str, Any]] = []
        self.extra: dict[str, Any] = {}
        self.form = False
        self.files: list[tuple[str, tuple[str, bytes, str]]] = []


def _upload(file: tuple[str, bytes, str]) -> dict[str, Any]:
    return {"mime": file[2] or "image/png", "data": file[1]}


def read_filming(fields: dict[str, Any], files: list[tuple[str, tuple[str, bytes, str]]],
                 form: bool = False) -> Filming:
    """A videos request read: ``fields`` a JSON body's or a form's
    (``form``), ``files`` a form's uploads (magpie ``readFilming``)."""
    f = Filming()
    f.form, f.files = form or bool(files), files
    f.model = str(fields.get("model") or "").strip()
    f.prompt = str(fields.get("prompt") or "")
    seconds = fields.get("seconds")
    f.seconds = str(int(seconds) if isinstance(seconds, float) and seconds.is_integer() else seconds or "").strip()
    f.size = str(fields.get("size") or "").strip()

    def one(value: Any, field: str) -> Optional[dict[str, Any]]:
        if value in (None, ""):
            return None
        picture = media.picture_of(value)
        if picture is None:
            raise GatewayError(400, "invalid_request", f"{field}: an image is a file, a data URL or a web address")
        return picture
    f.start = one(fields.get("input_reference"), "input_reference")
    f.end = one(fields.get("last_frame"), "last_frame")
    refs = fields.get("reference_images") or fields.get("reference_images[]") or []
    for item in refs if isinstance(refs, list) else [refs]:
        picture = one(item, "reference_images")
        if picture is not None:
            f.references.append(picture)
    for name, file in files:
        if name == "input_reference":
            f.start = _upload(file)
        elif name == "last_frame":
            f.end = _upload(file)
        elif name in ("reference_images", "reference_images[]"):
            f.references.append(_upload(file))
    f.extra = {k: v for k, v in fields.items() if k not in FILMING_READ}
    return f


# Sizes and ratios

def aspect_among(size: str, ratios: tuple[str, ...]) -> str:
    """The ratio of ``ratios`` nearest a ``WIDTHxHEIGHT`` (a ratio as given;
    ``""`` for neither, magpie ``aspectAmong``)."""
    width, sep, height = size.strip().lower().partition("x")
    if not sep:
        return size.strip() if ":" in size else ""
    try:
        x, y = float(width), float(height)
    except ValueError:
        return ""
    if x <= 0 or y <= 0:
        return ""
    best, distance = "", math.inf
    for ratio in ratios:
        a, b = (float(n) for n in ratio.split(":"))
        d = abs(math.log(x / y) - math.log(a / b))
        if d < distance:
            best, distance = ratio, d
    return best


def pixel_resolution(size: str) -> str:
    """``480p``, ``720p`` or ``1080p`` by a size's shorter side; ``""`` for no pixels."""
    width, sep, height = size.strip().lower().partition("x")
    try:
        x, y = float(width), float(height)
    except ValueError:
        return ""
    if not sep or x <= 0 or y <= 0:
        return ""
    short = min(x, y)
    return "1080p" if short >= 1080 else "720p" if short >= 720 else "480p"


def grok_resolution(model: str, size: str) -> str:
    """The resolution Grok is asked for (magpie ``videoResolution``):
    grok-imagine-video stops at 720p."""
    found = pixel_resolution(size)
    return "720p" if found == "1080p" and model == GROK_VIDEO else found


GROK_VIDEO = media.GROK_VIDEO


def ark_size(size: str) -> tuple[str, str]:
    """``(resolution, ratio)`` Ark is asked for a size in (magpie ``arkVideoSize``)."""
    size = size.strip().lower()
    for name, _ in ARK_TIERS:
        if size == name or name == "4k" and size == "2160p":
            return name, ""
    if ":" in size:
        a, _, b = size.partition(":")
        return "", aspect_among(f"{a}x{b}", ARK_RATIOS)
    width, sep, height = size.partition("x")
    try:
        x, y = float(width), float(height)
    except ValueError:
        return "", ""
    if not sep or x <= 0 or y <= 0:
        return "", ""
    resolution = min(ARK_TIERS, key=lambda tier: abs(math.log(x * y / tier[1])))[0]
    return resolution, aspect_among(size, ARK_RATIOS)


def parse_seconds(value: str) -> int:
    """A duration in whole seconds, however it was written: 6, "6", "6s", 6.0."""
    text = value.strip().lower().removesuffix("s").strip()
    try:
        number = float(text)
    except ValueError:
        raise GatewayError(400, "invalid_request", f"seconds {value!r} isn't a number of seconds") from None
    if not number.is_integer():
        raise GatewayError(400, "invalid_request", f"seconds {value!r} isn't a whole number of seconds")
    return int(number)


# Each vendor's request

def grok_body(model: str, f: Filming) -> dict[str, Any]:
    """``f`` as Grok's video API takes it (magpie ``grokVideoBody``)."""
    request: dict[str, Any] = {"model": model, "prompt": f.prompt}
    if f.seconds:
        request["duration"] = parse_seconds(f.seconds)
    ratio = aspect_among(f.size, GROK_ASPECTS)
    if ratio:
        request["aspect_ratio"] = ratio
    resolution = grok_resolution(model, f.size)
    if resolution:
        request["resolution"] = resolution
    if f.start is not None:
        request["image"] = {"url": media.data_url(f.start)}
    if f.references:
        request["reference_images"] = [{"url": media.data_url(p)} for p in f.references]
    return request


def _form_value(key: str, value: Any) -> Any:
    """A form field as Ark takes it: JSON read as what it is, but a text field (magpie ``formValue``)."""
    if not isinstance(value, str) or key in ARK_TEXT_FIELDS:
        return value
    try:
        typed = json.loads(value)
    except ValueError:
        return value
    return typed if isinstance(typed, (bool, float, int, list, dict)) and not isinstance(typed, str) else value


def ark_body(model: str, f: Filming) -> dict[str, Any]:
    """``f`` as Ark's content-generation API takes it (magpie
    ``volcengineVideoBody``): a content the caller sent kept, the prompt
    first when it has no text, the frames after it with their roles; a field
    of Ark's the caller names is never overridden."""
    request = {k: _form_value(k, v) if f.form else v for k, v in f.extra.items()}
    content = list(request.get("content") or []) if isinstance(request.get("content"), list) else []
    if f.prompt and not any(isinstance(e, dict) and e.get("type") == "text" for e in content):
        content.insert(0, {"type": "text", "text": f.prompt})
    for picture, role in ([(f.start, "first_frame")] if f.start else []) + ([(f.end, "last_frame")] if f.end else []) \
            + [(p, "reference_image") for p in f.references]:
        content.append({"type": "image_url", "image_url": {"url": media.data_url(picture)}, "role": role})
    request["model"], request["content"] = model, content
    if f.seconds:
        try:
            request.setdefault("duration", int(f.seconds))
        except ValueError:
            request.setdefault("duration", parse_seconds(f.seconds))
    resolution, ratio = ark_size(f.size)
    if ratio:
        request.setdefault("ratio", ratio)
    if resolution:
        request.setdefault("resolution", resolution)
    return request


def minimax_body(model: str, f: Filming) -> dict[str, Any]:
    """``f`` as MiniMax's video API takes it (magpie ``minimaxVideoBody``)."""
    allowed, shortest = MINIMAX_LIMITS.get(model, MINIMAX_LIMITS["MiniMax-H3"])
    frames = f.start is not None or f.end is not None
    if frames and f.references:
        raise GatewayError(400, "invalid_request", "MiniMax makes a video from a first or last frame, or from "
                                                   "reference images, not both: send one or the other")
    if len(f.references) > 9:
        raise GatewayError(400, "invalid_request", f"MiniMax takes at most 9 reference images, not {len(f.references)}")
    content: list[dict[str, Any]] = [{"type": "text", "text": f.prompt}]
    for picture, role in ([(f.start, "first_frame")] if f.start else []) + ([(f.end, "last_frame")] if f.end else []) \
            + [(p, "reference_image") for p in f.references]:
        content.append({"type": "image_url", "image_url": {"url": media.data_url(picture)}, "role": role})
    seconds = 5
    if f.seconds:
        try:
            seconds = int(f.seconds)
        except ValueError:
            seconds = parse_seconds(f.seconds)
    seconds = min(max(seconds, shortest), 15)
    request: dict[str, Any] = {"model": model, "content": content, "duration": seconds,
                               "resolution": _minimax_resolution(allowed, f)}
    if not frames:
        ratio = _minimax_ratio(f)
        if not ratio and (not f.references or model == "MiniMax-H3-Lite"):
            ratio = "16:9"
        if ratio:
            request["ratio"] = ratio
    if isinstance(f.extra.get("extra"), dict) and model == "MiniMax-H3-Max":
        request["extra"] = f.extra["extra"]
    return request


def _minimax_resolution(allowed: tuple[str, ...], f: Filming) -> str:
    said = f.extra.get("resolution")
    if isinstance(said, str) and said.strip():
        return said.strip().upper()  # what the model can't make the vendor says
    want = {"1080p": "2K", "720p": "768P", "480p": "480P"}.get(pixel_resolution(f.size), "")
    if want in allowed:
        return want
    if want in ("2K", "480P") and "768P" in allowed:
        return "768P"
    return allowed[0]


def _minimax_ratio(f: Filming) -> str:
    size = f.size
    if isinstance(f.extra.get("ratio"), str) and f.extra["ratio"].strip():
        size = f.extra["ratio"].strip()
    if size.lower() == "adaptive":
        return "adaptive"
    if ":" in size:
        a, _, b = size.partition(":")
        size = f"{a}x{b}"
    return aspect_among(size, MINIMAX_RATIOS)


_MINIMAX_CODE = re.compile(r"\((\d{3,5})\)\s*$")


def minimax_said(body: bytes) -> tuple[str, str]:
    """``(message, code)`` of a MiniMax refusal (magpie ``minimaxSaid``)."""
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return "", ""
    if not isinstance(data, dict):
        return "", ""
    error = data.get("error") if isinstance(data.get("error"), dict) else {}
    message = str(error.get("message") or "")
    base = data.get("base_resp") if isinstance(data.get("base_resp"), dict) else {}
    if not message and base.get("status_code"):
        return str(base.get("status_msg") or ""), str(base["status_code"])
    found = _MINIMAX_CODE.search(message)
    return message, found.group(1) if found else ""


def minimax_why(code: str, status: int = 0) -> str:
    """What a MiniMax code means for the user (magpie ``minimaxWhy``)."""
    if code in ("1004", "2049") or not code and status == 401:
        return "MiniMax turned the API key away: it is wrong, or was deleted. Put a working key in the MiniMax provider"
    if code == "1008" or not code and status == 402:
        return ("the MiniMax account is out of balance: H3 videos are paid from the pay-as-you-go balance. "
                "Top it up on MiniMax's platform")
    if code == "1026":
        return "MiniMax refused the prompt or images as sensitive content: change what the video asks for"
    if code == "1027":
        return "MiniMax refused the video it made as sensitive content: change what the video asks for"
    if code in ("2061", "2068", "2057"):
        return ("this MiniMax key's plan doesn't make H3 videos: a Token Plan or video package doesn't cover H3; "
                "it needs a pay-as-you-go API key")
    if code in ("1002", "1045") or not code and status == 429:
        return ("MiniMax is making as many videos as this account may at once, or was asked too often: "
                "try again shortly")
    return ""


# Where each vendor is asked

def _minimax_root(provider: str) -> str:
    parsed = urlparse(media.native_base(provider))
    return f"{parsed.scheme}://{parsed.netloc}"


def maker(provider: str, model_id: str) -> str:
    """How the provider makes ``model_id``'s videos: ``xai``, ``ark``,
    ``minimax``, ``dashscope`` or ``openai`` (an OpenAI-shaped videos API)."""
    found = media.vendor(provider)
    if found == "xai" and model_id.startswith(GROK_VIDEO):
        return "xai"
    if found == "dashscope" and dashscope.films(provider, model_id):
        return "dashscope"
    if found in ("ark", "minimax"):
        return found
    return "openai"


def _start_at(provider: str, kind: str) -> tuple[str, str]:
    """Where a video is started, and the field of the answer naming it."""
    if kind == "xai":
        return media.native_base(provider) + "/videos/generations", "request_id"
    if kind == "ark":
        return media.native_base(provider) + "/contents/generations/tasks", "id"
    if kind == "minimax":
        return _minimax_root(provider) + "/v2/video_generation", "task_id"
    if kind == "dashscope":
        return dashscope.video_url(provider), "task_id"
    return media.openai_base(provider) + "/videos", "id"


def _status_at(provider: str, kind: str, theirs: str) -> str:
    if kind == "xai":
        return f"{media.native_base(provider)}/videos/{quote(theirs, safe='')}"
    if kind == "ark":
        return f"{media.native_base(provider)}/contents/generations/tasks/{quote(theirs, safe='')}"
    if kind == "minimax":
        return f"{_minimax_root(provider)}/v2/query/video_generation/{quote(theirs, safe='')}"
    if kind == "dashscope":
        return dashscope.status_url(provider, theirs)
    return f"{media.openai_base(provider)}/videos/{quote(theirs, safe='')}"


# Ids

def video_id(provider: str, theirs: str, started: int, key: str) -> str:
    """The id of a video a provider is making (magpie ``customVideoID``): its
    provider, its id there (in base64, as it may hold dots), when it started
    and the key that started it."""
    encoded = base64.urlsafe_b64encode(theirs.encode("utf-8")).decode("ascii").rstrip("=")
    return f"video_{provider}.{encoded}.{started}.{media.key_mark(key)}"


def parse_video_id(value: str) -> tuple[str, str, int, str]:
    """``(provider, the provider's id, start, key mark)`` of :func:`video_id`'s."""
    rest = value.removeprefix("video_") if value.startswith("video_") else ""
    parts = rest.split(".")
    if len(parts) != 4 or not all(_ID_PART.match(p) for p in (parts[0], parts[1], parts[3])) \
            or not parts[2].isdigit():
        raise GatewayError(404, "not_found", f"{value!r} isn't the id of a video OpenProgram is making")
    theirs = base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)).decode("utf-8", "replace")
    return parts[0], theirs, int(parts[2]), parts[3]


# The video's state

def video_object(video_id_: str, model: str, started: int, state: dict[str, Any], f: Optional[Filming] = None,
                 ark: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """A video as OpenAI's API gives it, from a vendor's state (magpie
    ``videoObject``): ``status`` ``queued``, ``in_progress``, ``completed``
    or ``failed``, its progress, length, and an Ark task's own fields."""
    said = str(state.get("status") or "").lower()
    progress = int(state.get("progress") or 0)
    if said in ("done", "succeeded", "success", "completed"):
        status, progress = "completed", 100
    elif said in ("running", "processing", "in_progress"):
        status = "in_progress"
    elif said in ("failed", "fail", "expired", "cancelled"):
        status = "failed"
    else:
        status = "in_progress" if progress > 0 else "queued"
    out: dict[str, Any] = {"id": video_id_, "object": "video", "created_at": started, "status": status,
                           "progress": progress, "model": model}
    if f is not None and f.prompt:
        out["prompt"] = f.prompt
    if f is not None and f.size:
        out["size"] = f.size
    duration = (state.get("video") or {}).get("duration") if isinstance(state.get("video"), dict) else None
    duration = duration or state.get("duration")
    if isinstance(duration, (int, float)) and duration > 0:
        out["seconds"] = format(duration, "g")
    elif f is not None and f.seconds:
        out["seconds"] = f.seconds
    for key, value in (ark or {}).items():
        if key not in ARK_OWN_FIELDS:
            out[key] = value
    if status == "failed":
        error = state.get("error") if isinstance(state.get("error"), dict) else {}
        code, message = str(error.get("code") or ""), str(error.get("message") or "")
        if said == "expired" and ark is not None:
            code, message = "expired", ("the task timed out: Volcengine Ark ended it unfinished once its "
                                        "execution_expires_after had passed")
        elif said == "expired":
            code, message = "expired", "the vendor no longer keeps this video"
        elif said == "cancelled":
            code, message = "cancelled", "the video was cancelled"
        out["error"] = {"code": code, "message": message or "the video failed"}
    return out


def _state(kind: str, data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """``(state, video URL)`` of a vendor's answer on a video."""
    if kind == "minimax":
        task = data.get("task") if isinstance(data.get("task"), dict) else {}
        content = task.get("content") if isinstance(task.get("content"), dict) else {}
        error = task.get("error") if isinstance(task.get("error"), dict) else {}
        state = {"status": task.get("status"), "model": task.get("model"), "duration": task.get("duration")}
        if str(task.get("status") or "") == "failed":
            code = str(error.get("code") or "").strip('"')
            why = minimax_why(code)
            message = str(error.get("message") or "the video failed")
            state["error"] = {"code": code, "message": f"{why} — MiniMax: {message} ({code})" if why else message}
        return state, str(content.get("url") or "")
    video = data.get("video") if isinstance(data.get("video"), dict) else {}
    content = data.get("content") if isinstance(data.get("content"), dict) else {}
    return data, str(video.get("url") or content.get("video_url") or "")


# The routes

async def create(fields: dict[str, Any], files: list[tuple[str, tuple[str, bytes, str]]], *,
                 harness: str, form: bool = False) -> dict[str, Any]:
    """``POST /v1/videos``: the video started where its model's provider
    makes it, answered at once with its id (magpie ``videosCreate``)."""
    f = read_filming(fields, files, form)
    if not f.prompt.strip() and not (isinstance(f.extra.get("content"), list) and f.extra["content"]):
        raise GatewayError(400, "invalid_request", "prompt is required")
    provider, model_id = media.resolve(fields.get("model"), "video", "make videos with")
    kind = maker(provider, model_id)
    if kind == "openai" and not media.openai_base(provider):
        raise GatewayError(400, "invalid_request", f"{provider} has no videos API OpenProgram can reach")
    key = media._key(provider)
    url, field = _start_at(provider, kind)
    headers = media._bearer(key)
    if kind == "openai":
        sent = {**fields, "model": model_id}
        if f.form:
            status, answer, _ = await media._send("POST", url, headers=headers,
                                                  data={k: str(v) for k, v in sent.items()}, files=files,
                                                  timeout=VIDEO_SECONDS)
        else:
            status, answer, _ = await media._send("POST", url, headers=headers, json_body=sent, timeout=VIDEO_SECONDS)
    else:
        body = {"xai": grok_body, "ark": ark_body, "minimax": minimax_body,
                "dashscope": dashscope.video_body}[kind](model_id, f)
        if kind == "dashscope":
            headers = {**headers, **dashscope.ASYNC}
        status, answer, _ = await media._send("POST", url, headers=headers, json_body=body, timeout=VIDEO_SECONDS)
    if kind == "dashscope":
        if status >= 400:
            raise dashscope.refused(provider, url, status, answer)
        theirs = dashscope.started(provider, model_id, answer)
        media._record(provider, model_id, media.native_base(provider), harness, 0, 0)
        started = int(time.time())
        return video_object(video_id(provider, theirs, started, key), f"{provider}/{model_id}", started,
                            {"status": "queued"}, f)
    if kind == "minimax":
        message, code = minimax_said(answer)
        if status >= 400 or message:
            why = minimax_why(code, status)
            raise GatewayError(502 if status < 400 else status, "api_error",
                               f"{why} — {provider}: {message} ({code})" if why else f"{provider}: {message or status}")
    if status >= 400:
        raise media.vendor_error(provider, url, status, answer)
    data = media._json(answer, provider, "a video's")
    theirs = str(data.get(field) or "")
    if not theirs:
        raise GatewayError(502, "api_error", f"{provider} started no video")
    media._record(provider, model_id, media.native_base(provider), harness, 0, 0)
    started = int(time.time())
    ours = video_id(provider, theirs, started, key)
    if kind == "openai":
        out = dict(data)
        out["id"] = ours
        if isinstance(data.get("model"), str) and data["model"]:
            out["model"] = f"{provider}/{data['model']}"
        return out
    return video_object(ours, f"{provider}/{model_id}", started, {"status": "queued"}, f)


def _maker_of(value: str) -> tuple[str, str, int, str, str]:
    """``(provider, vendor id, start, key, kind)`` of a video's id, while the
    key that started it is still OpenProgram's (magpie ``videoMaker``)."""
    provider, theirs, started, mark = parse_video_id(value)
    if provider not in media._providers():
        raise GatewayError(404, "not_found", f"no provider {provider!r} makes videos here")
    key = media._key(provider)
    if media.key_mark(key) != mark:
        raise GatewayError(404, "not_found", f"this video was started with a key of {provider} that is no longer "
                                             "on: turn it back on to get the video")
    found = media.vendor(provider)
    kind = found if found in ("ark", "minimax", "dashscope", "xai") else "openai"
    if kind == "openai" and not media.openai_base(provider):
        raise GatewayError(404, "not_found", f"no provider {provider!r} makes videos here")
    return provider, theirs, started, key, kind


async def _ask(provider: str, kind: str, theirs: str, key: str) -> dict[str, Any]:
    url = _status_at(provider, kind, theirs)
    status, answer, _ = await media._send("GET", url, headers=media._bearer(key), timeout=VIDEO_SECONDS)
    if status >= 400:
        raise media.vendor_error(provider, url, status, answer)
    return media._json(answer, provider, "a video's")


async def _look(provider: str, kind: str, theirs: str, key: str) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """``(state, video URL, the vendor's answer)`` of a video at a vendor's own API."""
    if kind == "dashscope":
        url = _status_at(provider, kind, theirs)
        status, answer, _ = await media._send("GET", url, headers=media._bearer(key), timeout=VIDEO_SECONDS)
        if status >= 400:
            raise dashscope.refused(provider, url, status, answer)
        state, found = dashscope.video_state(provider, theirs, answer)
        return state, found, {}
    data = await _ask(provider, kind, theirs, key)
    state, found = _state(kind, data)
    return state, found, data


async def get(value: str) -> dict[str, Any]:
    """``GET /v1/videos/{id}``: how the video goes, in OpenAI's shape (magpie ``videosGet``)."""
    provider, theirs, started, key, kind = _maker_of(value)
    if kind == "openai":
        data = await _ask(provider, kind, theirs, key)
        out = dict(data)
        out["id"] = value
        if isinstance(data.get("model"), str) and data["model"]:
            out["model"] = f"{provider}/{data['model']}"
        return out
    state, _, data = await _look(provider, kind, theirs, key)
    model = str(state.get("model") or "")
    return video_object(value, f"{provider}/{model}" if model else provider, started, state,
                        ark=data if kind == "ark" else None)


async def content(value: str, variant: str = "") -> tuple[bytes, str]:
    """``GET /v1/videos/{id}/content``: the video (an OpenAI-shaped API's
    thumbnail or spritesheet too, ``variant``), as the vendor sends it
    (magpie ``videosContent``)."""
    provider, theirs, _, key, kind = _maker_of(value)
    if kind == "openai":
        url = f"{_status_at(provider, kind, theirs)}/content"
        status, answer, said = await media._send("GET", url, headers=media._bearer(key),
                                                 params={"variant": variant} if variant else None,
                                                 timeout=VIDEO_SECONDS)
        if status >= 400:
            raise media.vendor_error(provider, url, status, answer)
        return answer, said or "video/mp4"
    state, url, _ = await _look(provider, kind, theirs, key)
    if not url:
        raise GatewayError(404, "not_found", f"the video isn't made yet: it is {state.get('status') or 'queued'}")
    status, answer, said = await media._send("GET", url, headers={}, timeout=VIDEO_SECONDS)
    if status >= 400:
        raise media.vendor_error(provider, url, status, answer)
    return answer, said if said.startswith("video/") else "video/mp4"
