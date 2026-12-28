"""The workbenches (JSON Canvas ``.canvas`` files) in a project folder.

History lists them per project. The walk skips the folders file search
skips (dependencies, build output, VCS data) and hidden folders, never
follows a link, and stops after a bounded number of entries or seconds;
``truncated`` says it stopped early. Each found file carries a small layout
of its cards (kind, rectangle, colour) so a list can draw a thumbnail
without opening it.

This module also provides pure JSON Canvas 1.0 helpers shared by the
Agent ``workbench`` tool and the project workbench HTTP routes so both
keep identical IDs, sizing, non-overlapping placement, unknown-field
preservation, and atomic writes.
"""
from __future__ import annotations

import copy
import json
import logging
import math
import os
import posixpath
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from weakref import WeakValueDictionary

from openprogram.host._platform.filesystem import filesystem_path, replace_file

_log = logging.getLogger(__name__)

MAX_ENTRIES = 200_000
MAX_SECONDS = 4.0
MAX_RESULTS = 500
_PARSE_LIMIT = 2 * 1024 * 1024
_PREVIEW_NODES = 40

WORKBENCH_FOLDER = "workbenches"
DEFAULT_WORKBENCH_NAME = "Workbench.canvas"
MIN_NODE_WIDTH = 80
MIN_NODE_HEIGHT = 48
_VALID_SIDES = frozenset({"top", "right", "bottom", "left"})
_VALID_ENDS = frozenset({"none", "arrow"})
_INVALID_NAME_CHARS = re.compile(r'[:*?"<>|\x00-\x1f]+')
_IMAGE_EXTS = frozenset({"png", "jpg", "jpeg", "gif", "webp", "avif", "bmp", "svg", "ico"})
_VIDEO_EXTS = frozenset({"mp4", "webm", "mov", "m4v", "ogv", "mkv"})
_AUDIO_EXTS = frozenset({"mp3", "wav", "m4a", "aac", "ogg", "opus", "flac"})
_MODEL3D_EXTS = frozenset({"glb", "gltf", "obj", "stl", "ply", "splat", "ksplat"})
_TABULAR_EXTS = frozenset({"csv", "tsv"})
_MARKDOWN_EXTS = frozenset({"md", "markdown", "mdx"})
_HTML_EXTS = frozenset({"html", "htm"})


# Folders a workbench walk never enters: built output, dependencies and caches.
# The same set the project file search skips.
_IGNORED_DIRS = frozenset({
    "node_modules", ".git", "dist", ".next", "__pycache__",
    ".venv", "venv", ".cache", "target", "build",
})


def workbench_file_name(typed: str) -> str:
    """Sanitize a user-entered workbench name into a safe ``.canvas`` filename."""
    stripped = re.sub(r"\.canvas$", "", str(typed or ""), flags=re.IGNORECASE)
    parts: list[str] = []
    for part in re.split(r"[\\/]+", stripped):
        cleaned = _INVALID_NAME_CHARS.sub(" ", part).strip()
        if cleaned and not re.fullmatch(r"\.+", cleaned):
            parts.append(cleaned)
    name = re.sub(r"\s+", " ", " ".join(parts)).lstrip(".")[:80].strip()
    return f"{name or 'Workbench'}.canvas"


def validate_workbench_rel_path(path: str) -> str:
    """Validate and normalize a project-relative POSIX ``.canvas`` path."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError("workbench path is required")
    if "\x00" in path or "\\" in path:
        raise ValueError(f"invalid workbench path: {path!r}")
    if path.startswith("/") or re.match(r"^[A-Za-z]:", path):
        raise ValueError(f"workbench path must be relative to the project root: {path!r}")
    norm = posixpath.normpath(path.strip())
    if norm in ("", ".", "..") or norm.startswith("../") or "/../" in norm:
        raise ValueError(f"workbench path escapes the project root: {path!r}")
    if not norm.lower().endswith(".canvas"):
        raise ValueError(f"workbench path must end with .canvas: {path!r}")
    return norm


def free_workbench_rel_path(root: str, desired_rel: str) -> str:
    """Return ``desired_rel`` or the first free ``stem N.canvas`` sibling in ``root``."""
    norm = validate_workbench_rel_path(desired_rel)
    folder, filename = posixpath.split(norm)
    stem = filename[: -len(".canvas")]
    for attempt in range(1, 51):
        candidate_name = filename if attempt == 1 else f"{stem} {attempt}.canvas"
        candidate_rel = f"{folder}/{candidate_name}" if folder else candidate_name
        full = filesystem_path(os.path.join(root, *candidate_rel.split("/")))
        if not os.path.lexists(full):
            return candidate_rel
    raise FileExistsError(f"too many workbenches named {filename!r}")


def empty_canvas() -> dict[str, Any]:
    return {"nodes": [], "edges": []}


def parse_canvas(source: str) -> dict[str, Any]:
    """Parse a JSON Canvas 1.0 string, preserving all unknown fields."""
    if not source.strip():
        return empty_canvas()
    value = json.loads(source)
    if not isinstance(value, dict):
        raise ValueError("a canvas file must hold a single JSON object")
    nodes = value.get("nodes")
    edges = value.get("edges")
    if nodes is not None and not isinstance(nodes, list):
        raise ValueError('"nodes" must be an array')
    if edges is not None and not isinstance(edges, list):
        raise ValueError('"edges" must be an array')
    doc = dict(value)
    doc["nodes"] = list(nodes) if nodes is not None else []
    doc["edges"] = list(edges) if edges is not None else []
    return doc


def serialize_canvas(doc: dict[str, Any]) -> str:
    """Tab-indented JSON Canvas serialization matching Obsidian and the Web UI."""
    return json.dumps(doc, indent="\t", ensure_ascii=False) + "\n"


class CanvasConflictError(FileExistsError):
    """Raised when a canvas file changed on disk since the caller read it."""


class _PathLock:
    """Weak-referenceable wrapper around a reentrant per-path lock."""

    def __init__(self) -> None:
        self.lock = threading.RLock()


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: WeakValueDictionary[str, _PathLock] = WeakValueDictionary()


def _lock_key(path: str) -> str:
    return os.path.normcase(os.path.realpath(path))


@contextmanager
def workbench_lock(path: str) -> Iterator[None]:
    """Serialize in-process read-modify-write access to a single canvas path."""
    key = _lock_key(path)
    with _PATH_LOCKS_GUARD:
        holder = _PATH_LOCKS.get(key)
        if holder is None:
            holder = _PathLock()
            _PATH_LOCKS[key] = holder
    with holder.lock:
        yield


def read_canvas_with_mtime(path: str) -> tuple[dict[str, Any], float]:
    """Read a JSON Canvas document together with its ``st_mtime`` from the same fd."""
    with open(filesystem_path(path), "r", encoding="utf-8") as handle:
        mtime = os.fstat(handle.fileno()).st_mtime
        return parse_canvas(handle.read()), mtime


def read_canvas_file(path: str) -> dict[str, Any]:
    return read_canvas_with_mtime(path)[0]


def write_canvas_atomic(
    path: str,
    doc: dict[str, Any],
    *,
    notify: bool = True,
    expected_mtime: float | None = None,
) -> None:
    """Write a JSON Canvas document atomically and notify file watchers.

    When ``expected_mtime`` is given, the write fails with
    :class:`CanvasConflictError` instead of clobbering a concurrent edit.
    """
    fs_path = filesystem_path(path)
    parent = os.path.dirname(fs_path) or "."
    payload = serialize_canvas(doc)
    with workbench_lock(path):
        if expected_mtime is not None:
            try:
                current_mtime = os.stat(fs_path).st_mtime
            except FileNotFoundError as exc:
                raise CanvasConflictError(f"workbench changed on disk (removed): {path!r}") from exc
            if not math.isclose(current_mtime, expected_mtime, rel_tol=0.0, abs_tol=1e-6):
                raise CanvasConflictError(
                    f"workbench changed on disk since it was read: {path!r}"
                )
        os.makedirs(parent, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(prefix=".canvas-", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            replace_file(tmp_path, fs_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
    if notify:
        try:
            from openprogram.host import file_changes
            file_changes.written(path, new_folders=False)
        except Exception:
            _log.debug("failed to notify file change for %s", path, exc_info=True)


def _all_ids(doc: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for item in doc.get("nodes", []):
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            ids.add(item["id"])
    for item in doc.get("edges", []):
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            ids.add(item["id"])
    return ids


def new_canvas_id(taken: set[str]) -> str:
    """Generate a unique 16-hex-char identifier matching Obsidian's format."""
    while True:
        candidate = secrets.token_hex(8)
        if candidate not in taken:
            return candidate


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _is_rect(node: Any) -> bool:
    if not isinstance(node, dict):
        return False
    return (
        all(_is_finite_number(node.get(k)) for k in ("x", "y", "width", "height"))
        and float(node["width"]) > 0
        and float(node["height"]) > 0
    )


def _rects_overlap(
    ax: float, ay: float, aw: float, ah: float,
    bx: float, by: float, bw: float, bh: float,
    pad: float = 0.0,
) -> bool:
    return (
        ax < bx + bw + pad
        and bx < ax + aw + pad
        and ay < by + bh + pad
        and by < ay + ah + pad
    )


def _contains_rect(outer: dict[str, Any], inner: dict[str, Any]) -> bool:
    return (
        float(inner["x"]) >= float(outer["x"])
        and float(inner["y"]) >= float(outer["y"])
        and float(inner["x"]) + float(inner["width"]) <= float(outer["x"]) + float(outer["width"])
        and float(inner["y"]) + float(inner["height"]) <= float(outer["y"]) + float(outer["height"])
    )


def default_node_size(node: dict[str, Any]) -> tuple[int, int]:
    """Choose sensible default card dimensions for each JSON Canvas node type."""
    kind = str(node.get("type") or "text")
    if kind == "group":
        return (560, 420)
    if kind == "link":
        return (360, 180)
    if kind == "session":
        return (460, 560)
    if kind == "terminal":
        return (560, 360)
    if kind == "file":
        file_ref = str(node.get("file") or "")
        if file_ref.endswith("/"):
            return (300, 360)
        ext = os.path.splitext(file_ref)[1].lstrip(".").lower()
        if ext == "canvas":
            return (320, 160)
        if ext in _IMAGE_EXTS:
            return (380, 300)
        if ext == "pdf":
            return (380, 500)
        if ext in _VIDEO_EXTS:
            return (440, 290)
        if ext in _AUDIO_EXTS:
            return (380, 140)
        if ext in _MODEL3D_EXTS:
            return (440, 360)
        if ext in _HTML_EXTS:
            return (520, 380)
        if ext in _MARKDOWN_EXTS:
            return (420, 460)
        if ext in _TABULAR_EXTS:
            return (520, 320)
        return (420, 320)
    # text node: grow height modestly with text length
    text = str(node.get("text") or "")
    lines = text.count("\n") + 1
    est_height = max(140, min(420, 100 + max(lines, len(text) // 48) * 22))
    return (360, int(est_height))


def place_non_overlapping(
    existing: list[dict[str, Any]],
    width: int,
    height: int,
    *,
    gap: int = 32,
    max_row_width: int = 1800,
) -> tuple[int, int]:
    """Find a clean non-overlapping position next to existing non-group nodes."""
    solids = [n for n in existing if _is_rect(n) and n.get("type") != "group"]
    if not solids:
        return (0, 0)
    min_x = min(float(n["x"]) for n in solids)
    min_y = min(float(n["y"]) for n in solids)
    max_x = max(float(n["x"]) + float(n["width"]) for n in solids)
    max_y = max(float(n["y"]) + float(n["height"]) for n in solids)
    # Try placing immediately to the right on the top row if row stays reasonably wide.
    if (max_x - min_x) + gap + width <= max_row_width:
        cx, cy = int(round(max_x + gap)), int(round(min_y))
        if not any(_rects_overlap(cx, cy, width, height, float(n["x"]), float(n["y"]), float(n["width"]), float(n["height"]), gap - 1) for n in solids):
            return (cx, cy)
    # Otherwise scan clean grid slots starting below existing content.
    start_x = int(round(min_x))
    step_y = max(120, int(height) + gap)
    step_x = max(120, int(width) + gap)
    for row in range(0, 64):
        cy = int(round(max_y + gap)) + row * step_y if row > 0 else int(round(min_y))
        if row == 0:
            # First scan existing horizontal band for an open column slot.
            for col in range(0, 6):
                cx = start_x + col * step_x
                if cx + width > start_x + max_row_width and col > 0:
                    break
                if not any(_rects_overlap(cx, cy, width, height, float(n["x"]), float(n["y"]), float(n["width"]), float(n["height"]), 8) for n in solids):
                    return (cx, cy)
            continue
        cx = start_x
        if not any(_rects_overlap(cx, cy, width, height, float(n["x"]), float(n["y"]), float(n["width"]), float(n["height"]), 8) for n in solids):
            return (cx, cy)
    return (int(round(min_x)), int(round(max_y + gap)))


def _normalize_new_node(raw: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("each node must be an object")
    node = copy.deepcopy(raw)
    kind = str(node.get("type") or "").strip()
    if not kind:
        raise ValueError("each node must specify a 'type'")
    if kind == "folder":
        target = str(node.get("file") or node.get("path") or "").strip()
        if not target:
            raise ValueError("folder node requires 'file' (or 'path')")
        node.pop("path", None)
        node["type"] = "file"
        node["file"] = target.rstrip("/") + "/"
        kind = "file"
    elif kind == "file":
        target = str(node.get("file") or "").strip()
        if not target:
            raise ValueError("file node requires 'file'")
        node["file"] = target
    elif kind == "link":
        url = str(node.get("url") or "").strip()
        if not url:
            raise ValueError("link node requires 'url'")
        node["url"] = url
    elif kind == "text":
        node["text"] = str(node.get("text") if node.get("text") is not None else "")
    elif kind == "group":
        if "label" in node and node["label"] is not None:
            node["label"] = str(node["label"])
    elif kind == "session":
        session_id = str(node.get("sessionId") or "").strip()
        if not session_id:
            raise ValueError("session node requires 'sessionId'")
        node["sessionId"] = session_id
        if "title" in node and node["title"] is not None:
            node["title"] = str(node["title"])
    elif kind == "terminal":
        if "cwd" in node and node["cwd"] is not None:
            node["cwd"] = str(node["cwd"])
        if "label" in node and node["label"] is not None:
            node["label"] = str(node["label"])
        if "terminalId" in node and node["terminalId"] is not None:
            node["terminalId"] = str(node["terminalId"])
    return node


def add_canvas_nodes(
    doc: dict[str, Any],
    raw_nodes: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str]]:
    """Add nodes to a canvas document, preserving unknown fields and ordering groups first."""
    if not isinstance(raw_nodes, list) or not raw_nodes:
        raise ValueError("nodes must be a non-empty array")
    taken = _all_ids(doc)
    existing = copy.deepcopy(doc.get("nodes", []))
    added: list[dict[str, Any]] = []
    for raw in raw_nodes:
        node = _normalize_new_node(raw)
        requested_id = node.get("id")
        if isinstance(requested_id, str) and requested_id and requested_id not in taken:
            node_id = requested_id
        else:
            node_id = new_canvas_id(taken)
        taken.add(node_id)
        node["id"] = node_id
        dw, dh = default_node_size(node)
        width = int(round(float(node["width"]))) if _is_finite_number(node.get("width")) else dw
        height = int(round(float(node["height"]))) if _is_finite_number(node.get("height")) else dh
        node["width"] = max(MIN_NODE_WIDTH, width)
        node["height"] = max(MIN_NODE_HEIGHT, height)
        if _is_finite_number(node.get("x")) and _is_finite_number(node.get("y")):
            node["x"] = int(round(float(node["x"])))
            node["y"] = int(round(float(node["y"])))
        else:
            px, py = place_non_overlapping(existing + added, node["width"], node["height"])
            node["x"] = int(round(float(node["x"]))) if _is_finite_number(node.get("x")) else px
            node["y"] = int(round(float(node["y"]))) if _is_finite_number(node.get("y")) else py
        added.append(node)
    new_groups = [n for n in added if n.get("type") == "group"]
    new_rest = [n for n in added if n.get("type") != "group"]
    next_doc = dict(doc)
    next_doc["nodes"] = new_groups + existing + new_rest
    return next_doc, [n["id"] for n in added]


def update_canvas_nodes(
    doc: dict[str, Any],
    updates: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Patch existing nodes by ``id``, preserving ``id`` and unknown fields."""
    if not isinstance(updates, list) or not updates:
        raise ValueError("nodes/updates must be a non-empty array")
    patch_map: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for item in updates:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"]:
            raise ValueError("each node update must include a non-empty string 'id'")
        patch = copy.deepcopy(item)
        node_id = patch.pop("id")
        if "width" in patch:
            if not _is_finite_number(patch["width"]) or float(patch["width"]) <= 0:
                raise ValueError(f"node {node_id!r} width must be a positive number")
            patch["width"] = max(MIN_NODE_WIDTH, int(round(float(patch["width"]))))
        if "height" in patch:
            if not _is_finite_number(patch["height"]) or float(patch["height"]) <= 0:
                raise ValueError(f"node {node_id!r} height must be a positive number")
            patch["height"] = max(MIN_NODE_HEIGHT, int(round(float(patch["height"]))))
        if "x" in patch:
            if not _is_finite_number(patch["x"]):
                raise ValueError(f"node {node_id!r} x must be a finite number")
            patch["x"] = int(round(float(patch["x"])))
        if "y" in patch:
            if not _is_finite_number(patch["y"]):
                raise ValueError(f"node {node_id!r} y must be a finite number")
            patch["y"] = int(round(float(patch["y"])))
        patch_map[node_id] = patch
    updated_ids: list[str] = []
    next_nodes: list[Any] = []
    seen_ids: set[str] = set()
    for node in doc.get("nodes", []):
        if isinstance(node, dict) and node.get("id") in patch_map:
            node_id = str(node["id"])
            merged = copy.deepcopy(node)
            merged.update(patch_map[node_id])
            merged["id"] = node_id
            next_nodes.append(merged)
            updated_ids.append(node_id)
            seen_ids.add(node_id)
        else:
            next_nodes.append(copy.deepcopy(node))
    for node_id in patch_map:
        if node_id not in seen_ids:
            missing.append(node_id)
    next_doc = dict(doc)
    next_doc["nodes"] = next_nodes
    return next_doc, updated_ids, missing


def remove_canvas_nodes(
    doc: dict[str, Any],
    ids: list[str],
) -> tuple[dict[str, Any], list[str], int]:
    """Remove nodes by ``id`` and cascade-remove edges referencing them."""
    gone = {str(i) for i in ids if isinstance(i, str) and i}
    if not gone:
        raise ValueError("ids must contain at least one node id")
    next_nodes = []
    removed_ids: list[str] = []
    for node in doc.get("nodes", []):
        nid = node.get("id") if isinstance(node, dict) else None
        if isinstance(nid, str) and nid in gone:
            removed_ids.append(nid)
        else:
            next_nodes.append(copy.deepcopy(node))
    removed_edges = 0
    next_edges = []
    for edge in doc.get("edges", []):
        if isinstance(edge, dict) and (
            edge.get("id") in gone or edge.get("fromNode") in gone or edge.get("toNode") in gone
        ):
            removed_edges += 1
        else:
            next_edges.append(copy.deepcopy(edge))
    next_doc = dict(doc)
    next_doc["nodes"] = next_nodes
    next_doc["edges"] = next_edges
    return next_doc, removed_ids, removed_edges


def add_canvas_edges(
    doc: dict[str, Any],
    raw_edges: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Add edges between existing nodes, skipping self-loops and duplicates."""
    if not isinstance(raw_edges, list) or not raw_edges:
        raise ValueError("edges must be a non-empty array")
    node_ids = {
        str(n["id"]) for n in doc.get("nodes", [])
        if isinstance(n, dict) and isinstance(n.get("id"), str)
    }
    taken = _all_ids(doc)
    next_edges = copy.deepcopy(doc.get("edges", []))
    pairs = {
        (str(e.get("fromNode")), str(e.get("toNode")))
        for e in next_edges if isinstance(e, dict)
    }
    added_ids: list[str] = []
    skipped: list[str] = []
    for raw in raw_edges:
        if not isinstance(raw, dict):
            raise ValueError("each edge must be an object")
        src = str(raw.get("fromNode") or "").strip()
        dst = str(raw.get("toNode") or "").strip()
        if not src or not dst:
            raise ValueError("each edge requires 'fromNode' and 'toNode'")
        if src == dst:
            skipped.append(f"{src}->{dst} (self-loop)")
            continue
        if src not in node_ids or dst not in node_ids:
            skipped.append(f"{src}->{dst} (unknown node)")
            continue
        if (src, dst) in pairs:
            skipped.append(f"{src}->{dst} (duplicate)")
            continue
        edge = copy.deepcopy(raw)
        requested_id = edge.get("id")
        edge_id = requested_id if isinstance(requested_id, str) and requested_id and requested_id not in taken else new_canvas_id(taken)
        taken.add(edge_id)
        edge["id"] = edge_id
        edge["fromNode"] = src
        edge["toNode"] = dst
        for side_key in ("fromSide", "toSide"):
            if side_key in edge and edge[side_key] is not None and edge[side_key] not in _VALID_SIDES:
                raise ValueError(f"invalid {side_key}: {edge[side_key]!r}")
        for end_key in ("fromEnd", "toEnd"):
            if end_key in edge and edge[end_key] is not None and edge[end_key] not in _VALID_ENDS:
                raise ValueError(f"invalid {end_key}: {edge[end_key]!r}")
        next_edges.append(edge)
        pairs.add((src, dst))
        added_ids.append(edge_id)
    next_doc = dict(doc)
    next_doc["edges"] = next_edges
    return next_doc, added_ids, skipped


def remove_canvas_edges(doc: dict[str, Any], ids: list[str]) -> tuple[dict[str, Any], list[str]]:
    """Remove edges by ``id``."""
    gone = {str(i) for i in ids if isinstance(i, str) and i}
    if not gone:
        raise ValueError("ids must contain at least one edge id")
    next_edges = []
    removed_ids: list[str] = []
    for edge in doc.get("edges", []):
        eid = edge.get("id") if isinstance(edge, dict) else None
        if isinstance(eid, str) and eid in gone:
            removed_ids.append(eid)
        else:
            next_edges.append(copy.deepcopy(edge))
    next_doc = dict(doc)
    next_doc["edges"] = next_edges
    return next_doc, removed_ids


def _layout_grid(items: list[dict[str, Any]], origin_x: int, origin_y: int, gap: int, cols: int) -> tuple[int, int]:
    """Arrange items in a grid starting at ``(origin_x, origin_y)``. Returns ``(width, height)``."""
    if not items:
        return (0, 0)
    col_count = max(1, min(cols, len(items)))
    rows = [items[i : i + col_count] for i in range(0, len(items), col_count)]
    col_widths = [
        max(int(round(float(row[c]["width"]))) for row in rows if c < len(row))
        for c in range(col_count)
    ]
    y = origin_y
    total_w = sum(col_widths) + gap * (col_count - 1)
    for row in rows:
        x = origin_x
        row_h = 0
        for c, item in enumerate(row):
            item["x"] = x
            item["y"] = y
            row_h = max(row_h, int(round(float(item["height"]))))
            x += col_widths[c] + gap
        y += row_h + gap
    total_h = (y - gap) - origin_y
    return (total_w, total_h)


def auto_layout_canvas(
    doc: dict[str, Any],
    *,
    gap: int = 32,
    cols: int | None = None,
) -> dict[str, Any]:
    """Arrange nodes into a clean non-overlapping grid, keeping groups wrapped around their children."""
    nodes = copy.deepcopy(doc.get("nodes", []))
    drawable = [n for n in nodes if _is_rect(n)]
    groups = [n for n in drawable if n.get("type") == "group"]
    items = [n for n in drawable if n.get("type") != "group"]
    if not items and not groups:
        return copy.deepcopy(doc)
    group_pad = 32
    top_pad = 44
    claimed: set[str] = set()
    blocks: list[tuple[dict[str, Any] | None, list[dict[str, Any]]]] = []
    # Match each non-group node to the smallest group that currently contains it.
    for group in sorted(groups, key=lambda g: float(g["width"]) * float(g["height"])):
        children = []
        for item in items:
            iid = str(item.get("id", ""))
            if iid not in claimed and _contains_rect(group, item):
                children.append(item)
                claimed.add(iid)
        blocks.append((group, children))
    loose = [item for item in items if str(item.get("id", "")) not in claimed]
    cursor_y = 0
    for group, children in blocks:
        if children:
            inner_cols = cols if cols and cols > 0 else max(1, math.ceil(math.sqrt(len(children))))
            tw, th = _layout_grid(children, group_pad, cursor_y + top_pad, gap, inner_cols)
            group["x"] = 0
            group["y"] = cursor_y
            group["width"] = max(MIN_NODE_WIDTH, tw + group_pad * 2)
            group["height"] = max(MIN_NODE_HEIGHT, th + top_pad + group_pad)
        else:
            group["x"] = 0
            group["y"] = cursor_y
        cursor_y += int(round(float(group["height"]))) + gap * 2
    if loose:
        loose_cols = cols if cols and cols > 0 else max(1, min(4, math.ceil(math.sqrt(len(loose)))))
        _layout_grid(loose, 0, cursor_y, gap, loose_cols)
    # Keep groups first so cards always render above group frames.
    non_groups = [n for n in nodes if not (isinstance(n, dict) and n.get("type") == "group")]
    ordered_groups = [n for n in nodes if isinstance(n, dict) and n.get("type") == "group"]
    next_doc = dict(doc)
    next_doc["nodes"] = ordered_groups + non_groups
    return next_doc


def canvas_summary(doc: dict[str, Any]) -> dict[str, Any]:
    """Return a concise structured overview of a JSON Canvas document."""
    nodes = doc.get("nodes", [])
    edges = doc.get("edges", [])
    kinds: dict[str, int] = {}
    node_list: list[dict[str, Any]] = []
    min_x = min_y = math.inf
    max_x = max_y = -math.inf
    for node in nodes:
        if not isinstance(node, dict):
            continue
        kind = str(node.get("type") or "other")
        kinds[kind] = kinds.get(kind, 0) + 1
        entry: dict[str, Any] = {"id": node.get("id"), "type": kind}
        if _is_rect(node):
            x, y, w, h = float(node["x"]), float(node["y"]), float(node["width"]), float(node["height"])
            entry.update({"x": x, "y": y, "width": w, "height": h})
            min_x, min_y = min(min_x, x), min(min_y, y)
            max_x, max_y = max(max_x, x + w), max(max_y, y + h)
        if kind == "text":
            preview = str(node.get("text") or "").strip().replace("\n", " ")
            entry["text_preview"] = preview[:120] + ("…" if len(preview) > 120 else "")
        elif kind == "file":
            entry["file"] = node.get("file")
        elif kind == "link":
            entry["url"] = node.get("url")
        elif kind == "group":
            entry["label"] = node.get("label")
        elif kind == "session":
            entry["sessionId"] = node.get("sessionId")
            if node.get("title") is not None:
                entry["title"] = node.get("title")
        elif kind == "terminal":
            if node.get("cwd") is not None:
                entry["cwd"] = node.get("cwd")
            if node.get("label") is not None:
                entry["label"] = node.get("label")
            if node.get("terminalId") is not None:
                entry["terminalId"] = node.get("terminalId")
        node_list.append(entry)
    bounds = (
        {"x": min_x, "y": min_y, "width": max_x - min_x, "height": max_y - min_y}
        if math.isfinite(min_x) else None
    )
    edge_list = [
        {
            "id": e.get("id"),
            "fromNode": e.get("fromNode"),
            "toNode": e.get("toNode"),
            **({"label": e["label"]} if isinstance(e.get("label"), str) and e["label"] else {}),
        }
        for e in edges if isinstance(e, dict)
    ]
    return {
        "node_count": len(node_list),
        "edge_count": len(edge_list),
        "kinds": kinds,
        "bounds": bounds,
        "nodes": node_list,
        "edges": edge_list,
    }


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
