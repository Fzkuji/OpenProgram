"""The shield over every display while OpenProgram has unlocked the Mac, in a process of its own.

It covers each screen with a window that says OpenProgram is using the Mac,
above every other window and on every Space, taking no clicks, so nobody at
the Mac sees or uses the session while it is open. It watches the HID
system for physical input: OpenProgram's own steps are posted to processes,
made through Accessibility, or stamped with ``SYNTHETIC_EVENT_USER_DATA``,
so any untagged key, click or pointer movement there is a person. Then it
locks the screen at once and exits with ``PHYSICAL_INPUT``; the worker
pauses automatic unlock until the user unlocks by hand. If the parent
worker crashes (``stdin`` hits EOF or reparents), the shield locks the
screen immediately before exiting.
"""
from __future__ import annotations

import ctypes
import logging
import os
import select
import subprocess
import sys
import threading
import time

from ..skylight import FIELD_EVENT_SOURCE_USER_DATA, is_openprogram_synthetic

_log = logging.getLogger(__name__)

PHYSICAL_INPUT = 3
# Input in the first moments after the unlock is the unlock itself (its wake and its Return).
_GRACE = 1.0
_POLL = 0.1
_TAP_DISABLED = 0xFFFFFFFE


def lock_now() -> None:
    """Lock the screen immediately, as Control-Command-Q does."""
    try:
        login = ctypes.CDLL("/System/Library/PrivateFrameworks/login.framework/Versions/Current/login")
        login.SACLockScreenImmediate.restype = ctypes.c_int
        login.SACLockScreenImmediate()
        return
    except Exception:
        _log.debug("SACLockScreenImmediate unavailable; sleeping the display instead", exc_info=True)
    subprocess.run(["/usr/bin/pmset", "displaysleepnow"], check=False)


def has_physical_input_since_grace(elapsed: float, since: float, grace: float = _GRACE) -> bool:
    """Fallback HID idle-timer check: whether the latest input event occurred at or after ``grace``."""
    return elapsed >= grace and since >= 0.0 and (elapsed - since) >= grace


def _handle_parent_pipe_bytes(data: bytes) -> str:
    """Handle bytes (or EOF ``b""``) read from parent stdin pipe; crash EOF always locks closed."""
    if not data:
        lock_now()
        return "exit"
    token = data.strip().lower()
    if b"nolock" in token:
        return "exit"
    lock_now()
    return "exit"


def _parent_action(parent_pid: int) -> str | None:
    if os.getppid() != parent_pid:
        lock_now()
        return "exit"
    readable, _, _ = select.select([sys.stdin], [], [], 0)
    if not readable:
        return None
    try:
        data = os.read(sys.stdin.fileno(), 64)
    except OSError:
        data = b""
    return _handle_parent_pipe_bytes(data)


def _cover(AppKit, screen):
    frame = screen.frame()
    window = AppKit.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
        frame, AppKit.NSWindowStyleMaskBorderless, AppKit.NSBackingStoreBuffered, False)
    window.setLevel_(AppKit.NSScreenSaverWindowLevel)
    window.setOpaque_(True)
    window.setBackgroundColor_(AppKit.NSColor.colorWithCalibratedRed_green_blue_alpha_(0.06, 0.06, 0.09, 1.0))
    window.setIgnoresMouseEvents_(True)
    window.setHasShadow_(False)
    window.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                  | AppKit.NSWindowCollectionBehaviorStationary
                                  | AppKit.NSWindowCollectionBehaviorIgnoresCycle
                                  | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary)
    content = window.contentView()
    width, height = frame.size.width, frame.size.height
    for text, size, y, alpha in (("OpenProgram is using this Mac", 28, height / 2 + 8, 1.0),
                                 ("Press any key or touch the pointer to lock it again.", 15, height / 2 - 30, 0.65)):
        label = AppKit.NSTextField.labelWithString_(text)
        label.setFont_(AppKit.NSFont.systemFontOfSize_weight_(size, AppKit.NSFontWeightSemibold if size > 20
                                                               else AppKit.NSFontWeightRegular))
        label.setTextColor_(AppKit.NSColor.colorWithCalibratedWhite_alpha_(1.0, alpha))
        label.setAlignment_(AppKit.NSTextAlignmentCenter)
        label.setFrame_(((0, y), (width, size * 1.6)))
        content.addSubview_(label)
    window.orderFrontRegardless()
    return window


def _screen_signature(AppKit) -> tuple:
    sig = []
    for screen in AppKit.NSScreen.screens() or []:
        f = screen.frame()
        desc = screen.deviceDescription() or {}
        num = int(desc.get("NSScreenNumber") or 0)
        sig.append((num, float(f.origin.x), float(f.origin.y), float(f.size.width), float(f.size.height)))
    return tuple(sig)


def _install_physical_input_tap(started: float, detected: threading.Event):
    """Install a listen-only CGEventTap on the main run loop ignoring OpenProgram's synthetic events."""
    try:
        cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
        cf = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ptr = ctypes.c_void_p
        cb_type = ctypes.CFUNCTYPE(ptr, ptr, ctypes.c_uint32, ptr, ptr)
        cg.CGEventTapCreate.restype = ptr
        cg.CGEventTapCreate.argtypes = [
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint64, cb_type, ptr,
        ]
        cg.CGEventTapEnable.argtypes = [ptr, ctypes.c_bool]
        cg.CGEventGetIntegerValueField.restype = ctypes.c_int64
        cg.CGEventGetIntegerValueField.argtypes = [ptr, ctypes.c_uint32]
        cf.CFMachPortCreateRunLoopSource.restype = ptr
        cf.CFMachPortCreateRunLoopSource.argtypes = [ptr, ptr, ctypes.c_long]
        cf.CFRunLoopGetCurrent.restype = ptr
        cf.CFRunLoopAddSource.argtypes = [ptr, ptr, ptr]
        common = ptr.in_dll(cf, "kCFRunLoopCommonModes")

        holder: dict[str, object] = {}

        def on_event(proxy, kind, event, refcon):
            if kind >= _TAP_DISABLED:
                port = holder.get("port")
                if port:
                    cg.CGEventTapEnable(port, True)
                return event
            if time.monotonic() - started < _GRACE:
                return event
            user_data = int(cg.CGEventGetIntegerValueField(event, FIELD_EVENT_SOURCE_USER_DATA))
            if not is_openprogram_synthetic(user_data):
                detected.set()
            return event

        callback = cb_type(on_event)
        # Mouse down/move/drag, key down, flags changed, scroll wheel, tablet/other pointer events:
        input_types = (1, 2, 3, 4, 5, 6, 7, 10, 12, 22, 25, 26, 27)
        mask = 0
        for kind in input_types:
            mask |= 1 << kind
        # kCGHIDEventTap=0, kCGHeadInsertEventTap=0, kCGEventTapOptionListenOnly=1
        port = cg.CGEventTapCreate(0, 0, 1, mask, callback, None)
        if not port:
            return None
        source = cf.CFMachPortCreateRunLoopSource(None, port, 0)
        cf.CFRunLoopAddSource(cf.CFRunLoopGetCurrent(), source, common)
        holder.update(port=port, source=source, callback=callback)
        return holder
    except Exception:
        _log.debug("listen-only physical input tap unavailable; falling back to HID idle timer", exc_info=True)
        return None


def main() -> None:
    import AppKit
    import objc
    import Quartz

    parent_pid = os.getppid()
    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    windows = [_cover(AppKit, screen) for screen in AppKit.NSScreen.screens()]
    last_screens = _screen_signature(AppKit)
    screens_dirty = threading.Event()

    class _ScreenObserver(AppKit.NSObject):
        def screensChanged_(self, _notification):
            screens_dirty.set()

    observer = _ScreenObserver.alloc().init()
    AppKit.NSNotificationCenter.defaultCenter().addObserver_selector_name_object_(
        observer, objc.selector(observer.screensChanged_, signature=b"v@:@"),
        AppKit.NSApplicationDidChangeScreenParametersNotification, None,
    )

    started = time.monotonic()
    physical_detected = threading.Event()
    tap_handle = _install_physical_input_tap(started, physical_detected)

    def sync_screens() -> None:
        nonlocal windows, last_screens
        current = _screen_signature(AppKit)
        if not screens_dirty.is_set() and current == last_screens:
            return
        screens_dirty.clear()
        if current == last_screens:
            return
        old_windows = windows
        windows = [_cover(AppKit, screen) for screen in AppKit.NSScreen.screens()]
        for old in old_windows:
            old.orderOut_(None)
        last_screens = current

    def physical_input() -> bool:
        if physical_detected.is_set():
            return True
        if tap_handle is not None:
            return False
        elapsed = time.monotonic() - started
        since = float(Quartz.CGEventSourceSecondsSinceLastEventType(
            Quartz.kCGEventSourceStateHIDSystemState, Quartz.kCGAnyInputEventType,
        ))
        return has_physical_input_since_grace(elapsed, since, _GRACE)

    while True:
        sync_screens()
        if physical_input():
            lock_now()
            os._exit(PHYSICAL_INPUT)
        if _parent_action(parent_pid) == "exit":
            os._exit(0)
        until = AppKit.NSDate.dateWithTimeIntervalSinceNow_(_POLL)
        event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(AppKit.NSEventMaskAny, until,
                                                                   AppKit.NSDefaultRunLoopMode, True)
        if event is not None:
            app.sendEvent_(event)
    # Keep observer, tap_handle and windows alive for the lifetime of main().


if __name__ == "__main__":
    main()
