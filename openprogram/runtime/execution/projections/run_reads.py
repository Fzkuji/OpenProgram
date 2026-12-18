"""What Activity asks the run tables about one conversation, one look-up at a time."""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from ..conversation_runs import conversation_runs, is_own_run
from .branch_lines import Anchors


@dataclass(frozen=True)
class RunExecution:
    """One execution of the session and the messages it is anchored to."""

    record: Any
    user_message_id: str | None = None
    assistant_message_id: str | None = None


class RunReads(Anchors, Protocol):
    """The execution facts a page of runs needs, read per run and never for the whole list."""

    def execution(self, execution_id: str) -> RunExecution | None:
        """One of the conversation's own executions."""

    def answered_by(self, message_id: str) -> RunExecution | None:
        """The newest execution that writes this reply."""

    def without_message(self) -> Sequence[tuple[float, str]]:
        """The own runs no message asked for or answers: when each began and its id, newest first."""

    def attempts_of(self, execution_id: str) -> Sequence[Any]: ...

    def event_sequence_of(self, execution_id: str) -> int | None: ...

    def checkpoints_of(self, execution_id: str) -> Mapping[str, str]:
        """The checkpoint each attempt saved, by attempt."""


class StoredRunReads:
    """:class:`RunReads` over the run tables."""

    def __init__(self, store: Any, session_id: str):
        from ..attempts import AttemptStore
        from ..recovery.checkpoints import ExecutionCheckpointStore

        self._store = store
        self._tables = store.tables
        self._session_id = session_id
        self.members = conversation_runs(store, session_id)
        self.attempts_of: Callable[[str], Sequence[Any]] = AttemptStore(store).list_for_execution
        self.event_sequence_of: Callable[[str], int | None] = store.latest_event_sequence
        self._checkpoints = ExecutionCheckpointStore(store)

    def checkpoints_of(self, execution_id: str) -> Mapping[str, str]:
        return {item.created_by_attempt_id: item.checkpoint_id
                for item in self._checkpoints.list_for_execution(execution_id)}

    def execution(self, execution_id: str) -> RunExecution | None:
        # The members and the row as the tables hold them now.
        with self.members.reading():
            row = self._tables.stored["executions"].get((execution_id,))
            if row is None or row["session_id"] != self._session_id:
                return None
            anchor = self._tables.stored["execution_inputs"].get((execution_id,)) or {}
            return RunExecution(self._record(execution_id, row), anchor.get("user_message_id"),
                                anchor.get("assistant_message_id"))

    def _record(self, execution_id: str, row: Mapping[str, Any]) -> Any:
        return self.members.record(execution_id) if execution_id in self.members else self._store._record(row)

    def _anchored_to(self, column: str, message_id: str) -> Iterable[tuple[Mapping[str, Any], Mapping[str, Any]]]:
        executions = self._tables.stored["executions"]
        for key in self._tables.keys_with("execution_inputs", column, message_id):
            row = executions.get(key)
            if row is not None and row["session_id"] == self._session_id:
                yield row, self._tables.stored["execution_inputs"][key]

    def answered_by(self, message_id: str) -> RunExecution | None:
        with self._tables.lock:
            newest = max(((float(row["created_at"] or 0.0), row["execution_id"])
                          for row, _anchor in self._anchored_to("assistant_message_id", message_id)), default=None)
        return self.execution(newest[1]) if newest is not None else None

    def asked_for_by(self, message_id: str) -> list[tuple[str, str | None]]:
        with self._tables.lock:
            return [(row["execution_id"], anchor["assistant_message_id"])
                    for row, anchor in self._anchored_to("user_message_id", message_id) if is_own_run(row)]

    def anchored_since(self, mark: int | None) -> tuple[int, list[str] | None]:
        with self._tables.lock:
            now = self._tables.changes["execution_inputs"]
            changed = self._tables.changed_since("execution_inputs", mark) if mark is not None else None
            if changed is None:
                return now, None
            rows = (self._tables.stored["execution_inputs"].get(key) for key in changed)
            return now, [row["user_message_id"] for row in rows
                         if row is not None and row["user_message_id"] and row["session_id"] == self._session_id]

    def without_message(self) -> list[tuple[float, str]]:
        with self.members.reading():
            return self.members.without_message()
