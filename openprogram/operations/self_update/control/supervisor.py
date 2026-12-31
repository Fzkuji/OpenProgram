"""The update controller's entry module, its lock, and its wait for quiet work.

Service jobs start this module by name with an update id; :mod:`.switch` does the work.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import stat
import time
from typing import Iterator

from openprogram.host._platform import filesystem
from openprogram.host._platform import locking


def _sandbox_executable() -> Path:
    path = Path("/usr/bin/sandbox-exec")
    if not path.is_file() or path.is_symlink() or not os.access(path, os.X_OK):
        raise RuntimeError("sandbox-exec is required for running a candidate")
    return path


@contextmanager
def _controller_lock(update_dir: Path) -> Iterator[bool]:
    path = update_dir / "supervisor.lock"
    descriptor = os.open(
        path,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    acquired = False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise RuntimeError("supervisor lock is not a regular file")
        filesystem.restrict_descriptor_to_user(descriptor)
        try:
            locking.flock(
                descriptor, locking.LOCK_EX | locking.LOCK_NB
            )
            acquired = True
        except BlockingIOError:
            pass
        yield acquired
    finally:
        if acquired:
            locking.flock(descriptor, locking.LOCK_UN)
        os.close(descriptor)


def _running_work():
    """Yield a description of each piece of work that blocks a worker restart.

    Lazy, because polling only needs to know whether there is a first one.
    """
    from openprogram.runtime.jobs.store import list_jobs
    from openprogram.runtime.jobs.types import JobStatus
    from openprogram.state.store import default_store

    from openprogram.runtime.execution.store import default_store as execution_store
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor
    from openprogram.models.usage.ledger import default_ledger

    # The supervisor is its own process, so each poll reads the Worker's
    # logs again. SessionStore's list index is process-local too.
    executions = execution_store().fresh_view()
    if ResourceGovernor(default_ledger).has_live_jobs():
        yield "background jobs holding a run slot"
    active = [item for item in executions.list_nonterminal() if item.current_attempt_id is not None or item.status.value in {
        "running", "pausing", "cancelling",
    }]
    for item in active:
        yield f"execution {item.execution_id} ({item.status.value}) in conversation {item.session_id}"
    sessions = default_store()
    # Refresh the legacy projection inventory as well. Canonical paused
    # foreground turns can legitimately retain a running session summary.
    from openprogram.state.store import SessionStore
    if isinstance(sessions, SessionStore):
        fresh = SessionStore(sessions.root_path)
        try:
            inventory = fresh.list_sessions(include_archived=True, limit=100_000, with_record=True)
        finally:
            fresh.close()
    else:
        inventory = sessions.list_sessions(include_archived=True, limit=100_000)
    for session in inventory:
        history = executions.list_for_session(session["id"])
        if session.get("status") == "running" and not history:
            yield f"a turn in conversation {session['id']}"
        try:
            jobs = list_jobs(session["id"], status_filter={JobStatus.RUNNING}, limit=100_000, lock_timeout=1.0)
        except TimeoutError:
            # A held lock must not stall the poll past its deadline, and
            # what cannot be read is not known to be quiet.
            yield f"conversation {session['id']} (locked by another process)"
            continue
        for job in jobs:
            canonical = executions.get_execution(job.id)
            if canonical is None or canonical.current_attempt_id is not None:
                yield f"job {job.id} in conversation {session['id']}"


def active_work() -> list[str]:
    """What is running right now, by the rule ``_wait_for_quiescence`` waits on."""
    return list(dict.fromkeys(_running_work()))


def _wait_for_quiescence(deadline: float) -> bool:
    while time.time() < deadline:
        if next(_running_work(), None) is None:
            return True
        time.sleep(0.2)
    return False


def main(argv: list[str] | None = None) -> int:
    from openprogram.host._platform import runtime_layout as paths
    from .switch import run

    paths.apply_base_environment()
    parser = argparse.ArgumentParser(description="Run one OpenProgram self-update")
    parser.add_argument("update_id")
    return run(parser.parse_args(argv).update_id)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["main"]
