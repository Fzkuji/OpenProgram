"""DashScope's own media APIs: Alibaba's images, videos, speech and transcripts.

After yetone/magpie ``internal/gateway/draw_dashscope.go`` (``dashScopeDraws``,
``dashScopeRoot``, ``dashScopeSize``, ``dashScopeBody``, ``dashScopeSaid``,
``readDashScopeAnswer``), ``video_dashscope.go`` (``filmsDashScope``,
``dashScopeVideoBody``, ``dashScopeStarted``, ``dashScopeTask``,
``dashScopeVideoStatus``), ``speech_dashscope.go`` (``dashScopeAudio``,
``dashScopeVoice``, ``dashScopeSpeech``, ``dashScopeTranscription``,
``chatContentText``), ``gateway.go`` (``dashScope``) and
``internal/provider/presets.go`` (``alibabaPlanDrawers``,
``alibabaPlanVideos``, ``alibabaPlanSpeakers``, ``alibabaPlanTranscribers``)
(MIT License, Copyright (c) yetone).

A provider whose base URL is DashScope's (Alibaba Cloud Model Studio,
Bailian, the Qwen AI platform and Qwen Cloud, pay as you go or a Token Plan:
``dashscope*.aliyuncs.com``, ``*.maas.aliyuncs.com``,
``*.maas.qianwenaiapi.com``, ``*.maas.qwencloudapi.com``) is asked for these
on DashScope's own API under the host's root, with OpenProgram's API key for
the provider, the OpenAI shapes put in DashScope's and its answers back in
OpenAI's:

* Qwen-Image, Wan 2.7's image models and Z-Image draw at
  ``/api/v1/services/aigc/multimodal-generation/generation``; the images
  come back as the URLs DashScope gives (kept 24 hours);
* a Token Plan's Wan 3.0 and HappyHorse videos start at
  ``/api/v1/services/aigc/video-generation/video-synthesis`` (asynchronous,
  ``X-DashScope-Async: enable``) and are asked after at ``/api/v1/tasks/<id>``;
  the task names no model, so the video's id carries it;
* a qwen-audio TTS model reads aloud at
  ``/api/v1/services/audio/tts/SpeechSynthesizer``, the audio fetched from
  the URL the answer gives; a qwen-audio ASR model transcribes at
  multimodal-generation, the audio as a data URI.

A Token Plan's host (``token-plan.*``) lists the plan's image, video,
speech and transcription models, which its model list leaves out.
"""
from __future__ import annotations

import base64
import json
import os
from typing import Any, Optional

from . import media
from .conversion import GatewayError

#: The image, video, speech and transcription models a Token Plan makes
#: (magpie ``alibabaPlanDrawers``…); Qwen Cloud's plan also draws with
#: Qwen-Image 2.0.
PLAN_DRAWERS = ("qwen-image-3.0-pro", "wan2.7-image", "wan2.7-image-pro")
QWENCLOUD_PLAN_DRAWERS = ("qwen-image-2.0-pro", "qwen-image-2.0")
PLAN_VIDEOS = ("wan3.0-video", "happyhorse-1.1-t2v", "happyhorse-1.1-i2v", "happyhorse-1.1-r2v")
PLAN_SPEAKERS = ("qwen-audio-3.0-tts-plus",)
PLAN_TRANSCRIBERS = ("qwen-audio-3.0-asr-flash",)
#: The ratios DashScope's video API takes besides adaptive (magpie ``dashScopeVideoRatios``).
VIDEO_RATIOS = ("21:9", "16:9", "4:3", "1:1", "3:4", "9:16")
#: The caller's own video fields that go in input, not parameters (magpie ``dashScopeInput``).
VIDEO_INPUT = ("negative_prompt",)
#: A video form's fields kept as text (magpie ``formValue``'s for DashScope).
VIDEO_TEXT_FIELDS = ("resolution", "ratio", "negative_prompt")
#: The header DashScope starts a task with (magpie ``dashScopeAsync``).
ASYNC = {"X-DashScope-Async": "enable"}
#: The formats DashScope's speech is made in, with their types (magpie ``dashScopeSpeechTypes``).
SPEECH_TYPES = {"mp3": "audio/mpeg", "wav": "audio/wav", "pcm": "audio/pcm", "opus": "audio/ogg"}
#: The most bytes a speech file fetched from DashScope's URL may have (magpie ``maxSpeechBytes``).
MAX_SPEECH_BYTES = 256 << 20
#: OpenAI's voices, which no qwen-audio model has (magpie ``openAIVoices``' names).
OPENAI_VOICES = frozenset({"alloy", "ash", "ballad", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer",
                           "verse", "marin", "cedar"})


# Which providers and models

def is_dashscope(provider: str) -> bool:
    """A provider at DashScope's host (magpie ``dashScope``)."""
    host = media._host(media.native_base(provider))
    return (host.startswith("dashscope") and host.endswith(".aliyuncs.com")
            or host.endswith(".maas.aliyuncs.com")
            or host == "maas.qianwenaiapi.com" or host.endswith(".maas.qianwenaiapi.com")
            or host == "maas.qwencloudapi.com" or host.endswith(".maas.qwencloudapi.com"))


def _plan(provider: str) -> bool:
    """A Token Plan's host, whose plan names its media models."""
    return is_dashscope(provider) and media._host(media.native_base(provider)).startswith("token-plan.")


def plan_models(provider: str, kind: str) -> tuple[str, ...]:
    """The models of ``kind`` (``image``, ``video``, ``speech``,
    ``transcription``) a DashScope Token Plan makes (magpie ``planMedia``)."""
    if not _plan(provider):
        return ()
    if kind == "image":
        if media._host(media.native_base(provider)).endswith("qwencloudapi.com"):
            return PLAN_DRAWERS + QWENCLOUD_PLAN_DRAWERS
        return PLAN_DRAWERS
    return {"video": PLAN_VIDEOS, "speech": PLAN_SPEAKERS, "transcription": PLAN_TRANSCRIBERS}.get(kind, ())


def draws(provider: str, model_id: str) -> bool:
    """A model that draws on DashScope's multimodal-generation API (magpie
    ``dashScopeDraws``): Qwen-Image, Wan 2.7's image models, Z-Image. Older
    Wan text-to-image models draw on another, asynchronous API and are left
    to the OpenAI shape."""
    name = model_id.lower()
    return is_dashscope(provider) and (name.startswith("qwen-image") or name.startswith("wan2.7-image")
                                       or name == "z-image" or name.startswith("z-image-"))


def films(provider: str, model_id: str) -> bool:
    """One of a Token Plan's video models (magpie ``makesDashScopeVideo``)."""
    return model_id in plan_models(provider, "video")


def audio(provider: str, model_id: str, kind: str) -> bool:
    """A qwen-audio model of ``kind`` (``speech``, ``transcription``) asked
    at DashScope's own API (magpie ``dashScopeAudio``): one the plan names,
    or named ``qwen-audio-…-tts`` / ``-asr``."""
    if not is_dashscope(provider):
        return False
    if model_id in plan_models(provider, kind):
        return True
    name = model_id.lower()
    return name.startswith("qwen-audio") and ("-tts" if kind == "speech" else "-asr") in name


def root(provider: str) -> str:
    """The host's root DashScope's own API is under: the base with its
    compatible-mode, Anthropic or native path cut off (magpie ``dashScopeRoot``)."""
    base = media.native_base(provider).rstrip("/")
    for cut in ("/compatible-mode/", "/apps/", "/api/v1"):
        at = base.find(cut)
        if at >= 0:
            return base[:at]
    return base


# DashScope's answers

def said(body: bytes) -> str:
    """A DashScope error's words, ``{"code", "message"}``; ``""`` for none
    (magpie ``dashScopeSaid``)."""
    try:
        data = json.loads(body or b"null")
    except ValueError:
        return ""
    if not isinstance(data, dict):
        return ""
    code, message = str(data.get("code") or ""), str(data.get("message") or "")
    if not code and not message:
        return ""
    return f"{message} ({code})" if code else message


def refused(provider: str, url: str, status: int, body: bytes) -> GatewayError:
    """DashScope's refusal: its own words with their code, or the vendor's error."""
    error = media.vendor_error(provider, url, status, body)
    words = said(body)
    if not words or status in (401, 403):
        return error
    from http import HTTPStatus
    try:
        reason = HTTPStatus(status).phrase
    except ValueError:
        reason = ""
    return GatewayError(error.status, error.kind, f"{media._host(url)}: {status} {reason}: {words}".replace("  ", " "))


def _answer(body: bytes, url: str, what: str) -> dict[str, Any]:
    try:
        data = json.loads(body or b"null")
    except ValueError as exc:
        raise GatewayError(502, "api_error", f"{media._host(url)}: the answer isn't {what}: {exc}") from exc
    if not isinstance(data, dict):
        raise GatewayError(502, "api_error", f"{media._host(url)}: the answer isn't {what}: {body[:200]!r}")
    return data


def _short(body: bytes) -> str:
    return (body or b"")[:200].decode("utf-8", "replace")


# Images

def size_of(size: Any) -> str:
    """A size as DashScope takes it, ``W*H``; ``""`` for the model's own
    pick. A ratio is refused with what to send instead (magpie ``dashScopeSize``)."""
    size = str(size or "").strip()
    if not size or size.lower() == "auto":
        return ""
    if ":" in size:
        raise GatewayError(400, "invalid_request",
                           "DashScope's image models take no aspect ratio as size: give WIDTHxHEIGHT (e.g. "
                           "1328x1328, at most 2048x2048 in pixels), or leave size out for the model to pick one "
                           "from the prompt")
    return size.lower().replace("x", "*")


def _typed(value: Any) -> Any:
    """A form field read as the JSON it holds, when it is a bool, number,
    list or object (magpie ``formValue``)."""
    if not isinstance(value, str):
        return value
    try:
        typed = json.loads(value)
    except ValueError:
        return value
    return typed if isinstance(typed, (bool, int, float, list, dict)) else value


def draw_body(model_id: str, body: dict[str, Any], n: int, pictures: list[dict[str, Any]],
              mask: Optional[dict[str, Any]]) -> dict[str, Any]:
    """An images request as the multimodal-generation API takes it (magpie ``dashScopeBody``)."""
    if mask is not None:
        raise GatewayError(400, "invalid_request",
                           "DashScope's image models take no mask: say in the prompt which part of the image to change")
    if body.get("markup"):
        raise GatewayError(400, "invalid_request",
                           "DashScope's image models take no markup layer: say in the prompt what to change")
    size = size_of(body.get("size"))
    content: list[dict[str, str]] = [{"image": media.data_url(p)} for p in pictures]
    content.append({"text": str(body.get("prompt") or "")})
    # no watermark unless the caller asks for one (watermark: true)
    parameters: dict[str, Any] = {"watermark": False}
    if "watermark" in body and isinstance(_typed(body["watermark"]), bool):
        parameters["watermark"] = _typed(body["watermark"])
    if n > 1:
        parameters["n"] = n
    if size:
        parameters["size"] = size
    return {"model": model_id, "input": {"messages": [{"role": "user", "content": content}]},
            "parameters": parameters}


async def draw(provider: str, model_id: str, body: dict[str, Any], key: str, n: int,
               pictures: list[dict[str, Any]], mask: Optional[dict[str, Any]]) -> dict[str, Any]:
    """Draws on DashScope's own API (magpie ``drawDashScope``,
    ``readDashScopeAnswer``): every image of every choice; an answer with
    none says what DashScope said, or how it ended."""
    request = draw_body(model_id, body, n, pictures, mask)
    url = root(provider) + "/api/v1/services/aigc/multimodal-generation/generation"
    status, answer, _ = await media._send("POST", url, headers=media._bearer(key), json_body=request,
                                          timeout=media.DRAW_SECONDS)
    if status >= 400:
        raise refused(provider, url, status, answer)
    data = _answer(answer, url, "DashScope's")
    out: dict[str, Any] = {"images": [], "text": "", "revised": "", "input": 0, "output": 0}
    texts, ends = [], []
    output = data.get("output") if isinstance(data.get("output"), dict) else {}
    for choice in output.get("choices") or []:
        if not isinstance(choice, dict):
            continue
        message = choice.get("message") if isinstance(choice.get("message"), dict) else {}
        for part in message.get("content") or []:
            if not isinstance(part, dict):
                continue
            if part.get("image"):
                out["images"].append({"url": str(part["image"])})
            elif str(part.get("text") or "").strip():
                texts.append(str(part["text"]))
        end = str(choice.get("finish_reason") or "")
        if end and end != "stop":
            ends.append(end)
    out["text"] = "\n".join(texts)
    if not out["images"]:
        words = said(answer) or out["text"] or (f"it ended with {', '.join(ends)}" if ends else "")
        raise GatewayError(502, "api_error",
                           f"{media._host(url)} answered with no image" + (f": {words[:300]}" if words else ""))
    return out


# Videos

def video_body(model_id: str, f: Any) -> dict[str, Any]:
    """A videos request (``videos.Filming``) as DashScope's video-synthesis
    API takes it (magpie ``dashScopeVideoBody``): the prompt and frames in
    input, each frame's type saying what it is, the resolution and ratio
    from size unless the caller named their own, the length in whole
    seconds, the caller's other fields (watermark, audio, prompt_extend,
    seed…) as DashScope's own."""
    from .videos import aspect_among, pixel_resolution
    if len(f.references) > 10:
        raise GatewayError(400, "invalid_request",
                           f"DashScope takes at most 10 reference images, not {len(f.references)}")
    request_input: dict[str, Any] = {"prompt": f.prompt}
    parameters: dict[str, Any] = {}
    for k, v in f.extra.items():
        if f.form and k not in VIDEO_TEXT_FIELDS:
            v = _typed(v)
        (request_input if k in VIDEO_INPUT else parameters)[k] = v
    frames = ([(f.start, "first_frame")] if f.start else []) + ([(f.end, "last_frame")] if f.end else []) \
        + [(p, "reference_image") for p in f.references]
    if frames:
        request_input["media"] = [{"type": kind, "url": media.data_url(p)} for p, kind in frames]
    if "resolution" not in parameters:
        found = pixel_resolution(f.size)
        if found:
            parameters["resolution"] = found.upper()
    elif isinstance(parameters["resolution"], str):
        parameters["resolution"] = parameters["resolution"].strip().upper()
    if "ratio" not in parameters:
        size = f.size.strip()
        if ":" in size:
            a, _, b = size.partition(":")
            size = f"{a}x{b}"
        ratio = aspect_among(size, VIDEO_RATIOS)
        if ratio:
            parameters["ratio"] = ratio
    if f.seconds:
        try:
            parameters["duration"] = int(f.seconds.strip())
        except ValueError:
            raise GatewayError(400, "invalid_request", f"seconds {f.seconds!r} isn't a whole number of seconds, "
                                                       "as DashScope's video models take") from None
    parameters.setdefault("watermark", False)
    return {"model": model_id, "input": request_input, "parameters": parameters}


def video_url(provider: str) -> str:
    """Where a video is started (magpie ``dashScopeVideoURL``)."""
    return root(provider) + "/api/v1/services/aigc/video-generation/video-synthesis"


def started(provider: str, model_id: str, body: bytes) -> str:
    """The video's vendor id of DashScope's answer: the model and its task,
    as :func:`task` reads them back (magpie ``dashScopeStarted``)."""
    try:
        data = json.loads(body or b"null")
    except ValueError:
        data = None
    output = data.get("output") if isinstance(data, dict) and isinstance(data.get("output"), dict) else {}
    found = str(output.get("task_id") or "")
    if not found:
        words = said(body)
        if words:
            raise GatewayError(502, "api_error", f"{provider}: {words}")
        raise GatewayError(502, "api_error",
                           f"{provider} started no video: its answer had no output.task_id: {_short(body)}")
    return f"{model_id} {found}"


def task(theirs: str) -> tuple[str, str]:
    """``(model, task id)`` a video's vendor id holds (magpie ``dashScopeTask``)."""
    model_id, _, found = theirs.partition(" ")
    if not found or any(c in found for c in "/?#"):
        raise GatewayError(404, "not_found", "this isn't the id of a video OpenProgram started at DashScope")
    return model_id, found


def status_url(provider: str, theirs: str) -> str:
    from urllib.parse import quote
    return f"{root(provider)}/api/v1/tasks/{quote(task(theirs)[1], safe='')}"


def video_state(provider: str, theirs: str, body: bytes) -> tuple[dict[str, Any], str]:
    """``(state, video URL)`` of DashScope's answer on a task, as
    ``videos.video_object`` reads a state (magpie ``dashScopeVideoStatus``)."""
    model_id, _ = task(theirs)
    try:
        data = json.loads(body or b"null")
    except ValueError:
        data = None
    output = data.get("output") if isinstance(data, dict) and isinstance(data.get("output"), dict) else {}
    said_status = str(output.get("task_status") or "")
    if not said_status:
        words = said(body)
        if words:
            raise GatewayError(502, "api_error", f"{provider}: {words}")
        raise GatewayError(502, "api_error", f"{provider}'s answer isn't a video task's: {_short(body)}")
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    state: dict[str, Any] = {"model": model_id, "duration": usage.get("duration") or 0}
    url = ""
    if said_status == "SUCCEEDED":
        state["status"], url = "succeeded", str(output.get("video_url") or "")
    elif said_status == "RUNNING":
        state["status"] = "running"
    elif said_status in ("FAILED", "UNKNOWN"):
        # UNKNOWN: a task DashScope no longer has, past its 24 hours
        state["status"] = "failed"
        state["error"] = {"code": str(output.get("code") or ""), "message": str(output.get("message") or "")}
        if said_status == "UNKNOWN" and not state["error"]["message"]:
            state["status"], state["error"] = "expired", {"code": "expired", "message": ""}
    elif said_status == "CANCELED":
        state["status"] = "cancelled"
    else:  # PENDING
        state["status"] = "queued"
    return state, url


# Speech

def voice(model_id: str, asked: Any) -> str:
    """The voice DashScope reads in (magpie ``dashScopeVoice``): the
    caller's own, or the model's first for none and for OpenAI's names, which
    no qwen-audio model has."""
    value = str(asked or "").strip()
    if value and value.lower() not in OPENAI_VOICES:
        return value
    return "longanhuan_v3.6" if "flash" in model_id.lower() else "longanlingxin"


def speech_body(model_id: str, body: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """``(request, the audio's type)`` of a speech request for a qwen-audio
    TTS model (magpie ``dashScopeSpeech``): the input in the voice, OpenAI's
    instructions as DashScope's instruction, speed as its rate, in the
    format asked (mp3 by default). aac and flac, which it doesn't make, and
    a streamed answer are refused."""
    fmt = str(body.get("response_format") or "").lower() or "mp3"
    if fmt not in SPEECH_TYPES:
        raise GatewayError(400, "invalid_request", f"response_format {fmt!r} isn't one DashScope's speech is made "
                                                   "in: mp3 (the default), wav, pcm or opus")
    if body.get("stream_format") == "sse":
        raise GatewayError(400, "invalid_request",
                           "DashScope's speech is answered whole here: ask without stream_format sse")
    text = body.get("input") if isinstance(body.get("input"), str) else ""
    if not text.strip():
        raise GatewayError(400, "invalid_request", '"input" is empty: there is nothing to read aloud')
    request_input: dict[str, Any] = {"text": text, "voice": voice(model_id, body.get("voice")), "format": fmt}
    how = str(body.get("instructions") or "").strip()
    if how:
        request_input["instruction"] = how
    speed = body.get("speed")
    if isinstance(speed, (int, float)) and not isinstance(speed, bool) and speed > 0:
        request_input["rate"] = min(max(float(speed), 0.5), 2.0)
    return {"model": model_id, "input": request_input}, SPEECH_TYPES[fmt]


async def speak(provider: str, model_id: str, body: dict[str, Any], key: str) -> tuple[bytes, str, int]:
    """``(audio, its type, characters read)`` of a qwen-audio TTS model,
    the file fetched from the URL DashScope gives."""
    request, kind = speech_body(model_id, body)
    url = root(provider) + "/api/v1/services/audio/tts/SpeechSynthesizer"
    status, answer, _ = await media._send("POST", url, headers=media._bearer(key), json_body=request,
                                          timeout=media.RETRIEVE_SECONDS)
    if status >= 400:
        raise refused(provider, url, status, answer)
    data = _answer(answer, url, "DashScope's speech")
    output = data.get("output") if isinstance(data.get("output"), dict) else {}
    found = output.get("audio") if isinstance(output.get("audio"), dict) else {}
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    characters = int(usage.get("characters") or 0)
    if found.get("data"):
        try:
            return base64.b64decode(str(found["data"]), validate=True), kind, characters
        except ValueError:
            raise GatewayError(502, "api_error", f"{media._host(url)}: the speech's audio.data isn't base64") from None
    where = str(found.get("url") or "")
    if not where:
        words = said(answer)
        raise GatewayError(502, "api_error", f"{media._host(url)}: {words or 'the answer has no audio: ' + _short(answer)}")
    got, audio_bytes, _ = await media._send("GET", where, headers={}, timeout=media.RETRIEVE_SECONDS)
    if got != 200:
        raise GatewayError(502, "api_error", f"{media._host(url)}: the speech couldn't be fetched: {got}")
    if len(audio_bytes) > MAX_SPEECH_BYTES:
        raise GatewayError(502, "api_error", f"{media._host(url)}: the speech couldn't be fetched: it is over "
                                             f"{MAX_SPEECH_BYTES >> 20} MB")
    return audio_bytes, kind, characters


# Transcription

def _audio_kind(name: str, kind: str) -> tuple[str, str]:
    """``(format, type)`` of the audio file: by its name or type, wav by default."""
    fmt = os.path.splitext(name or "")[1].lower().lstrip(".")
    mime = (kind or "").split(";", 1)[0].strip().lower()
    if not fmt and mime.startswith("audio/"):
        fmt = mime.removeprefix("audio/").removeprefix("x-")
    fmt = {"": "wav", "wave": "wav", "mpeg": "mp3", "mpga": "mp3", "ogg": "opus", "oga": "opus"}.get(fmt, fmt)
    if not mime.startswith("audio/"):
        mime = "audio/" + fmt
    return fmt, mime


def chat_text(content: Any) -> str:
    """A chat message's content as text: a string, or its parts' text one
    after another (magpie ``chatContentText``)."""
    if isinstance(content, str):
        return content
    return "".join(str(p.get("text") or "") for p in content or [] if isinstance(p, dict))


def transcription_body(model_id: str, fields: dict[str, str], file: tuple[str, bytes, str],
                       operation: str) -> dict[str, Any]:
    """A transcription form as DashScope's multimodal-generation takes it
    for a qwen-audio ASR model (magpie ``dashScopeTranscription``): the file
    as a data URI, in the format its name or type says, the language as a
    hint. srt and vtt, which need timings per segment, and a translation,
    which it doesn't make, are refused; the prompt has no field there."""
    if operation == "translation":
        raise GatewayError(400, "invalid_request", f"{model_id} transcribes in the language spoken; DashScope's ASR "
                                                   "makes no translation: ask /v1/audio/transcriptions")
    fmt = (fields.get("response_format") or "").strip().lower()
    if fmt not in ("", "json", "text", "verbose_json"):
        raise GatewayError(400, "invalid_request",
                           f"response_format {fields.get('response_format')!r} isn't one DashScope's transcript can be "
                           "given back in: json (the default), text or verbose_json")
    if not file or not file[1]:
        raise GatewayError(400, "invalid_request", 'the form has no "file": send the audio as its file part')
    kind, mime = _audio_kind(file[0], file[2])
    parameters: dict[str, Any] = {"format": kind}
    language = (fields.get("language") or "").strip()
    if language:
        parameters["language_hints"] = [language]
    data = f"data:{mime};base64,{base64.b64encode(file[1]).decode('ascii')}"
    return {"model": model_id,
            "input": {"messages": [{"role": "user", "content": [
                {"type": "input_audio", "input_audio": {"data": data}}]}]},
            "parameters": parameters}


async def transcribe(provider: str, model_id: str, fields: dict[str, str], file: tuple[str, bytes, str],
                     operation: str, key: str) -> tuple[bytes, str]:
    """The transcript of a qwen-audio ASR model, in OpenAI's json (the
    default), text or verbose_json."""
    request = transcription_body(model_id, fields, file, operation)
    url = root(provider) + "/api/v1/services/aigc/multimodal-generation/generation"
    status, answer, _ = await media._send("POST", url, headers=media._bearer(key), json_body=request,
                                          timeout=media.RETRIEVE_SECONDS)
    if status >= 400:
        raise refused(provider, url, status, answer)
    data = _answer(answer, url, "DashScope's transcript")
    output = data.get("output") if isinstance(data.get("output"), dict) else {}
    text = str(output.get("text") or "")
    if not text and isinstance(output.get("sentence"), dict):
        text = str(output["sentence"].get("text") or "")
    choices = output.get("choices") if isinstance(output.get("choices"), list) else []
    if not text and choices and isinstance(choices[0], dict):
        text = chat_text((choices[0].get("message") or {}).get("content"))
    if not text and "output" not in data:
        words = said(answer)
        raise GatewayError(502, "api_error",
                           f"{media._host(url)}: {words or 'the answer has no transcript: ' + _short(answer)}")
    fmt = (fields.get("response_format") or "").strip().lower()
    if fmt == "text":
        return text.encode("utf-8"), "text/plain; charset=utf-8"
    if fmt == "verbose_json":
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        return json.dumps({"task": "transcribe", "language": (fields.get("language") or "").strip(),
                           "duration": usage.get("duration") or 0, "text": text, "segments": []}).encode(), \
            "application/json"
    return json.dumps({"text": text}).encode(), "application/json"
