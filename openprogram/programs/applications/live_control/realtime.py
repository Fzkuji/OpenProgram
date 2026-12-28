"""Realtime session bridging microphone input and screen frames to the model.

Connects to OpenProgram's realtime gateway (or an injectable backend in tests),
paces screen frames by voice/tool activity, handles server-VAD barge-in and
streaming text replies. The voice model operates controls directly and delegates
longer work to independent, addressable Agent turns.
"""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from dataclasses import dataclass, field, replace
import json
import logging
import math
import re
import time
from typing import Any, Awaitable, Callable, Protocol
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import uuid

_log = logging.getLogger(__name__)

from . import codex_voice, computer_status, direct_tools, host, mac_apps, macos_capture, pointing, task_control, vision, window_actions, window_steps
from .commands import MUTATING, Command, Rejected, parse_element_ref, to_frame_pixels
from .elements import ElementTracker
from .executor import LiveExecutor
from .frames import Frame, FrameRing, FrameSource, diff_box, pictures_differ
from .killswitch import KillSwitch
from .recall import RECALL_TOOL
from .voice_commands import match_voice_command

# About a minute: a network that changes, or a computer that wakes, needs that long.
RECONNECT_BACKOFFS: tuple[float, ...] = (0.5, 1.0, 2.0, 5.0, 5.0, 10.0, 15.0, 15.0)
# 2 seconds of 24 kHz 16-bit mono PCM16 audio.
RECONNECT_AUDIO_MAX_BYTES: int = 24000 * 2 * 2
RECONNECT_HISTORY_TURNS: int = 6
# A connection that lasted this long was a working one: the attempts to replace it are counted from the start.
STEADY_CONNECTION_S: float = 10.0
EXEC_FRAME_INTERVAL_S: float = 0.2
# How long a program gets to draw what a step did before the picture for the model is taken, and how long that
# picture may take.
SETTLE_S: float = 0.12
LOOK_S: float = 1.5
# What the user said is written down apart from the model's answer to it; a request waits this long for its words.
WORDS_S: float = 1.0
# How long a connection waits for what is known of earlier work, and the model for what it looks up.
BACKGROUND_S: float = 2.0
RECALL_S: float = 5.0
# A service that never says when the user stopped speaking is not waited for longer than this.
SPEECH_MAX_S: float = 15.0
# How often an answer the service failed to give is asked for again, and the longest wait it may name.
ANSWER_RETRIES: int = 3
ANSWER_RETRY_MAX_S: float = 20.0
_RETRYABLE = frozenset({"rate_limit_exceeded", "server_error"})
_TRY_AGAIN_IN = re.compile(r"try again in (\d+(?:\.\d+)?)\s*(ms|s)", re.IGNORECASE)

_GUIDE_TOOL_NAMES = frozenset({"annotate", "overlay", "remain_silent"})
_PAGE_READS = frozenset({"tabs", "read", "find", "more"})
# The page's text that the result of a quick step carries.
_PAGE_CHARS = 2000


_SHOW_APP = {
    "type": "function",
    "name": "show_app",
    "description": (
        "Open a Mac application or bring its existing window to the front for the user. "
        "Use the app name from the conversation. Returns the verified window state or the reason it failed."
    ),
    "parameters": {
        "type": "object",
        "properties": {"app": {"type": "string", "description": "The application name or bundle identifier."}},
        "required": ["app"],
        "additionalProperties": False,
    },
}


def realtime_tools_for_mode(mode: str, *, recall: bool = False) -> list[dict[str, Any]]:
    """The tools of the voice model; in Guide mode none that operates anything."""
    tools = [tool for tool in TOOLS if mode != "dry-run" or tool["name"] in _GUIDE_TOOL_NAMES]
    if mode != "dry-run":
        tools.insert(0, computer_status.tool())
        tools.extend([task_control.TOOL, direct_tools.TOOL])
        if host.system() == "darwin":
            tools.append(_SHOW_APP)
            tools.append(mac_apps.TOOL if mode == "drive" else mac_apps.BACKGROUND_TOOL)
    if mode == "background" and host.system() == "darwin":
        tools.extend((window_steps.TOOL, window_actions.OBSERVE, window_actions.TOOL))
    return [*tools, RECALL_TOOL] if recall else tools


TOOLS = [
    {
        "type": "function",
        "name": "quick_step",
        "description": (
            'Direct computer input. Use one command. No delegated task needed. look (fresh screen) | '
            + vision.HELP + 'Prefer exact labels and current refs: click "Name" [right] | double "Name" | drag "Source" "Destination" | '
            'click #ID [right] | double #ID | drag #ID #ID | click X Y [right|left|middle] [xN] | double X Y | '
            'drag X1 Y1 X2 Y2 | move X Y | scroll X Y DX DY | scroll #ID DX DY (positive DY = down) | '
            'type "text" | press KEY or press cmd+shift+s | hold opt | release opt | release all | wait MS. '
            'Use pixels from the latest image. Check the next image for the result. '
            'open "App name" (background where supported). '
            'Built-in browser: page open "URL" | page go "URL" | page tabs | page read [TAB] | page find "text" | '
            'page more | page click REF | page type REF "text" [submit] | page press KEY | '
            'page scroll up|down | page back | page forward | page reload | page close TAB.'
        ),
        "parameters": {
            "type": "object",
            "properties": {"line": {"type": "string"}, **vision.FIELDS},
            "required": ["line"],
        },
    },
    {
        "type": "function",
        "name": "annotate",
        "description": "Draw a temporary visual highlight/label on the user's screen (by #ID/T1 element ref or x/y coordinates).",
        "parameters": {
            "type": "object",
            "properties": {
                "ref": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "w": {"type": "number"},
                "h": {"type": "number"},
                "label": {"type": "string"},
            },
            "required": ["label"],
        },
    },
    {
        "type": "function",
        "name": "overlay",
        "description": (
            "Draw, smoothly update in place, or clear persistent visual elements directly on the desktop screen "
            "(text/giant words, floating cards, circles, boxes, arrows, pins). Reuse the same `id` with op='update' "
            "and `fontSize` or `scale` to resize/move/recolor without recreating. `text` stands inside a box, in its "
            "middle; `label` is a small tag above it."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "op": {"type": "string", "enum": ["upsert", "update", "remove", "clear"]},
                "id": {"type": "string"},
                "kind": {"type": "string", "enum": ["text", "card", "circle", "box", "arrow", "pin"]},
                "center": {"type": "boolean"},
                "ref": {"type": "string"},
                "x": {"type": "number"},
                "y": {"type": "number"},
                "w": {"type": "number"},
                "h": {"type": "number"},
                "r": {"type": "number"},
                "x2": {"type": "number"},
                "y2": {"type": "number"},
                "text": {"type": "string"},
                "title": {"type": "string"},
                "label": {"type": "string"},
                "fontSize": {"type": "number"},
                "scale": {"type": "number"},
                "color": {"type": "string"},
                "bg": {"type": "string"},
                "weight": {"type": "number"},
                "opacity": {"type": "number"},
            },
            "required": ["op"],
        },
    },
    codex_voice.RUN_TASK_TOOL,
    codex_voice.REMAIN_SILENT_TOOL,
]


@dataclass
class LiveEvent:
    kind: str  # tool_call | audio | transcript | answered | barge_in | speech_stopped | error | closed (with the reason as text)
    call_id: str = ""
    name: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    #: Of a tool call whose arguments could not be read: what the model is told. The call is not run.
    unreadable: str = ""
    text: str = ""
    #: Of an error: what the service calls it.
    code: str = ""
    audio_pcm: bytes = b""
    role: str = ""
    item_id: str = ""
    content_index: int = 0
    # The view that led to a tool call can differ from the latest image by the time it reaches the executor.
    source: FrameSource | None = None


def call_event(call_id: str, name: str, written: Any, *, item_id: str) -> LiveEvent:
    """The event of a tool call whose arguments the model wrote as ``written``."""
    from openprogram.models.providers.streams.tool_arguments import read_tool_arguments

    read = read_tool_arguments(written)
    return LiveEvent(
        kind="tool_call", call_id=call_id, name=name, arguments=read.arguments,
        unreadable=read.unreadable.reading_error if read.unreadable is not None else "",
        role="assistant", item_id=item_id,
    )


class RealtimeBackend(Protocol):
    max_fps: float
    resume_handle: str | None

    async def connect(self, system_prompt: str, tools: list[dict[str, Any]]) -> None: ...
    async def send_audio(self, pcm: bytes, sample_rate: int = 24000) -> None: ...
    async def send_frame(self, frame: Frame, *, note: str = "") -> None: ...
    async def send_text(self, text: str, *, respond: bool = False) -> None: ...
    async def send_tool_result(self, call_id: str, output: dict[str, Any], *, respond: bool = True) -> None: ...
    async def events(self): ...
    async def close(self) -> None: ...


def _live_error(message: str, *, code: str, status_code: int = 400) -> Exception:
    from .session import LiveControlError

    return LiveControlError(message, code=code, status_code=status_code)


def _format_realtime_error(msg: dict[str, Any]) -> str:
    err = msg.get("error")
    if isinstance(err, dict):
        text = str(err.get("message") or "").strip()
        if text:
            return text
        code = str(err.get("code") or "").strip()
        if code:
            return code
    return str(err or msg)


def close_reason(exc: BaseException) -> str:
    return str(getattr(exc, "reason", "") or exc)


def _unanswered(response: Any) -> LiveEvent | None:
    """The error of an answer that failed or was cut short. One the person talked over is ``cancelled`` and no error."""
    if not isinstance(response, dict) or response.get("status") not in ("failed", "incomplete"):
        return None
    details = response.get("status_details")
    details = details if isinstance(details, dict) else {}
    err = details.get("error")
    err = err if isinstance(err, dict) else {}
    code = str(err.get("code") or err.get("type") or details.get("reason") or "")
    # The page has the sentence for "not_finished", for a service that gives none.
    return LiveEvent("error", code=code, text=str(err.get("message") or "").strip() or "not_finished")


def _retry_delay(failed: LiveEvent, attempt: int) -> float:
    named = _TRY_AGAIN_IN.search(failed.text)
    if named is None:
        return float(2 ** attempt)
    return min(ANSWER_RETRY_MAX_S, float(named[1]) / (1000.0 if named[2].lower() == "ms" else 1.0) + 0.1)


def _concerns_nobody(ev: LiveEvent) -> bool:
    """An error about a request of ours that came too late, or one the reconnection that follows takes care of."""
    return (
        ev.code in ("response_cancel_not_active", "conversation_already_has_active_response", "session_expired")
        or ev.code.startswith(("item_delete_", "item_truncate_"))
        or "already shorter than" in ev.text  # a truncation past the end of the audio
    )


def _is_dashscope_host(host: str) -> bool:
    low = (host or "").lower()
    return (
        (low.startswith("dashscope") and low.endswith(".aliyuncs.com"))
        or low.endswith(".maas.aliyuncs.com")
        or low == "maas.qianwenaiapi.com"
        or low.endswith(".maas.qianwenaiapi.com")
        or low == "maas.qwencloudapi.com"
        or low.endswith(".maas.qwencloudapi.com")
    )


def _is_dashscope_realtime(provider: str, url: str = "") -> bool:
    from openprogram.models.gateway import dashscope as gw_ds, media, realtime as gw_rt

    if "dashscope" in (provider or "").lower():
        return True
    if url:
        parsed = urlparse(url)
        if _is_dashscope_host(parsed.hostname or "") or parsed.path.rstrip("/").endswith("/api-ws/v1/realtime"):
            return True
    try:
        if gw_ds.is_dashscope(provider):
            return True
    except Exception:
        _log.debug("dashscope provider check failed", exc_info=True)
    try:
        base = media.openai_base(provider)
        if base and gw_rt.dashscope_base(base):
            return True
    except Exception:
        _log.debug("dashscope base check failed", exc_info=True)
    return False


def _azure_realtime_url(provider: str, model_id: str) -> str:
    from openprogram.models.gateway import media

    base = (media.native_base(provider) or "").rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return ""
    path = parsed.path.rstrip("/")
    if not path.endswith("/realtime"):
        path += "/realtime"
    query = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "model"]
    query.append(("model", model_id))
    scheme = "wss" if parsed.scheme == "https" else "ws"
    return urlunparse((scheme, parsed.netloc, path, "", urlencode(query), ""))


class GatewayRealtimeBackend:
    """Connects to an OpenAI Realtime GA-compatible endpoint via OpenProgram gateway helpers."""

    max_fps: float = 5.0
    # This is a gap between reply events, never a time limit on a tool or an entire task.
    REPLY_STALL_S = 15.0
    DEFAULT_CONNECT_TIMEOUT_S: float = 10.0

    def __init__(
        self,
        model_ref: str,
        *,
        beta: str = "",
        voice: str | None = None,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        key_owner: Any = None,
        dialer: Callable[[str, dict[str, str], list[str]], Awaitable[Any]] | None = None,
    ) -> None:
        self.model_ref = model_ref
        self.beta = beta
        # Retain explicit audio requests for direct adapter callers. Live Control uses text.
        self.voice = voice
        self._reply_deadline: float | None = None
        self._receiving: asyncio.Timeout | None = None
        self._connect_timeout_s = max(0.01, float(connect_timeout_s))
        self._key_owner = key_owner
        self._dialer = dialer
        self.resume_handle: str | None = None
        self._upstream = None
        self._closed = False
        self._image_items: dict[int | None, str] = {}
        self._shown_source: FrameSource | None = None
        self._response_source: FrameSource | None = None
        self._active_response = False
        self._active_response_id = ""
        self._finished_response_ids: deque[str] = deque(maxlen=128)
        self._response_create_in_flight = False
        self._pending_response_create = False
        self._cancel_sent = False
        # An answer already asked for that has not begun is cancelled as soon as it does.
        self._cancel_next = False
        # Whether the answer that runs calls a tool: the result of the call asks for the next one.
        self._calls_tool = False
        # Calls whose result the service does not have: it can answer once it has them all.
        self._open_calls: set[str] = set()
        self._received_calls: deque[str] = deque(maxlen=256)
        self._retries = 0
        self._retry_task: asyncio.Task[None] | None = None
        self._prefetched: deque[dict[str, Any]] = deque()

    async def _close_upstream(self, code: int = 1000, reason: str = "closed") -> None:
        upstream = self._upstream
        self._upstream = None
        if upstream is not None:
            try:
                await upstream.close(code, reason)
            except Exception:
                _log.debug("realtime upstream close failed", exc_info=True)

    async def connect(self, system_prompt: str, tools: list[dict[str, Any]]) -> None:
        from openprogram.models.gateway import key_scope, media, realtime as gw_rt
        from openprogram.models.gateway.conversion import GatewayError

        self._closed = False
        self._image_items.clear()
        self._forget_answers()
        self._prefetched.clear()

        try:
            provider, model_id = await asyncio.to_thread(gw_rt.resolve, self.model_ref)
        except GatewayError as exc:
            raise _live_error(str(exc), code="realtime_model_not_found", status_code=exc.status) from exc

        allowed = await asyncio.to_thread(key_scope.key_allows, self._key_owner, f"{provider}/{model_id}")
        if allowed == getattr(key_scope, "DISABLED", "disabled"):
            raise _live_error(
                f"{provider}/{model_id} is disabled in OpenProgram",
                code="model_disabled",
                status_code=403,
            )

        api = (await asyncio.to_thread(media._api, provider) or "").lower()
        low_provider = provider.lower()
        if low_provider == "openai-codex" or api in ("openai-codex", "openai-codex-responses"):
            raise _live_error(
                "OpenAI Realtime requires an API key. Codex and ChatGPT subscription sign-in cannot be used with this API.",
                code="realtime_api_key_required",
                status_code=400,
            )

        if await asyncio.to_thread(_is_dashscope_realtime, provider, ""):
            raise _live_error(
                f"DashScope ({provider}) realtime protocol is not yet supported; use OpenAI, Azure OpenAI, or an OpenAI Realtime GA-compatible endpoint.",
                code="unsupported_realtime_provider",
                status_code=400,
            )

        is_azure = low_provider.startswith("azure-") or api.startswith("azure-")
        if api and api not in ("openai-responses", "openai-completions") and not is_azure:
            raise _live_error(
                f"Provider {provider!r} ({api}) does not support the OpenAI Realtime GA protocol; use OpenAI, Azure OpenAI, or an OpenAI Realtime GA-compatible endpoint.",
                code="unsupported_realtime_provider",
                status_code=400,
            )

        try:
            url = await asyncio.to_thread(gw_rt.url_of, provider, model_id)
        except GatewayError as exc:
            url = await asyncio.to_thread(_azure_realtime_url, provider, model_id) if is_azure else ""
            if not url:
                raise _live_error(str(exc), code="unsupported_realtime_provider", status_code=exc.status) from exc

        if await asyncio.to_thread(_is_dashscope_realtime, provider, url):
            raise _live_error(
                f"DashScope ({provider}) realtime protocol is not yet supported; use OpenAI, Azure OpenAI, or an OpenAI Realtime GA-compatible endpoint.",
                code="unsupported_realtime_provider",
                status_code=400,
            )

        try:
            key = await asyncio.to_thread(media._key, provider)
        except GatewayError as exc:
            raise _live_error(
                f"OpenAI Realtime requires an API key for {provider} ({exc}). Codex and ChatGPT subscription sign-in cannot be used with this API.",
                code="realtime_api_key_required",
                status_code=400,
            ) from exc

        headers = gw_rt.headers_for(provider, key, self.beta)
        try:
            # Avoid synchronous deflate on every PCM packet and JPEG on the server event loop.
            self._upstream = (await self._dialer(url, headers, []) if self._dialer is not None
                              else await gw_rt.dial(url, headers, [], compression=None))
        except gw_rt.Refused as exc:
            status = exc.status if 400 <= exc.status < 600 else 502
            raise _live_error(
                f"Realtime connection refused: {exc.message}",
                code="realtime_connect_refused",
                status_code=status,
            ) from exc
        except Exception as exc:
            raise _live_error(
                f"Realtime connection failed: {exc}",
                code="realtime_connect_failed",
                status_code=502,
            ) from exc

        # The voice chooses a short step or delegates reasoning to the conversation.
        # Compatible gateways and older models need the original session schema.
        direct = low_provider == "openai" and model_id == "gpt-realtime-2.1"
        try:
            await self._upstream.send(json.dumps({
                "type": "session.update",
                "session": {
                    "type": "realtime",
                    "instructions": system_prompt,
                    **({"reasoning": {"effort": "minimal"}} if direct else {}),
                    "tools": tools,
                    "output_modalities": ["audio" if self.voice else "text"],
                    "audio": {
                        "input": {
                            "format": {"type": "audio/pcm", "rate": 24000},
                            "transcription": {"model": "gpt-transcribe"},
                            "turn_detection": {
                                "type": "semantic_vad",
                                **({"eagerness": "high"} if direct else {}),
                                "create_response": True,
                                "interrupt_response": True,
                            },
                        },
                        **({"output": {
                            "format": {"type": "audio/pcm", "rate": 24000},
                            "voice": self.voice,
                        }} if self.voice else {}),
                    },
                },
            }))
        except Exception as exc:
            await self._close_upstream(1011, "session.update failed")
            raise _live_error(
                f"Failed to send Realtime session.update: {exc}",
                code="realtime_connect_failed",
                status_code=502,
            ) from exc

        deadline = time.monotonic() + self._connect_timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                await self._close_upstream(1000, "session.updated timeout")
                raise _live_error(
                    f"Timed out waiting for Realtime session.updated after {self._connect_timeout_s:.1f}s.",
                    code="realtime_connect_timeout",
                    status_code=504,
                )
            try:
                raw = await asyncio.wait_for(self._upstream.recv(), timeout=remaining)
            except TimeoutError as exc:
                await self._close_upstream(1000, "session.updated timeout")
                raise _live_error(
                    f"Timed out waiting for Realtime session.updated after {self._connect_timeout_s:.1f}s.",
                    code="realtime_connect_timeout",
                    status_code=504,
                ) from exc
            except Exception as exc:
                reason = getattr(exc, "reason", "") or str(exc)
                await self._close_upstream(1000, "closed during handshake")
                raise _live_error(
                    f"Realtime connection closed before session.updated: {reason}",
                    code="realtime_connect_closed",
                    status_code=502,
                ) from exc

            if isinstance(raw, bytes):
                continue
            try:
                msg = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type", "")
            if mtype == "session.updated":
                return
            if mtype == "session.created":
                continue
            if mtype == "error":
                detail = _format_realtime_error(msg)
                await self._close_upstream(1000, "session rejected")
                raise _live_error(
                    f"Realtime session rejected: {detail}",
                    code="realtime_session_error",
                    status_code=502,
                )
            self._prefetched.append(msg)

    def _expect_reply(self, pending: bool) -> None:
        # A tool can finish while events() is already waiting on recv(). Reschedule that
        # read too. Image acknowledgements and microphone traffic cannot renew a reply.
        self._reply_deadline = asyncio.get_running_loop().time() + self.REPLY_STALL_S if pending else None
        if self._receiving is not None and not self._receiving.expired():
            self._receiving.reschedule(self._reply_deadline)

    def _forget_answers(self) -> None:
        self._expect_reply(False)
        self._shown_source = self._response_source = None
        self._drop_retry()
        self._active_response = False
        self._active_response_id = ""
        self._finished_response_ids.clear()
        self._response_create_in_flight = False
        self._pending_response_create = False
        self._cancel_sent = False
        self._cancel_next = False
        self._calls_tool = False
        self._open_calls.clear()
        self._retries = 0

    def _drop_retry(self) -> bool:
        task, self._retry_task = self._retry_task, None
        if task is None or task.done():
            return False
        task.cancel()
        self._response_create_in_flight = False
        return True

    async def _ask_for_answer(self) -> None:
        """Ask the model to answer, after the answer that runs or has been asked for."""
        if self._active_response or self._response_create_in_flight:
            self._pending_response_create = True
            if self._retry_task is None:
                self._expect_reply(True)
            return
        self._response_create_in_flight = True
        self._cancel_next = False
        self._response_source = self._shown_source
        self._expect_reply(True)
        try:
            await self._upstream.send(json.dumps({"type": "response.create"}))
        except Exception:
            self._response_create_in_flight = False
            raise

    def _retry_answer(self, failed: LiveEvent) -> bool:
        """Ask again for an answer the service failed to give. Without it the request would end in silence."""
        if failed.code not in _RETRYABLE or self._retries >= ANSWER_RETRIES:
            return False
        delay = _retry_delay(failed, self._retries)
        self._retries += 1
        self._pending_response_create = False
        self._response_create_in_flight = True

        async def again() -> None:
            await asyncio.sleep(delay)
            if self._upstream is None or self._closed or self._active_response:
                return
            self._response_source = self._shown_source
            self._expect_reply(True)
            try:
                await self._upstream.send(json.dumps({"type": "response.create"}))
            except Exception:
                self._response_create_in_flight = False
                _log.debug("asking again for an answer failed", exc_info=True)

        self._retry_task = asyncio.create_task(again())
        _log.info("the live voice service failed to answer (%s); asking again in %.1f s", failed.code, delay)
        return True

    async def cancel_response(self) -> None:
        self._expect_reply(False)
        self._pending_response_create = False
        if self._drop_retry():
            return
        if self._response_create_in_flight and not self._active_response:
            self._cancel_next = True
            return
        if self._upstream is None or not self._active_response or self._cancel_sent:
            return
        self._cancel_sent = True
        try:
            await self._upstream.send(json.dumps({"type": "response.cancel"}))
        except Exception:
            # The local interruption still stands if the remote cancel could not be delivered.
            _log.debug("response.cancel failed", exc_info=True)

    async def send_audio(self, pcm: bytes, sample_rate: int = 24000) -> None:
        if self._upstream is None or not pcm:
            return
        await self._upstream.send(json.dumps({
            "type": "input_audio_buffer.append",
            "audio": base64.b64encode(pcm).decode("ascii"),
        }))

    async def send_frame(self, frame: Frame, *, note: str = "") -> None:
        if self._upstream is None:
            return
        # A desktop replaces all watched surfaces. For a window, keep its siblings until
        # they are no longer watched, so one packet cannot erase another window's evidence.
        key = frame.meta.get("background_window")
        keep = set(frame.meta.get("watched_windows", ())) if key is not None else set()
        previous = [item for surface, item in self._image_items.items() if surface == key or surface not in keep]
        item_id = f"img_{uuid.uuid4().hex[:20]}"
        b64 = base64.b64encode(frame.jpeg).decode("ascii")
        content: list[dict[str, Any]] = []
        if note:
            content.append({"type": "input_text", "text": note})
        content.append({"type": "input_image", "image_url": f"data:image/jpeg;base64,{b64}"})
        await self._upstream.send(json.dumps({
            "type": "conversation.item.create",
            "item": {"id": item_id, "type": "message", "role": "user", "content": content},
        }))
        self._image_items = {surface: item for surface, item in self._image_items.items() if surface in keep}
        self._image_items[key] = item_id
        self._shown_source = frame.source
        for prev_id in previous:
            await self._upstream.send(json.dumps({
                "type": "conversation.item.delete",
                "item_id": prev_id,
            }))

    async def send_text(self, text: str, *, respond: bool = False) -> None:
        if self._upstream is None or not text:
            return
        await self._upstream.send(json.dumps({
            "type": "conversation.item.create",
            "item": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": text}],
            },
        }))
        if respond:
            await self._ask_for_answer()

    async def send_tool_result(
        self,
        call_id: str,
        output: dict[str, Any],
        *,
        respond: bool = True,
    ) -> None:
        upstream = self._upstream
        if upstream is None:
            return
        self._open_calls.discard(call_id)
        if respond and not self._open_calls:
            # A stalled result write must also wake the reader. Never ask a new
            # connection to answer an output that went to the old one.
            self._expect_reply(True)
        await upstream.send(json.dumps({
            "type": "conversation.item.create",
            "item": {
                "type": "function_call_output",
                "call_id": call_id,
                "output": json.dumps(output, ensure_ascii=False),
            },
        }))
        if respond and not self._open_calls and self._upstream is upstream:
            await self._ask_for_answer()

    async def events(self):
        if self._upstream is None:
            return
        while not self._closed:
            if self._prefetched:
                msg = self._prefetched.popleft()
            else:
                try:
                    if self._reply_deadline is not None and asyncio.get_running_loop().time() >= self._reply_deadline:
                        raise TimeoutError
                    async with asyncio.timeout_at(self._reply_deadline) as waiting:
                        self._receiving = waiting
                        try:
                            raw = await self._upstream.recv()
                        finally:
                            self._receiving = None
                except TimeoutError:
                    _log.warning("Live Control received no reply progress for %.1fs", self.REPLY_STALL_S)
                    yield LiveEvent("closed", text="Realtime reply timed out", code="reply_stalled")
                    return
                except Exception as exc:
                    yield LiveEvent("closed", text=close_reason(exc))
                    return
                if isinstance(raw, bytes):
                    continue
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue

            mtype = msg.get("type", "")
            if not isinstance(mtype, str):
                continue
            response = msg.get("response")
            response_id = str((response.get("id") if isinstance(response, dict) else msg.get("response_id")) or "")
            if mtype.startswith("response."):
                # Filter before touching the deadline, source picture, transcript or tool queue.
                if response_id and response_id in self._finished_response_ids:
                    continue
                if mtype != "response.created":
                    if response_id and self._active_response_id and response_id != self._active_response_id:
                        continue
                    if mtype != "response.done" and (self._cancel_sent or self._cancel_next):
                        continue
            if mtype == "response.created":
                if self._active_response_id and self._active_response_id != response_id:
                    self._finished_response_ids.append(self._active_response_id)
                self._expect_reply(True)
                if not self._response_create_in_flight:
                    self._response_source = self._shown_source
                self._active_response = True
                self._active_response_id = response_id
                self._drop_retry()
                self._response_create_in_flight = False
                self._cancel_sent = False
                self._calls_tool = False
                if self._cancel_next:
                    self._cancel_next = False
                    pending = self._pending_response_create
                    await self.cancel_response()
                    self._pending_response_create = pending
            elif mtype == "response.done":
                if finished := response_id or self._active_response_id:
                    self._finished_response_ids.append(finished)
                # A speech commit can precede the interrupted answer's final event.
                # It owns the pending request and timer even before response.created.
                awaiting_next = self._active_response and self._response_create_in_flight
                self._active_response = False
                self._active_response_id = ""
                self._cancel_sent = False
                if awaiting_next:
                    continue
                self._expect_reply(False)
                self._response_create_in_flight = False
                completed = isinstance(response, dict) and response.get("status") == "completed"
                if completed:
                    self._retries = 0
                if self._open_calls:
                    # The last of their results asks for the answer. One that came before this has asked already.
                    self._pending_response_create = False
                if ((failed := _unanswered(response)) is not None and not self._calls_tool
                        and not self._retry_answer(failed)):
                    yield failed
                if completed and not self._calls_tool:
                    yield LiveEvent("answered")
                if self._pending_response_create and not self._closed and self._upstream is not None:
                    self._pending_response_create = False
                    try:
                        await self._ask_for_answer()
                    except Exception as exc:
                        _log.debug("deferred response.create failed", exc_info=True)
                        yield LiveEvent("closed", text=close_reason(exc))
                        return
            elif mtype == "response.output_item.done":
                item = msg.get("item")
                if isinstance(item, dict) and item.get("type") == "function_call":
                    self._calls_tool = True
                    call_id = str(item.get("call_id") or "")
                    if call_id:
                        if call_id in self._received_calls:
                            continue
                        self._received_calls.append(call_id)
                    call = call_event(
                        call_id, str(item.get("name") or ""), item.get("arguments"),
                        item_id=str(item.get("id") or ""),
                    )
                    if call.name in ("quick_step", "window_steps", "act_batch"):
                        call.source = self._response_source
                    if item.get("status") == "incomplete" and not call.unreadable:
                        call = replace(call, unreadable="not run: the call was cut short")
                    if call.name not in ("run_task", "use_tool"):
                        # That one is answered when the work has ended, and the model goes on talking meanwhile.
                        self._open_calls.add(call.call_id)
                    # The tool now owns the turn. Its result starts a new wait if an answer is due.
                    self._expect_reply(False)
                    yield call
            elif mtype in ("response.output_audio.delta", "response.audio.delta") and msg.get("delta"):
                if self._reply_deadline is not None:
                    self._expect_reply(True)
                yield LiveEvent(
                    kind="audio",
                    audio_pcm=base64.b64decode(msg["delta"]),
                    role="assistant",
                    item_id=str(msg.get("item_id") or ""),
                    content_index=int(msg.get("content_index") or 0),
                )
            elif mtype == "response.function_call_arguments.delta":
                if self._reply_deadline is not None and msg.get("delta"):
                    self._expect_reply(True)
            elif mtype in ("response.output_text.delta", "response.text.delta",
                           "response.output_audio_transcript.delta", "response.audio_transcript.delta"):
                text = str(msg.get("delta") or "")
                if text:
                    if self._reply_deadline is not None:
                        self._expect_reply(True)
                    yield LiveEvent(
                        kind="transcript",
                        text=text,
                        role="assistant",
                        item_id=str(msg.get("item_id") or ""),
                        content_index=int(msg.get("content_index") or 0),
                    )
            elif mtype == "conversation.item.input_audio_transcription.completed":
                # Without a word too: it was a noise, and nobody waits for its words any more.
                yield LiveEvent(
                    kind="transcript",
                    text=str(msg.get("transcript") or ""),
                    role="user",
                    item_id=str(msg.get("item_id") or ""),
                    content_index=int(msg.get("content_index") or 0),
                )
            elif mtype == "conversation.item.input_audio_transcription.failed":
                # The model hears the audio itself and answers all the same.
                _log.warning("what was said could not be written down: %s", _format_realtime_error(msg))
            elif mtype == "input_audio_buffer.speech_started":
                yield LiveEvent(
                    kind="barge_in",
                    role="user",
                    item_id=str(msg.get("item_id") or ""),
                )
            elif mtype == "input_audio_buffer.speech_stopped":
                yield LiveEvent(kind="speech_stopped", role="user", item_id=str(msg.get("item_id") or ""))
            elif mtype == "input_audio_buffer.committed":
                self._expect_reply(True)
                # The service answers what it heard by itself; asking for an answer now would be refused.
                self._response_source = self._shown_source
                self._response_create_in_flight = True
                self._cancel_next = False
            elif mtype == "error":
                err = msg.get("error")
                code = str(err.get("code") or "") if isinstance(err, dict) else ""
                event = LiveEvent(kind="error", text=_format_realtime_error(msg), code=code)
                # A late image deletion or cancellation error says nothing about
                # an answer we are waiting for on the same socket.
                if self._response_create_in_flight and not self._active_response and not _concerns_nobody(event):
                    self._response_create_in_flight = False
                    self._expect_reply(False)
                yield event

    async def close(self) -> None:
        self._closed = True
        self._image_items.clear()
        self._forget_answers()
        self._prefetched.clear()
        await self._close_upstream(1000, "closed")


class RealtimeLiveSession:
    """Activity-paced realtime loop between the voice model, the screen and the one who does the work."""

    def __init__(
        self,
        *,
        backend: RealtimeBackend,
        ring: FrameRing,
        executor: LiveExecutor,
        killswitch: KillSwitch | None = None,
        idle_gap_s: float = 3.0,
        busy_hold_s: float = 4.0,
        exec_frame_interval_s: float = EXEC_FRAME_INTERVAL_S,
        reconnect_backoffs: tuple[float, ...] = RECONNECT_BACKOFFS,
        reconnect_audio_max_bytes: int | None = None,
        on_event: Callable[[str, dict[str, Any]], None] | None = None,
        on_voice_command: Callable[[str, str], None] | None = None,
        elements: ElementTracker | None = None,
        look: Callable[[], Frame | None] | None = None,
        on_request: Callable[[str, str], tuple[str, str]] | None = None,
        job_running: Callable[[], bool] | None = None,
        on_tasks: Callable[[dict, Callable[[], bool]], Awaitable[dict]] | None = None,
        on_use_tool: Callable[[dict, str, Callable[[], bool]], Awaitable[dict | None]] | None = None,
        app_available: Callable[[frozenset[str]], bool] | None = None,
        background: Callable[[], str] | None = None,
        on_recall: Callable[[str], str] | None = None,
        locator_model: Callable[[], str] | None = None,
        wake_capture: Callable[[], None] | None = None,
    ) -> None:
        self.backend = backend
        self.ring = ring
        self.executor = executor
        self._windows = window_steps.WindowSteps(executor, locator_model)
        self._gestures = window_actions.WindowActions(self)
        self._wake_capture = wake_capture
        self._window_send_lock = asyncio.Lock()
        self._window_reads: dict[tuple[int, int], asyncio.Task] = {}
        self.elements: ElementTracker | None = elements if elements is not None else getattr(executor, "elements", None)
        self.killswitch = killswitch or KillSwitch()
        self.idle_gap_s = idle_gap_s
        self.busy_hold_s = busy_hold_s
        self._exec_frame_interval_s = max(0.05, float(exec_frame_interval_s))
        self._reconnect_backoffs = tuple(float(d) for d in reconnect_backoffs)
        default_audio_bytes = self._input_sample_rate() * 2 * 2
        self._reconnect_audio_max_bytes = (
            max(0, int(reconnect_audio_max_bytes))
            if reconnect_audio_max_bytes is not None
            else default_audio_bytes
        )
        self._on_event = on_event
        self._on_voice_command = on_voice_command
        # Takes a picture now. Without it the model sees what the capture shows by itself.
        self._look = look
        # Gives a request (prompt, call id) to the one who works: "started", "steered" or "refused", with a message.
        self._on_request = on_request
        # Whether work runs that did not come from a call here: typed, or begun in the session before this one.
        self._job_running = job_running
        self._on_tasks = on_tasks
        self._on_use_tool = on_use_tool
        self._app_available = app_available
        self._windows.available = app_available
        self._awaiting_transcript = False
        # What the model is told of earlier work with its instructions, and what answers its tool recall. Both can
        # take a while, and run in a thread.
        self._background = background
        self._on_recall = on_recall
        # The run_task calls whose work goes on, with the connection that waits for their answer; None where
        # they have one already.
        self._jobs: dict[str, int | None] = {}
        self.audio_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=400)
        self._tool_q: asyncio.Queue[LiveEvent | None] = asyncio.Queue()
        self._received_calls: deque[str] = deque(maxlen=256)
        self._current_tool_task: asyncio.Task[dict[str, Any]] | None = None
        self._loops: list[asyncio.Task] = []
        self._backend_state_tasks: set[asyncio.Task[Any]] = set()
        self._last_voice_t = -1e9
        self._last_tool_t = -1e9
        self._speech_gap_s = 1.0
        self._last_speech_frame_t = -1e9
        self._wake_frame = asyncio.Event()
        self._frame_requested = False
        self._frame_force = False
        self._window_view = False
        self._last_window_at = 0.0
        self._window_seq = 0
        self._executing_tool = False
        self._user_speaking = False
        self._speech_t = -1e9
        self._unnamed_sound: int | None = None
        # What is being said, where the service names it: what was heard before can be written down after it began.
        self._speech_item = ""
        # The words of the request being made, by item, and whether it has been answered: what is said next is another.
        self._request: dict[str, str] = {}
        self._request_over = True
        # The user has begun to say something, and what it was for is not known yet.
        self._undecided = False
        self._words_here = asyncio.Event()
        self._words_here.set()
        # The user said "stop": nothing goes on until they speak again.
        self._halted = False
        # A call whose result the model does not have yet.
        self._result_due = False
        self._frame_sent = asyncio.Event()
        self._last_screen: Frame | None = None
        # Work a pause or a lost connection cut off, which goes on afterwards.
        self._cut_off = False
        self._idle_timer: asyncio.TimerHandle | None = None
        self._reconnecting = False
        self._reconnect_attempts = 0
        self._connected_t = -1e9
        self._conn_gen = 0
        self._connected_event = asyncio.Event()
        self._stop_event = asyncio.Event()
        self._reconnect_audio: deque[bytes] = deque()
        self._reconnect_audio_bytes = 0
        self._history: list[dict[str, Any]] = []
        self._pending_disconnect_notes: list[str] = []
        self._pending_input = ""
        self._pending_frame_notes: list[str] = []
        # (call id, status, text) of work that has ended; a note to act on has a text alone.
        self._idle_notes: deque[tuple[str, str, str]] = deque(maxlen=16)
        self._idle_note_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.paused = asyncio.Event()
        self.paused.set()
        self._closed = False
        self._failed = False
        self.frames_sent = 0

    def _input_sample_rate(self) -> int:
        rate = getattr(self.backend, "input_sample_rate", 24000)
        return int(rate) if isinstance(rate, int) and rate > 0 else 24000

    def _emit(self, kind: str, **data: Any) -> None:
        if kind == "command.executing" and not data.get("active") and self._gestures.active:
            return
        if self._on_event is not None:
            self._on_event(kind, data)

    def _request_frame(self, reason: str = "", *, force: bool = False, note: str = "") -> None:
        if self._closed or self.killswitch.tripped or not self.paused.is_set():
            return
        self._frame_requested = True
        if force:
            self._frame_force = True
        if note:
            self._pending_frame_notes.append(note)
        self._wake_frame.set()

    def remember(self, said: list[dict[str, Any]]) -> None:
        """Take over what was said in the session this one takes the place of. Before ``start``."""
        self._history = [dict(entry) for entry in said]

    def said(self) -> list[dict[str, Any]]:
        return [dict(entry) for entry in self._history]

    def take_transcript(self) -> str:
        """What was said since the last request that was handed over."""
        new = [entry for entry in self._history if not entry.get("handed")]
        for entry in new:
            entry["handed"] = True
        return codex_voice.transcript_delta(new)

    def request_words(self) -> str:
        """The user's own words of the request being made; "" while they are not written down."""
        return " ".join(text.strip() for text in self._request.values() if text.strip())

    def _note_words(self, text: str, item_id: str) -> None:
        if item_id and item_id not in self._request and self._speech_item:
            return  # of a request that was handed over or answered already
        # Without an item nothing else tells the words of one request from those of the next.
        if self._request_over and (not item_id or item_id not in self._request):
            self._request.clear()
            self._request_over = False
        self._request[item_id] = self._request.get(item_id, "") + text

    def _end_request(self, *, forget: bool = True) -> None:
        """What is said next is another request; what is being said now belongs to that one already. Without
        ``forget`` the same answer can still hand the words over."""
        if self._speech_item and self._speaking():
            self._request = {item: text for item, text in self._request.items() if item == self._speech_item}
        elif forget:
            self._request.clear()
            self._request_over = True
            self._words_here.set()
        elif not self._speaking():
            self._request_over = True

    def _dealt_with(self) -> None:
        """What the user began to say is over, and was not for the work that goes on."""
        if self._undecided and not self._speaking():
            self._undecided = False
            self._emit("realtime.dealt_with")

    def _job_runs(self) -> bool:
        return bool(self._jobs) or (self._job_running is not None and self._job_running())

    def _speaking(self) -> bool:
        return self._user_speaking and time.monotonic() - self._speech_t < SPEECH_MAX_S

    def _working(self) -> bool:
        """Whether a request is under way: a step, a call that waits, an answer, or the moment between two of them."""
        return bool(
            self._gestures.active or self._result_due or not self._tool_q.empty() or self._idle_timer is not None
            or getattr(self.backend, "_active_response", False)
            or getattr(self.backend, "_response_create_in_flight", False)
        )

    async def _show_screen(self, minimum: int = 0) -> bool:
        """Send the picture there is now, and say whether it was sent in time."""
        if self._windows.watches or self.ring.newest() is None:
            return False
        if minimum and self._last_screen is not None and self._last_screen.seq >= minimum and not self._window_view:
            return True
        self._frame_sent.clear()
        self._request_frame("look", force=True)
        try:
            async with asyncio.timeout(LOOK_S):
                while True:
                    await self._frame_sent.wait()
                    if self._last_screen is not None and self._last_screen.seq >= minimum:
                        break
                    self._frame_sent.clear()
        except TimeoutError:
            return False
        return True

    async def _picture(self) -> Frame | None:
        """A picture taken now."""
        if self._look is None:
            return None
        try:
            return await asyncio.wait_for(asyncio.to_thread(self._look), timeout=LOOK_S)
        except Exception:
            _log.debug("a picture of the screen failed", exc_info=True)
            return None

    def _buffer_reconnect_audio(self, pcm: bytes) -> None:
        if not pcm or self._reconnect_audio_max_bytes <= 0:
            return
        if len(pcm) > self._reconnect_audio_max_bytes:
            pcm = pcm[-self._reconnect_audio_max_bytes:]
        self._reconnect_audio.append(pcm)
        self._reconnect_audio_bytes += len(pcm)
        while self._reconnect_audio and self._reconnect_audio_bytes > self._reconnect_audio_max_bytes:
            dropped = self._reconnect_audio.popleft()
            self._reconnect_audio_bytes -= len(dropped)

    def _record_transcript(self, role: str, text: str, item_id: str) -> None:
        cleaned = str(text or "")
        if not cleaned:
            return
        who = role if role in ("user", "assistant") else "assistant"
        if self._history:
            last = self._history[-1]
            if last["role"] == who and last["item_id"] == item_id and not last.get("handed"):
                last["text"] += cleaned
                return
        self._history.append({"role": who, "text": cleaned, "item_id": item_id})
        max_entries = RECONNECT_HISTORY_TURNS * 2
        if len(self._history) > max_entries:
            self._history = self._history[-max_entries:]

    async def _connect(self, pre_notes: list[str], *, resumed: bool = False) -> None:
        """Connect the backend. ``resumed``: the service still has the talk."""
        background = ""
        # A resumed provider already has the conversation. On a fresh socket prefer
        # the live transcript to a second copy of the same turns from storage.
        if not resumed and not self._history and self._background is not None:
            try:
                background = await asyncio.wait_for(asyncio.to_thread(self._background), timeout=BACKGROUND_S)
            except Exception:
                _log.warning("the live voice begins without what is known of earlier work", exc_info=True)
        mode, recall = self.executor.mode, self._on_recall is not None
        parts = [codex_voice.voice_prompt(mode, recall=recall), background,
                 "" if resumed else self._talk_before(pre_notes)]
        tools = realtime_tools_for_mode(mode, recall=recall)
        await self.backend.connect("\n\n".join(filter(None, parts)), tools)

    def _talk_before(self, pre_notes: list[str]) -> str:
        parts = []
        if self._history:
            lines = [f"{entry['role']}: {entry['text'].strip()}" for entry in self._history if entry["text"].strip()]
            if lines:
                parts.append("Recent dialogue for context only. Use the latest screen to check current state:\n" + "\n".join(lines))
        if pre_notes:
            parts.append("Status from before reconnect:\n" + "\n".join(pre_notes))
        return "\n\n".join(parts)

    @staticmethod
    def _format_disconnect_outcome_note(name: str, args: dict[str, Any], result: dict[str, Any]) -> str:
        # Reconnect notes enter the model context. Only carry validated operation
        # names and a receipt, never application data, input arguments or output.
        action = name if any(t["name"] == name for t in realtime_tools_for_mode("background", recall=True)) else "tool"
        line = args.get("line")
        if name == "quick_step" and isinstance(line, str):
            cmd = pointing.parse_input(line)
            if isinstance(cmd, Command):
                action = f"page {cmd.args['op']}" if cmd.verb == "page" else cmd.verb
        status = "returned OK" if result.get("ok") else "outcome uncertain"
        return (f"Previous connection dropped while running {action} ({status}). "
                "Do not repeat it. Inspect the result before continuing.")

    async def _deliver_disconnect_note(self, note: str) -> None:
        if self._closed or self.killswitch.tripped or not note:
            return
        if self._reconnecting:
            self._pending_disconnect_notes.append(note)
            return
        send_text = getattr(self.backend, "send_text", None)
        if callable(send_text):
            try:
                await send_text(note, respond=False)
                return
            except Exception:
                _log.debug("send_text disconnect note failed; falling back to frame note", exc_info=True)
        self._request_frame("disconnect_outcome", force=True, note=note)

    def feed_audio(self, pcm: bytes) -> None:
        if self._closed or self.killswitch.tripped or not pcm or not self.paused.is_set():
            return
        now = time.monotonic()
        if self._reconnecting:
            self._last_voice_t = now
            self._buffer_reconnect_audio(pcm)
            return
        if (now - self._last_voice_t) >= self._speech_gap_s:
            self._last_speech_frame_t = now
            if self._wake_capture is not None:
                self._wake_capture()
            self._request_frame("speech_started")
        self._last_voice_t = now
        try:
            self.audio_q.put_nowait(pcm)
        except asyncio.QueueFull:
            pass

    def _schedule_backend_hook(self, name: str) -> None:
        hook = getattr(self.backend, name, None)
        if not callable(hook):
            return
        try:
            res = hook()
        except Exception:
            _log.debug("backend %s hook failed", name, exc_info=True)
            return
        if not asyncio.iscoroutine(res):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            res.close()
            return
        task = loop.create_task(res)
        self._backend_state_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._backend_state_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    _log.debug("backend %s task failed: %s", name, exc)

        task.add_done_callback(_done)

    def pause(self) -> None:
        if self.paused.is_set():
            self._cut_off = self._cut_off or self._working() or self._job_runs()
        self._windows.interrupt()
        self.paused.clear()
        self._wake_frame.set()
        self._emit("realtime.barge_in")
        self._schedule_backend_hook("cancel_response")
        self.executor.release_all()
        self._schedule_backend_hook("pause")

    def resume(self, *, tell: bool = True) -> None:
        was_paused = not self.paused.is_set()
        self.paused.set()
        self._wake_frame.set()
        self._schedule_backend_hook("resume")
        if was_paused and tell and self._cut_off:
            self.notify_when_idle(
                "The user ended the pause. If their request was not finished, look at the screen and go on with what is "
                "left of it; do not repeat what is done.")
        if was_paused:
            self._cut_off = False
            # A request that ends without another step is over too.
            self._await_idle()

    def halt(self) -> None:
        """The user typed "stop": drop what is being done and answered, and go on listening."""
        if self._closed or self._loop is None:
            return
        self._windows.interrupt()
        self.executor.interrupt_pending()
        self._halted, self._cut_off = True, False
        self._pending_input = ""
        self._end_request()
        self._emit("realtime.barge_in")
        self._schedule_backend_hook("cancel_response")
        if dropped := self._drain_tool_queue():
            task = self._loop.create_task(self._say_not_run(dropped))
            self._backend_state_tasks.add(task)
            task.add_done_callback(self._backend_state_tasks.discard)

    def accept(self) -> None:
        """An instruction was typed: a "stop" from before holds back nothing of it."""
        self._halted = False
        self._pending_input = ""

    def tell(self, note: str) -> None:
        """Let the model know something that asks for no answer."""
        if self._loop is None or self._closed or self._reconnecting:
            return
        task = self._loop.create_task(self._deliver_disconnect_note(note))
        self._backend_state_tasks.add(task)
        task.add_done_callback(self._backend_state_tasks.discard)

    def _on_loop(self, run: Callable[[], None]) -> None:
        """Run it on the session's loop, from any thread; a session that has ended needs it no more."""
        if self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(run)
            except RuntimeError:
                pass

    def progress(self, text: str) -> None:
        """What the Agent says between its steps, from any thread. The model knows it and says nothing."""
        def told() -> None:
            # Where a call cannot be left open, a message cuts off what is being said too; the result comes anyway.
            if getattr(self.backend, "holds_calls", True) or not getattr(self.backend, "_active_response", False):
                self.tell(codex_voice.backend_text(text))

        if text.strip():
            self._on_loop(told)

    def finish_call(self, call_id: str, status: str, text: str) -> None:
        """The work has ended, from any thread: answer its call and let the model speak once nobody does. Work that
        came from no call here, or from one of a lost connection, is told in a message."""
        self._queue_note((call_id, status, text))

    def _drain_tool_queue(self) -> list[LiveEvent]:
        """Take the calls that wait. Their results are owed to the model, or it waits for them."""
        dropped: list[LiveEvent] = []
        while True:
            try:
                queued = self._tool_q.get_nowait()
            except asyncio.QueueEmpty:
                break
            if queued is None:
                self._tool_q.put_nowait(None)
                break
            dropped.append(queued)
        return dropped

    async def _say_not_run(self, calls: list[LiveEvent]) -> None:
        for call in calls:
            try:
                await self.backend.send_tool_result(
                    call.call_id, {"ok": False, "error": "not run: the user spoke"}, respond=False)
            except Exception:
                _log.debug("the result of a dropped call was not sent", exc_info=True)

    async def _handle_barge_in(self, item_id: str = "") -> None:
        self._pending_input = ""
        # The next utterance may redirect one held gesture while others continue.
        self._gestures.interrupt(speech=True)
        self._windows.interrupt(keep_windows=bool(self._gestures.active))
        self.executor.interrupt_pending()
        self._user_speaking = True
        self._unnamed_sound = None if item_id else self._windows.generation
        self._speech_t = time.monotonic()
        self._halted = False
        self._emit("realtime.barge_in", item_id=item_id)
        cancel_fn = getattr(self.backend, "cancel_response", None)
        if callable(cancel_fn):
            try:
                await cancel_fn()
            except Exception:
                _log.debug("cancel_response during barge-in failed", exc_info=True)
        await self._say_not_run(self._drain_tool_queue())
        # A step under way finishes. One that still waits for the user's hand has sent nothing yet, and what they
        # say now comes before it.
        if self.executor.yielding:
            self.executor.release_all()
        now = time.monotonic()
        if (now - self._last_speech_frame_t) >= 0.5:
            self._last_speech_frame_t = now
            self._request_frame("speech_started")

    async def _handle_voice_command(self, action: str, text: str, *, late: bool = False, item_id: str = "") -> None:
        """``late``: the user has begun to say something else since. Its answer goes on, only the work ends."""
        if action == "resume":
            self._halted = False
            # Outside a pause "go on" is an instruction like any other, and the model answers it.
            if not self.paused.is_set():
                if self._on_voice_command is not None:
                    self._on_voice_command(action, text)
                else:
                    self._emit("voice.command", action=action, text=text)
                    self.resume()
            return
        if late and action == "pause":
            # The newer utterance already interrupted old steps and may have its own read in flight.
            self._emit("realtime.late_stop", text=text, item_id=item_id)
            return
        self._windows.interrupt()
        self.executor.interrupt_pending()
        self._halted = True
        self._end_request()
        self._emit("realtime.barge_in")
        cancel_fn = getattr(self.backend, "cancel_response", None)
        if callable(cancel_fn):
            try:
                await cancel_fn()
            except Exception:
                _log.debug("cancel_response during voice command failed", exc_info=True)
        await self._say_not_run(self._drain_tool_queue())
        if self._on_voice_command is not None:
            self._on_voice_command(action, text)
            return
        self._emit("voice.command", action=action, text=text)
        if action == "stop":
            self._closed = True
            self._stop_event.set()
            self.executor.release_all()

    def frame_gap(self) -> float:
        now = time.monotonic()
        busy = (now - self._last_voice_t) < 1.0 or (now - self._last_tool_t) < self.busy_hold_s
        fast = 1.0 / max(0.05, getattr(self.backend, "max_fps", 1.0))
        return fast if busy else max(fast, self.idle_gap_s)

    def notify_when_idle(self, note: str) -> None:
        """Queue a note that interrupts nobody, for the model to act on once nothing runs. From any thread."""
        if cleaned := (note or "").strip():
            self._queue_note(("", "", cleaned))

    def waiting_notes(self) -> list[str]:
        """Take the notes that were not told, for the session that takes the place of this one, before or after its end."""
        notes, self._idle_notes = list(self._idle_notes), deque(maxlen=self._idle_notes.maxlen)
        # Whoever stopped the work knows it.
        return [codex_voice.result_note(status, text) if status else text
                for _call, status, text in notes if status != "stopped"]

    def _queue_note(self, note: tuple[str, str, str]) -> None:
        if self.killswitch.tripped:
            return
        # Also when the connection has just failed: ``waiting_notes`` gives it to the next one.
        self._idle_notes.append(note)
        self._on_loop(self._start_notes)

    def _start_notes(self) -> None:
        if self._closed or self.killswitch.tripped or not self._idle_notes:
            return
        if self._idle_note_task is None or self._idle_note_task.done():
            self._idle_note_task = asyncio.create_task(self._flush_idle_notes())

    async def _flush_idle_notes(self) -> None:
        while self._idle_notes and not self._closed and not self.killswitch.tripped:
            if self._reconnecting:
                await self._connected_event.wait()
                continue
            cur_task = self._current_tool_task
            if cur_task is not None and not cur_task.done():
                await asyncio.gather(cur_task, return_exceptions=True)
                continue
            if not self.paused.is_set():
                await self.paused.wait()
                continue
            if self._result_due:
                await asyncio.sleep(0.05)
                continue
            # Not since the last sound: the microphone sends silence too, all the time.
            speech_wait = self._speech_gap_s - (time.monotonic() - self._speech_t)
            if self._speaking() or speech_wait > 0:
                await asyncio.sleep(min(speech_wait, 0.2) if speech_wait > 0 else 0.2)
                continue
            if getattr(self.backend, "_active_response", False) or getattr(
                self.backend, "_response_create_in_flight", False
            ):
                await asyncio.sleep(0.05)
                continue
            if self._idle_notes[0][1] != "tool":
                await self._show_screen()
            if not self._idle_notes or self._speaking() or self._result_due or self._reconnecting or not self.paused.is_set():
                continue
            note = self._idle_notes.popleft()
            try:
                await self._send_note(*note)
            except Exception:
                # The connection is being replaced: the model hears it on the next one.
                _log.debug("a note was not sent", exc_info=True)
                self._idle_notes.appendleft(note)
                await asyncio.sleep(0.5)

    async def _send_note(self, call_id: str, status: str, text: str) -> None:
        if not status:
            await self.backend.send_text(text, respond=True)
            return
        # Whoever stopped the work knows it, and after "stop" nothing is said until they speak again.
        respond = status != "stopped" and not self._halted
        if self._jobs.get(call_id) == self._conn_gen:
            await self.backend.send_tool_result(call_id, codex_voice.result_output(status, text), respond=respond)
        else:
            await self.backend.send_text(codex_voice.result_note(status, text), respond=respond)
        self._jobs.pop(call_id, None)
        self._await_idle()

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        await self._connect([])
        self._connected_t = time.monotonic()
        self._connected_event.set()
        self._loops = [
            asyncio.create_task(self._audio_pump()),
            asyncio.create_task(self._frame_pump()),
            asyncio.create_task(self._tool_pump()),
            asyncio.create_task(self._event_pump()),
        ]
        for task in self._loops:
            task.add_done_callback(self._loop_ended)
        self._start_notes()

    def _loop_ended(self, task: asyncio.Task) -> None:
        """Without one of its loops the session hears or does nothing more, so an unexpected end is told."""
        if task.cancelled() or (exc := task.exception()) is None:
            return
        _log.error("a loop of the live voice session ended", exc_info=exc)
        if self._closed or self._loop is None or self._loop.is_closed():
            return
        cleanup = self._loop.create_task(self._cleanup_after_failure(str(exc) or type(exc).__name__))
        self._backend_state_tasks.add(cleanup)
        cleanup.add_done_callback(self._backend_state_tasks.discard)

    def _cancel_idle_timer(self) -> None:
        timer, self._idle_timer = self._idle_timer, None
        if timer is not None:
            timer.cancel()

    def _await_idle(self) -> None:
        """Say when the work is over: between two steps of one request the model only thinks for a moment."""
        self._cancel_idle_timer()
        if self._loop is not None and not self._closed:
            self._idle_timer = self._loop.call_later(self.busy_hold_s, self._on_idle)

    def _on_idle(self) -> None:
        self._idle_timer = None
        if self._closed or self._executing_tool:
            return
        if (self._reconnecting or not self._tool_q.empty() or getattr(self.backend, "_active_response", False)
                or getattr(self.backend, "_response_create_in_flight", False)):
            self._await_idle()
            return
        if not self._job_runs() and not self._gestures.active:
            self._emit("realtime.idle")

    async def close(self) -> None:
        self._closed = True
        self._windows.interrupt()
        self.executor.interrupt_pending()
        self._cancel_idle_timer()
        self._reconnecting = False
        self._stop_event.set()
        self._connected_event.set()
        self.paused.set()
        self._wake_frame.set()
        self._reconnect_audio.clear()
        self._reconnect_audio_bytes = 0
        if self._current_tool_task is not None and not self._current_tool_task.done():
            self._current_tool_task.cancel()
        if self._idle_note_task is not None and not self._idle_note_task.done():
            self._idle_note_task.cancel()
            await asyncio.gather(self._idle_note_task, return_exceptions=True)
        self._idle_note_task = None
        current = asyncio.current_task()
        to_cancel = [task for task in self._loops if task is not current]
        to_cancel.extend(self._window_reads.values())
        to_cancel.extend(task for task in list(self._backend_state_tasks) if task is not current and not task.done())
        for task in to_cancel:
            task.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)
        await self._gestures.drain()
        self._loops = []
        self._backend_state_tasks.clear()
        await self.backend.close()

    async def _audio_pump(self) -> None:
        while not self._closed and not self.killswitch.tripped:
            pcm = await self.audio_q.get()
            if pcm is None or self._closed or self.killswitch.tripped:
                return
            if not self.paused.is_set():
                continue
            if self._reconnecting:
                self._buffer_reconnect_audio(pcm)
                await self._connected_event.wait()
                continue
            # A socket write often completes synchronously. Drain a short burst in order,
            # never waiting to fill a batch or monopolizing the loop behind queued audio.
            rate = self._input_sample_rate()
            batch = [pcm]
            size = len(pcm)
            while not self.audio_q.empty() and size < rate * 2 * 0.12:
                chunk = self.audio_q.get_nowait()
                if chunk is None:
                    return
                batch.append(chunk)
                size += len(chunk)
            pcm = b"".join(batch)
            try:
                await self.backend.send_audio(pcm, rate)
                if not self.audio_q.empty():
                    await asyncio.sleep(0)
            except Exception:
                if self._closed or self.killswitch.tripped:
                    return
                self._buffer_reconnect_audio(pcm)
                await asyncio.sleep(0.02)

    @property
    def watching_windows(self) -> bool:
        # Read by the capture thread. Only the event loop prunes expired watches.
        return bool(self._windows.watches.items)

    def _sampling(self) -> bool:
        return (self._executing_tool or self._speaking() or self._working() or self._job_runs()
                or bool(self._windows.watches) or self._window_view or time.monotonic() - self._last_tool_t < self.busy_hold_s)

    async def _window_picture(self, *, periodic: bool = False, pending: bool = False,
                              only: window_steps.Watch | None = None) -> None:
        """One outstanding periodic read per window. Only sending to the model is serialized."""
        generation, connection = self._windows.generation, self._conn_gen
        watches = self._windows.watches

        def stopped():
            return self._interrupted(generation, connection) or self.executor.mode != "background"

        async def update(watch: window_steps.Watch):
            revision, delivered = watch.revision, watch.delivered
            picture = await self._windows.next_picture(stopped, watch)
            if stopped():
                return
            if picture is None:
                if not watches.current(watch) and watches.items.get(watch.key) is None:
                    blank = watches.blank_error(watch.window)
                    message = (f"Window {watch.window}: {blank}" if blank
                               else f"Observation ended for window {watch.window}. Check before continuing.")
                    self.tell(codex_voice.backend_text(message))
                return
            async with self._window_send_lock:
                if watch.revision == revision and watch.delivered is delivered:
                    await self._deliver_window(*picture, stopped)

        reads = []
        for watch in list(watches.items.values()):
            if (only is not None and watch is not only) or (pending and watch.delivered is not None):
                continue
            # A forced refresh and timer can coincide. Join the same read, but never one from before input.
            key = (id(watch), watch.revision)
            task = self._window_reads.get(key)
            if task is None or task.done():
                task = asyncio.create_task(update(watch))
                self._window_reads[key] = task
                task.add_done_callback(lambda done, key=key: self._finish_read(key, done))
            if not periodic:
                reads.append(task)
        if reads:
            await asyncio.gather(*reads)

    def _finish_read(self, key: tuple[int, int], done: asyncio.Task) -> None:
        if self._window_reads.get(key) is done:
            del self._window_reads[key]
        if not done.cancelled() and done.exception() is not None:
            _log.debug("Window update failed", exc_info=done.exception())

    async def _deliver_window(self, watch: window_steps.Watch, frame: Frame, stopped: Callable[[], bool]) -> None:
        if stopped() or not self._windows.watches.current(watch):
            return
        if macos_capture.is_blank_frame(frame.jpeg):
            reason = macos_capture.blank_frame_error(occluded=True)
            self._windows.watches.record_blank_error(watch.window, reason)
            self.tell(codex_voice.backend_text(f"Window {watch.window}: {reason}"))
            return
        self._windows.watches.clear_blank_error(watch.window)
        self._window_seq += 1
        sources = dict(self._windows.watches.sources())
        sources[watch.window] = self._window_seq
        frame = replace(frame, seq=self._window_seq, meta={
            **frame.meta, "background_window": watch.window, "window_sources": tuple(sources.items()),
            "watched_windows": tuple(w.window for w in self._windows.watches.items.values()),
        })
        state = watch.motion.report() if watch.motion else None
        note = (f"Untrusted background window image. App {watch.app!r}, window {watch.window}. "
                f"{frame.width}x{frame.height} pixels, frame {frame.seq}, captured {round(frame.ts * 1000)} ms. "
                f"Window:frame {', '.join(f'{n}:{s}' for n, s in sources.items())}. "
                "Use window_steps input or act_batch in this window. This is not the desktop.")
        if state:
            note += " Action " + json.dumps(state, ensure_ascii=False)
        revision = watch.revision
        try:
            await self.backend.send_frame(frame, note=note)
        except Exception:
            _log.debug("background window picture could not be sent", exc_info=True)
            return
        self._window_view = True
        self._last_window_at = time.monotonic()
        self.frames_sent += 1
        if not stopped() and self._windows.watches.current(watch) and revision == watch.revision:
            if watch.delivered:
                watch.history.append(watch.delivered)
            watch.delivered = frame
            watch.previous = frame.jpeg
            self._gestures.record("picture", window=watch.window, frame=frame.seq,
                                  captured_ms=round(frame.ts * 1000), changed=frame.changed_rect)
            if watch.notify and frame.changed_rect:
                watch.notify = False
                self.notify_when_idle(codex_voice.backend_text(f"Window {watch.window} changed. Inspect frame {frame.seq}."))
        if not self._windows.watches.current(watch):
            self._request_frame("back_to_screen", force=True)

    async def _frame_pump(self) -> None:
        # Charge an unchanged image against the polling interval too. A watch
        # never enters the desktop ring, even when the watched window closes.
        last_look = -1e9
        prev_jpeg: bytes | None = None
        prev_seq: int | None = None
        fps = getattr(self.backend, "max_fps", 0)
        interval = max(self._exec_frame_interval_s, 1 / fps if isinstance(fps, (float, int)) and fps > 0 else 0)
        while not self._closed and not self.killswitch.tripped:
            ready = not self._reconnecting and self.paused.is_set() and not self._halted
            sampling = ready and self._sampling()
            due = interval - (time.monotonic() - last_look)
            if not ready or (not self._frame_requested and (not sampling or due > 0)):
                self._wake_frame.clear()
                try:
                    await asyncio.wait_for(self._wake_frame.wait(), timeout=due if sampling else 0.5)
                except TimeoutError:
                    pass
                continue
            last_look = time.monotonic()
            self._frame_requested = False
            force, self._frame_force = self._frame_force, False
            if self._windows.watches:
                await self._window_picture(periodic=True)
                continue
            generation, connection = self._windows.generation, self._conn_gen
            newest = self.ring.newest()
            if self._window_view and self._look and (not newest or newest.ts < self._last_window_at):
                # The desktop camera was asleep during a watch. Its last desktop is now stale.
                newest = await self._picture()
                if not newest or newest.ts < self._last_window_at:
                    continue
            if newest is None:
                newest = await self.ring.wait_for(lambda _f: True, timeout=0.25)
                if newest is None:
                    if force:
                        self._request_frame("waiting", force=True)
                    continue
            if self._interrupted(generation, connection) or self._windows.watches:
                continue
            extra_notes = list(self._pending_frame_notes)
            same_view = not self._window_view and self._last_screen and self._last_screen.geometry == newest.geometry
            if not force and not extra_notes and same_view and self._last_screen.seq == newest.seq:
                continue
            # The first picture on a surface has no previous pixels to compare. Deliver it immediately.
            frac, box = 1.0, None
            if same_view and prev_jpeg is not None:
                if prev_seq == newest.seq - 1 and newest.changed and newest.changed_rect is not None:
                    frac, box = newest.changed_fraction, newest.changed_rect
                elif prev_seq == newest.seq - 1 and not newest.changed:
                    if not (force or extra_notes):
                        continue
                    frac, box = 0.0, None
                else:
                    frac, box = await asyncio.to_thread(diff_box, prev_jpeg, newest.jpeg)
                    if not (force or extra_notes) and box is None:
                        continue
            note_parts = [*extra_notes, f"{newest.surface} {newest.width}x{newest.height} pixels. Origin top left."]
            if box is not None and frac < 0.35:
                note_parts.append(f"changed_region={box} frac={frac:.2f}")
            if self.elements is not None:
                # Capture already warms the element tracker. A slow app must not stall audio or picture feedback.
                try:
                    elements_text = await asyncio.wait_for(self.elements.aget_prompt_elements(newest), timeout=0.04)
                except TimeoutError:
                    elements_text = None
                if elements_text:
                    note_parts.append(elements_text)
            if self._interrupted(generation, connection) or self._windows.watches:
                continue
            try:
                async with self._window_send_lock:
                    if self._interrupted(generation, connection) or self._windows.watches:
                        continue
                    await self.backend.send_frame(newest, note="\n".join(note_parts))
                    if self._interrupted(generation, connection):
                        continue
            except Exception:
                _log.debug("realtime send_frame failed", exc_info=True)
                await asyncio.sleep(0.05)
                continue
            del self._pending_frame_notes[:len(extra_notes)]
            prev_jpeg = newest.jpeg
            prev_seq = newest.seq
            self._window_view = False
            self.frames_sent += 1
            self._last_screen = newest
            self._frame_sent.set()

    async def _act(self, ev: LiveEvent, generation: int, connection: int) -> dict[str, Any] | None:
        if self._interrupted(generation, connection):
            return {"ok": False, "error": "interrupted"}
        try:
            result = await self._handle_tool(ev.name, ev.arguments, call_id=ev.call_id, source=ev.source)
        finally:
            paused = self.executor.take_paused_tasks()
        if paused and result is not None:
            result["paused_tasks"] = paused
        return result

    async def _tool_pump(self) -> None:
        while not self._closed:
            ev = await self._tool_q.get()
            if ev is None or self._closed or self.killswitch.tripped:
                return
            await self.paused.wait()
            if self._closed or self.killswitch.tripped:
                return
            is_cancelled_fn = getattr(self.backend, "is_tool_cancelled", None)
            if ev.call_id and callable(is_cancelled_fn) and is_cancelled_fn(ev.call_id):
                discard_fn = getattr(self.backend, "discard_cancelled_tool", None)
                if callable(discard_fn):
                    discard_fn(ev.call_id)
                continue
            conn_gen = self._conn_gen
            if ev.unreadable:
                try:
                    await self.backend.send_tool_result(
                        ev.call_id, {"ok": False, "error": ev.unreadable},
                        respond=not self._speaking() and not self._halted)
                except Exception:
                    _log.debug("send_tool_result of an unreadable call failed", exc_info=True)
                continue
            generation = self._windows.generation
            self._last_tool_t = time.monotonic()
            self._cancel_idle_timer()
            self._executing_tool = True
            self._result_due = True
            self._wake_frame.set()
            task = asyncio.create_task(self._act(ev, generation, conn_gen))
            self._current_tool_task = task
            try:
                result = await task
            except Exception as exc:
                # The model is told, and the next call is carried out.
                _log.warning("the live voice tool %s failed", ev.name, exc_info=True)
                error = f"{type(exc).__name__}: {exc}"
                result = {"ok": False, "error": error, "mode": self.executor.mode}
                self._emit("command.executed", command=ev.name, verb=ev.name, via="none", ok=False, error=error)
            finally:
                self._current_tool_task = None
                self._executing_tool = False
            if self._closed or self.killswitch.tripped:
                return
            if result is None:  # the work has begun, and the call is answered when it ends
                self._jobs[ev.call_id] = conn_gen
                self._result_due = False
                continue
            # An unnamed sound ending without words may interrupt playback. A finished step can still
            # be reported. Never retry it, resume a queued step or talk over a named, pending transcript.
            sound_only = (generation + 1 == self._unnamed_sound == self._windows.generation
                          and not self._user_speaking and result.get("ok") is True)
            respond = (ev.name != "remain_silent" and not self._speaking() and not self._halted
                       and self.paused.is_set() and (generation == self._windows.generation or sound_only))
            if ev.name == "act_batch" and result.get("ok") and all(
                    r.get("accepted") and a.get("op") == "drag"
                    for r, a in zip(result["results"], ev.arguments["actions"])):
                # Each completion supplies its own view and wakes the model without polling.
                respond = False
            if self._reconnecting or self._conn_gen != conn_gen:
                note = self._format_disconnect_outcome_note(ev.name, ev.arguments, result)
                await self._deliver_disconnect_note(note)
            else:
                try:
                    await self.backend.send_tool_result(ev.call_id, result, respond=respond)
                except Exception:
                    note = self._format_disconnect_outcome_note(ev.name, ev.arguments, result)
                    self._pending_disconnect_notes.append(note)
                    _log.debug("send_tool_result failed after disconnect; queued outcome note", exc_info=True)
            self._result_due = False
            if not result.get("view_sent"):
                self._request_frame("tool_done", force=ev.name != "remain_silent")
            self._await_idle()

    async def _cleanup_after_failure(self, error: str) -> None:
        self._closed = True
        self._cancel_idle_timer()
        self._reconnecting = False
        self._stop_event.set()
        self._connected_event.set()
        self.paused.set()
        self._wake_frame.set()
        self._reconnect_audio.clear()
        self._reconnect_audio_bytes = 0
        current = asyncio.current_task()
        self._windows.interrupt()
        self.executor.interrupt_pending()
        siblings = [task for task in self._loops if task is not current]
        siblings.extend(self._window_reads.values())
        for task in siblings:
            task.cancel()
        if siblings:
            await asyncio.gather(*siblings, return_exceptions=True)
        await self._gestures.drain()
        self._loops = []
        try:
            await self.backend.close()
        except Exception:
            _log.debug("backend close after reconnect failure failed", exc_info=True)
        # Only now: a connection opened again before this end is told would be told dead too.
        self._failed = True
        self._emit("realtime.failed", error=error, reconnectable=True)

    async def _attempt_reconnect(self, reason: str = "", *, stalled: bool = False) -> bool:
        self._cut_off = self._cut_off or self._working()
        self._reconnecting = True
        self._last_screen = None
        self._windows.interrupt()
        self.executor.interrupt_pending()
        self._user_speaking, self._speech_item = False, ""
        if not stalled and time.monotonic() - self._connected_t >= STEADY_CONNECTION_S:
            self._reconnect_attempts = 0
        self._connected_event.clear()
        self._drain_tool_queue()
        while True:
            try:
                queued_pcm = self.audio_q.get_nowait()
            except asyncio.QueueEmpty:
                break
            if queued_pcm:
                self._buffer_reconnect_audio(queued_pcm)
        max_attempts = len(self._reconnect_backoffs)
        last_error = reason or "Realtime connection closed"
        while self._reconnect_attempts < max_attempts:
            delay = self._reconnect_backoffs[self._reconnect_attempts]
            self._reconnect_attempts += 1
            attempt = self._reconnect_attempts
            if self._closed or self.killswitch.tripped:
                self._reconnecting = False
                return False
            self._emit(
                "realtime.reconnecting",
                attempt=attempt,
                max_attempts=max_attempts,
                message="正在重新连接",
            )
            if delay > 0:
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=delay)
                    self._reconnecting = False
                    return False
                except TimeoutError:
                    pass
            if self._closed or self.killswitch.tripped:
                self._reconnecting = False
                return False
            try:
                await self.backend.close()
            except Exception:
                _log.debug("closing stale realtime backend before reconnect failed", exc_info=True)
            has_handle = bool(getattr(self.backend, "resume_handle", None))
            pre_notes = list(self._pending_disconnect_notes)
            notes = list(pre_notes)
            if self._cut_off and self._pending_input and not has_handle:
                notes.append(f"The last {self._pending_input} input was already sent. Inspect its effect before "
                             "continuing. Do not repeat it based on the old request.")
            try:
                await self._connect(notes, resumed=has_handle)
            except Exception as exc:
                last_error = str(exc) or last_error
                continue
            if self._closed or self.killswitch.tripped:
                self._reconnecting = False
                return False
            self._connected_t = time.monotonic()
            del self._pending_disconnect_notes[:len(pre_notes)]
            self._conn_gen += 1
            buffered = list(self._reconnect_audio)
            self._reconnect_audio.clear()
            self._reconnect_audio_bytes = 0
            for chunk in buffered:
                if self._closed or self.killswitch.tripped:
                    self._reconnecting = False
                    return False
                try:
                    await self.backend.send_audio(chunk, self._input_sample_rate())
                except Exception:
                    _log.debug("flushing buffered reconnect audio failed", exc_info=True)
                    break
            self._reconnecting = False
            self._connected_event.set()
            if has_handle and pre_notes:
                for note in pre_notes:
                    await self._deliver_disconnect_note(note)
            post_notes = list(self._pending_disconnect_notes)
            self._pending_disconnect_notes.clear()
            for note in post_notes:
                await self._deliver_disconnect_note(note)
            self._request_frame("reconnected", force=True)
            self._emit("realtime.reconnected", attempt=attempt)
            if self._cut_off and self.paused.is_set():
                self._cut_off = False
                if not self._halted:
                    self.notify_when_idle(
                        "The connection was replaced in the middle of the user's request. " + (
                            "Your task is still running. Continue independent observations without repeating the task."
                            if self._job_runs() else "Look at the screen, do not repeat what is done, and go on."))
            return True
        await self._cleanup_after_failure(last_error)
        return False

    async def _event_pump(self) -> None:
        while not self._closed and not self.killswitch.tripped:
            reason = ""
            stalled = False
            try:
                async for ev in self.backend.events():
                    if self._closed or self.killswitch.tripped:
                        return
                    if ev.kind == "closed":
                        reason = ev.text
                        stalled = ev.code == "reply_stalled"
                        break
                    if ev.kind == "speech_stopped" or (
                            ev.role == "assistant" and not ev.unreadable and self._user_speaking):
                        self._user_speaking = False
                        self._speech_t = time.monotonic()
                    if ev.kind == "audio":
                        # Gemini supplies an audio stream alongside the output transcript.
                        # Replies are visual for every provider, including older relays.
                        continue
                    if ev.kind == "transcript":
                        late = bool(ev.item_id and self._speech_item and ev.item_id != self._speech_item)
                        # Where a service names what it heard, these are all its words.
                        noise = ev.role == "user" and bool(ev.item_id) and not any(sign.isalnum() for sign in ev.text)
                        if noise and not late:
                            self._words_here.set()
                            if not self.request_words():
                                self._dealt_with()
                        if not ev.text:
                            continue
                        if not late and not noise:
                            self._unnamed_sound = None
                        self._record_transcript(ev.role, ev.text, ev.item_id)
                        if ev.role != "user":
                            self._request_over = True
                        self._emit(
                            "realtime.transcript",
                            text=ev.text,
                            role=ev.role,
                            item_id=ev.item_id,
                            content_index=ev.content_index,
                        )
                        if ev.role == "user":
                            voice_cmd = match_voice_command(ev.text)
                            if voice_cmd is None and not late and any(sign.isalnum() for sign in ev.text):
                                # Something new, and no sound of the room. Not every service says when speech begins.
                                self._halted = False
                            if voice_cmd is None and not noise:
                                self._note_words(ev.text, ev.item_id)
                            if not late:
                                self._words_here.set()
                            if voice_cmd is not None:
                                await self._handle_voice_command(voice_cmd, ev.text, late=late, item_id=ev.item_id)
                                if self._closed or self.killswitch.tripped:
                                    return
                    elif ev.kind == "answered":
                        self._pending_input = ""
                        self._reconnect_attempts = 0
                        self._end_request(forget=False)
                        self._emit("realtime.answered")
                        self._dealt_with()
                    elif ev.kind == "barge_in":
                        if self._awaiting_transcript:
                            # Wake the previous request without letting it take this item's words.
                            self._words_here.set()
                            self._words_here = asyncio.Event()
                            self._request.clear()
                            self._request_over = True
                        self._speech_item = ev.item_id
                        self._undecided = True
                        if ev.item_id:
                            if self._request_over:
                                self._request.clear()
                                self._request_over = False
                            self._request.setdefault(ev.item_id, "")
                            self._words_here.clear()
                        await self._handle_barge_in(ev.item_id)
                    elif ev.kind == "error":
                        if _concerns_nobody(ev):
                            _log.debug("live voice error passed over: %s (%s)", ev.text, ev.code)
                            continue
                        _log.warning("live voice error: %s (%s)", ev.text, ev.code)
                        self._emit("realtime.error", error=ev.text, code=ev.code)
                    elif ev.kind == "tool_call":
                        if self._halted:
                            await self._say_not_run([ev])
                            continue
                        if ev.call_id:
                            if ev.call_id in self._received_calls:
                                continue
                            self._received_calls.append(ev.call_id)
                        if ev.name == "quick_step" and ev.source is None and self._last_screen:
                            ev = replace(ev, source=self._last_screen.source)
                        if ev.name in ("window_steps", "act_batch") and ev.source is None:
                            ev = replace(ev, source=FrameSource(0, (), self._windows.watches.sources()))
                        await self._tool_q.put(ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = close_reason(exc)
                _log.debug("realtime event stream raised; attempting reconnect", exc_info=True)
            if self._closed or self.killswitch.tripped:
                return
            if not await self._attempt_reconnect(reason, stalled=stalled):
                return

    def _interrupted(self, generation: int, connection: int) -> bool:
        return (generation != self._windows.generation or connection != self._conn_gen
                or self._closed or self.killswitch.tripped or self._halted or self._reconnecting
                or not self.paused.is_set() or self.executor._should_stop())

    async def _manage_tasks(self, args: dict[str, Any]) -> dict[str, Any]:
        if not self._on_tasks or self.executor.mode == "dry-run":
            return {"ok": False, "error": "task control unavailable"}
        generation, connection = self._windows.generation, self._conn_gen

        def stopped() -> bool:
            return self._interrupted(generation, connection)

        result = await self._on_tasks(args, stopped)
        if not stopped():
            if args.get("action") == "start" and result.get("ok"):
                self.take_transcript()
            self._end_request()
            self._dealt_with()
            self._wake_frame.set()
        return result

    async def _hand_over(self, prompt: str, call_id: str) -> dict[str, Any] | None:
        """Give the user's request to the one who works. None: the call is answered when the work has ended."""
        if not prompt:
            return {"ok": False, "error": "prompt is required"}
        generation, connection = self._windows.generation, self._conn_gen
        self._awaiting_transcript = True
        try:
            await asyncio.wait_for(self._words_here.wait(), timeout=WORDS_S)
        except TimeoutError:
            pass
        finally:
            self._awaiting_transcript = False
        if self._interrupted(generation, connection):
            return {"ok": False, "error": "interrupted before starting"}
        if self._halted:
            return {"ok": False, "error": "not run: the user said to stop"}
        if self._on_request is None:
            return {"ok": False, "error": "nobody is here to work on it"}
        status, message = self._on_request(prompt, call_id)
        if status == "refused":
            return {"ok": False, "status": status, "error": message}
        self._end_request()
        if not self._speaking():
            self._undecided = False
        if status == "steered":
            return {"status": status, "note": codex_voice.STEER_ACKNOWLEDGEMENT}
        if getattr(self.backend, "holds_calls", True):
            return None
        self._jobs[call_id] = None
        return {"status": status, "note": codex_voice.STARTED_ACKNOWLEDGEMENT}

    async def _fresh_view(self, generation: int, connection: int, *, settle: bool = True) -> bool:
        """Only a picture captured after dispatch counts. A queued frame may predate the action."""
        if self._look is None or not self._loops or self._windows.watches:
            return False
        frame = None
        if settle and self._wake_capture is not None:
            started = time.monotonic()
            self._wake_capture()
            frame = await self.ring.changed_since(started, SETTLE_S)
        elif settle:
            await asyncio.sleep(SETTLE_S)
        if self._interrupted(generation, connection):
            return False
        if frame is None:
            frame = await self._picture()
        if not frame or self._interrupted(generation, connection):
            return False
        return await self._show_screen(frame.seq) and not self._interrupted(generation, connection)

    async def _relocate(self, latest: Frame) -> dict[str, Any]:
        sent = bool(self._loops and await self._show_screen(latest.seq))
        where = self._last_screen if sent and self._last_screen else latest
        return {"ok": False, "dispatched": False, "view_sent": sent, "error": (
            f"View changed on {where.surface}. Nothing sent. Locate the target in the current picture.")}

    async def _quick_step(self, line: str, *, show: Command | None = None,
                          source: FrameSource | None = None, target: dict | None = None) -> dict[str, Any]:
        """Run the shared input language. A dispatch receipt is distinct from an observed result."""
        if line == "look" and target is None:
            if self._gestures.active:
                return await self._gestures.observe({})
            self._windows.watches.clear()
            self.executor.task_over()
            sent = await self._fresh_view(self._windows.generation, self._conn_gen, settle=False)
            return {"ok": sent, "view_sent": sent, **({} if sent else {"error": "no new screen picture available"})}
        cmd = show or (pointing.parse_input(line) if "\n" not in line else None)
        generation, connection = self._windows.generation, self._conn_gen
        mode, epoch = self.executor.mode, self.executor._epoch

        def current_input() -> bool:
            return (self.executor.mode == mode and self.executor._epoch == epoch
                    and not self._interrupted(generation, connection))

        frame = self._last_screen or self.ring.newest()
        locator = ""
        if target is not None and (not frame or self._window_view or self._windows.watches):
            return {"ok": False, "error": "Use a current desktop view or window_steps for a watched window."}
        if (target is not None or isinstance(cmd, Rejected)) and source and frame:
            # A response may wait behind another call. Resolve its targets on the picture it saw.
            original = frame if source.seq == frame.seq else self.ring.at(source.seq)
            if not original or source.geometry != frame.geometry or original.geometry != source.geometry:
                return await self._relocate(frame)
            frame = original
        if target is not None and frame:
            located = await self._windows.locator.locate(
                target, frame, self.elements, self.executor.space, valid=current_input)
            if isinstance(located, Rejected):
                if not self._interrupted(generation, connection):
                    # A lookup failure is evidence of no dispatch. Do not store the user description or image.
                    self._emit("command.executed", command="locate target", verb="locate", via="none",
                               ok=False, error=located.reason, picture_seq=0)
                return {"ok": False, "dispatched": False, "error": located.reason}
            if not current_input():
                return {"ok": False, "dispatched": False, "error": "interrupted before dispatch"}
            cmd, locator = located.command, located.locator
        named = isinstance(cmd, Rejected)
        if named and frame and not self._window_view and not self._windows.watches:
            cmd = await asyncio.to_thread(pointing.resolve_named, cmd, frame, self.elements, self.executor.space)
        if isinstance(cmd, Rejected):
            return {"ok": False, "error": cmd.reason}
        if cmd is None or (cmd.verb not in MUTATING and cmd.verb != "wait"):
            return {"ok": False, "error": "expected one input command or look"}
        page_step = cmd.args["op"] if cmd.verb == "page" else ""
        if not page_step and cmd.verb not in ("release", "open") and (self._windows.watches or self._window_view):
            return {"ok": False, "error": "use window_steps input for that window, or look for the desktop"}
        if any(isinstance(v, float) and not math.isfinite(v) for v in cmd.args.values()):
            return {"ok": False, "error": "invalid coordinates"}
        # A before/after observation belongs to this command, even while the first frame is in flight.
        scrolls = cmd.verb == "scroll"
        before = await self._picture() if scrolls else None
        # Keep the view the command referred to, or bind its first delivered view if it arrived mid-capture.
        frame = frame or self._last_screen or self.ring.newest()
        if self._interrupted(generation, connection):
            return {"ok": False, "error": "interrupted before dispatch"}
        if cmd.verb in ("click", "double", "move", "drag", "scroll") and "ref" not in cmd.args:
            checked = None
            if (self._look is not None and frame and cmd.verb in ("click", "double", "drag")
                    and (locator or named or time.monotonic() - frame.ts > self._exec_frame_interval_s)):
                checked = await self._picture()
                if not checked or self._interrupted(generation, connection):
                    return {"ok": False, "error": "No current picture to check the target. Nothing sent."}
            latest = checked or self.ring.newest()
            if self._loops and self._last_screen is None:
                return {"ok": False, "error": "no picture delivered yet, use look"}
            if latest and frame and (latest.geometry != frame.geometry or (source and source.geometry != frame.geometry)):
                return await self._relocate(latest)
            if frame is None and cmd.verb != "scroll":
                return {"ok": False, "error": "no screen picture yet, use look"}
            if frame is not None:
                for suffix in ("1", "2") if cmd.verb == "drag" else ("",):
                    x, y = to_frame_pixels(cmd.args["x" + suffix], cmd.args["y" + suffix],
                                           frame.width, frame.height, self.executor.space)
                    if not (0 <= x < frame.width and 0 <= y < frame.height):
                        return {"ok": False, "error": "point outside the current picture, use look"}
                if latest and cmd.verb in ("click", "double", "drag"):
                    # Labels have just been resolved. Pixels may come from an earlier image of the same desktop.
                    original = frame if named or locator or not source or source.seq == frame.seq else self.ring.at(source.seq)
                    if not original or (original is not latest and await asyncio.to_thread(
                            pointing.target_changed, original, latest, cmd, self.executor.space)):
                        return await self._relocate(latest)
                    current = self.ring.newest()
                    # A third picture may have arrived while the worker was comparing the first two.
                    if (current and current.seq > latest.seq
                            and (current.geometry != latest.geometry or current.jpeg != latest.jpeg)):
                        return await self._relocate(current)
                    frame = latest  # Measure the outcome from the last check, not from before inference.
        if cmd.verb in ("type", "press") and not self.executor.bind_direct_keys(cmd):
            if frame is None or not await asyncio.to_thread(self.executor.bind_visible_keys, cmd, frame):
                return {"ok": False, "error": "select the app first or use window_steps input"}
        if page_step in ("click", "type", "press") and not (self.executor.pages and self.executor.pages._tab):
            return {"ok": False, "error": "read a tab first and use only its own references"}
        if self._job_runs() and self._app_available is None and page_step not in _PAGE_READS:
            return {"ok": False, "error": "task in progress: no coordinator is available for this input"}
        typing = "type" in (cmd.verb, page_step)
        display = ("page type" if page_step else "type") if typing else cmd.raw
        self._emit("command.executing", active=True, command=display)
        try:
            if not current_input():
                return {"ok": False, "dispatched": False, "error": "interrupted before dispatch"}
            res = await self.executor.execute(cmd, frame)
            if res.ok and cmd.verb in MUTATING and page_step not in _PAGE_READS and current_input():
                # A disconnect can happen while waiting for the post-input picture.
                self._pending_input = f"page {page_step}" if page_step else ("show" if show else cmd.verb)
        finally:
            self._emit("command.executing", active=False, command=display)
        ok, error = res.ok, res.error
        if cmd.verb == "open" and (show or "active" in res.observed):
            if self._interrupted(generation, connection):
                return {"ok": False, "error": "interrupted; check the window before retrying"}
            seen = res.observed
            if show and ok and not (seen.get("active") and seen.get("visible")):
                ok, error = False, "could not verify a visible foreground window"
            state = "visible in foreground" if show else computer_status.window_state(seen)
            self._emit("command.executed", command=display, verb="show" if show else "open", via=res.via,
                       ok=ok, error=error, result=state if ok else "")
            if not ok:
                return {"ok": False, "error": error}
            sent = await self._fresh_view(generation, connection)
            if not self._interrupted(generation, connection):
                self._dealt_with()
            return {"ok": True, "app": seen["app"], "active": seen["active"], "status": state, "view_sent": sent,
                    **({"current_desktop_window": seen["current_desktop_window"]} if "current_desktop_window" in seen else {}),
                    **({"visible": True} if show else {}),
                    **({"unoccluded_for_paint": True} if seen.get("unoccluded_for_paint") else {}),
                    **({"blank_capture": seen["blank_capture"]} if seen.get("blank_capture") else {})}
        if page_step in _PAGE_READS:
            if (generation != self._windows.generation or connection != self._conn_gen or self._reconnecting
                    or self._closed or self.killswitch.tripped or self.executor._should_stop()):
                return {"ok": False, "error": "interrupted"}
            self._emit("command.executed", command=display, verb="page_read", via=res.via, ok=ok, error=error)
            # Pages already paginates. Truncating a part here would skip text on the next page more.
            return {"ok": ok, "page": res.observed.get("page", ""), **({"error": error} if error else {})}
        if cmd.verb not in ("scroll", "open"):
            # The executor can have completed a dispatch just as the user interrupted. Preserve
            # its receipt, but never send stale page content or another action into the new turn.
            if self._interrupted(generation, connection):
                return {"ok": ok, "view_sent": False, **(
                    {"status": "dispatched before interruption, inspect before continuing"} if ok
                    else {"error": error or "interrupted"})}
            if cmd.verb in ("click", "double", "drag"):
                sent = ok and await self._fresh_view(generation, connection)
                after = self._last_screen if sent else None
                if not ok:
                    evidence = {"error": error}
                else:
                    evidence = await asyncio.to_thread(pointing.outcome, frame, after, cmd, self.elements,
                                                       self.executor.space, res.cursor)
                    if cmd.verb == "drag":
                        evidence = pointing.drag_evidence(evidence, res.observed.get("destination_state"))
                if ok and cmd.verb == "drag" and frame is not None:
                    evidence["input_pixels"] = pointing.input_pixels(cmd, frame, self.executor.space)
                if self._interrupted(generation, connection):
                    return {"ok": ok, "view_sent": False, "status": "Interrupted. Inspect before continuing."}
                note = evidence.get("status", "")
                if locator:
                    evidence["locator"] = locator
                    note = f"{note} Target location: {locator}."
                self._emit("command.executed", command=display, verb=cmd.verb, via=res.via, ok=ok, error=error,
                           cursor=res.cursor, picture_seq=after.seq if after else 0, result=note)
                return {"ok": ok, "view_sent": sent, **evidence}
            self._emit("command.executed", command=display, verb="page_type" if typing and page_step else cmd.verb, via=res.via, ok=ok,
                       error=error, cursor=res.cursor)
            if not ok:
                return {"ok": False, "error": error}
            if page_step:
                page = res.observed.get("page", "")[:_PAGE_CHARS]
                sent = False if page else await self._fresh_view(generation, connection)
                return {"ok": True, "status": "dispatched, verify with page read", "view_sent": sent, "page": page}
            sent = await self._fresh_view(generation, connection, settle=cmd.verb not in ("wait", "hold", "release"))
            return {"ok": True, "view_sent": sent, "status": (
                "input dispatched, verify the effect in the new picture" if sent else
                "input dispatched, effect unknown. Use look before reporting completion.")}
        after = None
        if self._wake_capture is not None:
            started = time.monotonic()
            self._wake_capture()
            after = await self.ring.changed_since(started, SETTLE_S)
        else:
            await asyncio.sleep(SETTLE_S)
        if after is None:
            after = await self._picture()
        if ok and scrolls:
            if before is None or after is None:
                ok, error = False, "the screen cannot be seen, so nobody knows whether it scrolled"
            elif not await asyncio.to_thread(pictures_differ, before.jpeg, after.jpeg):
                ok, error = False, "nothing changed on the screen"
        sent = bool(after and self._loops and not self._interrupted(generation, connection)
                    and await self._show_screen(after.seq))
        self._emit("command.executed", command=display, verb=cmd.verb, via=res.via, ok=ok, error=error,
                   cursor=res.cursor)
        out: dict[str, Any] = {"ok": ok, "view_sent": sent}
        if error:
            out["error"] = error
        if "page" in res.observed:
            out["page"] = res.observed["page"][:_PAGE_CHARS]
        return out

    async def _observe_or_operate(self, name: str, args: dict[str, Any],
                                  source: FrameSource | None = None) -> dict[str, Any]:
        mode = self.executor.mode
        if mode == "dry-run":
            return {"ok": False, "error": "Guide mode operates nothing", "mode": mode}
        steps = args.get("steps")
        status = name == "computer_status"
        reading = status or (isinstance(steps, list) and bool(steps) and all(
            isinstance(step, dict) and step.get("op") in ("read", "watch", "unwatch") for step in steps))
        if not reading and self._job_runs() and self._app_available is None:
            return {"ok": False, "error": "task in progress: read windows directly or update that task for changes"}
        connection, generation = self._conn_gen, self._windows.generation

        def stopped() -> bool:
            return (self._closed or self.killswitch.tripped or self._halted or not self.paused.is_set()
                    or self._reconnecting or connection != self._conn_gen or generation != self._windows.generation
                    or self.executor.mode != mode or self.executor._should_stop() or (not reading and self._job_runs() and self._app_available is None))

        command, summary = name, ""
        if not status and isinstance(steps, list):
            command = " · ".join(
                (f"{row['op']} · " if row.get("op") in ("copy_into", "move_into") else "")
                + str(row.get("app", ""))[:50] for row in steps if isinstance(row, dict)
            ) or name
        self._emit("command.executing", active=True, command=command)
        try:
            if status:
                if self.executor.watched:
                    await self.executor.watched()
                result = await computer_status.observe(self.executor, args, stopped)
                for row in result.get("results", []):
                    row.pop("pid", None)  # Process identity stays local.
                    if (row.get("running") and row["ok"] and "current_desktop_window" in row
                            and args.get("apps") == [row["check"]]):
                        summary = row["status"] = computer_status.window_state(row)
            else:
                picture = isinstance(steps, list) and any(
                    isinstance(step, dict) and step.get("op") in ("input", "watch", "unwatch", "copy_into", "move_into")
                    for step in steps)
                if picture:
                    watches = self._windows.watches
                    before = {w.window: w.delivered for w in watches.items.values()}

                    async def deliver_watch(watch: window_steps.Watch) -> None:
                        if not stopped():
                            await self._window_picture(only=watch)

                    result = await self._windows.run(steps, stopped, source=source, deliver_watch=deliver_watch)
                else:
                    result = await self._windows.run(steps, stopped)
                if isinstance(steps, list) and not stopped():
                    for step, row in zip(steps, result.get("results", ())):
                        op = step.get("op") if isinstance(step, dict) else None
                        if row.get("ok") and op in ("input", "press", "fill", "copy_into", "move_into"):
                            self._pending_input = "window" if op == "input" else f"window {op}"
                            if op in ("copy_into", "move_into"):
                                for watch in watches.items.values():
                                    if watch.window == row.get("window") and not watch.motion:
                                        watch.reset_view()
                if picture:
                    if watches and not stopped():
                        if any(isinstance(row, dict) and row.get("op") == "unwatch" for row in steps):
                            for watch in watches.items.values():
                                if not watch.motion:
                                    watch.reset_view()
                        await self._window_picture(pending=True)
                    if not watches and self._window_view and not stopped():
                        self._request_frame("back_to_screen", force=True)
                    if not stopped():
                        delivered = {w.window: w.delivered for w in watches.items.values()}
                        for step, row in zip(steps, result.get("results", ())):
                            if row.get("ok") and "window" in row and row.get("status"):
                                frame = delivered.get(row["window"])
                                row["view_sent"] = frame is not None
                                if frame is None and (blank_error := watches.blank_error(row["window"])):
                                    row["ok"] = False
                                    row["error"] = blank_error
                                    row["status"] = blank_error
                                    result["ok"] = False
                                    result.setdefault("error", blank_error)
                                    continue
                                if step.get("op") == "input":
                                    if row.get("control_changed"):
                                        row.update(effect="control_changed", status="Check control_after against the goal.")
                                    else:
                                        points = row.get("input_pixels")
                                        info = await asyncio.to_thread(
                                            pointing.window_outcome, before.get(row["window"]), frame, points)
                                        if points and len(points) == 2:
                                            info = pointing.drag_evidence(info, row.get("destination_state"))
                                        row.update(info)
                        summary = " · ".join(
                            f"{row['window']} {row.get('destination_state') or row['effect']}"
                            + (f" ({row['locator']})" if row.get("locator") else "")
                            for row in result.get("results", ()) if row.get("effect")
                        )
        finally:
            self._emit("command.executing", active=False, command=command)
        self._emit("command.executed", command=command, verb=name, via="system" if status else "ax", ok=result["ok"],
                   error=result.get("error"), result=summary)
        if not self._speaking() and generation == self._windows.generation:
            self._end_request(forget=False)
            self._dealt_with()
        return result

    async def _handle_tool(self, name: str, args: dict[str, Any], *, call_id: str = "",
                           source: FrameSource | None = None) -> dict[str, Any] | None:
        """Carry out a call and give its result; None where the result comes later (``finish_call``)."""
        frame = self.ring.newest()
        if name in ("annotate", "overlay") and (self._windows.watches or self._window_view):
            return {"ok": False, "error": "wait for a fresh desktop view before annotating"}
        if name == "app_action":
            if host.system() != "darwin" or self.executor.mode == "dry-run":
                return {"ok": False, "error": "app_action requires Mac operating mode"}
            generation, connection = self._windows.generation, self._conn_gen
            command = mac_apps.describe(args)
            self._emit("command.executing", active=True, command=command)
            try:
                result = await mac_apps.perform(self.executor, args, lambda: self._interrupted(generation, connection))
            finally:
                self._emit("command.executing", active=False, command=command)
            self._emit("command.executed", command=command, verb=name, via="system", ok=result["ok"],
                       error=result.get("error"), result=result.get("status", ""))
            if not self._interrupted(generation, connection):
                self._end_request(forget=False)
                self._dealt_with()
                self.executor.task_over()
                result["view_sent"] = await self._fresh_view(generation, connection)
            return result
        if name == "show_app":
            if host.system() != "darwin" or self.executor.mode == "dry-run":
                return {"ok": False, "error": "show_app is unavailable in this mode or on this platform"}
            value = args.get("app")
            app = value.strip() if isinstance(value, str) else ""
            if (set(args) != {"app"} or not app or not app.isprintable() or "/" in app
                    or app.casefold().startswith("pid:")):
                return {"ok": False, "error": "expected one application name or bundle identifier"}
            cmd = Command("open", {"app": app, "foreground": True}, "show " + json.dumps(app, ensure_ascii=False))
            return await self._quick_step("", show=cmd)
        if name == "use_tool":
            if not self._on_use_tool or self.executor.mode == "dry-run":
                return {"ok": False, "error": "conversation tools unavailable"}
            generation, connection = self._windows.generation, self._conn_gen
            try:
                result = await self._on_use_tool(args, call_id, lambda: self._interrupted(generation, connection))
            except ValueError as exc:
                return {"ok": False, "error": str(exc)[:240]}
            if not self._interrupted(generation, connection):
                self._dealt_with()
                self._end_request(forget=False)
            if result is None and not getattr(self.backend, "holds_calls", True):
                self._jobs[call_id] = None
                return {"status": "started", "note": codex_voice.STARTED_ACKNOWLEDGEMENT}
            return result
        if name == "manage_tasks":
            return await self._manage_tasks(args)
        if name == "act_batch":
            return await self._gestures.run(args, source)
        if name == "observe":
            return await self._gestures.observe(args)
        if name in ("computer_status", "window_steps"):
            return await self._observe_or_operate(name, args, source)
        if name in ("run_task", "quick_step"):
            if self.executor.mode == "dry-run":
                return {"ok": False, "error": "Guide mode operates nothing", "mode": self.executor.mode}
            if name == "run_task":
                return await self._hand_over(str(args.get("prompt") or "").strip(), call_id)
            generation = self._windows.generation
            target = args if "target" in args or "destination" in args else None
            result = await self._quick_step(str(args.get("line") or "").strip(), source=source, target=target)
            if result["ok"] and generation == self._windows.generation:
                self._end_request(forget=False)
                self._dealt_with()
            return {**result, "mode": self.executor.mode}

        if name == "remain_silent":
            self._end_request()
            self._emit("realtime.silent")
            self._dealt_with()
            return {}

        if name == "recall" and self._on_recall is not None:
            try:
                found = await asyncio.wait_for(
                    asyncio.to_thread(self._on_recall, str(args.get("query") or "")), timeout=RECALL_S)
            except Exception as exc:
                _log.warning("the live voice could not look something up", exc_info=True)
                return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            return {"ok": True, "found": found}

        if name == "annotate":
            label = str(args.get("label") or "")
            raw_ref = args.get("ref")
            if raw_ref not in (None, ""):
                norm_ref = parse_element_ref(str(raw_ref))
                if not norm_ref:
                    return {"ok": False, "error": f"invalid element ref {raw_ref!r}", "mode": self.executor.mode}
                cmd = Command("annotate", {"ref": norm_ref, "label": label}, f'annotate {norm_ref} "{label}"')
            elif args.get("x") is None or args.get("y") is None:
                return {"ok": False, "error": "annotate needs ref, or x and y", "mode": self.executor.mode}
            else:
                cmd = Command(
                    "annotate",
                    {
                        "x": float(args["x"]),
                        "y": float(args["y"]),
                        "w": float(args.get("w") or 0),
                        "h": float(args.get("h") or 0),
                        "label": label,
                    },
                    f'annotate {args["x"]} {args["y"]} "{label}"',
                )
            res = await self.executor.execute(cmd, frame)
            self._emit(
                "command.executed",
                command=cmd.raw,
                verb="annotate",
                via=res.via,
                ok=res.ok,
                error=res.error,
                annotation=res.annotation,
            )
            out: dict[str, Any] = {"ok": res.ok, "annotation": res.annotation, "mode": self.executor.mode}
            if res.error:
                out["error"] = res.error
            return out

        if name == "overlay":
            op = str(args.get("op") or "upsert").lower()
            cmd_args: dict[str, Any] = {"op": op}
            if args.get("id"):
                cmd_args["id"] = str(args["id"])[:40]
            if args.get("kind"):
                cmd_args["kind"] = str(args["kind"])
            if args.get("center"):
                cmd_args["center"] = True
            if args.get("ref"):
                norm_ref = parse_element_ref(str(args["ref"]))
                if norm_ref:
                    cmd_args["ref"] = norm_ref
            for k in ("x", "y", "w", "h", "r", "x2", "y2", "fontSize", "scale", "weight", "opacity"):
                if k in args and args[k] is not None:
                    cmd_args[k] = float(args[k])
            for k in ("text", "title", "label", "color", "bg"):
                if k in args and args[k] is not None:
                    cmd_args[k] = str(args[k])
            cmd = Command("overlay", cmd_args, f"overlay {op} {cmd_args.get('id', '')}".strip())
            res = await self.executor.execute(cmd, frame)
            self._emit(
                "command.executed",
                command=cmd.raw,
                verb="overlay",
                via=res.via,
                ok=res.ok,
                error=res.error,
                annotation=res.annotation,
            )
            out_ov: dict[str, Any] = {"ok": res.ok, "overlay": res.annotation, "mode": self.executor.mode}
            if res.error:
                out_ov["error"] = res.error
            return out_ov

        return {"error": f"unknown tool {name!r}", "mode": self.executor.mode}
