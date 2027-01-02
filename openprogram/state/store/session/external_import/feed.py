"""What other apps write, as batches for the Worker: the loop around ``live.Follower``.

:class:`Feed` waits until a file changed, reads what is new and hands it out,
one batch at a time (:meth:`Feed.next`). ``live.run`` writes each and asks
again. It runs in the ``follow`` process (``operations/utility_host``), or on
a thread of the Worker where there is none.

A process that ends in the middle of a pass loses nothing: what it had read is
not written, what was written says so itself (``followed``), and a new one begins with a
pass over everything.
"""
from __future__ import annotations

import gc
import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from openprogram.host._platform import changes, file_events
from . import engine_turns, live

_log = logging.getLogger(__name__)

#: ``next`` answers after this long even when nothing changed.
WAIT_SECONDS = 30.0
#: Changes in the apps' folders, keyed by path.
FILES_TOPIC = "app.conversations.files"


class _NotWritten(Exception):
    """The batch was read and could not be written: the pass ends."""


class Feed:
    """One caller at a time in :meth:`next`; :meth:`tell` and :meth:`close` from any thread."""

    def __init__(self, follower: Optional[live.Follower] = None) -> None:
        if follower is None:
            follower = live.Follower()
            follower.batch_size = live.SYNC_BATCH_SIZE
        self.follower = follower
        #: Guards what follows and wakes ``next``.
        self._cond = threading.Condition()
        self._moved: set[str] = set()
        self._opened: set[str] = set()
        self._watching: set[str] = set()
        #: The number of the last full pass asked for, and of the last one that is through.
        self._asked = 0
        self._through = 0
        self._closed = False
        #: The apps' folders with their watches, from the first full pass on.
        self._watched: dict[Path, changes.Watched] = {}
        self._unsubscribe: Optional[Callable[[], None]] = None
        #: The pass at work, whether it is a full one, and the number the last full one answers.
        self._steps: Optional[live.Steps] = None
        self._full = False
        self._answers = 0
        #: Whether anything was said of the activity. The Worker may still show what a process
        #: before this one said, so the first pass says it even where nothing is going on.
        self._said_activity = False
        #: Counts the batches handed out: an answer to another is of a process before this one.
        self._batch = 0
        self._last_full = self._last_pass = float("-inf")
        self._look_at = 0.0

    def tell(self, opened: Iterable[str] = (), asked: int = 0,
             watching: Optional[Iterable[str]] = None) -> None:
        """Look at the conversations ``opened`` here, or at everything (pass number ``asked``), next."""
        with self._cond:
            opened_list = list(opened)
            if opened_list:
                self._opened.update(opened_list)
                # Ensure a newly opened conversation does not wait for a tapered 5s hot poll.
                self._look_at = 0.0
            if watching is not None:
                new_watching = {sid for sid in watching if sid}
                if new_watching != self._watching:
                    added = new_watching - self._watching
                    self._watching = new_watching
                    if added:
                        self._opened.update(added)
                        self._look_at = 0.0
            self._asked = max(self._asked, asked)
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()
        self._watch(())
        if self._unsubscribe is not None:
            self._unsubscribe()

    def next(self, written: Optional[dict[str, Any]] = None,
             starting: Optional[Callable[[Optional[Path]], bool]] = None) -> dict[str, Any]:
        """Wait for something to say: a ``batch`` to write, or, once a pass is over, the
        ``activity`` when it moved on, what the apps show (``standing``, after a full pass
        or when one shows or has archived others than before) and
        the number of the last pass asked for that is ``through``.

        ``written`` answers the batch before; without its ``wanted`` it was not written."""
        if starting is not None:
            self.follower.starting = starting
        deadline = time.monotonic() + WAIT_SECONDS
        while True:
            if self._steps is None:
                written = None
                if not self._wait(deadline):
                    return {}
                self._steps = self._begin()
            elif written is None or written.get("batch") != self._batch:
                written = {}
            try:
                if written is None:
                    batch = next(self._steps)
                elif "wanted" in written:
                    batch = self._steps.send(written)
                else:
                    batch = self._steps.throw(_NotWritten())
            except StopIteration as over:
                self._steps = None
                if answer := self._over(over.value):
                    return answer
            except Exception as failed:  # noqa: BLE001 - the next full pass tries again
                # Not at once: whoever asked for this pass is told by the Worker.
                self._steps, self._through = None, self._answers
                if not isinstance(failed, _NotWritten):
                    raise
            else:
                self._batch += 1
                return {"batch": {**batch, "batch": self._batch}}

    def _reconcile_seconds(self) -> float:
        return (live.RECONCILE_SECONDS if file_events.running()
                else min(live.RECONCILE_SECONDS, live.FALLBACK_RECONCILE_SECONDS))

    def _wait(self, deadline: float) -> bool:
        """Until a file changed, something rested, or a full pass is due. False: nothing did
        before ``deadline``."""
        follower = self.follower
        with self._cond:
            while not self._closed:
                now = time.monotonic()
                rested_at = self._last_pass + live.MIN_WAKE_INTERVAL_SECONDS
                if now >= rested_at:
                    waiting = follower.next_due()
                    due = min(self._last_full + self._reconcile_seconds(), float("inf") if waiting is None else waiting)
                    if self._moved or self._opened or self._asked > self._answers or due <= now:
                        if self._opened:
                            self._look_at = 0.0
                            return True
                        if self._asked > self._answers or due <= now:
                            return True
                        resting = follower.resting_until(self._moved, now)
                        if resting is None:
                            return True
                        # Coalesce bursts on resting expensive background transcripts while still
                        # polling activity at most every HOT_WARM_SECONDS.
                        coalesced = min(resting, self._last_pass + live.HOT_WARM_SECONDS)
                        if coalesced <= now:
                            return True
                        due = min(due, coalesced)
                    if now >= deadline:
                        return False
                    if follower.looks:
                        if now >= self._look_at:
                            self._moved |= follower.hot_changed()
                            self._look_at = now + follower.hot_interval(now)
                            continue
                        due = min(due, self._look_at)
                    rested_at = min(due, deadline)
                self._cond.wait(max(0.0, rested_at - now))
        return False

    def _begin(self) -> live.Steps:
        now = time.monotonic()
        with self._cond:
            # Not again for one already begun: what it left for later needs no second listing.
            self._full = now - self._last_full >= self._reconcile_seconds() or self._asked > self._answers
            self._answers = self._asked if self._full else self._answers
        if self._full:
            self._last_full = now
            self._follow_roots()
        with self._cond:
            paths, self._moved = self._moved, set()
            opened, self._opened = self._opened, set()
            watching = set(self._watching)
        if self.follower.looks:
            paths |= self.follower.hot_changed()
        self._last_pass = now
        return self.follower.steps(self._full, paths, opened, watching=watching)

    def _over(self, activity: Optional[dict[str, dict]]) -> dict[str, Any]:
        """What there is to say at the end of a pass."""
        if getattr(self.follower, "_heavy_pass", False):
            self.follower._heavy_pass = False
            gc.collect()
        said: dict[str, Any] = {}
        if activity is not None or not self._said_activity:
            said["activity"], self._said_activity = self.follower.activity, True
        if self._full or self.follower.shows_other:
            self._full = False
            said["standing"] = self.follower.standing()
        # A pass comes to an end with the last conversation it left for later.
        if self._answers > self._through and self.follower.next_due() != 0.0:
            said["through"] = self._through = self._answers
        return said

    def _follow_roots(self) -> None:
        if self._unsubscribe is None:
            self._unsubscribe = changes.subscribe(FILES_TOPIC, self._told)
        self._watch(self.follower.roots())

    def _watch(self, roots: Iterable[Path]) -> None:
        roots = set(roots)
        for root in roots - self._watched.keys():
            self._watched[root] = changes.watch(root, FILES_TOPIC, recursive=True, key=str,
                                                gather=live.GATHER_SECONDS)
        for root in self._watched.keys() - roots:
            self._watched.pop(root).close()

    def _told(self, paths: tuple[str, ...]) -> None:
        mine = self.follower.told(paths)
        with self._cond:
            if not paths:  # anything may have changed: a full pass is due
                self._last_full = float("-inf")
            elif mine:
                self._moved |= mine
            else:
                return
            self._cond.notify_all()


# In the ``follow`` process

_feed: Optional[Feed] = None
_feed_lock = threading.Lock()


def _this_process() -> Feed:
    global _feed
    with _feed_lock:
        if _feed is None:
            from openprogram.state.store.session.change_notices import forbid_writes
            forbid_writes()
            # The Worker has its own; in this process nothing else takes file events.
            file_events.start(label="follow")
            _feed = Feed()
        return _feed


def follow_next(written: Optional[dict[str, Any]], turns: list, opened: list[str], asked: int,
                watching: Optional[list[str]] = None, *,
                starting: Optional[Callable[[Any], bool]] = None) -> dict[str, Any]:
    """The ``follow.next`` job. ``turns``: the engine turns of the Worker (``engine_turns.counts``)."""
    feed = _this_process()
    engine_turns.take(turns)
    feed.tell(opened, asked, watching=watching)
    return feed.next(written, starting)


def follow_tell(turns: list, opened: list[str], asked: int,
                watching: Optional[list[str]] = None) -> None:
    """What the Worker has to say while ``follow_next`` waits or reads."""
    engine_turns.take(turns)
    _this_process().tell(opened, asked, watching=watching)


__all__ = ["Feed", "follow_next", "follow_tell"]
