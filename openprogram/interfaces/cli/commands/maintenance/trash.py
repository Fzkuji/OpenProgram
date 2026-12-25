"""List, restore and clean recoverable deletions.

Without ``--machine`` this computer's trash: its own runs and those of its
Docker containers, whose trash folders are mounted from here. An SSH host
keeps its trash on the host; ``--machine <id>`` reads and restores it there. A
paired mesh computer runs OpenProgram, and its own ``trash`` command lists what
commands sent to it deleted.
"""
from __future__ import annotations

import sys
from typing import Any


_SCOPE = (
    "Covers rm, rmdir, unlink, find -delete, git clean and Python and Node delete calls "
    "of agent commands, scheduled commands and background jobs, on this computer, in Docker "
    "containers and on SSH hosts (--machine ID). A paired mesh computer lists its own. Not covered: "
    "absolute paths such as /bin/rm, rsync --delete, overwriting a file, remote sandboxes, and "
    "execution.native_delete turned on."
)


def _ssh_backend(machine_id: str) -> tuple[Any, str] | tuple[None, str]:
    """``(backend, label)`` for an SSH or WSL machine, or ``(None, message)``."""
    from openprogram.host import machines
    from openprogram.host.backend import backend_for

    machine = machines.get_machine(machine_id)
    if machine is None:
        return None, f"No machine {machine_id!r}."
    if machine.method == "mesh":
        return None, f"{machine.id} is another OpenProgram computer with a trash of its own; run this command there."
    if machine.method == "remote_sandbox":
        return None, f"{machine.id} is a remote sandbox, which keeps no trash."
    if machine.method not in ("ssh", "wsl"):
        return None, ""
    return backend_for(machine), f"{machine.method}:{machine.id}"


def _records(machine_id: str | None) -> list[dict[str, Any]]:
    from openprogram.host.sandbox.recoverable_delete import list_deleted

    if machine_id and machine_id != "local":
        backend, label = _ssh_backend(machine_id)
        if backend is not None:
            from openprogram.host.sandbox.remote_delete import list_on_machine

            return list_on_machine(backend, where=label)
        if label:
            raise LookupError(label)
        return [record for record in list_deleted()
                if record.get("origin", {}).get("machine") == machine_id]
    records = list_deleted()
    return [record for record in records if not record["where"]] if machine_id == "local" else records


def _from(record: dict[str, Any]) -> str:
    origin = record.get("origin") or {}
    run = f"{record['session']}/{record['turn']}"
    if origin.get("kind") == "scheduled task":
        run = f"task {origin.get('task_id')}/{record['turn']}"
    elif origin.get("kind") == "job":
        run = f"{record['session']}/job {origin.get('job_id')}"
    return f"{record['where']} {run}" if record.get("where") else run


def _cmd_trash_list(machine_id: str | None = None) -> int:
    try:
        records = _records(machine_id)
    except (LookupError, OSError) as exc:
        print(f"Trash not read: {exc}", file=sys.stderr)
        return 1
    if not records:
        print("No recoverable deletion records.")
    else:
        print("id  status  kind  from  original_path")
        for entry in records:
            print(
                f"{entry['id']}  {entry['status']}  {entry.get('kind', 'unknown')}  "
                f"{_from(entry)}  {entry.get('original_path', '')}"
            )
    print(_SCOPE)
    return 0


def _restore(entry_id: str, machine_id: str | None) -> str:
    if machine_id and machine_id != "local":
        backend, label = _ssh_backend(machine_id)
        if backend is not None:
            from openprogram.host.sandbox.remote_delete import restore_on_machine

            return restore_on_machine(backend, entry_id, where=label)
        if label:
            raise LookupError(label)
    from openprogram.host.sandbox.recoverable_delete import restore_deleted_anywhere

    return str(restore_deleted_anywhere(entry_id))


def _cmd_trash_restore(entry_id: str, machine_id: str | None = None) -> int:
    try:
        destination = _restore(entry_id, machine_id)
    except KeyError:
        print(f"Trash entry not found: {entry_id}", file=sys.stderr)
        print(_SCOPE, file=sys.stderr)
        return 1
    except FileExistsError as exc:
        print(f"Refusing to overwrite existing path: {exc.filename}", file=sys.stderr)
        return 1
    except FileNotFoundError:
        print(f"Trash entry is no longer available: {entry_id}", file=sys.stderr)
        return 1
    except (LookupError, OSError, RuntimeError, ValueError) as exc:
        print(f"Failed to restore trash entry {entry_id}: {exc}", file=sys.stderr)
        return 1
    print(f"Restored {entry_id} to {destination}")
    return 0


def _cmd_trash_clean() -> int:
    from openprogram.host.sandbox import trash_retention
    from openprogram.host.sandbox.recoverable_delete import trash_base

    policy = trash_retention.Policy.from_settings()
    removed = trash_retention.prune(trash_base(), policy)
    print(f"Removed {len(removed)} run(s) from the trash "
          f"(older than {policy.max_age_days:g} days or over {policy.max_bytes // (1024 * 1024)} MB; "
          "0 means no limit).")
    return 0


__all__ = ["_cmd_trash_clean", "_cmd_trash_list", "_cmd_trash_restore"]
