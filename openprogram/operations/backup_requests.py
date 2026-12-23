"""Backups as the App uses them: listed, taken by schedule, restored by a restart.

A restore replaces files that the running worker holds open, so the worker
does not restore in place. :func:`request_restore` leaves a request in the
state directory and :func:`restart_worker_soon` replaces the worker; the next
worker calls :func:`apply_requested_restore` once it owns the profile and
before it opens any store. The outcome stays in the state directory for the
page that asked.
"""
from __future__ import annotations

import logging
import os
import re
import tarfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from openprogram.host._platform.filesystem import read_json_or_none, write_json_atomic
from openprogram.operations import backup

_log = logging.getLogger(__name__)

REQUEST_FILE = ".restore-request.json"
RESULT_FILE = ".restore-result.json"
#: A worker that starts later than this does not restore: the person has gone on with the state as it is.
REQUEST_VALID_SECONDS = 1800

SCHEDULE_SETTING = "backup.automatic"
SCHEDULES = {"daily": 86_400, "weekly": 7 * 86_400}
#: Automatic archives kept; the ones a person made are never removed.
AUTOMATIC_KEPT = 5
_LOOK_SECONDS = 1800

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*\.tar\.gz")
_KIND = re.compile(r"-(auto|with-keys|pre-restore|uploaded)-\d{8}-\d{6}\.tar\.gz$")


class BackupError(Exception):
    """Why a request about a backup is refused: ``code`` is stable, the message is for people."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def archive_path(name: str) -> Path:
    """The archive of that file name in the backups directory, and nowhere else."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise BackupError("not_found", "There is no such backup.")
    path = backup.backups_dir() / name
    if path.is_symlink() or not path.is_file():
        raise BackupError("not_found", "There is no such backup.")
    return path


def _kind(name: str) -> str:
    found = _KIND.search(name)
    return found.group(1) if found else "manual"


def list_backups() -> list[dict[str, Any]]:
    """Every archive, newest first. Only names and sizes are read: an archive can hold gigabytes."""
    rows: list[dict[str, Any]] = []
    for path in backup.backups_dir().glob("*.tar.gz"):
        try:
            info = path.lstat()
        except OSError:
            continue
        if path.is_symlink() or not path.is_file() or not _NAME.fullmatch(path.name):
            continue
        rows.append({"name": path.name, "size": info.st_size, "created_at": info.st_mtime, "kind": _kind(path.name)})
    return sorted(rows, key=lambda row: row["created_at"], reverse=True)


def create(*, include_credentials: bool = False, label: str | None = None) -> dict[str, Any]:
    """Make an archive and read it back before reporting it."""
    label = label or ("with-keys" if include_credentials else None)
    path = backup.create_backup(include_credentials=include_credentials, label=label)
    try:
        backup._archive_summary(path)
    except (OSError, tarfile.TarError) as exc:
        path.unlink(missing_ok=True)
        raise BackupError("unreadable", f"The archive could not be read back: {exc}") from exc
    return {"name": path.name, "size": path.stat().st_size, "created_at": path.stat().st_mtime, "kind": _kind(path.name)}


def _check_restorable(path: Path) -> None:
    """Refuse a file that is no backup before the worker stops for it. The
    restore itself validates every member again."""
    try:
        with tarfile.open(path, "r:gz") as archive:
            names = archive.getnames()
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise BackupError("unreadable", "This file is not a readable backup.") from exc
    if backup._MANIFEST_NAME not in names:
        raise BackupError("unreadable", "This file is not an OpenProgram backup.")


def adopt_upload(temporary: Path) -> dict[str, Any]:
    """Keep an uploaded archive among the backups."""
    _check_restorable(temporary)
    from openprogram.host._platform.filesystem import replace_file, restrict_to_user

    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = backup.backups_dir() / f"{backup._profile_name()}-uploaded-{stamp}.tar.gz"
    if target.exists():
        raise BackupError("busy", "Another backup was just uploaded. Try again.")
    replace_file(temporary, target)
    restrict_to_user(target)
    return {"name": target.name, "size": target.stat().st_size, "created_at": target.stat().st_mtime, "kind": "uploaded"}


def request_restore(name: str) -> str:
    """Leave the request the next worker carries out; its id."""
    path = archive_path(name)
    _check_restorable(path)
    request_id = uuid.uuid4().hex
    write_json_atomic(
        backup._state_dir() / REQUEST_FILE,
        {"id": request_id, "archive": path.name, "requested_at": time.time()}, mode=0o600,
    )
    return request_id


def withdraw_restore() -> None:
    (backup._state_dir() / REQUEST_FILE).unlink(missing_ok=True)


def last_restore() -> dict[str, Any] | None:
    """How the last requested restore ended, or ``None``."""
    found = read_json_or_none(backup._state_dir() / RESULT_FILE)
    return found if isinstance(found, dict) else None


def pending_restore() -> str | None:
    found = read_json_or_none(backup._state_dir() / REQUEST_FILE)
    return found.get("id") if isinstance(found, dict) and isinstance(found.get("id"), str) else None


def restart_worker_soon() -> None:
    """Replace this worker from a process of its own, which outlives it."""
    from openprogram.operations.self_update.delivery.controller import spawn_detached
    from openprogram.host.worker import paths
    from openprogram.operations.worker.lifecycle import _detached_worker_command

    command = _detached_worker_command()
    environment = {key: value for key, value in os.environ.items() if key != "OPENPROGRAM_WORKER_PROCESS_PID"}
    spawn_detached([*command[:-1], "restart"], environment, paths.log_path())


def apply_requested_restore() -> dict[str, Any] | None:
    """Carry out the request left for this worker, if any; what came of it.

    Called by a worker that owns the profile and has opened no store. The
    request is removed first, so a restore that ends the process is not
    repeated at the next start. The state before it is archived as the
    command does, and a restore that fails puts back what was there.
    """
    state = backup._state_dir()
    _recover_interrupted(state)
    request_file = state / REQUEST_FILE
    if not request_file.exists():
        return None
    request = read_json_or_none(request_file)
    request_file.unlink(missing_ok=True)
    if not isinstance(request, dict) or not isinstance(request.get("requested_at"), (int, float)):
        return None
    if not 0 <= time.time() - request["requested_at"] <= REQUEST_VALID_SECONDS:
        return None
    result: dict[str, Any] = {"id": request.get("id"), "archive": request.get("archive"), "ok": False}
    try:
        archive = archive_path(str(request.get("archive") or ""))
        with backup._restore_state_lock(state):
            safety = backup.create_backup(
                include_credentials=backup._archive_carries_credentials(archive), label="pre-restore", _lock_held=True)
            result["safety"] = safety.name
            backup.restore_archive(archive, state, _lock_held=True)
        result["ok"] = True
    except Exception as exc:  # noqa: BLE001 - the worker starts with the state that is there, and the page says why.
        _log.warning("the requested restore failed", exc_info=True)
        result["error"] = f"{type(exc).__name__}: {exc}"
        # The journal goes once everything it names is back, and none exists before a file is replaced.
        result["previous_state"] = not backup.restore_journal_path(state).exists()
    result["finished_at"] = time.time()
    write_json_atomic(state / RESULT_FILE, result, mode=0o600)
    return result


def _recover_interrupted(state: Path) -> None:
    """Reverse a restore that a crash or a power loss stopped half way."""
    if not backup.restore_journal_path(state).exists():
        return
    try:
        backup.recover_interrupted_restore(state)
    except (OSError, backup.RestoreBusyError):
        # A restore at the command line holds the lock, or the journal cannot
        # be read; the next restore reports the latter.
        _log.warning("an interrupted restore was not reversed", exc_info=True)


def take_due_backup(now: float | None = None) -> dict[str, Any] | None:
    """The automatic backup when one is due by the setting, else ``None``."""
    from openprogram.state.settings import setting_value

    every = SCHEDULES.get(str(setting_value(SCHEDULE_SETTING) or ""))
    if every is None:
        return None
    now = time.time() if now is None else now
    automatic = [row for row in list_backups() if row["kind"] == "auto"]
    if automatic and now - automatic[0]["created_at"] < every:
        return None
    made = create(label="auto")
    for row in [made, *automatic][AUTOMATIC_KEPT:]:
        archive_path(row["name"]).unlink(missing_ok=True)
    return made


def start_automatic(*, first_delay: float = 300.0) -> threading.Thread:
    """Look twice an hour whether an automatic backup is due."""
    def run() -> None:
        time.sleep(first_delay)
        while True:
            try:
                made = take_due_backup()
                if made is not None:
                    _log.info("automatic backup made: %s", made["name"])
            except Exception:  # noqa: BLE001 - the next look tries again
                _log.warning("automatic backup failed", exc_info=True)
            time.sleep(_LOOK_SECONDS)

    thread = threading.Thread(target=run, daemon=True, name="automatic-backup")
    thread.start()
    return thread


__all__ = [
    "BackupError", "adopt_upload", "apply_requested_restore", "archive_path", "create", "last_restore",
    "list_backups", "pending_restore", "request_restore", "restart_worker_soon", "start_automatic",
    "take_due_backup", "withdraw_restore",
]
