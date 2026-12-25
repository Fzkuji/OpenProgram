"""Live Control session lifecycle, confirmation queue, overlays, and SSE events."""
from __future__ import annotations

import asyncio
import atexit
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
import itertools
import logging
import threading
import time
from typing import Any, Literal
import uuid

_log = logging.getLogger(__name__)

from . import host
from .commands import Command
from .decider import Decider, is_for_me as is_for_me_question, resolve_decider
from .elements import ElementTracker
from .executor import InputMode
from .frames import Frame, FrameRing
from .killswitch import KillSwitch, PhysicalInputMonitor, SYNTHETIC_EVENT_TAGS
from .macos_capture import ScreenStream
from .planner import LivePlanner, PlanResult, PlannerConfig
from .programs import Program, ProgramApprovals
from .gemini_live import GeminiLiveBackend, is_gemini_realtime_model
from .realtime import GatewayRealtimeBackend, RealtimeBackend, RealtimeLiveSession
from .safety import SafetyGate, Verdict
from .voice_commands import match_voice_command

TOPIC = "live_control"
SessionState = Literal["idle", "connecting", "listening", "thinking", "working", "confirming", "paused", "stopped", "error"]
TransportMode = Literal["cascaded", "realtime"]
DEFAULT_CONFIRM_TIMEOUT_S = 15.0
# The question about a program is read and thought about; a single step's confirmation is expected.
PROGRAM_CONFIRM_TIMEOUT_S = 60.0
# How long a session goes on without the window that shows it. A page that reloads is back within a few seconds.
UNWATCHED_SECONDS = 20.0
# The hand that has just pressed Allow, Resume or Send is still on the mouse: its last movement takes nothing over.
HAND_LEAVES_SECONDS = 1.0
ANNOTATION_TTL_S = 8.0
MAX_RETAINED_STOPPED_SESSIONS = 5


_NO_INPUT_MONITOR = ("OpenProgram cannot hear the mouse and the keyboard on this computer, so it could not give way "
                     "when you take over. Restart OpenProgram, or continue without the real pointer.")


class LiveControlError(RuntimeError):
    """Error surfaced to routes/UI with a stable code and optional macOS permission capability."""

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        capability: str | None = None,
        status_code: int = 409,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.capability = capability
        self.code = code or capability or "live_control_error"
        self.status_code = status_code


@dataclass(slots=True)
class _ConfirmationDecision:
    """The session lock protects the decision. Only its owner loop touches the event."""

    owner: asyncio.Task[Any]
    expires_at: float
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    checking: bool = False
    approved: bool = False

    def active(self) -> bool:
        loop = self.owner.get_loop()
        return (
            loop.is_running() and not self.owner.done() and not self.owner.cancelling()
            and loop.time() < self.expires_at
        )

    def finish(self, approved: bool) -> bool:
        self.approved = approved
        try:
            self.owner.get_loop().call_soon_threadsafe(self.ready.set)
        except RuntimeError:
            self.approved = False
            return False
        return True


class LiveControlSession:
    """Owns one active voice-and-screen Live Control loop."""

    def __init__(
        self,
        *,
        mode: InputMode = "background",
        transport: TransportMode = "cascaded",
        target_app: str | None = None,
        display_id: int | None = None,
        planner_model: str = "",
        decider_model: str = "local",
        drive_consent: bool = False,
        realtime_model: str | None = None,
        ambient_filter: bool = False,
        conversation: str = "",
        confirm_timeout_s: float = DEFAULT_CONFIRM_TIMEOUT_S,
        capture_fn=None,
        stream_fn=None,
        decider: Decider | None = None,
        realtime_backend: RealtimeBackend | None = None,
        elements: ElementTracker | None = None,
        start_capture: bool = True,
        start_input_tap: bool = True,
    ) -> None:
        if mode == "drive" and not drive_consent:
            raise LiveControlError(
                "Drive mode requires explicit opt-in consent.",
                code="drive_consent_required",
                status_code=400,
            )
        if transport not in ("cascaded", "realtime"):
            raise LiveControlError(
                f"Unsupported transport {transport!r}.",
                code="invalid_transport",
                status_code=400,
            )
        self.id = "lc_" + uuid.uuid4().hex[:16]
        self.created_at = time.time()
        self.state: SessionState = "idle"
        self.mode: InputMode = mode
        self.target_app = target_app.strip() if isinstance(target_app, str) and target_app.strip() else None
        self.display_id = display_id
        self.planner_model = planner_model.strip()
        self.decider_model = (decider_model or "local").strip()
        self.drive_consent = drive_consent
        self.realtime_model = realtime_model.strip() if isinstance(realtime_model, str) and realtime_model.strip() else None
        self.transport: TransportMode = (
            "realtime" if (transport == "realtime" or realtime_backend is not None or self.realtime_model) else "cascaded"
        )
        self.ambient_filter = bool(ambient_filter)
        self.confirm_timeout_s = max(1.0, confirm_timeout_s)

        self.ring = FrameRing(maxlen=8)
        self.killswitch = KillSwitch()
        self.killswitch.on_trip(self._on_killswitch)
        self.decider = decider or resolve_decider(self.decider_model)

        self._lock = threading.RLock()
        self._utterance_lock = asyncio.Lock()
        self._stop_lock = asyncio.Lock()
        self._cue_seq = itertools.count(1)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._annotation_timer: asyncio.TimerHandle | None = None
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()
        self._pending_confirms: dict[str, dict[str, Any]] = {}
        self._confirmation_epoch = 0
        self._steps: deque[dict[str, Any]] = deque(maxlen=40)
        self._annotations: list[dict[str, Any]] = []
        self._spoken: str = ""
        self._error: str | None = None
        self._task: asyncio.Task[PlanResult] | None = None
        self._realtime: RealtimeLiveSession | None = None
        self._overlay_active = False
        self._teardown_done = True
        self._stop_in_progress = False
        self._stopped_emitted = False
        self._executing_cmd = False
        self._pending_mode_switch: tuple[InputMode, bool | None] | None = None
        self._needs_drive: dict[str, Any] | None = None
        self._notice: dict[str, Any] | None = None
        self._control: dict[str, Any] | None = None
        self._unwatched_timer: asyncio.TimerHandle | None = None
        # Cleared while no window shows the session; the next step waits for one.
        self._watched = asyncio.Event()
        self._watched.set()
        # On Windows a border marks the display for as long as the session is on.
        self._border = host.windows()
        self._first_frame: list[float] | None = None
        self._takeover_from = 0.0
        self._ending: asyncio.Task[None] | None = None

        self.elements = elements if elements is not None else ElementTracker(target_app=self.target_app)
        self.executor = host.executor(
            mode=mode,
            target_app=self.target_app,
            drive_consent=drive_consent,
            on_cue=self._on_cue,
            on_annotation=self._on_annotation,
            should_stop=lambda: self.killswitch.tripped or self.state in ("paused", "stopped"),
            elements=self.elements,
        )
        self.programs = ProgramApprovals(conversation)
        self.executor.programs = self.programs
        self.executor.ask_program = self._ask_program
        self.executor.on_notice = self._on_notice
        self.executor.watched = self._watched.wait
        self.gate = SafetyGate(
            self.decider,
            confirm=self._request_confirmation,
            live=(mode != "dry-run"),
        )
        self.gate.elements = self.elements
        self.executor.on_holds_ended = self.gate.held.clear
        self.planner = LivePlanner(
            model_ref=self.planner_model,
            ring=self.ring,
            executor=self.executor,
            gate=self.gate,
            decider=self.decider,
            killswitch=self.killswitch,
            config=PlannerConfig(),
            stream_fn=stream_fn,
            on_event=self._on_planner_event,
            elements=self.elements,
            overlay_context_fn=self._format_overlay_context,
            live_session_id=self.id,
        )
        self.capture = (
            ScreenStream(
                self.ring,
                display_id=self.display_id,
                target_app=self.target_app,
                capture_fn=capture_fn,
                on_frame=self._on_captured_frame,
                should_capture=self._should_background_capture,
            )
            if (start_capture or capture_fn is not None)
            else None
        )
        self.input_monitor = PhysicalInputMonitor(
            self.killswitch,
            on_takeover=self._on_takeover,
            # Not while a question is open: nothing is sent then, and the mouse is needed to answer it.
            watch_takeover=lambda: (self.mode == "drive" and self.state in ("thinking", "working")
                                    and time.monotonic() >= self._takeover_from),
            is_synthetic=lambda tag: tag in SYNTHETIC_EVENT_TAGS,
        )
        self.executor.quiet_seconds = self.input_monitor.quiet_seconds
        self._start_input_tap = start_input_tap
        self._realtime_backend = realtime_backend

    # ------------------------------------------------------------------ overlay & signals

    def _signal(self, event_type: str, **data: Any) -> None:
        payload = {"type": event_type, "session_id": self.id, "ts": time.time(), "data": data}
        with self._lock:
            subs = list(self._subscribers)
        for loop, q in subs:
            if not loop.is_closed():
                def _enqueue(queue: asyncio.Queue[dict[str, Any]] = q, item: dict[str, Any] = payload) -> None:
                    try:
                        queue.put_nowait(item)
                    except asyncio.QueueFull:
                        pass

                loop.call_soon_threadsafe(_enqueue)
        if event_type != "audio":
            try:
                from openprogram.host._platform import changes
                changes.signal(TOPIC, self.id)
            except Exception:
                _log.debug("changes.signal failed", exc_info=True)

    def _cancel_annotation_timer(self) -> None:
        with self._lock:
            timer = self._annotation_timer
            self._annotation_timer = None
        if timer is not None:
            timer.cancel()

    def _schedule_annotation_expiry(self) -> None:
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        now = time.time()
        with self._lock:
            ephemeral = [a for a in self._annotations if not a.get("persistent")]
            if not ephemeral:
                return
            earliest = min(float(a.get("at", now)) for a in ephemeral)
        delay = max(0.05, (earliest + ANNOTATION_TTL_S) - now + 0.02)

        def _arm() -> None:
            if loop.is_closed() or self.state == "stopped":
                return
            with self._lock:
                if self._annotation_timer is not None:
                    self._annotation_timer.cancel()
                self._annotation_timer = loop.call_later(delay, self._on_annotation_expired)

        loop.call_soon_threadsafe(_arm)

    def _on_annotation_expired(self) -> None:
        with self._lock:
            self._annotation_timer = None
        remaining = self._prune_annotations()
        self._broadcast_overlay()
        if any(not a.get("persistent") for a in remaining):
            self._schedule_annotation_expiry()

    def _prune_annotations(self) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._annotations = [
                a for a in self._annotations
                if a.get("persistent") or (now - float(a.get("at", 0))) < ANNOTATION_TTL_S
            ]
            return list(self._annotations)

    def _display_frame(self) -> list[float] | None:
        """The display in use before the first picture of it."""
        if not self._border:
            return None
        found = host.display_frame(self.display_id, self.target_app)
        return [float(part) for part in found] if found is not None else None

    def _broadcast_overlay(self, *, active: bool | None = None) -> None:
        anns = self._prune_annotations()
        is_active = self._overlay_active if active is None else active
        is_active = is_active or self._border and self.state != "stopped"
        first_frame = self._first_frame
        if not is_active and not anns:
            frame = None
        elif self.ring.newest() is None and first_frame is not None:
            frame = first_frame
        else:
            newest = self.ring.newest()
            if newest is not None and newest.logical_size is not None:
                lw, lh = newest.logical_size
                w, h = int(round(lw)), int(round(lh))
            elif newest is not None:
                scale = newest.scale if newest.scale > 0 else 1.0
                w = int(round(newest.width / scale))
                h = int(round(newest.height / scale))
            else:
                w, h = 1280, 800
            ox, oy = newest.origin if newest else (0.0, 0.0)
            frame = [ox, oy, float(w), float(h)]
        control_data = {
            "session_id": self.id,
            "window_id": 0,
            "active": bool(is_active or anns),
            "app_name": self.target_app or "Live Control",
            "frame": frame,
            "buttons": None,
            "occluders": [],
            "glow": self.mode == "drive",
            **({"border": True} if self._border else {}),
            "annotations": anns,
            "companionState": self.state,
            "at": time.time(),
        }
        self._control = control_data if control_data["active"] else None
        try:
            from openprogram.host import runtime_facts
            runtime_facts.broadcast({"type": "native.control", "data": control_data})
        except Exception:
            _log.debug("native.control broadcast failed", exc_info=True)
        self._signal("overlay.control", control=control_data)

    def _on_cue(self, app_name: str, point: tuple[float, float], action: str) -> None:
        self._overlay_active = True
        # Emit native.control (active=True) BEFORE native.action / overlay.cue so
        # agent-control.js clears endedSessions and establishes entry.frame prior
        # to receiving the first cursor cue (especially in realtime transport).
        self._broadcast_overlay(active=True)
        seq = next(self._cue_seq)
        now = time.time()
        cue_data = {
            "session_id": self.id,
            "x": float(point[0]),
            "y": float(point[1]),
            "sequence": seq,
            "at": now,
            "action": action,
            "app_name": app_name,
        }
        try:
            from openprogram.host.resources.native_window import record_action_point
            record_action_point(cue_data, session_id=self.id)
        except Exception:
            _log.debug("record_action_point failed", exc_info=True)
        self._signal("overlay.cue", cue=cue_data)

    def _should_background_capture(self) -> bool:
        """Avoid burning ~600ms ScreenCaptureKit + AX/OCR passes while idle/paused.

        Captures one initial warm frame on start, continuously while actively
        executing or streaming realtime video, and sleeps quietly while idle in
        cascaded mode (waking immediately via ``mark_active()`` on utterance).
        """
        if self.state in ("stopped", "paused"):
            return False
        if self.ring.seq == 0:
            return True
        if self.transport == "realtime":
            return True
        return self.state in ("thinking", "working", "confirming")

    def _on_captured_frame(self, frame: Frame) -> None:
        if self.state == "stopped":
            return
        self.elements.request_refresh(frame)
        shown = (self._control or {}).get("frame")
        if self._border and (shown is None or tuple(shown[:2]) != tuple(frame.origin)):
            # The first picture, or the work moved to another display: the border goes with it.
            self._broadcast_overlay()

    def _format_overlay_context(self, frame: Frame) -> str | None:
        items = self._prune_annotations()
        if not items:
            return None
        ox, oy = frame.origin
        scale = frame.scale if frame.scale > 0 else 1.0
        parts: list[str] = []
        for item in items[-16:]:
            oid = str(item.get("id") or "")
            kind = str(item.get("kind") or "pin")
            fx = int(round((float(item.get("x", 0)) - ox) * scale))
            fy = int(round((float(item.get("y", 0)) - oy) * scale))
            desc = f'id="{oid}" kind={kind} x={fx} y={fy}'
            w = float(item.get("width", 0))
            h = float(item.get("height", 0))
            if w > 0 or h > 0:
                desc += f" w={int(round(w * scale))} h={int(round(h * scale))}"
            if "fontSize" in item and item["fontSize"]:
                desc += f" size={int(item['fontSize'])}"
            if item.get("color"):
                desc += f" color={item['color']}"
            if item.get("text"):
                desc += f' text={str(item["text"])[:80]!r}'
            elif item.get("label"):
                desc += f' label={str(item["label"])[:80]!r}'
            parts.append(desc)
        return "Active screen overlay items (use `overlay update ID ...` to transform in place):\n  - " + "\n  - ".join(parts)

    def set_planner_model(self, model_ref: str) -> str:
        cleaned = str(model_ref or "").strip()
        if not cleaned:
            raise LiveControlError("planner_model is required.", code="invalid_model", status_code=400)
        with self._lock:
            if self.state == "stopped":
                raise LiveControlError("Session has stopped.", code="session_stopped", status_code=409)
            self.planner_model = cleaned
            self.planner.model_ref = cleaned
        self._signal("model.changed", planner_model=cleaned)
        return cleaned

    def apply_overlay(self, ann: dict[str, Any]) -> list[dict[str, Any]]:
        """Apply an overlay upsert/update/remove/clear mutation and broadcast immediately."""
        self._on_annotation(ann)
        return self._prune_annotations()

    def _on_annotation(self, ann: dict[str, Any]) -> None:
        op = str(ann.get("op") or "upsert").lower()
        now = float(ann.get("at") or time.time())
        if op == "clear":
            with self._lock:
                self._annotations.clear()
            self._cancel_annotation_timer()
            self._broadcast_overlay()
            return
        if op == "remove":
            target_id = str(ann.get("id") or "")
            with self._lock:
                self._annotations = [a for a in self._annotations if a.get("id") != target_id]
            self._broadcast_overlay()
            return

        oid = str(ann.get("id") or "").strip() or ("ann_" + uuid.uuid4().hex[:8])
        persistent = bool(ann.get("persistent", False))

        with self._lock:
            existing_idx = next((i for i, a in enumerate(self._annotations) if a.get("id") == oid), None)
            if op == "update" and existing_idx is not None:
                entry = dict(self._annotations[existing_idx])
                entry["at"] = now
                entry["persistent"] = True
                scale_factor = float(ann["scale"]) if "scale" in ann and ann["scale"] is not None else None
                for k in ("x", "y", "width", "height", "x2", "y2"):
                    if k in ann and ann[k] is not None:
                        entry[k] = float(ann[k])
                if "fontSize" in ann and ann["fontSize"] is not None:
                    entry["fontSize"] = max(12, min(600, int(round(float(ann["fontSize"])))))
                elif scale_factor is not None:
                    if entry.get("kind") in ("text", "card"):
                        cur_size = float(entry.get("fontSize") or (96 if entry.get("kind") == "text" else 16))
                        entry["fontSize"] = max(12, min(600, int(round(cur_size * scale_factor))))
                    if float(entry.get("width", 0)) > 0:
                        entry["width"] = round(float(entry["width"]) * scale_factor, 1)
                    if float(entry.get("height", 0)) > 0:
                        entry["height"] = round(float(entry["height"]) * scale_factor, 1)
                for k in ("color", "bg", "anchor"):
                    if k in ann and ann[k] is not None:
                        entry[k] = str(ann[k])[:64]
                if "weight" in ann and ann["weight"] is not None:
                    entry["weight"] = max(300, min(900, int(round(float(ann["weight"])))))
                if "opacity" in ann and ann["opacity"] is not None:
                    entry["opacity"] = max(0.05, min(1.0, float(ann["opacity"])))
                if "text" in ann and ann["text"] is not None:
                    entry["text"] = str(ann["text"])[:1200]
                if "label" in ann and ann["label"] is not None:
                    entry["label"] = str(ann["label"])[:160]
                if "title" in ann and ann["title"] is not None:
                    entry["title"] = str(ann["title"])[:120]
                self._annotations[existing_idx] = entry
            else:
                kind = str(ann.get("kind") or ("box" if float(ann.get("width", 0)) > 0 and float(ann.get("height", 0)) > 0 else "pin"))
                entry = {
                    "id": oid,
                    "x": float(ann.get("x", 0)),
                    "y": float(ann.get("y", 0)),
                    "width": float(ann.get("width", 0)),
                    "height": float(ann.get("height", 0)),
                    "label": str(ann.get("label") or "")[:160],
                    "kind": kind,
                    "at": now,
                }
                if persistent:
                    entry["persistent"] = True
                if "x2" in ann and ann["x2"] is not None:
                    entry["x2"] = float(ann["x2"])
                if "y2" in ann and ann["y2"] is not None:
                    entry["y2"] = float(ann["y2"])
                if "text" in ann and ann["text"] is not None:
                    entry["text"] = str(ann["text"])[:1200]
                if "title" in ann and ann["title"] is not None:
                    entry["title"] = str(ann["title"])[:120]
                if "fontSize" in ann and ann["fontSize"] is not None:
                    entry["fontSize"] = max(12, min(600, int(round(float(ann["fontSize"])))))
                elif kind == "text":
                    entry["fontSize"] = 96
                if "color" in ann and ann["color"] is not None:
                    entry["color"] = str(ann["color"])[:64]
                if "bg" in ann and ann["bg"] is not None:
                    entry["bg"] = str(ann["bg"])[:64]
                if "weight" in ann and ann["weight"] is not None:
                    entry["weight"] = max(300, min(900, int(round(float(ann["weight"])))))
                if "opacity" in ann and ann["opacity"] is not None:
                    entry["opacity"] = max(0.05, min(1.0, float(ann["opacity"])))
                if "anchor" in ann and ann["anchor"] is not None:
                    entry["anchor"] = str(ann["anchor"])[:32]
                if existing_idx is not None:
                    self._annotations[existing_idx] = entry
                else:
                    self._annotations.append(entry)
                    self._annotations = self._annotations[-24:]
        self._broadcast_overlay()
        if not persistent:
            self._schedule_annotation_expiry()

    # ------------------------------------------------------------------ callbacks

    def _can_confirm(self) -> bool:
        return not (self._stop_in_progress or self.killswitch.tripped or self.state in ("paused", "stopped"))

    def _cancel_pending_confirmations(self) -> None:
        with self._lock:
            # Invalidate decisions already dispatched but not yet consumed by their owners.
            self._confirmation_epoch += 1
            for entry in self._pending_confirms.values():
                entry["decision"].finish(False)
            self._pending_confirms.clear()

    def needs_teardown(self) -> bool:
        """Return True if this session still has live resources or pending stop cleanup."""
        with self._lock:
            if not self._teardown_done:
                return True
            if self._task is not None and not self._task.done():
                return True
            if self._realtime is not None:
                return True
        if self.capture is not None and self.capture._thread is not None and self.capture._thread.is_alive():
            return True
        if self.input_monitor._thread is not None and self.input_monitor._thread.is_alive():
            return True
        return False

    def _on_killswitch(self, reason: str) -> None:
        self.executor.release_all()
        self.gate.reset(clear_held=True)
        emit_stopped = False
        with self._lock:
            self._cancel_pending_confirmations()
            self._annotations.clear()
            self._overlay_active = False
            self.state = "stopped"
            self._error = reason
            if not self._stopped_emitted:
                self._stopped_emitted = True
                emit_stopped = True
            schedule_stop = not self._stop_in_progress
            loop = self._loop
        on_loop = False
        if loop is not None and not loop.is_closed():
            try:
                on_loop = asyncio.get_running_loop() is loop
            except RuntimeError:
                on_loop = False
        if loop is None or loop.is_closed() or on_loop:
            self.planner.stop()
            self._cancel_annotation_timer()
        else:
            try:
                loop.call_soon_threadsafe(self.planner.stop)
                loop.call_soon_threadsafe(self._cancel_annotation_timer)
            except RuntimeError:
                _log.debug("failed to schedule planner stop on loop", exc_info=True)
        clear_active(self.id)
        if emit_stopped:
            self._signal("session.stopped", reason=reason)
        self._broadcast_overlay(active=False)
        if schedule_stop and loop is not None and not loop.is_closed():
            try:
                asyncio.run_coroutine_threadsafe(self.stop(reason), loop)
            except RuntimeError:
                _log.debug("failed to schedule stop after killswitch", exc_info=True)

    def _on_takeover(self, reason: str) -> None:
        if self.state in ("stopped", "paused"):
            return
        self.pause(reason=reason)

    def _on_planner_event(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "audio":
            self._signal("audio", **data)
            return
        if kind == "command.executing":
            active = bool(data.get("active"))
            pending: tuple[InputMode, bool | None] | None = None
            with self._lock:
                self._executing_cmd = active
                if not active and self._pending_mode_switch is not None and self.state != "stopped":
                    pending = self._pending_mode_switch
                    self._pending_mode_switch = None
            if pending is not None:
                self._apply_mode_switch(pending[0], drive_consent=pending[1])
            return
        if kind == "mode.needs_drive":
            prompt = {
                "command": str(data.get("command") or ""),
                "error": str(data.get("error") or ""),
                "at": time.time(),
            }
            with self._lock:
                self._needs_drive = prompt
            self._signal(kind, **prompt)
            return
        if kind == "command.executed":
            needs_drive = bool(data.get("needs_drive"))
            step = {
                "command": data.get("command", ""),
                "verb": data.get("verb", ""),
                "via": data.get("via", ""),
                "ok": bool(data.get("ok", True)),
                "error": data.get("error"),
                "needs_drive": needs_drive,
                "spoken": data.get("spoken"),
                "timing": data.get("timing"),
                "at": time.time(),
            }
            with self._lock:
                self._steps.append(step)
                if needs_drive and self._needs_drive is None:
                    self._needs_drive = {
                        "command": step["command"],
                        "error": str(step["error"] or ""),
                        "at": step["at"],
                    }
                if data.get("spoken"):
                    self._spoken = str(data["spoken"])
                if self.state not in ("paused", "stopped"):
                    self.state = "working"
            if self.capture is not None:
                self.capture.mark_active()
            self._signal(kind, **step)
        elif kind == "command.blocked":
            step = {
                "command": data.get("command", ""),
                "verb": "blocked",
                "via": "safety",
                "ok": False,
                "error": data.get("reason", "blocked"),
                "at": time.time(),
            }
            with self._lock:
                self._steps.append(step)
            self._signal(kind, **data)
        elif kind == "realtime.barge_in":
            # User spoke while awaiting confirmation -> treat as denial.
            self._cancel_pending_confirmations()
            self._signal(kind, **data)
        elif kind == "realtime.reconnecting":
            with self._lock:
                if self.state != "stopped":
                    self.state = "connecting"
            self._signal(kind, **data)
            self._broadcast_overlay()
        elif kind == "realtime.reconnected":
            with self._lock:
                if self.state != "stopped":
                    paused = self._realtime is not None and not self._realtime.paused.is_set()
                    self.state = "paused" if paused else "listening"
                    self._error = None
            self._signal(kind, **data)
            self._broadcast_overlay()
        elif kind == "realtime.failed":
            err = str(data.get("error") or "Realtime connection failed")
            with self._lock:
                if self.state != "stopped":
                    self.state = "error"
                    self._error = err
                    self._overlay_active = False
            self._signal(kind, **data)
            self._signal("session.error", error=err, reconnectable=True)
            self._broadcast_overlay()
        else:
            self._signal(kind, **data)

    def _on_realtime_voice_command(self, action: str, text: str) -> None:
        self._signal("voice.command", action=action, text=text)
        if action == "pause":
            self.pause(reason="voice_command")
        elif action == "resume":
            self.resume()
        elif action == "stop":
            loop = self._loop
            if loop is not None and not loop.is_closed():
                loop.create_task(self.stop(reason="voice_command"))

    def _hand_leaves(self) -> None:
        self._takeover_from = time.monotonic() + HAND_LEAVES_SECONDS

    def _on_notice(self, code: str, app: str) -> None:
        """A step the user has to know about: what was not done, and why."""
        notice = {"code": code, "app": app, "at": time.time()}
        with self._lock:
            self._notice = notice
        self._signal("notice", **notice)

    async def _ask_program(self, program: Program) -> bool:
        """Ask the user before the first step in a program."""
        allowed = await self._request_confirmation(
            Command("open", {}, program.name),
            Verdict("confirm", f"Let Live Control operate {program.name}?"),
            program=program,
        )
        if not allowed and self._can_confirm():
            self.programs.answer(program, False)
        return allowed

    def _confirm_target_app(self) -> str:
        if self.target_app:
            return self.target_app
        newest = self.ring.newest()
        if newest is not None and newest.app_name:
            return str(newest.app_name)
        return "Current application"

    def _is_own_window_at(self, point: tuple[float, float]) -> bool:
        try:
            return host.own_window_at(point)
        except Exception:
            _log.debug("owner_at check failed during confirmation", exc_info=True)
            return False

    def _is_hud_focused(self) -> bool:
        try:
            return host.own_window_in_front()
        except Exception:
            _log.debug("front app check failed during confirmation", exc_info=True)
            return False

    def verify_physical_approval(self, *, shown_at: float) -> None:
        """Verify and consume one physical user click (or focused Return/Space) for a confirmation."""
        ok, code, message = self.input_monitor.consume_physical_approval(
            shown_at=shown_at,
            is_own_point=self._is_own_window_at,
            is_hud_focused=self._is_hud_focused,
        )
        if not ok:
            raise LiveControlError(message, code=code, status_code=403)

    async def _request_confirmation(self, cmd: Command, verdict: Verdict, *, program: Program | None = None) -> bool:
        confirm_id = "cfm_" + uuid.uuid4().hex[:10]
        loop = asyncio.get_running_loop()
        owner = asyncio.current_task()
        if owner is None:
            return False
        timeout_s = self.confirm_timeout_s if program is None else PROGRAM_CONFIRM_TIMEOUT_S
        decision = _ConfirmationDecision(owner, loop.time() + timeout_s)
        deadline = time.time() + timeout_s
        shown_at = self.input_monitor._clock()
        app_name = self._confirm_target_app() if program is None else program.name
        about = {"code": verdict.code, "detail": verdict.detail[:120]} if program is None else {
            "kind": "program",
            "can_always": bool(await asyncio.to_thread(self.programs.rule, program)),
        }
        entry = {
            "id": confirm_id,
            "command": cmd.raw,
            "app": app_name,
            "reason": verdict.reason,
            "risk": verdict.risk,
            "shown_at": shown_at,
            "deadline_at": deadline,
            "timeout_s": timeout_s,
            "decision": decision,
            "about": about,
            "program": program,
        }
        with self._lock:
            if not self._can_confirm() or not decision.active():
                return False
            epoch = self._confirmation_epoch
            self._pending_confirms[confirm_id] = entry
            prev_state = self.state
            self.state = "confirming"
        approved = False
        try:
            self._signal(
                "confirmation.requested",
                id=confirm_id,
                command=cmd.raw,
                app=app_name,
                reason=verdict.reason,
                risk=verdict.risk,
                timeout_s=timeout_s,
                deadline_at=deadline,
                **about,
            )
            self._broadcast_overlay()
            try:
                async with asyncio.timeout_at(decision.expires_at):
                    await decision.ready.wait()
            except TimeoutError:
                # A cross-loop decision may have arrived before the deadline but
                # its wakeup may still be queued. Read the committed result below.
                pass
            with self._lock:
                approved = decision.approved and epoch == self._confirmation_epoch and self._can_confirm()
            if approved:
                self._hand_leaves()
            if approved and program is not None:
                if entry.get("always"):
                    await asyncio.to_thread(self.programs.always_allow, program)
                else:
                    self.programs.answer(program, True)
        finally:
            with self._lock:
                if self._pending_confirms.get(confirm_id) is entry:
                    del self._pending_confirms[confirm_id]
                if self.state == "confirming" and not self._pending_confirms:
                    self.state = prev_state if prev_state not in ("stopped", "confirming") else "working"
            self._signal("confirmation.resolved", id=confirm_id, approved=approved)
            self._broadcast_overlay()
        return approved

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        with self._lock:
            self._teardown_done = False
            self._stopped_emitted = False
        self.killswitch.reset()
        if self.capture is not None and self._realtime_backend is None:
            # Note: capture starts only when start_capture was enabled; tests with start_capture=False keep it manual.
            pass
        if self.capture is not None and self._start_capture_loop:
            self.capture.start()
        # A Worker that ends in the middle of a step leaves no key or button pressed.
        atexit.register(self.executor.release_all)
        if self._border:
            self._first_frame = await asyncio.to_thread(self._display_frame)
        if self._start_input_tap and not self.input_monitor.start() and host.windows():
            if self.mode == "drive":
                await self.stop("input_monitor_unavailable")
                raise LiveControlError(_NO_INPUT_MONITOR, code="input_monitor_unavailable")
            # Esc twice is not heard either; the bar still stops it.
            self._on_notice("no_input_monitor", "")
        if self.transport == "realtime" or self._realtime_backend is not None or self.realtime_model:
            rt_model = self.realtime_model or self.planner_model
            if self._realtime_backend is not None:
                backend: RealtimeBackend = self._realtime_backend
            elif is_gemini_realtime_model(rt_model):
                backend = GeminiLiveBackend(rt_model, mode_provider=lambda: self.mode)
            else:
                backend = GatewayRealtimeBackend(rt_model)
            self._realtime = RealtimeLiveSession(
                backend=backend,
                ring=self.ring,
                executor=self.executor,
                gate=self.gate,
                decider=self.decider,
                killswitch=self.killswitch,
                on_event=self._on_planner_event,
                on_voice_command=self._on_realtime_voice_command,
                elements=self.elements,
                live_session_id=self.id,
            )
            await self._realtime.start()
            self.state = "listening"
        else:
            self.state = "idle"
        self._signal("session.started", mode=self.mode, transport=self.transport)
        self._broadcast_overlay(active=False)
        # The window that asked for the session can have closed before it could follow it.
        self._watch_for_return()

    @property
    def _start_capture_loop(self) -> bool:
        return getattr(self, "_auto_start_capture", True)

    async def _passes_ambient_filter(self, cleaned: str) -> tuple[bool, float | None]:
        if not self.ambient_filter or self.decider is None:
            return True, None
        try:
            newest = self.ring.newest()
            supports_images = bool(getattr(self.decider, "supports_images", False))
            imgs = [newest] if (newest is not None and supports_images) else ()
            ans = (await self.decider.decide([is_for_me_question()], text=cleaned, images=imgs))[0]
            if ans.probability is not None and ans.probability < 0.5:
                self._signal("utterance.ignored", text=cleaned, probability=ans.probability)
                return False, ans.probability
            return True, ans.probability
        except Exception:
            return True, None

    async def submit_utterance(self, text: str, *, final: bool = True) -> dict[str, Any]:
        cleaned = (text or "").strip()
        if not cleaned:
            return {"accepted": False, "reason": "empty"}
        if self.state == "stopped":
            raise LiveControlError("Session has stopped.", code="session_stopped", status_code=409)

        if final:
            voice_cmd = match_voice_command(cleaned)
            if voice_cmd == "pause":
                self.pause(reason="voice_command")
                self._signal("voice.command", action="pause", text=cleaned)
                return {"accepted": True, "action": "paused", "voice_command": "pause"}
            if voice_cmd == "resume":
                self.resume()
                self._signal("voice.command", action="resume", text=cleaned)
                return {"accepted": True, "action": "resumed", "voice_command": "resume"}
            if voice_cmd == "stop":
                self._signal("voice.command", action="stop", text=cleaned)
                await self.stop(reason="voice_command")
                return {"accepted": True, "action": "stopped", "voice_command": "stop"}

        for_me, prob = await self._passes_ambient_filter(cleaned)
        if not for_me:
            return {"accepted": False, "reason": "not_for_me", "probability": prob}

        held = await asyncio.to_thread(host.screen_held)
        if held:
            raise LiveControlError(held, code="screen_held", status_code=409)
        if self.capture is not None:
            self.capture.mark_active()
            latest = self.ring.newest()
            if latest is None or (time.monotonic() - latest.ts) > 1.5:
                try:
                    await asyncio.to_thread(self.capture.step_once)
                except Exception as exc:
                    _log.debug("the picture for an instruction could not be taken", exc_info=True)
                    raise LiveControlError(
                        f"The screen could not be read: {exc}", code="screen_unreadable", status_code=409,
                    ) from exc
        self._hand_leaves()
        self.programs.forget_declined()
        with self._lock:
            self._notice = None
            self._error = None
        # The offer was about a step of the instruction before.
        self.dismiss_needs_drive()

        async with self._utterance_lock:
            with self._lock:
                if self.state == "stopped":
                    raise LiveControlError("Session has stopped.", code="session_stopped", status_code=409)
                task_running = self._task is not None and not self._task.done()
                cur_state = self.state

            if task_running:
                if final and cur_state in ("thinking", "working", "confirming"):
                    self.planner.steer(cleaned)
                    self._cancel_pending_confirmations()
                    return {"accepted": True, "action": "steered", "task": cleaned}
                self.planner.upgrade_utterance(cleaned)
                return {"accepted": True, "action": "upgraded" if final else "steered"}

            with self._lock:
                self.state = "thinking"
                self._overlay_active = True
            self._signal("task.started", task=cleaned, partial=not final)
            self._broadcast_overlay(active=True)

            async def _run_plan() -> PlanResult:
                try:
                    res = await self.planner.run(cleaned, partial=not final)
                    if self.mode == "drive" and self.executor.held:
                        # A key of the real keyboard that the task left down would change what the user types next.
                        self.executor.release_all()
                        self.gate.held.clear()
                    self.executor.let_go = ""  # the next task has not held anything
                    with self._lock:
                        self._overlay_active = False
                        if self.state != "stopped":
                            self.state = "idle" if res.status in ("done", "max_turns", "timeout") else (
                                "stopped" if res.status == "stopped" else "error"
                            )
                            if res.error:
                                self._error = res.error
                            if res.summary:
                                self._spoken = res.summary
                    self._signal("task.finished", **asdict(res))
                    self._broadcast_overlay()
                    return res
                except asyncio.CancelledError:
                    with self._lock:
                        self._overlay_active = False
                    self._broadcast_overlay()
                    raise
                except Exception as exc:
                    with self._lock:
                        self._overlay_active = False
                        self.state = "error"
                        self._error = str(exc)
                    self._signal("task.finished", status="error", error=str(exc))
                    self._broadcast_overlay()
                    return PlanResult("error", error=str(exc))

            self.planner.clear_pending_steer()
            self._task = asyncio.create_task(_run_plan())
            return {"accepted": True, "action": "started", "partial": not final}

    def feed_realtime_audio(self, pcm: bytes) -> None:
        if self._realtime is not None and not self.killswitch.tripped and self.state != "stopped":
            self._realtime.feed_audio(pcm)

    def _live_confirmation_locked(self, confirm_id: str) -> dict[str, Any] | None:
        entry = self._pending_confirms.get(confirm_id)
        if entry is not None and (not self._can_confirm() or not entry["decision"].active()):
            del self._pending_confirms[confirm_id]
            entry["decision"].finish(False)
            return None
        return entry

    @contextmanager
    def _checking_approval(self, confirm_id: str) -> Iterator[dict[str, Any] | None]:
        """Reserve the physical check only. A denial may still consume the request."""
        with self._lock:
            entry = self._live_confirmation_locked(confirm_id)
            if entry is not None:
                decision: _ConfirmationDecision = entry["decision"]
                if decision.checking:
                    raise LiveControlError(
                        "A physical approval check is already in progress.",
                        code="confirmation_in_progress",
                    )
                decision.checking = True
        try:
            yield entry
        finally:
            if entry is not None:
                with self._lock:
                    decision.checking = False

    def _commit_confirmation(self, confirm_id: str, *, verified: dict[str, Any] | None, always: bool = False) -> bool:
        """Only a verified, still-current entry can grant approval. None means decline."""
        with self._lock:
            entry = self._live_confirmation_locked(confirm_id)
            if entry is None or (verified is not None and entry is not verified):
                return False
            del self._pending_confirms[confirm_id]
            entry["always"] = always
            return entry["decision"].finish(verified is not None)

    def resolve_confirmation(self, confirm_id: str, approved: bool) -> bool:
        if not approved:
            return self._commit_confirmation(confirm_id, verified=None)
        with self._checking_approval(confirm_id) as entry:
            if entry is None:
                return False
            self.verify_physical_approval(shown_at=entry["shown_at"])
            return self._commit_confirmation(confirm_id, verified=entry)

    async def resolve_confirmation_async(self, confirm_id: str, approved: bool, *, always: bool = False) -> bool:
        """Keep physical window checks off the request loop and the decision on it.

        ``always`` keeps the answer about a program for later sessions too.
        """
        if not approved:
            return self._commit_confirmation(confirm_id, verified=None)
        with self._checking_approval(confirm_id) as entry:
            if entry is None:
                return False
            # A cancelled request can leave the native lookup running, but
            # the lookup has no authority to approve the command on its own.
            await asyncio.to_thread(self.verify_physical_approval, shown_at=entry["shown_at"])
            return self._commit_confirmation(confirm_id, verified=entry, always=always)

    def _apply_mode_switch(self, mode: InputMode, *, drive_consent: bool | None = None) -> None:
        try:
            self.executor.set_mode(mode, drive_consent=drive_consent)
        except ValueError as exc:
            raise LiveControlError(str(exc), code="drive_consent_required", status_code=400) from exc
        self.mode = mode
        if drive_consent is not None:
            self.drive_consent = drive_consent
        with self._lock:
            self._needs_drive = None
        if mode in ("dry-run", "background"):
            from .service import remember_mode
            remember_mode(mode)
        self.gate.reset(clear_held=True)
        self.gate.live = (mode != "dry-run")
        self._hand_leaves()
        self._signal("mode.changed", mode=mode, drive_consent=self.drive_consent)
        self._broadcast_overlay()

    def set_mode(self, mode: InputMode, *, drive_consent: bool | None = None) -> None:
        if self.state == "stopped":
            raise LiveControlError("Session has stopped.", code="session_stopped", status_code=409)
        if mode not in ("dry-run", "background", "drive"):
            raise LiveControlError(f"Unsupported mode {mode!r}.", code="invalid_mode", status_code=400)
        effective_consent = self.drive_consent if drive_consent is None else drive_consent
        if mode == "drive" and not effective_consent:
            raise LiveControlError(
                "drive mode requires explicit drive_consent=True",
                code="drive_consent_required",
                status_code=400,
            )
        if mode == "drive" and host.windows() and self._start_input_tap and not self.input_monitor.is_active:
            # Without it nothing would notice the user taking the mouse.
            raise LiveControlError(_NO_INPUT_MONITOR, code="input_monitor_unavailable")
        with self._lock:
            if self._executing_cmd:
                self._pending_mode_switch = (mode, drive_consent)
                return
            self._pending_mode_switch = None
        self._apply_mode_switch(mode, drive_consent=drive_consent)

    def dismiss_needs_drive(self) -> bool:
        with self._lock:
            had = self._needs_drive is not None
            self._needs_drive = None
        if had:
            self._signal("mode.needs_drive_dismissed")
        return had

    def pause(self, reason: str = "user") -> None:
        if self.state == "stopped":
            return
        with self._lock:
            self.state = "paused"
            self._cancel_pending_confirmations()
        self.executor.release_all()
        self.gate.held.clear()
        self.planner.pause(reason=reason)
        if self._realtime is not None:
            self._realtime.pause()
        self._broadcast_overlay()

    async def reconnect(self) -> dict[str, Any]:
        """Manually reconnect a realtime session after repeated automatic reconnect failure."""
        if self.state == "stopped" or self.killswitch.tripped:
            raise LiveControlError("Session has stopped.", code="session_stopped", status_code=409)
        if self.transport != "realtime":
            raise LiveControlError("Only realtime sessions can reconnect.", code="invalid_transport", status_code=400)
        old = self._realtime
        self._realtime = None
        if old is not None:
            await old.close()
        with self._lock:
            self.state = "connecting"
            self._error = None
        self._broadcast_overlay()
        rt_model = self.realtime_model or self.planner_model
        if old is not None:
            backend: RealtimeBackend = old.backend
        elif self._realtime_backend is not None:
            backend = self._realtime_backend
        elif is_gemini_realtime_model(rt_model):
            backend = GeminiLiveBackend(rt_model, mode_provider=lambda: self.mode)
        else:
            backend = GatewayRealtimeBackend(rt_model)
        rt = RealtimeLiveSession(
            backend=backend,
            ring=self.ring,
            executor=self.executor,
            gate=self.gate,
            decider=self.decider,
            killswitch=self.killswitch,
            on_event=self._on_planner_event,
            on_voice_command=self._on_realtime_voice_command,
            elements=self.elements,
        )
        try:
            await rt.start()
        except Exception as exc:
            with self._lock:
                self.state = "error"
                self._error = str(exc)
            self._broadcast_overlay()
            raise
        self._realtime = rt
        with self._lock:
            self.state = "listening"
            self._error = None
        self._signal("realtime.reconnected", attempt=0)
        self._broadcast_overlay()
        return self.snapshot()

    def resume(self) -> None:
        if self.state == "stopped":
            return
        with self._lock:
            task_running = self._task is not None and not self._task.done()
            self.state = "working" if task_running else ("listening" if self._realtime else "idle")
        self._hand_leaves()
        self.planner.resume()
        if self._realtime is not None:
            self._realtime.resume()
        self._broadcast_overlay()

    async def stop(self, reason: str = "stopped") -> None:
        async with self._stop_lock:
            emit_stopped = False
            with self._lock:
                self._stop_in_progress = True
            try:
                self.killswitch.trip(reason)
                self.executor.release_all()
                self.gate.reset(clear_held=True)
                self.planner.stop()
                self._cancel_annotation_timer()
                self._cancel_unwatched_timer()
                self._watched.set()
                self._cancel_pending_confirmations()
                task = self._task
                if task is not None and not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                self._task = None
                if self._realtime is not None:
                    rt = self._realtime
                    self._realtime = None
                    await rt.close()
                if self.capture is not None:
                    self.capture.stop()
                self.input_monitor.stop()
                atexit.unregister(self.executor.release_all)
                self.elements.close()
                self.ring.clear()
                with self._lock:
                    self._annotations.clear()
                    self._overlay_active = False
                    self.state = "stopped"
                    if not self._stopped_emitted:
                        self._stopped_emitted = True
                        emit_stopped = True
                    self._teardown_done = True
                clear_active(self.id)
                if emit_stopped:
                    self._signal("session.stopped", reason=reason)
                self._broadcast_overlay(active=False)
            finally:
                with self._lock:
                    self._stop_in_progress = False

    def stop_sync(self, reason: str = "stopped") -> None:
        """Best-effort synchronous cleanup (e.g. when the application is disabled)."""
        self.killswitch.trip(reason)
        self.executor.release_all()
        self.gate.reset(clear_held=True)
        self.planner.stop()
        self._cancel_annotation_timer()
        self._cancel_pending_confirmations()
        if self._loop is not None and not self._loop.is_closed():
            try:
                asyncio.run_coroutine_threadsafe(self.stop(reason), self._loop)
                return
            except RuntimeError:
                _log.debug("failed to schedule stop_sync on event loop", exc_info=True)
        if self.capture is not None:
            self.capture.stop()
        self.input_monitor.stop()
        self.elements.close()
        self.ring.clear()
        with self._lock:
            self._annotations.clear()
            self._overlay_active = False
            self.state = "stopped"
            self._teardown_done = self._realtime is None and (self._task is None or self._task.done())
        clear_active(self.id)

    def subscribe(self) -> tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]:
        loop = asyncio.get_running_loop()
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=200)
        with self._lock:
            self._subscribers.add((loop, q))
        self._cancel_unwatched_timer()
        self._watched.set()
        return loop, q

    def unsubscribe(self, entry: tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]) -> None:
        with self._lock:
            self._subscribers.discard(entry)
            watched = bool(self._subscribers)
        if watched or self.state == "stopped" or self._loop is None or self._loop.is_closed():
            return
        # The bar that shows the session and stops it is gone. No step is sent until something takes its place, and
        # when nothing does, the session ends.
        self._loop.call_soon_threadsafe(self._hold_unwatched)

    def _hold_unwatched(self) -> None:
        if not self._subscribers and self.state != "stopped":
            self._watched.clear()
        self._watch_for_return()

    def _watch_for_return(self) -> None:
        self._cancel_unwatched_timer()
        if not self._subscribers and self._loop is not None:
            self._unwatched_timer = self._loop.call_later(UNWATCHED_SECONDS, self._end_unwatched)

    def _cancel_unwatched_timer(self) -> None:
        timer, self._unwatched_timer = self._unwatched_timer, None
        if timer is not None:
            timer.cancel()

    def _end_unwatched(self) -> None:
        self._unwatched_timer = None
        with self._lock:
            watched = bool(self._subscribers)
        if not watched and self.state != "stopped" and self._loop is not None:
            self._ending = self._loop.create_task(self.stop(reason="unwatched"))

    @property
    def control(self) -> dict[str, Any] | None:
        """What the overlay shows now, for a window that has just connected; None while it shows nothing."""
        return self._control

    def snapshot(self) -> dict[str, Any]:
        anns = self._prune_annotations()
        with self._lock:
            confirms = [
                {
                    "id": c["id"],
                    "command": c["command"],
                    "app": c.get("app") or self.target_app or "Current application",
                    "reason": c["reason"],
                    "risk": c["risk"],
                    "deadline_at": c["deadline_at"],
                    "timeout_s": c["timeout_s"],
                    **c.get("about", {}),
                }
                for c in self._pending_confirms.values()
            ]
            steps = list(self._steps)
            last_timing = asdict(self.planner.timings[-1]) if self.planner.timings else None
            return {
                "id": self.id,
                "state": self.state,
                "mode": self.mode,
                "transport": self.transport,
                "ambient_filter": self.ambient_filter,
                "drive_consent": self.drive_consent,
                "target_app": self.target_app,
                "display_id": self.display_id,
                "planner_model": self.planner_model,
                "decider_model": self.decider_model,
                "realtime_model": self.realtime_model,
                "task": self.planner.task,
                "spoken": self._spoken,
                "error": self._error,
                "reconnectable": bool(self.transport == "realtime" and self.state == "error"),
                "steps": steps,
                "annotations": anns,
                "pending_confirmations": confirms,
                "needs_drive": dict(self._needs_drive) if self._needs_drive is not None else None,
                "notice": dict(self._notice) if self._notice is not None else None,
                "last_timing": last_timing,
                "frames_captured": self.ring.seq,
                "created_at": self.created_at,
            }


# Ensure start_capture=False prevents background capture thread launch even when capture_fn is supplied!
_orig_init = LiveControlSession.__init__


def _wrapped_init(self: LiveControlSession, *args: Any, start_capture: bool = True, **kwargs: Any) -> None:
    _orig_init(self, *args, start_capture=start_capture, **kwargs)
    self._auto_start_capture = bool(start_capture)


LiveControlSession.__init__ = _wrapped_init  # type: ignore[method-assign]


_ACTIVE_LOCK = threading.RLock()
_SESSIONS: dict[str, LiveControlSession] = {}
_ACTIVE_ID: str | None = None


def _prune_stopped_sessions(max_stopped: int = MAX_RETAINED_STOPPED_SESSIONS) -> None:
    stopped = sorted(
        (
            s for s in _SESSIONS.values()
            if s.state == "stopped" and not s.needs_teardown() and s.id != _ACTIVE_ID
        ),
        key=lambda s: s.created_at,
    )
    excess = len(stopped) - max(0, max_stopped)
    for old in stopped[: max(0, excess)]:
        _SESSIONS.pop(old.id, None)


def active() -> LiveControlSession | None:
    with _ACTIVE_LOCK:
        if _ACTIVE_ID is None:
            return None
        sess = _SESSIONS.get(_ACTIVE_ID)
        if sess is None or sess.state == "stopped":
            return None
        return sess


def stoppable() -> LiveControlSession | None:
    """Return the active session, or the latest session whose resources still need teardown."""
    with _ACTIVE_LOCK:
        if _ACTIVE_ID is not None:
            sess = _SESSIONS.get(_ACTIVE_ID)
            if sess is not None and (sess.state != "stopped" or sess.needs_teardown()):
                return sess
        candidates = [s for s in _SESSIONS.values() if s.state != "stopped" or s.needs_teardown()]
        if not candidates:
            return None
        return max(candidates, key=lambda s: s.created_at)


def get(session_id: str) -> LiveControlSession | None:
    with _ACTIVE_LOCK:
        return _SESSIONS.get(session_id)


def register_session(sess: LiveControlSession) -> None:
    global _ACTIVE_ID
    with _ACTIVE_LOCK:
        cur = active()
        if cur is not None:
            raise LiveControlError(
                f"Live Control session {cur.id} is already running. Stop it before starting another.",
                code="session_already_active",
                status_code=409,
            )
        _SESSIONS[sess.id] = sess
        _ACTIVE_ID = sess.id
        _prune_stopped_sessions()


def clear_active(session_id: str) -> None:
    global _ACTIVE_ID
    with _ACTIVE_LOCK:
        if _ACTIVE_ID == session_id:
            _ACTIVE_ID = None
        _prune_stopped_sessions()
