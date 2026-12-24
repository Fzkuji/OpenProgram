"""The workbenches (JSON Canvas ``.canvas`` files) in a project folder.

History lists them per project. The walk skips the folders file search
skips (dependencies, build output, VCS data) and hidden folders, never
follows a link, and stops after a bounded number of entries or seconds;
``truncated`` says it stopped early. Each found file carries a small layout
of its cards (kind, rectangle, colour) so a list can draw a thumbnail
without opening it.
"""
from __future__ import annotations

import json
import os
import time
from collections import deque
from typing import Any

from openprogram.host._platform.filesystem import filesystem_path

MAX_ENTRIES = 200_000
MAX_SECONDS = 4.0
MAX_RESULTS = 500
_PARSE_LIMIT = 2 * 1024 * 1024
_PREVIEW_NODES = 40


# Folders a workbench walk never enters: built output, dependencies and caches.
# The same set the project file search skips.
_IGNORED_DIRS = frozenset({
    "node_modules", ".git", "dist", ".next", "__pycache__",
    ".venv", "venv", ".cache", "target", "build",
})


def summary(path: str) -> dict[str, Any]:
    """Counts and a thumbnail layout of one canvas file; empty when it is
    too big or not a canvas object."""
    out: dict[str, Any] = {"cards": 0, "kinds": {}, "layout": []}
    try:
        if os.path.getsize(path) > _PARSE_LIMIT:
            return out
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError, UnicodeDecodeError):
        return out
    nodes = doc.get("nodes") if isinstance(doc, dict) else None
    if not isinstance(nodes, list):
        return out
    kinds: dict[str, int] = {}
    layout = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        kind = node.get("type") if isinstance(node.get("type"), str) else "other"
        kinds[kind] = kinds.get(kind, 0) + 1
        try:
            rect = [float(node[key]) for key in ("x", "y", "width", "height")]
        except (KeyError, TypeError, ValueError):
            continue
        if len(layout) < _PREVIEW_NODES:
            color = node.get("color") if isinstance(node.get("color"), str) else None
            layout.append({"type": kind, "x": rect[0], "y": rect[1], "w": rect[2], "h": rect[3], "color": color})
    out["cards"] = sum(count for kind, count in kinds.items() if kind != "group")
    out["kinds"] = kinds
    out["layout"] = layout
    return out


def find_workbenches(root: str, *, max_entries: int = MAX_ENTRIES, max_seconds: float = MAX_SECONDS) -> dict[str, Any]:
    root = os.path.realpath(root)
    ignored = _IGNORED_DIRS
    deadline = time.monotonic() + max_seconds
    seen = 0
    truncated = False
    found: list[dict[str, Any]] = []
    # Breadth first: a workbench near the top of the project is found even
    # when a deep tree runs the walk out of time.
    pending = deque([""])
    while pending:
        relative = pending.popleft()
        try:
            with os.scandir(filesystem_path(os.path.join(root, relative) if relative else root)) as entries:
                children = list(entries)
        except OSError:
            continue
        for entry in children:
            seen += 1
            if seen > max_entries or time.monotonic() > deadline:
                truncated = True
                pending.clear()
                break
            try:
                if entry.is_symlink() or entry.is_junction():
                    continue
                rel = f"{relative}/{entry.name}" if relative else entry.name
                if entry.is_dir(follow_symlinks=False):
                    if entry.name not in ignored and not entry.name.startswith("."):
                        pending.append(rel)
                    continue
                if not entry.name.lower().endswith(".canvas") or not entry.is_file(follow_symlinks=False):
                    continue
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            found.append({"path": rel, "name": entry.name[: -len(".canvas")], "size": stat.st_size,
                          "mtime": stat.st_mtime, **summary(entry.path)})
            if len(found) >= MAX_RESULTS:
                truncated = True
                pending.clear()
                break
    found.sort(key=lambda item: -item["mtime"])
    return {"items": found, "truncated": truncated}
