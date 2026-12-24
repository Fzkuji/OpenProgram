"""Mode-scoped command executor (dry-run, background, drive) for Live Control."""
from __future__ import annotations

import asyncio
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass, field
import logging
import os
import threading
import time
from typing import Any, Awaitable, Callable, Literal

from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.protected_bundles import (
    hidden_from_capture,
)
from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import MacScreen
from openprogram.programs.tools.computer_use.computer_use.routing import locks

from . import own_page
from .commands import MUTATING, Command, CoordinateSpace, to_frame_pixels
from .elements import ElementTracker, ResolvedTarget
from .frames import Frame, crop_jpeg
from .killswitch import LIVE_CONTROL_EVENT_TAG
from .macos_capture import read_refused_apps
from .programs import Program, ProgramApprovals

_log = logging.getLogger(__name__)

InputMode = Literal["dry-run", "background", "drive"]
LOCK_WAIT_SECONDS = 3.0
# A key or a button that is held stays down between steps. It is let go this long after the last step, and at the
# latest this long after it was pressed: a model that forgot it would change what the user types and clicks.
HOLD_IDLE_SECONDS = 30.0
HOLD_LONGEST_SECONDS = 300.0
_SCREEN_BUSY_ERROR = "screen_busy: another agent is operating this; nothing was sent"


class _Stopped(Exception):
    """Pause, stop or a mode change came while the step waited; nothing was sent."""


_MODIFIER_FLAGS: dict[str, int] = {
    "shift": 0x20000,
    "ctrl": 0x40000,
    "opt": 0x80000,
    "cmd": 0x100000,
}


@dataclass
class ExecResult:
    ok: bool
    via: str
    error: str | None = None
    cursor: tuple[float, float] | None = None
    annotation: dict[str, Any] | None = None
    spoken: str | None = None
    done_summary: str | None = None
    inspect_rect: tuple[int, int, int, int] | None = None
    inspect_jpeg: bytes | None = None
    observed: dict[str, Any] = field(default_factory=dict)
    needs_drive: bool = False


def _norm_key(key: str) -> str:
    return {
        "cmd": "super",
        "ctrl": "control",
        "opt": "alt",
        "return": "Return",
        "escape": "Escape",
        "page_up": "Page_Up",
        "page_down": "Page_Down",
    }.get(key, key)


def _chord_string(keys: list[str]) -> str:
    return "+".join(_norm_key(k) for k in keys)


def _cg_module():
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _Frameworks

    _, _, cg, _ = _Frameworks.get()
    return cg


def _is_protected_bundle(
    bundle: str,
    pid: int | None = None,
    name: str = "",
    *,
    refused: frozenset[str] = frozenset(),
) -> bool:
    if pid is not None and pid == os.getpid():
        return True
    return hidden_from_capture(bundle, name, refused=refused)


def _select_target_window_row(
    rows: list[dict[str, Any]],
    pid: int,
    cursor: tuple[float, float] | None,
) -> dict[str, Any] | None:
    """Pick the topmost layer-0 on-screen window of ``pid`` containing ``cursor`` (or first layer-0 window)."""
    candidates: list[dict[str, Any]] = []
    for row in rows:
        if int(row.get("kCGWindowOwnerPID", -1)) != pid:
            continue
        if int(row.get("kCGWindowLayer", 0) or 0) != 0:
            continue
        if float(row.get("kCGWindowAlpha", 1) or 0) <= 0:
            continue
        bounds = row.get("kCGWindowBounds") or {}
        if float(bounds.get("Width", 0) or 0) <= 0 or float(bounds.get("Height", 0) or 0) <= 0:
            continue
        candidates.append(row)
    if not candidates:
        return None
    if cursor is not None:
        cx, cy = cursor
        for row in candidates:
            bounds = row.get("kCGWindowBounds") or {}
            bx, by = float(bounds.get("X", 0) or 0), float(bounds.get("Y", 0) or 0)
            bw, bh = float(bounds.get("Width", 0) or 0), float(bounds.get("Height", 0) or 0)
            if bx <= cx < bx + bw and by <= cy < by + bh:
                return row
    return candidates[0]


class LiveExecutor:
    """Executes parsed Live Control commands in ``dry-run``, ``background``, or ``drive`` mode."""

    def __init__(
        self,
        *,
        mode: InputMode = "dry-run",
        target_app: str | None = None,
        drive_consent: bool = False,
        space: CoordinateSpace = "pixels",
        on_cue: Callable[[str, tuple[float, float], str], None] | None = None,
        on_annotation: Callable[[dict[str, Any]], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        refused: frozenset[str] | None = None,
        elements: ElementTracker | None = None,
    ) -> None:
        if mode == "drive" and not drive_consent:
            raise ValueError("drive mode requires explicit drive_consent=True")
        self.mode: InputMode = mode
        self.target_app = target_app
        self.drive_consent = drive_consent
        self.space: CoordinateSpace = space
        self.on_cue = on_cue
        self.on_annotation = on_annotation
        self._should_stop: Callable[[], bool] = should_stop or (lambda: False)
        self.refused: frozenset[str] = read_refused_apps() if refused is None else frozenset(refused)
        self.elements: ElementTracker | None = elements
        self.held: set[str] = set()
        self._held_lock_guard = threading.Lock()
        self._held_stack: ExitStack | None = None
        self._epoch: int = 0
        # The hold limit: when the first of ``held`` went down, when the last step ended, how many steps are being
        # sent, the pending check, and what the limit let go of, until the model has been told.
        self._held_since = 0.0
        self._last_step = 0.0
        self._sending = 0
        self._hold_check: asyncio.TimerHandle | None = None
        self.let_go = ""
        self.on_holds_ended: Callable[[], None] | None = None
        # Set by the session: which programs may be operated, the question about one, what the user is told,
        # and for how long the mouse and the keyboard have not been used.
        self.programs: ProgramApprovals | None = None
        self.ask_program: Callable[[Program], Awaitable[bool]] | None = None
        self.on_notice: Callable[[str, str], None] | None = None
        self.quiet_seconds: Callable[[], float] = lambda: float("inf")
        # Returns while a window shows the session; a step is not sent before.
        self.watched: Callable[[], Awaitable[Any]] | None = None
        self._open_screen()
        self._last_pid: int | None = None
        self._last_window_id: int | None = None
        self._last_cursor: tuple[float, float] | None = None
        self._pending_inspect_jpeg: bytes | None = None
        self._pending_inspect_rect: tuple[int, int, int, int] | None = None

    def _open_screen(self) -> None:
        self._screen = MacScreen(event_tag=LIVE_CONTROL_EVENT_TAG)
        self._screen._cg_provider = lambda: _cg_module()

    def _notice(self, code: str, app: str = "") -> None:
        if self.on_notice is not None:
            self.on_notice(code, app)

    def _program_for(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None) -> Program | None:
        """The program a step would operate, for the question asked before the first one; None to let the step
        itself say why it is refused."""
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend

        screen = screen_backend()
        if self.target_app:
            return Program(0, self.target_app, self.target_app)
        owner = None
        if "ref" in cmd.args:
            window = self.elements.peek_window() if self.elements is not None else None
            if window is None or self._is_protected(window.bundle, window.pid, window.app_name):
                return None
            return Program(window.pid, window.app_name or window.bundle, f"pid:{window.pid}", (window.bundle,))
        if cursor is not None:
            owner = screen.owner_at(cursor)
        elif self.mode != "drive" and self._last_pid is not None and hasattr(screen, "_owner"):
            owner = screen._owner(self._last_pid)
        else:
            owner = screen.front()
        if owner is None or owner.own or self._is_protected(owner.bundle, owner.pid, owner.name):
            return None
        if own_page.mac_page_at(cursor, owner) if cursor is not None else (
                self.mode == "drive" and own_page.mac_page_in_use(owner)):
            return None
        return Program(owner.pid, owner.name or owner.bundle, f"pid:{owner.pid}", (owner.bundle,))

    async def _program_refused(self, cmd: Command, frame: Frame | None,
                               cursor: tuple[float, float] | None) -> ExecResult | None:
        """Ask before the first step in a program; the refusal when the user or a rule does not allow it."""
        if self.programs is None or self.ask_program is None or cmd.verb not in MUTATING or cmd.verb == "release":
            return None
        places = [cursor]
        if cmd.verb == "drag":
            # What is dragged can be let go in another program.
            places.append(self._map_point(cmd.args["x2"], cmd.args["y2"], frame))
        for place in places:
            refused = await self._place_refused(cmd, frame, place)
            if refused is not None:
                return refused
        return None

    async def _place_refused(self, cmd: Command, frame: Frame | None,
                             cursor: tuple[float, float] | None) -> ExecResult | None:
        epoch = self._epoch
        program = await asyncio.to_thread(self._program_for, cmd, frame, cursor)
        if program is None or self.programs is None or self.ask_program is None:
            return None
        decision = await asyncio.to_thread(self.programs.decide, program)
        if decision == "ask":
            decision = "allow" if await self.ask_program(program) else "deny"
        if self.let_go and not self._should_stop():
            # The question took longer than the keys may be held.
            return self._hold_ended()
        if self._epoch != epoch or self._should_stop():
            return ExecResult(ok=False, via="permission", error="stopped", cursor=cursor)
        if decision == "allow":
            return None
        self._notice("not_allowed", program.name)
        return ExecResult(ok=False, via="permission", cursor=cursor,
                          error=f"refused: the user has not allowed operating {program.name}")

    def _drive_screen(self, probe: Any) -> MacScreen:
        screen = self._screen
        if not isinstance(probe, MacScreen):
            lock = getattr(probe, "_lock", None)
            if lock is not None:
                screen._lock = lock
            ptr = getattr(probe, "pointer", None)
            screen._pointer_provider = ptr if callable(ptr) else None
        else:
            screen._pointer_provider = None
        screen._cg_provider = lambda: _cg_module()
        return screen

    def _hold(
        self,
        wanted: locks.Locks,
        *,
        epoch: int | None = None,
        mode: InputMode | None = None,
    ):
        def cancelled() -> None:
            if self._should_stop():
                raise _Stopped()
            if epoch is not None and self._epoch != epoch:
                raise _Stopped()
            if mode is not None and self.mode != mode:
                raise _Stopped()

        return locks.held(wanted, cancelled=cancelled, seconds=LOCK_WAIT_SECONDS)

    @staticmethod
    def _app_lock_key(comp: Any, pid: int) -> str:
        resolve = getattr(comp, "app_key", None)
        if callable(resolve):
            try:
                key = str(resolve(f"pid:{pid}") or "").strip().lower()
                if key:
                    return key
            except Exception as exc:
                _log.debug("app_key lookup failed (%s); falling back to pid", type(exc).__name__)
        return f"pid:{pid}"

    @staticmethod
    def _uses_clipboard(cmd: Command, held: set[str]) -> bool:
        if cmd.verb != "press":
            return False
        raw_keys = [str(k).strip().lower() for k in (cmd.args.get("keys") or ())]
        all_keys = {
            "cmd" if k in ("cmd", "command", "super") else k
            for k in (*raw_keys, *(h.lower() for h in held if h != "mouse"))
        }
        return "cmd" in all_keys and bool(all_keys & {"c", "x", "v"})

    def _drop_held_lock_if_idle(self) -> None:
        stack: ExitStack | None = None
        with self._held_lock_guard:
            if not self.held:
                stack = self._held_stack
                self._held_stack = None
        if stack is not None:
            stack.close()

    def set_mode(self, mode: InputMode, *, drive_consent: bool | None = None) -> None:
        if drive_consent is not None:
            self.drive_consent = drive_consent
        if mode == "drive" and not self.drive_consent:
            raise ValueError("drive mode requires explicit drive_consent=True")
        self.release_all()
        self.mode = mode

    def consume_pending_inspect(self) -> tuple[bytes, tuple[int, int, int, int]] | None:
        jpeg = self._pending_inspect_jpeg
        rect = self._pending_inspect_rect
        self._pending_inspect_jpeg = None
        self._pending_inspect_rect = None
        if jpeg is not None and rect is not None:
            return jpeg, rect
        return None

    def _held_modifier_flags(self) -> int:
        flags = 0
        for key in self.held:
            flags |= _MODIFIER_FLAGS.get(key, 0)
        return flags

    def _map_point(self, x: float, y: float, frame: Frame | None) -> tuple[float, float]:
        if frame is None:
            return float(x), float(y)
        px, py = to_frame_pixels(x, y, frame.width, frame.height, self.space)
        return frame.to_screen_point(px, py)

    def _scroll_deltas(self, cmd: Command, frame: Frame | None) -> tuple[float, float]:
        dx, dy = float(cmd.args["dx"]), float(cmd.args["dy"])
        if frame is not None:
            return to_frame_pixels(dx, dy, frame.width, frame.height, self.space)
        return dx, dy

    def _emit_cue(self, app_name: str, point: tuple[float, float], action: str) -> None:
        if self.on_cue is not None:
            self.on_cue(app_name, point, action)

    def _resolve_ref_target(self, ref: str, frame: Frame | None) -> ResolvedTarget:
        if self.elements is None:
            return ResolvedTarget(ok=False, ref=str(ref), error="target_changed")
        return self.elements.resolve_ref(ref, frame)

    def _make_ref_annotation(self, cmd: Command, resolved: ResolvedTarget) -> dict[str, Any]:
        assert resolved.screen_point is not None
        if resolved.screen_frame is not None and resolved.screen_frame[2] > 0 and resolved.screen_frame[3] > 0:
            x, y, w, h = resolved.screen_frame
        else:
            x, y = resolved.screen_point
            w, h = 0.0, 0.0
        ann = {
            "x": x,
            "y": y,
            "width": w,
            "height": h,
            "label": str(cmd.args.get("label") or "")[:160],
            "kind": "box" if w > 0 and h > 0 else "pin",
            "at": time.time(),
            "ref": resolved.ref,
        }
        if self.on_annotation is not None:
            self.on_annotation(ann)
        return ann

    def _scale_dims(self, w: float, h: float, frame: Frame | None) -> tuple[float, float]:
        if frame is not None and (w or h):
            px_w, px_h = to_frame_pixels(w, h, frame.width, frame.height, self.space)
            scale = frame.scale if frame.scale > 0 else 1.0
            return px_w / scale, px_h / scale
        return w, h

    def _frame_center(self, frame: Frame | None) -> tuple[float, float]:
        if frame is not None:
            return frame.to_screen_point(frame.width / 2.0, frame.height / 2.0)
        return 640.0, 400.0

    def _make_overlay(self, cmd: Command, frame: Frame | None, resolved: ResolvedTarget | None = None) -> dict[str, Any]:
        args = cmd.args
        op = str(args.get("op") or "upsert")
        payload: dict[str, Any] = {"op": op, "persistent": True, "at": time.time()}
        if "id" in args:
            payload["id"] = str(args["id"])
        if op in ("clear", "remove"):
            if self.on_annotation is not None:
                self.on_annotation(payload)
            return payload

        if "kind" in args:
            payload["kind"] = str(args["kind"])
        if resolved is not None and resolved.screen_point is not None:
            if resolved.screen_frame is not None and resolved.screen_frame[2] > 0 and resolved.screen_frame[3] > 0:
                rx, ry, rw, rh = resolved.screen_frame
                if payload.get("kind") == "circle":
                    rad = max(16.0, max(rw, rh) / 2.0 + 8.0)
                    payload.update({"x": rx + rw / 2.0, "y": ry + rh / 2.0, "width": rad * 2.0, "height": rad * 2.0})
                else:
                    payload.update({"x": rx, "y": ry, "width": rw, "height": rh})
            else:
                payload.update({"x": resolved.screen_point[0], "y": resolved.screen_point[1]})
            payload["ref"] = resolved.ref
        else:
            if args.get("center"):
                cx, cy = self._frame_center(frame)
                payload["x"] = cx
                payload["y"] = cy
                payload["anchor"] = "center"
            elif "x" in args and "y" in args:
                px, py = self._map_point(float(args["x"]), float(args["y"]), frame)
                payload["x"] = px
                payload["y"] = py
            elif "x" in args:
                px, _ = self._map_point(float(args["x"]), 0.0, frame)
                payload["x"] = px
            elif "y" in args:
                _, py = self._map_point(0.0, float(args["y"]), frame)
                payload["y"] = py

            if "x2" in args and "y2" in args:
                px2, py2 = self._map_point(float(args["x2"]), float(args["y2"]), frame)
                payload["x2"] = px2
                payload["y2"] = py2

            if "r" in args:
                rw, _ = self._scale_dims(float(args["r"]) * 2.0, 0.0, frame)
                payload["width"] = max(16.0, rw)
                payload["height"] = max(16.0, rw)
            else:
                if "w" in args or "h" in args:
                    sw, sh = self._scale_dims(float(args.get("w") or 0.0), float(args.get("h") or 0.0), frame)
                    if "w" in args:
                        payload["width"] = max(0.0, sw)
                    if "h" in args:
                        payload["height"] = max(0.0, sh)

        for key in ("text", "label", "title", "color", "bg", "fontSize", "weight", "opacity", "scale"):
            if key in args and args[key] is not None:
                payload[key] = args[key]

        if self.on_annotation is not None:
            self.on_annotation(payload)
        return payload

    def _make_annotation(self, cmd: Command, frame: Frame | None) -> dict[str, Any]:
        pt = self._map_point(float(cmd.args["x"]), float(cmd.args["y"]), frame)
        w = float(cmd.args.get("w") or 0)
        h = float(cmd.args.get("h") or 0)
        if frame is not None and (w or h):
            px_w, px_h = to_frame_pixels(w, h, frame.width, frame.height, self.space)
            scale = frame.scale if frame.scale > 0 else 1.0
            w, h = px_w / scale, px_h / scale
        ann = {
            "x": pt[0],
            "y": pt[1],
            "width": w,
            "height": h,
            "label": str(cmd.args.get("label") or "")[:160],
            "kind": "box" if w > 0 and h > 0 else "pin",
            "at": time.time(),
        }
        if self.on_annotation is not None:
            self.on_annotation(ann)
        return ann

    def release_all(self) -> None:
        """Abort active HID loops, release all depressed inputs, and drop held locks without blocking."""
        self.let_go = ""
        with self._held_lock_guard:
            self._epoch += 1
            self.held.clear()
            held_stack = self._held_stack
            self._held_stack = None

        try:
            self._screen.release_all()
        finally:
            if held_stack is not None:
                held_stack.close()

    def _check_holds(self) -> None:
        """Let go of what is held once its time is over; otherwise look again when it will be."""
        if self._hold_check is not None:
            self._hold_check.cancel()
            self._hold_check = None
        if not self.held:
            return
        wait = min(self._last_step + HOLD_IDLE_SECONDS, self._held_since + HOLD_LONGEST_SECONDS) - time.monotonic()
        if self._sending or wait > 0:
            # A step that is being sent ends first.
            self._hold_check = asyncio.get_running_loop().call_later(max(wait, 0.5), self._check_holds)
            return
        held = ", ".join(sorted(self.held))
        self.release_all()
        self.let_go = held
        if self.on_holds_ended is not None:
            self.on_holds_ended()
        if self.mode != "dry-run":
            self._notice("hold_ended", held)

    def _hold_ended(self) -> ExecResult:
        """Tell the model once that the keys it means to use with a step are up."""
        let_go, self.let_go = self.let_go, ""
        return ExecResult(ok=False, via="hold", error=(
            f"hold_ended: {let_go} was held for too long and has been let go; nothing was sent. Hold it again if this "
            "step needs it"))

    async def execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        """Carry out one command; a key or a button it leaves held is let go after a time."""
        if cmd.verb in ("hold", "release"):
            self.let_go = ""
        elif cmd.verb in MUTATING and self.let_go:
            return self._hold_ended()
        held_before = bool(self.held)
        try:
            return await self._execute(cmd, frame)
        finally:
            self._last_step = time.monotonic()
            if not held_before:
                self._held_since = self._last_step
            self._check_holds()

    async def _execute(self, cmd: Command, frame: Frame | None) -> ExecResult:
        verb = cmd.verb
        if verb == "wait":
            await asyncio.sleep(cmd.args["ms"] / 1000.0)
            return ExecResult(ok=True, via="wait")
        if verb == "say":
            return ExecResult(ok=True, via="say", spoken=cmd.args["text"])
        if verb == "note":
            return ExecResult(ok=True, via="note", observed={"note": cmd.args["text"]})
        if verb == "done":
            return ExecResult(ok=True, via="done", done_summary=cmd.args["text"])
        if verb == "annotate":
            if "ref" in cmd.args:
                resolved = await asyncio.to_thread(self._resolve_ref_target, str(cmd.args["ref"]), frame)
                if not resolved.ok or resolved.screen_point is None:
                    return ExecResult(ok=False, via="annotate", error=resolved.error or "target_changed")
                ann = self._make_ref_annotation(cmd, resolved)
                return ExecResult(ok=True, via="annotate", cursor=resolved.screen_point, annotation=ann)
            ann = self._make_annotation(cmd, frame)
            return ExecResult(ok=True, via="annotate", cursor=(ann["x"], ann["y"]), annotation=ann)
        if verb == "overlay":
            resolved = None
            if "ref" in cmd.args:
                resolved = await asyncio.to_thread(self._resolve_ref_target, str(cmd.args["ref"]), frame)
                if not resolved.ok or resolved.screen_point is None:
                    return ExecResult(ok=False, via="overlay", error=resolved.error or "target_changed")
            ann = self._make_overlay(cmd, frame, resolved=resolved)
            pt = (float(ann["x"]), float(ann["y"])) if "x" in ann and "y" in ann else None
            return ExecResult(ok=True, via="overlay", cursor=pt, annotation=ann)
        if verb == "inspect":
            if frame is None:
                return ExecResult(ok=False, via="none", error="no_frame")
            x, y = to_frame_pixels(cmd.args["x"], cmd.args["y"], frame.width, frame.height, self.space)
            w, h = to_frame_pixels(cmd.args["w"], cmd.args["h"], frame.width, frame.height, self.space)
            ix = max(0, min(max(0, frame.width - 1), int(round(x))))
            iy = max(0, min(max(0, frame.height - 1), int(round(y))))
            iw = max(1, min(max(1, frame.width - ix), int(round(w))))
            ih = max(1, min(max(1, frame.height - iy), int(round(h))))
            rect = (ix, iy, iw, ih)
            cropped = crop_jpeg(frame.jpeg, rect) or frame.jpeg
            self._pending_inspect_jpeg = cropped
            self._pending_inspect_rect = rect
            return ExecResult(ok=True, via="inspect", inspect_rect=rect, inspect_jpeg=cropped)

        cursor: tuple[float, float] | None = None
        if "x" in cmd.args and "y" in cmd.args:
            cursor = self._map_point(cmd.args["x"], cmd.args["y"], frame)
        elif "x1" in cmd.args and "y1" in cmd.args:
            cursor = self._map_point(cmd.args["x1"], cmd.args["y1"], frame)

        if cursor is not None:
            self._last_cursor = cursor
            self._emit_cue(self.target_app or "Desktop", cursor, verb)

        if self.mode == "dry-run":
            if "ref" in cmd.args:
                resolved = await asyncio.to_thread(self._resolve_ref_target, str(cmd.args["ref"]), frame)
                if not resolved.ok or resolved.screen_point is None:
                    return ExecResult(ok=False, via="dry-run", error=resolved.error or "target_changed")
                cursor = resolved.screen_point
                self._last_cursor = cursor
                self._emit_cue(self.target_app or "Desktop", cursor, verb)
                return ExecResult(
                    ok=True,
                    via="dry-run",
                    cursor=cursor,
                    observed={"ref": resolved.ref, "label": resolved.label},
                )
            if verb == "hold":
                self.held.add(str(cmd.args["key"]))
            elif verb == "release":
                if cmd.args["key"] == "all":
                    self.held.clear()
                else:
                    self.held.discard(str(cmd.args["key"]))
            return ExecResult(ok=True, via="dry-run", cursor=cursor)

        if self.watched is not None:
            await self.watched()
        if self.mode == "drive" and verb == "hold" and cmd.args["key"] == "mouse" and cursor is None:
            # The button goes down where the pointer is, so that place is the one to check.
            cursor = await asyncio.to_thread(self._pointer)
        refused = await self._program_refused(cmd, frame, cursor)
        if refused is not None:
            return refused
        if self.let_go:
            return self._hold_ended()
        self._sending += 1
        try:
            run = self._exec_drive if self.mode == "drive" else self._exec_background
            return await asyncio.to_thread(run, cmd, frame, cursor)
        finally:
            self._sending -= 1

    def _pointer(self) -> tuple[float, float]:
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend
        return self._drive_screen(screen_backend()).pointer()

    def _is_protected(self, bundle: str, pid: int | None = None, name: str = "") -> bool:
        return _is_protected_bundle(bundle, pid, name, refused=self.refused)

    def _check_safe_target(self, screen: Any, point: tuple[float, float] | None) -> str | None:
        if screen.secure_input() or screen.focus_is_password():
            return "refused: password field or secure keyboard entry is active"
        if point is not None:
            owner = screen.owner_at(point)
            if owner is not None and (owner.own or self._is_protected(owner.bundle, owner.pid, owner.name)):
                return f"refused: target application {owner.label} is protected"
            if own_page.mac_page_at(point, owner):
                self._notice("covered", owner.name)
                return ("covered: OpenProgram's own page lies over this point; use another place, or ask the user to "
                        "move its window aside")
        return None

    def _refuse_front(self, probe: Any) -> str | None:
        """Why keys must not go to the window in front, or None."""
        front = probe.front()
        if front is None:
            return None
        if front.own or self._is_protected(front.bundle, front.pid, front.name):
            return "protected_target_window"
        if own_page.mac_page_in_use(front):
            self._notice("own_page", front.name)
            return "own_page: OpenProgram's own page has the keyboard; click the window the keys are for first"
        return None

    def _exec_drive(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None) -> ExecResult:
        from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import keys as keymap
        from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import ComputerUseError
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend

        verb = cmd.verb
        if verb == "release" and str(cmd.args["key"]) == "all":
            self.release_all()
            return ExecResult(ok=True, via="hid", cursor=cursor)

        with self._held_lock_guard:
            start_epoch = self._epoch
            already_held = self._held_stack is not None
        wanted = locks.Locks(exclusive=(locks.machine_key("local"),))

        try:
            if verb == "hold":
                new_stack: ExitStack | None = None
                transferred = False
                if not already_held:
                    new_stack = ExitStack()
                    new_stack.enter_context(self._hold(wanted, epoch=start_epoch, mode="drive"))
                try:
                    if self._should_stop() or self._epoch != start_epoch or self.mode != "drive":
                        raise _Stopped()
                    probe = screen_backend()
                    if cursor is None and (err := self._refuse_front(probe)):
                        return ExecResult(ok=False, via="hid", error=err, cursor=cursor)
                    if err := self._check_safe_target(probe, cursor):
                        return ExecResult(ok=False, via="hid", error=err, cursor=cursor)

                    driver = self._drive_screen(probe)
                    key = str(cmd.args["key"])
                    if key == "mouse":
                        btn = str(cmd.args.get("button") or "left")
                        pt = cursor or driver.pointer()
                        driver.mouse_down(pt, btn)
                    else:
                        driver.hold(key)
                    with self._held_lock_guard:
                        aborted = self._epoch != start_epoch or self._should_stop()
                        if not aborted:
                            self.held.add(key)
                            if new_stack is not None:
                                self._held_stack = new_stack
                                transferred = True
                    if aborted:
                        driver.release_all()
                        return ExecResult(ok=False, via="hid", error="stopped", cursor=cursor)
                    return ExecResult(ok=True, via="hid", cursor=cursor)
                finally:
                    if new_stack is not None and not transferred:
                        new_stack.close()

            lock_ctx = nullcontext() if already_held else self._hold(wanted, epoch=start_epoch, mode="drive")
            with lock_ctx:
                if self._should_stop() or self._epoch != start_epoch or self.mode != "drive":
                    raise _Stopped()
                if "ref" in cmd.args:
                    resolved = self._resolve_ref_target(str(cmd.args["ref"]), frame)
                    if not resolved.ok or resolved.screen_point is None:
                        return ExecResult(ok=False, via="hid", error=resolved.error or "target_changed")
                    cursor = resolved.screen_point
                    self._last_cursor = cursor
                    self._emit_cue(self.target_app or "Desktop", cursor, verb)
                probe = screen_backend()
                # A key or a button that is down goes up whatever is in front now.
                if verb != "release":
                    if cursor is None and (err := self._refuse_front(probe)):
                        return ExecResult(ok=False, via="hid", error=err, cursor=cursor)
                    if err := self._check_safe_target(probe, cursor):
                        return ExecResult(ok=False, via="hid", error=err, cursor=cursor)

                driver = self._drive_screen(probe)
                if verb == "move":
                    assert cursor is not None
                    driver.move(cursor)
                elif verb in ("click", "double"):
                    assert cursor is not None
                    button = "left" if verb == "double" else str(cmd.args["button"])
                    count = 2 if verb == "double" else int(cmd.args["count"])
                    driver.click(cursor, button, count)
                elif verb == "drag":
                    start = self._map_point(cmd.args["x1"], cmd.args["y1"], frame)
                    end = self._map_point(cmd.args["x2"], cmd.args["y2"], frame)
                    if err := self._check_safe_target(probe, end):
                        return ExecResult(ok=False, via="hid", error=err, cursor=start)
                    driver.drag(start, end, 0.25)
                    cursor = end
                elif verb == "scroll":
                    assert cursor is not None
                    dx_val, dy_val = self._scroll_deltas(cmd, frame)
                    direction, pixels = "", 0.0
                    if abs(dy_val) >= abs(dx_val) and dy_val != 0:
                        direction, pixels = ("down" if dy_val > 0 else "up"), abs(dy_val)
                    elif dx_val != 0:
                        direction, pixels = ("right" if dx_val > 0 else "left"), abs(dx_val)
                    if direction and pixels > 0:
                        scale = frame.scale if (frame is not None and frame.scale > 0) else 1.0
                        driver.scroll(cursor, direction, 0.0, pixels, scale=scale)
                elif verb == "type":
                    driver.type(str(cmd.args["text"]))
                elif verb == "press":
                    driver.press(_chord_string(cmd.args["keys"]))
                elif verb == "release":
                    key = str(cmd.args["key"])
                    if key == "mouse":
                        btn = str(cmd.args.get("button") or "") or None
                        if "mouse" in self.held or driver._held_mouse is not None:
                            driver.mouse_up(cursor, btn)
                        with self._held_lock_guard:
                            self.held.discard("mouse")
                    else:
                        driver.release(key)
                        with self._held_lock_guard:
                            self.held.discard(key)
                    self._drop_held_lock_if_idle()
                return ExecResult(ok=True, via="hid", cursor=cursor)
        except locks.Busy:
            return ExecResult(ok=False, via="hid", error=_SCREEN_BUSY_ERROR, cursor=cursor)
        except _Stopped:
            return ExecResult(ok=False, via="hid", error="stopped", cursor=cursor)
        except (ComputerUseError, keymap.KeyNameError) as exc:
            return ExecResult(ok=False, via="hid", error=str(exc), cursor=cursor)

    def _exec_background(self, cmd: Command, frame: Frame | None, cursor: tuple[float, float] | None) -> ExecResult:
        from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import keys as keymap
        from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.base import ComputerUseError
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend as mac_backend
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks
        from openprogram.programs.tools.computer_use.computer_use.desktop.macos.screen import backend as screen_backend

        start_epoch = self._epoch
        try:
            screen = screen_backend()
            if err := self._check_safe_target(screen, cursor):
                return ExecResult(ok=False, via="ax+pid", error=err, cursor=cursor)

            verb = cmd.verb
            if verb == "hold":
                self.held.add(str(cmd.args["key"]))
                return ExecResult(ok=True, via="ax+pid", cursor=cursor)
            if verb == "release":
                key = str(cmd.args["key"])
                if key == "all":
                    self.held.clear()
                else:
                    self.held.discard(key)
                return ExecResult(ok=True, via="ax+pid", cursor=cursor)

            comp = mac_backend()
            has_ref = "ref" in cmd.args
            ref_str = str(cmd.args["ref"]) if has_ref else ""
            ref_entry = self.elements.peek_entry(ref_str) if (has_ref and self.elements is not None) else None
            ref_window = self.elements.peek_window() if (has_ref and self.elements is not None) else None
            if has_ref and (ref_entry is None or ref_window is None):
                return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)

            pid: int | None = None
            target_bundle = ""
            target_name = ""
            owner_before_pid: int | None = None
            if cursor is not None:
                owner_before = screen.owner_at(cursor)
                if owner_before is not None:
                    owner_before_pid = owner_before.pid
            if self.target_app:
                app = comp.resolve_app(self.target_app, launch=False)
                pid = int(app.processIdentifier())
                target_bundle = str(app.bundleIdentifier() or "")
                target_name = (
                    str(app.localizedName() or "") if hasattr(app, "localizedName") else str(self.target_app or "")
                )
            elif has_ref and ref_window is not None:
                pid = ref_window.pid
                target_bundle = ref_window.bundle
                target_name = ref_window.app_name
            elif cursor is not None:
                owner = screen.owner_at(cursor)
                if owner is not None:
                    pid = owner.pid
                    owner_before_pid = owner.pid
                    target_bundle = owner.bundle
                    target_name = owner.name
            if pid is None:
                pid = self._last_pid
            if pid is None:
                return ExecResult(ok=False, via="ax+pid", error="no_target_process", cursor=cursor)

            if (not target_bundle or not target_name) and hasattr(screen, "_owner"):
                owner_info = screen._owner(pid)
                target_bundle = target_bundle or (getattr(owner_info, "bundle", "") or "")
                target_name = target_name or (getattr(owner_info, "name", "") or "")
            if self._is_protected(target_bundle, pid, target_name):
                return ExecResult(ok=False, via="ax+pid", error="protected_target_window", cursor=cursor)

            app_key = self._app_lock_key(comp, pid)
            exclusive = [locks.application_key("local", app_key)]
            if self._uses_clipboard(cmd, self.held):
                exclusive.append("local:clipboard")
            wanted = locks.Locks(shared=(locks.machine_key("local"),), exclusive=tuple(exclusive))

            with self._hold(wanted, epoch=start_epoch, mode="background"):
                if self._should_stop() or self._epoch != start_epoch or self.mode != "background":
                    raise _Stopped()
                resolved_ref: ResolvedTarget | None = None
                if has_ref:
                    resolved_ref = self._resolve_ref_target(ref_str, frame)
                    if not resolved_ref.ok or resolved_ref.screen_point is None:
                        return ExecResult(ok=False, via="ax+pid", error=resolved_ref.error or "target_changed")
                    if resolved_ref.pid is not None and resolved_ref.pid != pid:
                        return ExecResult(ok=False, via="ax+pid", error="target_changed")
                    cursor = resolved_ref.screen_point
                    self._last_cursor = cursor
                    self._emit_cue(self.target_app or target_name or "Desktop", cursor, verb)
                if err := self._check_safe_target(screen, cursor):
                    return ExecResult(ok=False, via="ax+pid", error=err, cursor=cursor)
                if self.target_app:
                    app_after = comp.resolve_app(self.target_app, launch=False)
                    if int(app_after.processIdentifier()) != pid:
                        return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
                    bundle_after = str(app_after.bundleIdentifier() or "")
                    name_after = (
                        str(app_after.localizedName() or "")
                        if hasattr(app_after, "localizedName")
                        else str(self.target_app or "")
                    )
                    if self._is_protected(bundle_after, pid, name_after):
                        return ExecResult(ok=False, via="ax+pid", error="protected_target_window", cursor=cursor)
                    if cursor is not None and owner_before_pid is not None:
                        owner_after = screen.owner_at(cursor)
                        if owner_after is None or owner_after.pid != owner_before_pid:
                            return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
                elif cursor is not None and not has_ref:
                    owner_after = screen.owner_at(cursor)
                    if owner_after is None:
                        if owner_before_pid is not None:
                            return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
                    elif owner_after.pid != pid:
                        return ExecResult(ok=False, via="ax+pid", error="target_changed", cursor=cursor)
                    elif self._is_protected(owner_after.bundle, owner_after.pid, owner_after.name):
                        return ExecResult(ok=False, via="ax+pid", error="protected_target_window", cursor=cursor)

                self._last_pid = pid
                _, _, cg, _ = _frameworks()
                rows = list(cg.CGWindowListCopyWindowInfo(cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])
                win_row = _select_target_window_row(rows, pid, cursor or self._last_cursor)
                wid = (
                    resolved_ref.window_id
                    if (resolved_ref is not None and resolved_ref.window_id)
                    else (int(win_row.get("kCGWindowNumber", 0) or 0) if win_row is not None else 0)
                )
                if win_row is not None and own_page.mac_page_titled(
                        pid, str(win_row.get("kCGWindowName") or ""), target_bundle, target_name):
                    self._notice("own_page", target_name)
                    return ExecResult(ok=False, via="ax+pid", cursor=cursor,
                                      error="own_page: this window shows OpenProgram's own page; click another first")
                held_flags = self._held_modifier_flags()

                blocker_fn = getattr(comp, "background_blocker", None)
                if verb in ("type", "press"):
                    blocker = (
                        blocker_fn(pid, window_id=wid, needs_keyboard=True)
                        if callable(blocker_fn)
                        else None
                    )
                    if blocker == "system_file_dialog":
                        return ExecResult(
                            ok=False,
                            via="ax+pid",
                            error="system_file_dialog: a system file dialog is open; background keys cannot reach it",
                            cursor=cursor,
                            needs_drive=True,
                        )
                    if blocker == "background_keys_unreachable":
                        return ExecResult(
                            ok=False,
                            via="ax+pid",
                            error="background_keys_unreachable: this window cannot receive background keys",
                            cursor=cursor,
                            needs_drive=True,
                        )
                    if wid <= 0:
                        return ExecResult(
                            ok=False,
                            via="ax+pid",
                            error="no_target_window",
                            cursor=cursor,
                            needs_drive=True,
                        )
                    if verb == "type":
                        comp.type_into(pid, str(cmd.args["text"]), window_id=wid)
                    else:
                        comp.press_in(pid, _chord_string(cmd.args["keys"]), window_id=wid, flags=held_flags)
                    return ExecResult(ok=True, via="ax+pid", cursor=cursor, observed={"pid": pid})

                if wid <= 0:
                    return ExecResult(
                        ok=False,
                        via="ax+pid",
                        error="no_target_window",
                        cursor=cursor,
                        needs_drive=True,
                    )
                if callable(blocker_fn) and blocker_fn(pid, window_id=wid, needs_keyboard=False) == "system_file_dialog":
                    return ExecResult(
                        ok=False,
                        via="ax+pid",
                        error="system_file_dialog: a system file dialog is open; background clicks cannot reach it",
                        cursor=cursor,
                        needs_drive=True,
                    )
                self._last_window_id = wid
                if verb == "move":
                    return ExecResult(ok=True, via="ax+pid", cursor=cursor, observed={"pid": pid, "window_id": wid})
                if verb == "click":
                    assert cursor is not None
                    comp.click_point(
                        pid,
                        wid,
                        cursor,
                        button=str(cmd.args["button"]),
                        count=int(cmd.args["count"]),
                        flags=held_flags,
                    )
                elif verb == "double":
                    assert cursor is not None
                    comp.click_point(pid, wid, cursor, button="left", count=2, flags=held_flags)
                elif verb == "drag":
                    start = self._map_point(cmd.args["x1"], cmd.args["y1"], frame)
                    end = self._map_point(cmd.args["x2"], cmd.args["y2"], frame)
                    if err := self._check_safe_target(screen, end):
                        return ExecResult(ok=False, via="ax+pid", error=err, cursor=start)
                    comp.drag_points(pid, wid, start, end)
                    cursor = end
                elif verb == "scroll":
                    assert cursor is not None
                    dx, dy = self._scroll_deltas(cmd, frame)
                    scale = frame.scale if (frame is not None and frame.scale > 0) else 1.0
                    if abs(dy) >= abs(dx) and dy != 0:
                        comp.scroll_point(pid, wid, cursor, "down" if dy > 0 else "up", abs(dy), scale=scale)
                    elif dx != 0:
                        comp.scroll_point(pid, wid, cursor, "right" if dx > 0 else "left", abs(dx), scale=scale)
                return ExecResult(ok=True, via="ax+pid", cursor=cursor, observed={"pid": pid, "window_id": wid})
        except locks.Busy:
            return ExecResult(ok=False, via="ax+pid", error=_SCREEN_BUSY_ERROR, cursor=cursor)
        except _Stopped:
            return ExecResult(ok=False, via="ax+pid", error="stopped", cursor=cursor)
        except (ComputerUseError, keymap.KeyNameError) as exc:
            return ExecResult(ok=False, via="ax+pid", error=str(exc), cursor=cursor)
