"""Keys and text posted to one application's process; secure input refused."""
from __future__ import annotations

import ctypes
from ctypes import POINTER, byref, c_char_p, c_int, c_uint16, c_uint32, c_ulong, c_void_p
import logging
import platform
import threading
import time
from typing import Any

from ... import errors, trace
from ..cross_platform import keys as keymap
from ..cross_platform.base import (
    ComputerUseError,
    NotDispatched,
    refuse_password_field,
    check_cancelled as _check_cancelled,
)
from ..cross_platform.protected_bundles import hidden_from_capture
from ..cross_platform.tree import Node
from .frameworks import _SECURE
from . import frameworks
from . import skylight

_log = logging.getLogger(__name__)

FOREGROUND_IDLE_SECONDS = 2.0
FOREGROUND_WAIT_MAX = 10.0
FOREGROUND_ACTIVATE_MAX = 1.0
FOREGROUND_RESTORE_VERIFY_MAX = 0.25
FOREGROUND_RESTORE_FAIL_LIMIT = 2
_FOREGROUND_ACTIONS = frozenset({"press_key", "type_text", "paste"})

_FOREGROUND_STATE_LOCK = threading.Lock()
_FOREGROUND_RESTORE_FAILURES = 0
_FOREGROUND_REVERTED = False


def delivery_mode() -> str:
    """Configured macOS keyboard delivery mode: ``background`` (default) or ``foreground_when_needed``."""
    from openprogram.state.user.config import read_config

    raw = str((read_config().get("computer_use") or {}).get("delivery_mode") or "background").strip().lower()
    return "foreground_when_needed" if raw == "foreground_when_needed" else "background"


def reset_foreground_delivery_state() -> None:
    """Reset the worker-lifetime restore failure counter (used by tests)."""
    global _FOREGROUND_RESTORE_FAILURES, _FOREGROUND_REVERTED
    with _FOREGROUND_STATE_LOCK:
        _FOREGROUND_RESTORE_FAILURES = 0
        _FOREGROUND_REVERTED = False


def _record_restore_result(restored: bool) -> bool:
    """Record whether restoring the previous front window succeeded; returns True when auto-reverting now."""
    global _FOREGROUND_RESTORE_FAILURES, _FOREGROUND_REVERTED
    with _FOREGROUND_STATE_LOCK:
        if restored:
            _FOREGROUND_RESTORE_FAILURES = 0
            return False
        _FOREGROUND_RESTORE_FAILURES += 1
        if _FOREGROUND_RESTORE_FAILURES >= FOREGROUND_RESTORE_FAIL_LIMIT and not _FOREGROUND_REVERTED:
            _FOREGROUND_REVERTED = True
            _log.warning(
                "foreground delivery failed to restore the previous window %d consecutive times; "
                "reverting to background mode for this worker session",
                _FOREGROUND_RESTORE_FAILURES,
            )
            return True
        return False


def foreground_delivery_allowed() -> bool:
    """Whether brief foreground delivery is permitted for the current turn."""
    if delivery_mode() != "foreground_when_needed":
        return False
    with _FOREGROUND_STATE_LOCK:
        if _FOREGROUND_REVERTED:
            return False
    if frameworks._screen_locked():
        return False
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.permissions import identity

    req = get_turn_request()
    if req is not None:
        if getattr(req, "source", None) in {"cron", "scheduler"}:
            return False
        if identity.unattended(req):
            return False
    return True

_HITOOLBOX = "/System/Library/Frameworks/Carbon.framework/Versions/A/Frameworks/HIToolbox.framework/HIToolbox"
_COREFOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_CF_UTF8 = 0x08000100

# Unassigned virtual keycode so unmapped Unicode (CJK, emoji) and double-space
# guards never report kVK_ANSI_A (keycode 0 / KeyA) or trigger period substitution.
UNMAPPED_KEYCODE = 0xFF
_SKIP_SCAN_KEYCODES = frozenset({
    36, 48, 49, 51, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63,
    71, 72, 73, 74, 76, 96, 97, 98, 99, 100, 101, 103, 105, 106,
    107, 109, 111, 113, 114, 115, 116, 117, 118, 119, 120, 121, 122,
    123, 124, 125, 126,
})

_LAYOUT_LOCK = threading.Lock()
_CARBON_HANDLE: tuple | None = None
_CARBON_TRIED = False
_CACHED_LAYOUT_ID = ""
_CACHED_LAYOUT_MAP: dict[str, tuple[int, int]] = {}


def _us_ansi_fallback(char: str) -> tuple[int, int] | None:
    if char in keymap._CHARACTERS:
        return keymap._CHARACTERS[char], 0
    lower = char.lower()
    if lower in keymap._CHARACTERS and char != lower:
        return keymap._CHARACTERS[lower], keymap.SHIFT
    if char in keymap._SHIFTED:
        return keymap._CHARACTERS[keymap._SHIFTED[char]], keymap.SHIFT
    return None


def _carbon_handles():
    global _CARBON_HANDLE, _CARBON_TRIED
    if _CARBON_TRIED:
        return _CARBON_HANDLE
    _CARBON_TRIED = True
    if platform.system() != "Darwin":
        return None
    try:
        hit = ctypes.CDLL(_HITOOLBOX)
        cf = ctypes.CDLL(_COREFOUNDATION)
        hit.TISCopyCurrentKeyboardLayoutInputSource.argtypes = []
        hit.TISCopyCurrentKeyboardLayoutInputSource.restype = c_void_p
        hit.TISCopyCurrentASCIICapableKeyboardLayoutInputSource.argtypes = []
        hit.TISCopyCurrentASCIICapableKeyboardLayoutInputSource.restype = c_void_p
        hit.TISGetInputSourceProperty.argtypes = [c_void_p, c_void_p]
        hit.TISGetInputSourceProperty.restype = c_void_p
        hit.LMGetKbdType.argtypes = []
        hit.LMGetKbdType.restype = ctypes.c_uint8
        hit.UCKeyTranslate.argtypes = [
            c_void_p, c_uint16, c_uint16, c_uint32, c_uint32, c_uint32,
            POINTER(c_uint32), c_ulong, POINTER(c_ulong), POINTER(c_uint16),
        ]
        hit.UCKeyTranslate.restype = c_int
        cf.CFDataGetBytePtr.argtypes = [c_void_p]
        cf.CFDataGetBytePtr.restype = c_void_p
        cf.CFStringGetCString.argtypes = [c_void_p, c_char_p, ctypes.c_long, c_uint32]
        cf.CFStringGetCString.restype = ctypes.c_bool
        cf.CFRelease.argtypes = [c_void_p]
        cf.CFRelease.restype = None
        k_id = c_void_p.in_dll(hit, "kTISPropertyInputSourceID")
        k_layout = c_void_p.in_dll(hit, "kTISPropertyUnicodeKeyLayoutData")
        _CARBON_HANDLE = (hit, cf, k_id, k_layout)
    except Exception:
        _CARBON_HANDLE = None
    return _CARBON_HANDLE


def _layout_table() -> dict[str, tuple[int, int]]:
    """Map printable characters to ``(keycode, cg_flags)`` for the active macOS keyboard layout."""
    global _CACHED_LAYOUT_ID, _CACHED_LAYOUT_MAP
    handles = _carbon_handles()
    if handles is None:
        return {}
    hit, cf, k_id, k_layout = handles
    with _LAYOUT_LOCK:
        source = hit.TISCopyCurrentKeyboardLayoutInputSource()
        if not source:
            return dict(_CACHED_LAYOUT_MAP)
        try:
            layout_data = hit.TISGetInputSourceProperty(source, k_layout)
            if not layout_data:
                cf.CFRelease(c_void_p(source))
                source = hit.TISCopyCurrentASCIICapableKeyboardLayoutInputSource()
                if not source:
                    return dict(_CACHED_LAYOUT_MAP)
                layout_data = hit.TISGetInputSourceProperty(source, k_layout)
            if not layout_data:
                return dict(_CACHED_LAYOUT_MAP)
            id_ptr = hit.TISGetInputSourceProperty(source, k_id)
            layout_id = ""
            if id_ptr:
                raw = ctypes.create_string_buffer(256)
                if cf.CFStringGetCString(id_ptr, raw, len(raw), _CF_UTF8):
                    layout_id = raw.value.decode("utf-8", "replace")
            if layout_id and layout_id == _CACHED_LAYOUT_ID and _CACHED_LAYOUT_MAP:
                return _CACHED_LAYOUT_MAP
            layout_ptr = cf.CFDataGetBytePtr(layout_data)
            if not layout_ptr:
                return dict(_CACHED_LAYOUT_MAP)
            kbd_type = int(hit.LMGetKbdType())
            built: dict[str, tuple[int, int]] = {}
            buf = (c_uint16 * 4)()
            # EventModifiers >> 8: 0=none, 2=shiftKey, 8=optionKey, 10=shiftKey|optionKey
            for mod_state, cg_flags in (
                (0, 0),
                (2, keymap.SHIFT),
                (8, keymap.OPTION),
                (10, keymap.SHIFT | keymap.OPTION),
            ):
                for keycode in range(128):
                    if keycode in _SKIP_SCAN_KEYCODES:
                        continue
                    dead = c_uint32(0)
                    actual = c_ulong(0)
                    status = hit.UCKeyTranslate(
                        layout_ptr, keycode, 0, mod_state, kbd_type, 1,
                        byref(dead), 4, byref(actual), buf,
                    )
                    if status == 0 and actual.value == 1:
                        ch = chr(buf[0])
                        if ch.isprintable() and ch != " ":
                            built.setdefault(ch, (keycode, cg_flags))
            _CACHED_LAYOUT_ID = layout_id
            _CACHED_LAYOUT_MAP = built
            return _CACHED_LAYOUT_MAP
        except Exception:
            return dict(_CACHED_LAYOUT_MAP)
        finally:
            if source:
                cf.CFRelease(c_void_p(source))


def character_key(char: str) -> tuple[int, int]:
    """``(keycode, cg_flags)`` for one printable character: current layout, US-ANSI fallback, else 0xFF."""
    if char == " ":
        return 49, 0
    found = _layout_table().get(char)
    if found is not None:
        return found
    fallback = _us_ansi_fallback(char)
    if fallback is not None:
        return fallback
    return UNMAPPED_KEYCODE, 0


class Keyboard:
    """Key chords and text posted to the process, and where keys can reach."""

    def _focus_key_window(self, pid: int, state) -> None:
        """Route subsequent key events to ``state.window_id`` without raising it."""
        wid = int(getattr(state, "window_id", 0) or 0) if state is not None else 0
        if not wid:
            return
        sky = skylight.skylight()
        if not sky.available:
            return
        last_map = self.__dict__.setdefault("_last_key_window", {})
        switched = last_map.get(pid) != wid
        if sky.focus_without_raise(pid, wid):
            last_map[pid] = wid
            if switched:
                time.sleep(0.03)

    def _post_key_event(self, pid: int, keycode: int, down: bool, flags: int, text: str = "",
                        *, timestamp_ns: int | None = None) -> None:
        _, _, cg, _ = frameworks._frameworks()
        source = cg.CGEventSourceCreate(cg.kCGEventSourceStateHIDSystemState)
        event = cg.CGEventCreateKeyboardEvent(source, keycode, down)
        cg.CGEventSetFlags(event, flags)
        if text:
            cg.CGEventKeyboardSetUnicodeString(event, len(text.encode("utf-16-le")) // 2, text)
        if timestamp_ns is not None and hasattr(cg, "CGEventSetTimestamp"):
            cg.CGEventSetTimestamp(event, int(timestamp_ns))
        sky = skylight.skylight()
        if sky.available:
            sky.post(pid, event, keyboard=True)
        else:
            cg.CGEventPostToPid(pid, event)

    def _post_chord(self, pid: int, chord: keymap.Chord, duration: float = 0.0) -> None:
        flags = 0
        for flag, code in keymap.MODIFIER_KEYCODES.items():
            if chord.flags & flag and code != chord.keycode:
                flags |= flag
                self._post_key_event(pid, code, True, flags)
                time.sleep(0.008)
        self._post_key_event(pid, chord.keycode, True, chord.flags)
        time.sleep(max(0.012, min(float(duration or 0), 10.0)))
        self._post_key_event(pid, chord.keycode, False, chord.flags)
        for flag, code in reversed(list(keymap.MODIFIER_KEYCODES.items())):
            if chord.flags & flag and code != chord.keycode:
                flags &= ~flag
                self._post_key_event(pid, code, False, flags)
                time.sleep(0.008)

    def _post_text(self, pid: int, text: str) -> None:
        normalized = text.replace("\r\n", "\n")
        ts_ns = time.monotonic_ns()
        prev_char = ""
        for index, char in enumerate(normalized):
            if index % 40 == 0:
                _check_cancelled()
            ts_ns += 4_000_000
            if char in ("\n", "\r"):
                self._post_chord(pid, keymap.Chord(36, 0))
                prev_char = "\n"
                continue
            if char == "\t":
                self._post_chord(pid, keymap.Chord(48, 0))
                prev_char = "\t"
                continue
            if char == " ":
                if prev_char == " ":
                    # CGEventCreateKeyboardEvent defaults timestamp to 0, which triggers
                    # NSAutomaticPeriodSubstitutionEnabled (". ") on rapid kVK_Space (49) pairs.
                    ts_ns += 1_000_000_000
                    code, flags = UNMAPPED_KEYCODE, 0
                else:
                    code, flags = 49, 0
            else:
                code, flags = character_key(char)
            self._post_key_event(pid, code, True, flags, char, timestamp_ns=ts_ns)
            self._post_key_event(pid, code, False, flags, char, timestamp_ns=ts_ns + 1_000_000)
            prev_char = char
            time.sleep(0.004)

    def _refuse_secure_input(self) -> None:
        """Secure keyboard entry means a password field has focus somewhere."""
        _, _, cg, _ = frameworks._frameworks()
        info = cg.CGSessionCopyCurrentDictionary() or {}
        if info.get("kCGSSessionSecureInputPID"):
            raise ComputerUseError("Secure keyboard entry is active (a password field is focused somewhere on this Mac); "
                                   "typing is refused until it closes.")

    def _refuse_secure(self, node: Node | None, element=None) -> None:
        if node is not None and "secure" in node.flags:
            refuse_password_field("typing into this password field")
        if element is not None:
            role = str(self._attr(element, "AXRole") or "")
            subrole = str(self._attr(element, "AXSubrole") or "")
            if _SECURE in (role, subrole):
                refuse_password_field("typing into the focused password field")

    def _in_foreground_delivery(self, pid: int) -> bool:
        return getattr(self, "_foreground_delivery_pid", None) == int(pid)

    def _keys_reach(self, pid: int, state) -> bool:
        """Whether posted keys reach the app's window. They do not while it is on
        another Space: clicks and Accessibility actions arrive there, keys are dropped."""
        if self._in_foreground_delivery(pid):
            return True
        _, ax, cg, _ = frameworks._frameworks()
        root = ax.AXUIElementCreateApplication(pid)
        windows = self._windows(root)
        window = None
        if state is not None and state.window_id:
            window = next((w for w in windows if self._ax_window_id(w) == state.window_id), None)
        if window is None:
            focused = self._attr(root, "AXFocusedWindow")
            window = focused if focused is not None else (windows[0] if windows else None)
        if window is None or self._attr(window, "AXMinimized"):
            return True
        wid = self._ax_window_id(window)
        if not wid:
            return True
        return any(int(r.get("kCGWindowNumber", 0)) == wid for r in cg.CGWindowListCopyWindowInfo(
            cg.kCGWindowListOptionOnScreenOnly, cg.kCGNullWindowID) or [])

    def _hid_idle_seconds(self) -> float:
        """Seconds since the last physical keyboard or pointer input."""
        _, _, cg, _ = frameworks._frameworks()
        fn = getattr(cg, "CGEventSourceSecondsSinceLastEventType", None)
        if not callable(fn):
            return FOREGROUND_IDLE_SECONDS
        state_id = getattr(cg, "kCGEventSourceStateHIDSystemState", 1)
        any_event = getattr(cg, "kCGAnyInputEventType", 0xFFFFFFFF)
        return float(fn(state_id, any_event))

    def _focused_window_id(self, pid: int) -> int:
        if not pid:
            return 0
        try:
            _, ax, _, _ = frameworks._frameworks()
            root = ax.AXUIElementCreateApplication(int(pid))
            win = self._attr(root, "AXFocusedWindow")
            return int(self._ax_window_id(win) or 0) if win is not None else 0
        except Exception:
            _log.debug("reading focused window id failed pid=%s", pid, exc_info=True)
            return 0

    def _target_window_focused(self, pid: int, target_wid: int, *, allow_panel: bool = False) -> bool:
        try:
            _, ax, _, _ = frameworks._frameworks()
            root = ax.AXUIElementCreateApplication(int(pid))
            focused = self._attr(root, "AXFocusedWindow")
        except Exception:
            _log.debug("reading target focused window failed pid=%s", pid, exc_info=True)
            return False
        if focused is None:
            return bool(allow_panel and self._has_file_panel(pid))
        if not target_wid:
            return True
        wid = int(self._ax_window_id(focused) or 0)
        if wid == target_wid:
            return True
        if allow_panel and (self._file_panel(focused, pid) or self._panel_element(focused, pid)):
            return True
        return False

    def _verify_restored(self, desktop, prev_pid: int, prev_wid: int) -> bool:
        deadline = time.monotonic() + FOREGROUND_RESTORE_VERIFY_MAX
        while True:
            if desktop.front() == prev_pid and (not prev_wid or self._focused_window_id(prev_pid) == prev_wid):
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(0.02, left))

    def needs_foreground(self, session: str, query: str, action: str, args: dict[str, Any] | None = None) -> bool:
        """Whether this single macOS keyboard step needs brief foreground delivery.

        Only two pre-send conditions qualify: background keys do not reach the
        window (another Space) or a system file dialog is open.
        """
        if action not in _FOREGROUND_ACTIONS:
            return False
        step = args or {}
        if action == "type_text" and (step.get("clear") or step.get("submit")):
            return False
        if not foreground_delivery_allowed():
            return False
        app = self._running_match_quiet(query)
        if app is None:
            return False
        pid = int(app.processIdentifier())
        state = self._states.get((session, pid))
        try:
            return (not self._keys_reach(pid, state)) or self._has_file_panel(pid)
        except Exception:
            _log.debug("checking foreground delivery need failed pid=%s", pid, exc_info=True)
            return False

    def act_in_foreground(self, session: str, action: str, args: dict[str, Any]) -> str:
        """Briefly activate the target window for one keyboard step, then restore the user's front window."""
        from openprogram.host._platform import front

        if action not in _FOREGROUND_ACTIONS or not foreground_delivery_allowed():
            return self.act(session, action, args)
        query = args.get("app") or ""
        app = self.resolve_app(query, launch=False)
        pid = int(app.processIdentifier())
        if args.get("element") is not None:
            self._state_for(session, query, app)
        state = self._states.get((session, pid))
        has_panel = self._has_file_panel(pid)
        if self._keys_reach(pid, state) and not has_panel:
            return self.act(session, action, args)

        with front.forward():
            # 1. Wait if the user touched keyboard or mouse within the last 2 s (max 10 s -> SCREEN_BUSY).
            wait_deadline = time.monotonic() + FOREGROUND_WAIT_MAX
            while self._hid_idle_seconds() < FOREGROUND_IDLE_SECONDS:
                _check_cancelled()
                left = wait_deadline - time.monotonic()
                if left <= 0:
                    raise errors.ScreenBusy(
                        "The user is actively using the keyboard or mouse; cannot switch to the foreground. "
                        "Nothing was sent."
                    )
                time.sleep(min(0.1, left))

            # 2. Record current front application, focused window, and stacking order.
            desktop = front.desktop()
            if desktop is None:
                raise NotDispatched("Cannot read the front application to restore it afterwards; nothing was sent.")
            prev_pid = desktop.front()
            prev_stack = desktop.stack()
            prev_wid = self._focused_window_id(prev_pid) if prev_pid else 0
            target_wid = int(state.window_id) if (state is not None and state.window_id) else self._focused_window_id(pid)

            post_send_error: Exception | None = None
            revert_notice = ""
            summary = ""
            try:
                # 3. Activate target app and raise target window.
                desktop.activate(pid)
                if target_wid:
                    try:
                        desktop.raise_window(pid, target_wid)
                    except Exception:
                        _log.debug("raising target window failed pid=%s wid=%s", pid, target_wid, exc_info=True)

                # 4. Wait up to 1 s confirming both frontmost app and focused window are the target.
                act_deadline = time.monotonic() + FOREGROUND_ACTIVATE_MAX
                confirmed = False
                while True:
                    _check_cancelled()
                    if desktop.front() == pid and self._target_window_focused(pid, target_wid, allow_panel=has_panel):
                        confirmed = True
                        break
                    left = act_deadline - time.monotonic()
                    if left <= 0:
                        break
                    time.sleep(min(0.02, left))
                if not confirmed:
                    raise NotDispatched(
                        "Target application and window did not become frontmost within 1 s; nothing was sent."
                    )

                # 5. Re-check lock, foreground, sensitive/refused apps, and password fields before sending.
                if frameworks._screen_locked():
                    raise NotDispatched("Screen locked before foreground delivery; nothing was sent.")
                if desktop.front() != pid:
                    raise NotDispatched("Front application changed before sending; nothing was sent.")
                bundle_id = str(app.bundleIdentifier() or "")
                app_name = str(app.localizedName() or "")
                self._refuse(bundle_id, app_name)
                if hidden_from_capture(bundle_id, app_name):
                    raise NotDispatched(f"{app_name or bundle_id} is protected; nothing was sent.")
                if args.get("element") is not None and state is not None:
                    self._refuse_secure(self._node_at(state, args["element"]), self._element(state, args["element"]))
                self._refuse_secure(None, self._focused_element(pid))
                self._refuse_secure_input()

                self._foreground_delivery_pid = pid
                try:
                    summary = self.act(session, action, args)
                except Exception as exc:
                    post_send_error = exc
            finally:
                # 6. Restore previous front app, focused window, and stacking order unless user switched away.
                self._foreground_delivery_pid = None
                current_front = desktop.front()
                user_switched = (
                    current_front is not None
                    and current_front != pid
                    and current_front != prev_pid
                )
                if not user_switched and prev_pid is not None and prev_pid != pid:
                    for r_pid, r_wid in front.restack(prev_stack, lambda p: p == pid):
                        try:
                            desktop.raise_window(r_pid, r_wid)
                        except Exception:
                            _log.debug("restoring window stack failed pid=%s wid=%s", r_pid, r_wid, exc_info=True)
                            break
                    if prev_wid:
                        try:
                            desktop.raise_window(prev_pid, prev_wid)
                        except Exception:
                            _log.debug("raising previous window failed pid=%s wid=%s", prev_pid, prev_wid, exc_info=True)
                    try:
                        desktop.activate(prev_pid)
                    except Exception:
                        _log.debug("restoring previous front app failed pid=%s", prev_pid, exc_info=True)
                    restored = self._verify_restored(desktop, prev_pid, prev_wid)
                    if _record_restore_result(restored):
                        revert_notice = (
                            " Restoring the previous foreground window failed twice in a row; "
                            "computer_use.delivery_mode has been reverted to background for the rest of this "
                            "worker session."
                        )
                if post_send_error is not None:
                    raise errors.OutcomeUnknown(
                        f"Step {action} failed after foreground dispatch ({post_send_error}); do not repeat it "
                        f"without reading get_state.{revert_notice}"
                    ) from post_send_error

        trace.delivery("foreground")
        return f"{summary} (delivered briefly in the foreground){revert_notice}"

    def _insert(self, pid: int, text: str) -> bool:
        """Put ``text`` at the focused field's caret through Accessibility, replacing its selection."""
        element = self._focused_element(pid)
        if element is None or not self._settable(element, "AXSelectedText"):
            return False
        return self._set(element, "AXSelectedText", text) == 0
