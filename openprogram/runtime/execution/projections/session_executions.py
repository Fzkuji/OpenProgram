"""Which of a conversation's executions Activity and the inspector show.

A conversation keeps every execution it ever had. The ones still open are
always listed, since something may wait on the reader or be stopped; of the
rest a reader asks for as many of the newest as it shows. Each listed one
says which sub-agents it is under and which of the branches the reader
asked about it belongs to, so no reader needs the others to work that out.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from itertools import islice
from typing import Any

from ..conversation_runs import ConversationRuns, conversation_runs
from .branch_lines import branch_view


def is_sub_agent(execution_id: str) -> bool:
    """A sub-agent's execution carries the id of its Job."""
    return execution_id.startswith("j_")


def sub_agents_over(runs: ConversationRuns, execution_id: str) -> list[str]:
    """The sub-agents an execution is part of, itself included when it is one, nearest first."""
    found, seen = [], set()
    at: str | None = execution_id
    while at is not None and at not in seen:
        seen.add(at)
        if is_sub_agent(at):
            found.append(at)
        at = runs.parent_of(at)
    return found


class TopLevelRuns:
    """On which of the asked branches the conversation's top-level runs are.
    A branch is asked for by its last message, or by several joined with
    commas: a run on any of them is on it. Which scheduled task started a
    run is the scheduler's to say (``task_activity.RunTasks``), from the
    same ``index``."""

    def __init__(self, store: Any, session_id: str, heads: Sequence[str], database: Any):
        self._anchors = store.tables.stored["execution_inputs"]
        self._session_id = session_id
        self.index, self._views = database.read_index(session_id, lambda index: (
            index, {asked: [branch_view(index, session_id, head) for head in asked.split(",")] for asked in heads},
        )) or (None, {})

    def heads_of(self, run_id: str) -> list[str]:
        anchor = self._anchors.get((run_id,))
        if anchor is None or not self._views or anchor["session_id"] != self._session_id:
            return []
        # Two replies to one message share its user message: the reply tells
        # their branches apart once it is written.
        reply = anchor["assistant_message_id"]
        message = reply if reply and self.index.get(reply) is not None else anchor["user_message_id"]
        return [asked for asked, views in self._views.items() if any(message in view for view in views)]


@dataclass(frozen=True)
class ListedExecution:
    record: Any
    parent_id: str | None
    root_id: str
    number: int
    sub_agents: list[str] = field(default_factory=list)


def listed_executions(
    store: Any, session_id: str, *, newest: int, also: Iterable[str] = (),
) -> tuple[list[ListedExecution], int]:
    """The open executions, the ``newest`` others and the ones in ``also``
    that are the conversation's, newest first; and how many it has in all."""
    runs = conversation_runs(store, session_id)
    with runs.reading():
        wanted = {*runs.still_open(), *islice(runs.newest(), newest), *(key for key in also if key in runs)}
        listed = [ListedExecution(runs.record(key), runs.parent_of(key), runs.root_of(key), runs.number_of(key),
                                  sub_agents_over(runs, key))
                  for key in wanted]
        total = len(runs)
    listed.sort(key=lambda item: (-float(item.record.created_at or 0.0), item.record.execution_id))
    return listed, total


__all__ = ["ListedExecution", "TopLevelRuns", "is_sub_agent", "listed_executions", "sub_agents_over"]
