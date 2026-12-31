"""A running worker takes over a version that changes only files it reads from disk.

The pointer is the one statement of which version is in use, so the worker
follows it: when ``current`` names another version whose code is the code this
process has loaded, its files are served from then on and nothing restarts.
Going back works the same way. A version with other code is left to whoever
moved the pointer, who starts the worker on it.
"""
from __future__ import annotations

import os

from openprogram.host._platform import runtime_layout as paths
from openprogram.host._platform import served_version

from . import impact, pointer, store

_seen: tuple[int, int] | None = None


def follow() -> str | None:
    """Serve the version ``current`` names, if this process can; returns a version newly taken over."""
    global _seen
    runtime = served_version.running()
    if runtime is None:
        return None
    layout = runtime.layout
    try:
        info = os.lstat(layout.pointer)
        stamp = (info.st_ino, info.st_mtime_ns)
        if stamp == _seen:
            return None
        named = pointer.read(layout).version
    except (OSError, pointer.PointerError):
        return None  # Being replaced, or unreadable: the files served now stay.
    _seen = stamp
    if named is None or named == served_version.serving().version:
        return None
    if impact.between(layout, runtime.version, named).restarts_worker:
        return None
    served_version.adopt(named)
    return named


def other_exports() -> list:
    """The packages of versions whose pages may still be open: served before, or just replaced."""
    runtime = served_version.running()
    if runtime is None:
        return []
    names = list(served_version.earlier())
    try:
        present = pointer.read(runtime.layout)
        names += [present.last_good, present.previous_good]
    except (OSError, pointer.PointerError):
        pass
    serving = served_version.serving().version
    found = []
    for name in dict.fromkeys(name for name in names if name and name != serving):
        try:
            base = str(store.read_manifest(runtime.layout, name)["base"])
        except (OSError, ValueError, KeyError, store.SealError):
            continue
        found.append(paths.frontend_bundle(paths.site_packages(runtime.layout.version(name), base)))
    return found


__all__ = ["follow", "other_exports"]
