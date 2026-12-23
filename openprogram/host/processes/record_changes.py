"""Telling windows the process records changed, and the Worker a supervisor ended.

``processes.db`` is written by each command's supervisor, a process of its
own: its start, output and exit. The Worker watches the database
(:func:`watch_records`) and signals :data:`TOPIC`, which also reaches the
windows as a ``changed`` frame; a window showing a conversation's programs
reads them again then, instead of on a timer. A quiet running command
writes nothing.

The file is not keyed by conversation: one event says only that some record
changed.

A supervisor that ends normally writes its command's end first. One that is
killed or crashes cannot, so the Worker follows every live record's
supervisor (:func:`follow_supervisors`): the operating system announces its
exit (``process_exits``) on :data:`SUPERVISORS_TOPIC`, and a record it left
live turns ``unknown``.
"""
from __future__ import annotations

from openprogram.host._platform import changes

TOPIC = "processes"
#: Signalled, keyed ``<record id>/<supervisor pid>``, when a live record's
#: supervisor ends. Inside the Worker only.
SUPERVISORS_TOPIC = "processes.supervisors"

changes.publish(TOPIC)


def watch_records(store=None) -> None:
    """In the Worker: a write to the process records signals :data:`TOPIC`.
    Registering it again (the exit-notice loop does too) changes nothing."""
    from .store import ProcessStore

    changes.watch_database((store or ProcessStore()).path, TOPIC)


def supervisor_runs(record: dict) -> bool:
    """Whether the supervisor of ``record`` still runs. An identity that
    cannot be read, or one an earlier version wrote as text, does not decide:
    the supervisor's doorbell does."""
    from openprogram.host._platform.processes import is_start_token, process_alive, process_started_as
    from . import channel
    from .store import process_identity

    pid, identity = record.get("supervisor_pid"), record.get("supervisor_start") or record.get("supervisor_identity")
    if not pid or not process_alive(pid):
        return False
    same = process_started_as(pid, identity, process_identity) if identity else None
    if same is False and is_start_token(identity):
        return False
    answered = channel.answers(record)
    return same is not False if answered is None else answered


def find_supervisor(store, record: dict) -> bool:
    """Whether the supervisor of ``record`` runs; a record that says
    otherwise is corrected."""
    from .store import process_identity

    if not supervisor_runs(record):
        return False
    pid = record["supervisor_pid"]
    store.supervisor_found(record["id"], pid, process_identity(pid))
    return True


def supervisor_gone(store, process_id: str, pid: int) -> bool:
    """The supervisor ``pid`` seems to have ended: its live record turns
    ``unknown``, unless it still runs. Whether the record did."""
    from .store import LIVE

    record = store.get(process_id)
    if record is None or record["status"] not in LIVE or record.get("supervisor_pid") != pid:
        return False
    return not find_supervisor(store, record) and store.supervisor_ended(process_id, pid)


def follow_supervisors(store, ended=()) -> int:
    """Mark the records whose supervisor ``ended`` (keys signalled on
    :data:`SUPERVISORS_TOPIC`), find again those marked while theirs still
    runs, then follow the supervisor of every live record. Following one
    already followed changes nothing, and one that already ended is announced
    at once. Returns how many records turned ``unknown``."""
    from openprogram.host._platform.process_exits import watch_process
    from .store import process_identity

    lost = 0
    for key in ended:
        process_id, _, pid = key.rpartition("/")
        if process_id and pid.isdigit() and supervisor_gone(store, process_id, int(pid)):
            lost += 1
    for record in store.lost_supervisors():
        find_supervisor(store, record)
    for process_id, pid, identity in store.live_supervisors():
        watch_process(pid, identity, SUPERVISORS_TOPIC, f"{process_id}/{pid}", identify=process_identity)
    return lost


__all__ = ["SUPERVISORS_TOPIC", "TOPIC", "find_supervisor", "follow_supervisors", "supervisor_gone",
           "supervisor_runs", "watch_records"]
