"""Gemini Live realtime voice-and-vision backend for Live Control.

Implements the :class:`RealtimeBackend` protocol over Gemini Live's bidirectional
WebSocket session (``open_gemini_live_session``) with 16 kHz PCM16 audio input,
24 kHz PCM16 audio output, <= 1 fps JPEG frames, sliding-window context
compression, session resumption across ``GoAway`` and 100 s idle disconnects,
``BLOCKING`` vs ``NON_BLOCKING`` + ``SILENT`` tool responses, and server-VAD
barge-in translation.
"""
from __future__ import annotations

import array
import asyncio
import base64
from collections import deque
import contextlib
import json
import logging
import sys
import time
from typing import Any, Awaitable, Callable

from .frames import Frame
from .realtime import LiveEvent, call_event, close_reason

_log = logging.getLogger(__name__)

DEFAULT_MODEL_ID = "gemini-live-1"
DEFAULT_API_VERSION = "v1beta"
INPUT_SAMPLE_RATE = 16000
OUTPUT_SAMPLE_RATE = 24000
DEFAULT_MAX_FPS = 1.0
DEFAULT_CONNECT_TIMEOUT_S = 10.0
DEFAULT_IDLE_DISCONNECT_S = 100.0
RESUME_HANDLE_TTL_S = 7200.0  # Gemini Live resumption handles remain valid for 2 hours.

NON_BLOCKING_TOOLS = frozenset({"show", "remain_silent"})
# The end of a connection that says nothing about the service itself; another one is opened.
CONNECTION_LOST_CODES = frozenset({None, 1000, 1001, 1006, 1012})
_NON_GEMINI_PROVIDERS = frozenset({
    "openai",
    "openai-codex",
    "anthropic",
    "openrouter",
    "dashscope",
    "google-vertex",
})

SessionOpener = Callable[..., Awaitable[Any]]


def _live_error(message: str, *, code: str, status_code: int = 400) -> Exception:
    from .session import LiveControlError

    return LiveControlError(message, code=code, status_code=status_code)


def _strip_ref_prefix(model_ref: str) -> str:
    text = (model_ref or "").strip()
    if text.startswith("openprogram/"):
        text = text[len("openprogram/"):]
    return text.strip()


def is_gemini_realtime_model(model_ref: str) -> bool:
    """Return True when ``model_ref`` targets Google's Gemini Live API."""
    cleaned = _strip_ref_prefix(model_ref)
    if not cleaned:
        return False
    pid, slash, _rest = cleaned.partition("/")
    if slash:
        low_pid = pid.lower()
        if low_pid in ("google", "gemini"):
            return True
        if low_pid in _NON_GEMINI_PROVIDERS or low_pid.startswith("azure-"):
            return False
        try:
            from openprogram.models.gateway import media

            return (media._api(pid) or "").lower() == "google-generative-ai"
        except Exception:
            return False
    return cleaned.lower().startswith("gemini")


def parse_gemini_model_ref(model_ref: str) -> tuple[str, str]:
    """Normalize ``model_ref`` into ``(provider, model_id)`` for Gemini Live."""
    cleaned = _strip_ref_prefix(model_ref)
    if not cleaned:
        return "google", DEFAULT_MODEL_ID
    pid, slash, rest = cleaned.partition("/")
    if slash:
        provider = "google" if pid.lower() in ("google", "gemini") else pid
        model_id = rest.strip() or DEFAULT_MODEL_ID
        return provider, model_id
    return "google", cleaned


def _attr(obj: Any, *names: str) -> Any:
    """Read the first present non-None field from either an object or a dict."""
    if obj is None:
        return None
    if isinstance(obj, dict):
        for name in names:
            val = obj.get(name)
            if val is not None:
                return val
        return None
    for name in names:
        val = getattr(obj, name, None)
        if val is not None:
            return val
    return None


def _resample_pcm16_mono(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Linearly resample signed 16-bit little-endian mono PCM between sample rates."""
    if not pcm or src_rate <= 0 or dst_rate <= 0 or src_rate == dst_rate:
        return pcm
    n_bytes = len(pcm) - (len(pcm) % 2)
    if n_bytes <= 0:
        return b""
    samples = array.array("h")
    samples.frombytes(pcm[:n_bytes])
    if sys.byteorder != "little":
        samples.byteswap()
    src_len = len(samples)
    if src_len == 0:
        return b""
    dst_len = max(1, round(src_len * dst_rate / src_rate))
    if dst_len == src_len:
        return pcm[:n_bytes]
    out = array.array("h")
    step = src_len / dst_len
    last_idx = src_len - 1
    for i in range(dst_len):
        pos = i * step
        lo = int(pos)
        if lo >= last_idx:
            val = samples[last_idx]
        else:
            frac = pos - lo
            val = round(samples[lo] * (1.0 - frac) + samples[lo + 1] * frac)
        if val > 32767:
            val = 32767
        elif val < -32768:
            val = -32768
        out.append(val)
    if sys.byteorder != "little":
        out.byteswap()
    return out.tobytes()


def _build_gemini_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert OpenAI-style Live Control tool specs to Gemini Live function declarations."""
    declarations: list[dict[str, Any]] = []
    for tool in tools or ():
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        behavior = "NON_BLOCKING" if name in NON_BLOCKING_TOOLS else "BLOCKING"
        decl: dict[str, Any] = {
            "name": name,
            "description": str(tool.get("description") or ""),
            "behavior": behavior,
        }
        params = tool.get("parameters")
        if isinstance(params, dict):
            decl["parameters"] = params
        declarations.append(decl)
    if not declarations:
        return []
    return [{"function_declarations": declarations}]


class GeminiLiveBackend:
    """Realtime voice-and-vision backend backed by Google Gemini Live (``BidiGenerateContent``)."""

    max_fps: float = DEFAULT_MAX_FPS
    input_sample_rate: int = INPUT_SAMPLE_RATE
    output_sample_rate: int = OUTPUT_SAMPLE_RATE
    # The model waits for the answer to a call and says nothing before. So work that takes long is answered at once,
    # and its result comes as a message.
    holds_calls: bool = False

    def __init__(
        self,
        model_ref: str = f"google/{DEFAULT_MODEL_ID}",
        *,
        api_version: str = DEFAULT_API_VERSION,
        voice: str = "",
        api_key: str | None = None,
        connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
        idle_disconnect_s: float = DEFAULT_IDLE_DISCONNECT_S,
        key_owner: Any = None,
        mode_provider: Callable[[], str] | None = None,
        session_opener: SessionOpener | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.model_ref = model_ref or f"google/{DEFAULT_MODEL_ID}"
        self.api_version = api_version or DEFAULT_API_VERSION
        self.voice = (voice or "").strip()
        self._explicit_api_key = api_key
        self._connect_timeout_s = max(0.01, float(connect_timeout_s))
        self.idle_disconnect_s = max(0.0, float(idle_disconnect_s))
        self._key_owner = key_owner
        self._mode_provider = mode_provider
        self._session_opener = session_opener
        self._clock = clock or time.monotonic

        self._provider = "google"
        self._model_id = DEFAULT_MODEL_ID
        self._resolved_api_key: str | None = None
        self._system_prompt = ""
        self._tools: list[dict[str, Any]] = []

        self._cm: Any = None
        self._session: Any = None
        self._closed = False
        self._paused = False
        self._paused_at: float | None = None
        self._idle_disconnected = False
        self._go_away_pending = False
        self._answering = False
        # A message of ours cut off what the model was saying.
        self._cut_by_text = False
        self._last_activity_t = self._clock()

        self.resume_handle: str | None = None
        self._resume_handle_at: float = 0.0

        self._call_names: dict[str, str] = {}
        self._in_flight_tools: set[str] = set()
        self._received_calls: deque[str] = deque(maxlen=256)
        self._cancelled_tool_ids: set[str] = set()
        self._pending_go_away_notes: list[str] = []

        self._reconnect_lock = asyncio.Lock()
        self._reconnected_event = asyncio.Event()
        self._idle_task: asyncio.Task[None] | None = None

    @property
    def idle_disconnected(self) -> bool:
        return self._idle_disconnected

    @property
    def _active_response(self) -> bool:
        """A message sent while the model speaks would cut it off."""
        return self._answering

    @property
    def cancelled_tool_ids(self) -> frozenset[str]:
        return frozenset(self._cancelled_tool_ids)

    def is_tool_cancelled(self, call_id: str) -> bool:
        return bool(call_id) and call_id in self._cancelled_tool_ids

    def discard_cancelled_tool(self, call_id: str) -> None:
        """Drop bookkeeping for a queued tool call skipped before execution."""
        if not call_id:
            return
        self._in_flight_tools.discard(call_id)
        self._call_names.pop(call_id, None)
        self._cancelled_tool_ids.discard(call_id)

    def _valid_resume_handle(self) -> str | None:
        if not self.resume_handle:
            return None
        if (self._clock() - self._resume_handle_at) >= RESUME_HANDLE_TTL_S:
            return None
        return self.resume_handle

    def _build_connect_config(self) -> dict[str, Any]:
        handle = self._valid_resume_handle()
        # Never pass transparent=True — rejected by Gemini Live.
        resumption: dict[str, Any] = {"handle": handle} if handle else {}
        cfg: dict[str, Any] = {
            "response_modalities": ["AUDIO"],
            "thinking_config": {"thinking_level": "minimal"},
            "context_window_compression": {"sliding_window": {}},
            "session_resumption": resumption,
            "input_audio_transcription": {},
            "output_audio_transcription": {},
        }
        if self._system_prompt:
            cfg["system_instruction"] = {"parts": [{"text": self._system_prompt}]}
        gemini_tools = _build_gemini_tools(self._tools)
        if gemini_tools:
            cfg["tools"] = gemini_tools
        if self.voice:
            cfg["speech_config"] = {
                "voice_config": {
                    "prebuilt_voice_config": {"voice_name": self.voice},
                }
            }
        return cfg

    async def _close_current_session(self) -> None:
        cm = self._cm
        session = self._session
        self._cm = None
        self._session = None
        if cm is not None and hasattr(cm, "__aexit__"):
            try:
                await cm.__aexit__(None, None, None)
            except Exception:
                _log.debug("gemini live context exit failed", exc_info=True)
        elif session is not None and hasattr(session, "close"):
            try:
                await session.close()
            except Exception:
                _log.debug("gemini live session close failed", exc_info=True)

    async def _open_session(self) -> Any:
        opener = self._session_opener
        if opener is None:
            from openprogram.models.providers.adapters.google.google import open_gemini_live_session

            opener = open_gemini_live_session

        config = self._build_connect_config()
        try:
            cm = await opener(
                self._model_id,
                api_key=self._resolved_api_key,
                config=config,
                api_version=self.api_version,
            )
            if hasattr(cm, "__aenter__"):
                session = await asyncio.wait_for(cm.__aenter__(), timeout=self._connect_timeout_s)
            else:
                session = cm
        except TimeoutError as exc:
            raise _live_error(
                f"Timed out connecting to Gemini Live ({self._model_id}) after {self._connect_timeout_s:.1f}s.",
                code="realtime_connect_timeout",
                status_code=504,
            ) from exc
        except Exception as exc:
            if type(exc).__name__ == "LiveControlError":
                raise
            raise _live_error(
                f"Gemini Live connection failed: {exc}",
                code="realtime_connect_failed",
                status_code=502,
            ) from exc

        self._cm = cm
        self._session = session
        self._answering = self._cut_by_text = False
        self._last_activity_t = self._clock()
        return session

    async def _reconnect(self, *, reason: str, only_if_idle_disconnected: bool = False) -> None:
        pending_notes: list[str] = []
        async with self._reconnect_lock:
            if self._closed:
                return
            if only_if_idle_disconnected and (not self._idle_disconnected or self._session is not None):
                return
            _log.info("Gemini Live reconnecting (reason=%s, has_handle=%s)", reason, bool(self._valid_resume_handle()))
            await self._close_current_session()
            self._go_away_pending = False
            await self._open_session()
            self._idle_disconnected = False
            self._paused = False
            self._paused_at = None
            pending_notes = list(self._pending_go_away_notes)
            self._pending_go_away_notes.clear()
            self._reconnected_event.set()
        for note in pending_notes:
            try:
                # The answer that the result would have brought was lost with the connection.
                await self.send_text(note, respond=True)
            except Exception:
                _log.debug("failed to deliver GoAway outcome note after reconnect", exc_info=True)
                self._pending_go_away_notes.append(note)
                break

    async def _disconnect_for_idle(self) -> None:
        async with self._reconnect_lock:
            if self._closed or self._idle_disconnected or self._in_flight_tools:
                return
            _log.info("Gemini Live idle timeout reached; disconnecting while preserving resumption handle")
            self._idle_disconnected = True
            self._reconnected_event.clear()
            await self._close_current_session()

    async def check_idle(self) -> bool:
        """Disconnect upstream while keeping ``resume_handle`` if idle/paused >= ``idle_disconnect_s``."""
        if self._closed or self._session is None or self._idle_disconnected or self.idle_disconnect_s <= 0:
            return False
        ref_t = self._paused_at if (self._paused and self._paused_at is not None) else self._last_activity_t
        if (self._clock() - ref_t) >= self.idle_disconnect_s and not self._in_flight_tools:
            await self._disconnect_for_idle()
            return True
        return False

    async def _idle_watchdog(self) -> None:
        if self.idle_disconnect_s <= 0:
            return
        while not self._closed:
            if self._session is None or self._idle_disconnected:
                await self._reconnected_event.wait()
                continue
            ref_t = self._paused_at if (self._paused and self._paused_at is not None) else self._last_activity_t
            remaining = self.idle_disconnect_s - (self._clock() - ref_t)
            if remaining <= 0:
                if not await self.check_idle():
                    await asyncio.sleep(min(0.05, self.idle_disconnect_s))
            else:
                await asyncio.sleep(min(remaining, 1.0))

    async def connect(self, system_prompt: str, tools: list[dict[str, Any]]) -> None:
        from openprogram.models.gateway import key_scope, media
        from openprogram.models.gateway.conversion import GatewayError

        self._closed = False
        self._paused = False
        self._paused_at = None
        self._idle_disconnected = False
        self._go_away_pending = False
        self._call_names.clear()
        self._in_flight_tools.clear()
        self._cancelled_tool_ids.clear()
        self._pending_go_away_notes.clear()
        self._reconnected_event.clear()

        provider, model_id = parse_gemini_model_ref(self.model_ref)
        self._provider = provider
        self._model_id = model_id
        self._system_prompt = system_prompt
        self._tools = list(tools or ())

        allowed = await asyncio.to_thread(key_scope.key_allows, self._key_owner, f"{provider}/{model_id}")
        if allowed == getattr(key_scope, "DISABLED", "disabled"):
            raise _live_error(
                f"{provider}/{model_id} is disabled in OpenProgram",
                code="model_disabled",
                status_code=403,
            )

        if self._explicit_api_key is not None:
            self._resolved_api_key = self._explicit_api_key
        else:
            try:
                self._resolved_api_key = await asyncio.to_thread(media._key, provider)
            except GatewayError as exc:
                raise _live_error(
                    f"Gemini Live requires a Google API key ({exc}).",
                    code="realtime_api_key_required",
                    status_code=400,
                ) from exc

        await self._open_session()
        self._reconnected_event.set()
        if self.idle_disconnect_s > 0:
            self._idle_task = asyncio.create_task(self._idle_watchdog())

    async def pause(self) -> None:
        """Mark audio paused, flush buffered audio, and let the 100 s idle timer disconnect."""
        if self._closed:
            return
        self._paused = True
        self._paused_at = self._clock()
        session = self._session
        if session is not None:
            try:
                await session.send_realtime_input(audio_stream_end=True)
            except Exception:
                _log.debug("gemini live audio_stream_end flush failed", exc_info=True)

    async def resume(self) -> None:
        """Resume audio streaming, reconnecting with the saved handle if idle-disconnected."""
        if self._closed:
            return
        self._paused = False
        self._paused_at = None
        self._last_activity_t = self._clock()
        if self._idle_disconnected and self._session is None:
            await self._reconnect(reason="resume", only_if_idle_disconnected=True)

    async def cancel_response(self) -> None:
        """Server VAD handles interruption natively on Gemini Live."""
        return None

    async def send_audio(self, pcm: bytes, sample_rate: int = INPUT_SAMPLE_RATE) -> None:
        if self._closed or not pcm:
            return
        self._paused = False
        self._paused_at = None
        self._last_activity_t = self._clock()
        if self._idle_disconnected and self._session is None:
            await self._reconnect(reason="speech_after_idle", only_if_idle_disconnected=True)
        session = self._session
        if session is None:
            return
        pcm_16k = (
            _resample_pcm16_mono(pcm, sample_rate, self.input_sample_rate)
            if sample_rate != self.input_sample_rate
            else pcm
        )
        if not pcm_16k:
            return
        await session.send_realtime_input(
            audio={"data": pcm_16k, "mime_type": f"audio/pcm;rate={self.input_sample_rate}"}
        )

    async def send_frame(self, frame: Frame, *, note: str = "") -> None:
        if self._closed or self._idle_disconnected or self._session is None or not frame.jpeg:
            return
        # Label a separate window as realtime input, without starting a text turn.
        if frame.meta.get("background_window") and note:
            await self._session.send_realtime_input(text=note)
        await self._session.send_realtime_input(video={"data": frame.jpeg, "mime_type": "image/jpeg"})

    async def send_text(self, text: str, *, respond: bool = False) -> None:
        if self._closed or not text:
            return
        if self._idle_disconnected and self._session is None:
            await self._reconnect(reason="text_after_idle", only_if_idle_disconnected=True)
        session = self._session
        if session is None:
            raise RuntimeError("Gemini Live session is not connected")
        self._last_activity_t = self._clock()
        self._cut_by_text = self._cut_by_text or self._answering
        if hasattr(session, "send_client_content"):
            await session.send_client_content(
                turns=[{"role": "user", "parts": [{"text": text}]}],
                turn_complete=bool(respond),
            )
        else:
            await session.send_realtime_input(text=text)

    async def send_tool_result(
        self,
        call_id: str,
        output: dict[str, Any],
        *,
        respond: bool = True,
    ) -> None:
        del respond  # Gemini Live schedules non-blocking responses via FunctionResponse.scheduling.
        self._in_flight_tools.discard(call_id)
        tool_name = self._call_names.pop(call_id, "")
        was_cancelled = call_id in self._cancelled_tool_ids
        self._cancelled_tool_ids.discard(call_id)
        self._last_activity_t = self._clock()

        payload = dict(output) if isinstance(output, dict) else {"result": output}
        if "mode" not in payload and self._mode_provider is not None:
            mode_val = self._mode_provider()
            if mode_val:
                payload["mode"] = mode_val

        delivered = False
        if not was_cancelled and self._session is not None and not self._closed:
            fn_response: dict[str, Any] = {
                "id": call_id,
                "name": tool_name or "tool",
                "response": payload,
            }
            if tool_name in NON_BLOCKING_TOOLS:
                # A drawing that failed has to be told or tried again.
                fn_response["scheduling"] = "SILENT" if payload.get("ok", True) else "WHEN_IDLE"
            try:
                await self._session.send_tool_response(function_responses=[fn_response])
                delivered = True
            except Exception:
                if not self._go_away_pending:
                    raise
                _log.debug("gemini live tool response on closing GoAway session ignored", exc_info=True)

        if self._go_away_pending and not was_cancelled and not delivered and not self._closed:
            detail = json.dumps(payload, ensure_ascii=False)
            self._pending_go_away_notes.append(
                f"Previous connection closed on GoAway while running tool {tool_name or 'tool'} "
                f"(call_id={call_id}). Do not repeat already executed actions; "
                f"inspect the current screen before deciding. Outcome: {detail}"
            )

        if self._go_away_pending and not self._in_flight_tools and not self._closed:
            await self._reconnect(reason="go_away")

    def _handle_resumption_update(self, update: Any) -> None:
        new_handle = _attr(update, "new_handle", "newHandle")
        resumable = _attr(update, "resumable")
        if isinstance(new_handle, str) and new_handle and resumable is not False:
            self.resume_handle = new_handle
            self._resume_handle_at = self._clock()

    def _parse_server_events(self, msg: Any) -> tuple[list[LiveEvent], bool, bool]:
        """Parse one LiveServerMessage into ``(events, saw_turn_complete, saw_go_away)``."""
        out: list[LiveEvent] = []
        saw_turn_complete = False
        saw_go_away = False

        resumption_update = _attr(msg, "session_resumption_update", "sessionResumptionUpdate")
        if resumption_update is not None:
            self._handle_resumption_update(resumption_update)

        cancellation = _attr(msg, "tool_call_cancellation", "toolCallCancellation")
        if cancellation is not None:
            ids = _attr(cancellation, "ids") or ()
            for cid in ids:
                if cid:
                    self._cancelled_tool_ids.add(str(cid))

        tool_call = _attr(msg, "tool_call", "toolCall")
        if tool_call is not None:
            for fc in _attr(tool_call, "function_calls", "functionCalls") or ():
                call_id = str(_attr(fc, "id") or "")
                name = str(_attr(fc, "name") or "")
                if call_id:
                    if call_id in self._cancelled_tool_ids or call_id in self._received_calls:
                        continue
                    self._received_calls.append(call_id)
                    self._call_names[call_id] = name
                    self._in_flight_tools.add(call_id)
                out.append(call_event(call_id, name, _attr(fc, "args"), item_id=call_id))

        sc = _attr(msg, "server_content", "serverContent")
        if sc is not None:
            if bool(_attr(sc, "interrupted")):
                if self._cut_by_text:
                    self._answering = False
                else:
                    out.append(LiveEvent(kind="barge_in", role="user"))

            in_tr = _attr(sc, "input_transcription", "inputTranscription")
            if in_tr is not None:
                text = str(_attr(in_tr, "text") or "")
                if text:
                    out.append(LiveEvent(kind="transcript", text=text, role="user"))

            out_tr = _attr(sc, "output_transcription", "outputTranscription")
            if out_tr is not None:
                text = str(_attr(out_tr, "text") or "")
                if text:
                    out.append(LiveEvent(kind="transcript", text=text, role="assistant"))

            model_turn = _attr(sc, "model_turn", "modelTurn")
            if model_turn is not None:
                for idx, part in enumerate(_attr(model_turn, "parts") or ()):
                    inline = _attr(part, "inline_data", "inlineData")
                    if inline is None:
                        continue
                    data = _attr(inline, "data")
                    mime = str(_attr(inline, "mime_type", "mimeType") or "")
                    if not data:
                        continue
                    if mime and not mime.lower().startswith("audio/"):
                        continue
                    if isinstance(data, str):
                        pcm_bytes = base64.b64decode(data)
                    elif isinstance(data, (bytes, bytearray, memoryview)):
                        pcm_bytes = bytes(data)
                    else:
                        continue
                    if pcm_bytes:
                        out.append(
                            LiveEvent(
                                kind="audio",
                                audio_pcm=pcm_bytes,
                                role="assistant",
                                content_index=idx,
                            )
                        )

            if bool(_attr(sc, "turn_complete", "turnComplete")):
                saw_turn_complete = True
            if saw_turn_complete or bool(_attr(sc, "interrupted")):
                self._cut_by_text = False

        go_away = _attr(msg, "go_away", "goAway")
        if go_away is not None:
            saw_go_away = True
            self._go_away_pending = True
            _log.info("Gemini Live GoAway received (time_left=%s)", _attr(go_away, "time_left", "timeLeft"))

        return out, saw_turn_complete, saw_go_away

    async def events(self):
        if self._session is None and not self._idle_disconnected:
            return
        while not self._closed:
            if self._idle_disconnected or (self._session is None and self._go_away_pending):
                await self._reconnected_event.wait()
                if self._closed:
                    return
                continue
            active_session = self._session
            if active_session is None:
                yield LiveEvent("closed")
                return

            saw_turn_complete = False
            try:
                async for msg in active_session.receive():
                    if self._closed:
                        return
                    if self._session is not active_session:
                        break
                    parsed, turn_done, saw_go_away = self._parse_server_events(msg)
                    if turn_done:
                        saw_turn_complete = True
                    for ev in parsed:
                        if ev.kind == "tool_call" and ev.call_id and ev.call_id in self._cancelled_tool_ids:
                            self._in_flight_tools.discard(ev.call_id)
                            self._call_names.pop(ev.call_id, None)
                            continue
                        yield ev
                    if turn_done:
                        yield LiveEvent("answered")
                    if turn_done or any(ev.kind == "barge_in" for ev in parsed):
                        self._answering = False
                    elif any(ev.role == "assistant" and ev.kind != "tool_call" for ev in parsed):
                        self._answering = True
                    # An answer being given is heard to its end first: the notice comes some time before the end.
                    if ((saw_go_away or self._go_away_pending and turn_done) and not self._answering
                            and not self._in_flight_tools and not self._closed):
                        await self._reconnect(reason="go_away")
                        break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if self._closed:
                    return
                if self._idle_disconnected or self._session is not active_session:
                    continue
                if self._go_away_pending and self._in_flight_tools:
                    self._session = None
                    self._reconnected_event.clear()
                    continue
                code = getattr(exc, "code", None)
                if code not in CONNECTION_LOST_CODES:
                    yield LiveEvent(kind="error", text=str(exc), code=str(code))
                yield LiveEvent("closed", text=close_reason(exc))
                return

            if self._closed:
                return
            if self._idle_disconnected or self._session is not active_session:
                continue
            if self._go_away_pending and self._in_flight_tools:
                self._session = None
                self._reconnected_event.clear()
                continue
            if saw_turn_complete:
                continue
            yield LiveEvent("closed")
            return

    async def close(self) -> None:
        self._closed = True
        self._paused = False
        self._paused_at = None
        self._idle_disconnected = False
        self._go_away_pending = False
        self._in_flight_tools.clear()
        self._call_names.clear()
        self._cancelled_tool_ids.clear()
        self._pending_go_away_notes.clear()
        self._reconnected_event.set()
        idle_task = self._idle_task
        self._idle_task = None
        if idle_task is not None and not idle_task.done():
            idle_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await idle_task
        await self._close_current_session()
