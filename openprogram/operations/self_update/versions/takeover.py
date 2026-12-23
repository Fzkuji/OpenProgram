"""A running worker takes over a version that changes only files it reads from disk.

The pointer is the one statement of which version is in use, so the worker
follows it: when ``current`` names another version whose code is the code this
process has loaded, its files are served from then on and nothing restarts.
Going back works the same way. A version with other code is left to whoever
moved the pointer, who starts the worker on it. A development deploy moves the
link of its runtime (``host/_platform/dev_releases.py``) to the same effect.
"""
from __future__ import annotations

import os

from openprogram.host._platform import runtime_layout as paths
from openprogram.host._platform import served_version
from openprogram.host._platform.dev_releases import Releases

from . import impact, pointer, store

_seen: tuple[int, int] | None = None


def follow() -> str | None:
    """Serve the version ``current`` names, if this process can; returns a version newly taken over."""
    global _seen
    runtime = served_version.running()
    if runtime is None:
        return None
    layout = runtime.layout
    development = isinstance(layout, Releases)
    try:
        info = os.lstat(layout.pointer)  # A development runtime's pointer is a link.
        stamp = (info.st_ino, info.st_mtime_ns)
        if stamp == _seen:
            return None
        named = layout.named() if development else pointer.read(layout).version
    except (OSError, pointer.PointerError):
        return None  # Being replaced, or unreadable: the files served now stay.
    _seen = stamp
    if named is None or named == served_version.serving().version:
        return None
    compare = impact.between_releases if development else impact.between
    if compare(layout, runtime.version, named).restarts_worker:
        return None
    served_version.adopt(named)
    return named


def other_exports() -> list:
    """The packages of versions whose pages may still be open: served before, or just replaced."""
    runtime = served_version.running()
    if runtime is None:
        return []
    if isinstance(runtime.layout, Releases):
        return _other_release_exports(runtime.layout)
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


def _other_release_exports(releases: Releases) -> list:
    """Every earlier development release that is kept, newest first."""
    serving = served_version.serving().version
    return [releases.site_packages(name) / "openprogram" / "interfaces" / "server" / "_frontend"
            for name in reversed(releases.finished()) if name != serving]


__all__ = ["follow", "other_exports"]
