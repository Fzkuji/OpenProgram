"""Full-duplex realtime session bridging audio and screen frames to the voice model.

Connects to OpenProgram's realtime gateway (or an injectable backend in tests),
paces screen frames by voice/tool activity, handles server-VAD barge-in and
PCM16 model audio output. The voice model operates controls directly and delegates
longer tasks with ``background_agent`` to one Agent turn, whose call is answered
only when that work has ended (``codex_voice.py``).
"""
from __future__ import annotations

import asyncio
import base64
from collections import deque
from dataclasses import dataclass, field, replace
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable, Protocol
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
import uuid

_log = logging.getLogger(__name__)

from . import codex_voice, host, window_steps
from .commands import Command, Rejected, parse_element_ref, parse_line
from .elements import ElementTracker
from .executor import LiveExecutor
from .frames import Frame, FrameRing, diff_box, pictures_differ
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
EXEC_FRAME_INTERVAL_S: float = 2.0
# How long a program gets to draw what a step did before the picture for the model is taken, and how long that
# picture may take.
SETTLE_S: float = 0.3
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
_QUICK_PAGE_STEPS = frozenset({"open", "go", "back", "forward", "reload", "scroll"})
# The page's text that the result of a quick step carries.
_PAGE_CHARS = 2000


def realtime_tools_for_mode(mode: str, *, recall: bool = False) -> list[dict[str, Any]]:
    """The tools of the voice model; in Guide mode none that operates anything."""
    tools = [tool for tool in TOOLS if mode != "dry-run" or tool["name"] in _GUIDE_TOOL_NAMES]
    if mode == "background" and host.system() == "darwin":
        tools.append(window_steps.TOOL)
    return [*tools, RECALL_TOOL] if recall else tools


TOOLS = [
    codex_voice.BACKGROUND_AGENT_TOOL,
    {
        "type": "function",
        "name": "quick_step",
        "description": (
            "Do one small step at once, for a request that is nothing more than this step. One line: open \"App name\" | "
            "scroll X Y DX DY (X Y is a point in the newest picture, DY > 0 scrolls down by about DY pixels) | "
            "scroll #ID DX DY | page open \"URL\" | page go \"URL\" | page back | page forward | page reload | "
            "page scroll up|down (page is OpenProgram's own built-in browser) | click #ID (current Elements list). For "
            "complex work use background_agent. Refused while the background agent works."
        ),
        "parameters": {
            "type": "object",
            "properties": {"line": {"type": "string"}},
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

    max_fps: float = 1.0
    DEFAULT_VOICE: str = "alloy"
    DEFAULT_CONNECT_TIMEOUT_S: float = 10.0

    def __init__(
        self,
        model_ref: str,
        *,
        beta: str = "",
        voice: str = DEFAULT_VOICE,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        key_owner: Any = None,
        dialer: Callable[[str, dict[str, str], list[str]], Awaitable[Any]] | None = None,
    ) -> None:
        self.model_ref = model_ref
        self.beta = beta
        self.voice = voice or self.DEFAULT_VOICE
        self._connect_timeout_s = max(0.01, float(connect_timeout_s))
        self._key_owner = key_owner
        self._dialer = dialer
        self.resume_handle: str | None = None
        self._upstream = None
        self._closed = False
        self._last_image_item_id: str | None = None
        self._active_response = False
        self._response_create_in_flight = False
        self._pending_response_create = False
        self._cancel_sent = False
        # An answer already asked for that has not begun is cancelled as soon as it does.
        self._cancel_next = False
        # Whether the answer that runs calls a tool: the result of the call asks for the next one.
        self._calls_tool = False
        # Calls whose result the service does not have: it can answer once it has them all.
        self._open_calls: set[str] = set()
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
        self._last_image_item_id = None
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
        dial_fn = self._dialer or gw_rt.dial
        try:
            self._upstream = await dial_fn(url, headers, [])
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
                    "output_modalities": ["audio"],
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
                        "output": {
                            "format": {"type": "audio/pcm", "rate": 24000},
                            "voice": self.voice,
                        },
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

    def _forget_answers(self) -> None:
        self._drop_retry()
        self._active_response = False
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
            return
        self._response_create_in_flight = True
        self._cancel_next = False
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
            try:
                await self._upstream.send(json.dumps({"type": "response.create"}))
            except Exception:
                self._response_create_in_flight = False
                _log.debug("asking again for an answer failed", exc_info=True)

        self._retry_task = asyncio.create_task(again())
        _log.info("the live voice service failed to answer (%s); asking again in %.1f s", failed.code, delay)
        return True

    async def cancel_response(self) -> None:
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
            self._cancel_sent = False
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
        prev_id = self._last_image_item_id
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
        self._last_image_item_id = item_id
        if prev_id:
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
        if self._upstream is None:
            return
        self._open_calls.discard(call_id)
        await self._upstream.send(json.dumps({
            "type": "conversation.item.create",
            "item": {
                "type": "function_call_output",
                "call_id": call_id,
                "output": json.dumps(output, ensure_ascii=False),
            },
        }))
        if respond and not self._open_calls:
            await self._ask_for_answer()

    async def events(self):
        if self._upstream is None:
            return
        while not self._closed:
            if self._prefetched:
                msg = self._prefetched.popleft()
            else:
                try:
                    raw = await self._upstream.recv()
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
            if mtype == "response.created":
                self._active_response = True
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
                self._active_response = False
                self._response_create_in_flight = False
                self._cancel_sent = False
                response = msg.get("response")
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
                    call = call_event(
                        str(item.get("call_id") or ""), str(item.get("name") or ""), item.get("arguments"),
                        item_id=str(item.get("id") or ""),
                    )
                    if item.get("status") == "incomplete" and not call.unreadable:
                        call = replace(call, unreadable="not run: the call was cut short")
                    if call.name != "background_agent":
                        # That one is answered when the work has ended, and the model goes on talking meanwhile.
                        self._open_calls.add(call.call_id)
                    yield call
            elif mtype in ("response.output_audio.delta", "response.audio.delta") and msg.get("delta"):
                yield LiveEvent(
                    kind="audio",
                    audio_pcm=base64.b64decode(msg["delta"]),
                    role="assistant",
                    item_id=str(msg.get("item_id") or ""),
                    content_index=int(msg.get("content_index") or 0),
                )
            elif mtype in ("response.output_audio_transcript.delta", "response.audio_transcript.delta"):
                text = str(msg.get("delta") or "")
                if text:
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
                # The service answers what it heard by itself; asking for an answer now would be refused.
                self._response_create_in_flight = True
                self._cancel_next = False
            elif mtype == "error":
                if self._response_create_in_flight and not self._active_response:
                    self._response_create_in_flight = False
                err = msg.get("error")
                code = str(err.get("code") or "") if isinstance(err, dict) else ""
                yield LiveEvent(kind="error", text=_format_realtime_error(msg), code=code)

    async def close(self) -> None:
        self._closed = True
        self._last_image_item_id = None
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
        background: Callable[[], str] | None = None,
        on_recall: Callable[[str], str] | None = None,
    ) -> None:
        self.backend = backend
        self.ring = ring
        self.executor = executor
        self._windows = window_steps.WindowSteps(executor)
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
        # What the model is told of earlier work with its instructions, and what answers its tool recall. Both can
        # take a while, and run in a thread.
        self._background = background
        self._on_recall = on_recall
        # The background_agent calls whose work goes on, with the connection that waits for their answer; None where
        # they have one already.
        self._jobs: dict[str, int | None] = {}
        self.audio_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=400)
        self._tool_q: asyncio.Queue[LiveEvent | None] = asyncio.Queue()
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
        self._executing_tool = False
        self._user_speaking = False
        self._speech_t = -1e9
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

    def _output_sample_rate(self) -> int:
        rate = getattr(self.backend, "output_sample_rate", 24000)
        return int(rate) if isinstance(rate, int) and rate > 0 else 24000

    def _emit(self, kind: str, **data: Any) -> None:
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
            self._result_due or not self._tool_q.empty() or self._idle_timer is not None
            or getattr(self.backend, "_active_response", False)
            or getattr(self.backend, "_response_create_in_flight", False)
        )

    async def _show_screen(self) -> bool:
        """Send the picture there is now, and say whether it was sent in time."""
        if self.ring.newest() is None:
            return False
        self._frame_sent.clear()
        self._request_frame("look", force=True)
        try:
            await asyncio.wait_for(self._frame_sent.wait(), timeout=LOOK_S)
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
        if self._background is not None:
            try:
                background = await asyncio.wait_for(asyncio.to_thread(self._background), timeout=BACKGROUND_S)
            except Exception:
                _log.warning("the live voice begins without what is known of earlier work", exc_info=True)
        mode, recall = self.executor.mode, self._on_recall is not None
        parts = [codex_voice.voice_prompt(mode, recall=recall), background,
                 "" if resumed else self._talk_before(pre_notes)]
        await self.backend.connect("\n\n".join(filter(None, parts)), realtime_tools_for_mode(mode, recall=recall))

    def _talk_before(self, pre_notes: list[str]) -> str:
        parts = []
        if self._history:
            lines = [f"{entry['role']}: {entry['text'].strip()}" for entry in self._history if entry["text"].strip()]
            if lines:
                parts.append("Recent conversation before reconnect:\n" + "\n".join(lines))
        if pre_notes:
            parts.append("Status from before reconnect:\n" + "\n".join(pre_notes))
        return "\n\n".join(parts)

    @staticmethod
    def _format_disconnect_outcome_note(name: str, args: dict[str, Any], result: dict[str, Any]) -> str:
        return (
            f"Previous connection dropped while running {name}({json.dumps(args, ensure_ascii=False)}). "
            f"Do not repeat it; inspect the current screen before deciding. "
            f"Outcome: {json.dumps(result, ensure_ascii=False)}"
        )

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
        self._halted, self._cut_off = True, False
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
        self._windows.interrupt()
        self._user_speaking = True
        self._speech_t = time.monotonic()
        self._halted = False
        # The page stops the voice first.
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

    async def _handle_voice_command(self, action: str, text: str, *, late: bool = False) -> None:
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
        self._windows.interrupt()
        if late and action == "pause":
            self._emit("realtime.late_stop", text=text)
            return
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
            await self._show_screen()
            if self._speaking() or self._result_due or self._reconnecting or not self.paused.is_set():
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
        if not self._job_runs():
            self._emit("realtime.idle")

    async def close(self) -> None:
        self._closed = True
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
        to_cancel.extend(task for task in list(self._backend_state_tasks) if task is not current and not task.done())
        for task in to_cancel:
            task.cancel()
        if to_cancel:
            await asyncio.gather(*to_cancel, return_exceptions=True)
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
            try:
                await self.backend.send_audio(pcm, self._input_sample_rate())
            except Exception:
                if self._closed or self.killswitch.tripped:
                    return
                self._buffer_reconnect_audio(pcm)
                await asyncio.sleep(0.02)

    async def _frame_pump(self) -> None:
        # When a frame was last looked at, sent or not: one that shows no
        # change is a look too, or the loop never waits and holds the server.
        last_look = -1e9
        prev_jpeg: bytes | None = None
        while not self._closed and not self.killswitch.tripped:
            if self._reconnecting or not self.paused.is_set():
                self._wake_frame.clear()
                try:
                    await asyncio.wait_for(self._wake_frame.wait(), timeout=0.5)
                except TimeoutError:
                    pass
                continue
            if not self._frame_requested:
                if self._executing_tool:
                    remaining = self._exec_frame_interval_s - (time.monotonic() - last_look)
                    if remaining <= 0:
                        self._frame_requested = True
                    else:
                        self._wake_frame.clear()
                        try:
                            await asyncio.wait_for(self._wake_frame.wait(), timeout=remaining)
                        except TimeoutError:
                            if self._executing_tool:
                                self._frame_requested = True
                        continue
                else:
                    self._wake_frame.clear()
                    try:
                        await asyncio.wait_for(self._wake_frame.wait(), timeout=0.5)
                    except TimeoutError:
                        pass
                    continue
            if self._closed or self.killswitch.tripped or self._reconnecting or not self.paused.is_set():
                continue
            newest = self.ring.newest()
            if newest is None:
                newest = await self.ring.wait_for(lambda _f: True, timeout=0.25)
                if newest is None or self._closed or self.killswitch.tripped or self._reconnecting or not self.paused.is_set():
                    continue
            self._frame_requested = False
            last_look = time.monotonic()
            force = self._frame_force
            self._frame_force = False
            extra_notes = list(self._pending_frame_notes)
            self._pending_frame_notes.clear()
            frac, box = diff_box(prev_jpeg, newest.jpeg)
            if not force and not extra_notes and prev_jpeg is not None and box is None:
                continue
            note_parts: list[str] = list(extra_notes)
            if box is not None and frac < 0.35:
                note_parts.append(f"changed_region={box} frac={frac:.2f}")
            if self.elements is not None:
                elements_text = await self.elements.aget_prompt_elements(newest)
                if elements_text:
                    note_parts.append(elements_text)
            note = "\n".join(note_parts)
            try:
                await self.backend.send_frame(newest, note=note)
            except Exception:
                if extra_notes:
                    self._pending_frame_notes[:0] = extra_notes
                _log.debug("realtime send_frame failed", exc_info=True)
                await asyncio.sleep(0.05)
                continue
            prev_jpeg = newest.jpeg
            self.frames_sent += 1
            self._frame_sent.set()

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
            self._last_tool_t = time.monotonic()
            self._cancel_idle_timer()
            self._executing_tool = True
            self._result_due = True
            self._wake_frame.set()
            task = asyncio.create_task(self._handle_tool(ev.name, ev.arguments, call_id=ev.call_id))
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
            # Any sound counts as speech. Unless they still speak, or said to stop, the model goes on.
            respond = (ev.name != "remain_silent" and not self._speaking() and not self._halted
                       and self.paused.is_set())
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
        siblings = [task for task in self._loops if task is not current]
        for task in siblings:
            task.cancel()
        if siblings:
            await asyncio.gather(*siblings, return_exceptions=True)
        self._loops = []
        try:
            await self.backend.close()
        except Exception:
            _log.debug("backend close after reconnect failure failed", exc_info=True)
        # Only now: a connection opened again before this end is told would be told dead too.
        self._failed = True
        self._emit("realtime.failed", error=error, reconnectable=True)

    async def _attempt_reconnect(self, reason: str = "") -> bool:
        self._cut_off = self._cut_off or self._working()
        self._reconnecting = True
        self._user_speaking, self._speech_item = False, ""
        if time.monotonic() - self._connected_t >= STEADY_CONNECTION_S:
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
            try:
                await self._connect(pre_notes, resumed=has_handle)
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
                            "The background agent still works on what it was given: do not give it that again."
                            if self._job_runs() else "Look at the screen, do not repeat what is done, and go on."))
            return True
        await self._cleanup_after_failure(last_error)
        return False

    async def _event_pump(self) -> None:
        while not self._closed and not self.killswitch.tripped:
            reason = ""
            try:
                async for ev in self.backend.events():
                    if self._closed or self.killswitch.tripped:
                        return
                    if ev.kind == "closed":
                        reason = ev.text
                        break
                    if ev.kind == "speech_stopped" or (
                            ev.role == "assistant" and not ev.unreadable and self._user_speaking):
                        self._user_speaking = False
                        self._speech_t = time.monotonic()
                    if ev.kind == "audio":
                        if ev.audio_pcm:
                            self._emit(
                                "audio",
                                pcm16_b64=base64.b64encode(ev.audio_pcm).decode("ascii"),
                                sample_rate=self._output_sample_rate(),
                                item_id=ev.item_id,
                                content_index=ev.content_index,
                            )
                    elif ev.kind == "transcript":
                        late = bool(ev.item_id and self._speech_item and ev.item_id != self._speech_item)
                        # Where a service names what it heard, these are all its words.
                        noise = ev.role == "user" and bool(ev.item_id) and not any(sign.isalnum() for sign in ev.text)
                        if noise and not late:
                            self._words_here.set()
                            if not self.request_words():
                                self._dealt_with()
                        if not ev.text:
                            continue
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
                                await self._handle_voice_command(voice_cmd, ev.text, late=late)
                                if self._closed or self.killswitch.tripped:
                                    return
                    elif ev.kind == "answered":
                        self._end_request(forget=False)
                        self._emit("realtime.answered")
                        self._dealt_with()
                    elif ev.kind == "barge_in":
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
                        await self._tool_q.put(ev)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = close_reason(exc)
                _log.debug("realtime event stream raised; attempting reconnect", exc_info=True)
            if self._closed or self.killswitch.tripped:
                return
            if not await self._attempt_reconnect(reason):
                return

    async def _hand_over(self, prompt: str, call_id: str) -> dict[str, Any] | None:
        """Give the user's request to the one who works. None: the call is answered when the work has ended."""
        if not prompt:
            return {"ok": False, "error": "prompt is required"}
        try:
            await asyncio.wait_for(self._words_here.wait(), timeout=WORDS_S)
        except TimeoutError:
            pass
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

    async def _quick_step(self, line: str) -> dict[str, Any]:
        """One step at once. ``ok`` says that its effect can be seen, not only that it was sent."""
        cmd = parse_line(line) if "\n" not in line else None
        if isinstance(cmd, Rejected):
            return {"ok": False, "error": cmd.reason}
        page_step = cmd.args["op"] if cmd is not None and cmd.verb == "page" else ""
        click = cmd is not None and cmd.verb == "click" and "ref" in cmd.args and (
            cmd.args["button"] == "left" and cmd.args["count"] == 1 and self.executor.elements is not None)
        if cmd is None or not (click or cmd.verb in ("open", "scroll") or page_step in _QUICK_PAGE_STEPS):
            return {"ok": False, "error": "quick_step takes one click #ID, open, scroll or page line; use background_agent"}
        if self._job_runs():
            return {"ok": False, "error": "the background agent is working; tell it with background_agent"}
        scrolls = "scroll" in (cmd.verb, page_step)
        before = await self._picture() if scrolls else None
        self._emit("command.executing", active=True, command=cmd.raw)
        try:
            res = await self.executor.execute(cmd, self.ring.newest())
        finally:
            self._emit("command.executing", active=False, command=cmd.raw)
        ok, error = res.ok, res.error
        if click:
            if ok:
                self._request_frame("click", force=True)
            self._emit("command.executed", command=cmd.raw, verb=cmd.verb, via=res.via, ok=ok,
                       error=error, cursor=res.cursor)
            return {"ok": ok, "status": "dispatched; verify on the next picture"} if ok else {"ok": False, "error": error}
        await asyncio.sleep(SETTLE_S)
        after = await self._picture()
        if ok and scrolls:
            if before is None or after is None:
                ok, error = False, "the screen cannot be seen, so nobody knows whether it scrolled"
            elif not await asyncio.to_thread(pictures_differ, before.jpeg, after.jpeg):
                ok, error = False, "nothing changed on the screen"
        if after is not None:
            await self._show_screen()
        self._emit("command.executed", command=cmd.raw, verb=cmd.verb, via=res.via, ok=ok, error=error,
                   cursor=res.cursor)
        out: dict[str, Any] = {"ok": ok}
        if error:
            out["error"] = error
        if "page" in res.observed:
            out["page"] = res.observed["page"][:_PAGE_CHARS]
        return out

    async def _handle_tool(self, name: str, args: dict[str, Any], *, call_id: str = "") -> dict[str, Any] | None:
        """Carry out a call and give its result; None where the result comes later (``finish_call``)."""
        frame = self.ring.newest()
        if name == "window_steps":
            if self._job_runs():
                return {"ok": False, "error": "steer the running job with background_agent"}
            connection = self._conn_gen

            def stopped() -> bool:
                return (self._closed or self.killswitch.tripped or self._halted or not self.paused.is_set()
                        or self._reconnecting or connection != self._conn_gen or self._job_runs())

            steps = args.get("steps")
            apps = [str(row.get("app", ""))[:50] for row in steps[:4] if isinstance(row, dict)] if isinstance(steps, list) else []
            command = " · ".join(apps) or name
            self._emit("command.executing", active=True, command=command)
            try:
                result = await self._windows.run(steps, stopped)
            finally:
                self._emit("command.executing", active=False, command=command)
            self._emit("command.executed", command=command, verb=name, via="ax", ok=result["ok"], error=result.get("error"))
            if not self._speaking():
                self._end_request(forget=False)
                self._dealt_with()
            return result
        if name in ("background_agent", "quick_step"):
            if self.executor.mode == "dry-run":
                return {"ok": False, "error": "Guide mode operates nothing", "mode": self.executor.mode}
            if name == "background_agent":
                return await self._hand_over(str(args.get("prompt") or "").strip(), call_id)
            result = await self._quick_step(str(args.get("line") or "").strip())
            if result["ok"]:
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
