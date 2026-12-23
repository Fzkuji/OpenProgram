"""One worker replaces another with its imports already done.

A worker spends most of its start importing. When a running worker is
replaced (an update, ``openprogram restart``), the next process does that
while the running one still serves, and only then is the running one stopped:

1. whoever replaces the worker writes the request, naming the running worker
   (:func:`request`), and starts the next process;
2. that process finds the profile's lock held by the worker the request
   names. It imports what serving needs, touching nothing of the profile's,
   says it is ready and waits for the lock (:func:`take_over`);
3. the running worker is stopped (``lifecycle.hand_over``). Its last act is to
   release the lock, and the waiting process is the worker.

The lock stays the one thing that decides: at no time do two workers own the
profile, and everything that reads or writes it happens after the lock is
taken. A request names one worker and lasts :data:`LIFETIME_SECONDS`; a
process that finds the lock held by another worker, or the request withdrawn
or expired, exits as any second worker does. Withdrawing comes first whenever
somebody stops the worker, so a stopped worker is never followed by a
successor nobody asked for.
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from openprogram.host._platform.filesystem import replace_file, retry_sharing_violation
from openprogram.host._platform.processes import process_alive
from openprogram.host.worker import paths
from openprogram.host.worker.lock import WorkerLock

from .startup_log import worker_print

#: Longer than any replacement waits for running tasks after its successor is ready.
LIFETIME_SECONDS = 600.0
#: How often a waiting successor tries the lock: the gap it can add.
LOCK_POLL_SECONDS = 0.02


@dataclass(frozen=True)
class Request:
    predecessor: int
    deadline: float
    #: The service job the successor runs as, when a service manager runs it.
    job: str = ""


def _write(target: Path, text: str) -> None:
    staged = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    staged.write_text(text, encoding="utf-8")
    replace_file(staged, target)


def _remove(target: Path) -> None:
    retry_sharing_violation(lambda: target.unlink(missing_ok=True))


def request(predecessor: int, *, job: str = "") -> None:
    """Ask for a successor to the running worker ``predecessor``."""
    _remove(paths.successor_path())
    _write(paths.handover_path(), json.dumps(
        {"predecessor": predecessor, "deadline": time.time() + LIFETIME_SECONDS, "job": job}) + "\n")


def on_disk() -> Request | None:
    """The last request that was neither withdrawn nor fulfilled, in force or expired."""
    try:
        raw = json.loads(paths.handover_path().read_text(encoding="utf-8"))
        return Request(int(raw["predecessor"]), float(raw["deadline"]), str(raw.get("job") or ""))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def current() -> Request | None:
    """The request in force, or None."""
    found = on_disk()
    return found if found is not None and time.time() < found.deadline else None


def withdraw() -> None:
    """No successor is wanted any more; one that is waiting exits."""
    for path in (paths.handover_path(), paths.successor_path()):
        _remove(path)


def ready_successor() -> int | None:
    """The PID of the successor waiting for the lock, or None."""
    if current() is None:
        return None
    try:
        pid = int(paths.successor_path().read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return pid if process_alive(pid) else None


def take_over(lock: WorkerLock, prepare: Callable[[], None]) -> bool:
    """Prepare and become the worker, if this process was started as ``lock``'s holder's successor.

    Returns whether ``lock`` is now held. ``prepare`` runs while the other
    worker owns the profile, so it may only import.
    """
    asked = current()
    if asked is None or asked.predecessor != lock.holder_pid:
        return False
    worker_print(f"succeeding worker {asked.predecessor}: preparing while it serves")
    prepare()
    if current() != asked:
        return False
    _write(paths.successor_path(), f"{os.getpid()}\n")
    worker_print("succeeding: ready, waiting for the lock")
    while current() == asked:
        if lock.try_acquire():
            if current() == asked:
                withdraw()
                worker_print(f"succeeded worker {asked.predecessor}")
                return True
            lock.release()
            return False
        # The holder clears its PID from the file just before it lets go.
        if lock.holder_pid not in (None, asked.predecessor):
            return False
        time.sleep(LOCK_POLL_SECONDS)
    return False
