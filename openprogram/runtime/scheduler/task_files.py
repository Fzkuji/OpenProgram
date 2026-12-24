"""Which new files of a watched folder were saved by runs of scheduled tasks.

A turn records each file it changes in its conversation (``CheckpointStore``):
exactly for an edit tool, and as *observed* for a file that changed in the
project while one of its commands ran. A run of a task is one turn and the
turns of the agents it started, so its files are known by those records,
whatever folder they lie in and also while the run goes on. A waking
reminder of an event task is such a run too (``event_tasks.note_wake``).

A command, workflow or outside program that writes a file elsewhere leaves no
record; ``event_tasks`` slows down runs that could start each other that way.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import logging
import time
from typing import Any

_LOG = logging.getLogger(__name__)

#: How far the time on a file may be past the moment its writer recorded it.
_CLOCKS_S = 5.0
#: A file is found this long after it was saved at most: one that was empty waits ten minutes.
_FOUND_LATE_S = 660.0


@dataclass(frozen=True)
class Saved:
    """The task whose run saved a file."""

    task: dict[str, Any]
    #: The file changed while a command of the run went on; nothing shows that the command wrote it.
    observed: bool = False


def started_by_events(task: Mapping[str, Any]) -> bool:
    """Whether what others save can start a task, so that two of them can start each other."""
    return task.get("type") == "event" or bool(task.get("watch"))


def saved_by_tasks(files: Mapping[str, tuple[float, float]]) -> dict[str, Saved]:
    """Those of ``files`` that a run of a task saved.

    ``files`` is ``{path: (when it was last changed, when the folder was looked at before)}``. A file
    somebody else puts there later under the same path has a later time than the run's record.
    """
    from openprogram.runtime.scheduler import service
    from openprogram.state.store.snapshot.checkpoint.paths import path_key

    if not files:
        return {}
    wanted = {path_key(path): (path, *about) for path, about in files.items()}
    earliest = min(looked for _changed, looked in files.values()) - _FOUND_LATE_S
    found: dict[str, Saved] = {}
    for task in service.list_tasks():
        try:
            for change, recorded in _changes(task, earliest):
                path, changed, looked = wanted.get(path_key(str(change.get("path") or "")), ("", 0.0, 0.0))
                if not path or change.get("operation") == "delete":
                    continue
                at = float(change.get("committed_at") or recorded)
                observed = change.get("recoverability") == "observed"
                if changed <= at + _CLOCKS_S and at >= looked - _FOUND_LATE_S and (
                        path not in found or found[path].observed and not observed):
                    found[path] = Saved(task, observed)
        except (OSError, ValueError, KeyError) as exc:
            _LOG.warning("files saved by task %s not read: %s: %s", task.get("id"), type(exc).__name__, exc)
    return found


def _changes(task: Mapping[str, Any], earliest: float) -> Iterable[tuple[dict[str, Any], float]]:
    """(a file change of the task's runs since ``earliest``, when that run was recorded)."""
    from openprogram.state.store.session.session_store import default_store
    from openprogram.state.store.snapshot.checkpoint.store import CheckpointStore

    spec = task.get("execution") or {}
    session_id = str(spec.get("session_id") or "")
    runs = _runs(task, spec, session_id, earliest) if session_id else {}
    if not runs:
        return
    folder = default_store()._session_dir(session_id)
    journal = CheckpointStore(folder)
    turns: dict[str, float] = {}
    for tip, recorded in runs.items():
        for turn in _turns(folder, tip):
            turns.setdefault(turn, recorded)
    for turn in journal.with_history(turns):
        for change in journal.list_mutations(turn):
            yield change, turns[turn]


def _runs(task: Mapping[str, Any], spec: Mapping[str, Any], session_id: str, earliest: float) -> dict[str, float]:
    """{a message of a run: when the run was recorded}, for the runs since ``earliest``."""
    from openprogram.runtime.scheduler import event_tasks, task_branch, task_runs

    task_id = str(task.get("id") or "")
    if spec.get("kind") == "reminder":
        return {turn: at for turn, at in event_tasks.wakes(task_id) if at >= earliest - _LONGEST_RUN_S} if spec.get("wake") else {}
    if spec.get("kind") != "prompt":
        return {}
    runs = {str(run["tip"]): float(run.get("at") or 0) for run in task_runs.recent(task_id)
            if run.get("tip") and float(run.get("at") or 0) >= earliest}
    # A run that goes on, or that the user stopped, is in no record yet: its branch has it.
    tip = task_branch.bound_tip(session_id, task_id)
    if tip:
        runs.setdefault(tip, time.time())
    return runs


#: A wake is known by its beginning; its turn can go on for this long.
_LONGEST_RUN_S = 2 * 3600.0


def _turns(folder: Any, tip: str) -> list[str]:
    """The turns of a run: its own, and those of the agents it started, which its prompt's recovery point names."""
    from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import PromptCheckpoints

    asked = tip.removesuffix("_reply")
    return [tip, f"{asked}_reply", *((PromptCheckpoints(folder).get(asked) or {}).get("turn_ids") or [])]


__all__ = ["Saved", "saved_by_tasks", "started_by_events"]
