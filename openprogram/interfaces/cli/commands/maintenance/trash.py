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

from openprogram.host._platform.language import said, tr

_SCOPE = (
    "Covers rm, rmdir, unlink, find -delete, git clean and Python and Node delete calls "
    "of agent commands, scheduled commands and background jobs, on this computer, in Docker "
    "containers and on SSH hosts (--machine ID). A paired mesh computer lists its own. Not covered: "
    "absolute paths such as /bin/rm, rsync --delete, overwriting a file, remote sandboxes, and "
    "execution.native_delete turned on.",
    "包括 Agent 命令、定时命令和后台作业中的 rm、rmdir、unlink、find -delete、git clean，以及 Python 和 Node 的删除调用；"
    "适用于这台电脑、Docker 容器和 SSH 主机（--machine ID）。已配对的 Mesh 电脑有自己的列表。不包括：/bin/rm 这样的绝对路径、"
    "rsync --delete、覆盖文件、远程沙箱，以及打开 execution.native_delete 时的删除。",
)
_STATUS = {"available": "可恢复", "restored": "已恢复", "missing": "内容已不存在"}
_KINDS = {"file": "文件", "directory": "文件夹", "symlink": "符号链接", "unknown": "未知"}


def _ssh_backend(machine_id: str) -> tuple[Any, str] | tuple[None, str]:
    """``(backend, label)`` for an SSH or WSL machine, or ``(None, message)``."""
    from openprogram.host import machines
    from openprogram.host.backend import backend_for

    machine = machines.get_machine(machine_id)
    if machine is None:
        return None, tr(f"No machine {machine_id!r}.", f"没有机器 {machine_id!r}。")
    if machine.method == "mesh":
        return None, tr(f"{machine.id} is another OpenProgram computer with a trash of its own; run this command there.",
                        f"{machine.id} 是另一台运行 OpenProgram 的电脑，有自己的回收站；请在那台电脑上运行此命令。")
    if machine.method == "remote_sandbox":
        return None, tr(f"{machine.id} is a remote sandbox, which keeps no trash.", f"{machine.id} 是远程沙箱，没有回收站。")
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
        run = tr(f"task {origin.get('task_id')}/{record['turn']}", f"任务 {origin.get('task_id')}/{record['turn']}")
    elif origin.get("kind") == "job":
        run = tr(f"{record['session']}/job {origin.get('job_id')}", f"{record['session']}/作业 {origin.get('job_id')}")
    return f"{record['where']} {run}" if record.get("where") else run


def _cmd_trash_list(machine_id: str | None = None) -> int:
    try:
        records = _records(machine_id)
    except (LookupError, OSError) as exc:
        print(tr(f"Trash not read: {exc}", f"无法读取回收站：{said(exc)}"), file=sys.stderr)
        return 1
    if not records:
        print(tr("No recoverable deletion records.", "没有可以恢复的删除记录。"))
    else:
        print(tr("id  status  kind  from  original_path", "ID  状态  类型  来源  原路径"))
        for entry in records:
            status, kind = entry["status"], entry.get("kind", "unknown")
            print(
                f"{entry['id']}  {tr(status, _STATUS.get(status, status))}  {tr(kind, _KINDS.get(kind, kind))}  "
                f"{_from(entry)}  {entry.get('original_path', '')}"
            )
    print(tr(*_SCOPE))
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
        print(tr(f"Trash entry not found: {entry_id}", f"没有找到删除记录：{entry_id}"), file=sys.stderr)
        print(tr(*_SCOPE), file=sys.stderr)
        return 1
    except FileExistsError as exc:
        print(tr(f"Refusing to overwrite existing path: {exc.filename}", f"该路径已存在，不会覆盖：{exc.filename}"), file=sys.stderr)
        return 1
    except FileNotFoundError:
        print(tr(f"Trash entry is no longer available: {entry_id}", f"该删除记录的内容已不存在：{entry_id}"), file=sys.stderr)
        return 1
    except (LookupError, OSError, RuntimeError, ValueError) as exc:
        print(tr(f"Failed to restore trash entry {entry_id}: {exc}", f"无法恢复 {entry_id}：{said(exc)}"), file=sys.stderr)
        return 1
    print(tr(f"Restored {entry_id} to {destination}", f"已把 {entry_id} 恢复到 {destination}"))
    return 0


def _cmd_trash_clean() -> int:
    from openprogram.host.sandbox import trash_retention
    from openprogram.host.sandbox.recoverable_delete import trash_base

    policy = trash_retention.Policy.from_settings()
    removed = trash_retention.prune(trash_base(), policy)
    print(tr(f"Removed {len(removed)} run(s) from the trash "
             f"(older than {policy.max_age_days:g} days or over {policy.max_bytes // (1024 * 1024)} MB; "
             "0 means no limit).",
             f"已从回收站移除 {len(removed)} 次运行的内容（超过 {policy.max_age_days:g} 天，"
             f"或总量超过 {policy.max_bytes // (1024 * 1024)} MB；0 表示不限）。"))
    return 0


__all__ = ["_cmd_trash_clean", "_cmd_trash_list", "_cmd_trash_restore"]
