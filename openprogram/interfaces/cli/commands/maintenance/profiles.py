"""``openprogram profiles`` — list and inspect local OpenProgram profile instances.

Scans ``~/.openprogram`` (profile ``default``) and ``~/.openprogram-<name>``
directories in read-only mode, checks live worker lock ownership, resolves
configured or recorded ports, and reports active status.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform import locking
from openprogram.host._platform.language import tr
from openprogram.host._platform.processes import process_alive
from openprogram.host.worker.lock import held_in_this_process
from openprogram.host.worker.ports import FIRST_WEB_PORT
from openprogram.interfaces.cli import terminal
from openprogram.state.paths import get_active_profile


def _read_int(path: Path) -> Optional[int]:
    try:
        value = int(path.read_text(encoding="utf-8").strip())
        return value if value > 0 else None
    except (OSError, ValueError):
        return None


def _probe_worker_lock(state_dir: Path) -> tuple[Optional[int], bool]:
    """Check whether *state_dir* has a live worker holding ``worker.lock``."""
    lock_file = state_dir / "worker.lock"
    if not lock_file.is_file():
        return None, False
    pid = _read_int(lock_file)
    if pid is None or not process_alive(pid):
        return None, False
    if held_in_this_process(lock_file):
        return pid, True
    try:
        fh = open(lock_file, "r+b")
    except OSError:
        try:
            fh = open(lock_file, "rb")
        except OSError:
            return None, False
    try:
        locking.flock(fh.fileno(), locking.LOCK_EX | locking.LOCK_NB)
    except BlockingIOError:
        return pid, True
    except OSError:
        return None, False
    try:
        locking.flock(fh.fileno(), locking.LOCK_UN)
    except OSError:
        pass
    finally:
        fh.close()
    return None, False


def _config_web_port(state_dir: Path) -> Optional[int]:
    cfg_path = state_dir / "config.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_bytes())
        ui = data.get("ui") if isinstance(data, dict) else None
        raw = ui.get("web_port") if isinstance(ui, dict) else None
        if raw is None:
            return None
        port = int(raw)
        return port if 1024 <= port <= 65535 else None
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return None


def _resolve_profile_port(state_dir: Path, name: str, *, running: bool) -> Optional[int]:
    if running:
        worker_port = _read_int(state_dir / "worker.port")
        if worker_port is not None and 1024 <= worker_port <= 65535:
            return worker_port
    configured = _config_web_port(state_dir)
    if configured is not None:
        return configured
    recorded = _read_int(state_dir / "web-port")
    if recorded is not None and 1024 <= recorded <= 65535:
        return recorded
    return FIRST_WEB_PORT if name == "default" else None


def discover_profiles(home: Path | None = None) -> list[dict[str, Any]]:
    """Return sorted profile instance records found under *home* (default ``Path.home()``)."""
    root = Path(home) if home is not None else Path.home()
    if not root.is_dir():
        return []
    active_name = get_active_profile() or "default"
    records: list[dict[str, Any]] = []
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    for entry in entries:
        if not entry.is_dir():
            continue
        dirname = entry.name
        if dirname == ".openprogram":
            name = "default"
        elif dirname.startswith(".openprogram-") and len(dirname) > len(".openprogram-"):
            name = dirname[len(".openprogram-"):]
        else:
            continue
        pid, running = _probe_worker_lock(entry)
        port = _resolve_profile_port(entry, name, running=running)
        records.append({
            "name": name,
            "active": name == active_name,
            "status": "running" if running else "stopped",
            "pid": pid if running else None,
            "port": port,
            "state_dir": str(entry),
        })
    records.sort(key=lambda r: (0 if r["name"] == "default" else 1, r["name"]))
    return records


def _print_table(rows: list[dict[str, Any]]) -> None:
    if not rows:
        print(tr("No OpenProgram profiles found.", "没有找到 OpenProgram 配置档。"))
        return
    headers = (tr("PROFILE", "配置档"), tr("ACTIVE", "当前"), tr("STATUS", "状态"), "PID", tr("PORT", "端口"),
               tr("STATE DIR", "状态目录"))
    formatted = [
        (
            r["name"],
            "*" if r["active"] else "",
            tr("running", "运行中") if r["status"] == "running" else tr("stopped", "已停止"),
            str(r["pid"]) if r["pid"] is not None else "-",
            str(r["port"]) if r["port"] is not None else "-",
            r["state_dir"],
        )
        for r in rows
    ]
    widths = [
        max(terminal.cells(line[i]) for line in (headers, *formatted))
        for i in range(len(headers))
    ]
    for line in (headers, *formatted):
        print("  ".join(terminal.fit(text, width) for text, width in zip(line, widths)).rstrip())


def cmd_profiles(args, *, home: Path | None = None) -> int:
    """Handle ``openprogram profiles [list | status [NAME]] [--json]``."""
    verb = getattr(args, "profiles_verb", None) or "list"
    as_json = bool(getattr(args, "json", False))
    rows = discover_profiles(home=home)

    if verb == "status":
        target = getattr(args, "name", None)
        if target:
            matched = next((r for r in rows if r["name"] == target), None)
            if matched is None:
                print(tr(f"Profile {target!r} not found.", f"没有配置档 {target!r}。"), file=sys.stderr)
                return 1
            if as_json:
                print(json.dumps(matched, indent=2, ensure_ascii=False))
            else:
                _print_table([matched])
            return 0

    if as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
    else:
        _print_table(rows)
    return 0


__all__ = ["cmd_profiles", "discover_profiles"]
