"""Which sealed version this process serves files from.

A worker runs the Python code of the version it was started from. The Web
export, the documentation and the terminal UI are only read from disk, so a
newer version that changes nothing else is taken over while the worker keeps
running: ``adopt`` points every reader here at that version's files. The code
stays the one loaded, which is the same in both.

``serving.json`` under the version store says which versions a running worker
still needs, so cleaning up never removes them. The releases of the
development runtime (``dev_releases``) are served and recorded the same way.
"""
from __future__ import annotations

import importlib.metadata
import json
import os
from pathlib import Path
import threading

from . import dev_releases, runtime_layout
from .filesystem import write_json_atomic
from .runtime_layout import CurrentRuntime, Layout

RECORD = "serving.json"
PACKAGE = Path(__file__).resolve().parents[2]

_lock = threading.Lock()
_adopted: list[str] = []


def running() -> CurrentRuntime | None:
    """The version whose code this process loads: a sealed version or a development release."""
    return runtime_layout.current_runtime() or dev_releases.running()


def serving() -> CurrentRuntime | None:
    """The version whose files this process serves; ``None`` in a checkout or an App's own runtime."""
    runtime = running()
    if runtime is None or not _adopted:
        return runtime
    return CurrentRuntime(runtime.layout, _adopted[-1])


def package_dir(version: str | None = None) -> Path:
    """The ``openprogram`` package of ``version``, by default of the one being served.

    Every version a process can serve has its base, so the package lies at the
    same place in each.
    """
    if version is None:
        version = _adopted[-1] if _adopted else None
    if version is None:
        return PACKAGE
    runtime = running()
    if runtime is None:
        return PACKAGE
    own = Path(os.path.realpath(runtime.layout.version(runtime.version)))
    return runtime.layout.version(version) / PACKAGE.relative_to(own)


def earlier() -> tuple[str, ...]:
    """Versions this process served before the present one, newest first."""
    runtime = running()
    if runtime is None or not _adopted:
        return ()
    return tuple(dict.fromkeys(reversed([runtime.version, *_adopted[:-1]])))


def release() -> str:
    """The release number of what is being served; ``unknown`` when the package is not installed."""
    try:
        if not _adopted:
            return importlib.metadata.version("openprogram")
        site = str(package_dir().parent)
        return next(iter(importlib.metadata.distributions(name="openprogram", path=[site]))).version
    except (importlib.metadata.PackageNotFoundError, StopIteration):
        return "unknown"


def adopt(version: str) -> None:
    """Serve ``version``'s files from now on. The caller has checked that its code is the code loaded here."""
    runtime = running()
    if runtime is None:
        raise RuntimeError("this process runs from no version that another can replace")
    with _lock:
        if serving().version == version:
            return
        _adopted.append(runtime_layout.require_id(version, "version id"))
        note_running()


def note_running() -> None:
    """Say on disk which versions this worker reads from."""
    runtime = running()
    if runtime is not None:
        write_json_atomic(runtime.layout.root / RECORD, {
            "pid": os.getpid(), "loaded": runtime.version, "serving": serving().version,
        })


def needed_by_worker(layout: Layout) -> frozenset[str]:
    """The versions a worker that is running still reads from."""
    from .processes import process_alive

    try:
        record = json.loads((layout.root / RECORD).read_text(encoding="utf-8"))
        pid, named = record["pid"], {record["loaded"], record["serving"]}
    except (OSError, ValueError, KeyError, TypeError):
        return frozenset()
    if type(pid) is not int or not process_alive(pid):
        return frozenset()
    return frozenset(name for name in named if runtime_layout.valid_id(name))


__all__ = ["adopt", "earlier", "needed_by_worker", "note_running", "package_dir", "release", "running", "serving"]
