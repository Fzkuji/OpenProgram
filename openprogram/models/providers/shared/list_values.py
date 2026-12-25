"""What was worked out for each item of a list that grows at its end.

A conversation's messages, and the wire items made from them, are read as a
whole before every request: they are counted, sized, digested and searched.
Between two requests a few items are added and the others are the same
objects. :func:`view` finds the longest start a list shares with one seen
before, object by object, and keeps what was worked out for it; only the
items after it are worked out again.

An item that changed is another object, so nobody has to announce a change:
a shortened result, removed media, a compaction, a retry or another branch
is a list that shares a shorter start. The rule this rests on is that an
item is not altered in place once it was in a list handed to :func:`view`;
a reply still being streamed is therefore counted beside the list, never in
it. ``OPENPROGRAM_CHECK_KEPT_REQUESTS=1`` works every value out again and
raises when one differs (the test suite runs with it).

What is kept only ever grows. A list that leaves the kept one gets its own
copy of the shared start, so a reader never sees a value change under it and
two branches do not overwrite each other. All of it is bounded: by the lists
kept per first item, by their number, by the memory they hold on to, and by
age.
"""
from __future__ import annotations

import os
import threading
import time
from bisect import bisect_left
from collections import OrderedDict
from collections.abc import Callable, Iterable
from itertools import accumulate, compress, count, zip_longest
from operator import is_not, ne
from typing import Any

#: Lists kept that start with the same item: the messages as stored, as sent,
#: as shortened for this model, and one more branch.
PER_START = 4
#: Lists kept at once.
MAX_LISTS = 256
#: Memory the kept lists hold on to. The list used last is kept whatever its
#: size.
MAX_BYTES = 128 * 1024 * 1024
#: Memory of a message besides its text and media: its objects, its wire item
#: and what is worked out for both, measured on short tool steps.
MESSAGE_BYTES = 4 * 1024
#: A list not read for this long is dropped (twice the longest prompt cache).
MAX_AGE_S = 2 * 60 * 60.0

#: Values not worth looking for in another list.
_FEW = 32

CHECK_ENV = "OPENPROGRAM_CHECK_KEPT_REQUESTS"


def checking() -> bool:
    """Whether every kept value is worked out again and compared."""
    return os.environ.get(CHECK_ENV, "") == "1"


def shared_start(one: list[Any], other: list[Any]) -> int:
    """How many leading items of two lists are the same objects."""
    return next(compress(count(), map(is_not, one, other)), min(len(one), len(other)))


def equal_start(one: list[Any], other: list[Any]) -> int:
    """How many leading items of two lists are equal."""
    return next(compress(count(), map(ne, one, other)), min(len(one), len(other)))


class _Kept:
    """The items of one list and the columns worked out for them, append-only."""

    __slots__ = ("items", "columns", "sums", "found", "lock", "used", "size", "shared", "peers")

    def __init__(self, items: list[Any]) -> None:
        self.items = items
        self.columns: dict[Callable[[Any], Any], list[Any]] = {}
        self.sums: dict[Callable[[Any], Any], list[Any]] = {}
        #: Per function, how far it looked, and the positions and values found.
        self.found: dict[Callable[[Any], Any], tuple[list[int], list[int], list[Any]]] = {}
        self.lock = threading.RLock()
        self.used = time.monotonic()
        #: Memory the items hold, and the part of it a list this one was
        #: copied from holds too.
        self.size = 0
        self.shared = 0
        #: The kept lists that start with the same item, this one among them.
        self.peers: list[_Kept] = []

    def borrow(self, fn: Callable[[Any], Any], table: str, have: int, length: int) -> None:
        """Take what another list with the same start already worked out. Two
        lists of one conversation, as stored and as sent, part before either
        was asked everything. A column only grows, so it is read unlocked."""
        if length - have <= _FEW:
            return
        for peer in tuple(self.peers):
            theirs = getattr(peer, table).get(fn)
            if peer is self or theirs is None:
                continue
            known = theirs[0][0] if table == "found" else len(theirs)
            shared = min(shared_start(self.items, peer.items), known, length) if known > have else 0
            if shared <= have:
                continue
            if table == "found":
                looked, positions, values = self.found[fn]
                begin, end = bisect_left(theirs[1], have), bisect_left(theirs[1], shared)
                positions.extend(theirs[1][begin:end])
                values.extend(theirs[2][begin:end])
                looked[0] = shared
            else:
                getattr(self, table)[fn].extend(theirs[have:shared])
            have = shared

    def fork(self, length: int) -> "_Kept":
        """The first ``length`` items with what is known of them. Another
        thread may be working a column out meanwhile: columns only grow, and
        what is found counts up to where it was looked for."""
        other = _Kept(self.items[:length])
        other.columns = {fn: values[:length] for fn, values in self.columns.copy().items()}
        other.sums = {fn: values[:length] for fn, values in self.sums.copy().items()}
        for fn, (looked, positions, values) in self.found.copy().items():
            known = min(looked[0], length)
            end = bisect_left(positions, known)
            other.found[fn] = ([known], positions[:end], values[:end])
        return other


def _worked_out(fn: Callable[[Any], Any], items: Iterable[Any]) -> Iterable[Any]:
    for done, item in enumerate(items):
        if done and (done & 31) == 0:
            # A long list read for the first time leaves the other threads a turn.
            time.sleep(0)
        yield fn(item)


class ListView:
    """The first ``len`` items of a kept list, and what is known of them."""

    __slots__ = ("_kept", "_length")

    def __init__(self, kept: _Kept, length: int) -> None:
        self._kept, self._length = kept, length

    def __len__(self) -> int:
        return self._length

    @property
    def items(self) -> list[Any]:
        return self._kept.items[:self._length]

    def each(self, fn: Callable[[Any], Any]) -> list[Any]:
        """``fn`` of every item, in order. ``fn`` must be a function that
        depends on the item alone; it names the column. A callable object may
        also depend on its own values, when it equals only one that holds the
        same."""
        kept, length = self._kept, self._length
        with kept.lock:
            column = kept.columns.setdefault(fn, [])
            if len(column) < length:
                kept.borrow(fn, "columns", len(column), length)
                column.extend(_worked_out(fn, kept.items[len(column):length]))
            values = column[:length]
        if checking():
            _compare(fn, values, [fn(item) for item in self.items])
        return values

    def running(self, fn: Callable[[Any], Any]) -> list[Any]:
        """The running sum of ``fn``: ``running(fn)[i]`` is of the items up to
        and including ``i``."""
        kept, length = self._kept, self._length
        with kept.lock:
            sums = kept.sums.setdefault(fn, [])
            if len(sums) < length:
                kept.borrow(fn, "sums", len(sums), length)
                new = accumulate(_worked_out(fn, kept.items[len(sums):length]),
                                 initial=sums[-1] if sums else 0)
                next(new)
                sums.extend(new)
            values = sums[:length]
        if checking():
            _compare(fn, values, list(accumulate(fn(item) for item in self.items)))
        return values

    def total(self, fn: Callable[[Any], Any]) -> Any:
        """The sum of ``fn`` over the items."""
        return self.running(fn)[-1] if self._length else 0

    def where(self, fn: Callable[[Any], Any]) -> tuple[list[int], list[Any]]:
        """The positions ``fn`` answers with something true, and its answers."""
        kept, length = self._kept, self._length
        with kept.lock:
            looked, positions, values = kept.found.setdefault(fn, ([0], [], []))
            if looked[0] < length:
                kept.borrow(fn, "found", looked[0], length)
                found = [(at, value) for at, value in enumerate(
                    _worked_out(fn, kept.items[looked[0]:length]), looked[0]) if value]
                positions.extend(at for at, _ in found)
                values.extend(value for _, value in found)
                looked[0] = length
            end = bisect_left(positions, length)
            known = positions[:end], values[:end]
        if checking():
            fresh = [(at, value) for at, value in enumerate(map(fn, self.items)) if value]
            _compare(fn, list(zip(*known)), fresh)
        return known


def _compare(fn: Callable[[Any], Any], values: list[Any], fresh: list[Any]) -> None:
    if values != fresh:
        name = getattr(fn, "__qualname__", type(fn).__qualname__)
        at = next((i for i, (a, b) in enumerate(zip(values, fresh)) if a != b), min(len(values), len(fresh)))
        raise AssertionError(
            f"the kept {fn.__module__}.{name} of item {at} is not what it is now: "
            f"the item was altered in place after it was read")


def held_together(lists: list[Any]) -> int:
    """Bytes that lists copied from one another hold on to."""
    if not lists:
        return 0
    largest = max(lists, key=lambda kept: kept.size)
    return largest.size + sum(kept.size - kept.shared for kept in lists if kept is not largest)


class KeptLists:
    """The lists of one kind kept between requests. An item takes the memory
    ``size`` gives for its text and media, and ``item_bytes`` besides."""

    def __init__(self, size: Callable[[Any], int], *, item_bytes: int = 0, max_bytes: int = MAX_BYTES,
                 max_lists: int = MAX_LISTS) -> None:
        self._size, self._item_bytes = size, item_bytes
        self._max_bytes, self._max_lists = max_bytes, max_lists
        self._lock = threading.Lock()
        #: By the identity of the first item, which the kept list holds on to.
        self._starts: dict[int, list[_Kept]] = {}
        #: Least recently used first.
        self._order: OrderedDict[int, _Kept] = OrderedDict()

    def view(self, items: list[Any]) -> ListView:
        """What is kept of ``items``, taking on what it adds."""
        items = items if type(items) is list else list(items)
        length = len(items)
        if not length:
            return ListView(_Kept([]), 0)
        with self._lock:
            same_start = self._starts.setdefault(id(items[0]), [])
            best, shared = None, 0
            for kept in same_start:
                common = shared_start(kept.items, items)
                if common > shared or (common == shared and best is not None and len(kept.items) < len(best.items)):
                    best, shared = kept, common
            if best is None:
                best = _Kept(list(items))
                best.peers = same_start
                same_start.append(best)
            elif shared < length:
                if shared < len(best.items):
                    held = best.sums.get(self._size) or ()
                    best = best.fork(shared)
                    best.shared = held[shared - 1] + shared * self._item_bytes if 0 < shared <= len(held) else 0
                    best.peers = same_start
                    same_start.append(best)
                best.items.extend(items[shared:])
            best.used = time.monotonic()
            self._order.pop(id(best), None)
            self._order[id(best)] = best
            while len(same_start) > PER_START:
                self._drop(min(same_start, key=lambda kept: kept.used))
        view = ListView(best, length)
        size = view.total(self._size) + length * self._item_bytes
        with self._lock:
            best.size = max(best.size, size)
            self._bound()
        return view

    def known(self, items: list[Any], same: Callable[[Any, Any], bool]) -> list[Any]:
        """``items`` with each one the last read list of the same start holds
        an equal of (``same``) replaced by that one, so that what is known of
        it holds. For a list made anew from what is stored."""
        if not items:
            return items
        with self._lock:
            kept = next((kept for kept in reversed(self._order.values()) if same(kept.items[0], items[0])), None)
            held = kept.items[:len(items)] if kept is not None else []
        return [mine if mine is not None and same(mine, item) else item
                for mine, item in zip_longest(held, items)]

    def _drop(self, kept: _Kept) -> None:
        self._order.pop(id(kept), None)
        kept.peers = []
        same_start = self._starts.get(id(kept.items[0]), [])
        same_start[:] = [other for other in same_start if other is not kept]
        if not same_start:
            self._starts.pop(id(kept.items[0]), None)

    def _bound(self) -> None:
        oldest = time.monotonic() - MAX_AGE_S
        while len(self._order) > 1:
            kept = next(iter(self._order.values()))
            if (len(self._order) <= self._max_lists and kept.used >= oldest
                    and self._held() <= self._max_bytes):
                return
            self._drop(kept)

    def _held(self) -> int:
        """Lists with the same start hold the same objects: the largest counts
        whole, the others by what they do not share."""
        return sum(held_together(lists) for lists in self._starts.values())

    def drop_unused(self) -> int:
        """Drop the lists past :data:`MAX_AGE_S`; how many were dropped."""
        oldest = time.monotonic() - MAX_AGE_S
        with self._lock:
            stale = [kept for kept in self._order.values() if kept.used < oldest]
            for kept in stale:
                self._drop(kept)
        return len(stale)

    def forget(self, first: Any) -> None:
        """Drop the lists that start with the item ``first``."""
        with self._lock:
            for kept in list(self._starts.get(id(first), ())):
                self._drop(kept)

    def clear(self) -> None:
        with self._lock:
            for kept in list(self._order.values()):
                self._drop(kept)

    @property
    def held(self) -> int:
        """Bytes of memory the kept lists hold on to."""
        with self._lock:
            return self._held()

    def __len__(self) -> int:
        return len(self._order)


__all__ = ["CHECK_ENV", "KeptLists", "ListView", "MAX_AGE_S", "MAX_BYTES", "MAX_LISTS", "MESSAGE_BYTES",
           "PER_START", "checking", "equal_start", "shared_start"]
