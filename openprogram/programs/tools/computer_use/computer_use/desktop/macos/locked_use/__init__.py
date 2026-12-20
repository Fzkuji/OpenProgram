"""Working while the screen is locked (macOS): unlocking for a running computer_use turn, shielded.

Off unless the owner turns on ``computer_use.locked_use``, which installs the
unlock plug-in (``plugin.py``, ``OpenProgramUnlock.c``) after macOS asks for
an administrator's password. Then a step that finds the screen locked
(``frameworks._unlocked``) asks :func:`unlock`, which unlocks only for a turn
the owner attends and wrote (a conversation started from their phone, say),
never for a scheduled run or text from elsewhere:

1. The worker listens on ``/tmp/ai.openprogram.unlock/unlock.sock`` and arms
   one attempt for a few seconds.
2. It wakes the display and submits the lock screen. macOS evaluates the
   unlock rule; the plug-in asks the socket, checks that the answer comes
   from OpenProgram's signed runtime, and allows the one armed attempt.
   Every other attempt, the user's own included, falls through to the
   password.
3. While unlocked, ``shield.py`` covers every display and locks again at the
   first physical key, click or pointer movement; automatic unlock then
   pauses until the user unlocks by hand.
4. The Mac locks again when the turn that unlocked it ends, or after
   ``IDLE_SECONDS`` without a step.

The design and what it follows from Codex are on the macOS design page
(``docs/reference/design/integrations/computer-use/macos.html``).
"""
from __future__ import annotations

import ctypes
import logging
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path

from ..skylight import tag_synthetic_event
from . import plugin

_log = logging.getLogger(__name__)

SOCKET_DIRECTORY = Path("/tmp/ai.openprogram.unlock")
SOCKET_PATH = SOCKET_DIRECTORY / "unlock.sock"
# How long an armed attempt waits for the plug-in's question.
ATTEMPT_SECONDS = 8.0
# How long an unlock may take, from waking the display to an unlocked session.
UNLOCK_SECONDS = 12.0
# The Mac locks again after this long without a computer_use step.
IDLE_SECONDS = 60.0
_SUBMIT_EVERY = 2.0
_RETURN_KEY = 36


class _State:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.unlocking = threading.Lock()
        self.armed_until = 0.0
        self.server: socket.socket | None = None
        # The Mac is open because OpenProgram unlocked it.
        self.ours = False
        # Physical input relocked it: no automatic unlock until the user unlocks by hand.
        self.paused = False
        # The run holding the Mac open -> when it last took a step.
        self.leases: dict[str, float] = {}
        self.shield: subprocess.Popen | None = None
        self.sleep_assertion: int = 0
        self.watching = False


_state = _State()


def enabled() -> bool:
    """Whether the owner turned on working while the screen is locked."""
    if sys.platform != "darwin":
        return False
    try:
        from openprogram.state.user.config import read_config
        return (read_config().get("computer_use") or {}).get("locked_use") is True
    except Exception:
        return False


def screen_locked() -> bool:
    try:
        import Quartz
        session = Quartz.CGSessionCopyCurrentDictionary()
    except Exception:
        return False
    return bool(session) and bool(session.get("CGSSessionScreenIsLocked"))


def _conversation() -> str:
    try:
        from openprogram.runtime.execution.run_control import get_current_session_id
        return get_current_session_id() or ""
    except Exception:
        return ""


def _run() -> str:
    """The run a step belongs to: its lease ends with it."""
    try:
        from openprogram.runtime.execution.run_control import get_current_execution_id
        return get_current_execution_id() or _conversation()
    except Exception:
        return _conversation()


def _untrusted() -> str:
    """Why this turn may not unlock the Mac, or ``""`` when it may: the owner attends it and wrote it."""
    try:
        from openprogram.runtime.agent.turns.request import get_turn_request
        from openprogram.runtime.permissions import identity
    except Exception:
        return "this request cannot be tied to a conversation turn"
    request = get_turn_request()
    if request is None or not _conversation():
        return "this request cannot be tied to a conversation turn"
    if identity.unattended(request):
        return "a turn nobody attends (a scheduled or background run) does not unlock the Mac"
    if identity.outside_text(request):
        return "a turn that works from text the owner did not write does not unlock the Mac"
    return ""


# -- the socket the plug-in asks ---------------------------------------------------------------

def _directory() -> None:
    """The socket's folder, ours alone to write: a folder someone else made there is refused."""
    try:
        SOCKET_DIRECTORY.mkdir(mode=0o755, exist_ok=True)
    except FileExistsError:
        pass
    info = os.lstat(SOCKET_DIRECTORY)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise RuntimeError(f"{SOCKET_DIRECTORY} belongs to someone else")
    os.chmod(SOCKET_DIRECTORY, 0o755)


def _serve() -> None:
    """Listen for the plug-in's question, once per worker."""
    with _state.lock:
        if _state.server is not None:
            return
        _directory()
        try:
            SOCKET_PATH.unlink()
        except FileNotFoundError:
            pass
        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(SOCKET_PATH))
        # The plug-in runs as the security agent's own user.
        os.chmod(SOCKET_PATH, 0o666)
        server.listen(4)
        _state.server = server
    threading.Thread(target=_accept, args=(server,), name="locked-use-socket", daemon=True).start()


def _accept(server: socket.socket) -> None:
    while True:
        try:
            connection, _ = server.accept()
        except OSError:
            return
        with connection:
            try:
                connection.settimeout(2.0)
                question = connection.recv(32)
                connection.sendall(b"allow\n" if question == b"unlock\n" and _take_attempt() else b"deny\n")
            except OSError:
                pass


def _take_attempt() -> bool:
    """Whether an attempt is armed now; answering it disarms it, so one arming opens the Mac once."""
    with _state.lock:
        if _state.paused or time.monotonic() >= _state.armed_until:
            return False
        _state.armed_until = 0.0
        return True


# -- unlocking ---------------------------------------------------------------------------------

def _hold_display_awake() -> int:
    """Create an IOKit PreventUserIdleDisplaySleep assertion while OpenProgram holds the session open."""
    if sys.platform != "darwin":
        return 0
    try:
        iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        cf.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None
        iokit.IOPMAssertionCreateWithName.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
        ]
        iokit.IOPMAssertionCreateWithName.restype = ctypes.c_int
        kind = cf.CFStringCreateWithCString(None, b"PreventUserIdleDisplaySleep", 0x08000100)
        name = cf.CFStringCreateWithCString(None, b"OpenProgram computer_use locked session", 0x08000100)
        assertion_id = ctypes.c_uint32(0)
        try:
            rc = iokit.IOPMAssertionCreateWithName(kind, 255, name, ctypes.byref(assertion_id))
        finally:
            if kind:
                cf.CFRelease(kind)
            if name:
                cf.CFRelease(name)
        return int(assertion_id.value) if rc == 0 else 0
    except Exception:
        _log.debug("IOPMAssertionCreateWithName unavailable", exc_info=True)
        return 0


def _release_display_awake(assertion_id: int) -> None:
    if not assertion_id or sys.platform != "darwin":
        return
    try:
        iokit = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
        iokit.IOPMAssertionRelease.argtypes = [ctypes.c_uint32]
        iokit.IOPMAssertionRelease.restype = ctypes.c_int
        iokit.IOPMAssertionRelease(ctypes.c_uint32(int(assertion_id)))
    except Exception:
        _log.debug("IOPMAssertionRelease failed", exc_info=True)


def _wake() -> None:
    subprocess.Popen(["/usr/bin/caffeinate", "-u", "-t", "3"], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


def _submit() -> None:
    """Submit the lock screen, so macOS evaluates the unlock rule: confirm its password field, else Return."""
    try:
        import AppKit
        import ApplicationServices as ax
        windows = AppKit.NSRunningApplication.runningApplicationsWithBundleIdentifier_("com.apple.loginwindow")
        for application in windows or []:
            root = ax.AXUIElementCreateApplication(application.processIdentifier())
            field = _find(ax, root, "AXSecureTextField", 9)
            if field is not None:
                ax.AXUIElementSetAttributeValue(field, "AXFocused", True)
                if ax.AXUIElementPerformAction(field, "AXConfirm") == 0:
                    return
    except Exception:
        _log.debug("could not confirm the lock screen through Accessibility", exc_info=True)
    try:
        import Quartz
        for down in (True, False):
            event = Quartz.CGEventCreateKeyboardEvent(None, _RETURN_KEY, down)
            tag_synthetic_event(Quartz, event)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)
    except Exception:
        _log.debug("could not press Return on the lock screen", exc_info=True)


def _find(ax, element, role: str, depth: int):
    if depth < 0:
        return None
    error, value = ax.AXUIElementCopyAttributeValue(element, "AXRole", None)
    if error == 0 and value == role:
        return element
    error, children = ax.AXUIElementCopyAttributeValue(element, "AXChildren", None)
    for child in (children or []) if error == 0 else []:
        found = _find(ax, child, role, depth - 1)
        if found is not None:
            return found
    return None


_PAUSED_REASON = (
    "automatic unlock is paused because someone used the Mac's keyboard or pointer; the user unlocks "
    "it by hand, and then it works again"
)


def _check_physical_input_exit() -> bool:
    """If the active shield exited with ``PHYSICAL_INPUT`` before ``_watch`` polled, pause and relock now."""
    from .shield import PHYSICAL_INPUT

    with _state.lock:
        if _state.paused:
            return True
        touched = (
            _state.ours
            and _state.shield is not None
            and _state.shield.poll() == PHYSICAL_INPUT
        )
    if touched:
        _relock(paused=True, lock=True)
        return True
    return False


def unlock() -> str:
    """Unlock the locked Mac for the running turn; ``""`` once it is open, else why it stays locked."""
    if not enabled():
        return ("working while the screen is locked is off; the owner turns it on in Settings > Computer use > "
                "Work while the screen is locked")
    why = _untrusted()
    if why:
        return why
    if _check_physical_input_exit() or _state.paused:
        return _PAUSED_REASON
    if not plugin.installed():
        return "the unlock plug-in is not installed; turning the setting off and on again installs it"
    with _state.unlocking:
        if _check_physical_input_exit() or _state.paused:
            return _PAUSED_REASON
        if not screen_locked():
            return _opened()
        try:
            _serve()
        except (OSError, RuntimeError) as exc:
            return f"the unlock socket could not open ({exc})"
        with _state.lock:
            _state.armed_until = time.monotonic() + ATTEMPT_SECONDS
        _wake()
        deadline = time.monotonic() + UNLOCK_SECONDS
        submitted = 0.0
        while time.monotonic() < deadline:
            if _check_physical_input_exit() or _state.paused:
                with _state.lock:
                    _state.armed_until = 0.0
                return _PAUSED_REASON
            if not screen_locked():
                return _opened()
            if time.monotonic() - submitted >= _SUBMIT_EVERY:
                with _state.lock:
                    # Once the plug-in took the attempt, macOS is finishing the unlock: nothing more to submit.
                    waiting = _state.armed_until != 0.0
                    if waiting:
                        _state.armed_until = time.monotonic() + ATTEMPT_SECONDS
                if waiting:
                    _submit()
                submitted = time.monotonic()
            time.sleep(0.1)
        with _state.lock:
            _state.armed_until = 0.0
        return "automatic unlock could not unlock it"


def _opened() -> str:
    """The Mac is open for the turn: shield it (failing closed if unshielded), hold a lease and sleep assertion."""
    from .shield import PHYSICAL_INPUT, lock_now

    if _check_physical_input_exit() or _state.paused:
        return _PAUSED_REASON
    run = _run()
    physical_touch = False
    with _state.lock:
        if _state.paused:
            return _PAUSED_REASON
        if _state.ours:
            if _state.shield is not None and _state.shield.poll() is None:
                _state.leases[run] = time.monotonic()
                return ""
            if _state.shield is not None and _state.shield.returncode == PHYSICAL_INPUT:
                physical_touch = True
                old_assertion = 0
            else:
                # Previous shield died before _watch swept it: fail closed and replace or relock.
                _state.ours = False
                old_assertion, _state.sleep_assertion = _state.sleep_assertion, 0
        else:
            old_assertion = 0
    if physical_touch:
        _relock(paused=True, lock=True)
        return _PAUSED_REASON
    if old_assertion:
        _release_display_awake(old_assertion)
    shield = _start_shield()
    if shield is not None:
        time.sleep(0.05)
    if shield is None or shield.poll() is not None:
        lock_now()
        return "the screen shield could not start, so the Mac was locked again"
    assertion_id = _hold_display_awake()
    with _state.lock:
        _state.leases[run] = time.monotonic()
        _state.ours = True
        _state.shield = shield
        _state.sleep_assertion = assertion_id
        start_watcher = not _state.watching
        if start_watcher:
            _state.watching = True
    if start_watcher:
        threading.Thread(target=_watch, name="locked-use-watch", daemon=True).start()
    return ""


def _start_shield() -> subprocess.Popen | None:
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(path for path in sys.path if path)}
    try:
        return subprocess.Popen([sys.executable, "-B", "-c",
                                 "from openprogram.programs.tools.computer_use.computer_use.desktop.macos."
                                 "locked_use.shield import main; main()"],
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=env)
    except OSError:
        _log.warning("the locked-use shield did not start; locking again", exc_info=True)
        return None


def touch() -> None:
    """A computer_use step is using the Mac OpenProgram opened: its run's lease goes on."""
    if _check_physical_input_exit():
        return
    with _state.lock:
        if _state.ours and not _state.paused:
            _state.leases[_run()] = time.monotonic()


def release(execution: str) -> None:
    """A run ended: once no run holds the Mac, it locks again."""
    with _state.lock:
        _state.leases.pop(execution, None)
        done = _state.ours and not _state.leases
    if done:
        _relock()


def _relock(*, paused: bool = False, lock: bool = True) -> None:
    """Close what OpenProgram opened: release display wake assertion, stop the shield and lock (``lock``)."""
    from .shield import lock_now
    with _state.lock:
        if not _state.ours:
            _state.paused = _state.paused or paused
            return
        _state.ours = False
        _state.leases.clear()
        _state.paused = _state.paused or paused
        shield, _state.shield = _state.shield, None
        assertion_id, _state.sleep_assertion = _state.sleep_assertion, 0
    if assertion_id:
        _release_display_awake(assertion_id)
    if lock:
        lock_now()
    if shield is not None and shield.poll() is None:
        try:
            if shield.stdin is not None:
                shield.stdin.write(b"lock\n" if lock else b"nolock\n")
                shield.stdin.flush()
                shield.stdin.close()
            shield.wait(timeout=3)
        except Exception:
            shield.kill()


def _watch() -> None:
    """Lock again on physical input, when the shield is gone, when the turns are done or idle; clear the
    pause once the user has unlocked by hand."""
    from .shield import PHYSICAL_INPUT
    while True:
        time.sleep(0.5)
        with _state.lock:
            ours, shield, leases = _state.ours, _state.shield, dict(_state.leases)
            paused = _state.paused
        if ours:
            if shield is None or shield.poll() is not None:
                touched = shield is not None and shield.returncode == PHYSICAL_INPUT
                # The shield locked on physical input itself; any other end of it locks here.
                _relock(paused=touched, lock=not touched)
                continue
            if screen_locked():
                # Locked from elsewhere (the lid, the menu): it is no longer ours to close.
                _relock(lock=False)
                continue
            if not leases or time.monotonic() - max(leases.values()) > IDLE_SECONDS:
                _relock()
            continue
        if paused and not screen_locked():
            with _state.lock:
                if not _state.ours:
                    _state.paused = False
        if not paused:
            with _state.lock:
                if not _state.ours and not _state.paused:
                    _state.watching = False
                    return


# -- the setting -------------------------------------------------------------------------------

def apply_setting(value: object) -> str | None:
    """Turning ``computer_use.locked_use`` on installs the plug-in, off removes it; an error keeps it as it was."""
    try:
        if value is True:
            if not plugin.installed():
                plugin.install()
        else:
            if _state.ours:
                _relock()
            plugin.uninstall()
    except plugin.PluginError as exc:
        return str(exc)
    except Exception as exc:
        _log.warning("changing the unlock plug-in failed", exc_info=True)
        return f"the unlock plug-in could not be changed: {exc}"
    return None


__all__ = ["IDLE_SECONDS", "apply_setting", "enabled", "release", "screen_locked", "touch", "unlock"]
