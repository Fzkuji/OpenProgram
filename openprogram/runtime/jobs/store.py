"""Job persistence — one ``jobs.json`` document per session, a value of its record.

Schema:

  {"jobs": {<job_id>: <Job.to_dict>, ...}, "version": 1}

The store is intentionally per-session: jobs always belong to one
session (design D6). The catalog knows which sessions have the document
and which of these have a job that is not over; "list all running jobs"
asks those and no other.

Concurrency: every public method takes the lock for the session (one
``threading.Lock`` per session_id). Inside the lock we read → mutate →
write. The runner submits state transitions from worker threads; the
lock serialises them.

Persistence is *idempotent* on Job.id — re-saving the same job just
overwrites the dict entry. Status transitions are validated against
``can_transition`` and raise ``ValueError`` on illegal moves so a
buggy code path can't smuggle ``completed → running``.

Crash recovery (D12): ``reconcile_orphans()`` looks at the conversations
the catalog names and flips any non-terminal job to ``errored`` with
``error="worker died before completion"``. Called once at process
startup.
"""
from __future__ import annotations

import json
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, Callable, Optional

from openprogram.host._platform import locking

from openprogram.runtime.jobs.types import (
    Job,
    JobStatus,
    is_terminal,
    can_transition,
)
import logging
from openprogram.host._platform.locking import KeyedLocks

_log = logging.getLogger(__name__)


_session_lock = KeyedLocks()


@contextmanager
def _session_file_lock(path):
    lock_path = path.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as handle:
        locking.flock(handle.fileno(), locking.LOCK_EX)
        try:
            yield
        finally:
            locking.flock(handle.fileno(), locking.LOCK_UN)


def _jobs_path(session_id: str):
    """The session's jobs.json document, or None if the session
    doesn't exist (e.g. the session was deleted)."""
    from openprogram.state.store import default_store
    store = default_store()
    sdir = store._session_dir(session_id)  # noqa: SLF001 — re-read after session lock
    if not sdir.exists():
        return None
    return store.state_file(session_id, "jobs.json")


def _load_raw(path) -> dict[str, dict[str, Any]]:
    # One read: asking whether the document exists first would be a second one.
    try:
        return _rows_in(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _rows_in(content: str) -> dict[str, dict[str, Any]]:
    try:
        blob = json.loads(content)
    except ValueError:
        return {}
    if not isinstance(blob, dict):
        return {}
    jobs = blob.get("jobs")
    if not isinstance(jobs, dict):
        return {}
    return jobs


def _jobs_in(rows: dict[str, dict[str, Any]]) -> Iterator[Job]:
    for row in rows.values():
        try:
            yield Job.from_dict(row)
        except Exception:  # noqa: BLE001 - one unreadable row hides no other
            continue


#: A conversation's Jobs changed: its Activity lists read again
#: (``host/_platform/changes.py``). Keyed by the sessions the Job is listed in.
RUNS_TOPIC = "runs"


def _runs_changed(session_id: str, job: Optional[Job] = None) -> None:
    from openprogram.host._platform import changes
    from openprogram.runtime.jobs.notices import is_outside_sender

    sessions: set[str] = set()
    if session_id and not is_outside_sender(session_id):
        sessions.add(session_id)
    if job is not None:
        if job.parent_session_id and not is_outside_sender(job.parent_session_id):
            sessions.add(job.parent_session_id)
        if job.caller_session_id and not is_outside_sender(job.caller_session_id, job.caller_msg_id):
            sessions.add(job.caller_session_id)
    if sessions:
        changes.signal(RUNS_TOPIC, *sorted(sessions))


MAX_TERMINAL_JOBS_PER_SESSION = 500


def _is_terminal_row(row: Any) -> bool:
    if not isinstance(row, dict):
        return False
    try:
        return is_terminal(JobStatus(str(row.get("status") or "")))
    except ValueError:
        return False


def _prune_terminal_jobs(jobs: dict[str, dict[str, Any]], *, limit: int = MAX_TERMINAL_JOBS_PER_SESSION) -> dict[str, dict[str, Any]]:
    if len(jobs) <= limit:
        return jobs
    live: dict[str, dict[str, Any]] = {}
    terminal: list[tuple[float, str, dict[str, Any]]] = []
    for job_id, row in jobs.items():
        if _is_terminal_row(row):
            stamp = float(row.get("updated_at") or row.get("created_at") or 0.0)
            terminal.append((stamp, job_id, row))
        else:
            live[job_id] = row
    if len(terminal) <= limit:
        return jobs
    terminal.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for _stamp, job_id, row in terminal[:limit]:
        live[job_id] = row
    return live


def _write_raw(path, jobs: dict[str, dict[str, Any]]) -> None:
    payload = {"version": 1, "jobs": _prune_terminal_jobs(jobs)}
    path.write_text(json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":")), encoding="utf-8")


def _ensure_session(session_id: str):
    """Materialise the session and return its jobs.json document. Returns
    None if the session can't be opened — caller should treat as
    "job store unavailable" and degrade gracefully."""
    from openprogram.state.store import default_store
    store = default_store()
    pair = store._open(session_id, create_if_missing=True)  # noqa: SLF001
    if pair is None:
        return None
    session_log, _ = pair
    return store.state_file_at(session_log.path, "jobs.json")


def save_job(
    session_id: str,
    job: Job,
    *,
    _mirror: bool = True,
) -> None:
    """Idempotent write — overwrites the entry for ``job.id``."""
    from openprogram.state.store.session.files.session_lock import session_interprocess_lock
    new_row = job.to_dict()
    changed = False
    with session_interprocess_lock(session_id):
        path = _ensure_session(session_id)
        if path is None:
            return
        with _session_lock(session_id):
            with _session_file_lock(path):
                jobs = _load_raw(path)
                if jobs.get(job.id) != new_row:
                    jobs[job.id] = new_row
                    _write_raw(path, jobs)
                    changed = True
    if changed:
        _runs_changed(session_id, job)
    if _mirror and changed:
        mirror_linked_job_to_caller(job)


def mirror_linked_job_to_caller(job: Job) -> None:
    """Durably mirror cross-session linked status at its origin turn."""
    from openprogram.runtime.jobs.notices import is_outside_sender

    caller_session_id = job.caller_session_id
    if (
        job.relation != "linked"
        or not caller_session_id
        or is_outside_sender(caller_session_id, job.caller_msg_id)
        or caller_session_id == job.parent_session_id
        or not job.origin_turn_id
    ):
        return
    from dataclasses import replace

    save_job(
        caller_session_id,
        # Preserve parent_session_id as the real execution session so
        # subtree accounting, tool-call counting and outgoing rows keep
        # the target conversation's identity; only the canonical execution
        # row carries notice_pending.
        replace(job, notice_pending=None),
        _mirror=False,
    )


def settle_notice(session_id: str, job_id: str) -> None:
    """The parent's notice for this Job is queued (or not owed): clear the mark."""
    from openprogram.state.store.session.files.session_lock import session_interprocess_lock
    with session_interprocess_lock(session_id):
        path = _jobs_path(session_id)
        if path is None or not path.exists():
            return
        with _session_lock(session_id):
            with _session_file_lock(path):
                jobs = _load_raw(path)
                row = jobs.get(job_id)
                if not row or not row.get("notice_pending"):
                    return
                row["notice_pending"] = None
                _write_raw(path, jobs)


def load_job(session_id: str, job_id: str) -> Optional[Job]:
    from openprogram.state.store.session.files.session_lock import session_interprocess_lock
    with session_interprocess_lock(session_id):
        path = _jobs_path(session_id)
        if path is None or not path.exists():
            return None
        with _session_lock(session_id):
            with _session_file_lock(path):
                jobs = _load_raw(path)
    row = jobs.get(job_id)
    if not row:
        return None
    try:
        return Job.from_dict(row)
    except Exception:
        return None


def list_jobs(
    session_id: str,
    *,
    status_filter: Optional[set[JobStatus]] = None,
    limit: Optional[int] = None,
    lock_timeout: Optional[float] = None,
) -> list[Job]:
    """Return jobs in this session, newest first (by created_at desc).

    With ``lock_timeout``, raises :class:`TimeoutError` if another process
    keeps the session locked that long; by default it waits for the lock.
    """
    from openprogram.state.store.session.files.session_lock import session_interprocess_lock
    with session_interprocess_lock(session_id, timeout=lock_timeout):
        path = _jobs_path(session_id)
        if path is None or not path.exists():
            return []
        with _session_lock(session_id):
            with _session_file_lock(path):
                rows = _load_raw(path)
    out = [job for job in _jobs_in(rows) if not status_filter or job.status in status_filter]
    out.sort(key=lambda x: x.created_at or 0, reverse=True)
    if limit is not None:
        out = out[:limit]
    return out


class StoredJobs:
    """One session's Jobs as they are stored, for reading: the Jobs are
    shared by every reader and never changed."""

    def __init__(self, content: str = ""):
        self.content = content
        #: Newest first.
        self.jobs: tuple[Job, ...] = ()
        self.by_id: dict[str, Job] = {}
        #: The Jobs each Job started (``parent_job_id``).
        self.started_by: dict[str, list[Job]] = {}
        if not content:
            return
        self.jobs = tuple(sorted(_jobs_in(_rows_in(content)), key=lambda job: job.created_at or 0, reverse=True))
        for job in self.jobs:
            self.by_id[job.id] = job
            if job.parent_job_id:
                self.started_by.setdefault(job.parent_job_id, []).append(job)


_NO_JOBS = StoredJobs()
#: Sessions whose Jobs are kept as objects.
_STORED_KEPT = 256
_stored: "OrderedDict[str, StoredJobs]" = OrderedDict()
_stored_lock = threading.Lock()


def stored_jobs(session_id: str) -> StoredJobs:
    """The session's Jobs for a reader that changes none of them.

    Activity asks for a conversation's Jobs for every run it projects, on
    every event. The document is one value of the session's record, which
    hands out the same text until the next write, so the Jobs are made from it
    once per write, and reading them takes no lock.
    """
    path = _jobs_path(session_id)
    try:
        content = path.read_text(encoding="utf-8") if path is not None else ""
    except (OSError, ValueError):
        content = ""
    if not content:
        return _NO_JOBS
    with _stored_lock:
        found = _stored.get(session_id)
        if found is not None and (found.content is content or found.content == content):
            _stored.move_to_end(session_id)
            return found
    found = StoredJobs(content)
    with _stored_lock:
        _stored[session_id] = found
        while len(_stored) > _STORED_KEPT:
            _stored.popitem(last=False)
    return found


def update_job_status(
    session_id: str,
    job_id: str,
    new_status: JobStatus,
    *,
    expected_status: Optional[JobStatus] = None,
    **fields: Any,
) -> Optional[Job]:
    """Atomic state transition + extra-field stamp.

    Validates the (from, to) edge against ``can_transition``. Raises
    ``ValueError`` on illegal transitions so callers can't accidentally
    revive a terminal job.

    ``fields`` overrides any Job attribute — typical use is
    ``head_id=...``, ``result_text=...``, ``error=...``, plus the
    timestamp fields the runner stamps explicitly.

    With ``expected_status``, a stale caller receives the current row without
    changing any fields. The comparison shares the write lock so a progress
    stamp cannot race a terminal transition and try to resurrect the job.
    """
    from openprogram.state.store.session.files.session_lock import session_interprocess_lock
    with session_interprocess_lock(session_id):
        path = _ensure_session(session_id)
        if path is None:
            return None
        result = _update_job_status_locked(
            session_id, path, job_id, new_status,
            expected_status=expected_status, fields=fields)
    if result is None:
        return None
    mirror_linked_job_to_caller(result)
    return result


def _update_job_status_locked(
    session_id: str, path, job_id: str, new_status: JobStatus,
    *, expected_status: Optional[JobStatus], fields: dict[str, Any],
) -> Optional[Job]:
    with _session_lock(session_id):
        with _session_file_lock(path):
            jobs = _load_raw(path)
            row = jobs.get(job_id)
            if not row:
                return None
            try:
                t = Job.from_dict(row)
            except Exception:
                return None
            if expected_status is not None and t.status != expected_status:
                return t
            if t.status == new_status:
                # Non-terminal no-op transitions may refresh progress fields.
                # A terminal row is an immutable outcome: a retry or racing
                # cancellation must not rewrite its first reason/result.
                if not is_terminal(t.status):
                    for k, v in fields.items():
                        if hasattr(t, k):
                            setattr(t, k, v)
                    jobs[job_id] = t.to_dict()
                    _write_raw(path, jobs)
                    _runs_changed(session_id, t)
            elif not can_transition(t.status, new_status):
                raise ValueError(
                    f"illegal job transition {t.status.value} → "
                    f"{new_status.value} (job {job_id})"
                )
            else:
                t.status = new_status
                # Time-stamp the transition.
                now = time.time()
                if new_status == JobStatus.QUEUED and t.queued_at is None:
                    t.queued_at = now
                elif new_status == JobStatus.RUNNING and t.started_at is None:
                    t.started_at = now
                elif is_terminal(new_status) and t.completed_at is None:
                    t.completed_at = now
                if is_terminal(new_status):
                    # The parent still has to hear this ended; settled once
                    # its notice is queued (jobs/handoff.py).
                    from openprogram.runtime.jobs.handoff import this_process
                    t.notice_pending = this_process()
                if new_status == JobStatus.CANCELLED and t.cancel_requested_at is None:
                    t.cancel_requested_at = now
                for k, v in fields.items():
                    if hasattr(t, k):
                        setattr(t, k, v)
                jobs[job_id] = t.to_dict()
                _write_raw(path, jobs)
                _runs_changed(session_id, t)
    return t


def reconcile_orphans(
    *,
    legacy_only: bool = False,
    on_reconciled: Optional[Callable[[Job], None]] = None,
) -> int:
    """Flip the non-terminal jobs → errored, in the conversations the catalog names for them.

    Called once at process startup (server.py / dispatcher entry).
    ``legacy_only`` leaves Jobs with durable admission ids to the
    resource reconciler.
    ``on_reconciled`` receives each canonical recovered Job after its caller
    mirror is current; caller-side linked mirrors are not reported twice.
    Returns the number of jobs reconciled.
    """
    from openprogram.state.store import default_store
    store = default_store()
    if not store.root_path.exists():
        return 0
    count = 0
    linked_updates: list[tuple[str, Job]] = []
    for sid in store.catalog.with_document("jobs.json", open=True):
        path = _jobs_path(sid)
        if path is None:
            continue
        with _session_lock(sid):
            with _session_file_lock(path):
                try:
                    rows = _load_raw(path)
                except Exception:
                    continue
                mutated = False
                for tid, row in list(rows.items()):
                    try:
                        t = Job.from_dict(row)
                    except Exception:
                        continue
                    if is_terminal(t.status):
                        continue
                    if legacy_only and t.admission_id:
                        continue
                    old = t.status
                    t.status = JobStatus.ERRORED
                    t.completed_at = time.time()
                    t.error = "worker died before completion"
                    t.reason_code = "error.worker_lost"
                    rows[tid] = t.to_dict()
                    linked_updates.append((sid, t))
                    mutated = True
                    count += 1
                    # Per-job git commit would be noisy on startup with
                    # many orphans; aggregate them under one commit below.
                    _ = old  # quiet linter
                if mutated:
                    _write_raw(path, rows)
                    _runs_changed(sid)
    for sid, job in linked_updates:
        # A cross-session linked job is also stored as a caller-side mirror
        # under caller_session_id. Notify and re-mirror only from the
        # canonical execution row (sid == job.parent_session_id, distinct
        # from caller_session_id when cross-session).
        is_linked_mirror = bool(
            job.relation == "linked"
            and job.caller_session_id
            and (
                sid != job.parent_session_id
                or job.caller_session_id == job.parent_session_id
            )
        )
        if not is_linked_mirror:
            mirror_linked_job_to_caller(job)
            if on_reconciled is not None:
                on_reconciled(job)
    return count


__all__ = [
    "save_job",
    "load_job",
    "list_jobs",
    "stored_jobs",
    "update_job_status",
    "reconcile_orphans",
    "mirror_linked_job_to_caller",
]
