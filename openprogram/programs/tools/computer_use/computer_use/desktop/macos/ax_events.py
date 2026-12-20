"""macOS Accessibility notifications and process exits, on one run-loop thread.

A worker has no main run loop, so nothing that AppKit delivers there (the
NSWorkspace launch, activate and terminate notifications among them) ever
arrives; measured: an observer on the workspace notification centre in the
worker gets nothing. What does arrive on a thread of its own:

* ``AXObserver`` callbacks, once the observer's run-loop source is added to
  that thread's CFRunLoop;
* a kqueue ``EVFILT_PROC``/``NOTE_EXIT`` per process, read through a
  CFFileDescriptor on the same loop. It also keeps the loop running while
  no observer is added.

:class:`AXEventLoop` runs that thread and keeps one observer per process.
:class:`ScreenEvents` uses it to hear about any window of any application
changing, for the control overlay (``window_watch``).
"""
from __future__ import annotations

import contextlib
import logging
import os
import select
import threading
from typing import Any, Callable, Iterable

_log = logging.getLogger(__name__)

AX_SUCCESS = 0
AX_ALREADY_REGISTERED = -25209  # kAXErrorNotificationAlreadyRegistered

# What changes where windows are, registered on each application element:
# a notification registered on the application comes for any element in it.
SCREEN_NOTIFICATIONS = ("AXWindowCreated", "AXMoved", "AXResized", "AXUIElementDestroyed",
                        "AXWindowMiniaturized", "AXWindowDeminiaturized", "AXFocusedWindowChanged",
                        "AXApplicationActivated", "AXApplicationDeactivated", "AXApplicationHidden",
                        "AXApplicationShown")


class AXEventLoop:
    """One CFRunLoop thread with an Accessibility observer per process.

    ``on_notification(pid, element, name)`` runs on the CFRunLoop thread and
    ``on_exit(pid)`` runs on a lightweight kqueue watcher thread; both must be
    quick. Raises when the loop cannot start or this process has no
    Accessibility access.
    """

    def __init__(self, on_notification: Callable[[int, Any, str], None], on_exit: Callable[[int], None],
                 *, name: str) -> None:
        import ApplicationServices
        import CoreFoundation
        import objc

        if not ApplicationServices.AXIsProcessTrusted():
            raise RuntimeError("No Accessibility access.")
        self._ax = ApplicationServices
        self._cf = CoreFoundation
        self._on_notification = on_notification
        self._on_exit_pid = on_exit
        # PyObjC passes a Python callable as an observer callback only once
        # it is wrapped for that signature.
        self._callback = objc.callbackFor(ApplicationServices.AXObserverCreate)(
            lambda observer, element, notification, refcon: self._on_ax(element, notification))
        self._lock = threading.Lock()
        self._observers: dict[int, tuple[Any, Any]] = {}   # pid -> (observer, run-loop source)
        self._closed = False
        self._loop: Any = None
        self._started = threading.Event()
        self._wake = threading.Event()
        self._kqueue: Any = None
        self._wake_r = -1
        self._wake_w = -1
        self._thread: threading.Thread | None = None
        self._kqueue_thread: threading.Thread | None = None
        try:
            self._kqueue = select.kqueue()
            self._wake_r, self._wake_w = os.pipe()
            self._kqueue.control(
                [select.kevent(self._wake_r, filter=select.KQ_FILTER_READ, flags=select.KQ_EV_ADD)],
                0,
            )
            self._thread = threading.Thread(target=self._run, name=name, daemon=True)
            self._kqueue_thread = threading.Thread(target=self._run_kqueue, name=f"{name}-kqueue", daemon=True)
            self._thread.start()
            self._kqueue_thread.start()
            if not self._started.wait(5) or self._loop is None:
                raise RuntimeError("The window event loop did not start.")
        except BaseException:
            self.close()
            raise

    def _run(self) -> None:
        cf = self._cf
        try:
            loop = cf.CFRunLoopGetCurrent()
            with self._lock:
                self._loop = loop
        except Exception:
            _log.debug("AXEventLoop failed to acquire CFRunLoop", exc_info=True)
            self._started.set()
            return
        self._started.set()
        while True:
            with self._lock:
                if self._closed:
                    break
                has_sources = bool(self._observers)
            if has_sources:
                cf.CFRunLoopRunInMode(cf.kCFRunLoopDefaultMode, 0.5, False)
            else:
                self._wake.wait(0.5)
                self._wake.clear()

    def _run_kqueue(self) -> None:
        while True:
            with self._lock:
                if self._closed:
                    return
            try:
                events = self._kqueue.control(None, 16, 0.5)
            except OSError:
                with self._lock:
                    if self._closed:
                        return
                _log.debug("AXEventLoop kqueue control failed", exc_info=True)
                return
            self._handle_kqueue_events(events)

    def _handle_kqueue_events(self, events) -> None:
        for event in events:
            if event.filter == select.KQ_FILTER_READ and event.ident == self._wake_r:
                with contextlib.suppress(OSError):
                    os.read(self._wake_r, 64)
                continue
            if event.filter == select.KQ_FILTER_PROC:
                try:
                    self._on_exit_pid(int(event.ident))
                except Exception:
                    _log.debug("AXEventLoop on_exit handler failed pid=%s", event.ident, exc_info=True)

    def _on_ax(self, element, notification) -> None:
        try:
            self._on_notification(self.pid_of(element), element, str(notification))
        except Exception:
            _log.debug("AXEventLoop notification handler failed notification=%s", notification, exc_info=True)

    def pid_of(self, element) -> int:
        try:
            error, pid = self._ax.AXUIElementGetPid(element, None)
            return int(pid) if error == AX_SUCCESS else 0
        except Exception:
            return 0

    def equal(self, a, b) -> bool:
        return bool(self._cf.CFEqual(a, b))

    # ------------------------------------------------------------------ observers
    def observe(self, pid: int, element: Any, names: Iterable[str]) -> bool:
        """Observe ``names`` on ``element`` of process ``pid``; whether any took."""
        if pid <= 0 or element is None:
            return False
        ax, cf = self._ax, self._cf
        with self._lock:
            if self._closed or self._loop is None:
                return False
            entry = self._observers.get(pid)
            created = entry is None
            if created:
                error, observer = ax.AXObserverCreate(pid, self._callback, None)
                if error != AX_SUCCESS or observer is None:
                    return False
                entry = (observer, ax.AXObserverGetRunLoopSource(observer))
            codes = [ax.AXObserverAddNotification(entry[0], element, name, None) for name in names]
            if not any(code in (AX_SUCCESS, AX_ALREADY_REGISTERED) for code in codes):
                return False
            if created:
                self._observers[pid] = entry
                cf.CFRunLoopAddSource(self._loop, entry[1], cf.kCFRunLoopDefaultMode)
                with contextlib.suppress(OSError):
                    self._kqueue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC,
                                                        flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
                                                        fflags=select.KQ_NOTE_EXIT)], 0)
            loop = self._loop
            self._wake.set()
        cf.CFRunLoopWakeUp(loop)
        return True

    def unobserve(self, pid: int, element: Any, names: Iterable[str]) -> None:
        with self._lock:
            entry = self._observers.get(pid)
        if entry is None:
            return
        for name in names:
            with contextlib.suppress(Exception):
                self._ax.AXObserverRemoveNotification(entry[0], element, name)

    def drop(self, pid: int) -> None:
        """Stop observing process ``pid`` at all."""
        with self._lock:
            entry = self._observers.pop(pid, None)
            loop = self._loop
        if entry is None:
            return
        if loop is not None:
            with contextlib.suppress(Exception):
                self._cf.CFRunLoopRemoveSource(loop, entry[1], self._cf.kCFRunLoopDefaultMode)
        if self._kqueue is not None:
            with contextlib.suppress(OSError):
                # Gone with the process already when it exited.
                self._kqueue.control([select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_DELETE)], 0)

    def observed(self) -> set[int]:
        with self._lock:
            return set(self._observers)

    def close(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            self._started.wait(1.0)
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop
            self._wake.set()
        if self._wake_w >= 0:
            with contextlib.suppress(OSError):
                os.write(self._wake_w, b"\x00")
        for pid in list(self.observed()):
            self.drop(pid)
        if loop is not None:
            with contextlib.suppress(Exception):
                self._cf.CFRunLoopStop(loop)
                self._cf.CFRunLoopWakeUp(loop)
        current = threading.current_thread()
        if self._thread is not None and self._thread.is_alive() and current is not self._thread:
            self._thread.join(2)
        if self._kqueue_thread is not None and self._kqueue_thread.is_alive() and current is not self._kqueue_thread:
            self._kqueue_thread.join(2)
        if self._kqueue is not None:
            with contextlib.suppress(OSError):
                self._kqueue.close()
        for fd_attr in ("_wake_r", "_wake_w"):
            fd = getattr(self, fd_attr, -1)
            if fd >= 0:
                setattr(self, fd_attr, -1)
                with contextlib.suppress(OSError):
                    os.close(fd)


def window_owners(rows: Iterable[dict], own_pid: int) -> set[int]:
    """The processes with an ordinary window on screen: the ones whose
    windows can cover another. The App's own process is left out."""
    out = set()
    for row in rows:
        pid = int(row.get("kCGWindowOwnerPID", 0) or 0)
        if pid > 0 and pid != own_pid and row.get("kCGWindowLayer", 0) == 0:
            out.add(pid)
    return out


class ScreenEvents:
    """Calls ``changed()`` when any window of an observed application is
    created, moved, resized, minimized, restored or closed, focus moves
    between windows or applications, or an observed process exits.

    The worker cannot hear about launches (see the module note), so the
    applications to observe come from the window list: :meth:`track` with
    the owners of the windows on screen, each time the list is read. A new
    application usually activates, which deactivates an observed one, and
    the next read adds it.
    """

    def __init__(self, changed: Callable[[], None]) -> None:
        import ApplicationServices

        self._ax = ApplicationServices
        self._changed = changed
        self._loop = AXEventLoop(lambda _pid, _element, _name: changed(), self._exited,
                                 name="window-overlay-events")
        self._refused: set[int] = set()

    def _exited(self, pid: int) -> None:
        self._loop.drop(pid)
        self._refused.discard(pid)
        self._changed()

    def track(self, pids: Iterable[int]) -> None:
        """Observe these processes too. One stays observed until it exits:
        its windows may be minimized or hidden now and come back later."""
        for pid in set(pids) - self._loop.observed() - self._refused:
            element = self._ax.AXUIElementCreateApplication(pid)
            if not self._loop.observe(pid, element, SCREEN_NOTIFICATIONS):
                # A process that answers no observer (a system agent) is not asked again.
                self._refused.add(pid)

    def close(self) -> None:
        self._loop.close()


__all__ = ["AXEventLoop", "SCREEN_NOTIFICATIONS", "ScreenEvents", "window_owners"]
