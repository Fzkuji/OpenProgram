"""Backups as the App uses them: made in a process of their own, listed, restored by a restart.

:func:`create` has the archive made by the Utility host's ``backup`` process
(:func:`make` is the job), so that reading and compressing the profile takes no
time from requests. One is made at a time; :func:`running` says how far it is,
:func:`cancel` ends it, and :func:`last_backup` says how the last one ended.

A restore replaces files that the running worker holds open, so the worker
does not restore in place. :func:`request_restore` leaves a request in the
state directory and :func:`restart_worker_soon` replaces the worker; the next
worker calls :func:`apply_requested_restore` once it owns the profile and
before it opens any store. The outcome stays in the state directory for the
page that asked. While a restore runs its request is ``RUNNING_FILE``: the
desktop App reads it and waits, and a worker that finds it at its start says
that the restore was interrupted.
"""
from __future__ import annotations

import errno
import logging
import os
import re
import tarfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import chinese_of
from openprogram.host._platform.disk_space import is_disk_full
from openprogram.host._platform.filesystem import plain_path, read_json_or_none, write_json_atomic
from openprogram.operations import backup

_log = logging.getLogger(__name__)

REQUEST_FILE = ".restore-request.json"
#: The request that is carried out now (``apps/desktop/main/worker/startup-probe.js`` reads it too).
RUNNING_FILE = ".restore-running.json"
RESULT_FILE = ".restore-result.json"
BACKUP_RESULT_FILE = ".backup-result.json"
#: A worker that starts later than this does not restore: the person has gone on with the state as it is.
REQUEST_VALID_SECONDS = 1800

SCHEDULE_SETTING = "backup.automatic"
SCHEDULES = {"daily": 86_400, "weekly": 7 * 86_400}
#: Automatic archives kept; the ones a person made are never removed.
AUTOMATIC_KEPT = 2
#: An automatic backup that is due waits this long for a moment without a running turn, then it is made all the same.
WAIT_FOR_IDLE_SECONDS = 86_400
_loaded_at = time.time()
_LOOK_SECONDS = 1800
#: After an automatic backup that failed or was cancelled. An attempt can write
#: gigabytes, so it is not repeated at the next look.
RETRY_SECONDS = 6 * 3600

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*\.tar\.gz")
_KIND = re.compile(r"-(auto|with-keys|pre-restore|uploaded)-\d{8}-\d{6}\.tar\.gz$")


class BackupError(Exception):
    """Why a request about a backup is refused: ``code`` is stable, the message is for people, ``zh`` in Chinese."""

    def __init__(self, code: str, message: str, zh: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.zh = zh


def archive_path(name: str) -> Path:
    """The archive of that file name in the backups directory, and nowhere else."""
    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise BackupError("not_found", "There is no such backup.", "没有这个备份。")
    path = backup.backups_dir() / name
    if path.is_symlink() or not path.is_file():
        raise BackupError("not_found", "There is no such backup.", "没有这个备份。")
    return path


def _kind(name: str) -> str:
    found = _KIND.search(name)
    return found.group(1) if found else "manual"


def list_backups() -> list[dict[str, Any]]:
    """Every archive, newest first. Only names and sizes are read: an archive can hold gigabytes.

    ``OSError`` when the backups folder is not there and cannot be made.
    """
    folder = backup.backups_dir()
    if not folder.is_dir():
        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(folder))
    rows: list[dict[str, Any]] = []
    for path in folder.glob("*.tar.gz"):
        try:
            info = path.lstat()
        except OSError:
            continue
        if path.is_symlink() or not path.is_file() or not _NAME.fullmatch(path.name):
            continue
        rows.append({"name": path.name, "size": info.st_size, "created_at": info.st_mtime, "kind": _kind(path.name)})
    return sorted(rows, key=lambda row: row["created_at"], reverse=True)


@dataclass(eq=False)
class _Making:
    """The backup this Worker has made now."""
    kind: str
    started_at: float
    host: Any = None
    cancelled: bool = False


_making: _Making | None = None
_making_lock = threading.Lock()
#: The last outcome when it could not be written, as on a full disk: the folder it belongs to, and it.
_unwritten: tuple[Path, dict[str, Any]] | None = None

#: In English and Chinese.
_ENDED = {
    "cancelled": ("The backup was cancelled.", "备份已取消。"),
    "interrupted": ("OpenProgram stopped before the backup was finished.", "OpenProgram 在备份完成之前停止了。"),
    "crashed": ("The process that makes the backup ended before it was finished. The log says more.",
                "创建备份的进程在完成之前结束了。日志中有更多信息。"),
}


def create(*, include_credentials: bool = False, label: str | None = None) -> dict[str, Any]:
    """Have an archive made and read back; its row in the list. Blocks for as long as that takes.

    Raises :class:`BackupError`. The outcome stays for :func:`last_backup`.
    """
    global _making
    label = label or ("with-keys" if include_credentials else None)
    now = _Making(kind=label or "manual", started_at=time.time())
    with _making_lock:
        if _making is not None:
            raise BackupError("busy", "Another backup is being made.", "正在创建另一个备份。")
        _making = now
    try:
        before = _read_outcome()
        record: dict[str, Any] = {"kind": now.kind, "started_at": now.started_at}
        _write_outcome({**record, "pid": os.getpid()})
        try:
            made = _have_made(now, {"include_credentials": include_credentials, "label": label})
        except BackupError as exc:
            _write_outcome(before if exc.code == "busy" else {
                **record, "finished_at": time.time(), "ok": False, "code": exc.code, "error": str(exc), "error_zh": exc.zh})
            raise
        _write_outcome({**record, "finished_at": time.time(), "ok": True, "name": made["name"], "size": made["size"]})
        return made
    finally:
        _making = None


def _have_made(now: _Making, args: dict[str, Any]) -> dict[str, Any]:
    from openprogram.operations.utility_host.service import JobFailed, own_process

    try:
        with own_process("backup") as host:
            now.host = host
            if now.cancelled:
                raise BackupError("cancelled", *_ENDED["cancelled"])
            answer = host.call("backup.make", args)
    except JobFailed as failed:
        # The process is gone, so what it was writing belongs to nobody.
        backup.remove_unfinished()
        code = failed.code if failed.code != "stopping" else "cancelled" if now.cancelled else "interrupted"
        if code in _ENDED:
            raise BackupError(code, *_ENDED[code]) from failed
        raise BackupError("failed", str(failed), f"创建备份的进程没有返回结果：{failed.code}") from failed
    if "failed" in answer:
        raise BackupError(**answer["failed"])
    return answer


def make(include_credentials: bool, label: str | None, report: Callable[[dict[str, Any]], object]) -> dict[str, Any]:
    """The Utility host's job ``backup.make``: the row of the archive, or ``{"failed": {"code", "message", "zh"}}``."""
    meter = backup.Meter(report)
    try:
        path = backup.create_backup(include_credentials=include_credentials, label=label, meter=meter)
        try:
            backup._archive_summary(path, meter)
        except (OSError, EOFError, tarfile.TarError) as exc:
            path.unlink(missing_ok=True)
            raise BackupError("unreadable", f"The archive could not be read back: {exc}", f"无法重新读取备份文件：{exc}") from exc
        info = path.stat()
    except Exception as exc:  # noqa: BLE001 - whoever asked is told why
        why = explain(exc)
        _log.warning("no backup was made: %s", why, exc_info=why.code in ("failed", "source"))
        return {"failed": {"code": why.code, "message": str(why), "zh": why.zh}}
    return {"name": path.name, "size": info.st_size, "created_at": info.st_mtime, "kind": _kind(path.name)}


_DENIED = {errno.EACCES, errno.EPERM, errno.EROFS}


def explain(exc: BaseException) -> BackupError:
    """Why no backup was made, for people: ``disk_full``, ``folder_missing``, ``not_writable``, ``source``,
    ``busy`` or ``failed``."""
    if isinstance(exc, BackupError):
        return exc
    if isinstance(exc, backup.RestoreBusyError):
        return BackupError("busy", "Another backup or restore is running.", "正在进行另一个备份或恢复。")
    folder = backup._state_dir() / "backups"
    causes = [exc]
    while causes[-1].__cause__ is not None:
        causes.append(causes[-1].__cause__)
    if is_disk_full(exc):
        return BackupError("disk_full", f"The disk that holds the backups is full: {folder}", f"存放备份的磁盘已满：{folder}")
    if not folder.is_dir():
        return BackupError("folder_missing", f"The backups folder does not exist or cannot be reached: {folder}",
                           f"备份文件夹不存在或无法访问：{folder}")
    for one in causes:
        if isinstance(one, OSError) and isinstance(one.filename, (str, bytes)):
            named = Path(plain_path(os.fsdecode(one.filename)))
            if folder != named and folder not in named.parents:
                return BackupError("source", f"A file could not be read: {named} ({one.strerror or one})",
                                   f"无法读取文件：{named}（{one.strerror or one}）")
    if any(getattr(one, "errno", None) in _DENIED for one in causes):
        return BackupError("not_writable", f"OpenProgram may not write to the backups folder: {folder}",
                           f"OpenProgram 没有写入备份文件夹的权限：{folder}")
    first = causes[-1]
    return BackupError("failed", f"{type(first).__name__}: {first}")


def cancel() -> bool:
    """End the backup that is being made; whether there was one. Its process is gone about a second later."""
    now = _making
    if now is None:
        return False
    now.cancelled = True
    if now.host is not None:
        now.host.begin_stop()
    return True


def running() -> dict[str, Any] | None:
    """The backup this Worker has made now: its ``kind``, ``started_at``, and once they are known
    ``phase`` (``writing`` or ``checking``), ``done`` and ``total`` in bytes."""
    now = _making
    if now is None:
        return None
    said = now.host.progress("backup.make") if now.host is not None else None
    return {"kind": now.kind, "started_at": now.started_at, **(said or {})}


def last_backup() -> dict[str, Any] | None:
    """How the last backup of the App or the schedule ended: ``ok`` with its ``name`` and ``size``, or
    ``code``, ``error`` and ``error_zh``. ``None`` before the first one and during one."""
    found = _read_outcome()
    if found is None or "finished_at" in found:
        return found
    from openprogram.host._platform.processes import process_alive

    pid = found.pop("pid", 0)
    if _making is not None or pid != os.getpid() and process_alive(pid):
        return None
    return {**found, "finished_at": None, "ok": False, "code": "interrupted",
            **dict(zip(("error", "error_zh"), _ENDED["interrupted"]))}


def _read_outcome() -> dict[str, Any] | None:
    path = backup._state_dir() / BACKUP_RESULT_FILE
    if _unwritten is not None and _unwritten[0] == path:
        return dict(_unwritten[1])
    found = read_json_or_none(path)
    return found if isinstance(found, dict) and "kind" in found and "started_at" in found else None


def _write_outcome(outcome: dict[str, Any] | None) -> None:
    global _unwritten
    path = backup._state_dir() / BACKUP_RESULT_FILE
    try:
        if outcome is None:
            path.unlink(missing_ok=True)
        else:
            write_json_atomic(path, outcome, mode=0o600)
        _unwritten = None
    except OSError:
        _log.warning("how the backup ended could not be written", exc_info=True)
        _unwritten = (path, outcome) if outcome is not None else None


def _check_restorable(path: Path) -> None:
    """Refuse a file that is no backup before the worker stops for it. The
    restore itself validates every member again."""
    try:
        with tarfile.open(path, "r:gz") as archive:
            names = archive.getnames()
    except (OSError, EOFError, tarfile.TarError) as exc:
        raise BackupError("unreadable", "This file is not a readable backup.", "无法把这个文件作为备份读取。") from exc
    if backup._MANIFEST_NAME not in names:
        raise BackupError("unreadable", "This file is not an OpenProgram backup.", "这个文件不是 OpenProgram 的备份。")


def adopt_upload(temporary: Path) -> dict[str, Any]:
    """Keep an uploaded archive among the backups."""
    _check_restorable(temporary)
    from openprogram.host._platform.filesystem import replace_file, restrict_to_user

    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = backup.backups_dir() / f"{backup._profile_name()}-uploaded-{stamp}.tar.gz"
    if target.exists():
        raise BackupError("busy", "Another backup was just uploaded. Try again.", "刚刚上传了另一个备份，请重试。")
    replace_file(temporary, target)
    restrict_to_user(target)
    return {"name": target.name, "size": target.stat().st_size, "created_at": target.stat().st_mtime, "kind": "uploaded"}


def request_restore(name: str) -> str:
    """Leave the request the next worker carries out; its id."""
    if _making is not None:
        raise BackupError("busy", "A backup is being made. Restore when it is finished, or cancel it.",
                          "正在创建备份。请在完成后再恢复，或取消它。")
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
    request is taken first, so a restore that ends the process is not
    repeated at the next start; that start says how it ended instead. The
    state before it is archived as the command does, and a restore that
    fails puts back what was there.
    """
    from openprogram.host._platform.filesystem import replace_file

    state = backup._state_dir()
    published = _journal_complete(state)
    _recover_interrupted(state)
    request_file, running_file = state / REQUEST_FILE, state / RUNNING_FILE
    interrupted = _interrupted(state, published) if running_file.exists() else None
    if not request_file.exists():
        return interrupted
    replace_file(request_file, running_file)
    request = read_json_or_none(running_file)
    if (not isinstance(request, dict) or not isinstance(request.get("requested_at"), (int, float))
            or not 0 <= time.time() - request["requested_at"] <= REQUEST_VALID_SECONDS):
        running_file.unlink(missing_ok=True)
        return interrupted
    result: dict[str, Any] = {"id": request.get("id"), "archive": request.get("archive"), "ok": False}

    def note(**facts: Any) -> None:
        request.update(facts)
        try:
            write_json_atomic(running_file, request, mode=0o600)
        except OSError:
            _log.warning("how far the restore is was not written", exc_info=True)

    try:
        archive = archive_path(str(request.get("archive") or ""))
        with backup._restore_state_lock(state):
            safety = backup.create_backup(
                include_credentials=backup._archive_carries_credentials(archive), label="pre-restore", _lock_held=True)
            result["safety"] = safety.name
            note(safety=safety.name)
            backup.restore_archive(archive, state, _lock_held=True, on_published=lambda: note(published=True))
        result["ok"] = True
    except Exception as exc:  # noqa: BLE001 - the worker starts with the state that is there, and the page says why.
        _log.warning("the requested restore failed", exc_info=True)
        result["error"] = f"{type(exc).__name__}: {exc}"
        if zh := chinese_of(exc):
            result["error_zh"] = zh
        # The journal goes once everything it names is back, and none exists before a file is replaced.
        result["previous_state"] = not backup.restore_journal_path(state).exists()
    return _ended(state, result)


def _ended(state: Path, result: dict[str, Any]) -> dict[str, Any]:
    """Keep how a restore ended; it does not run any more."""
    result["finished_at"] = time.time()
    write_json_atomic(state / RESULT_FILE, result, mode=0o600)
    (state / RUNNING_FILE).unlink(missing_ok=True)
    return result


def _journal_complete(state: Path) -> bool:
    """Whether a restore that was cut off had put everything in place, and only its former files were left to remove."""
    journal = read_json_or_none(backup.restore_journal_path(state))
    return isinstance(journal, dict) and journal.get("complete") is True


def _interrupted(state: Path, published: bool) -> dict[str, Any]:
    """How the restore ended whose worker ended during it, after :func:`_recover_interrupted`."""
    request = read_json_or_none(state / RUNNING_FILE)
    request = request if isinstance(request, dict) else {}
    result = {key: request.get(key) for key in ("id", "archive")}
    if request.get("safety"):
        result["safety"] = request["safety"]
    if published or request.get("published"):
        return _ended(state, {**result, "ok": True})    # the worker reads the lists again at its start
    return _ended(state, {
        **result, "ok": False, "code": "interrupted",
        "error": "OpenProgram stopped before the restore was finished.", "error_zh": "OpenProgram 在恢复完成之前停止了。",
        "previous_state": not backup.restore_journal_path(state).exists()})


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
    try:
        automatic = [row for row in list_backups() if row["kind"] == "auto"]
    except OSError:
        automatic = []      # making one fails with the reason, and the page shows it
    if automatic and now - automatic[0]["created_at"] < every:
        return None
    last = last_backup()
    if (last is not None and last["kind"] == "auto" and not last["ok"] and last["code"] != "interrupted"
            and 0 <= now - last["finished_at"] < RETRY_SECONDS):
        return None
    due_since = automatic[0]["created_at"] + every if automatic else _loaded_at
    if now - due_since < WAIT_FOR_IDLE_SECONDS and _is_working():
        return None
    made = create(label="auto")
    for row in [made, *automatic][AUTOMATIC_KEPT:]:
        archive_path(row["name"]).unlink(missing_ok=True)
    return made


def _is_working() -> bool:
    from openprogram.runtime.conversation.run_control import active_turn_count

    return active_turn_count() > 0


def start_automatic(*, first_delay: float = 300.0) -> threading.Thread:
    """Look twice an hour whether an automatic backup is due, and have the Utility host make it."""
    def run() -> None:
        time.sleep(first_delay)
        try:
            backup.remove_unfinished()
        except OSError:
            _log.warning("what an ended backup left was not deleted", exc_info=True)
        while True:
            try:
                made = take_due_backup()
                if made is not None:
                    _log.info("automatic backup made: %s", made["name"])
            except BackupError as exc:
                _log.log(logging.INFO if exc.code in ("busy", "cancelled", "interrupted") else logging.WARNING,
                         "no automatic backup: %s", exc)
            except Exception:  # noqa: BLE001 - the next look tries again
                _log.warning("automatic backup failed", exc_info=True)
            time.sleep(_LOOK_SECONDS)

    thread = threading.Thread(target=run, daemon=True, name="automatic-backup")
    thread.start()
    return thread


__all__ = [
    "BackupError", "adopt_upload", "apply_requested_restore", "archive_path", "cancel", "create", "explain",
    "last_backup", "last_restore", "list_backups", "make", "pending_restore", "request_restore",
    "restart_worker_soon", "running", "start_automatic", "take_due_backup", "withdraw_restore",
]
