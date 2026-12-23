"""How a Worker learns that something changed, instead of looking again.

Every background loop and every open window used to look again every few
seconds: an idle Worker spent seconds of processor time each minute finding
nothing new. Here a change is announced once and whoever waits on it wakes;
nothing runs while nothing changes. OpenCode works the same way: one bus,
file events from the operating system, and windows that are told.

Four sources announce a change:

* :func:`signal` from the code that made it, in this process.
* :func:`watch` for files another process writes (the CLI, a program's own
  process, the user editing a skill): ``file_events`` takes the operating
  system's notices, or looks where they come late, and signals the topic a
  path was registered under.
* ``process_exits.watch_process`` for a process another one depends on (a
  command's supervisor, the update controller): the operating system says
  when it ends, and its topic is signalled.
* :func:`publish` forwards a topic to the open windows as a ``changed``
  frame, so a window reads again when told instead of on a timer.

It sits at the bottom of the layers, beside the other operating-system
services, so the stores of every layer can signal; the server hands it the
way to reach windows.

Nothing here starts a thread until the Worker calls :func:`start_watching`
(file events and process exits) and :func:`set_publisher` (frames); in the CLI and in tests a
signal only wakes listeners, and a waiter looks on its own ``poll``.

A waiter (:func:`listen`) still wakes at a long ``resync`` interval, in case
an announcement was lost, and at the short ``poll`` interval its caller
gives in a process that did not start watching.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from typing import Callable, Iterable

from openprogram.host._platform import background_passes, file_events, process_exits
from openprogram.host._platform.file_events import Watched, file_state, unwatch, watch, watch_database

_log = logging.getLogger(__name__)

#: Changes to a published topic within this long go to the windows as one frame.
_PUBLISH_COALESCE_SECONDS = 0.2

_lock = threading.Lock()
_listeners: dict[str, set["Listener"]] = {}


class Listener:
    """Wakes when one of its topics is signalled.

    What was signalled since the last :meth:`wait` is kept, so a change made
    while the waiter was busy is not lost.
    """

    def __init__(self, topics: Iterable[str]) -> None:
        self.topics = tuple(dict.fromkeys(topics))
        self._condition = threading.Condition()
        self._pending: set[str] = set()
        self._closed = False

    def _add(self, key: str) -> None:
        with self._condition:
            self._pending.add(key)
            self._condition.notify_all()

    def wait(self, timeout: float | None) -> set[str]:
        """What changed, or an empty set once ``timeout`` passed.

        A key is ``topic`` or ``topic:key`` as it was signalled.
        """
        with self._condition:
            if not self._pending and not self._closed:
                self._condition.wait(timeout)
            pending, self._pending = self._pending, set()
            return pending

    def wake(self) -> None:
        """Wake the waiter without a change (a shutdown, a new deadline)."""
        self._add("")

    def close(self) -> None:
        with _lock:
            for topic in self.topics:
                listeners = _listeners.get(topic)
                if listeners is not None:
                    listeners.discard(self)
                    if not listeners:
                        _listeners.pop(topic, None)
        with self._condition:
            self._closed = True
            self._condition.notify_all()

    def __enter__(self) -> "Listener":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def listen(*topics: str) -> Listener:
    """A listener for ``topics``; close it when it is no longer wanted."""
    listener = Listener(topics)
    with _lock:
        for topic in listener.topics:
            _listeners.setdefault(topic, set()).add(listener)
    return listener


_callbacks: dict[str, list[Callable[[tuple[str, ...]], None]]] = {}


def subscribe(topic: str, callback: Callable[[tuple[str, ...]], None]) -> Callable[[], None]:
    """Call ``callback(keys)`` on the signalling thread each time ``topic``
    is signalled; for a loop that already waits on its own event. It must
    be quick (set an event) and must not raise. Returns the unsubscribe."""
    with _lock:
        _callbacks.setdefault(topic, []).append(callback)

    def unsubscribe() -> None:
        with _lock:
            known = _callbacks.get(topic, [])
            if callback in known:
                known.remove(callback)

    return unsubscribe


def signal(topic: str, *keys: str) -> None:
    """Announce that ``topic`` changed, for ``keys`` when given (a
    conversation, a job). Cheap when nobody listens."""
    with _lock:
        listeners = tuple(_listeners.get(topic, ()))
        callbacks = tuple(_callbacks.get(topic, ()))
        published = topic in _published
    if listeners:
        marks = [f"{topic}:{key}" for key in keys if key] or [topic]
        for listener in listeners:
            for mark in marks:
                listener._add(mark)
    for callback in callbacks:
        try:
            callback(keys)
        except Exception:  # noqa: BLE001 - a subscriber never breaks the writer
            _log.warning("change callback for %s failed", topic, exc_info=True)
    if published:
        _queue_publish(topic, keys)


def wait_for(listener: Listener, *, resync: float, poll: float | None = None,
             due: float | None = None) -> set[str]:
    """Wait on ``listener`` until a change, the next ``due`` time
    (``time.time()``), or ``resync`` seconds.

    ``poll`` is how often to look where nothing started watching; a
    loop that relies on :func:`watch` passes it.
    """
    timeout = resync
    if poll is not None and not file_events_available():
        timeout = min(timeout, poll)
    if due is not None:
        timeout = min(timeout, max(0.0, due - time.time()))
    background_passes.rest()  # A loop's thread: from one wait to the next is a pass of it.
    changed = listener.wait(timeout)
    background_passes.woke("signal" if changed else "interval")
    return changed


# -- Windows ---------------------------------------------------------------

_published: set[str] = set()
_publish_pending: dict[str, set[str]] = {}
_publish_scheduled = False
#: ``schedule(delay, callback)`` on the server's event loop and ``emit(frame)``
#: to the windows, installed by the server when it starts; without them
#: there are no windows to tell.
_schedule: Callable[[float, Callable[[], None]], None] | None = None
_emit: Callable[[dict], None] | None = None
#: The frames sent lately, as ``(time.monotonic(), topic, keys or None)``, so a
#: window whose socket opens after its first reads is told only what changed
#: since it loaded (:func:`changed_since`) instead of reading everything again.
_RECENT_SECONDS = 600.0
_RECENT_LIMIT = 4096
_recent: deque[tuple[float, str, tuple[str, ...] | None]] = deque()
#: Since when :data:`_recent` holds every frame sent: the publisher's start, or
#: the newest frame dropped from it.
_recent_complete_since: float | None = None


def publish(*topics: str) -> None:
    """Forward ``topics`` to the open windows as ``changed`` frames."""
    with _lock:
        _published.update(topics)


def set_publisher(schedule: Callable[[float, Callable[[], None]], None] | None,
                  emit: Callable[[dict], None] | None = None) -> None:
    """Install how frames are sent later (the server's event loop) and
    how a frame reaches the windows, or none."""
    global _schedule, _emit, _publish_scheduled, _recent_complete_since
    with _lock:
        _schedule = schedule if emit is not None else None
        _emit = emit
        _publish_scheduled = False
        _publish_pending.clear()
        _recent.clear()
        _recent_complete_since = time.monotonic() if emit is not None else None


def changed_since(seconds_ago: float, *, margin: float = 0.0) -> list[dict] | None:
    """The topics sent to the windows in the last ``seconds_ago`` seconds,
    one entry per topic with its keys merged (``None`` for everything), or
    ``None`` when this Worker cannot tell: it was not sending that long, or
    the frames of that time are no longer kept. ``margin`` is the part of
    ``seconds_ago`` the asker added for safety: a page that this Worker
    served soon after its start cannot have missed what came before it."""
    now = time.monotonic()
    start = now - max(0.0, seconds_ago)
    with _lock:
        if _recent_complete_since is None or start + max(0.0, margin) <= _recent_complete_since:
            return None
        merged: dict[str, set[str] | None] = {}
        for at, topic, keys in _recent:
            if at < start:
                continue
            if keys is None or merged.get(topic, set()) is None:
                merged[topic] = None
            else:
                merged.setdefault(topic, set()).update(keys)  # type: ignore[union-attr]
    return [{"topic": topic, "keys": None if keys is None else sorted(keys)}
            for topic, keys in merged.items()]


def _remember(topic: str, keys: tuple[str, ...] | None) -> None:
    global _recent_complete_since
    now = time.monotonic()
    with _lock:
        _recent.append((now, topic, keys))
        while _recent and (len(_recent) > _RECENT_LIMIT or _recent[0][0] < now - _RECENT_SECONDS):
            dropped, _topic, _keys = _recent.popleft()
            if _recent_complete_since is not None:
                _recent_complete_since = max(_recent_complete_since, dropped)


def _queue_publish(topic: str, keys: tuple[str, ...]) -> None:
    global _publish_scheduled
    with _lock:
        schedule = _schedule
        if schedule is None:
            return
        known = _publish_pending.setdefault(topic, set())
        known.update(key for key in keys if key)
        if not keys:
            known.add("")
        if _publish_scheduled:
            return
        _publish_scheduled = True
    try:
        schedule(_PUBLISH_COALESCE_SECONDS, _flush_publish)
    except Exception:  # noqa: BLE001 - the loop is closing
        with _lock:
            _publish_scheduled = False


def _flush_publish() -> None:
    global _publish_scheduled
    with _lock:
        pending = dict(_publish_pending)
        _publish_pending.clear()
        _publish_scheduled = False
    emit = _emit
    if not pending or emit is None:
        return
    for topic, keys in pending.items():
        everything = "" in keys
        _remember(topic, None if everything else tuple(sorted(keys)))
        try:
            emit({"type": "changed", "topic": topic,
                           "keys": None if everything else sorted(keys)})
        except Exception:  # noqa: BLE001 - a window reads again when it reconnects
            _log.debug("changed frame for %s was not sent", topic, exc_info=True)


# -- Files -----------------------------------------------------------------

def file_events_available() -> bool:
    """Whether file changes reach :func:`watch`'s topics: this process has
    started watching. Where the operating system tells of them late or not at
    all, ``file_events`` looks itself."""
    return file_events.running()


def start_watching() -> None:
    """Begin taking file events for every path :func:`watch` registered,
    before or after, and process exits for every process
    ``process_exits.watch_process`` registered. The Worker calls this once;
    elsewhere (the CLI, tests) registrations are only kept and waiters look
    on their ``poll``."""
    process_exits.start()
    file_events.start()


def stop_watching() -> None:
    """End the file and process watcher threads (the Worker is stopping)."""
    process_exits.stop()
    file_events.stop()


def _wake_every_listener() -> None:
    """Each waiter picks up its short ``poll``."""
    with _lock:
        listeners = {listener for group in _listeners.values() for listener in group}
    for listener in listeners:
        listener.wake()


file_events.announce_files(lambda topic, *keys: signal(topic, *keys), _wake_every_listener)

# A process that ends is announced like any other change.
process_exits.announce_exits(lambda topic, key: signal(topic, key))


__all__ = [
    "Listener", "Watched", "changed_since", "file_events_available", "file_state", "listen", "publish", "set_publisher",
    "signal", "start_watching", "stop_watching", "subscribe", "unwatch", "wait_for",
    "watch", "watch_database",
]
