"""``openprogram backup`` — create, list, restore and prune state snapshots.

The snapshot engine (scope, archive format, staged restore and its journal)
is :mod:`openprogram.operations.backup`; this module is the terminal command
that calls it and prints the result.
"""
from __future__ import annotations

import logging
import sqlite3
import tarfile
import sys
import time
from pathlib import Path

from openprogram.host._platform.language import read, said, tr
from openprogram.interfaces.cli import terminal
from openprogram.operations.backup import (
    RestoreBusyError,
    RestoreRollbackCompletedError,
    UnrecoverableRestoreJournalError,
    _archive_carries_credentials,
    _archive_summary,
    _restore_state_lock,
    _state_dir,
    backups_dir,
    create_backup,
    restore_archive,
)

_log = logging.getLogger(__name__)


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def _running_processes() -> list[str]:
    """Names of live OpenProgram processes that would fight a restore."""
    live: list[str] = []
    try:
        from openprogram.operations.worker.lifecycle import current_worker_pid, find_running_webui

        pid = current_worker_pid()
        if pid is not None:
            live.append(tr(f"worker (PID {pid})", f"Worker（PID {pid}）"))
        else:
            port, _wpid, source = find_running_webui()
            if source == "unmanaged" and port:
                live.append(tr(f"web server (port {port})", f"Web 服务器（端口 {port}）"))
    except Exception:  # pragma: no cover - worker module optional at runtime
        # The liveness check only adds a warning; backup proceeds without it.
        _log.debug("live process check failed", exc_info=True)
    return live


def _cmd_backup_create(include_credentials: bool = False) -> int:
    try:
        path = create_backup(include_credentials=include_credentials)
    except RestoreBusyError:
        print(tr("[error] another backup or restore is already in progress", "[错误] 另一个备份或恢复正在进行"), file=sys.stderr)
        return 1
    except (OSError, sqlite3.Error) as exc:
        from openprogram.operations.backup_requests import explain

        reason = said(explain(exc))
        print(tr(f"[error] backup failed: {reason}", f"[错误] 备份失败：{reason}"), file=sys.stderr)
        return 1

    # Verify readability before reporting success.
    try:
        count, tops = _archive_summary(path)
    except (OSError, tarfile.TarError) as exc:
        print(
            tr(f"[error] archive written but unreadable, removing: {exc}", f"[错误] 备份文件已写入但无法读取，正在移除：{exc}"),
            file=sys.stderr,
        )
        path.unlink(missing_ok=True)
        return 1

    size = path.stat().st_size
    print(tr(f"Backup: {path}", f"备份：{path}"))
    print(tr(f"  size:    {_human(size)}", f"  大小：{_human(size)}"))
    print(tr(f"  entries: {count} files across {len(tops)} top-level items", f"  条目：{len(tops)} 个顶层项目，共 {count} 个文件"))
    print(tr(f"  content: {', '.join(tops)}", f"  内容：{'、'.join(tops)}"))
    if include_credentials:
        print(tr(
            "  WARNING: credential opt-in allows plaintext credentials from "
            "config, AuthStore, account .env, Channels, and MCP storage.",
            "  警告：你选择了包含凭据，备份中可能有来自配置、AuthStore、账号 .env、聊天渠道和 MCP 存储的明文凭据。",
        ))
        print(tr("  Web runtime tokens and pending pairing codes are never included.",
                 "  Web 运行时令牌和待处理的配对码始终不包含在内。"))
    else:
        print(tr("  credentials excluded (use --include-credentials to include them)",
                 "  不包含凭据（加 --include-credentials 可以包含）"))
    return 0


def _list_backups() -> list[Path]:
    try:
        files = sorted(
            backups_dir().glob("*.tar.gz"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )
    except OSError:
        return []
    return files


def _print_last_failure() -> None:
    """Why the last backup of the App or the schedule was not made, when nobody cancelled it."""
    from openprogram.operations.backup_requests import last_backup

    last = last_backup()
    if last is None or last["ok"] or last["code"] == "cancelled":
        return
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(last["finished_at"] or last["started_at"]))
    whose = tr("automatic backup", "自动备份") if last["kind"] == "auto" else tr("backup in the App", "在 App 中的备份")
    print(tr(f"The last {whose} ({when}) was not made: ", f"上次{whose}（{when}）未完成：") + read(last, "error"))


def _cmd_backup_list() -> int:
    _print_last_failure()
    files = _list_backups()
    if not files:
        print(tr(f"No backups in {backups_dir()}", f"{backups_dir()} 中没有备份"))
        return 0
    print(tr(f"Backups in {backups_dir()}:", f"{backups_dir()} 中的备份："))
    for path in files:
        stat = path.stat()
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(stat.st_mtime))
        try:
            _count, tops = _archive_summary(path)
            summary = ", ".join(tops[:6]) + (" ..." if len(tops) > 6 else "")
        except (OSError, tarfile.TarError):
            summary = tr("(unreadable)", "无法读取")
        print(f"  {path.name}")
        print(f"    {when}  {_human(stat.st_size)}  [{summary}]")
    return 0


def _resolve(name: str) -> Path | None:
    """Accept a bare filename, or an absolute/relative path."""
    candidate = backups_dir() / name
    if candidate.is_file():
        return candidate
    direct = Path(name).expanduser()
    return direct if direct.is_file() else None


def _cmd_backup_restore(
    name: str,
    dry_run: bool = False,
    yes: bool = False,
) -> int:
    path = _resolve(name)
    if path is None:
        print(tr(f"[error] no such backup: {name}", f"[错误] 没有这个备份：{name}"), file=sys.stderr)
        print(tr("Run `openprogram backup list` to see available archives.", "运行 `openprogram backup list` 查看可用的备份。"),
              file=sys.stderr)
        return 1

    try:
        _count, tops = _archive_summary(path)
    except (OSError, tarfile.TarError) as exc:
        print(tr(f"[error] cannot read archive {path}: {exc}", f"[错误] 无法读取备份文件 {path}：{exc}"), file=sys.stderr)
        return 1

    state = _state_dir()
    if dry_run:
        print(tr(f"Dry run — restoring {path.name} would overwrite, under {state}:",
                 f"试运行：恢复 {path.name} 会在 {state} 中写入以下内容："))
        for top in tops:
            marker = tr("overwrite", "覆盖") if (state / top).exists() else tr("create", "新建")
            print(f"  {terminal.fit(marker, 9, right=True)}  {top}")
        return 0

    running = _running_processes()
    if running:
        print(
            tr("[error] refusing to restore while OpenProgram is running: ", "[错误] OpenProgram 正在运行，不能恢复：")
            + tr(", ", "、").join(running),
            file=sys.stderr,
        )
        print(tr("Stop it first with `openprogram stop`, then retry.", "请先运行 `openprogram stop` 停止它，然后重试。"), file=sys.stderr)
        return 1

    if not yes:
        print(tr(f"About to restore {path.name} into {state}.", f"即将把 {path.name} 恢复到 {state}。"))
        print(tr("This overwrites: ", "会覆盖：") + tr(", ", "、").join(tops))
        try:
            answer = input(tr("Continue? [y/N] ", "继续？[y/N] ")).strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print(tr("Aborted.", "已取消。"))
            return 1

    # Safety net: snapshot current state before overwriting it, so a
    # mistaken restore is itself undoable.
    # A credential-bearing archive is about to overwrite live credentials,
    # so the same explicit authorization that produced it lets the safety
    # snapshot keep them too — otherwise the undo would silently drop the
    # very secrets the restore replaced.
    snapshot_credentials = _archive_carries_credentials(path)
    try:
        with _restore_state_lock(state):
            try:
                safety = create_backup(
                    include_credentials=snapshot_credentials,
                    label="pre-restore",
                    _lock_held=True,
                )
                print(tr(f"Saved current state to {safety.name} before restoring.", f"恢复之前已把当前状态保存到 {safety.name}。"))
                if snapshot_credentials:
                    print(tr(
                        "That snapshot contains plaintext credentials, because the "
                        "archive you are restoring does.",
                        "该备份包含明文凭据，因为你要恢复的备份文件也包含。",
                    ))
            except OSError as exc:
                print(
                    tr(f"[error] could not back up current state, aborting: {exc}", f"[错误] 无法备份当前状态，已取消恢复：{exc}"),
                    file=sys.stderr,
                )
                return 1

            try:
                restore_archive(path, state, _lock_held=True)
            except UnrecoverableRestoreJournalError:
                print(
                    tr("[error] restore blocked by an unrecoverable restore journal", "[错误] 恢复日志已无法修复，不能恢复"),
                    file=sys.stderr,
                )
                print(tr("The previous state could not be verified as restored.", "无法确认之前的状态已还原。"), file=sys.stderr)
                print(tr(f"A snapshot is preserved in {safety}", f"之前的状态保留在备份 {safety} 中"), file=sys.stderr)
                return 1
            except RestoreRollbackCompletedError as exc:
                print(tr(f"[error] restore failed: {exc}", f"[错误] 恢复失败：{said(exc)}"), file=sys.stderr)
                print(tr("Your previous state was restored in place.", "已还原你之前的状态。"), file=sys.stderr)
                print(tr(f"A snapshot is also preserved in {safety}", f"备份 {safety} 中也保留了一份"), file=sys.stderr)
                return 1
            except (OSError, tarfile.TarError) as exc:
                print(tr(f"[error] restore failed: {exc}", f"[错误] 恢复失败：{said(exc)}"), file=sys.stderr)
                print(tr("The previous state could not be verified as restored.", "无法确认之前的状态已还原。"), file=sys.stderr)
                print(tr(f"A snapshot is also preserved in {safety}", f"备份 {safety} 中也保留了一份"), file=sys.stderr)
                return 1
    except RestoreBusyError:
        print(tr("[error] another backup or restore is already in progress", "[错误] 另一个备份或恢复正在进行"), file=sys.stderr)
        print(tr("No restore changes were made by this command.", "这条命令没有恢复任何内容。"), file=sys.stderr)
        return 1

    print(tr(f"Restored {path.name} into {state}", f"已把 {path.name} 恢复到 {state}"))
    print(tr(f"Restored items: {', '.join(tops)}", f"已恢复的内容：{'、'.join(tops)}"))
    return 0


def _cmd_backup_prune(keep: int) -> int:
    if keep < 1:
        print(tr("[error] --keep must be at least 1", "[错误] --keep 必须大于等于 1"), file=sys.stderr)
        return 1
    files = _list_backups()
    doomed = files[keep:]
    if not doomed:
        print(tr(f"Nothing to prune — {len(files)} backup(s), keeping {keep}.",
                 f"没有需要删除的备份：共 {len(files)} 份，保留 {keep} 份。"))
        return 0
    freed = 0
    for path in doomed:
        try:
            freed += path.stat().st_size
            path.unlink()
            print(tr(f"Removed {path.name}", f"已删除 {path.name}"))
        except OSError as exc:
            print(tr(f"[warn] could not remove {path.name}: {exc}", f"[警告] 无法删除 {path.name}：{exc}"), file=sys.stderr)
    print(tr(
        f"Pruned {len(doomed)} backup(s), freed {_human(freed)}. "
        f"{min(keep, len(files))} kept.",
        f"已删除 {len(doomed)} 份备份，释放 {_human(freed)}。保留 {min(keep, len(files))} 份。",
    ))
    return 0


__all__ = [
    "_cmd_backup_create",
    "_cmd_backup_list",
    "_cmd_backup_restore",
    "_cmd_backup_prune",
]
