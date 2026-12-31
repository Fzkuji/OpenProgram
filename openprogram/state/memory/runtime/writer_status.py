"""Persistent, queryable health of the background memory writer."""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator
from weakref import WeakKeyDictionary

from openprogram.state.memory.backend import MemoryWriteFailureCode

from .._io import atomic_write, file_lock as _io_file_lock
from ..workspace_layout import runtime_dir

if TYPE_CHECKING:
    from ..markdown.parser import TopicTree

logger = logging.getLogger(__name__)

STATUS_FILE = "writer-status.json"
# Bumped when the persisted shape changes. A file written by a different
# version is read as "nothing recorded" rather than half-interpreted.
STATUS_SCHEMA_VERSION = 1
_WORKSPACE_ID = re.compile(r"w-[0-9a-f]{8}")
_STATUS_WRITE_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalize_reason_code(value: object) -> str:
    try:
        return MemoryWriteFailureCode(str(value)).value
    except ValueError:
        return MemoryWriteFailureCode.WRITER_FAILURE_UNKNOWN.value


@contextmanager
def _status_file_lock(path: Path) -> Iterator[None]:
    """Serialize status read-modify-write across OpenProgram processes."""
    with _io_file_lock(
        path.with_suffix(".json.lock"),
        timeout_s=10.0,
        mode=0o600,
        reentrant=True,
    ):
        yield


class _WriterStatusStore:
    """The small status file under the workspace's internal runtime dir."""

    def __init__(self, memory_dir: Path):
        self.path = runtime_dir(Path(memory_dir)) / STATUS_FILE

    def load(self) -> dict[str, Any]:
        empty = {
            "last_outcome": None,
            "last_success_at": None,
            "last_failure": None,
        }
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError):
            return empty
        if (
            not isinstance(payload, dict)
            or payload.get("version") != STATUS_SCHEMA_VERSION
        ):
            return empty
        success = payload.get("last_success_at")
        failure = payload.get("last_failure")
        outcome = payload.get("last_outcome")
        if outcome not in ("success", "failure"):
            outcome = None
        if not isinstance(success, str):
            success = None
        if not (
            isinstance(failure, dict)
            and isinstance(failure.get("at"), str)
            and isinstance(failure.get("retryable"), bool)
        ):
            failure = None
        elif _normalize_reason_code(
            failure.get("reason_code")
        ) != failure.get("reason_code"):
            failure = None
        else:
            failure = {
                "at": failure["at"],
                "reason_code": failure["reason_code"],
                "retryable": failure["retryable"],
            }
        return {
            "last_outcome": outcome,
            "last_success_at": success,
            "last_failure": failure,
        }

    def _save(self, payload: dict[str, Any]) -> None:
        atomic_write(
            self.path,
            json.dumps(
                {"version": STATUS_SCHEMA_VERSION, **payload},
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            mode=0o600,
        )

    def record_success(self) -> None:
        with _STATUS_WRITE_LOCK, _status_file_lock(self.path):
            payload = self.load()
            payload["last_outcome"] = "success"
            payload["last_success_at"] = _now()
            self._save(payload)

    def record_failure(
        self,
        reason_code: MemoryWriteFailureCode | str | None,
        *,
        retryable: bool,
    ) -> bool:
        """Record one failure; True when nothing will retry it and it starts
        a failure streak, changes its reason, or is the first time this
        reason stops being retried: that is when someone should hear about
        it, since a retryable failure is retried on its own.

        Once a reason has stopped being retried, it reads as stopped until
        a write succeeds or the reason changes: several conversations
        failing for one cause, each a little behind the other, keep saying
        "stopped" rather than flipping back to "retrying" between them, and
        that one cause is announced once.
        """
        code = _normalize_reason_code(reason_code)
        with _STATUS_WRITE_LOCK, _status_file_lock(self.path):
            payload = self.load()
            previous = payload.get("last_failure") or {}
            same_streak = (
                payload.get("last_outcome") == "failure"
                and previous.get("reason_code") == code
            )
            stopped_before = same_streak and previous.get("retryable") is False
            retryable = bool(retryable) and not stopped_before
            news = not retryable and (
                not same_streak or previous.get("retryable") is True
            )
            payload["last_outcome"] = "failure"
            payload["last_failure"] = {
                "at": _now(),
                "reason_code": code,
                "retryable": retryable,
            }
            self._save(payload)
        return news


def record_success(memory_dir: Path) -> None:
    try:
        _WriterStatusStore(memory_dir).record_success()
    except Exception as exc:  # noqa: BLE001 - status cannot fail a write
        logger.debug("memory writer status success was not persisted: %s", exc)


def record_failure(
    memory_dir: Path,
    reason_code: MemoryWriteFailureCode | str | None,
    *,
    retryable: bool,
) -> None:
    try:
        news = _WriterStatusStore(memory_dir).record_failure(
            reason_code, retryable=retryable,
        )
    except Exception as exc:  # noqa: BLE001 - status cannot fail a write
        logger.debug("memory writer status failure was not persisted: %s", exc)
        return
    if news:
        _announce_failure(reason_code, retryable=False)


def _announce_failure(
    reason_code: MemoryWriteFailureCode | str | None, *, retryable: bool,
) -> None:
    """Tell open clients that memory stopped being written.

    Otherwise the only trace is the overview ``memory_get`` returns, which nobody reads until
    they wonder why memory has not kept up.
    """
    try:
        from openprogram.state.event_sink import emit_ws_frame

        emit_ws_frame({"type": "memory_writer_failed", "data": {
            "reason_code": _normalize_reason_code(reason_code),
            "retryable": bool(retryable),
        }})
    except Exception as exc:  # noqa: BLE001 - observability is non-blocking
        logger.debug("memory writer failure was not announced: %s", exc)


def record_active_workspace_failure(
    reason_code: MemoryWriteFailureCode | str | None,
    *,
    retryable: bool,
) -> None:
    """Record a failure for the active profile's memory workspace."""
    try:
        from openprogram.state.memory import store

        record_failure(store.root(), reason_code, retryable=retryable)
    except Exception as exc:  # noqa: BLE001 - observability is non-blocking
        logger.debug("memory writer status root was unavailable: %s", exc)


def _existing_workspace_id(memory_dir: Path) -> str | None:
    path = runtime_dir(memory_dir) / "workspace-id"
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value if _WORKSPACE_ID.fullmatch(value) else None


@dataclass(eq=False)
class _Reading:
    """What this process knows about reading the waiting turns of one store."""

    #: The reading in progress. Whoever asks meanwhile is given its result.
    running: Future | None = None
    #: Whether every conversation has been worked out once.
    complete: bool = False
    #: The conversations worked out so far. One whose facts are behind again,
    #: as while its turn runs, stays here.
    known: set[str] = field(default_factory=set)
    #: The others, each with the time since when none of them was worked out.
    missing: dict[str, float] = field(default_factory=dict)


_readings: WeakKeyDictionary[Any, _Reading] = WeakKeyDictionary()
_readings_lock = threading.Lock()

#: How long a status waits for facts that must be worked out. Below the limit of
#: ``facts_for``, because the rest of the status is made while that work goes on.
_FACTS_WAIT_SECONDS = 0.75

#: When none of the missing conversations was worked out for this long, they are
#: ones that cannot be read, and not ones still to come: the number is given
#: without them.
_MISSING_SETTLED_SECONDS = 60.0


def _read_waiting_groups(
    session_store: Any,
    reading: _Reading,
    *,
    wait_s: float | None = None,
) -> tuple[dict[str, list | None], bool]:
    ids = [
        session_id for session in session_store.list_sessions(limit=10**9, include_archived=True, with_record=True)
        if (session_id := str(session.get("id") or "").strip())
    ]
    if wait_s is None:
        facts = session_store.facts_for(ids, wait=_FACTS_WAIT_SECONDS)
    else:
        budget = max(0.0, float(wait_s))
        deadline = time.monotonic() + budget
        facts = dict(session_store.facts_for(ids, wait=min(_FACTS_WAIT_SECONDS, budget)))
        missing = [sid for sid in ids if facts.get(sid) is None]
        while missing and time.monotonic() < deadline:
            remaining = max(0.0, deadline - time.monotonic())
            step_wait = min(1.0, remaining)
            if step_wait <= 0.0:
                break
            refreshed = session_store.facts_for(missing, wait=step_wait)
            progressed = False
            next_missing: list[str] = []
            for sid in missing:
                val = refreshed.get(sid)
                if val is not None:
                    facts[sid] = val
                    progressed = True
                else:
                    next_missing.append(sid)
            missing = next_missing
            if not progressed:
                break
    if not reading.complete:
        now = time.monotonic()
        found = {session_id for session_id, known in facts.items() if known is not None}
        # While one after the other is worked out, the rest is still to come.
        since = {} if found & reading.missing.keys() else reading.missing
        reading.known |= found
        reading.missing = {session_id: since.get(session_id, now)
                           for session_id in facts if session_id not in reading.known}
        reading.complete = (
            not reading.missing
            or all(now - at >= _MISSING_SETTLED_SECONDS for at in reading.missing.values())
        )
    return {session_id: known and known["memory"] for session_id, known in facts.items()}, reading.complete


def _waiting_groups(
    session_store: Any, *, wait_s: float | None = None,
) -> tuple[dict[str, list | None], bool]:
    """The waiting turns of every conversation by their stored groups, and
    whether every conversation has been worked out once.

    Callers at the same time share one reading: each of them would ask for the
    same conversations and wait for them.
    """
    with _readings_lock:
        reading = _readings.setdefault(session_store, _Reading())
        running = reading.running
        if running is None:
            mine = reading.running = Future()
    if running is not None:
        return running.result()
    try:
        mine.set_result(_read_waiting_groups(session_store, reading, wait_s=wait_s))
    except BaseException as exc:
        mine.set_exception(exc)
        raise
    finally:
        with _readings_lock:
            reading.running = None
    return mine.result()


def pending_turn_count(
    memory_dir: Path,
    session_store: Any | None = None,
    *,
    wait_s: float | None = None,
) -> tuple[int | None, int]:
    """Citable chat turns without this workspace's marker, and how many
    conversations the number leaves out because theirs is not known.

    Pass ``wait_s`` (e.g. ``5.0`` from cold CLI status calls) to spend up to
    ``wait_s`` seconds warming missing conversation facts before reporting,
    returning an accurate count instead of ``None`` on a cold process.
    """
    if session_store is None:
        from openprogram.state.store.current import current_store

        session_store = current_store()
    from ..waiting_turns import waiting_counts

    groups, complete = _waiting_groups(session_store, wait_s=wait_s)
    counts = waiting_counts(groups, _existing_workspace_id(Path(memory_dir))).values()
    unknown = sum(count is None for count in counts)
    if complete:
        return sum(filter(None, counts)), unknown
    if wait_s is not None and any(count is not None for count in counts):
        return sum(filter(None, counts)), unknown
    return None, unknown


def retry_summary(memory_dir: Path) -> dict[str, Any]:
    """The idle-session watcher's retries for conversations that write to
    this memory, as the status shows them.

    ``waiting`` sessions are offered again at ``next_attempt_at``;
    ``stopped`` ones failed ``max_identical_failures`` times on the same
    input and wait for their conversation to change.
    """
    from ..session_watcher import SESSION_MAX_ATTEMPTS, retries_for

    entries = retries_for(memory_dir)
    waiting = [e for e in entries.values() if not e.get("stopped")]
    stopped = [e for e in entries.values() if e.get("stopped")]

    def stamp(value: Any) -> str | None:
        if not isinstance(value, (int, float)):
            return None
        return datetime.fromtimestamp(value, timezone.utc).isoformat()

    return {
        "waiting": len(waiting),
        "stopped": len(stopped),
        "next_attempt_at": stamp(min(
            (e["next_at"] for e in waiting), default=None,
        )),
        "max_attempts": max(
            (e["attempts"] for e in entries.values()), default=0,
        ),
        "max_identical_failures": SESSION_MAX_ATTEMPTS,
        "reason_codes": sorted({
            _normalize_reason_code(e.get("reason_code"))
            for e in entries.values()
        }),
    }


def status(
    memory_dir: Path,
    *,
    topics: TopicTree | None = None,
    wait_s: float | None = None,
) -> dict[str, Any]:
    """The writer's health. ``topics`` is the memory's Topic tree when the
    caller has just read it."""
    result = _WriterStatusStore(memory_dir).load()
    try:
        result["pending_turns"], unknown = pending_turn_count(
            memory_dir, wait_s=wait_s,
        )
    except Exception as exc:  # noqa: BLE001 - status remains queryable
        logger.debug("memory pending count unavailable: %s", exc)
        result["pending_turns"], unknown = None, 0
    if unknown and result["pending_turns"] is not None:
        # The number is then a lower bound.
        result["pending_turns_unknown"] = unknown
    # Both appear only while there is something to say, so a healthy
    # writer reads the same as it always has.
    try:
        retries = retry_summary(memory_dir)
    except Exception as exc:  # noqa: BLE001 - status remains queryable
        logger.debug("memory retry state unavailable: %s", exc)
        retries = None
    if retries and (retries["waiting"] or retries["stopped"]):
        result["retries"] = retries
    # Topic files that are not text: the one thing a file can hold that
    # memory cannot read. Each stays out of memory on its own.
    not_text = unreadable_topics(memory_dir, topics)
    if not_text:
        result["not_text"] = not_text
    paused = writing_paused(memory_dir)
    if paused:
        result["paused"] = paused
    return result


def unreadable_topics(memory_dir: Path, topics: TopicTree | None = None) -> list[str]:
    """Topic files (``topics/...``) whose bytes do not decode as text."""
    from ..markdown.parser import NOT_TEXT, read_topic_tree

    try:
        problems = (topics or read_topic_tree(Path(memory_dir) / "topics")).problems
    except Exception:  # noqa: BLE001 - status remains queryable
        return []
    return sorted(
        f"topics/{relative}" for relative, problem in problems.items()
        if problem == NOT_TEXT
    )


def writing_paused(memory_dir: Path) -> dict[str, Any] | None:
    """Why every conversation's writing into this memory is paused, from
    the watcher's record: this memory's own stop, or the writer's sign-in.
    None while nothing is paused."""
    try:
        from ..session_watcher import load_state, _same_dir

        state = load_state()
    except Exception:  # noqa: BLE001 - status remains queryable
        return None
    for scope, stops in (
        ("credential", state.get("credentials") or {}),
        ("workspace", {
            key: stop for key, stop in (state.get("workspaces") or {}).items()
            if _same_dir(key, memory_dir)
        }),
    ):
        for stop in stops.values():
            return {
                "scope": scope,
                "reason_code": _normalize_reason_code(stop.get("reason_code")),
                "reason": str(stop.get("reason") or ""),
            }
    return None


__all__ = [
    "STATUS_FILE", "STATUS_SCHEMA_VERSION", "pending_turn_count",
    "record_active_workspace_failure", "record_failure", "record_success",
    "status",
]
