"""Independent, read-only observations for realtime voice. No shell or caller-supplied paths."""
from __future__ import annotations

import asyncio
import ctypes
import os
from pathlib import Path
from typing import Any, Callable

from openprogram.host._platform.disk_space import space_of
from openprogram.host._platform.processes import physical_memory

from . import host
from .programs import Program

_CHECKS = ("memory", "disk", "cpu")
_TIMEOUT = 1.5


def tool() -> dict[str, Any]:
    properties = {
        "checks": {"type": "array", "items": {"type": "string", "enum": list(_CHECKS)},
                   "description": "Only the requested checks. Disk is the home volume. CPU is load average on Mac."},
    }
    if host.system() == "darwin":
        properties["apps"] = {"type": "array", "items": {"type": "string"},
                              "description": "Requested Mac app names. Checks launch and window status without opening them."}
    return {
        "type": "function", "name": "computer_status",
        "description": "Get current computer facts immediately, even during another task. Combine requested checks in one call. "
                       "A snapshot cannot establish a memory leak or a frozen app.",
        "parameters": {"type": "object", "properties": properties, "additionalProperties": False},
    }


def _memory() -> dict[str, Any]:
    memory = physical_memory()
    if memory is None:
        raise ValueError("memory unavailable")
    total, available = memory
    result: dict[str, Any] = {"total_gib": round(total / 2**30, 2), "estimated_available_gib": round(available / 2**30, 2)}
    if host.system() == "darwin":
        # A large cache can make free RAM look low even with normal memory pressure.
        level = ctypes.c_int()
        size = ctypes.c_size_t(ctypes.sizeof(level))
        read = getattr(ctypes.CDLL(None), "sysctlbyname", None)
        if read is not None and read(b"kern.memorystatus_vm_pressure_level", ctypes.byref(level), ctypes.byref(size), None, 0) == 0:
            result["pressure"] = {1: "normal", 2: "warning", 4: "critical"}.get(level.value, "unknown")
    return result


def _disk() -> dict[str, Any]:
    space = space_of(Path.home())
    if space is None:
        raise ValueError("home volume unavailable")
    return {"volume": "home", "total_gb": round(space.total / 1e9, 2), "available_gb": round(space.free / 1e9, 2)}


def _cpu() -> dict[str, Any]:
    result: dict[str, Any] = {"logical_cpus": os.cpu_count()}
    if hasattr(os, "getloadavg"):
        result["load_average_1m"] = round(os.getloadavg()[0], 2)
    return result


def window_state(row: dict[str, Any]) -> str:
    """An inactive app can have a window on this desktop. Absence does not identify a different Space."""
    focus = "active" if row.get("active") else "running in background"
    if "current_desktop_window" not in row:
        return focus
    window = "window on current desktop" if row["current_desktop_window"] else "no window confirmed on current desktop"
    return f"{focus}, {window}"


def _app(executor: Any, query: str) -> dict[str, Any]:
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.computer import backend
    from openprogram.programs.tools.computer_use.computer_use.desktop.macos.frameworks import _frameworks, _screen_locked

    if executor.target_app or not executor.programs or _screen_locked():
        raise ValueError("application status unavailable")
    comp = backend()
    # As in resolve_app, apply the same refusal on a miss, including localized app and bundle names.
    comp._refuse(query, query)
    app = comp._running_match(query)
    if app is None:
        match = comp._installed_match(query) or {}
        pid, name, bundle = 0, match.get("display_name") or query, match.get("bundle_id") or query
    else:
        pid, name, bundle = int(app.processIdentifier()), str(app.localizedName() or ""), str(app.bundleIdentifier() or "")
    comp._refuse(bundle, name)
    program = Program(pid, name, f"pid:{pid}" if app is not None else query, (bundle,))
    if executor._is_protected(bundle, pid, name) or not executor.programs.allowed(program):
        raise ValueError("application unavailable or refused")
    if app is None:
        return {"running": False}
    assoc = getattr(comp, "associated_pids", None)
    raw_pids = assoc(app) if callable(assoc) else None
    pids = tuple(raw_pids) if isinstance(raw_pids, (list, tuple, set)) and raw_pids else (pid,)
    counts = comp._window_counts()
    windows = sum(counts.get(p, 0) for p in pids)
    on_desktop = bool(executor._windows_of(pid))
    _, ax, _, _ = _frameworks()
    responded = False
    for target_pid in pids:
        root = ax.AXUIElementCreateApplication(target_pid)
        ax.AXUIElementSetMessagingTimeout(root, 0.3)
        if comp._attr(root, "AXRole"):
            responded = True
            break
    if app.isTerminated() or _screen_locked():
        raise ValueError("application status changed")
    return {"running": True, "pid": pid, "finished_launching": bool(app.isFinishedLaunching()), "windows": windows,
            "hidden": bool(app.isHidden()), "active": bool(app.isActive()), "current_desktop_window": on_desktop,
            "accessibility_reply": "received" if responded else "unknown"}


async def observe(executor: Any, args: dict[str, Any], stopped: Callable[[], bool]) -> dict[str, Any]:
    checks, apps = args.get("checks", []), args.get("apps", [])
    if (set(args) - {"checks", "apps"} or not isinstance(checks, list) or len(checks) > len(_CHECKS)
            or any(check not in _CHECKS for check in checks)
            or not isinstance(apps, list) or apps and host.system() != "darwin"
            or any(not isinstance(app, str) or not 0 < len(app.strip()) <= 100 or "/" in app or app.lower().strip().startswith("pid:")
                   for app in apps)
            or not (checks or apps)):
        return {"ok": False, "error": "specify memory, disk, cpu or named Mac apps"}
    if stopped():
        return {"ok": False, "error": "interrupted"}

    async def one(label: str, read: Callable[..., dict[str, Any]], *params: Any) -> dict[str, Any]:
        try:
            data = await asyncio.wait_for(asyncio.to_thread(read, *params), timeout=_TIMEOUT)
            return {"check": label, "ok": True, **data}
        except TimeoutError:
            return {"check": label, "ok": False, "error": "check timed out"}
        except Exception:
            return {"check": label, "ok": False, "error": "unavailable or refused"}

    readers = {"memory": _memory, "disk": _disk, "cpu": _cpu}
    results = await asyncio.gather(*(one(key, readers[key]) for key in dict.fromkeys(checks)),
                                   *(one(name, _app, executor, name) for name in dict.fromkeys(apps)))
    if stopped():
        return {"ok": False, "error": "interrupted"}
    return {"ok": all(item["ok"] for item in results), "results": results}
