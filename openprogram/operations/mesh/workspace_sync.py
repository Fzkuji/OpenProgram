"""Continuous Content-Addressed Merkle Delta Sync for paired project workspaces."""
from __future__ import annotations

import asyncio
import base64
import binascii
from collections import OrderedDict
from dataclasses import dataclass
import difflib
import hashlib
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote, urlsplit
import uuid

from openprogram.host._platform.filesystem import is_directory_link, replace_file, walk
from openprogram.host.security.url_policy import URLPolicyError, resolve_all
from openprogram.operations.mesh.remote_ops import (
    _refused_by_windows,
    _resolve_confined_path,
    _resolve_local_project_root,
)
from openprogram.state.mesh_state import MeshStateStore, get_mesh_state_store
from openprogram.state.paths import get_state_dir
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_log = logging.getLogger(__name__)

_MAX_RECONCILE_CACHE_BYTES = 128 * 1024 * 1024  # 128 MiB cap per reconcile run
_PAIR_LOCKS_GUARD = threading.Lock()
_PAIR_LOCKS: dict[str, asyncio.Lock] = {}
_SYNC_BLOCKED_NETS = (
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.100.100.200/32"),
    ipaddress.ip_network("fd00:ec2::/32"),
)


def _pair_lock(pair_id: str) -> asyncio.Lock:
    with _PAIR_LOCKS_GUARD:
        if len(_PAIR_LOCKS) > 512:
            for k in list(_PAIR_LOCKS.keys())[:256]:
                if not _PAIR_LOCKS[k].locked():
                    _PAIR_LOCKS.pop(k, None)
        lk = _PAIR_LOCKS.get(pair_id)
        if lk is None:
            lk = asyncio.Lock()
            _PAIR_LOCKS[pair_id] = lk
        return lk


def _assert_safe_sync_route_dns(origin: str) -> None:
    parsed = urlsplit(origin)
    host = (parsed.hostname or "").strip()
    if not host:
        raise MeshSyncError("invalid peer route host", status_code=400)
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    try:
        ip_lit = ipaddress.ip_address(host)
        addrs = [ip_lit]
    except ValueError:
        try:
            resolved = resolve_all(host, port)
            addrs = [ipaddress.ip_address(str(item[4][0]).split("%", 1)[0]) for item in resolved]
        except (URLPolicyError, ValueError, OSError):
            return
    for addr in addrs:
        canon = addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None else addr
        if any(canon in net for net in _SYNC_BLOCKED_NETS):
            raise MeshSyncError(f"blocked metadata IP in sync route: {origin!r}", status_code=403)


class MeshSyncError(RuntimeError):
    """Raised when remote workspace delta reconciliation cannot complete."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = int(status_code)

_CHUNK_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_MAX_SINGLE_CHUNK_BYTES = 4 * 1024 * 1024  # 4 MiB per individual CAS chunk
_MAX_SYNC_FILE_BYTES = 64 * 1024 * 1024  # 64 MiB per synced file (via FastCDC)
_CDC_THRESHOLD_BYTES = 256 * 1024
_CDC_MIN_SIZE = 16 * 1024
_CDC_AVG_SIZE = 64 * 1024
_CDC_MAX_SIZE = 256 * 1024
_MAX_AUTO_MERGE_BYTES = 2 * 1024 * 1024
_P2P_INLINE_BATCH_MAX_BYTES = 220 * 1024
_P2P_UPLOAD_SLICE_BYTES = 192 * 1024
_P2P_STREAM_THRESHOLD_BYTES = 256 * 1024
_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", "dist", "build"})

_CDC_MASK_SMALL = 0x0000D90F03530000  # tighter mask before avg size (~17 set bits)
_CDC_MASK_LARGE = 0x0000D90303000000  # looser mask after avg size (~15 set bits)
_GEAR_TABLE: tuple[int, ...] = tuple(
    int.from_bytes(hashlib.sha256(f"openprogram-fastcdc-gear-{i}".encode("ascii")).digest()[:8], "little")
    for i in range(256)
)


def fastcdc_chunk_bytes(data: bytes) -> list[bytes]:
    """Deterministically slice *data* using Normalized FastCDC rolling Gear hashes."""
    total = len(data)
    if total == 0:
        return [b""]
    if total <= _CDC_MIN_SIZE:
        return [data]

    chunks: list[bytes] = []
    pos = 0
    table = _GEAR_TABLE
    mask_s = _CDC_MASK_SMALL
    mask_l = _CDC_MASK_LARGE
    mask64 = 0xFFFFFFFFFFFFFFFF
    while pos < total:
        rem = total - pos
        if rem <= _CDC_MIN_SIZE:
            chunks.append(data[pos:])
            break
        max_end = pos + min(rem, _CDC_MAX_SIZE)
        mid_end = pos + min(rem, _CDC_AVG_SIZE)
        cut = max_end
        fp = 0
        idx = pos + _CDC_MIN_SIZE
        while idx < mid_end:
            fp = ((fp << 1) + table[data[idx]]) & mask64
            if not (fp & mask_s):
                cut = idx + 1
                break
            idx += 1
        if cut == max_end:
            while idx < max_end:
                fp = ((fp << 1) + table[data[idx]]) & mask64
                if not (fp & mask_l):
                    cut = idx + 1
                    break
                idx += 1
        chunks.append(data[pos:cut])
        pos = cut
    return chunks


def build_cdc_manifest(data: bytes) -> dict[str, Any]:
    """Return a canonical SHA-256 + FastCDC chunk manifest for *data*."""
    pieces = fastcdc_chunk_bytes(data)
    return {
        "version": 1,
        "file_sha256": hashlib.sha256(data).hexdigest(),
        "total_size": len(data),
        "chunks": [
            {"sha256": hashlib.sha256(piece).hexdigest(), "size": len(piece)}
            for piece in pieces
        ],
    }


def _apply_indexed_hunks(base_lines: list[str], edits: list[tuple[int, int, list[str]]]) -> list[str]:
    out: list[str] = []
    cur = 0
    for s, e, rep in edits:
        out.extend(base_lines[cur:s])
        out.extend(rep)
        cur = e
    out.extend(base_lines[cur:])
    return out


def merge3_text(base_text: str, local_text: str, remote_text: str) -> tuple[bool, str]:
    """Deterministic 3-way line merge against *base_text*; returns ``(clean, merged_text)``."""
    if local_text == remote_text:
        return True, local_text
    if local_text == base_text:
        return True, remote_text
    if remote_text == base_text:
        return True, local_text

    base_lines = base_text.splitlines(keepends=True)
    local_lines = local_text.splitlines(keepends=True)
    remote_lines = remote_text.splitlines(keepends=True)

    l_edits = [
        (i1, i2, local_lines[j1:j2])
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, base_lines, local_lines, autojunk=False).get_opcodes()
        if tag != "equal"
    ]
    r_edits = [
        (i1, i2, remote_lines[j1:j2])
        for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, base_lines, remote_lines, autojunk=False).get_opcodes()
        if tag != "equal"
    ]

    merged: list[str] = []
    pos = 0
    li = 0
    ri = 0
    n_l = len(l_edits)
    n_r = len(r_edits)

    while li < n_l or ri < n_r:
        next_l = l_edits[li] if li < n_l else None
        next_r = r_edits[ri] if ri < n_r else None
        start_l = next_l[0] if next_l is not None else len(base_lines) + 1
        start_r = next_r[0] if next_r is not None else len(base_lines) + 1
        next_start = min(start_l, start_r)
        if pos < next_start:
            merged.extend(base_lines[pos:next_start])
            pos = next_start

        # Pure insertions at the exact same base coordinate by both sides.
        if (
            next_l is not None
            and next_r is not None
            and next_l[0] == next_l[1] == pos
            and next_r[0] == next_r[1] == pos
        ):
            if next_l[2] == next_r[2]:
                merged.extend(next_l[2])
                li += 1
                ri += 1
                continue
            return False, ""

        # Collect maximal connected/overlapping component across local & remote edits.
        comp_start = next_start
        comp_end = comp_start
        l_group: list[tuple[int, int, list[str]]] = []
        r_group: list[tuple[int, int, list[str]]] = []

        if next_l is not None and next_l[0] == next_start:
            comp_end = max(comp_end, next_l[1])
            l_group.append(next_l)
            li += 1
        if next_r is not None and next_r[0] == next_start:
            comp_end = max(comp_end, next_r[1])
            r_group.append(next_r)
            ri += 1

        progressed = True
        while progressed:
            progressed = False
            while li < n_l and (
                l_edits[li][0] < comp_end or (l_edits[li][0] == l_edits[li][1] == comp_end and comp_end > comp_start)
            ):
                comp_end = max(comp_end, l_edits[li][1])
                l_group.append(l_edits[li])
                li += 1
                progressed = True
            while ri < n_r and (
                r_edits[ri][0] < comp_end or (r_edits[ri][0] == r_edits[ri][1] == comp_end and comp_end > comp_start)
            ):
                comp_end = max(comp_end, r_edits[ri][1])
                r_group.append(r_edits[ri])
                ri += 1
                progressed = True

        span = base_lines[comp_start:comp_end]
        l_rel = [(s - comp_start, e - comp_start, rep) for s, e, rep in l_group]
        r_rel = [(s - comp_start, e - comp_start, rep) for s, e, rep in r_group]
        if l_group and not r_group:
            merged.extend(_apply_indexed_hunks(span, l_rel))
        elif r_group and not l_group:
            merged.extend(_apply_indexed_hunks(span, r_rel))
        else:
            l_out = _apply_indexed_hunks(span, l_rel)
            r_out = _apply_indexed_hunks(span, r_rel)
            if l_out != r_out:
                return False, ""
            merged.extend(l_out)
        pos = comp_end

    if pos < len(base_lines):
        merged.extend(base_lines[pos:])
    return True, "".join(merged)

_MAX_STAT_CACHE_ROOTS = 32
_MAX_STAT_CACHE_FILES_PER_ROOT = 12_000
_STAT_MERKLE_LOCK = threading.Lock()
_STAT_MERKLE_CACHE: OrderedDict[tuple[str, str], dict[str, tuple[int, int, int, int, str]]] = OrderedDict()

_SUPPRESS_LOCK = threading.Lock()
_SUPPRESSED_PATHS: dict[str, dict[str, float]] = {}
_MAX_SUPPRESSED_PER_ROOT = 4096


def should_ignore_watch_rel_path(rel_path: str) -> bool:
    """Return True for metadata, virtualenv, build, or atomic-temp paths skipped by workspace sync."""
    clean = str(rel_path or "").replace("\\", "/").strip("/")
    if not clean:
        return True
    parts = [p for p in clean.split("/") if p and p != "."]
    if not parts:
        return True
    if any(p in _SKIP_DIRS for p in parts):
        return True
    return parts[-1].startswith(".sync_")


def watched_rel_path(path: str | Path, root: str | Path) -> str:
    """The part of *path* below the resolved folder *root* with ``/``, as sync paths are written; "" outside it."""
    try:
        resolved = Path(path).resolve()
    except OSError:
        resolved = Path(path)
    try:
        rel = resolved.relative_to(root).as_posix()
    except ValueError:
        return ""
    return "" if rel == "." else rel


def invalidate_merkle_stat_cache(path: str | Path | None = None) -> None:
    """Invalidate cached `(mtime_ns, ctime_ns, size, ino)` Merkle digest entries for *path* or all roots."""
    if path is None:
        with _STAT_MERKLE_LOCK:
            _STAT_MERKLE_CACHE.clear()
        return
    try:
        resolved_str = str(Path(path).resolve())
    except OSError:
        resolved_str = str(path)
    with _STAT_MERKLE_LOCK:
        for (root_str, _pid), fmap in list(_STAT_MERKLE_CACHE.items()):
            if resolved_str == root_str:
                fmap.clear()
                continue
            fmap.pop(watched_rel_path(resolved_str, root_str), None)


def record_suppressed_sync_paths(
    project_root: Path,
    rel_paths: Sequence[str],
    *,
    ttl_s: float = 2.5,
) -> None:
    """Mark *rel_paths* written/deleted by remote sync so the local FS watcher ignores self-echo."""
    if not rel_paths:
        return
    try:
        root_str = str(project_root.resolve())
    except OSError:
        root_str = str(project_root)
    exp = time.monotonic() + max(0.2, float(ttl_s))
    with _SUPPRESS_LOCK:
        bucket = _SUPPRESSED_PATHS.setdefault(root_str, {})
        now_m = time.monotonic()
        if len(bucket) > _MAX_SUPPRESSED_PER_ROOT // 2:
            for k in [k for k, v in bucket.items() if v <= now_m]:
                bucket.pop(k, None)
        for rel in rel_paths:
            clean = str(rel or "").replace("\\", "/").strip("/")
            if clean:
                bucket[clean] = exp
                if len(bucket) > _MAX_SUPPRESSED_PER_ROOT:
                    oldest = next(iter(bucket))
                    bucket.pop(oldest, None)


def is_sync_path_suppressed(
    project_root: Path,
    rel_path: str,
    *,
    now: float | None = None,
) -> bool:
    """Return True if *rel_path* is within an active remote-apply echo-suppression window."""
    try:
        root_str = str(project_root.resolve())
    except OSError:
        root_str = str(project_root)
    clean = str(rel_path or "").replace("\\", "/").strip("/")
    cur = float(now if now is not None else time.monotonic())
    with _SUPPRESS_LOCK:
        bucket = _SUPPRESSED_PATHS.get(root_str)
        if not bucket:
            return False
        exp = bucket.get(clean)
        if exp is None:
            return False
        if exp <= cur:
            bucket.pop(clean, None)
            return False
        return True


@dataclass(frozen=True)
class SyncFileEntry:
    rel_path: str
    sha256: str
    byte_size: int
    mtime_ns: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "sha256": self.sha256,
            "byte_size": self.byte_size,
            "mtime_ns": self.mtime_ns,
        }


@dataclass(frozen=True)
class WorkspaceSnapshot:
    project_id: str
    root_dir: str
    merkle_root: str
    files: dict[str, SyncFileEntry]

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_id": self.project_id,
            "root_dir": self.root_dir,
            "merkle_root": self.merkle_root,
            "files": {k: v.to_dict() for k, v in sorted(self.files.items())},
        }


@dataclass(frozen=True)
class SyncDelta:
    push_paths: tuple[str, ...]
    pull_paths: tuple[str, ...]
    delete_local_paths: tuple[str, ...]
    delete_remote_paths: tuple[str, ...]
    conflict_paths: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "push_paths": list(self.push_paths),
            "pull_paths": list(self.pull_paths),
            "delete_local_paths": list(self.delete_local_paths),
            "delete_remote_paths": list(self.delete_remote_paths),
            "conflict_paths": list(self.conflict_paths),
        }


_SYNC_EVENT_LOCK = threading.Lock()
_SYNC_EVENT_SUBS: dict[int, tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]]] = {}


def subscribe_sync_events() -> asyncio.Queue[dict[str, Any]]:
    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
    try:
        loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    with _SYNC_EVENT_LOCK:
        _SYNC_EVENT_SUBS[id(q)] = (loop, q)
    return q


def unsubscribe_sync_events(q: asyncio.Queue[dict[str, Any]]) -> None:
    with _SYNC_EVENT_LOCK:
        _SYNC_EVENT_SUBS.pop(id(q), None)


def _safe_put_queue(q: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> None:
    try:
        q.put_nowait(event)
    except asyncio.QueueFull:
        pass


def _publish_sync_event(event: dict[str, Any]) -> None:
    with _SYNC_EVENT_LOCK:
        subs = list(_SYNC_EVENT_SUBS.values())
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        cur_loop = None
    for loop, q in subs:
        if loop is not None and loop is not cur_loop and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(_safe_put_queue, q, event)
            except RuntimeError:
                pass
        else:
            _safe_put_queue(q, event)


def compute_workspace_merkle(project_root: Path, *, project_id: str = "default") -> WorkspaceSnapshot:
    """Walk *project_root* safely and compute file hashes + deterministic Merkle root SHA-256."""
    root = project_root.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"workspace directory does not exist: {root}")
    cache_key = (str(root), str(project_id or "default"))
    with _STAT_MERKLE_LOCK:
        prev_entries = dict(_STAT_MERKLE_CACHE.get(cache_key) or {})
        if cache_key in _STAT_MERKLE_CACHE:
            _STAT_MERKLE_CACHE.move_to_end(cache_key)

    next_cache: dict[str, tuple[int, int, int, int, str]] = {}
    entries: dict[str, SyncFileEntry] = {}
    from openprogram.state.code_index import load_ignore_matcher

    ignore_fn = load_ignore_matcher(root)
    for cur_dir, dirnames, filenames in walk(root):
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in _SKIP_DIRS:
                continue
            dp = Path(cur_dir, d)
            try:
                d_rel = dp.relative_to(root).as_posix()
                if ignore_fn(d_rel, True):
                    continue
            except ValueError:
                continue
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fname in sorted(filenames):
            if fname.startswith(".sync_"):
                continue
            fp = Path(cur_dir) / fname
            if fp.is_symlink():
                continue
            try:
                resolved = fp.resolve()
                if not resolved.is_relative_to(root):
                    continue
                st = resolved.stat()
            except OSError:
                continue
            if not resolved.is_file() or st.st_size > _MAX_SYNC_FILE_BYTES:
                continue
            rel = resolved.relative_to(root).as_posix()
            if any(part == ".git" for part in Path(rel).parts):
                continue
            if ignore_fn(rel, False):
                continue
            sig_mtime = int(st.st_mtime_ns)
            sig_ctime = int(st.st_ctime_ns)
            sig_size = int(st.st_size)
            sig_ino = int(getattr(st, "st_ino", 0) or 0)
            cached = prev_entries.get(rel)
            if (
                cached is not None
                and cached[0] == sig_mtime
                and cached[1] == sig_ctime
                and cached[2] == sig_size
                and cached[3] == sig_ino
                and _CHUNK_HASH_RE.fullmatch(cached[4]) is not None
            ):
                digest = cached[4]
            else:
                try:
                    if sig_size <= _CDC_THRESHOLD_BYTES:
                        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
                    else:
                        fh = hashlib.sha256()
                        with resolved.open("rb") as fp_obj:
                            while True:
                                blk = fp_obj.read(1024 * 1024)
                                if not blk:
                                    break
                                fh.update(blk)
                        digest = fh.hexdigest()
                except OSError:
                    continue
            if len(next_cache) < _MAX_STAT_CACHE_FILES_PER_ROOT:
                next_cache[rel] = (sig_mtime, sig_ctime, sig_size, sig_ino, digest)
            entries[rel] = SyncFileEntry(
                rel_path=rel,
                sha256=digest,
                byte_size=sig_size,
                mtime_ns=sig_mtime,
            )

    with _STAT_MERKLE_LOCK:
        _STAT_MERKLE_CACHE[cache_key] = next_cache
        _STAT_MERKLE_CACHE.move_to_end(cache_key)
        while len(_STAT_MERKLE_CACHE) > _MAX_STAT_CACHE_ROOTS:
            _STAT_MERKLE_CACHE.popitem(last=False)

    merkle_h = hashlib.sha256()
    for rel in sorted(entries):
        ent = entries[rel]
        merkle_h.update(f"{rel}\0{ent.sha256}\0{ent.byte_size}\n".encode("utf-8"))
    return WorkspaceSnapshot(
        project_id=project_id,
        root_dir=str(root),
        merkle_root=merkle_h.hexdigest(),
        files=entries,
    )


def diff_snapshots(
    local_files: Mapping[str, str],
    remote_files: Mapping[str, str],
    base_files: Mapping[str, str] | None = None,
) -> SyncDelta:
    """3-way Merkle delta diff computing pushes, pulls, deletions, and true concurrent conflicts."""
    base = dict(base_files or {})
    all_paths = sorted(set(local_files) | set(remote_files) | set(base))
    push: list[str] = []
    pull: list[str] = []
    del_local: list[str] = []
    del_remote: list[str] = []
    conflicts: list[str] = []
    for p in all_paths:
        lh = local_files.get(p)
        rh = remote_files.get(p)
        bh = base.get(p)
        if lh == rh:
            continue
        if bh is None:
            if lh is not None and rh is None:
                push.append(p)
            elif rh is not None and lh is None:
                pull.append(p)
            else:
                conflicts.append(p)
        else:
            if lh == bh and rh is None:
                del_local.append(p)
            elif rh == bh and lh is None:
                del_remote.append(p)
            elif lh == bh and rh is not None:
                pull.append(p)
            elif rh == bh and lh is not None:
                push.append(p)
            else:
                conflicts.append(p)
    return SyncDelta(
        push_paths=tuple(push),
        pull_paths=tuple(pull),
        delete_local_paths=tuple(del_local),
        delete_remote_paths=tuple(del_remote),
        conflict_paths=tuple(conflicts),
    )


def _chunks_root(state_dir: Path | None = None) -> Path:
    return (state_dir or get_state_dir()) / "mesh_sync_chunks"


def _cdc_manifest_path(file_hash: str, *, state_dir: Path | None = None) -> Path:
    ch = str(file_hash or "").strip().lower()
    if not _CHUNK_HASH_RE.fullmatch(ch):
        raise ValueError("invalid file chunk hash")
    return _chunks_root(state_dir) / "cdc_manifests" / ch[:2] / f"{ch}.json"


def store_chunk(
    raw_bytes: bytes,
    *,
    store: MeshStateStore | None = None,
    state_dir: Path | None = None,
    project_id: str = "",
) -> str:
    if len(raw_bytes) > _MAX_SINGLE_CHUNK_BYTES:
        raise ValueError(f"chunk exceeds max single chunk size {_MAX_SINGLE_CHUNK_BYTES}")
    chash = hashlib.sha256(raw_bytes).hexdigest()
    target = _chunks_root(state_dir) / chash[:2] / chash
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        tmp = target.with_name(f".{chash}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_bytes(raw_bytes)
        replace_file(tmp, target)
    st = store or get_mesh_state_store()
    st.record_sync_chunk(chash, byte_size=len(raw_bytes), stored_path=str(target), project_id=project_id)
    return chash


def store_file_content_cas(
    raw_bytes: bytes,
    *,
    store: MeshStateStore | None = None,
    state_dir: Path | None = None,
    project_id: str = "",
) -> dict[str, Any]:
    """Store *raw_bytes* in CAS directly (<=256 KiB) or via FastCDC sub-chunks + manifest (<=64 MiB)."""
    if len(raw_bytes) > _MAX_SYNC_FILE_BYTES:
        raise ValueError(f"file exceeds max sync file size {_MAX_SYNC_FILE_BYTES}")
    fhash = hashlib.sha256(raw_bytes).hexdigest()
    if len(raw_bytes) <= _CDC_THRESHOLD_BYTES:
        store_chunk(raw_bytes, store=store, state_dir=state_dir, project_id=project_id)
        return {"file_sha256": fhash, "total_size": len(raw_bytes), "cdc_chunks": []}

    pieces = fastcdc_chunk_bytes(raw_bytes)
    chunk_meta: list[dict[str, Any]] = []
    for piece in pieces:
        ch = store_chunk(piece, store=store, state_dir=state_dir, project_id=project_id)
        chunk_meta.append({"sha256": ch, "size": len(piece)})
    manifest = {
        "version": 1,
        "file_sha256": fhash,
        "total_size": len(raw_bytes),
        "chunks": chunk_meta,
    }
    mpath = _cdc_manifest_path(fhash, state_dir=state_dir)
    mpath.parent.mkdir(parents=True, exist_ok=True)
    if not mpath.exists():
        tmp = mpath.with_name(f".{fhash}.{uuid.uuid4().hex[:8]}.json.tmp")
        tmp.write_text(json.dumps(manifest, separators=(",", ":"), sort_keys=True), encoding="utf-8")
        replace_file(tmp, mpath)
    return {"file_sha256": fhash, "total_size": len(raw_bytes), "cdc_chunks": [m["sha256"] for m in chunk_meta]}


def read_cdc_manifest(file_hash: str, *, state_dir: Path | None = None) -> dict[str, Any] | None:
    mpath = _cdc_manifest_path(file_hash, state_dir=state_dir)
    if not mpath.is_file():
        return None
    try:
        parsed = json.loads(mpath.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(parsed, dict) or parsed.get("file_sha256") != str(file_hash).strip().lower():
        return None
    chunks = parsed.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        return None
    return parsed


def reassemble_cdc_chunks(
    chunk_hashes: Sequence[str],
    chunk_loader: Callable[[str], bytes],
    *,
    expected_file_sha256: str | None = None,
) -> bytes:
    """Reassemble and SHA-256 verify FastCDC sub-chunks into the full file payload."""
    buf = bytearray()
    for raw_ch in chunk_hashes:
        ch = str(raw_ch or "").strip().lower()
        if not _CHUNK_HASH_RE.fullmatch(ch):
            raise ValueError("invalid cdc chunk_hash")
        piece = chunk_loader(ch)
        if hashlib.sha256(piece).hexdigest() != ch:
            raise ValueError(f"corrupted cdc sub-chunk digest for {ch}")
        if len(buf) + len(piece) > _MAX_SYNC_FILE_BYTES:
            raise ValueError(f"reassembled CDC file exceeds max sync size {_MAX_SYNC_FILE_BYTES}")
        buf.extend(piece)
    out = bytes(buf)
    if expected_file_sha256 is not None and hashlib.sha256(out).hexdigest() != expected_file_sha256:
        raise ValueError(f"reassembled CDC file digest mismatch for {expected_file_sha256}")
    return out


def read_verified_chunk(chunk_hash: str, *, state_dir: Path | None = None) -> bytes:
    ch = str(chunk_hash or "").strip().lower()
    if not _CHUNK_HASH_RE.fullmatch(ch):
        raise ValueError("invalid chunk_hash")
    target = _chunks_root(state_dir) / ch[:2] / ch
    if not target.is_file():
        raise FileNotFoundError(f"chunk not found: {ch}")
    raw = target.read_bytes()
    if hashlib.sha256(raw).hexdigest() != ch:
        raise ValueError(f"corrupted chunk digest for {ch}")
    return raw


def read_verified_file_or_cdc(chunk_hash: str, *, state_dir: Path | None = None) -> bytes:
    """Read a complete file by digest from direct CAS chunk or FastCDC manifest."""
    ch = str(chunk_hash or "").strip().lower()
    try:
        return read_verified_chunk(ch, state_dir=state_dir)
    except FileNotFoundError:
        manifest = read_cdc_manifest(ch, state_dir=state_dir)
        if manifest is None:
            raise
        sub_hashes = [str(item.get("sha256") or "") for item in manifest["chunks"] if isinstance(item, dict)]
        return reassemble_cdc_chunks(
            sub_hashes,
            lambda sub_h: read_verified_chunk(sub_h, state_dir=state_dir),
            expected_file_sha256=ch,
        )


def read_or_materialize_peer_chunk(
    store: MeshStateStore,
    chunk_hash: str,
    *,
    paired_project_ids: Sequence[str],
    state_dir: Path | None = None,
) -> bytes:
    """Return CAS-verified chunk bytes if authorized for *paired_project_ids*, materializing lazily from live workspace."""
    ch = str(chunk_hash or "").strip().lower()
    if not _CHUNK_HASH_RE.fullmatch(ch):
        raise ValueError("invalid chunk_hash")
    pids = [str(p).strip() for p in paired_project_ids if str(p).strip()]
    if not pids:
        raise FileNotFoundError(f"chunk not found: {ch}")

    if store.chunk_belongs_to_projects(ch, pids):
        try:
            return read_verified_chunk(ch, state_dir=state_dir)
        except FileNotFoundError:
            pass

    for pid in pids:
        try:
            _proj, root = _resolve_local_project_root(store, pid)
            snap = compute_workspace_merkle(root, project_id=pid)
        except Exception:
            continue
        match_rel = next((rel for rel, ent in snap.files.items() if ent.sha256 == ch), None)
        if not match_rel:
            # Also materialize large files (> 256 KiB) lazily when a peer requests one of their FastCDC sub-chunks.
            for rel, ent in snap.files.items():
                if ent.byte_size <= _CDC_THRESHOLD_BYTES:
                    continue
                try:
                    tpath = _sync_path(root, rel)
                    if not tpath.is_file() or tpath.is_symlink():
                        continue
                    store_file_content_cas(tpath.read_bytes(), store=store, state_dir=state_dir, project_id=pid)
                    if store.chunk_belongs_to_projects(ch, [pid]):
                        return read_verified_chunk(ch, state_dir=state_dir)
                except (OSError, ValueError, FileNotFoundError):
                    continue
            continue
        try:
            target = _sync_path(root, match_rel)
            if not target.is_file() or target.is_symlink():
                continue
            raw = target.read_bytes()
        except OSError:
            continue
        if len(raw) > _MAX_SINGLE_CHUNK_BYTES or hashlib.sha256(raw).hexdigest() != ch:
            continue
        store_chunk(raw, store=store, state_dir=state_dir, project_id=pid)
        return raw
    raise FileNotFoundError(f"chunk not found: {ch}")


def _sync_path(root: Path, rel_path: str, *, allow_missing_leaf: bool = False) -> Path:
    """The file a snapshot names ``rel_path``, with every space of that name."""
    return _resolve_confined_path(root, rel_path, allow_missing_leaf=allow_missing_leaf, exact=True)


def _refused_name(rel_path: str) -> str | None:
    """Why this computer cannot hold the file a peer names ``rel_path``, or ``None``."""
    if os.name == "nt" and "\\" in rel_path:
        return f"Windows does not allow the file name {rel_path!r}"
    return _refused_by_windows(rel_path)


def _held_under_another_name(
    root: Path, rel_path: str, deletes: set[str], synced: Callable[[], set[str]],
) -> str | None:
    """Why writing ``rel_path`` would replace a file with a different name, or ``None``.

    Windows opens ``readme.md`` for ``README.md`` and ``Docs`` for ``docs``. A
    file or folder whose files the same step deletes (``deletes``) is being
    renamed; a folder gets its new name here, a file gets it from the write.
    ``synced`` answers the files of the workspace: one that no sync knows, such
    as an ignored one, goes along with its folder.
    """
    if os.name != "nt":
        return None
    _sync_path(root, rel_path, allow_missing_leaf=True)  # Refuses a path that leads out of the folder.
    cur, parts = root, Path(rel_path).parts
    for idx, part in enumerate(parts):
        cur = cur / part
        if not cur.exists() or cur.is_symlink() or is_directory_link(cur):
            return None
        on_disk = cur.with_name(Path(os.path.realpath(cur)).name)
        if on_disk.name == part:
            continue
        kept = on_disk.relative_to(root).as_posix()
        is_folder = idx < len(parts) - 1 and cur.is_dir()
        files = [name for name in synced() if name.startswith(kept + "/")] if is_folder else [kept]
        if not deletes.issuperset(files):
            return f"Windows cannot hold {rel_path!r} beside {kept!r}, which has the same name to it"
        if is_folder:
            os.rename(on_disk, cur)
    return None


def _write_confined_bytes(project_root: Path, rel_path: str, data: bytes) -> Path:
    target = _sync_path(project_root, rel_path, allow_missing_leaf=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".sync_{target.name}_{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_bytes(data)
    replace_file(tmp, target)
    return target


def _conflict_copy_rel(rel_path: str, peer_node_id: str, lamport_ts: int) -> str:
    p = Path(rel_path)
    tag = re.sub(r"[^A-Za-z0-9_-]", "", peer_node_id)[:8] or "peer"
    new_name = f"{p.stem}.conflict-{tag}-{lamport_ts}{p.suffix}"
    return str(p.with_name(new_name).as_posix())


def _base_manifest_key(pair_id: str) -> str:
    return f"pair_base:{pair_id}"


_REFUSED_NAMESPACE = "mesh_sync_refused"


def refused_sync_files(store: MeshStateStore) -> dict[str, dict[str, str]]:
    """By pair id, the files one of the two computers cannot hold: ``{path: reason}``.

    They are on one computer only and belong to no baseline, so their absence
    on the other one never reads as a deletion.
    """
    return {
        entry.key.removeprefix("pair_refused:"): dict(entry.value)
        for entry in store.list_crdt(namespace=_REFUSED_NAMESPACE)
        if isinstance(entry.value, dict)
    }


def _record_refused_files(store: MeshStateStore, pair_id: str, refused: Mapping[str, str]) -> None:
    if refused_sync_files(store).get(pair_id, {}) == dict(refused):
        return
    store.put_crdt(_REFUSED_NAMESPACE, f"pair_refused:{pair_id}", dict(refused))
    for rel, reason in refused.items():
        _log.warning("workspace sync %s leaves out %r: %s", pair_id, rel, reason)


def _json_answer(resp: Any) -> Any:
    return resp.json() if resp.content and "json" in (resp.headers.get("content-type") or "") else {}


def _refused_by_peer(answer: Any, sent: Sequence[str]) -> dict[str, str]:
    """The files of ``sent`` that a peer's answer to /sync/apply names as refused."""
    applied = answer.get("applied") if isinstance(answer, dict) else None
    refused = applied.get("refused") if isinstance(applied, dict) else None
    if not isinstance(refused, dict):
        return {}
    return {rel: str(refused[rel])[:500] for rel in sent if rel in refused}


def _synced_status(conflict_count: int, refused: Mapping[str, str]) -> str:
    if conflict_count > 0:
        return "conflict"
    return "incomplete" if refused else "synced"


def _resolve_apply_item_bytes(
    item: Mapping[str, Any],
    *,
    state_dir: Path | None = None,
) -> tuple[str, bytes]:
    ch = str(item.get("sha256") or "").strip().lower()
    raw = item.get("raw_bytes")
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
        if hashlib.sha256(data).hexdigest() != ch:
            raise ValueError(f"hash mismatch while applying {item.get('rel_path')}")
        return ch, data
    cdc_list = item.get("cdc_chunks")
    if isinstance(cdc_list, list) and cdc_list:
        data = reassemble_cdc_chunks(
            [str(x) for x in cdc_list],
            lambda sub_h: read_verified_chunk(sub_h, state_dir=state_dir),
            expected_file_sha256=ch,
        )
        return ch, data
    data = read_verified_file_or_cdc(ch, state_dir=state_dir)
    if hashlib.sha256(data).hexdigest() != ch:
        raise ValueError(f"hash mismatch while applying {item.get('rel_path')}")
    return ch, data


def apply_remote_sync_items(
    project_root: Path,
    *,
    peer_node_id: str,
    lamport_ts: int,
    writes: list[dict[str, Any]],
    deletes: list[str] = (),
    conflicts: list[dict[str, Any]] = (),
    state_dir: Path | None = None,
    project_id: str | None = None,
    enforce_leases: bool = True,
    fencing_tokens: Mapping[str, int] | None = None,
    reports_refused: bool = False,
) -> dict[str, Any]:
    """Confined atomic apply of pulled files, deletions, and deterministic conflict copies.

    A file this computer cannot hold is left out and named in ``refused`` with
    the reason. The computer that sent it must keep it out of its baseline: it
    would read the missing file as a deletion and delete its own. A sender
    that does not say it does (``reports_refused``) gets a ``PermissionError``.
    """
    applied_writes: list[str] = []
    applied_deletes: list[str] = []
    conflict_files: list[str] = []
    lease_deferred: list[str] = []
    refused: dict[str, str] = {}
    going = {str(rel) for rel in deletes}
    at_start: set[str] | None = None
    any_mutated = False
    hub = None
    if project_id and enforce_leases:
        from openprogram.operations.mesh.continuity import get_mesh_continuity_hub

        hub = get_mesh_continuity_hub()
    tok_map = dict(fencing_tokens or {})

    def _synced() -> set[str]:
        nonlocal at_start
        if at_start is None:
            at_start = set(compute_workspace_merkle(project_root, project_id=project_id or "default").files)
        return at_start.union(applied_writes, conflict_files)

    def _refuse(rel: str) -> bool:
        reason = _refused_name(rel) or _held_under_another_name(project_root, rel, going, _synced)
        if reason is None:
            return False
        if not reports_refused:
            raise PermissionError(reason)
        refused[rel] = reason
        return True

    try:
        for item in writes:
            rel = str(item.get("rel_path") or "")
            ch = str(item.get("sha256") or "").strip().lower()
            if not rel.strip() or not ch or _refuse(rel):
                continue
            _, data = _resolve_apply_item_bytes(item, state_dir=state_dir)
            if hub is not None and project_id:
                allowed, _conflict = hub.check_resource_write_allowed(
                    project_id,
                    rel,
                    peer_node_id,
                    fencing_token=tok_map.get(rel),
                )
                if not allowed:
                    conflict_rel = _conflict_copy_rel(rel, peer_node_id, lamport_ts)
                    record_suppressed_sync_paths(project_root, [conflict_rel])
                    any_mutated = True
                    _write_confined_bytes(project_root, conflict_rel, data)
                    conflict_files.append(conflict_rel)
                    lease_deferred.append(rel)
                    continue
            record_suppressed_sync_paths(project_root, [rel])
            any_mutated = True
            _write_confined_bytes(project_root, rel, data)
            applied_writes.append(rel)

        for item in conflicts:
            rel = str(item.get("rel_path") or "")
            ch = str(item.get("sha256") or "").strip().lower()
            if not rel.strip() or not ch or _refuse(rel):
                continue
            _, data = _resolve_apply_item_bytes(item, state_dir=state_dir)
            conflict_rel = _conflict_copy_rel(rel, peer_node_id, lamport_ts)
            record_suppressed_sync_paths(project_root, [conflict_rel])
            any_mutated = True
            _write_confined_bytes(project_root, conflict_rel, data)
            conflict_files.append(conflict_rel)

        written = {rel.casefold(): rel for rel in applied_writes}
        for rel in deletes:
            rel_s = str(rel)
            if _refused_name(rel_s):
                continue
            if hub is not None and project_id:
                allowed, _conflict = hub.check_resource_write_allowed(
                    project_id,
                    rel_s,
                    peer_node_id,
                    fencing_token=tok_map.get(rel_s),
                )
                if not allowed:
                    lease_deferred.append(rel_s)
                    continue
            target = _sync_path(project_root, rel_s, allow_missing_leaf=True)
            if target.exists() and target.is_file() and not target.is_symlink():
                renamed = written.get(rel_s.casefold(), rel_s)
                if renamed != rel_s and target.samefile(_sync_path(project_root, renamed)):
                    # A new case of the same name: the write replaced the file.
                    applied_deletes.append(rel_s)
                    continue
                record_suppressed_sync_paths(project_root, [rel_s])
                any_mutated = True
                target.unlink()
                applied_deletes.append(rel_s)
    finally:
        if any_mutated:
            invalidate_merkle_stat_cache(project_root)

    return {
        "writes": applied_writes,
        "deletes": applied_deletes,
        "conflict_copies": conflict_files,
        "lease_deferred": lease_deferred,
        "refused": refused,
    }


def _leave_out_refused(rem_files: dict[str, str], base_files: dict[str, str], local_files: Mapping[str, Any]) -> dict[str, str]:
    """Take the files this computer cannot hold out of both mappings, and return them with the reason."""
    refused = {rel: reason for rel in rem_files if rel not in local_files and (reason := _refused_name(rel))}
    for rel in refused:
        rem_files.pop(rel)
        base_files.pop(rel, None)
    return refused


def reconcile_local_pair(
    store: MeshStateStore,
    pair_id: str,
    *,
    local_root: Path,
    remote_root: Path | None = None,
    remote_snapshot: Mapping[str, str] | None = None,
    remote_reader: Any = None,
    state_dir: Path | None = None,
    defer_base_commit: bool = False,
) -> dict[str, Any]:
    """Reconcile a local workspace pair with a remote snapshot or local/in-process peer root."""
    pair = store.get_sync_pair(pair_id)
    if pair is None:
        raise KeyError(f"unknown sync pair: {pair_id}")
    proj_id = str(pair["local_project_id"])
    peer_nid = str(pair["peer_node_id"])
    mode = str(pair["mode"])

    local_snap = compute_workspace_merkle(local_root, project_id=proj_id)
    for rel, ent in local_snap.files.items():
        if not store.chunk_belongs_to_projects(ent.sha256, [proj_id]):
            store_file_content_cas((local_root / rel).read_bytes(), store=store, state_dir=state_dir, project_id=proj_id)

    if remote_root is not None:
        rem_snap = compute_workspace_merkle(remote_root, project_id=proj_id)
        rem_files = {k: v.sha256 for k, v in rem_snap.files.items()}
        for rel, ent in rem_snap.files.items():
            if not store.chunk_belongs_to_projects(ent.sha256, [proj_id]):
                store_file_content_cas((remote_root / rel).read_bytes(), store=store, state_dir=state_dir, project_id=proj_id)
    else:
        rem_files = dict(remote_snapshot or {})

    base_entry = next(
        (e for e in store.list_crdt(namespace="mesh_sync_base") if e.key == _base_manifest_key(pair_id)),
        None,
    )
    base_files: dict[str, str] = dict(base_entry.value) if base_entry and isinstance(base_entry.value, dict) else {}
    refused = _leave_out_refused(rem_files, base_files, local_snap.files)
    raw_delta = diff_snapshots(
        {k: v.sha256 for k, v in local_snap.files.items()},
        rem_files,
        base_files,
    )

    lamport = store.get_identity().lamport_clock + 1
    pull_writes: list[dict[str, Any]] = []
    conflict_writes: list[dict[str, Any]] = []
    auto_merged_items: list[tuple[str, str, bytes]] = []
    remaining_conflicts: list[str] = []

    def _try_three_way_text_merge(rel: str, rem_raw: bytes) -> bytes | None:
        base_hash = base_files.get(rel)
        if not base_hash or mode != "bidirectional":
            return None
        try:
            loc_raw = (local_root / rel).read_bytes()
            base_raw = read_verified_file_or_cdc(base_hash, state_dir=state_dir)
        except (OSError, ValueError, FileNotFoundError):
            return None
        if (
            len(loc_raw) > _MAX_AUTO_MERGE_BYTES
            or len(rem_raw) > _MAX_AUTO_MERGE_BYTES
            or len(base_raw) > _MAX_AUTO_MERGE_BYTES
            or b"\x00" in loc_raw
            or b"\x00" in rem_raw
            or b"\x00" in base_raw
        ):
            return None
        try:
            base_txt = base_raw.decode("utf-8")
            loc_txt = loc_raw.decode("utf-8")
            rem_txt = rem_raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
        clean, merged_txt = merge3_text(base_txt, loc_txt, rem_txt)
        if not clean:
            return None
        merged_bytes = merged_txt.encode("utf-8")
        store_file_content_cas(merged_bytes, store=store, state_dir=state_dir, project_id=proj_id)
        return merged_bytes

    if mode in {"bidirectional", "pull_only"}:
        for p in raw_delta.pull_paths:
            ch = rem_files[p]
            raw = remote_reader(p) if callable(remote_reader) else read_verified_file_or_cdc(ch, state_dir=state_dir)
            pull_writes.append({"rel_path": p, "sha256": ch, "raw_bytes": raw})
        for p in raw_delta.conflict_paths:
            ch = rem_files.get(p)
            if not ch:
                remaining_conflicts.append(p)
                continue
            raw = remote_reader(p) if callable(remote_reader) else read_verified_file_or_cdc(ch, state_dir=state_dir)
            merged_bytes = _try_three_way_text_merge(p, raw)
            if merged_bytes is not None:
                merged_sha = hashlib.sha256(merged_bytes).hexdigest()
                pull_writes.append({"rel_path": p, "sha256": merged_sha, "raw_bytes": merged_bytes})
                auto_merged_items.append((p, merged_sha, merged_bytes))
            else:
                remaining_conflicts.append(p)
                conflict_writes.append({"rel_path": p, "sha256": ch, "raw_bytes": raw})
    else:
        remaining_conflicts = list(raw_delta.conflict_paths)

    auto_merged_paths = tuple(item[0] for item in auto_merged_items)
    delta = SyncDelta(
        push_paths=tuple(dict.fromkeys([*raw_delta.push_paths, *auto_merged_paths])),
        pull_paths=tuple(dict.fromkeys([*raw_delta.pull_paths, *auto_merged_paths])),
        delete_local_paths=raw_delta.delete_local_paths,
        delete_remote_paths=raw_delta.delete_remote_paths,
        conflict_paths=tuple(remaining_conflicts),
    )

    local_res = apply_remote_sync_items(
        local_root,
        peer_node_id=peer_nid,
        lamport_ts=lamport,
        writes=pull_writes,
        deletes=list(delta.delete_local_paths) if mode == "bidirectional" else [],
        conflicts=conflict_writes,
        state_dir=state_dir,
        project_id=proj_id,
        reports_refused=True,
    )
    if mode == "push_only":
        refused = {}
    refused.update(local_res["refused"])

    remote_applied: dict[str, Any] = {"writes": [], "deletes": [], "conflict_copies": []}
    if remote_root is not None and mode in {"bidirectional", "push_only"}:
        auto_merged_map = {p: (sha, raw) for p, sha, raw in auto_merged_items}
        push_items: list[dict[str, Any]] = []
        for p in delta.push_paths:
            if p in auto_merged_map:
                m_sha, m_raw = auto_merged_map[p]
                push_items.append({"rel_path": p, "sha256": m_sha, "raw_bytes": m_raw})
            else:
                push_items.append(
                    {
                        "rel_path": p,
                        "sha256": local_snap.files[p].sha256,
                        "raw_bytes": (local_root / p).read_bytes(),
                    }
                )
        rem_conflicts = [
            {
                "rel_path": p,
                "sha256": local_snap.files[p].sha256,
                "raw_bytes": (local_root / p).read_bytes(),
            }
            for p in delta.conflict_paths
        ]
        remote_applied = apply_remote_sync_items(
            remote_root,
            peer_node_id=store.get_identity().node_id,
            lamport_ts=lamport,
            writes=push_items,
            deletes=list(delta.delete_remote_paths) if mode == "bidirectional" else [],
            conflicts=rem_conflicts,
            state_dir=state_dir,
            reports_refused=True,
        )
        refused.update(remote_applied["refused"])

    final_local = compute_workspace_merkle(local_root, project_id=proj_id)
    if not defer_base_commit:
        _record_refused_files(store, pair_id, refused)
        new_base = {k: v.sha256 for k, v in final_local.files.items() if k not in refused}
        if not delta.conflict_paths:
            store.put_crdt("mesh_sync_base", _base_manifest_key(pair_id), new_base)
        updated = store.update_sync_pair_state(
            pair_id,
            merkle_root_hash=final_local.merkle_root,
            last_synced_lamport=lamport,
            status=_synced_status(len(delta.conflict_paths), refused),
            conflict_count=len(delta.conflict_paths),
        )
    else:
        updated = store.update_sync_pair_state(
            pair_id,
            merkle_root_hash=final_local.merkle_root,
            last_synced_lamport=lamport,
            status="pending_remote",
            conflict_count=len(delta.conflict_paths),
        )
    done = delta.to_dict()
    for paths in ("push_paths", "pull_paths"):
        done[paths] = [p for p in done[paths] if p not in refused]
    event = {
        "type": "sync.reconciled",
        "pair_id": pair_id,
        "project_id": proj_id,
        "peer_node_id": peer_nid,
        "merkle_root": final_local.merkle_root,
        "delta": done,
        "auto_merged_paths": list(auto_merged_paths),
        "local_applied": local_res,
        "remote_applied": remote_applied,
        "refused_files": refused,
        "lamport_ts": lamport,
        "ts": time.time(),
    }
    if not defer_base_commit:
        _publish_sync_event(event)
    return {"pair": updated, **event}


def commit_sync_pair_base(
    store: MeshStateStore,
    pair_id: str,
    *,
    local_root: Path,
    project_id: str,
    lamport: int,
    conflict_count: int = 0,
    refused: Mapping[str, str] | None = None,
) -> dict[str, Any] | None:
    """Persist baseline Merkle manifest only after remote peer /sync/apply succeeds.

    ``refused`` names the files one of the two computers cannot hold.
    """
    refused = refused or {}
    _record_refused_files(store, pair_id, refused)
    final_local = compute_workspace_merkle(local_root, project_id=project_id)
    if conflict_count == 0:
        new_base = {k: v.sha256 for k, v in final_local.files.items() if k not in refused}
        store.put_crdt("mesh_sync_base", _base_manifest_key(pair_id), new_base)
    updated = store.update_sync_pair_state(
        pair_id,
        merkle_root_hash=final_local.merkle_root,
        last_synced_lamport=lamport,
        status=_synced_status(conflict_count, refused),
        conflict_count=conflict_count,
    )
    _publish_sync_event({
        "type": "sync.reconciled",
        "pair_id": pair_id,
        "project_id": project_id,
        "merkle_root": final_local.merkle_root,
        "conflict_count": conflict_count,
        "refused_files": dict(refused),
        "ts": time.time(),
    })
    return updated


_CONFLICT_FILE_RE = re.compile(
    r"^(?P<stem>.+)\.conflict-(?P<peer>[A-Za-z0-9_-]{1,16})-(?P<lamport>\d+)(?P<ext>\.[^./\\]+)?$"
)


def list_sync_conflicts(
    store: MeshStateStore,
    pair_id: str,
    *,
    local_root: Path,
) -> list[dict[str, Any]]:
    """List unresolved ``.conflict-<peer>-<lamport>`` artifacts inside ``local_root`` for ``pair_id``."""
    pair = store.get_sync_pair(pair_id)
    if pair is None:
        raise KeyError(f"unknown sync pair: {pair_id}")
    root_res = local_root.resolve()
    conflicts: list[dict[str, Any]] = []
    if not root_res.is_dir():
        return conflicts
    for cur, dirs, files in walk(root_res):
        dirs[:] = sorted(d for d in dirs if d not in {".git", "__pycache__", "node_modules", ".venv"})
        for fname in sorted(files):
            m = _CONFLICT_FILE_RE.match(fname)
            if not m:
                continue
            fpath = Path(cur) / fname
            if fpath.is_symlink():
                continue
            try:
                conf_rel = fpath.resolve().relative_to(root_res).as_posix()
            except ValueError:
                continue
            orig_name = f"{m.group('stem')}{m.group('ext') or ''}"
            orig_path = Path(cur) / orig_name
            try:
                orig_rel = orig_path.resolve().relative_to(root_res).as_posix()
            except ValueError:
                continue
            local_exists = orig_path.is_file() and not orig_path.is_symlink()
            local_sha = hashlib.sha256(orig_path.read_bytes()).hexdigest() if local_exists else ""
            conf_bytes = fpath.read_bytes()
            conflicts.append({
                "pair_id": pair_id,
                "rel_path": orig_rel,
                "conflict_rel": conf_rel,
                "peer_tag": m.group("peer"),
                "lamport_ts": int(m.group("lamport")),
                "local_exists": local_exists,
                "local_sha256": local_sha,
                "conflict_sha256": hashlib.sha256(conf_bytes).hexdigest(),
                "size_bytes": len(conf_bytes),
            })
    return conflicts


def diff_sync_conflict(
    store: MeshStateStore,
    pair_id: str,
    rel_path: str,
    *,
    local_root: Path,
    conflict_rel: str | None = None,
) -> dict[str, Any]:
    """Build a unified diff between the local file at ``rel_path`` and its remote conflict copy."""
    all_c = [c for c in list_sync_conflicts(store, pair_id, local_root=local_root) if c["rel_path"] == rel_path]
    if conflict_rel is not None:
        all_c = [c for c in all_c if c["conflict_rel"] == conflict_rel]
    if not all_c:
        raise FileNotFoundError(f"no conflict copy found for {rel_path!r}")
    chosen = sorted(all_c, key=lambda x: int(x["lamport_ts"]), reverse=True)[0]
    conf_path = _sync_path(local_root, chosen["conflict_rel"], allow_missing_leaf=False)
    local_path = _sync_path(local_root, rel_path, allow_missing_leaf=True)
    conf_bytes = conf_path.read_bytes()[:2_097_152]
    local_bytes = local_path.read_bytes()[:2_097_152] if local_path.is_file() else b""
    local_txt = local_bytes.decode("utf-8", errors="replace")
    conf_txt = conf_bytes.decode("utf-8", errors="replace")
    udiff = "".join(
        difflib.unified_diff(
            local_txt.splitlines(keepends=True),
            conf_txt.splitlines(keepends=True),
            fromfile=f"local/{rel_path}",
            tofile=f"remote/{chosen['conflict_rel']}",
        )
    )
    return {
        "pair_id": pair_id,
        "rel_path": rel_path,
        "conflict_rel": chosen["conflict_rel"],
        "lamport_ts": chosen["lamport_ts"],
        "local_text": local_txt,
        "remote_text": conf_txt,
        "unified_diff": udiff,
    }


def resolve_sync_conflict(
    store: MeshStateStore,
    pair_id: str,
    rel_path: str,
    *,
    local_root: Path,
    resolution: str,
    conflict_rel: str | None = None,
    custom_content: str | None = None,
) -> dict[str, Any]:
    """Resolve a conflicted file (``accept_local``, ``accept_remote``, or ``custom``).

    The next sync sends the chosen content to the peer.
    """
    pair = store.get_sync_pair(pair_id)
    if pair is None:
        raise KeyError(f"unknown sync pair: {pair_id}")
    mode = str(resolution or "").strip().lower()
    if mode not in {"accept_local", "accept_remote", "custom"}:
        raise ValueError(f"unsupported conflict resolution mode: {resolution!r}")
    if mode == "custom" and custom_content is None:
        raise ValueError("custom_content is required when resolution='custom'")

    all_c = [c for c in list_sync_conflicts(store, pair_id, local_root=local_root) if c["rel_path"] == rel_path]
    if conflict_rel is not None:
        all_c = [c for c in all_c if c["conflict_rel"] == conflict_rel]
    if not all_c:
        raise FileNotFoundError(f"no conflict copy found for {rel_path!r}")
    target_conf = sorted(all_c, key=lambda x: int(x["lamport_ts"]), reverse=True)[0]
    conf_path = _sync_path(local_root, target_conf["conflict_rel"], allow_missing_leaf=False)

    if mode == "accept_remote":
        chosen_bytes = conf_path.read_bytes()
        record_suppressed_sync_paths(local_root, [rel_path])
        _write_confined_bytes(local_root, rel_path, chosen_bytes)
    elif mode == "custom":
        chosen_bytes = str(custom_content or "").encode("utf-8")
        record_suppressed_sync_paths(local_root, [rel_path])
        _write_confined_bytes(local_root, rel_path, chosen_bytes)

    removed_copies: list[str] = []
    for c_item in all_c:
        c_p = _sync_path(local_root, c_item["conflict_rel"], allow_missing_leaf=True)
        if c_p.is_file() and not c_p.is_symlink():
            record_suppressed_sync_paths(local_root, [c_item["conflict_rel"]])
            c_p.unlink()
            removed_copies.append(c_item["conflict_rel"])
    invalidate_merkle_stat_cache(local_root)

    remaining = list_sync_conflicts(store, pair_id, local_root=local_root)
    # The peer still holds the version of the conflict copy. With that version as
    # the baseline of this one file, the next sync sends the chosen content; no
    # other file is taken as synced.
    key = _base_manifest_key(pair_id)
    base = next((e.value for e in store.list_crdt(namespace="mesh_sync_base") if e.key == key), None)
    base = dict(base) if isinstance(base, dict) else {}
    store.put_crdt("mesh_sync_base", key, {**base, rel_path: target_conf["conflict_sha256"]})
    project_id = str(pair["local_project_id"])
    merkle_root = compute_workspace_merkle(local_root, project_id=project_id).merkle_root
    store.update_sync_pair_state(
        pair_id,
        merkle_root_hash=merkle_root,
        status="conflict" if remaining else "pending_remote",
        conflict_count=len(remaining),
    )
    _publish_sync_event({
        "type": "sync.reconciled",
        "pair_id": pair_id,
        "project_id": project_id,
        "merkle_root": merkle_root,
        "conflict_count": len(remaining),
        "ts": time.time(),
    })
    return {
        "pair_id": pair_id,
        "rel_path": rel_path,
        "resolution": mode,
        "removed_conflict_copies": removed_copies,
        "remaining_conflicts": len(remaining),
    }


async def reconcile_sync_pair_remote(
    coord: Any,
    pair_id: str,
    *,
    timeout_s: float = 20.0,
    queue_if_offline: bool = False,
) -> dict[str, Any]:
    """Reconcile a paired project workspace via Merkle delta-first sync (HTTP + E2EE relay RPC)."""
    st = coord.store()
    pair = await asyncio.to_thread(st.get_sync_pair, pair_id)
    if pair is None:
        raise FileNotFoundError("pair_not_found")
    pid = str(pair["local_project_id"])
    peer_nid = str(pair["peer_node_id"])
    mode = str(pair["mode"])
    _proj, local_root = await asyncio.to_thread(_resolve_local_project_root, st, pid)

    peer = await asyncio.to_thread(st.get_peer, peer_nid)
    if peer is None or peer.status == "revoked" or await asyncio.to_thread(st.is_revoked, peer_nid):
        raise FileNotFoundError("peer_not_found")
    route = (peer.active_route or (peer.routes[0] if peer.routes else None)) if peer.outbound_token else None
    relay_rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
    if not route and relay_rpc is None:
        if queue_if_offline:
            obx = await asyncio.to_thread(
                st.enqueue_outbox,
                peer_nid,
                f"sync:{pair_id}",
                f"ws_delta:{pair_id}:{int(time.time())}",
                {"pair_id": pair_id, "project_id": pid},
                op_kind="workspace_delta",
            )
            return {"status": "queued", "pair_id": pair_id, "outbox": obx}
        raise MeshSyncError("peer_unreachable", status_code=502)
    if route and getattr(coord, "_transport_resolver", None) is None:
        await asyncio.to_thread(_assert_safe_sync_route_dns, route)

    try:
        async with _pair_lock(pair_id):
            return await _reconcile_sync_pair_remote_locked(
                coord,
                st,
                pair_id=pair_id,
                pid=pid,
                peer_nid=peer_nid,
                mode=mode,
                local_root=local_root,
                peer=peer,
                route=route,
                relay_rpc=relay_rpc,
                timeout_s=timeout_s,
            )
    except (MeshSyncError, ConnectionError, OSError):
        if not queue_if_offline:
            raise
        obx = await asyncio.to_thread(
            st.enqueue_outbox,
            peer_nid,
            f"sync:{pair_id}",
            f"ws_delta:{pair_id}:{int(time.time())}",
            {"pair_id": pair_id, "project_id": pid},
            op_kind="workspace_delta",
        )
        return {"status": "queued", "pair_id": pair_id, "outbox": obx}


def build_snapshot_with_cdc(
    store: MeshStateStore,
    root: Path,
    *,
    project_id: str = "default",
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Build snapshot dict and attach FastCDC sub-chunk manifests for files > ``_CDC_THRESHOLD_BYTES``."""
    snap = compute_workspace_merkle(root, project_id=project_id)
    snap_dict = snap.to_dict()
    files_map = snap_dict.get("files")
    if not isinstance(files_map, dict):
        return snap_dict
    for rel, ent in snap.files.items():
        if ent.byte_size <= _CDC_THRESHOLD_BYTES:
            continue
        meta = files_map.get(rel)
        if not isinstance(meta, dict):
            continue
        try:
            tpath = _sync_path(root, rel)
            if not tpath.is_file() or tpath.is_symlink():
                continue
            cas_info = store_file_content_cas(
                tpath.read_bytes(),
                store=store,
                state_dir=state_dir,
                project_id=project_id,
            )
            if cas_info.get("cdc_chunks"):
                meta["cdc_chunks"] = list(cas_info["cdc_chunks"])
        except (OSError, ValueError):
            continue
    return snap_dict


def find_missing_project_chunks(
    store: MeshStateStore,
    project_id: str,
    candidate_hashes: Sequence[str],
    *,
    state_dir: Path | None = None,
) -> list[str]:
    """Return subset of validated SHA-256 hashes not yet stored/readable for *project_id*."""
    missing: list[str] = []
    seen: set[str] = set()
    for raw_ch in candidate_hashes[:4096]:
        ch = str(raw_ch or "").strip().lower()
        if not _CHUNK_HASH_RE.fullmatch(ch) or ch in seen:
            continue
        seen.add(ch)
        if not store.chunk_belongs_to_projects(ch, [project_id]):
            missing.append(ch)
            continue
        try:
            read_verified_chunk(ch, state_dir=state_dir)
        except (FileNotFoundError, ValueError):
            missing.append(ch)
    return missing


async def fetch_chunk_via_relay_rpc(
    relay_rpc: Any,
    peer_nid: str,
    chunk_hash: str,
    *,
    timeout_s: float = 20.0,
) -> bytes:
    """Fetch and digest-verify a CAS chunk over E2EE P2P/relay RPC, streaming large blobs."""
    clean_hash = str(chunk_hash or "").strip().lower()
    if not _CHUNK_HASH_RE.fullmatch(clean_hash):
        raise MeshSyncError(f"invalid remote chunk hash: {chunk_hash!r}", status_code=400)
    quoted_peer = quote(peer_nid, safe="")
    path = f"/api/mesh/nodes/{quoted_peer}/sync/chunks/{clean_hash}"
    st_code, payload = await relay_rpc.call_peer(peer_nid, "GET", path, None, timeout_s=timeout_s)
    if st_code == 200 and isinstance(payload.get("content_b64"), str):
        try:
            raw_chunk = base64.b64decode(payload["content_b64"].encode("ascii"), validate=True)
        except (ValueError, binascii.Error) as exc:
            raise MeshSyncError("invalid base64 in remote relay chunk", status_code=502) from exc
        if len(raw_chunk) > _MAX_SINGLE_CHUNK_BYTES:
            raise MeshSyncError("remote relay chunk exceeds max single chunk size", status_code=413)
        if hashlib.sha256(raw_chunk).hexdigest() != clean_hash:
            raise MeshSyncError("remote relay chunk digest mismatch", status_code=502)
        return raw_chunk
    if st_code == 200 and payload.get("stream_required") is True:
        buf = bytearray()
        stream_errors: list[str] = []
        expected_total: int | None = None

        async def _on_frame(frame: dict[str, Any]) -> None:
            nonlocal expected_total
            if stream_errors:
                return
            frame_total = frame.get("total_size")
            if frame_total is not None:
                if (
                    not isinstance(frame_total, int)
                    or isinstance(frame_total, bool)
                    or frame_total < 0
                    or frame_total > _MAX_SINGLE_CHUNK_BYTES
                ):
                    stream_errors.append("invalid stream total_size")
                    return
                if expected_total is None:
                    expected_total = frame_total
                elif frame_total != expected_total:
                    stream_errors.append("inconsistent stream total_size")
                    return
            if bool(frame.get("done")):
                return
            raw_b64 = frame.get("chunk_b64")
            off = frame.get("offset")
            if not isinstance(raw_b64, str) or not isinstance(off, int) or isinstance(off, bool):
                stream_errors.append("malformed stream chunk frame")
                return
            if off != len(buf):
                stream_errors.append("out-of-order stream chunk offset")
                return
            try:
                piece = base64.b64decode(raw_b64.encode("ascii"), validate=True)
            except (ValueError, binascii.Error):
                stream_errors.append("invalid base64 in stream chunk")
                return
            limit = expected_total if expected_total is not None else _MAX_SINGLE_CHUNK_BYTES
            if len(buf) + len(piece) > limit:
                stream_errors.append("remote relay chunk exceeds max single chunk size")
                return
            buf.extend(piece)

        st_stream, _ = await relay_rpc.call_peer_stream(
            peer_nid,
            "POST",
            f"/api/mesh/nodes/{quoted_peer}/sync/chunks/{clean_hash}/stream",
            {},
            on_frame=_on_frame,
            idle_timeout_s=timeout_s,
        )
        if stream_errors:
            err = stream_errors[0]
            raise MeshSyncError(err, status_code=413 if "exceeds max" in err else 502)
        if st_stream != 200:
            raise MeshSyncError(f"remote relay chunk stream failed ({st_stream})", status_code=502)
        raw_stream = bytes(buf)
        if expected_total is not None and len(raw_stream) != expected_total:
            raise MeshSyncError("remote relay chunk size mismatch", status_code=502)
        if hashlib.sha256(raw_stream).hexdigest() != clean_hash:
            raise MeshSyncError("remote relay chunk digest mismatch", status_code=502)
        return raw_stream
    raise MeshSyncError(f"remote relay chunk fetch failed ({st_code})", status_code=502)


async def _try_upload_chunks_via_p2p_stream(
    relay_rpc: Any,
    peer_nid: str,
    project_id: str,
    chunks_by_sha: dict[str, bytes],
    *,
    check_have_fn: Callable[[list[str]], Any] | None = None,
    timeout_s: float = 20.0,
) -> set[str]:
    """Attempt direct P2P SACK/TCP binary stream transfer for large chunks, returning confirmed SHAs."""
    if not chunks_by_sha or relay_rpc is None:
        return set()
    p2p = relay_rpc.get_p2p_transport() if hasattr(relay_rpc, "get_p2p_transport") else None
    p2p_tcp = relay_rpc.get_p2p_tcp_transport() if hasattr(relay_rpc, "get_p2p_tcp_transport") else None
    stream_transport = None
    if p2p is not None and hasattr(p2p, "can_reach_peer") and p2p.can_reach_peer(peer_nid) == "p2p_udp":
        stream_transport = p2p
    elif (
        p2p_tcp is not None
        and hasattr(p2p_tcp, "can_reach_peer")
        and p2p_tcp.can_reach_peer(peer_nid) in {"p2p_tcp", "p2p_tcp_candidate"}
        and hasattr(p2p_tcp, "send_stream_bytes")
    ):
        stream_transport = p2p_tcp
    if stream_transport is None:
        return set()
    streamed: list[str] = []
    for sha, raw in chunks_by_sha.items():
        if len(raw) < _P2P_STREAM_THRESHOLD_BYTES:
            continue
        stream_id = f"cas_put:{sha}:{project_id}"
        if len(stream_id.encode("utf-8")) > 255:
            continue
        try:
            ok = await stream_transport.send_stream_bytes(peer_nid, stream_id, raw, timeout_s=timeout_s)
            if ok:
                streamed.append(sha)
        except Exception:
            continue
    if not streamed or not callable(check_have_fn):
        return set()
    # Brief retry check to confirm async stream handler persisted chunks on the peer before /sync/apply.
    pending = list(streamed)
    confirmed: set[str] = set()
    for _ in range(4):
        still_missing = set(await check_have_fn(pending))
        for h in pending:
            if h not in still_missing:
                confirmed.add(h)
        pending = [h for h in pending if h in still_missing]
        if not pending:
            break
        await asyncio.sleep(0.03)
    return confirmed


async def _upload_chunks_via_parts(
    send_part: Callable[[str, int, int, bytes, bool], Any],
    chunks_by_sha: dict[str, bytes],
) -> None:
    """Upload arbitrary CAS chunks via sequential part uploads."""
    for sha, raw in chunks_by_sha.items():
        total_size = len(raw)
        if total_size == 0:
            st_p, _ = await send_part(sha, 0, 0, b"", True)
            if st_p != 200:
                raise MeshSyncError(f"remote chunk part upload failed ({st_p})", status_code=502)
            continue
        for off in range(0, total_size, _P2P_UPLOAD_SLICE_BYTES):
            piece = raw[off : off + _P2P_UPLOAD_SLICE_BYTES]
            is_last = (off + len(piece)) >= total_size
            st_p, _ = await send_part(sha, off, total_size, piece, is_last)
            if st_p != 200:
                raise MeshSyncError(f"remote chunk part upload failed ({st_p})", status_code=502)


def _prepare_cdc_push_plan(
    raw_items: Sequence[tuple[str, str, bytes]],
) -> tuple[list[dict[str, Any]], dict[str, bytes]]:
    """Convert large files into FastCDC descriptors and collect unique CAS chunks to upload."""
    descriptors: list[dict[str, Any]] = []
    chunks_needed: dict[str, bytes] = {}
    for rel, sha, raw in raw_items:
        if len(raw) <= _CDC_THRESHOLD_BYTES:
            chunks_needed[sha] = raw
            descriptors.append({"rel_path": rel, "sha256": sha, "raw_len": len(raw), "cdc_chunks": None})
        else:
            pieces = fastcdc_chunk_bytes(raw)
            sub_hashes: list[str] = []
            for piece in pieces:
                sub_sha = hashlib.sha256(piece).hexdigest()
                sub_hashes.append(sub_sha)
                chunks_needed.setdefault(sub_sha, piece)
            descriptors.append(
                {"rel_path": rel, "sha256": sha, "raw_len": len(raw), "cdc_chunks": sub_hashes}
            )
    return descriptors, chunks_needed


async def _push_apply_via_relay_rpc(
    relay_rpc: Any,
    peer_nid: str,
    *,
    project_id: str,
    raw_writes: list[tuple[str, str, bytes]],
    raw_conflicts: list[tuple[str, str, bytes]],
    deletes: list[str],
    lamport_ts: int,
    timeout_s: float,
) -> tuple[int, dict[str, Any]]:
    quoted_peer = quote(peer_nid, safe="")
    apply_path = f"/api/mesh/nodes/{quoted_peer}/sync/apply"
    total_raw = sum(len(b) for _, _, b in raw_writes) + sum(len(b) for _, _, b in raw_conflicts)
    if total_raw <= _P2P_INLINE_BATCH_MAX_BYTES:
        return await relay_rpc.call_peer(
            peer_nid,
            "POST",
            apply_path,
            {
                "project_id": project_id,
                "writes": [
                    {
                        "rel_path": rel,
                        "sha256": sha,
                        "content_b64": base64.b64encode(raw).decode("ascii"),
                    }
                    for rel, sha, raw in raw_writes
                ],
                "deletes": deletes,
                "conflicts": [
                    {
                        "rel_path": rel,
                        "sha256": sha,
                        "content_b64": base64.b64encode(raw).decode("ascii"),
                    }
                    for rel, sha, raw in raw_conflicts
                ],
                "lamport_ts": lamport_ts,
                "reports_refused": True,
            },
            timeout_s=timeout_s,
        )

    write_desc, write_chunks = _prepare_cdc_push_plan(raw_writes)
    conf_desc, conf_chunks = _prepare_cdc_push_plan(raw_conflicts)
    all_chunks = {**write_chunks, **conf_chunks}

    missing_set = set(all_chunks.keys())
    if all_chunks:
        have_path = f"/api/mesh/nodes/{quoted_peer}/sync/chunks/have"
        all_keys = list(all_chunks.keys())
        batched_missing: set[str] = set()
        have_supported = True
        for off in range(0, len(all_keys), 4096):
            batch_keys = all_keys[off : off + 4096]
            st_have, have_data = await relay_rpc.call_peer(
                peer_nid,
                "POST",
                have_path,
                {"project_id": project_id, "hashes": batch_keys},
                timeout_s=timeout_s,
            )
            if st_have == 200 and isinstance(have_data.get("missing"), list):
                batched_missing.update(str(h).strip().lower() for h in have_data["missing"])
            else:
                have_supported = False
                break
        if have_supported:
            missing_set = batched_missing

    part_path = f"/api/mesh/nodes/{quoted_peer}/sync/chunks/part"

    async def _send_relay_part(sha: str, off: int, total: int, piece: bytes, is_last: bool) -> tuple[int, dict[str, Any]]:
        return await relay_rpc.call_peer(
            peer_nid,
            "POST",
            part_path,
            {
                "project_id": project_id,
                "sha256": sha,
                "offset": off,
                "total_size": total,
                "chunk_b64": base64.b64encode(piece).decode("ascii"),
                "final": is_last,
            },
            timeout_s=timeout_s,
        )

    async def _check_relay_have(hashes_list: list[str]) -> list[str]:
        if not hashes_list:
            return []
        have_path = f"/api/mesh/nodes/{quoted_peer}/sync/chunks/have"
        miss_out: list[str] = []
        for off in range(0, len(hashes_list), 4096):
            st_h, hd = await relay_rpc.call_peer(
                peer_nid,
                "POST",
                have_path,
                {"project_id": project_id, "hashes": hashes_list[off : off + 4096]},
                timeout_s=timeout_s,
            )
            if st_h != 200 or not isinstance(hd.get("missing"), list):
                return list(hashes_list)
            miss_out.extend(str(h).strip().lower() for h in hd["missing"])
        return miss_out

    to_upload = {h: b for h, b in all_chunks.items() if h in missing_set}
    streamed_ok = await _try_upload_chunks_via_p2p_stream(
        relay_rpc,
        peer_nid,
        project_id,
        to_upload,
        check_have_fn=_check_relay_have,
        timeout_s=timeout_s,
    )
    await _upload_chunks_via_parts(
        _send_relay_part,
        {h: b for h, b in to_upload.items() if h not in streamed_ok},
    )

    def _to_apply_item(desc: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {"rel_path": desc["rel_path"], "sha256": desc["sha256"]}
        if desc["cdc_chunks"]:
            out["cdc_chunks"] = desc["cdc_chunks"]
        return out

    return await relay_rpc.call_peer(
        peer_nid,
        "POST",
        apply_path,
        {
            "project_id": project_id,
            "writes": [_to_apply_item(d) for d in write_desc],
            "deletes": deletes,
            "conflicts": [_to_apply_item(d) for d in conf_desc],
            "lamport_ts": lamport_ts,
            "reports_refused": True,
        },
        timeout_s=timeout_s,
    )


async def _reconcile_sync_pair_remote_locked(
    coord: Any,
    st: MeshStateStore,
    *,
    pair_id: str,
    pid: str,
    peer_nid: str,
    mode: str,
    local_root: Path,
    peer: Any,
    route: str | None,
    relay_rpc: Any,
    timeout_s: float,
) -> dict[str, Any]:
    async def _peer_call(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        if route:
            try:
                async with coord._make_client(route, token=peer.outbound_token, timeout_s=timeout_s) as cli:
                    resp = await cli.request(method, path, json=body)
                data = _json_answer(resp)
                return int(resp.status_code), (data if isinstance(data, dict) else {})
            except httpx.HTTPError:
                if relay_rpc is None:
                    raise MeshSyncError("peer_unreachable", status_code=502)
        if relay_rpc is not None:
            return await relay_rpc.call_peer(peer_nid, method, path, body, timeout_s=timeout_s)
        raise MeshSyncError("peer_unreachable", status_code=502)

    async def _peer_chunk(chunk_hash: str) -> bytes:
        clean_hash = str(chunk_hash or "").strip().lower()
        if not _CHUNK_HASH_RE.fullmatch(clean_hash):
            raise MeshSyncError(f"invalid remote chunk hash: {chunk_hash!r}", status_code=400)
        path = f"/api/mesh/nodes/{quote(peer_nid, safe='')}/sync/chunks/{clean_hash}"
        if route:
            try:
                async with coord._make_client(route, token=peer.outbound_token, timeout_s=timeout_s) as cli:
                    rc = await cli.get(path)
                if rc.status_code == 200:
                    if len(rc.content) > _MAX_SINGLE_CHUNK_BYTES:
                        raise MeshSyncError("remote chunk exceeds max single chunk size", status_code=413)
                    if hashlib.sha256(rc.content).hexdigest() != clean_hash:
                        raise MeshSyncError("remote chunk digest mismatch", status_code=502)
                    return rc.content
                raise MeshSyncError(f"remote chunk fetch failed ({rc.status_code})", status_code=502)
            except httpx.HTTPError:
                if relay_rpc is None:
                    raise MeshSyncError("peer_unreachable", status_code=502)
        if relay_rpc is not None:
            return await fetch_chunk_via_relay_rpc(relay_rpc, peer_nid, clean_hash, timeout_s=timeout_s)
        raise MeshSyncError("peer_unreachable", status_code=502)

    st_snap, snap_data = await _peer_call(
        "POST",
        f"/api/mesh/nodes/{quote(peer_nid, safe='')}/sync/snapshot",
        {"project_id": pid},
    )
    if st_snap != 200:
        raise MeshSyncError(f"remote snapshot failed ({st_snap})", status_code=502)

    rem_files_meta = (snap_data.get("snapshot") or {}).get("files") or {}
    rem_hashes = {k: str(v["sha256"]) for k, v in rem_files_meta.items() if isinstance(v, dict) and v.get("sha256")}

    local_snap = await asyncio.to_thread(compute_workspace_merkle, local_root, project_id=pid)
    base_entries = await asyncio.to_thread(st.list_crdt, namespace="mesh_sync_base")
    base_entry = next((e for e in base_entries if e.key == _base_manifest_key(pair_id)), None)
    base_files = dict(base_entry.value) if base_entry and isinstance(base_entry.value, dict) else {}
    # reconcile_local_pair below reads the unfiltered list and reports what it leaves out.
    held_files = dict(rem_hashes)
    _leave_out_refused(held_files, base_files, local_snap.files)
    pre_delta = diff_snapshots({k: v.sha256 for k, v in local_snap.files.items()}, held_files, base_files)

    raw_cache_hashes: dict[str, str] = {}
    total_cached_bytes = 0
    if mode in {"bidirectional", "pull_only"}:
        for rel in (*pre_delta.pull_paths, *pre_delta.conflict_paths):
            rhash = rem_hashes.get(rel)
            if not rhash:
                continue
            rmeta = rem_files_meta.get(rel) if isinstance(rem_files_meta.get(rel), dict) else {}
            cdc_list = rmeta.get("cdc_chunks") if isinstance(rmeta, dict) else None
            if isinstance(cdc_list, list) and cdc_list:
                assembled_pieces: list[bytes] = []
                for sub_raw in cdc_list:
                    sub_h = str(sub_raw or "").strip().lower()
                    if not _CHUNK_HASH_RE.fullmatch(sub_h):
                        raise MeshSyncError(f"invalid remote CDC sub-chunk hash for {rel}", status_code=502)
                    try:
                        piece = await asyncio.to_thread(read_verified_chunk, sub_h)
                    except FileNotFoundError:
                        piece = await _peer_chunk(sub_h)
                        total_cached_bytes += len(piece)
                        if total_cached_bytes > _MAX_RECONCILE_CACHE_BYTES:
                            raise MeshSyncError("reconcile delta exceeds max memory/transfer budget", status_code=413)
                        await asyncio.to_thread(store_chunk, piece, store=st, project_id=pid)
                    assembled_pieces.append(piece)
                full_bytes = b"".join(assembled_pieces)
                if len(full_bytes) > _MAX_SYNC_FILE_BYTES or hashlib.sha256(full_bytes).hexdigest() != rhash:
                    raise MeshSyncError(f"reassembled remote CDC digest mismatch for {rel}", status_code=502)
                cas_info = await asyncio.to_thread(store_file_content_cas, full_bytes, store=st, project_id=pid)
                raw_cache_hashes[rel] = str(cas_info["file_sha256"])
            else:
                chunk_bytes = await _peer_chunk(rhash)
                total_cached_bytes += len(chunk_bytes)
                if total_cached_bytes > _MAX_RECONCILE_CACHE_BYTES:
                    raise MeshSyncError("reconcile delta exceeds max memory/transfer budget", status_code=413)
                cas_info = await asyncio.to_thread(store_file_content_cas, chunk_bytes, store=st, project_id=pid)
                raw_cache_hashes[rel] = str(cas_info["file_sha256"])

    needs_remote_push = mode in {"bidirectional", "push_only"} and bool(
        pre_delta.push_paths or pre_delta.conflict_paths or pre_delta.delete_remote_paths
    )
    report = await asyncio.to_thread(
        reconcile_local_pair,
        st,
        pair_id,
        local_root=local_root,
        remote_snapshot=rem_hashes,
        remote_reader=lambda rel: read_verified_file_or_cdc(raw_cache_hashes[rel]),
        defer_base_commit=needs_remote_push,
    )
    delta = report["delta"]
    if needs_remote_push:
        raw_writes: list[tuple[str, str, bytes]] = []
        push_budget = 0
        for p in delta["push_paths"]:
            b = await asyncio.to_thread((local_root / p).read_bytes)
            push_budget += len(b)
            if push_budget > _MAX_RECONCILE_CACHE_BYTES:
                raise MeshSyncError("reconcile push exceeds max memory/transfer budget", status_code=413)
            raw_writes.append((p, hashlib.sha256(b).hexdigest(), b))
        raw_conflicts: list[tuple[str, str, bytes]] = []
        for p in delta["conflict_paths"]:
            b = await asyncio.to_thread((local_root / p).read_bytes)
            push_budget += len(b)
            if push_budget > _MAX_RECONCILE_CACHE_BYTES:
                raise MeshSyncError("reconcile push exceeds max memory/transfer budget", status_code=413)
            raw_conflicts.append((p, hashlib.sha256(b).hexdigest(), b))
        remote_deletes = list(delta["delete_remote_paths"]) if mode == "bidirectional" else []

        apply_code = 0
        apply_answer: Any = {}
        if route:
            total_push_raw = sum(len(b) for _, _, b in (*raw_writes, *raw_conflicts))
            has_large = any(len(b) > _MAX_SINGLE_CHUNK_BYTES for _, _, b in (*raw_writes, *raw_conflicts))
            has_cdc = any(len(b) > _CDC_THRESHOLD_BYTES for _, _, b in (*raw_writes, *raw_conflicts))
            try:
                async with coord._make_client(route, token=peer.outbound_token, timeout_s=timeout_s) as cli:
                    if not has_cdc and not has_large and total_push_raw <= (8 * 1024 * 1024):
                        push_writes = [
                            {
                                "rel_path": p,
                                "sha256": sha,
                                "content_b64": base64.b64encode(b).decode("ascii"),
                            }
                            for p, sha, b in raw_writes
                        ]
                        push_conflicts = [
                            {
                                "rel_path": p,
                                "sha256": sha,
                                "content_b64": base64.b64encode(b).decode("ascii"),
                            }
                            for p, sha, b in raw_conflicts
                        ]
                        resp = await cli.request(
                            "POST",
                            f"/api/mesh/nodes/{quote(peer_nid, safe='')}/sync/apply",
                            json={
                                "project_id": pid,
                                "writes": push_writes,
                                "deletes": remote_deletes,
                                "conflicts": push_conflicts,
                                "lamport_ts": report["lamport_ts"],
                                "reports_refused": True,
                            },
                        )
                        apply_code = int(resp.status_code)
                        apply_answer = _json_answer(resp)
                    else:
                        write_desc, write_chunks = _prepare_cdc_push_plan(raw_writes)
                        conf_desc, conf_chunks = _prepare_cdc_push_plan(raw_conflicts)
                        all_chunks = {**write_chunks, **conf_chunks}
                        missing_set = set(all_chunks.keys())
                        if all_chunks:
                            all_keys = list(all_chunks.keys())
                            batched_missing: set[str] = set()
                            have_ok = True
                            for off in range(0, len(all_keys), 4096):
                                r_have = await cli.post(
                                    f"/api/mesh/nodes/{quote(peer_nid, safe='')}/sync/chunks/have",
                                    json={"project_id": pid, "hashes": all_keys[off : off + 4096]},
                                )
                                if r_have.status_code == 200:
                                    hdata = r_have.json() if r_have.content else {}
                                    if isinstance(hdata, dict) and isinstance(hdata.get("missing"), list):
                                        batched_missing.update(str(h).strip().lower() for h in hdata["missing"])
                                    else:
                                        have_ok = False
                                        break
                                else:
                                    have_ok = False
                                    break
                            if have_ok:
                                missing_set = batched_missing

                        part_http_path = f"/api/mesh/nodes/{quote(peer_nid, safe='')}/sync/chunks/part"

                        async def _send_http_part(sha: str, off: int, total: int, piece: bytes, is_last: bool) -> tuple[int, dict[str, Any]]:
                            rp = await cli.post(
                                part_http_path,
                                json={
                                    "project_id": pid,
                                    "sha256": sha,
                                    "offset": off,
                                    "total_size": total,
                                    "chunk_b64": base64.b64encode(piece).decode("ascii"),
                                    "final": is_last,
                                },
                            )
                            pdata = rp.json() if rp.content and "json" in (rp.headers.get("content-type") or "") else {}
                            return int(rp.status_code), (pdata if isinstance(pdata, dict) else {})

                        async def _check_http_have(hashes_list: list[str]) -> list[str]:
                            if not hashes_list:
                                return []
                            miss_out: list[str] = []
                            for off in range(0, len(hashes_list), 4096):
                                rh = await cli.post(
                                    f"/api/mesh/nodes/{quote(peer_nid, safe='')}/sync/chunks/have",
                                    json={"project_id": pid, "hashes": hashes_list[off : off + 4096]},
                                )
                                hdata2 = rh.json() if rh.content else {}
                                if rh.status_code != 200 or not isinstance(hdata2, dict) or not isinstance(hdata2.get("missing"), list):
                                    return list(hashes_list)
                                miss_out.extend(str(h).strip().lower() for h in hdata2["missing"])
                            return miss_out

                        to_upload_http = {h: b for h, b in all_chunks.items() if h in missing_set}
                        streamed_ok_http = await _try_upload_chunks_via_p2p_stream(
                            relay_rpc,
                            peer_nid,
                            pid,
                            to_upload_http,
                            check_have_fn=_check_http_have,
                            timeout_s=timeout_s,
                        )
                        await _upload_chunks_via_parts(
                            _send_http_part,
                            {h: b for h, b in to_upload_http.items() if h not in streamed_ok_http},
                        )

                        def _to_http_item(desc: dict[str, Any]) -> dict[str, Any]:
                            out: dict[str, Any] = {"rel_path": desc["rel_path"], "sha256": desc["sha256"]}
                            if desc["cdc_chunks"]:
                                out["cdc_chunks"] = desc["cdc_chunks"]
                            return out

                        resp = await cli.request(
                            "POST",
                            f"/api/mesh/nodes/{quote(peer_nid, safe='')}/sync/apply",
                            json={
                                "project_id": pid,
                                "writes": [_to_http_item(d) for d in write_desc],
                                "deletes": remote_deletes,
                                "conflicts": [_to_http_item(d) for d in conf_desc],
                                "lamport_ts": report["lamport_ts"],
                                "reports_refused": True,
                            },
                        )
                        apply_code = int(resp.status_code)
                        apply_answer = _json_answer(resp)
            except (httpx.HTTPError, MeshSyncError):
                if relay_rpc is None:
                    raise MeshSyncError("peer_unreachable", status_code=502)
                apply_code = 0
        if apply_code == 0:
            if relay_rpc is None:
                raise MeshSyncError("peer_unreachable", status_code=502)
            apply_code, apply_answer = await _push_apply_via_relay_rpc(
                relay_rpc,
                peer_nid,
                project_id=pid,
                raw_writes=raw_writes,
                raw_conflicts=raw_conflicts,
                deletes=remote_deletes,
                lamport_ts=int(report["lamport_ts"]),
                timeout_s=timeout_s,
            )
        if apply_code != 200:
            raise MeshSyncError(f"remote_sync_apply_failed ({apply_code})", status_code=502)
        refused = _refused_by_peer(apply_answer, [p for p, _, _ in (*raw_writes, *raw_conflicts)])
        delta["push_paths"] = [p for p in delta["push_paths"] if p not in refused]
        refused = report["refused_files"] = {**report["refused_files"], **refused}
        committed_pair = await asyncio.to_thread(
            commit_sync_pair_base,
            st,
            pair_id,
            local_root=local_root,
            project_id=pid,
            lamport=int(report["lamport_ts"]),
            conflict_count=len(delta["conflict_paths"]),
            refused=refused,
        )
        if committed_pair is not None:
            report["pair"] = committed_pair
    return report


async def sync_all_workspace_pairs(coord: Any, *, max_pairs: int = 8) -> dict[str, Any]:
    """Continuously reconcile all active workspace sync pairs with reachable online peers."""
    st = coord.store()
    pairs = await asyncio.to_thread(st.list_sync_pairs)
    relay_rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
    synced = 0
    skipped = 0
    errors: list[str] = []

    for pair in pairs[: max(1, int(max_pairs))]:
        pid = str(pair.get("pair_id") or "")
        if not pid or str(pair.get("status") or "") == "paused":
            skipped += 1
            continue
        peer_nid = str(pair.get("peer_node_id") or "")
        peer = await asyncio.to_thread(st.get_peer, peer_nid)
        if peer is None or peer.status == "revoked" or (peer.status != "online" and relay_rpc is None):
            skipped += 1
            continue
        try:
            await reconcile_sync_pair_remote(coord, pid)
            synced += 1
        except Exception as exc:
            errors.append(f"{pid}: {type(exc).__name__}: {exc}")
    return {"synced": synced, "skipped": skipped, "errors": errors}


__all__ = [
    "MeshSyncError",
    "SyncDelta",
    "SyncFileEntry",
    "WorkspaceSnapshot",
    "apply_remote_sync_items",
    "build_cdc_manifest",
    "build_snapshot_with_cdc",
    "commit_sync_pair_base",
    "compute_workspace_merkle",
    "diff_snapshots",
    "diff_sync_conflict",
    "fastcdc_chunk_bytes",
    "fetch_chunk_via_relay_rpc",
    "find_missing_project_chunks",
    "invalidate_merkle_stat_cache",
    "is_sync_path_suppressed",
    "list_sync_conflicts",
    "merge3_text",
    "read_cdc_manifest",
    "read_or_materialize_peer_chunk",
    "read_verified_chunk",
    "read_verified_file_or_cdc",
    "reassemble_cdc_chunks",
    "reconcile_local_pair",
    "reconcile_sync_pair_remote",
    "record_suppressed_sync_paths",
    "refused_sync_files",
    "resolve_sync_conflict",
    "should_ignore_watch_rel_path",
    "store_chunk",
    "store_file_content_cas",
    "subscribe_sync_events",
    "sync_all_workspace_pairs",
    "unsubscribe_sync_events",
    "watched_rel_path",
]
