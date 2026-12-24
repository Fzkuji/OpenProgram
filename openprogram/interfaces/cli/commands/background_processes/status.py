"""``openprogram status``: is it running, where to open it, and what it does now."""
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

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

    rows = [("Open", f"http://localhost:{port}")] if port else []
    # Without its answer these lines are left out, not guessed.
    source = Source("state", "all", 1)
    source.read()
    if source.live:
        running, attention = source.data["totals"]["running"], source.data["totals"]["attention"]
        now = [f"{running} running"] if running else []
        now += [f"{attention} need{'s' if attention == 1 else ''} you"] if attention else []
        rows.append(("Now", ", ".join(now) or "nothing is running"))
        machines = source.data.get("machines")
        if machines:
            connected = sum(machine["state"] == "connected" for machine in machines)
            rows.append(("Computers", f"{connected} of {len(machines)} connected" if len(machines) > 1 else "only this one"))
    try:
        active = [row for row in list_status() if row.get("enabled") and row.get("implemented") and row.get("configured")]
        rows.append(("Channels", ", ".join(f"{row['platform']}:{row['account_id']}" for row in active) or "none"))
    except Exception:  # noqa: BLE001 - one line of the screen
        _log.debug("channel status unavailable", exc_info=True)
    if services.is_supported():
        rows.append(("At login", "starts by itself" if services.is_installed()
                     else "does not start by itself (openprogram worker install)"))
    from openprogram.interfaces.cli.commands.maintenance.storage import low_disk_line

    low = low_disk_line()
    return [*rows, *([("Disk", low)] if low else []), ("Log", _near_home(paths.log_path()))]


def _screen() -> int:
    from openprogram.operations.worker.lifecycle import _worker_start_time, find_running_webui, resolve_worker_port

    port, pid, source = find_running_webui()
    pen = terminal.style(sys.stdout)
    if source == "none":
        from openprogram.host.worker.ports import port_in_use, port_owner_hint

        taken, own_port = "", resolve_worker_port()
        if port_in_use(own_port):
            taken = f"Port {own_port} is in use by another program or account.\n{port_owner_hint(own_port) or ''}".strip()
        terminal.say("idle", "OpenProgram is not running.", detail=taken, hint="openprogram restart")
        return 1
    started = _worker_start_time(pid) if pid is not None else None
    about = [_running_version(port), f"up {_up(time.time() - started)}" if started is not None else "",
             f"PID {pid}" if pid else ""]
    print(f"{pen.mark('done')} OpenProgram is running   {pen.dim(pen.plain(' · '.join(part for part in about if part)))}\n")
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
