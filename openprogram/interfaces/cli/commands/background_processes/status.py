"""``openprogram status``: is it running, where to open it, and what it does now."""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import terminal

_log = logging.getLogger(__name__)


def cmd_status() -> int:
    """The screen for a person; a pipe keeps the lines scripts read. 1 where nothing runs."""
    from openprogram.interfaces.channels import list_status
    from openprogram.operations import worker
    from openprogram.operations.worker import services

    if terminal.is_tty(sys.stdout):
        return _screen()
    rc = worker.print_status(channel_status=list_status)
    service_rc = 0
    if services.is_supported():
        print()
        service_rc = services.status()
    return rc or service_rc


def _near_home(path) -> str:
    try:
        return "~/" + Path(path).relative_to(Path.home()).as_posix()
    except ValueError:
        return str(path)


def _rows(port: int | None) -> list[tuple[str, str]]:
    from openprogram.host.worker import paths
    from openprogram.interfaces.channels import list_status
    from openprogram.interfaces.cli.commands.conversations.overview import Source
    from openprogram.operations.worker import services

    rows = [(tr("Open", "地址"), f"http://localhost:{port}")] if port else []
    # Without its answer these lines are left out, not guessed.
    source = Source("state", "all", 1)
    source.read()
    if source.live:
        running, attention = source.data["totals"]["running"], source.data["totals"]["attention"]
        now = [tr(f"{running} running", f"{running} 个正在运行")] if running else []
        now += [tr(f"{attention} need{'s' if attention == 1 else ''} you", f"{attention} 个等待你处理")] if attention else []
        rows.append((tr("Now", "当前"), tr(", ", "，").join(now) or tr("nothing is running", "没有正在运行的会话")))
        machines = source.data.get("machines")
        if machines:
            connected = sum(machine["state"] == "connected" for machine in machines)
            rows.append((tr("Computers", "电脑"), tr(f"{connected} of {len(machines)} connected", f"{len(machines)} 台中已连接 {connected} 台")
                         if len(machines) > 1 else tr("only this one", "只有这一台")))
    try:
        active = [row for row in list_status() if row.get("enabled") and row.get("implemented") and row.get("configured")]
        rows.append((tr("Channels", "聊天渠道"), ", ".join(f"{row['platform']}:{row['account_id']}" for row in active) or tr("none", "无")))
    except Exception:  # noqa: BLE001 - one line of the screen
        _log.debug("channel status unavailable", exc_info=True)
    if services.is_supported():
        rows.append((tr("At login", "登录时"), tr("starts by itself", "自动启动") if services.is_installed()
                     else tr("does not start by itself (openprogram worker install)", "不自动启动（openprogram worker install）")))
    from openprogram.interfaces.cli.commands.maintenance.storage import low_disk_line

    low = low_disk_line()
    return [*rows, *([(tr("Disk", "磁盘"), low)] if low else []), (tr("Log", "日志"), _near_home(paths.log_path()))]


def _screen() -> int:
    from openprogram.operations.worker.lifecycle import _worker_start_time, find_running_webui, resolve_worker_port

    port, pid, source = find_running_webui()
    pen = terminal.style(sys.stdout)
    if source == "none":
        from openprogram.host.worker.ports import port_in_use, port_owner_hint

        taken, own_port = "", resolve_worker_port()
        if port_in_use(own_port):
            taken = (tr(f"Port {own_port} is in use by another program or account.", f"端口 {own_port} 已被其他程序或账户占用。")
                     + f"\n{port_owner_hint(own_port) or ''}").strip()
        terminal.say("idle", tr("OpenProgram is not running.", "OpenProgram 未运行。"), detail=taken, hint="openprogram restart")
        return 1
    started = _worker_start_time(pid) if pid is not None else None
    about = [_running_version(port), tr(f"up {_up(time.time() - started)}", f"已运行 {_up(time.time() - started)}") if started is not None else "",
             f"PID {pid}" if pid else ""]
    print(f"{pen.mark('done')} {tr('OpenProgram is running', 'OpenProgram 正在运行')}   {pen.dim(pen.plain(' · '.join(part for part in about if part)))}\n")
    for name, value in _rows(port):
        print(f"  {pen.dim(terminal.fit(name, 12))}{value}")
    return 0


def _running_version(port: int | None) -> str:
    """The version that runs, which an update may have moved past this command's."""
    import json
    import urllib.request

    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/healthz", timeout=2) as answer:
            return str(json.load(answer).get("version") or "")
    except (OSError, ValueError, AttributeError):
        return ""


def _up(seconds: float) -> str:
    """``12m``, ``3h 05m``, ``2d``: the seconds of an uptime tell nothing."""
    if seconds >= 86400:
        return f"{int(seconds // 86400)}d"
    return terminal.clock(seconds) if seconds < 60 or seconds >= 3600 else f"{int(seconds // 60)}m"


__all__ = ["cmd_status"]
