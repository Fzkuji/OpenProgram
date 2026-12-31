"""A request's messages in a provider's wire form, built from what was added.

Every adapter turns the whole conversation into the items of its API before
each request. Between two steps of a turn a few messages are added, so the
items of the ones before are kept and only the added messages are converted
(:func:`wire_items`).

The conversation is cut into **segments**, one per reply: a reply, the
results of its calls wherever they were saved, and what a person wrote
before the next reply. A segment converts by itself to the same items it has
in the whole conversation, because nothing an adapter does reaches across a
reply that is sent: results are paired with their own calls, attachments and
media follow the results they came with, and user messages are joined only
when no reply stands between them. A reply that converts to nothing opens no
segment. All segments but the last are kept; the last one, which may still
grow, is converted on every request.

A kept segment is converted again when what it was made of changed: a
message in it is another object, a result of one of its calls arrived
later, or the size bound removed an image of it (``media_budget``). The ones
before it stay. Another model, or a setting the conversion reads, is another
:class:`WireForm` key with its own items.

A kept item is never altered; an adapter that marks one (a cache breakpoint)
puts a changed copy in its place. :func:`item_values` keeps what is worked
out per item (digests, encodings) the same way.

``OPENPROGRAM_CHECK_KEPT_REQUESTS=1`` converts the whole conversation again
on every request and raises when an item differs.
"""
from __future__ import annotations

import threading
import time
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from itertools import compress, count
from operator import is_not
from typing import Any

from ..types import Context, ToolCall, UserMessage
from .list_values import (
    MAX_AGE_S, MAX_BYTES, MAX_LISTS, MESSAGE_BYTES, ListView, _Kept, checking, held_together, shared_start,
)
from .media_budget import image_sizes, images_removed, without_first_images
from .message_history import message_bytes

#: Wire histories kept per conversation start and form: the one being sent,
#: and one more branch or view of it.
PER_START = 3


@dataclass(frozen=True)
class WireForm:
    """How an adapter writes messages. ``key`` holds every setting the two
    functions read, besides the messages."""

    key: tuple[Any, ...]
    #: Stored messages to the ones this model is sent (``transform_messages``
    #: without its image bound). Called for one segment at a time.
    transform: Callable[[list[Any]], list[Any]]
    #: Those messages to wire items; the number is how many came before them.
    convert: Callable[[list[Any], int], list[Any]]
    #: Whether an item may follow another segment's without being joined to it.
    opens: Callable[[Any], bool] = lambda _item: True
    #: What a segment's messages tell the rest of the request, if anything.
    note: Callable[[list[Any]], Any] | None = None

    def whole(self, messages: list[Any], mark: Callable[[list[Any]], list[Any]] | None = None) -> list[Any]:
        """The items of ``messages`` with nothing kept."""
        sent = self.transform(messages)
        sent = without_first_images(sent, images_removed(image_sizes(sent))[1])
        return self.convert(mark(sent) if mark is not None else sent, 0)


def model_key(model: Any) -> str:
    """Everything a conversion may read of ``model``."""
    try:
        return model.model_dump_json()
    except Exception:  # noqa: BLE001 - any model-like object
        return repr(sorted(vars(model).items(), key=lambda field: field[0]))


def of_messages(messages: list[Any]) -> Context:
    """``messages`` as the context a converter takes, not validated again."""
    return Context.model_construct(messages=messages, system_prompt=None, tools=None)


class WireItems(list):
    """The items of one request, with the kept ones they came from."""

    __slots__ = ("kept", "lead", "notes")

    def __init__(self, items: Any = (), kept: ListView | None = None, lead: int = 0, notes: Any = ()) -> None:
        super().__init__(items)
        self.kept = kept
        #: Items that stand before the conversation's own (a system message).
        self.lead = lead
        #: What the segments noted, in order (:attr:`WireForm.note`).
        self.notes = list(notes)


class _Segment:
    __slots__ = ("start", "stop", "late", "calls", "sizes", "sent", "items", "asks", "note", "size")

    def __init__(self, start: int) -> None:
        self.start = self.stop = start
        #: Positions of results saved after the segment that answer its calls.
        self.late: tuple[int, ...] = ()
        self.calls: tuple[str, ...] = ()
        self.sizes: list[int] = []
        self.sent = 0
        self.items: list[Any] = []
        self.asks = False
        self.note: Any = None
        self.size = 0


class _Wire:
    """The closed segments of one conversation in one form, append-only."""

    def __init__(self) -> None:
        self.messages: list[Any] = []
        self.segments: list[_Segment] = []
        #: Up to and including each segment: where it stops, the messages it
        #: needs, and how many transformed messages, items, images and bytes.
        self.stops: list[int] = []
        self.needs: list[int] = []
        self.sent: list[int] = []
        self.counts: list[int] = []
        self.images: list[int] = []
        self.weights: list[int] = []
        #: Where the size bound stood after it: bytes of images left, images removed.
        self.bounds: list[tuple[int, int]] = []
        self.sizes: list[int] = []
        #: Segments with a user message that is not a runtime note, and segments that noted something.
        self.asking: list[int] = []
        self.noting: list[int] = []
        #: Call id to the segments that made it, in order.
        self.owners: dict[str, tuple[int, ...]] = {}
        self.items = _Kept([])
        #: Images removed from the front when the segments were converted.
        self.cut = 0
        self.used = 0.0
        self.size = 0
        self.shared = 0

    def fork(self, count_: int, messages: int) -> "_Wire":
        other = _Wire()
        other.messages = self.messages[:messages]
        for name in ("segments", "stops", "needs", "sent", "counts", "images", "weights", "bounds"):
            setattr(other, name, getattr(self, name)[:count_])
        other.sizes = self.sizes[:self.images[count_ - 1] if count_ else 0]
        other.asking = self.asking[:bisect_right(self.asking, count_ - 1)]
        other.noting = self.noting[:bisect_right(self.noting, count_ - 1)]
        other.owners = dict(self.owners)
        for index in range(count_, len(self.segments)):
            for call in self.segments[index].calls:
                left = tuple(at for at in other.owners.get(call, ()) if at < count_)
                if left:
                    other.owners[call] = left
                else:
                    other.owners.pop(call, None)
        with self.items.lock:
            other.items = self.items.fork(self.counts[count_ - 1] if count_ else 0)
        other.cut = self.cut
        other.size = other.shared = other.weights[-1] if count_ else 0
        return other

    def add(self, segment: _Segment) -> None:
        index = len(self.segments)
        self.segments.append(segment)
        self.stops.append(segment.stop)
        need = max(segment.stop, max(segment.late, default=-1) + 1)
        self.needs.append(max(need, self.needs[-1] if index else 0))
        self.sent.append((self.sent[-1] if index else 0) + segment.sent)
        self.items.items.extend(segment.items)
        self.counts.append(len(self.items.items))
        self.sizes.extend(segment.sizes)
        self.images.append(len(self.sizes))
        self.bounds.append(images_removed(self.sizes, len(self.sizes) - len(segment.sizes),
                                          self.bounds[-1] if index else (0, 0)))
        if segment.asks:
            self.asking.append(index)
        if segment.note:
            self.noting.append(index)
        for call in segment.calls:
            self.owners[call] = (*self.owners.get(call, ()), index)
        self.size += segment.size
        self.weights.append(self.size)
        segment.items = []


_lock = threading.RLock()
_starts: dict[tuple[Any, int], list[_Wire]] = {}
_order: OrderedDict[int, tuple[tuple[Any, int], _Wire]] = OrderedDict()


def _role(message: Any) -> Any:
    return getattr(message, "role", None)


def _calls(message: Any) -> tuple[str, ...]:
    return tuple(block.id for block in getattr(message, "content", None) or () if isinstance(block, ToolCall))


def _usable(wire: _Wire, messages: list[Any]) -> tuple[int, int]:
    """``(segments, shared)``: how many kept segments still stand for the start
    of ``messages``, and how many messages it shares with the kept ones."""
    shared = shared_start(wire.messages, messages)
    count_ = min(bisect_right(wire.stops, shared), bisect_right(wire.needs, shared))
    # A result that arrived since belongs to the segment that made its call.
    called = {call for message in messages[wire.stops[count_ - 1] if count_ else 0:shared]
              for call in _calls(message)}
    for message in messages[shared:]:
        role = _role(message)
        if role == "assistant":
            called.update(_calls(message))
        elif role == "toolResult" and message.tool_call_id not in called:
            made = wire.owners.get(message.tool_call_id, ())
            # Replies past ``count_`` are another branch's; one of them may
            # have used the id too.
            own = bisect_left(made, count_)
            if own:
                count_ = made[own - 1]
    at = wire.stops[count_ - 1] if count_ else 0
    if count_ and not (at < len(messages) and _role(messages[at]) == "assistant"):
        # The last kept segment goes on, or ends the conversation: it is open.
        count_ -= 1
    return count_, shared


def _yielding(items: list[Any]) -> Any:
    """``items``, leaving the other threads a turn while a long history is
    converted for the first time."""
    for at, item in enumerate(items):
        if at and (at & 31) == 0:
            time.sleep(0)
        yield item


def _cut(messages: list[Any], start: int) -> list[_Segment]:
    """``messages`` from ``start`` on in segments, a saved result with its call."""
    segments = [_Segment(start)]
    owners: dict[str, _Segment] = {}
    for at in range(start, len(messages)):
        message = messages[at]
        role = _role(message)
        if role == "assistant":
            if at > start:
                segments[-1].stop = at
                segments.append(_Segment(at))
            segments[-1].calls = _calls(message)
            for call in segments[-1].calls:
                owners[call] = segments[-1]
        elif role == "toolResult":
            owner = owners.get(message.tool_call_id)
            if owner is not None and owner is not segments[-1]:
                owner.late = (*owner.late, at)
    segments[-1].stop = len(messages)
    return segments


def _own(messages: list[Any], segment: _Segment) -> list[Any]:
    return [*messages[segment.start:segment.stop], *(messages[at] for at in segment.late)]


def _joined(one: _Segment, other: _Segment) -> _Segment:
    both = _Segment(one.start)
    both.stop = other.stop
    both.late = tuple(at for at in sorted({*one.late, *other.late}) if at >= other.stop)
    both.calls = (*one.calls, *other.calls)
    return both


def _prepare(messages: list[Any], segment: _Segment, form: WireForm) -> list[Any]:
    own = _own(messages, segment)
    sent = form.transform(own)
    segment.sizes = image_sizes(sent)
    segment.sent = len(sent)
    segment.asks = any(isinstance(message, UserMessage) and not message.synthetic_note for message in sent)
    segment.note = form.note(sent) if form.note is not None else None
    segment.size = sum(map(message_bytes, own)) + len(own) * MESSAGE_BYTES
    return sent


def _build(messages: list[Any], form: WireForm, wire: _Wire, count_: int,
           ) -> tuple[_Wire, list[_Segment], list[list[Any]]]:
    """``wire`` brought up to ``messages``: the kept segments, then the open one
    (the last of the returned) with its transformed messages."""
    while True:
        start = wire.stops[count_ - 1] if count_ else 0
        images = wire.images[count_ - 1] if count_ else 0
        segments = _cut(messages, start)
        prepared = [_prepare(messages, segment, form) for segment in _yielding(segments)]
        sizes = [*wire.sizes[:images], *(size for segment in segments for size in segment.sizes)]
        removed = images_removed(sizes, images, wire.bounds[count_ - 1] if count_ else (0, 0))[1]
        if removed != wire.cut:
            # The size bound moved: the segments it took images from go again.
            first = bisect_right(wire.images, min(removed, wire.cut), 0, count_)
            again = first < count_
            count_ = first
            wire = wire.fork(count_, len(wire.messages))
            wire.cut = removed
            if again:
                continue
        if count_ < len(wire.segments):
            wire = wire.fork(count_, len(wire.messages))
        before = wire.sent[-1] if wire.sent else 0
        done: list[tuple[_Segment, list[Any]]] = []
        reopened = False
        for index, (segment, sent) in enumerate(_yielding(list(zip(segments, prepared)))):
            sent = without_first_images(sent, max(0, removed - images))
            segment.items = form.convert(sent, before)
            if segment.start and (index or count_) and not (segment.items and form.opens(segment.items[0])):
                # Nothing of this reply is sent, so what stands around it meets.
                if not done:
                    reopened = True
                    break
                previous, _ = done.pop()
                images -= len(previous.sizes)
                before -= previous.sent
                segment = _joined(previous, segment)
                sent = without_first_images(_prepare(messages, segment, form), max(0, removed - images))
                segment.items = form.convert(sent, before)
            done.append((segment, sent))
            images += len(segment.sizes)
            before += segment.sent
        if reopened:
            count_ -= 1
            continue
        return wire, [segment for segment, _ in done], [sent for _, sent in done]


def wire_items(messages: list[Any], form: WireForm, *,
               mark: Callable[[list[Any]], list[Any]] | None = None,
               lead: list[Any] | None = None) -> WireItems:
    """``messages`` as ``form`` writes them, after the items of ``lead``.

    ``mark`` changes the transformed messages of the segment that holds the
    request's last user message (a cache breakpoint on it); what it returns is
    converted for this request and not kept.
    """
    messages = messages if type(messages) is list else list(messages)
    if not messages:
        return WireItems([*(lead or ()), *form.convert(mark([]) if mark is not None else [], 0)])
    key = (form.key, id(messages[0]))
    with _lock:
        best, best_count, best_shared = _Wire(), 0, 0
        for wire in _starts.get(key, ()):
            count_, shared = _usable(wire, messages)
            if (count_, shared) > (best_count, best_shared):
                best, best_count, best_shared = wire, count_, shared
    with best.items.lock:
        wire, segments, sent = _build(messages, form, best, best_count)
        closed = segments[:-1]
        if wire is best and best_shared < len(best.messages):
            wire = best.fork(len(best.segments), best_shared)
        if wire is not best:
            del wire.messages[best_shared:]
        for segment in closed:
            wire.add(segment)
        wire.messages.extend(messages[len(wire.messages):])
        view = ListView(wire.items, wire.counts[-1] if wire.counts else 0)
        items = [*view.items, *segments[-1].items]
        notes = [wire.segments[at].note for at in wire.noting]
        asking = wire.asking[-1] if wire.asking else None
        if mark is not None and not segments[-1].asks and asking is not None:
            marked, last = wire.segments[asking], wire.counts[asking]
            images = wire.images[asking - 1] if asking else 0
            before = wire.sent[asking - 1] if asking else 0
            first = wire.counts[asking - 1] if asking else 0
            again = without_first_images(form.transform(_own(messages, marked)), max(0, wire.cut - images))
            items[first:last] = form.convert(mark(again), before)
        elif mark is not None:
            before = wire.sent[-1] if wire.sent else 0
            items[len(view):] = form.convert(mark(sent[-1]), before)
    if segments[-1].note:
        notes.append(segments[-1].note)
    _remember(key, wire)
    if checking():
        _compare(items, form.whole(messages, mark))
    return WireItems([*(lead or ()), *items], view, len(lead or ()), notes)


def _remember(key: tuple[Any, int], wire: _Wire) -> None:
    now = time.monotonic()
    wire.used = now
    with _lock:
        same = _starts.setdefault(key, [])
        if not any(other is wire for other in same):
            same.append(wire)
        _order.pop(id(wire), None)
        _order[id(wire)] = (key, wire)
        while len(same) > PER_START:
            _drop(key, min(same, key=lambda other: other.used))
        while len(_order) > 1:
            oldest_key, oldest = next(iter(_order.values()))
            if (len(_order) <= MAX_LISTS and oldest.used >= now - MAX_AGE_S
                    and sum(map(held_together, _starts.values())) <= MAX_BYTES):
                return
            _drop(oldest_key, oldest)


def _drop(key: tuple[Any, int], wire: _Wire) -> None:
    _order.pop(id(wire), None)
    same = _starts.get(key, [])
    same[:] = [other for other in same if other is not wire]
    if not same:
        _starts.pop(key, None)


def drop_unused() -> int:
    """Drop the wire histories past ``MAX_AGE_S``; how many were dropped."""
    oldest = time.monotonic() - MAX_AGE_S
    with _lock:
        stale = [entry for entry in _order.values() if entry[1].used < oldest]
        for key, wire in stale:
            _drop(key, wire)
    return len(stale)


def forget(first: Any = None) -> None:
    """Drop everything kept, or what starts with the message ``first``."""
    with _lock:
        if first is None:
            _starts.clear()
            _order.clear()
            return
        for key, wire in [entry for entry in _order.values() if entry[0][1] == id(first)]:
            _drop(key, wire)


def held_bytes() -> int:
    """Bytes of memory the wire histories and the messages they were made from take."""
    with _lock:
        return sum(map(held_together, _starts.values()))


def item_values(items: list[Any], fn: Callable[[Any], Any]) -> list[Any]:
    """``fn`` of every item, worked out only for the ones that are not kept."""
    view = getattr(items, "kept", None)
    if view is None or not len(view):
        return [fn(item) for item in items]
    source, own = view.items, items[items.lead:]
    values = view.each(fn)
    del values[len(own):]
    for at in compress(count(), map(is_not, source, own)):
        values[at] = fn(own[at])
    return [*map(fn, items[:items.lead]), *values, *map(fn, own[len(source):])]


def items_where(items: list[Any], fn: Callable[[Any], Any]) -> list[tuple[int, Any]]:
    """``(position, answer)`` of the items ``fn`` answers with something true."""
    view = getattr(items, "kept", None)
    if view is None or not len(view):
        return [(at, value) for at, value in enumerate(map(fn, items)) if value]
    source, lead = view.items, items.lead
    own = items[lead:]
    found = {at + lead: value for at, value in zip(*view.where(fn)) if at < len(own)}
    changed = [at + lead for at in compress(count(), map(is_not, source, own))]
    for at in [*range(lead), *changed, *range(lead + len(source), len(items))]:
        found.pop(at, None)
        value = fn(items[at])
        if value:
            found[at] = value
    return sorted(found.items(), key=lambda entry: entry[0])


def _compare(items: list[Any], fresh: list[Any]) -> None:
    if items != fresh:
        at = next((i for i, (a, b) in enumerate(zip(items, fresh)) if a != b), min(len(items), len(fresh)))
        raise AssertionError(f"kept wire item {at} is not what the messages convert to now")


__all__ = ["WireForm", "WireItems", "drop_unused", "forget", "held_bytes", "item_values", "items_where",
           "model_key", "of_messages", "wire_items"]
