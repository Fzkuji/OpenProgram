"""What one durable function call has done, in the record of its conversation.

A durable function can run in a subprocess, which has no view of the Worker's
run tables. So what it has done is written here, by whichever process runs it:
what was admitted, the order of its nodes, and each step's start and result.
The Worker reads it to learn which steps have an unknown outcome and adds what
the process must be told. It is the item space ``step.<execution>``:

=============================  ==================================================
``saved/<kind>/<key>``         a named value: what was admitted, completed, ...
``node/<call>#<number>``       the node a call reached there, for its order
``step/<action>``              one step: its input, its code, its result
``open``                       the steps without an outcome, and since when
``request/<attempt>/<what>``   ``pause`` or ``cancel``, for the process running it
=============================  ==================================================

A step that started and has no result has an unknown outcome. It is reported
as an unresolved effect and never run again until someone settles it. What a
step returned belongs to the call that ran it, so a purge of the call takes it.
"""
from __future__ import annotations

import os
import time
from collections.abc import Iterable
from contextlib import contextmanager
from dataclasses import dataclass, fields
from typing import Any, Iterator, Mapping, NamedTuple

from openprogram.state.store.record import reading
from openprogram.state.store.record.database import Deleted, Purged
from openprogram.state.store.record.record import Record, open_record

DISPATCHED = "dispatched"
COMMITTED = "committed"
ADMITTED = "function.admitted"
_OPEN = "open"


class StepsPlace(NamedTuple):
    """Where the steps of an execution are; a subprocess is started with it."""

    conversations: str
    session_id: str
    execution_id: str


@dataclass(frozen=True)
class FunctionStep:
    action_id: str
    identity: Mapping[str, Any]
    input_hash: str
    code_hash: str
    attempt_id: str
    started_at: float
    status: str = DISPATCHED
    result: str | None = None
    receipt: Mapping[str, Any] | None = None
    settled_at: float | None = None


_STEP_FIELDS = tuple(field.name for field in fields(FunctionStep) if field.name != "action_id")


def space_of(execution_id: str) -> str:
    return f"step.{execution_id}"


def steps_as_items(*, saved: Iterable[Mapping[str, Any]] = (), nodes: Mapping[str, list] | None = None,
             steps: Mapping[str, Mapping[str, Any]] | None = None,
             requests: Iterable[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """The items of a whole call, for a writer that has them all at once."""
    items = {_saved_key(row["kind"], row["key"]): dict(row) for row in saved}
    for call, listed in (nodes or {}).items():
        items.update({_node_key(call, number): node for number, node in enumerate(listed)})
    for action, step in (steps or {}).items():
        items[f"step/{action}"] = {name: value for name in _STEP_FIELDS if (value := step.get(name)) is not None}
    if waiting := {action: step["started_at"] for action, step in (steps or {}).items() if step["status"] == DISPATCHED}:
        items[_OPEN] = waiting
    items.update({f"request/{row['generation']}/{row['command']}": True for row in requests})
    return items


def _saved_key(kind: str, key: str) -> str:
    return f"saved/{kind}/{key}"


def _node_key(call: str, number: int) -> str:
    return f"node/{call}#{number:06d}"


class FunctionSteps:
    """Reads and writes one call's steps. Each question reads the record: another process may have written it."""

    def __init__(self, place: StepsPlace | Iterable[str]):
        self.place = StepsPlace(*place)
        self._space = space_of(self.place.execution_id)

    def _record(self, *, create: bool = False) -> Record:
        return open_record(self.place.session_id, create=create, root=self.place.conversations)

    # Writing

    @contextmanager
    def _write(self, *, durable: bool = True) -> Iterator[Any]:
        """One write. The function whose conversation or message was removed meanwhile is over."""
        try:
            with self._record(create=True).write(durable=durable) as w:
                yield w
        except (Deleted, Purged) as gone:
            from openprogram.host.cancellation import Cancelled

            raise Cancelled("the conversation this function runs in was removed") from gone

    def _put(self, w: Any, key: str, value: Any, call: str) -> None:
        """An item of the call ``call``: a purge of its node removes it. A nested call has the node of the one around it."""
        node = w.find(call)
        while node is None and "/" in call:
            call = call.rpartition("/")[0]
            node = w.find(call)
        w.put(self._space, key, value, node=node)

    def save(self, kind: str, key: str, value: Any) -> None:
        with self._write() as w:
            self._put(w, _saved_key(kind, key), {"kind": kind, "key": key, "value": value}, key)

    def add_node(self, call: str, number: int, node: Mapping[str, Any]) -> None:
        # Not durable by itself: what it announces starts with a durable write, which takes this along.
        with self._write(durable=False) as w:
            self._put(w, _node_key(call, number), dict(node), call)

    def start_step(self, *, action_id: str, identity: Mapping[str, Any], input_hash: str,
                   code_hash: str, attempt_id: str) -> None:
        started = time.time()
        with self._write() as w:
            self._put(w, f"step/{action_id}", {
                "identity": dict(identity), "input_hash": input_hash, "code_hash": code_hash,
                "attempt_id": attempt_id, "started_at": started, "status": DISPATCHED,
            }, str(identity.get("call")))
            w.change(self._space, _OPEN, lambda waiting: {**(waiting or {}), action_id: started})

    def commit_step(self, action_id: str, result: str) -> None:
        self._settle(action_id, {"status": COMMITTED, "result": result})

    def resolve_step(self, action_id: str, outcome: str, receipt: Mapping[str, Any]) -> None:
        self._settle(action_id, {"status": outcome, "receipt": dict(receipt), "result": receipt.get("result")})

    def _settle(self, action_id: str, outcome: Mapping[str, Any]) -> None:
        with self._write() as w:
            step = w.get(self._space, f"step/{action_id}")
            if step is None:
                return
            settled = {**step, "settled_at": time.time(), **outcome}
            self._put(w, f"step/{action_id}", {name: value for name, value in settled.items() if value is not None},
                      str(step["identity"].get("call")))
            waiting = {action: at for action, at in (w.get(self._space, _OPEN) or {}).items() if action != action_id}
            w.put(self._space, _OPEN, waiting or None)

    def request(self, command: str, generation: int) -> None:
        """Tell the process running ``generation`` to stop at its next boundary."""
        with self._write(durable=False) as w:       # it is for a process that runs now
            w.put(self._space, f"request/{generation}/{command}", True)

    # Reading

    def _read(self, fn: Any, nothing: Any) -> Any:
        try:
            return self._record().read(fn)
        except (Deleted, FileNotFoundError):
            return nothing

    def _item(self, key: str) -> Any:
        return self._read(lambda db: reading.item(db, self._space, key), None)

    def _items(self, prefix: str) -> dict[str, Any]:
        """The items whose key begins with ``prefix``, in the order of their keys."""
        end = prefix[:-1] + chr(ord(prefix[-1]) + 1)
        return self._read(lambda db: {key[len(prefix):]: reading.json_cell(value) for key, value in db.execute(
            "SELECT key, value FROM item WHERE space=? AND key>=? AND key<? AND value IS NOT NULL ORDER BY key",
            (self._space, prefix, end))}, {})

    def saved(self, kind: str, key: str) -> Any:
        row = self._item(_saved_key(kind, key))
        return None if row is None else row["value"]

    def nodes(self, call: str) -> list[dict]:
        found = self._items(f"node/{call}#")
        return [node for number, node in found.items() if number.isdigit()]

    def step(self, action_id: str) -> FunctionStep | None:
        found = self._item(f"step/{action_id}")
        return None if found is None else FunctionStep(action_id=action_id, **found)

    def unresolved(self) -> list[FunctionStep]:
        waiting = self._item(_OPEN) or {}
        steps = (self.step(action) for action in sorted(waiting, key=waiting.get))
        return [step for step in steps if step is not None and step.status == DISPATCHED]

    def requested(self, generation: int) -> set[str]:
        return set(self._items(f"request/{generation}/"))

    def admitted(self) -> list[dict]:
        return [row["value"] for row in self._items(_saved_key(ADMITTED, "")).values()]

    def settled_at_boundary(self, call: str) -> bool:
        """Admitted, and every step under this call has a known outcome."""
        if self.saved(ADMITTED, call) is None:
            return False
        calls = (str(step.identity.get("call")) for step in self.unresolved())
        return not any(each == call or each.startswith(call + "/") for each in calls)


def place_of(conversations: str | os.PathLike[str], session_id: str, execution_id: str) -> StepsPlace:
    return StepsPlace(os.fspath(conversations), session_id, execution_id)


__all__ = ["ADMITTED", "COMMITTED", "DISPATCHED", "FunctionStep", "FunctionSteps", "StepsPlace",
           "steps_as_items", "place_of", "space_of"]
