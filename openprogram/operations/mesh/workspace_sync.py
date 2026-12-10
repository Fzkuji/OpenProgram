"""Continuous Content-Addressed Merkle Delta Sync for paired project workspaces."""
from __future__ import annotations

import asyncio
import base64
import binascii
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import ipaddress
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Mapping, Sequence
from urllib.parse import quote, urlsplit
import uuid

import httpx

from openprogram.host._platform.filesystem import replace_file
from openprogram.host.security.url_policy import URLPolicyError, resolve_all
from openprogram.operations.mesh.remote_ops import _resolve_confined_path, _resolve_local_project_root
from openprogram.state.mesh_state import MeshStateStore, get_mesh_state_store
from openprogram.state.paths import get_state_dir

_MAX_RECONCILE_CACHE_BYTES = 32 * 1024 * 1024  # 32 MiB cap per reconcile run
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
_MAX_SYNC_FILE_BYTES = 4 * 1024 * 1024  # 4 MiB per synced file
_P2P_INLINE_BATCH_MAX_BYTES = 220 * 1024
_P2P_UPLOAD_SLICE_BYTES = 192 * 1024
_SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "__pycache__", ".pytest_cache", ".mypy_cache", "dist", "build"})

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
            prefix = root_str.rstrip("/") + "/"
            if resolved_str.startswith(prefix):
                rel = resolved_str[len(prefix):]
                fmap.pop(rel, None)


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
    for cur_dir, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not Path(cur_dir, d).is_symlink())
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
                    digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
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


def store_chunk(
    raw_bytes: bytes,
    *,
    store: MeshStateStore | None = None,
    state_dir: Path | None = None,
    project_id: str = "",
) -> str:
    if len(raw_bytes) > _MAX_SYNC_FILE_BYTES:
        raise ValueError(f"chunk exceeds max sync file size {_MAX_SYNC_FILE_BYTES}")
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
            continue
        try:
            target = _resolve_confined_path(root, match_rel)
            if not target.is_file() or target.is_symlink():
                continue
            raw = target.read_bytes()
        except OSError:
            continue
        if len(raw) > _MAX_SYNC_FILE_BYTES or hashlib.sha256(raw).hexdigest() != ch:
            continue
        store_chunk(raw, store=store, state_dir=state_dir, project_id=pid)
        return raw
    raise FileNotFoundError(f"chunk not found: {ch}")


def _write_confined_bytes(project_root: Path, rel_path: str, data: bytes) -> Path:
    target = _resolve_confined_path(project_root, rel_path, allow_missing_leaf=True)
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


def apply_remote_sync_items(
    project_root: Path,
    *,
    peer_node_id: str,
    lamport_ts: int,
    writes: list[dict[str, Any]],
    deletes: list[str] = (),
    conflicts: list[dict[str, Any]] = (),
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Confined atomic apply of pulled files, deletions, and deterministic conflict copies."""
    applied_writes: list[str] = []
    applied_deletes: list[str] = []
    conflict_files: list[str] = []
    any_mutated = False
    try:
        for item in writes:
            rel = str(item.get("rel_path") or "").strip()
            ch = str(item.get("sha256") or "").strip().lower()
            if not rel or not ch:
                continue
            raw = item.get("raw_bytes")
            data = raw if isinstance(raw, (bytes, bytearray)) else read_verified_chunk(ch, state_dir=state_dir)
            if hashlib.sha256(bytes(data)).hexdigest() != ch:
                raise ValueError(f"hash mismatch while applying {rel}")
            record_suppressed_sync_paths(project_root, [rel])
            any_mutated = True
            _write_confined_bytes(project_root, rel, bytes(data))
            applied_writes.append(rel)

        for item in conflicts:
            rel = str(item.get("rel_path") or "").strip()
            ch = str(item.get("sha256") or "").strip().lower()
            if not rel or not ch:
                continue
            raw = item.get("raw_bytes")
            data = raw if isinstance(raw, (bytes, bytearray)) else read_verified_chunk(ch, state_dir=state_dir)
            if hashlib.sha256(bytes(data)).hexdigest() != ch:
                raise ValueError(f"hash mismatch on conflict copy for {rel}")
            conflict_rel = _conflict_copy_rel(rel, peer_node_id, lamport_ts)
            record_suppressed_sync_paths(project_root, [conflict_rel])
            any_mutated = True
            _write_confined_bytes(project_root, conflict_rel, bytes(data))
            conflict_files.append(conflict_rel)

        for rel in deletes:
            target = _resolve_confined_path(project_root, str(rel), allow_missing_leaf=True)
            if target.exists() and target.is_file() and not target.is_symlink():
                record_suppressed_sync_paths(project_root, [str(rel)])
                any_mutated = True
                target.unlink()
                applied_deletes.append(str(rel))
    finally:
        if any_mutated:
            invalidate_merkle_stat_cache(project_root)

    return {
        "writes": applied_writes,
        "deletes": applied_deletes,
        "conflict_copies": conflict_files,
    }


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
    for rel, _ent in local_snap.files.items():
        store_chunk((local_root / rel).read_bytes(), store=store, state_dir=state_dir, project_id=proj_id)

    if remote_root is not None:
        rem_snap = compute_workspace_merkle(remote_root, project_id=proj_id)
        rem_files = {k: v.sha256 for k, v in rem_snap.files.items()}
        for rel, _ in rem_snap.files.items():
            store_chunk((remote_root / rel).read_bytes(), store=store, state_dir=state_dir, project_id=proj_id)
    else:
        rem_files = dict(remote_snapshot or {})

    base_entry = next(
        (e for e in store.list_crdt(namespace="mesh_sync_base") if e.key == _base_manifest_key(pair_id)),
        None,
    )
    base_files: dict[str, str] = dict(base_entry.value) if base_entry and isinstance(base_entry.value, dict) else {}
    delta = diff_snapshots(
        {k: v.sha256 for k, v in local_snap.files.items()},
        rem_files,
        base_files,
    )

    lamport = store.get_identity().lamport_clock + 1
    pull_writes: list[dict[str, Any]] = []
    conflict_writes: list[dict[str, Any]] = []

    if mode in {"bidirectional", "pull_only"}:
        for p in delta.pull_paths:
            ch = rem_files[p]
            raw = remote_reader(p) if callable(remote_reader) else read_verified_chunk(ch, state_dir=state_dir)
            pull_writes.append({"rel_path": p, "sha256": ch, "raw_bytes": raw})
        for p in delta.conflict_paths:
            ch = rem_files[p]
            raw = remote_reader(p) if callable(remote_reader) else read_verified_chunk(ch, state_dir=state_dir)
            conflict_writes.append({"rel_path": p, "sha256": ch, "raw_bytes": raw})

    local_res = apply_remote_sync_items(
        local_root,
        peer_node_id=peer_nid,
        lamport_ts=lamport,
        writes=pull_writes,
        deletes=list(delta.delete_local_paths) if mode == "bidirectional" else [],
        conflicts=conflict_writes,
        state_dir=state_dir,
    )

    remote_applied: dict[str, Any] = {"writes": [], "deletes": [], "conflict_copies": []}
    if remote_root is not None and mode in {"bidirectional", "push_only"}:
        push_items = [
            {
                "rel_path": p,
                "sha256": local_snap.files[p].sha256,
                "raw_bytes": (local_root / p).read_bytes(),
            }
            for p in delta.push_paths
        ]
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
        )

    final_local = compute_workspace_merkle(local_root, project_id=proj_id)
    if not defer_base_commit:
        new_base = {k: v.sha256 for k, v in final_local.files.items()}
        if not delta.conflict_paths:
            store.put_crdt("mesh_sync_base", _base_manifest_key(pair_id), new_base)
        updated = store.update_sync_pair_state(
            pair_id,
            merkle_root_hash=final_local.merkle_root,
            last_synced_lamport=lamport,
            status="conflict" if delta.conflict_paths else "synced",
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
    event = {
        "type": "sync.reconciled",
        "pair_id": pair_id,
        "project_id": proj_id,
        "peer_node_id": peer_nid,
        "merkle_root": final_local.merkle_root,
        "delta": delta.to_dict(),
        "local_applied": local_res,
        "remote_applied": remote_applied,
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
) -> dict[str, Any] | None:
    """Persist baseline Merkle manifest only after remote peer /sync/apply succeeds."""
    final_local = compute_workspace_merkle(local_root, project_id=project_id)
    if conflict_count == 0:
        new_base = {k: v.sha256 for k, v in final_local.files.items()}
        store.put_crdt("mesh_sync_base", _base_manifest_key(pair_id), new_base)
    updated = store.update_sync_pair_state(
        pair_id,
        merkle_root_hash=final_local.merkle_root,
        last_synced_lamport=lamport,
        status="conflict" if conflict_count > 0 else "synced",
        conflict_count=conflict_count,
    )
    _publish_sync_event({
        "type": "sync.reconciled",
        "pair_id": pair_id,
        "project_id": project_id,
        "merkle_root": final_local.merkle_root,
        "conflict_count": conflict_count,
        "ts": time.time(),
    })
    return updated


async def reconcile_sync_pair_remote(
    coord: Any,
    pair_id: str,
    *,
    timeout_s: float = 20.0,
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
        raise MeshSyncError("peer_unreachable", status_code=502)
    if route and getattr(coord, "_transport_resolver", None) is None:
        await asyncio.to_thread(_assert_safe_sync_route_dns, route)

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
        if len(raw_chunk) > _MAX_SYNC_FILE_BYTES:
            raise MeshSyncError("remote relay chunk exceeds max sync file size", status_code=413)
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
                    or frame_total > _MAX_SYNC_FILE_BYTES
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
            limit = expected_total if expected_total is not None else _MAX_SYNC_FILE_BYTES
            if len(buf) + len(piece) > limit:
                stream_errors.append("remote relay chunk exceeds max sync file size")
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
            },
            timeout_s=timeout_s,
        )

    part_path = f"/api/mesh/nodes/{quoted_peer}/sync/chunks/part"
    uploaded: set[str] = set()
    for _rel, sha, raw in (*raw_writes, *raw_conflicts):
        if sha in uploaded:
            continue
        total_size = len(raw)
        if total_size == 0:
            st_p, _ = await relay_rpc.call_peer(
                peer_nid,
                "POST",
                part_path,
                {
                    "project_id": project_id,
                    "sha256": sha,
                    "offset": 0,
                    "total_size": 0,
                    "chunk_b64": "",
                    "final": True,
                },
                timeout_s=timeout_s,
            )
            if st_p != 200:
                raise MeshSyncError(f"remote chunk part upload failed ({st_p})", status_code=502)
        else:
            for off in range(0, total_size, _P2P_UPLOAD_SLICE_BYTES):
                piece = raw[off : off + _P2P_UPLOAD_SLICE_BYTES]
                is_last = (off + len(piece)) >= total_size
                st_p, _ = await relay_rpc.call_peer(
                    peer_nid,
                    "POST",
                    part_path,
                    {
                        "project_id": project_id,
                        "sha256": sha,
                        "offset": off,
                        "total_size": total_size,
                        "chunk_b64": base64.b64encode(piece).decode("ascii"),
                        "final": is_last,
                    },
                    timeout_s=timeout_s,
                )
                if st_p != 200:
                    raise MeshSyncError(f"remote chunk part upload failed ({st_p})", status_code=502)
        uploaded.add(sha)

    return await relay_rpc.call_peer(
        peer_nid,
        "POST",
        apply_path,
        {
            "project_id": project_id,
            "writes": [{"rel_path": rel, "sha256": sha} for rel, sha, _ in raw_writes],
            "deletes": deletes,
            "conflicts": [{"rel_path": rel, "sha256": sha} for rel, sha, _ in raw_conflicts],
            "lamport_ts": lamport_ts,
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
                data = resp.json() if resp.content and "json" in (resp.headers.get("content-type") or "") else {}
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
                    if len(rc.content) > _MAX_SYNC_FILE_BYTES:
                        raise MeshSyncError("remote chunk exceeds max sync file size", status_code=413)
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
    pre_delta = diff_snapshots({k: v.sha256 for k, v in local_snap.files.items()}, rem_hashes, base_files)

    raw_cache_hashes: dict[str, str] = {}
    total_cached_bytes = 0
    if mode in {"bidirectional", "pull_only"}:
        for rel in (*pre_delta.pull_paths, *pre_delta.conflict_paths):
            rhash = rem_hashes.get(rel)
            if not rhash:
                continue
            chunk_bytes = await _peer_chunk(rhash)
            total_cached_bytes += len(chunk_bytes)
            if total_cached_bytes > _MAX_RECONCILE_CACHE_BYTES:
                raise MeshSyncError("reconcile delta exceeds max memory/transfer budget", status_code=413)
            raw_cache_hashes[rel] = await asyncio.to_thread(
                store_chunk,
                chunk_bytes,
                store=st,
                project_id=pid,
            )

    needs_remote_push = mode in {"bidirectional", "push_only"} and bool(
        pre_delta.push_paths or pre_delta.conflict_paths or pre_delta.delete_remote_paths
    )
    report = await asyncio.to_thread(
        reconcile_local_pair,
        st,
        pair_id,
        local_root=local_root,
        remote_snapshot=rem_hashes,
        remote_reader=lambda rel: read_verified_chunk(raw_cache_hashes[rel]),
        defer_base_commit=needs_remote_push,
    )
    delta = report["delta"]
    if needs_remote_push:
        raw_writes: list[tuple[str, str, bytes]] = []
        for p in delta["push_paths"]:
            b = await asyncio.to_thread((local_root / p).read_bytes)
            raw_writes.append((p, hashlib.sha256(b).hexdigest(), b))
        raw_conflicts: list[tuple[str, str, bytes]] = []
        for p in delta["conflict_paths"]:
            b = await asyncio.to_thread((local_root / p).read_bytes)
            raw_conflicts.append((p, hashlib.sha256(b).hexdigest(), b))
        remote_deletes = list(delta["delete_remote_paths"]) if mode == "bidirectional" else []

        apply_code = 0
        if route:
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
            try:
                async with coord._make_client(route, token=peer.outbound_token, timeout_s=timeout_s) as cli:
                    resp = await cli.request(
                        "POST",
                        f"/api/mesh/nodes/{quote(peer_nid, safe='')}/sync/apply",
                        json={
                            "project_id": pid,
                            "writes": push_writes,
                            "deletes": remote_deletes,
                            "conflicts": push_conflicts,
                            "lamport_ts": report["lamport_ts"],
                        },
                    )
                apply_code = int(resp.status_code)
            except httpx.HTTPError:
                if relay_rpc is None:
                    raise MeshSyncError("peer_unreachable", status_code=502)
                apply_code = 0
        if apply_code == 0:
            if relay_rpc is None:
                raise MeshSyncError("peer_unreachable", status_code=502)
            apply_code, _ = await _push_apply_via_relay_rpc(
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
        committed_pair = await asyncio.to_thread(
            commit_sync_pair_base,
            st,
            pair_id,
            local_root=local_root,
            project_id=pid,
            lamport=int(report["lamport_ts"]),
            conflict_count=len(delta["conflict_paths"]),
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
    "commit_sync_pair_base",
    "compute_workspace_merkle",
    "diff_snapshots",
    "fetch_chunk_via_relay_rpc",
    "invalidate_merkle_stat_cache",
    "is_sync_path_suppressed",
    "read_or_materialize_peer_chunk",
    "read_verified_chunk",
    "reconcile_local_pair",
    "reconcile_sync_pair_remote",
    "record_suppressed_sync_paths",
    "should_ignore_watch_rel_path",
    "store_chunk",
    "subscribe_sync_events",
    "sync_all_workspace_pairs",
    "unsubscribe_sync_events",
]
