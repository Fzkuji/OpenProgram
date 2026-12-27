"""Live Control session lifecycle, overlays, and SSE events.

A session listens, shows and answers. What the user asks for, by voice or
typed, can use direct tools and independent turns in their conversation. The session
tells the voice and the bar how that goes. It never waits for a click.
"""
from __future__ import annotations

import asyncio
import atexit
from collections.abc import Coroutine
import itertools
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Literal
import uuid

from openprogram.host._platform import language

_log = logging.getLogger(__name__)

from . import codex_voice, direct_tools, history, host, jobs, overlay, recall, task_control, vision
from .decider import Decider, is_for_me as is_for_me_question, resolve_decider
from .frames import Frame, FrameRing
from .programs import ProgramRules
from .voice_commands import match_voice_command

if TYPE_CHECKING:
    from .elements import ElementTracker
    from .executor import InputMode
    from .realtime import RealtimeBackend, RealtimeLiveSession

TOPIC = "live_control"
SessionState = Literal["idle", "connecting", "listening", "working", "paused", "stopped", "error"]
TransportMode = Literal["cascaded", "realtime"]
# How long a session goes on without the window that shows it. A page that reloads is back within a few seconds.
UNWATCHED_SECONDS = 20.0
ANNOTATION_TTL_S = 8.0
MAX_RETAINED_STOPPED_SESSIONS = 5
# Why a session ends that another one takes the place of (its microphone was switched on or off): the work goes on.
REPLACED = "replaced"
_GO_ON = ("The user has ended the pause that stopped this work. Look at the screen and do what is left of their last "
          "request; do not repeat what is done.")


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
        draft_id: str = "",
        project_id: str = "",
        private: bool = False,
        capture_fn=None,
        decider: Decider | None = None,
        realtime_backend: RealtimeBackend | None = None,
        elements: ElementTracker | None = None,
        start_capture: bool = True,
        start_input_tap: bool = True,
        window_id: str = "",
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
        # Registering the service on Worker startup needs no capture or input backend.
        from .elements import ElementTracker
        from .killswitch import KillSwitch, PhysicalInputMonitor, SYNTHETIC_EVENT_TAGS
        from .macos_capture import ScreenStream
        from .pages import Pages
        from .talk import Talk

        self.id = "lc_" + uuid.uuid4().hex[:16]
        self.created_at = time.time()
        self.state: SessionState = "idle"
        self.mode: InputMode = mode
        self.target_app = target_app.strip() if isinstance(target_app, str) and target_app.strip() else None
        self.display_id = display_id
        self.planner_model = planner_model.strip()
        self.vision_model = "local"
        self.decider_model = (decider_model or "local").strip()
        self.drive_consent = drive_consent
        self.realtime_model = realtime_model.strip() if isinstance(realtime_model, str) and realtime_model.strip() else None
        self.transport: TransportMode = (
            "realtime" if (transport == "realtime" or realtime_backend is not None or self.realtime_model) else "cascaded"
        )
        self.ambient_filter = bool(ambient_filter)
        # Empty until something is said, where Live Control was started outside of any; the draft that was open becomes it.
        self.conversation = conversation
        self.draft_id = draft_id
        self.project_id = project_id
        self.private = private

        self.ring = FrameRing(maxlen=32)
        self.killswitch = KillSwitch()
        self.killswitch.on_trip(self._on_killswitch)
        self.decider = decider or resolve_decider(self.decider_model)

        self._lock = threading.RLock()
        self._stop_lock = asyncio.Lock()
        # Requests reach the work in the order they were made, and one conversation is made.
        self._order = asyncio.Lock()
        self._cue_seq = itertools.count(1)
        self._loop: asyncio.AbstractEventLoop | None = None
        self._annotation_timer: asyncio.TimerHandle | None = None
        self._subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[dict[str, Any]]]] = set()
        self._annotations: list[dict[str, Any]] = []
        self._error: str | None = None
        self.talk = Talk(on_settled=self._on_settled)
        # The newest work. The call of the voice model that each job answers, by the id of the job.
        self.job: jobs.Job | None = None
        self._calls: dict[str, str] = {}
        # Order requests before they wait for admission. A delayed transcript refers to speech onset,
        # even if an older request has since started running or a newer one is already waiting.
        self._giving = 0
        self._sequence = itertools.count(1)
        self._stop_before = 0
        self._speech_order: dict[str, int] = {}
        self._job_order: dict[str, int] = {}
        self._late_stopped: frozenset[str] = frozenset()
        # Set while no work goes on.
        self._work_over = asyncio.Event()
        # The work that ran when the pause began: what the pause stops of it goes on when it ends.
        self._paused_job: jobs.Job | None = None
        self._later_tasks: set[asyncio.Task[None]] = set()
        self._realtime: RealtimeLiveSession | None = None
        # What was said in the session this one takes the place of.
        self.earlier: list[dict[str, str]] = []
        # What no voice has told yet: the next one does. One list for the sessions that take each other's place.
        self._untold: list[str] = []
        self._took_over = False
        self._reconnect_lock = asyncio.Lock()
        self._overlay_active = False
        self._overlay = overlay.WindowOverlay(self.id, self._window_moved)
        self._annotation_places: dict[str, tuple[int, float, float]] = {}
        self._teardown_done = True
        self._stop_in_progress = False
        self._stopped_emitted = False
        self._executing_cmd = False
        self._pending_mode_switch: tuple[InputMode, bool | None] | None = None
        self._paused_by = ""
        self._notice: dict[str, Any] | None = None
        self._control: dict[str, Any] | None = None
        self._unwatched_timer: asyncio.TimerHandle | None = None
        # Cleared while no window shows the session; the next step waits for one.
        self._watched = asyncio.Event()
        self._watched.set()
        # On Windows a border marks the display for as long as the session is on.
        self._border = host.windows()
        self._first_frame: list[float] | None = None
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
        self.programs = ProgramRules(conversation)
        self.executor.programs = self.programs
        self.executor.pages = Pages(conversation, window_id)
        self.executor.on_notice = self._on_notice
        self.executor.watched = self._watched.wait
        self.executor.app_available = lambda names: jobs.manager().available(self.id, names)
        self.executor.take_over = self._take_over
        self.capture = (
            ScreenStream(
                self.ring,
                display_id=self.display_id,
                target_app=self.target_app,
                capture_fn=capture_fn,
                on_frame=self._on_captured_frame,
                should_capture=self._should_background_capture,
                target_window=self.executor.target_window,
            )
            if (start_capture or capture_fn is not None)
            else None
        )
        self.input_monitor = PhysicalInputMonitor(
            self.killswitch,
            on_takeover=self._on_takeover,
            watch_takeover=lambda: self.mode == "drive" and self.state == "working",
            is_synthetic=lambda tag: tag in SYNTHETIC_EVENT_TAGS,
        )
        self.executor.quiet_seconds = self.input_monitor.quiet_seconds
        self.executor.acted_seconds = self.input_monitor.acted_seconds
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
            ids = {a["id"] for a in self._annotations}
            self._annotation_places = {k: v for k, v in self._annotation_places.items() if k in ids}
            return list(self._annotations)

    def _display_frame(self) -> list[float] | None:
        """The display in use before the first picture of it."""
        if not self._border:
            return None
        found = host.display_frame(self.display_id, self.target_app)
        return [float(part) for part in found] if found is not None else None

    def _window_moved(self, info: dict, data: dict) -> None:
        with self._lock:
            if self.state != "stopped" and self._overlay.update(info, data):
                self._broadcast_overlay()

    def _broadcast_overlay(self, *, active: bool | None = None) -> None:
        with self._lock:
            self._publish_overlay(active)

    def _publish_overlay(self, active: bool | None) -> None:
        anns = self._prune_annotations()
        is_active = self._overlay_active if active is None else active
        is_active = is_active or self._border and self.state != "stopped"
        first_frame = self._first_frame
        if self.state == "stopped" or not is_active and not anns:
            self._overlay.follow(None)
        place = self._overlay.place
        if not is_active and not anns:
            frame = None
        elif place:
            frame = place.frame
        elif self.ring.newest() is None and first_frame is not None:
            frame = first_frame
        else:
            newest = self.ring.newest()
            ox, oy, w, h = newest.screen_area if newest is not None else (0.0, 0.0, 1280.0, 800.0)
            frame = [ox, oy, float(round(w)), float(round(h))]
        wid = place.window_id if place else 0
        visible = []
        for ann in anns:
            target, x, y = self._annotation_places.get(ann["id"], (0, 0, 0))
            if target != wid or not frame:
                continue
            visible.append(overlay.translated(ann, (target, x, y), frame) if target else ann)
        control_data = {
            "session_id": self.id,
            "window_id": wid,
            "active": bool(is_active or anns),
            "app_name": (place.app if place else "") or self.target_app or "Live Control",
            "frame": frame,
            "buttons": None,
            "occluders": place.occluders if place else [],
            "glow": self.mode == "drive",
            **({"border": True} if self._border else {}),
            "annotations": visible,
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

    def _on_cue(self, app_name: str, point: tuple[float, float], action: str,
                place: overlay.Placement | None = None) -> None:
        with self._lock:
            if self.state in ("paused", "stopped"):
                return
            self._overlay.follow(place)
            self._overlay_active = True
            self._publish_cue(app_name, point, action, place.window_id if place else 0)

    def _publish_cue(self, app_name: str, point: tuple[float, float], action: str, window_id: int) -> None:
        # Emit native.control (active=True) BEFORE native.action / overlay.cue so
        # agent-control.js clears endedSessions and establishes entry.frame prior
        # to receiving the first cursor cue (especially in realtime transport).
        self._broadcast_overlay(active=True)
        seq = next(self._cue_seq)
        now = time.time()
        cue_data = {
            "session_id": self.id,
            "window_id": window_id,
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
        """The live voice sees the screen all the time. For the rest a picture is taken when one is needed."""
        if self.state in ("stopped", "paused"):
            return False
        if self._realtime is not None and self._realtime.watching_windows:
            return False
        return self.transport == "realtime" or self.ring.seq == 0

    def _on_captured_frame(self, frame: Frame) -> None:
        if self.state == "stopped":
            return
        self.elements.request_refresh(frame)
        shown = (self._control or {}).get("frame")
        if self._border and (shown is None or tuple(shown[:2]) != tuple(frame.screen_area[:2])):
            # The first picture, or the work moved to another display: the border goes with it.
            self._broadcast_overlay()

    def set_planner_model(self, model_ref: str) -> str:
        cleaned = str(model_ref or "").strip()
        if not cleaned:
            raise LiveControlError("planner_model is required.", code="invalid_model", status_code=400)
        with self._lock:
            if self.state == "stopped":
                raise LiveControlError("Session has stopped.", code="session_stopped", status_code=409)
            self.planner_model = cleaned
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
            if self.state == "stopped":
                return
            existing_idx = next((i for i, a in enumerate(self._annotations) if a.get("id") == oid), None)
            if op != "update" or existing_idx is None:
                wid = ann.get("window_id")
                place = overlay.locate((0, 0), wid) if type(wid) is int and wid > 0 else None
                self._overlay.follow(place)
                self._annotation_places.pop(oid, None)
                if place:
                    x, y = (ann.get("window_origin") or place.frame or [0, 0])[:2]
                    self._annotation_places[oid] = place.window_id, x, y
            if op == "update" and existing_idx is not None:
                entry = dict(self._annotations[existing_idx])
                # New coordinates already use the current window position.
                # Rebase untouched endpoints first, then apply the edit once.
                origin = self._annotation_places.get(oid)
                current = self._overlay.place
                if origin and current and origin[0] == current.window_id:
                    basis = ann.get("window_origin") or current.frame
                    if basis:
                        entry = overlay.translated(entry, origin, basis)
                        self._annotation_places[oid] = origin[0], *basis[:2]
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

    def needs_teardown(self) -> bool:
        """Return True if this session still has live resources or pending stop cleanup."""
        with self._lock:
            if not self._teardown_done:
                return True
            if self._realtime is not None:
                return True
        if self.capture is not None and self.capture._thread is not None and self.capture._thread.is_alive():
            return True
        if self.input_monitor._thread is not None and self.input_monitor._thread.is_alive():
            return True
        return False

    def _on_killswitch(self, reason: str) -> None:
        if self.capture is not None:
            self.capture.request_stop()
        self.ring.clear()
        self.executor.release_all()
        if reason != REPLACED:
            self._stop_before = next(self._sequence)
            jobs.manager().session_ended(self.id)
        emit_stopped = False
        with self._lock:
            self._annotations.clear()
            self._overlay_active = False
            self.state = "stopped"
            self._error = reason
            if not self._stopped_emitted:
                self._stopped_emitted = True
                emit_stopped = True
            schedule_stop = not self._stop_in_progress
            loop = self._loop
        if loop is None or loop.is_closed():
            self._cancel_annotation_timer()
        else:
            try:
                loop.call_soon_threadsafe(self._cancel_annotation_timer)
            except RuntimeError:
                _log.debug("the loop of a live control session has ended", exc_info=True)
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
        """The user uses the mouse or the keyboard while it has them too. It gives way and goes on when they rest:
        the session, the microphone and the task stay as they are. Pause and Esc twice are for stopping."""
        if self.state not in ("stopped", "paused") and self.executor.give_way():
            _log.info("live control gave way to the user (%s)", reason)

    def _on_voice_event(self, kind: str, data: dict[str, Any]) -> None:
        if kind == "audio":
            self._signal("audio", **data)
            return
        if kind == "command.executing":
            active = bool(data.get("active"))
            if active and self.capture and self._start_capture_loop:
                self.capture.mark_active()
            pending: tuple[InputMode, bool | None] | None = None
            with self._lock:
                self._executing_cmd = active
                # A step that runs is work from its beginning: with the real mouse the user can take over at once.
                begun = active and self.state in ("idle", "listening", "connecting", "error")
                if begun:
                    self.state = "working"
                if not active and self._pending_mode_switch is not None and self.state != "stopped":
                    pending = self._pending_mode_switch
                    self._pending_mode_switch = None
            if begun:
                self._broadcast_overlay()
            if pending is not None:
                self._apply_mode_switch(pending[0], drive_consent=pending[1])
            return
        if kind == "command.executed":
            ok, error = bool(data.get("ok", True)), str(data.get("error") or "")
            if error.startswith("screen_busy"):
                self._on_notice("busy", "")
            with self._lock:
                if ok:
                    self._error = None
                if self.state not in ("paused", "stopped"):
                    self.state = "working"
            skip_picture = data.get("verb") in ("show", "open", "app_action", "annotate", "overlay", "window_steps", "computer_status", "page_read", "type", "page_type")
            shown = None if skip_picture else (
                self.ring.at(data["picture_seq"]) if "picture_seq" in data else self.ring.newest())
            self.talk.step(str(data.get("command") or ""), ok=ok, result=error or str(data.get("result") or ""),
                           jpeg=shown.jpeg if shown is not None else None)
            if self.capture is not None:
                self.capture.mark_active()
        elif kind == "realtime.barge_in":
            if "item_id" in data:  # the user speaks, and nothing is done on the screen before their words are known
                item = str(data["item_id"] or "")
                self.talk.speech_begins(item)
                active = self._tasks()
                if item:
                    self._speech_order.setdefault(item, next(self._sequence))
                    if len(self._speech_order) > 64:
                        del self._speech_order[next(iter(self._speech_order))]
                for job in active:
                    job.hold()
        elif kind == "realtime.transcript":
            role = str(data.get("role") or "")
            self.talk.said(role, str(data.get("text") or ""), str(data.get("item_id") or ""))
            if role != "user":
                with self._lock:
                    # An answer after all.
                    self._error = None
                    if self.state == "error":
                        self.state = "listening"
        elif kind == "realtime.dealt_with":
            # What the user said was not for the work.
            for job in self._tasks():
                job.release(steered=False)
        elif kind == "realtime.late_stop":
            cutoff = self._speech_order.pop(str(data.get("item_id") or ""), 0)
            if cutoff > self._stop_before:
                self._stop_before = cutoff
                # Jobs adopted from an earlier session also predate this stop.
                earlier = [job for job in self._tasks() if self._job_order.get(job.id, 0) < cutoff]
                self._late_stopped = frozenset(job.id for job in earlier)
                for job in earlier:
                    job.stop()
        elif kind == "realtime.answered":
            self.talk.settle()
        elif kind == "realtime.silent":
            self.talk.left_unanswered()
        elif kind == "realtime.error":
            with self._lock:
                self._error = str(data.get("error") or "not_finished")
        elif kind == "realtime.idle":
            with self._lock:
                if self.state != "working":
                    return
                self.state = "listening"
            self._broadcast_overlay()
        elif kind == "realtime.reconnecting":
            self._show_link("connecting")
            self._broadcast_overlay()
        elif kind == "realtime.reconnected":
            self._show_link("listening")
            self._broadcast_overlay()
        elif kind == "realtime.failed":
            err = str(data.get("error") or "Realtime connection failed")
            with self._lock:
                self._show_link("error")
                if self.state != "stopped":
                    self._error = err
                    self._overlay_active = False
            if self._realtime is not None:
                self._untold += self._realtime.waiting_notes()
                self._show_untold()
            self._signal("session.error", error=err, reconnectable=True)
            self._broadcast_overlay()
        self._signal(kind, **data)

    @property
    def busy(self) -> bool:
        """Whether a request is being carried out, typed or spoken."""
        return self.state == "working" or self._at_work()

    def _show_link(self, state: SessionState) -> None:
        """Let the state tell of the voice connection. A pause and a step keep theirs, whatever becomes of it."""
        with self._lock:
            if self.state not in ("paused", "stopped") and not self._executing_cmd:
                self.state = state

    def _on_realtime_voice_command(self, action: str, text: str) -> None:
        self._signal("voice.command", action=action, text=text)
        if action == "pause":
            self.halt(spoken=True)
        elif action == "resume":
            self.resume()
        elif action == "stop":
            loop = self._loop
            if loop is not None and not loop.is_closed():
                loop.create_task(self.stop(reason="voice_command"))

    def halt(self, *, spoken: bool = False) -> None:
        """The user said to stop: drop what is being done and go on listening. "Go on", or anything else they say
        next, needs no button. ``spoken``: the voice session heard it and has stopped its own answer."""
        if self.state in ("stopped", "paused"):
            return
        self._stop_before = next(self._sequence)
        if self._realtime is not None and not spoken:
            self._realtime.halt()
        self.executor.release_all()
        for job in self._tasks():
            job.stop()
        with self._lock:
            self._overlay_active = False
            self.state = self._rest_state()
        self._broadcast_overlay()

    def _on_notice(self, code: str, app: str) -> None:
        """A step the user has to know about: what was not done, and why. No code: it is over."""
        if not code:
            with self._lock:
                self._notice = None
            self._signal("notice.closed")
            return
        notice = {"code": code, "app": app, "at": time.time()}
        with self._lock:
            self._notice = notice
        self._signal("notice", **notice)

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self.transport == "realtime":
            self.vision_model = await asyncio.to_thread(vision.selected_model)
        with self._lock:
            self._teardown_done = False
            self._stopped_emitted = False
        self.killswitch.reset()
        if self.capture is not None and self._start_capture_loop:
            self.capture.start()
        # A Worker that ends in the middle of a step leaves no key or button pressed.
        atexit.register(self.executor.release_all)
        if self._border:
            self._first_frame = await asyncio.to_thread(self._display_frame)
        if self._start_input_tap and not self.input_monitor.start() and host.windows():
            if self.mode == "drive":
                await self.stop(REPLACED if self._took_over else "input_monitor_unavailable")
                raise LiveControlError(_NO_INPUT_MONITOR, code="input_monitor_unavailable")
            # Esc twice is not heard either; the bar still stops it.
            self._on_notice("no_input_monitor", "")
        if self.transport == "realtime" or self._realtime_backend is not None or self.realtime_model:
            voice = self._realtime = self._voice_session(self._voice_backend())
            voice.remember(self.earlier)
            await voice.start()
            if self.killswitch.tripped or self.state == "stopped":
                await voice.close()
                raise LiveControlError("Session has stopped.", code="session_stopped", status_code=409)
            self.state = "listening"
            self._tell_untold(voice)
        else:
            self.state = "idle"
            self._show_untold()
            self._untold.clear()
        self._signal("session.started", mode=self.mode, transport=self.transport)
        self._broadcast_overlay(active=False)
        # The window that asked for the session can have closed before it could follow it.
        self._watch_for_return()

    def _voice_backend(self) -> RealtimeBackend:
        if self._realtime_backend is not None:
            return self._realtime_backend
        from .gemini_live import GeminiLiveBackend, is_gemini_realtime_model
        from .realtime import GatewayRealtimeBackend

        model = self.realtime_model or self.planner_model
        if is_gemini_realtime_model(model):
            return GeminiLiveBackend(model, mode_provider=lambda: self.mode)
        return GatewayRealtimeBackend(model)

    def _locator_model(self) -> str:
        if self.vision_model == "local":
            return ""
        return self.planner_model if self.vision_model == "auto" else self.vision_model

    def _voice_session(self, backend: RealtimeBackend) -> RealtimeLiveSession:
        from .realtime import RealtimeLiveSession

        return RealtimeLiveSession(
            backend=backend,
            ring=self.ring,
            executor=self.executor,
            killswitch=self.killswitch,
            on_event=self._on_voice_event,
            on_voice_command=self._on_realtime_voice_command,
            locator_model=self._locator_model,
            wake_capture=self.capture.mark_active if self.capture and self._start_capture_loop else None,
            elements=self.elements,
            look=self.look if self.capture is not None else None,
            on_request=self._on_request,
            on_tasks=self._manage_tasks,
            on_use_tool=self._use_tool,
            app_available=self.executor.app_available,
            job_running=self._at_work,
            background=lambda: recall.startup_context(self.conversation),
            on_recall=lambda query: recall.recall(self.conversation, query),
        )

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

    # ------------------------------------------------------------------ the work, and what is said

    def look(self) -> Frame | None:
        """A picture taken after this call."""
        return self.capture.capture_now() if self.capture is not None else None

    def newest(self) -> Frame | None:
        return self.ring.newest()

    def job_changed(self, job: jobs.Job) -> None:
        if job.model and job.model != self.planner_model and self.state != "stopped":
            # Another one was picked in the chat, or the first one broke off.
            self.set_planner_model(job.model)
        self._signal("job.changed", job=job.to_dict())

    def job_said(self, job: jobs.Job, text: str) -> None:
        if (voice := self._voice()) is not None:
            voice.progress(self._identify(job, text))

    def job_ended(self, job: jobs.Job) -> None:
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.call_soon_threadsafe(self._job_over, job)

    @staticmethod
    def _identify(job: jobs.Job, text: str) -> str:
        return f"[{job.label} #{job.id}] {text}" if job.independent else text

    def _job_over(self, job: jobs.Job) -> None:
        self._job_order.pop(job.id, None)
        call_id = self._calls.pop(job.id, "")
        result = self._identify(job, job.result)
        if job.direct:
            self.talk.step(job.direct[0], ok=job.status == "done", result=job.status)
        self._tell_result(call_id, "tool" if job.direct and job.status == "done" else job.status, result)
        if self._voice() is None and job.status != "stopped":
            if not job.direct:
                self.talk.line("assistant", result)
            self.talk.settle()
            if self.transport == "realtime":  # its voice is being connected, or has failed
                status = "tool" if job.direct and job.status == "done" else job.status
                self._untold.append(codex_voice.result_note(status, result))
        remaining = self._tasks()
        if not remaining:
            self._work_over.set()
        elif self.job is job:
            self.job = remaining[-1]
        self._signal("job.ended", job=job.to_dict())
        if remaining:
            self._signal("job.changed", job=remaining[-1].to_dict())

    async def work_ended(self) -> str:
        """Wait for the end of the work, or of the session, and say how it ended."""
        await self._work_over.wait()
        return self.job.status if self.job is not None else ""

    def _tell_result(self, call_id: str, status: str, text: str) -> None:
        if (voice := self._voice()) is not None:
            voice.finish_call(call_id, status, text)

    def _tell_untold(self, voice: RealtimeLiveSession) -> None:
        for note in self._untold:
            voice.notify_when_idle(note)
        self._untold.clear()

    def _show_untold(self) -> None:
        """Without a voice the talk shows the result that waited to be told."""
        result = self.job.result.strip() if self.job is not None and not self.job.direct else ""
        if result and any(result[:80] in note for note in self._untold) \
                and result[:80] not in (entry["text"][:80] for entry in self.talk.entries()):
            self.talk.line("assistant", result)
            self.talk.settle()

    def _voice(self) -> RealtimeLiveSession | None:
        """The live voice, while it hears and speaks."""
        return self._realtime if self._realtime is not None and not self._realtime._failed else None

    def _tasks(self) -> list[jobs.Job]:
        return jobs.manager().active(self.id)

    def _take_over(self, names: frozenset[str]) -> list[str]:
        paused = jobs.manager().take_over(self.id, names)
        for job in paused:
            self.job_changed(job)
        return [job.id for job in paused]

    def _running_job(self) -> jobs.Job | None:
        return jobs.manager().running(self.id)

    def _at_work(self) -> bool:
        return self._giving > 0 or any(not job._stopping for job in self._tasks())

    def _later(self, work: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(work)
        self._later_tasks.add(task)
        task.add_done_callback(self._later_tasks.discard)

    def _on_settled(self, entries: list[history.Entry]) -> None:
        if self._loop is not None:
            self._later(self._keep(entries))

    async def _keep(self, entries: list[history.Entry]) -> None:
        """Write what was said and done without a job into the conversation."""
        words = next((entry["text"] for entry in entries if entry["role"] == "user"), entries[0]["text"])
        try:
            async with self._order:
                history.write_exchange(await self._in_conversation(words), entries, self.id)
        except Exception:
            _log.warning("live control: what was said was not kept", exc_info=True)

    async def _in_conversation(self, first_words: str) -> str:
        """The conversation of this session, made now where there is none. One at a time (``_order``)."""
        conversation = await asyncio.to_thread(
            history.ensure_conversation, self.conversation, first_words, draft_id=self.draft_id, project_id=self.project_id,
            private=self.private)
        if conversation != self.conversation:
            self.conversation = conversation
            self.programs = self.executor.programs = ProgramRules(conversation)
            self.executor.pages.conversation = conversation
            self._signal("conversation.changed", conversation=conversation)
        return conversation

    async def _use_tool(self, args: dict, call_id: str, stopped) -> dict | None:
        """Admit one direct tool. Its worker reports back independently of later speech."""
        query = args.get("query")
        if query is not None and (not isinstance(query, str) or set(args) != {"query"} or len(query) > 200):
            return {"ok": False, "error": "expected only a search query"}
        direct = direct_tools.arguments(args) if query is None else None
        words = self._realtime.request_words() if self._realtime else ""
        order = next(self._sequence)

        def interrupted() -> bool:
            return (order < self._stop_before or self.mode == "dry-run" or self.state in ("stopped", "paused")
                    or bool(self.target_app) or self.killswitch.tripped or stopped())

        await self._watched.wait()
        if interrupted():
            return {"ok": False, "error": "interrupted or limited to a single application"}
        async with self._order:
            conversation = await self._in_conversation(words or (direct[0] if direct else query))
            if interrupted():
                return {"ok": False, "error": "interrupted"}
            if direct:
                active = self._tasks()
                if any(job.direct == direct and not job._stopping for job in active):
                    return {"ok": False, "error": "identical call already running. List current tasks."}
                job = jobs.manager().submit(text=words or direct[0], note="", live=self, conversation=conversation,
                                            label=direct[0], direct=direct)
                self.job = job
                self._job_order[job.id] = order
                self._calls[job.id] = call_id
                self._work_over.clear()
                return None
        result = await asyncio.to_thread(direct_tools.discover, conversation, query)
        return {"ok": False, "error": "interrupted"} if interrupted() else result

    async def _manage_tasks(self, args: dict[str, Any], stopped) -> dict[str, Any]:
        """Serialize admission only. The work and completion of each turn are independent."""
        action = args.get("action")
        order = next(self._sequence)

        def interrupted() -> bool:
            return (order < self._stop_before or self.killswitch.tripped or self.mode == "dry-run"
                    or self.state in ("stopped", "paused") or stopped())

        started: list[jobs.Job] = []
        try:
            if interrupted():
                raise ValueError("interrupted")
            if action == "list":
                return {"ok": True, "tasks": [job.describe() for job in self._tasks()]}
            if action != "start":
                job = task_control.control(self._tasks(), args)
                self._signal("job.changed", job=job.to_dict())
                return {"ok": True, "task": job.describe()}
            if self.target_app:
                raise ValueError("parallel work unavailable when limited to one application")
            await self._watched.wait()
            if interrupted():
                raise ValueError("interrupted")
            async with self._order:
                instructions = task_control.batch(args.get("tasks"), self._tasks())
                names = [await asyncio.to_thread(jobs._app_names, task.app) if task.app else frozenset()
                         for task in instructions]
                if any(a & b for i, a in enumerate(names) for b in names[:i]):
                    raise ValueError("two tasks refer to the same app")
                if interrupted():
                    raise ValueError("interrupted")
                conversation = await self._in_conversation(instructions[0].prompt)
                if interrupted():
                    raise ValueError("interrupted")
                started = jobs.manager().start_tasks(self, conversation, instructions, names)
                self.job = started[-1]
                self._work_over.clear()
                for job in started:
                    self._job_order[job.id] = order
                    self._signal("job.changed", job=job.to_dict())
                self.talk.take_request()
                return {"ok": True, "tasks": [job.describe() for job in started]}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:300], "started": [job.describe() for job in started],
                    "tasks": [job.describe() for job in self._tasks()]}

    def _on_request(self, prompt: str, call_id: str) -> tuple[str, str]:
        """What the voice model passes on, in the user's own words where they are written down."""
        active = [job for job in self._tasks() if not job._stopping]
        if len(active) > 1 or any(job.direct for job in active):
            return "refused", "Choose a task with manage_tasks update, or use start for a new task."
        words = self._realtime.request_words() or prompt
        note = codex_voice.delegation(prompt, self._realtime.take_transcript())
        self.talk.take_request()
        steers = self._at_work()
        self._later(self._give(words, note, "" if steers else call_id, order=next(self._sequence),
                               addressed=active[0] if active else None))
        return ("steered" if steers else "started"), ""

    async def _give(self, words: str, note: str, call_id: str = "", *, order: int | None = None,
                    addressed: jobs.Job | None = None) -> str:
        """Give the words to the work that goes on, or start it: "steered", "started", or "stopped" when the user has
        said to stop meanwhile, or "failed"."""
        if order is None:
            order = next(self._sequence)
        self._giving += 1
        try:
            async with self._order:
                conversation = await self._in_conversation(words)
                if self.transport != "realtime" and self.capture is not None and self._running_job() is None:
                    await asyncio.to_thread(self.look)
                if order < self._stop_before:
                    self._tell_result(call_id, "stopped", "")
                    return "stopped"
                active = [job for job in self._tasks() if not job._stopping]
                if not active and addressed is not None and addressed.id in self._late_stopped:
                    addressed = None  # the request follows a delayed stop and starts as new work
                if (len(active) > 1 or (addressed is not None and (not active or active[0] is not addressed))
                        or any(job.direct for job in active)):
                    self._tell_result(call_id, "failed", "Choose a task to update.")
                    return "ambiguous"
                job = active[0] if active else None
                if job is not None and job.steer(words):
                    job.release(steered=True)
                    return "steered"
                self.job = jobs.manager().submit(text=words, note=note, live=self, conversation=conversation)
                self._job_order[self.job.id] = order
                self._calls[self.job.id] = call_id
                self._work_over.clear()
                return "started"
        except Exception as exc:
            _log.warning("live control: a request was not started", exc_info=True)
            self._error = str(exc)
            self._tell_result(call_id, "failed", str(exc))
            return "failed"
        finally:
            self._giving -= 1

    def said(self) -> list[dict[str, str]]:
        """The talk so far, for a session that takes the place of this one."""
        return self._realtime.said() if self._realtime is not None else list(self.earlier)

    def take_over(self, before: LiveControlSession) -> None:
        """Go on with the talk and the work of a session whose microphone was switched. On the loop, before ``start``:
        the work can end while the voice is being connected."""
        self._loop, self._took_over = asyncio.get_running_loop(), True
        self.earlier = before.said()
        self.talk, self.talk.on_settled = before.talk, self._on_settled
        self.job, self._untold = before.job, before._untold
        self.private = self.private or before.private
        jobs.manager().adopt(before.id, self.id)

    def give_back(self, before: LiveControlSession) -> None:
        """This one did not start: the work waits for another that takes the place of ``before``."""
        jobs.manager().adopt(self.id, before.id)
        self._end_work_later(before.id)

    @staticmethod
    def _end_work_later(live_id: str) -> None:
        """Unless a session goes on with it."""
        asyncio.get_running_loop().call_later(UNWATCHED_SECONDS, jobs.manager().session_ended, live_id)

    async def submit_utterance(self, text: str, *, spoken: bool = False) -> dict[str, Any]:
        """Take an instruction. Typed text ends a pause; overheard speech (``spoken``) does not."""
        cleaned = (text or "").strip()
        if not cleaned:
            return {"accepted": False, "reason": "empty"}
        if self.state == "stopped":
            raise LiveControlError("Session has stopped.", code="session_stopped", status_code=409)

        voice_cmd = match_voice_command(cleaned)
        if voice_cmd == "pause":
            self.halt()
            self._signal("voice.command", action="pause", text=cleaned)
            return {"accepted": True, "action": "halted", "voice_command": "pause"}
        if voice_cmd == "resume" and self.state == "paused":
            self._signal("voice.command", action="resume", text=cleaned)
            self.resume()
            return {"accepted": True, "action": "resumed", "voice_command": "resume"}
        if voice_cmd == "stop":
            self._signal("voice.command", action="stop", text=cleaned)
            await self.stop(reason="voice_command")
            return {"accepted": True, "action": "stopped", "voice_command": "stop"}
        if self.state == "paused" and spoken:
            return {"accepted": False, "reason": "paused"}

        for_me, prob = await self._passes_ambient_filter(cleaned)
        if not for_me:
            return {"accepted": False, "reason": "not_for_me", "probability": prob}
        held = await asyncio.to_thread(host.screen_held)
        if held:
            raise LiveControlError(held, code="screen_held", status_code=409)
        voice = self._voice()
        if self.mode == "dry-run" and voice is None:
            raise LiveControlError("Guide mode answers by live voice, which is not connected.", code="guide_needs_voice")
        if self.state == "paused":
            if spoken:
                return {"accepted": False, "reason": "paused"}  # the user paused it meanwhile
            self.resume(tell=False)
        with self._lock:
            self._notice = None
            self._error = None
        if voice is not None:
            voice.accept()
        self.talk.line("user", cleaned)
        if self.mode == "dry-run":
            voice.notify_when_idle(cleaned)
            return {"accepted": True, "action": "answered"}
        active = self._tasks()
        control = task_control.explicit(cleaned, active)
        if not control:
            control = task_control.parallel(cleaned)
        if control:
            result = await self._manage_tasks(control, lambda: False)
            rows = result.get("tasks", [result.get("task")])
            message = result.get("error") or ", ".join(
                f"{row['label']} ({row['id']}) {row['status']}" for row in rows if row) or language.tr(
                    "No active tasks.", "没有正在进行的任务。")
            self.talk.line("assistant", message)
            self.talk.settle()
            if voice is not None:
                voice.tell(codex_voice.backend_text(message))
            return {"accepted": result["ok"], "action": control["action"], **result}
        if len(active) > 1 or any(job.direct for job in active):
            return {"accepted": False, "reason": "ambiguous_task", "tasks": [job.describe() for job in active]}
        self.talk.take_request()
        if voice is not None:
            voice.tell(codex_voice.backend_text(f"The user typed this, and it is being worked on: {cleaned}"))
        action = await self._give(cleaned, "", addressed=active[0] if active else None)
        if action == "failed":
            raise LiveControlError(self._error or "The request could not be started.", code="not_started", status_code=500)
        return {"accepted": action in ("started", "steered"), "action": action}

    def feed_realtime_audio(self, pcm: bytes) -> None:
        if self._realtime is not None and not self.killswitch.tripped and self.state != "stopped":
            self._realtime.feed_audio(pcm)

    def _apply_mode_switch(self, mode: InputMode, *, drive_consent: bool | None = None) -> None:
        try:
            self.executor.set_mode(mode, drive_consent=drive_consent)
        except ValueError as exc:
            raise LiveControlError(str(exc), code="drive_consent_required", status_code=400) from exc
        self.mode = mode
        if drive_consent is not None:
            self.drive_consent = drive_consent
        if mode in ("dry-run", "background"):
            from .service import remember_mode
            remember_mode(mode)
        if mode == "dry-run":
            self._stop_before = next(self._sequence)
            for job in self._tasks():
                job.stop()  # Guide mode operates nothing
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

    def pause(self, reason: str = "user") -> None:
        if self.state == "stopped":
            return
        with self._lock:
            self.state = "paused"
            self._paused_by = reason
        self._stop_before = next(self._sequence)
        self.executor.release_all()
        if self._realtime is not None:
            self._realtime.pause()
        if (job := self._running_job()) is not None:
            if not job._stopping:
                self._paused_job = job
            jobs.manager().session_ended(self.id)
        self._broadcast_overlay()

    async def reconnect(self) -> dict[str, Any]:
        """Manually reconnect a realtime session after repeated automatic reconnect failure."""
        if self.state == "stopped" or self.killswitch.tripped:
            raise LiveControlError("Session has stopped.", code="session_stopped", status_code=409)
        if self.transport != "realtime":
            raise LiveControlError("Only realtime sessions can reconnect.", code="invalid_transport", status_code=400)
        joined = self._reconnect_lock.locked()
        async with self._reconnect_lock:
            if joined and self._realtime is not None and not self.voice_failed:
                return self.snapshot()  # another caller has just done it
            return await self._replace_realtime(self._realtime)

    async def _replace_realtime(self, old: RealtimeLiveSession | None) -> dict[str, Any]:
        self._realtime = None
        if old is not None:
            self._untold += old.waiting_notes()
            await old.close()
        with self._lock:
            self._show_link("connecting")
            self._error = None
        self._broadcast_overlay()
        backend = old.backend if old is not None else self._voice_backend()
        rt = self._voice_session(backend)
        if old is not None:
            rt.remember(old.said())
        try:
            await rt.start()
        except Exception as exc:
            rt._failed = True
            with self._lock:
                if self.state != "stopped":
                    self._realtime = rt
                    self._show_link("error")
                    self._error = str(exc)
            self._broadcast_overlay()
            raise
        with self._lock:
            stopped = self.state == "stopped" or self.killswitch.tripped
            paused = self.state == "paused"
            if not stopped:
                self._realtime = rt
                self._show_link("listening")
        if stopped:
            await rt.close()
            raise LiveControlError("Session has stopped.", code="session_stopped", status_code=409)
        if paused:
            rt.pause()
        self._tell_untold(rt)
        self._signal("realtime.reconnected", attempt=0)
        self._broadcast_overlay()
        return self.snapshot()

    def _rest_state(self) -> SessionState:
        """The state while no task runs; a voice connection that has failed hears nothing."""
        return "listening" if self._realtime is not None and not self._realtime._failed else "idle"

    def resume(self, *, tell: bool = True) -> None:
        """End a pause. The work that it stopped goes on, except where an instruction follows (``tell``)."""
        if self.state == "stopped":
            return
        with self._lock:
            self.state = self._rest_state()
            self._paused_by = ""
        job, self._paused_job = self._paused_job, None
        cut_off = tell and job is not None and job._stopping and self.mode != "dry-run"
        jobs.manager().session_returned(self.id)
        if self._realtime is not None:
            self._realtime.resume(tell=tell and not self._at_work())
        if cut_off and self._voice() is None and self._loop is not None:
            with language.speaking(language.of_text(job.text)):
                self._later(self._give(language.tr("Go on.", "继续。"), _GO_ON, order=next(self._sequence)))
        self._broadcast_overlay()

    async def stop(self, reason: str = "stopped") -> None:
        async with self._stop_lock:
            emit_stopped = False
            with self._lock:
                self._stop_in_progress = True
            try:
                self.killswitch.trip(reason)
                self.executor.release_all()
                self._cancel_annotation_timer()
                self._cancel_unwatched_timer()
                self._watched.set()
                if self._realtime is not None:
                    rt = self._realtime
                    self.earlier = rt.said()
                    self._untold += rt.waiting_notes()
                    self._realtime = None
                    await rt.close()
                self._work_over.set()
                self.talk.settle(final=True)
                # The session that takes the place of this one goes on in the conversation they make.
                await asyncio.gather(*self._later_tasks, return_exceptions=True)
                if reason == REPLACED:
                    self._end_work_later(self.id)
                if self.capture is not None:
                    # ScreenStream.stop joins the capture thread, which may still be inside a system call.
                    await asyncio.to_thread(self.capture.stop)
                self.input_monitor.stop()
                atexit.unregister(self.executor.release_all)
                self.elements.close()
                if self.executor.pages is not None:
                    self.executor.pages.close()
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
        self._cancel_annotation_timer()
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
            self._teardown_done = self._realtime is None
        self._broadcast_overlay(active=False)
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

    @property
    def voice_failed(self) -> bool:
        """The live voice connection has ended for good; ``reconnect`` opens another."""
        rt = self._realtime
        return self.state != "stopped" and rt is not None and rt._failed

    def snapshot(self) -> dict[str, Any]:
        anns = self._prune_annotations()
        with self._lock:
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
                "vision_model": self._locator_model() or "local",
                "talk": self.talk.entries(),
                "conversation": self.conversation,
                "job": self.job.to_dict() if self.job is not None else None,
                "tasks": [task.describe() for task in self._tasks()],
                "error": self._error,
                "reconnectable": self.voice_failed,
                "annotations": anns,
                "paused_by": self._paused_by,
                "notice": dict(self._notice) if self._notice is not None else None,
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
