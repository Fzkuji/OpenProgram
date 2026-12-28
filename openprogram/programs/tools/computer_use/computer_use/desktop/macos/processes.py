"""The applications running right now, read without the main run loop.

``NSWorkspace.runningApplications`` changes only while the main run loop
runs, which a worker never does: it keeps the apps of the moment it was
first read and misses every app launched since. Listing the process ids
and looking each one up is fresh and takes about two milliseconds.
"""
from __future__ import annotations

import ctypes
import sys
from typing import Any, Callable

# OpenProgram's own bundle prefix (kept local so this module stays standalone).
_OWN_PREFIX = "ai.openprogram."
_PROC_PIDTBSDINFO = 3
_MIN_ORDINARY_WIDTH = 80.0
_MIN_ORDINARY_HEIGHT = 60.0


def all_pids() -> list[int]:
    """Every process id on the machine; raises OSError where libproc is missing."""
    libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
    count = libproc.proc_listallpids(None, 0)
    buffer = (ctypes.c_int * (max(count, 0) + 256))()
    count = libproc.proc_listallpids(buffer, ctypes.sizeof(buffer))
    if count <= 0:
        raise OSError("proc_listallpids failed")
    return [pid for pid in buffer[:count] if pid > 0]


def parent_pid(pid: int) -> int:
    """Return the parent process ID of ``pid`` on macOS via libproc, or 0 on failure."""
    if sys.platform != "darwin" or not isinstance(pid, int) or pid <= 1:
        return 0
    try:
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        # struct proc_bsdinfo begins with uint32_t flags, status, xstatus, pid, ppid.
        buf = (ctypes.c_uint32 * 34)()
        filled = libproc.proc_pidinfo(int(pid), _PROC_PIDTBSDINFO, 0, buf, ctypes.sizeof(buf))
        if filled >= 20:
            return int(buf[4])
    except (OSError, AttributeError, ValueError):
        return 0
    return 0


def running_applications(appkit) -> list[Any]:
    """Every running application as it is now, as ``NSRunningApplication`` objects."""
    try:
        pids = all_pids()
    except OSError:
        return list(appkit.NSWorkspace.sharedWorkspace().runningApplications() or [])
    lookup = appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_
    return [app for pid in pids if (app := lookup(pid)) is not None]


def _url_path(app: Any, method: str) -> str:
    getter = getattr(app, method, None)
    if not callable(getter):
        return ""
    try:
        url = getter()
        return str(url.path()) if url is not None else ""
    except Exception:
        return ""


def _bundle_container(path: str) -> str:
    """Normalized container path for a ``.app`` or ``.AppBundle`` app root, or ``""``."""
    norm = str(path or "").rstrip("/")
    low = norm.lower()
    if low.endswith(".app") or ".appbundle/" in low or low.endswith(".appbundle"):
        return norm
    return ""


def _path_inside_container(child_path: str, root_container: str) -> bool:
    """Whether ``child_path`` resides strictly beneath ``root_container``."""
    child = str(child_path or "").rstrip("/").lower()
    root = str(root_container or "").rstrip("/").lower()
    if not child or not root:
        return False
    return child.startswith(root + "/")


def _is_descendant(
    pid: int,
    root_pid: int,
    *,
    ppid_fn: Callable[[int], int] = parent_pid,
    max_depth: int = 8,
) -> bool:
    """Whether ``pid`` descends from ``root_pid`` within ``max_depth`` parent hops."""
    if pid <= 1 or root_pid <= 0 or pid == root_pid:
        return False
    seen: set[int] = {pid}
    current = pid
    for _ in range(max_depth):
        parent = int(ppid_fn(current) or 0)
        if parent == root_pid:
            return True
        if parent <= 1 or parent in seen:
            return False
        seen.add(parent)
        current = parent
    return False


def _is_associated_helper(
    root_pid: int,
    root_bundle: str,
    root_container: str,
    other: Any,
    *,
    ppid_fn: Callable[[int], int] = parent_pid,
) -> bool:
    """Whether ``other`` is a helper/child process hosting windows for ``root_pid``."""
    try:
        if other.isTerminated():
            return False
        other_pid = int(other.processIdentifier())
    except Exception:
        return False
    if other_pid <= 0 or other_pid == root_pid:
        return False
    other_bundle = str(other.bundleIdentifier() or "").strip().lower()
    if other_bundle.startswith(_OWN_PREFIX) and not root_bundle.startswith(_OWN_PREFIX):
        return False
    other_bundle_path = _url_path(other, "bundleURL")
    other_exe_path = _url_path(other, "executableURL")
    same_container = bool(
        root_container
        and (
            _path_inside_container(other_bundle_path, root_container)
            or _path_inside_container(other_exe_path, root_container)
        )
    )
    if same_container:
        return True
    if root_bundle and other_bundle.startswith(root_bundle + "."):
        try:
            policy = int(other.activationPolicy())
        except Exception:
            policy = 1
        # Regular policy (0) is reserved for standalone apps unless it is a direct descendant.
        if policy != 0 or _is_descendant(other_pid, root_pid, ppid_fn=ppid_fn):
            return True
    return False


def associated_pids(
    root_app: Any,
    running_apps: list[Any] | None = None,
    *,
    ppid_fn: Callable[[int], int] = parent_pid,
) -> tuple[int, ...]:
    """Return ``(root_pid, *helper_pids)`` for an app and its window-owning helper processes.

    Matches processes whose executable/bundle lives strictly inside the root
    app's ``.app`` or ``.AppBundle`` container, or whose bundle ID starts with
    ``f"{root_bundle}."`` and is a non-regular helper or descendant process.
    Unrelated apps (e.g. a Finder window sharing the app's title) and
    unrelated child processes (e.g. apps spawned from Terminal) never match.
    """
    if root_app is None:
        return ()
    try:
        root_pid = int(root_app.processIdentifier())
    except Exception:
        return ()
    if root_pid <= 0:
        return ()
    bid_fn = getattr(root_app, "bundleIdentifier", None)
    root_bundle = str(bid_fn() or "").strip().lower() if callable(bid_fn) else ""
    root_container = _bundle_container(_url_path(root_app, "bundleURL"))
    if running_apps is None:
        try:
            from . import frameworks

            running_apps = running_applications(frameworks._appkit())
        except Exception:
            return (root_pid,)
    helpers = sorted(
        {
            int(other.processIdentifier())
            for other in running_apps
            if _is_associated_helper(root_pid, root_bundle, root_container, other, ppid_fn=ppid_fn)
        }
    )
    return (root_pid, *helpers)


def associated_pids_for_pid(
    pid: int,
    *,
    ppid_fn: Callable[[int], int] = parent_pid,
) -> tuple[int, ...]:
    """Return ``(pid, *helper_pids)`` when ``pid`` is a running macOS app, else ``(pid,)``."""
    if not isinstance(pid, int) or pid <= 0:
        return ()
    if sys.platform != "darwin":
        return (pid,)
    try:
        from . import frameworks

        appkit = frameworks._appkit()
        apps = running_applications(appkit)
        root_app = next((a for a in apps if int(a.processIdentifier()) == pid and not a.isTerminated()), None)
        if root_app is None:
            return (pid,)
        return associated_pids(root_app, apps, ppid_fn=ppid_fn)
    except Exception:
        return (pid,)


def is_real_window_row(
    row: dict[str, Any],
    *,
    min_width: float = _MIN_ORDINARY_WIDTH,
    min_height: float = _MIN_ORDINARY_HEIGHT,
) -> bool:
    """Whether a ``CGWindowListCopyWindowInfo`` row is a visible layer-0 window of meaningful size."""
    if int(row.get("kCGWindowLayer", 0) or 0) != 0:
        return False
    if float(row.get("kCGWindowAlpha", 1) or 0) <= 0:
        return False
    if "kCGWindowBounds" not in row:
        return True
    bounds = row.get("kCGWindowBounds") or {}
    return float(bounds.get("Width", 0) or 0) >= min_width and float(bounds.get("Height", 0) or 0) >= min_height


__all__ = [
    "all_pids",
    "associated_pids",
    "associated_pids_for_pid",
    "is_real_window_row",
    "parent_pid",
    "running_applications",
]
