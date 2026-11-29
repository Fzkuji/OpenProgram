"""The shield over every display while OpenProgram has unlocked the Mac, in a process of its own.

It covers each screen with a window that says OpenProgram is using the Mac,
above every other window and on every Space, taking no clicks, so nobody at
the Mac sees or uses the session while it is open. It watches the HID
system for physical input: OpenProgram's own steps are posted to processes
or made through Accessibility and never reach it, so any key, click or
pointer movement there is a person. Then it locks the screen at once and
exits with ``PHYSICAL_INPUT``; the worker pauses automatic unlock until the
user unlocks by hand. It also exits when the worker closes its stdin.
"""
from __future__ import annotations

import ctypes
import logging
import os
import select
import subprocess
import sys
import time

_log = logging.getLogger(__name__)

PHYSICAL_INPUT = 3
# Input in the first moments after the unlock is the unlock itself (its wake and its Return).
_GRACE = 1.0
_POLL = 0.1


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


def _parent_gone() -> bool:
    readable, _, _ = select.select([sys.stdin], [], [], 0)
    return bool(readable) and not os.read(sys.stdin.fileno(), 64)


def main() -> None:
    import AppKit
    import Quartz

    app = AppKit.NSApplication.sharedApplication()
    app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
    windows = [_cover(AppKit, screen) for screen in AppKit.NSScreen.screens()]
    started = time.monotonic()

    def physical_input() -> bool:
        elapsed = time.monotonic() - started
        if elapsed < _GRACE:
            return False
        since = Quartz.CGEventSourceSecondsSinceLastEventType(Quartz.kCGEventSourceStateHIDSystemState,
                                                              Quartz.kCGAnyInputEventType)
        return since < elapsed - _GRACE

    while True:
        if physical_input():
            lock_now()
            os._exit(PHYSICAL_INPUT)
        if _parent_gone():
            os._exit(0)
        until = AppKit.NSDate.dateWithTimeIntervalSinceNow_(_POLL)
        event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(AppKit.NSEventMaskAny, until,
                                                                   AppKit.NSDefaultRunLoopMode, True)
        if event is not None:
            app.sendEvent_(event)
    # The windows live as long as the loop: ``windows`` keeps them.


if __name__ == "__main__":
    main()
