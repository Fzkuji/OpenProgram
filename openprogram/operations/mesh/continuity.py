"""Live Multi-Device Session Presence, Turn-Steering Lease & DLP-Scrubbed Universal Clipboard."""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING, Any, Sequence
from urllib.parse import quote

from openprogram.host._platform.filesystem import replace_file
from openprogram.host._platform.processes import windows_listening_programs
from openprogram.state import mesh_state as _mesh_state
from openprogram.state.backend_adapter import (
    distributed_coordination_enabled,
    get_state_backend_adapter,
)
from openprogram.state.safeguards.dlp import get_dlp_engine
from openprogram.state.mesh_state import MeshStateStore, get_mesh_state_store
from openprogram.state.mesh_use import mesh_in_use
from openprogram.state.paths import get_state_dir
from openprogram.state.secrets.removal import remove_secrets
from openprogram.state.safeguards.taint_ledger import contains_secret_material

if TYPE_CHECKING:
    from openprogram.operations.mesh.coordinator import MeshCoordinator

_MAX_CLIPBOARD_BYTES = 64 * 1024  # 64 KiB
_MAX_CLIPBOARD_MEDIA_BYTES = 16 * 1024 * 1024  # 16 MiB
_MAX_CLIPBOARD_CHUNKS = 256
_PRESENCE_TTL_S = 60.0
_NS_PRESENCE = "continuity:presence"
_NS_LEASE = "continuity:lease"
_NS_CLIPBOARD = "continuity:clipboard"
_NS_RESOURCE_LEASE = "continuity:resource_lease"
_NS_RESOURCE_FENCING = "continuity:resource_fencing"
_NS_RUNTIME_SNAPSHOT = "continuity:runtime_snapshot"
_PRESENCE_PUSH_COALESCE_S = 0.25
_MAX_RESOURCE_LEASES = 512
_MAX_RUNTIME_SNAPSHOTS = 128
_MAX_SNAPSHOT_BYTES = 64 * 1024
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_P2P_PUSH_LOCK = threading.Lock()
_P2P_PUSH_FN: Any | None = None


def register_p2p_continuity_pusher(fn: Any | None) -> None:
    """Register or clear the zero-server P2P continuity fan-out callback."""
    global _P2P_PUSH_FN
    with _P2P_PUSH_LOCK:
        _P2P_PUSH_FN = fn


@dataclass
class DevicePresence:
    session_id: str
    node_id: str
    device_name: str
    active_file: str | None = None
    active_pty_id: str | None = None
    follow_mode: bool = False
    cursor_line: int | None = None
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SteeringLease:
    session_id: str
    holder_node_id: str
    acquired_at: float
    expires_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ClipboardItem:
    seq: int
    source_node_id: str
    workspace_id: str
    mime_type: str
    text: str
    redacted: bool
    ts: float
    cas_chunk_hashes: tuple[str, ...] = ()
    byte_size: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ResourceWriteLease:
    lease_key: str
    project_id: str
    scope: str
    holder_node_id: str
    fencing_token: int
    acquired_at: float
    expires_at: float
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class NodeRuntimeSnapshot:
    node_id: str
    active_processes: list[dict[str, Any]]
    listening_ports: list[dict[str, Any]]
    detected_runtimes: dict[str, Any]
    updated_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_resource_scope(scope: str) -> str:
    raw = str(scope or "").strip().replace("\\", "/")
    if any(ch in raw for ch in ("\x00", "\r", "\n")):
        raise ValueError("invalid control character in resource lease scope")
    while raw.startswith("./"):
        raw = raw[2:]
    raw = raw.strip("/")
    if not raw or raw in {".", "*"}:
        return "*"
    parts = [p for p in raw.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError("path traversal not allowed in resource lease scope")
    norm = "/".join(parts)
    if norm == "build":
        return "build"
    if norm.startswith("worktree:"):
        branch = norm[len("worktree:") :].strip()
        if not branch or len(branch) > 128:
            raise ValueError("invalid worktree lease branch")
        return f"worktree:{branch}"
    if len(norm) > 256:
        raise ValueError("resource lease scope exceeds 256 characters")
    return norm


def _resource_scopes_overlap(a: str, b: str) -> bool:
    na = _normalize_resource_scope(a)
    nb = _normalize_resource_scope(b)
    if na == "*" or nb == "*":
        return True
    if na == nb:
        return True
    if na == "build" or nb == "build" or na.startswith("worktree:") or nb.startswith("worktree:"):
        return False
    return na.startswith(nb + "/") or nb.startswith(na + "/")


def _validate_cas_hashes(raw_hashes: Sequence[str] | None, byte_size: Any) -> tuple[tuple[str, ...], int]:
    if isinstance(byte_size, bool):
        raise ValueError("byte_size cannot be boolean")
    if byte_size is None:
        size_i = 0
    else:
        try:
            size_i = int(byte_size)
        except (TypeError, ValueError) as exc:
            raise ValueError("byte_size must be an integer") from exc
    if size_i < 0 or size_i > _MAX_CLIPBOARD_MEDIA_BYTES:
        raise ValueError(f"clipboard media size exceeds max {_MAX_CLIPBOARD_MEDIA_BYTES} bytes")
    if not raw_hashes:
        if size_i > 0:
            raise ValueError("clipboard byte_size > 0 requires cas_chunk_hashes")
        return (), 0
    cleaned: list[str] = []
    for item in raw_hashes:
        if len(cleaned) >= _MAX_CLIPBOARD_CHUNKS:
            raise ValueError(f"clipboard cas_chunk_hashes exceeds max {_MAX_CLIPBOARD_CHUNKS}")
        hx = str(item or "").strip().lower()
        if not _SHA256_HEX_RE.fullmatch(hx):
            raise ValueError(f"invalid SHA-256 chunk hash: {item!r}")
        cleaned.append(hx)
    if cleaned and size_i == 0:
        raise ValueError("clipboard cas_chunk_hashes requires byte_size > 0")
    return tuple(cleaned), size_i


def _sanitize_runtime_snapshot(
    node_id: str,
    active_processes: Sequence[dict[str, Any]] | None,
    listening_ports: Sequence[dict[str, Any]] | None,
    detected_runtimes: dict[str, Any] | None,
    updated_at: float,
) -> NodeRuntimeSnapshot:
    procs: list[dict[str, Any]] = []
    if isinstance(active_processes, (list, tuple)):
        for p in list(active_processes)[:64]:
            if not isinstance(p, dict):
                continue
            entry: dict[str, Any] = {}
            for k, v in list(p.items())[:16]:
                ks = str(k)[:48]
                if isinstance(v, (bool, int)):
                    entry[ks] = v
                elif isinstance(v, float) and math.isfinite(v):
                    entry[ks] = v
                elif v is None or isinstance(v, str):
                    entry[ks] = str(v)[:256] if v is not None else None
            if entry:
                procs.append(entry)

    ports: list[dict[str, Any]] = []
    if isinstance(listening_ports, (list, tuple)):
        for lp in list(listening_ports)[:64]:
            if not isinstance(lp, dict):
                continue
            raw_port = lp.get("port")
            if isinstance(raw_port, bool):
                continue
            try:
                port_i = int(raw_port)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
            if port_i < 1 or port_i > 65535:
                continue
            proto = str(lp.get("protocol") or lp.get("proto") or "tcp")[:16]
            ports.append(
                {
                    "port": port_i,
                    "host": str(lp.get("host") or "127.0.0.1")[:64],
                    "proto": proto,
                    "protocol": proto,
                    "label": str(lp.get("label") or "")[:128],
                }
            )

    runtimes: dict[str, Any] = {}
    if isinstance(detected_runtimes, dict):
        for k, v in list(detected_runtimes.items())[:32]:
            ks = str(k)[:48]
            if isinstance(v, (bool, int)):
                runtimes[ks] = v
            elif isinstance(v, float) and math.isfinite(v):
                runtimes[ks] = v
            elif v is None or isinstance(v, str):
                runtimes[ks] = str(v)[:256] if v is not None else None
            elif isinstance(v, (list, tuple)):
                runtimes[ks] = [str(item)[:64] for item in list(v)[:64] if isinstance(item, str)]
            elif isinstance(v, dict):
                runtimes[ks] = {str(sk)[:32]: str(sv)[:128] for sk, sv in list(v.items())[:16]}

    snap = NodeRuntimeSnapshot(
        node_id=str(node_id or "").strip(),
        active_processes=procs,
        listening_ports=ports,
        detected_runtimes=runtimes,
        updated_at=float(updated_at),
    )
    encoded = json.dumps(snap.to_dict(), ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    if len(encoded) > _MAX_SNAPSHOT_BYTES:
        raise ValueError(f"runtime snapshot exceeds max {_MAX_SNAPSHOT_BYTES} bytes")
    return snap


def _safe_put_ws_queue(q: asyncio.Queue[dict[str, Any]], event: dict[str, Any]) -> None:
    try:
        q.put_nowait(event)
    except asyncio.QueueFull:
        pass


def _deliver_queue_event(
    subs: list[tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]]],
    event: dict[str, Any],
) -> None:
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        cur_loop = None
    for loop, q in subs:
        if loop is not None and loop is not cur_loop and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(_safe_put_ws_queue, q, event)
            except RuntimeError:
                pass
        else:
            _safe_put_ws_queue(q, event)


class MeshContinuityHub:
    """Durable, CRDT-replicated multiplayer continuity hub: presence, steering lease & universal clipboard."""

    def __init__(
        self,
        store: MeshStateStore | None = None,
        *,
        backend_adapter: Any | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._store = store
        self._backend_adapter = backend_adapter
        self._presence: dict[str, dict[str, DevicePresence]] = {}
        self._presence_subs: dict[str, dict[int, tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]]]] = {}
        self._leases: dict[str, SteeringLease] = {}
        self._resource_leases: dict[str, ResourceWriteLease] = {}
        self._resource_fencing_hwm: dict[str, int] = {}
        self._resource_scope_hwm: dict[str, int] = {}
        self._runtime_snapshots: dict[str, NodeRuntimeSnapshot] = {}
        self._clip_seq = 0
        self._clipboard_latest: dict[str, ClipboardItem] = {}
        self._clipboard_subs: dict[str, dict[int, tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]]]] = {}
        self._p2p_push_last: dict[tuple[str, str], float] = {}

    def _emit_p2p_push(
        self,
        *,
        kind: str,
        key: str,
        data: dict[str, Any],
        deleted: bool = False,
    ) -> None:
        with _P2P_PUSH_LOCK:
            pusher = _P2P_PUSH_FN
        if not callable(pusher):
            return
        if kind == "presence" and not deleted:
            now_m = time.monotonic()
            with self._lock:
                last_t = self._p2p_push_last.get((kind, key), -1e9)
                if (now_m - last_t) < _PRESENCE_PUSH_COALESCE_S:
                    return
                if len(self._p2p_push_last) >= 512:
                    self._p2p_push_last.pop(next(iter(self._p2p_push_last)), None)
                self._p2p_push_last[(kind, key)] = now_m
        with contextlib.suppress(Exception):
            pusher({"kind": kind, "data": dict(data), "deleted": bool(deleted), "ts": time.time()})

    def set_store(self, store: MeshStateStore | None) -> None:
        with self._lock:
            self._store = store

    def _resolve_store(self) -> MeshStateStore | None:
        with self._lock:
            explicit = self._store
        if explicit is not None:
            return explicit
        if _mesh_state._DEFAULT_STORE is not None or mesh_in_use():
            return get_mesh_state_store()
        return None

    def _publish_bus(self, event: dict[str, Any]) -> None:
        adapter = self._backend_adapter
        if adapter is None and distributed_coordination_enabled():
            adapter = get_state_backend_adapter()
        if adapter is None:
            return
        with contextlib.suppress(Exception):
            adapter.publish("mesh:continuity", json.dumps(event, ensure_ascii=False, separators=(",", ":")))

    def poll_remote_continuity_events(self, *, after_seq: int = 0, limit: int = 200) -> tuple[int, list[dict[str, Any]]]:
        """Consume cross-worker continuity events from the distributed PubSub bus."""
        adapter = self._backend_adapter
        if adapter is None and distributed_coordination_enabled():
            adapter = get_state_backend_adapter()
        if adapter is None:
            return int(after_seq), []
        try:
            rows = adapter.replay_since("mesh:continuity", int(after_seq), limit=limit)
        except Exception:
            return int(after_seq), []
        max_seq = int(after_seq)
        out: list[dict[str, Any]] = []
        for seq, raw in rows:
            s_i = int(seq)
            if s_i > max_seq:
                max_seq = s_i
            try:
                doc = json.loads(raw)
                if isinstance(doc, dict):
                    doc.setdefault("seq", s_i)
                    out.append(doc)
            except ValueError:
                continue
        return max_seq, out

    def _prune_presence_locked(self, session_id: str, now: float) -> dict[str, DevicePresence]:
        items = self._presence.get(session_id)
        if items is None:
            return {}
        expired = [nid for nid, p in items.items() if now - p.updated_at > _PRESENCE_TTL_S]
        for nid in expired:
            items.pop(nid, None)
        if not items:
            self._presence.pop(session_id, None)
            return {}
        return items

    def update_presence(
        self,
        session_id: str,
        *,
        node_id: str,
        device_name: str = "",
        active_file: str | None = None,
        active_pty_id: str | None = None,
        follow_mode: bool = False,
        cursor_line: int | None = None,
    ) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        nid = str(node_id or "").strip()
        if not sid or not nid:
            raise ValueError("session_id and node_id are required")
        now = time.time()
        entry = DevicePresence(
            session_id=sid,
            node_id=nid,
            device_name=str(device_name or nid)[:128],
            active_file=str(active_file)[:512] if active_file else None,
            active_pty_id=str(active_pty_id)[:128] if active_pty_id else None,
            follow_mode=bool(follow_mode),
            cursor_line=int(cursor_line) if cursor_line is not None and not isinstance(cursor_line, bool) else None,
            updated_at=now,
        )
        st = self._resolve_store()
        if st is not None:
            st.put_crdt(_NS_PRESENCE, f"{sid}:{nid}", entry.to_dict(), origin_node_id=nid)
        with self._lock:
            items = self._prune_presence_locked(sid, now)
            if sid not in self._presence:
                self._presence[sid] = items
            items[nid] = entry
            snapshot = [p.to_dict() for p in items.values()]
            subs = list(self._presence_subs.get(sid, {}).values())
        ev = {"type": "presence.update", "session_id": sid, "devices": snapshot, "ts": now}
        _deliver_queue_event(subs, ev)
        self._publish_bus(ev)
        self._emit_p2p_push(kind="presence", key=f"{sid}:{nid}", data=entry.to_dict())
        return snapshot

    def list_presence(self, session_id: str) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        now = time.time()
        with self._lock:
            items = self._prune_presence_locked(sid, now)
            return [p.to_dict() for p in items.values()]

    def subscribe_presence(self, session_id: str) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._lock:
            self._presence_subs.setdefault(str(session_id), {})[id(q)] = (loop, q)
        return q

    def unsubscribe_presence(self, session_id: str, q: asyncio.Queue[dict[str, Any]]) -> None:
        sid = str(session_id)
        with self._lock:
            subs = self._presence_subs.get(sid)
            if subs is not None:
                subs.pop(id(q), None)
                if not subs:
                    self._presence_subs.pop(sid, None)

    def get_lease(self, session_id: str) -> SteeringLease | None:
        sid = str(session_id or "").strip()
        if not sid:
            return None
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        now = time.time()
        with self._lock:
            cur = self._leases.get(sid)
            if cur is not None and cur.expires_at <= now:
                self._leases.pop(sid, None)
                return None
            return cur

    def acquire_lease(
        self,
        session_id: str,
        *,
        node_id: str,
        ttl_s: float = 30.0,
    ) -> tuple[bool, SteeringLease]:
        sid = str(session_id or "").strip()
        nid = str(node_id or "").strip()
        if not sid or not nid:
            raise ValueError("session_id and node_id are required")
        if isinstance(ttl_s, bool):
            raise ValueError("ttl_s cannot be boolean")
        ttl = max(5.0, min(float(ttl_s), 300.0))
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        now = time.time()
        with self._lock:
            cur = self._leases.get(sid)
            if cur is not None and cur.expires_at > now and cur.holder_node_id != nid:
                return False, cur
            lease = SteeringLease(
                session_id=sid,
                holder_node_id=nid,
                acquired_at=now,
                expires_at=now + ttl,
            )
            self._leases[sid] = lease
        if st is not None:
            st.put_crdt(_NS_LEASE, sid, lease.to_dict(), origin_node_id=nid)
        self._publish_bus({"type": "steering.lease.acquired", **lease.to_dict()})
        self._emit_p2p_push(kind="lease", key=sid, data=lease.to_dict())
        return True, lease

    def release_lease(self, session_id: str, *, node_id: str) -> bool:
        sid = str(session_id or "").strip()
        nid = str(node_id or "").strip()
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        with self._lock:
            cur = self._leases.get(sid)
            if cur is None or cur.holder_node_id != nid:
                return False
            self._leases.pop(sid, None)
        rel_doc = {"session_id": sid, "holder_node_id": nid, "released_at": time.time()}
        if st is not None:
            st.put_crdt(
                _NS_LEASE,
                sid,
                rel_doc,
                deleted=True,
                origin_node_id=nid,
            )
        self._publish_bus({"type": "steering.lease.released", "session_id": sid, "node_id": nid})
        self._emit_p2p_push(kind="lease", key=sid, data=rel_doc, deleted=True)
        return True

    def _prune_resource_leases_locked(self, now: float) -> None:
        expired = [lk for lk, lv in self._resource_leases.items() if lv.expires_at <= now]
        for lk in expired:
            self._resource_leases.pop(lk, None)

    def acquire_resource_lease(
        self,
        project_id: str,
        scope: str,
        holder_node_id: str,
        *,
        ttl_s: float = 60.0,
        reason: str = "",
        force: bool = False,
    ) -> tuple[bool, ResourceWriteLease]:
        pid = str(project_id or "").strip()
        nid = str(holder_node_id or "").strip()
        if not pid or not nid or ":" in pid or len(pid) > 128:
            raise ValueError("valid project_id (no ':') and holder_node_id are required")
        if isinstance(ttl_s, bool):
            raise ValueError("ttl_s cannot be boolean")
        norm_scope = _normalize_resource_scope(scope)
        ttl = max(5.0, min(float(ttl_s), 600.0))
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        now = time.time()
        lease_key = f"{pid}:{norm_scope}"
        with self._lock:
            self._prune_resource_leases_locked(now)
            if not force:
                for cur in self._resource_leases.values():
                    if (
                        cur.project_id == pid
                        and cur.holder_node_id != nid
                        and _resource_scopes_overlap(norm_scope, cur.scope)
                    ):
                        return False, cur
            cur_same = self._resource_leases.get(lease_key)
            max_active = max(
                (lv.fencing_token for lv in self._resource_leases.values() if lv.project_id == pid),
                default=0,
            )
            prev_hwm = max(
                self._resource_fencing_hwm.get(pid, 0),
                self._resource_scope_hwm.get(lease_key, 0),
                max_active,
            )
            next_token = max(prev_hwm, cur_same.fencing_token if cur_same is not None else 0) + 1
            self._resource_fencing_hwm[pid] = next_token
            self._resource_scope_hwm[lease_key] = next_token
            if force:
                superseded = [
                    lk
                    for lk, cur in self._resource_leases.items()
                    if lk != lease_key
                    and cur.project_id == pid
                    and _resource_scopes_overlap(norm_scope, cur.scope)
                ]
                for lk in superseded:
                    self._resource_leases.pop(lk, None)
            while len(self._resource_leases) >= _MAX_RESOURCE_LEASES and lease_key not in self._resource_leases:
                self._resource_leases.pop(next(iter(self._resource_leases)), None)
            lease = ResourceWriteLease(
                lease_key=lease_key,
                project_id=pid,
                scope=norm_scope,
                holder_node_id=nid,
                fencing_token=next_token,
                acquired_at=now,
                expires_at=now + ttl,
                reason=str(reason or "")[:256],
            )
            self._resource_leases[lease_key] = lease
        if st is not None:
            st.put_crdt(
                _NS_RESOURCE_FENCING,
                lease_key,
                {
                    "lease_key": lease_key,
                    "project_id": pid,
                    "scope": norm_scope,
                    "hwm": next_token,
                    "updated_at": now,
                },
                origin_node_id=nid,
            )
            st.put_crdt(_NS_RESOURCE_LEASE, lease_key, lease.to_dict(), origin_node_id=nid)
        self._publish_bus({"type": "resource.lease.acquired", **lease.to_dict()})
        self._emit_p2p_push(kind="resource_lease", key=lease_key, data=lease.to_dict())
        return True, lease

    def release_resource_lease(
        self,
        project_id: str,
        scope: str,
        holder_node_id: str,
        *,
        fencing_token: int | None = None,
    ) -> bool:
        pid = str(project_id or "").strip()
        nid = str(holder_node_id or "").strip()
        norm_scope = _normalize_resource_scope(scope)
        lease_key = f"{pid}:{norm_scope}"
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        now = time.time()
        with self._lock:
            self._prune_resource_leases_locked(now)
            cur = self._resource_leases.get(lease_key)
            if cur is None or cur.holder_node_id != nid:
                return False
            if fencing_token is not None and cur.fencing_token != int(fencing_token):
                return False
            self._resource_leases.pop(lease_key, None)
            tok = cur.fencing_token
        rel_doc = {
            "lease_key": lease_key,
            "project_id": pid,
            "scope": norm_scope,
            "holder_node_id": nid,
            "fencing_token": tok,
            "released_at": now,
        }
        if st is not None:
            st.put_crdt(_NS_RESOURCE_LEASE, lease_key, rel_doc, deleted=True, origin_node_id=nid)
        self._publish_bus({"type": "resource.lease.released", **rel_doc})
        self._emit_p2p_push(kind="resource_lease", key=lease_key, data=rel_doc, deleted=True)
        return True

    def list_resource_leases(self, project_id: str | None = None) -> list[ResourceWriteLease]:
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        now = time.time()
        pid = str(project_id).strip() if project_id is not None else None
        with self._lock:
            self._prune_resource_leases_locked(now)
            items = [
                lv
                for lv in self._resource_leases.values()
                if pid is None or lv.project_id == pid
            ]
        return sorted(items, key=lambda lv: (lv.project_id, lv.scope))

    def check_resource_write_allowed(
        self,
        project_id: str,
        rel_path: str,
        actor_node_id: str,
        *,
        fencing_token: int | None = None,
    ) -> tuple[bool, ResourceWriteLease | None]:
        pid = str(project_id or "").strip()
        nid = str(actor_node_id or "").strip()
        norm_path = _normalize_resource_scope(rel_path)
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        now = time.time()
        with self._lock:
            self._prune_resource_leases_locked(now)
            for lv in self._resource_leases.values():
                if lv.project_id != pid:
                    continue
                if not _resource_scopes_overlap(norm_path, lv.scope):
                    continue
                if lv.holder_node_id != nid:
                    return False, lv
                if lv.fencing_token > 0 and (fencing_token is None or int(fencing_token) < lv.fencing_token):
                    return False, lv
            if fencing_token is not None:
                tok_i = int(fencing_token)
                prefix = f"{pid}:"
                for skey, hwm_val in self._resource_scope_hwm.items():
                    if skey.startswith(prefix) and _resource_scopes_overlap(norm_path, skey[len(prefix) :]):
                        if tok_i < hwm_val:
                            return False, None
        return True, None

    def publish_runtime_snapshot(
        self,
        node_id: str,
        *,
        active_processes: Sequence[dict[str, Any]] = (),
        listening_ports: Sequence[dict[str, Any]] = (),
        detected_runtimes: dict[str, Any] | None = None,
    ) -> NodeRuntimeSnapshot:
        nid = str(node_id or "").strip()
        if not nid:
            raise ValueError("node_id is required")
        now = time.time()
        snap = _sanitize_runtime_snapshot(
            nid,
            active_processes,
            listening_ports,
            detected_runtimes,
            now,
        )
        with self._lock:
            known = self._runtime_snapshots.get(nid)
            if known is not None and replace(known, updated_at=now) == replace(snap, updated_at=now):
                return known  # Peers have it: writing it again would only move its time.
            while len(self._runtime_snapshots) >= _MAX_RUNTIME_SNAPSHOTS and nid not in self._runtime_snapshots:
                self._runtime_snapshots.pop(next(iter(self._runtime_snapshots)), None)
            self._runtime_snapshots[nid] = snap
        st = self._resolve_store()
        if st is not None:
            st.put_crdt(_NS_RUNTIME_SNAPSHOT, nid, snap.to_dict(), origin_node_id=nid)
        ev = {"type": "runtime.snapshot.update", **snap.to_dict()}
        self._publish_bus(ev)
        self._emit_p2p_push(kind="runtime_snapshot", key=nid, data=snap.to_dict())
        return snap

    def list_runtime_snapshots(
        self,
        *,
        node_id: str | None = None,
        max_age_s: float = 180.0,
    ) -> list[NodeRuntimeSnapshot]:
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        now = time.time()
        cutoff = now - max(5.0, float(max_age_s))
        nid_filter = str(node_id).strip() if node_id else None
        # A computer sends its snapshot again only when it changed, so one that is connected
        # stands behind its last one, however old.
        present: set[str] = set()
        if st is not None:
            present = {p.node_id for p in st.list_peers() if p.status == "online"} | {st.get_identity().node_id}
        with self._lock:
            snaps = [
                s
                for s in self._runtime_snapshots.values()
                if (s.updated_at >= cutoff or s.node_id in present) and (nid_filter is None or s.node_id == nid_filter)
            ]
        return sorted(snaps, key=lambda s: s.node_id)

    def _scrub_clipboard_text(
        self,
        raw_str: str,
        ws: str,
        *,
        pre_redacted: bool = False,
        record_audit: bool = True,
        raise_on_block: bool = True,
    ) -> tuple[str, bool]:
        redacted = bool(pre_redacted)
        clean_text = raw_str
        if not clean_text:
            return "", redacted
        engine = get_dlp_engine()
        if engine.is_active(workspace_id=ws):
            dec = engine.inspect_text(
                raw_str,
                direction="mesh_clipboard",
                tool_name="mesh_clipboard",
                workspace_id=ws,
                record_audit=record_audit,
            )
            if dec.blocked:
                if raise_on_block:
                    raise PermissionError(f"dlp_blocked: {dec.reason or 'sensitive content rejected from mesh clipboard'}")
                return "[DLP BLOCKED]", True
            if dec.matched:
                clean_text = dec.sanitized_text
                redacted = True
        if contains_secret_material(clean_text):
            after = remove_secrets(clean_text, "[DLP REDACTED]")
            if after != clean_text:
                clean_text = after
                redacted = True
        return clean_text, redacted

    def push_clipboard(
        self,
        text: str = "",
        *,
        source_node_id: str,
        workspace_id: str = "default",
        mime_type: str = "text/plain",
        cas_chunk_hashes: Sequence[str] = (),
        byte_size: int = 0,
    ) -> ClipboardItem:
        raw_str = str(text or "")
        raw_bytes = raw_str.encode("utf-8", errors="replace")
        if len(raw_bytes) > _MAX_CLIPBOARD_BYTES:
            raise ValueError(f"clipboard payload exceeds maximum of {_MAX_CLIPBOARD_BYTES} bytes")
        clean_hashes, clean_size = _validate_cas_hashes(cas_chunk_hashes, byte_size)
        if not raw_str and not clean_hashes:
            raise ValueError("clipboard text or cas_chunk_hashes must be non-empty")

        ws = str(workspace_id or "default").strip() or "default"
        clean_text, redacted = self._scrub_clipboard_text(raw_str, ws, record_audit=True, raise_on_block=True)

        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        now = time.time()
        src_nid = str(source_node_id or "").strip()
        with self._lock:
            prev_ws = self._clipboard_latest.get(ws)
            min_seq = int(prev_ws.seq) if prev_ws is not None else 0
            self._clip_seq = max(self._clip_seq, min_seq) + 1
            item = ClipboardItem(
                seq=self._clip_seq,
                source_node_id=src_nid,
                workspace_id=ws,
                mime_type=str(mime_type or "text/plain")[:64],
                text=clean_text,
                redacted=redacted,
                ts=now,
                cas_chunk_hashes=clean_hashes,
                byte_size=clean_size,
            )
            self._clipboard_latest[ws] = item
            subs = list(self._clipboard_subs.get(ws, {}).values())
        if st is not None:
            st.put_crdt(_NS_CLIPBOARD, ws, item.to_dict(), origin_node_id=src_nid or None)
        ev = {"type": "clipboard.update", **item.to_dict()}
        _deliver_queue_event(subs, ev)
        self._publish_bus(ev)
        self._emit_p2p_push(kind="clipboard", key=ws, data=item.to_dict())
        return item

    def apply_remote_push(
        self,
        peer_node_id: str,
        *,
        kind: str,
        data: dict[str, Any],
        deleted: bool = False,
        allowed_permissions: set[str] | frozenset[str] | tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        """Apply a signed peer-to-peer continuity push locally without re-broadcasting."""
        pid = str(peer_node_id or "").strip()
        if not pid:
            raise ValueError("peer_node_id is required")
        st = self._resolve_store()
        if st is not None:
            if st.is_revoked(pid):
                raise PermissionError(f"peer {pid} is revoked")
            peer_obj = st.get_peer(pid)
            if peer_obj is None or peer_obj.status == "revoked":
                raise PermissionError(f"unknown or revoked peer {pid}")
        if not isinstance(data, dict):
            raise ValueError("data must be an object")
        k = str(kind or "").strip().lower()
        if allowed_permissions is not None:
            perms = {str(p) for p in allowed_permissions}
            if k == "lease" and "send_messages" not in perms:
                raise PermissionError("peer lacks send_messages permission for lease")
            if k == "resource_lease" and "write_files" not in perms:
                raise PermissionError("peer lacks write_files permission for resource_lease")
            if k == "runtime_snapshot" and not ({"read_projects", "sync_memory"} & perms):
                raise PermissionError("peer lacks read_projects permission for runtime_snapshot")
            if k == "clipboard" and not ({"sync_memory", "sync_clipboard"} & perms):
                raise PermissionError("peer lacks sync_memory permission for clipboard")
        now = time.time()

        if k == "presence":
            sid = str(data.get("session_id") or "").strip()
            if not sid or len(sid) > 128:
                raise ValueError("presence push missing valid session_id")
            if st is not None:
                self.sync_from_crdt(st)
            if deleted:
                with self._lock:
                    bucket = self._presence.get(sid)
                    if bucket is not None:
                        bucket.pop(pid, None)
                        if not bucket:
                            self._presence.pop(sid, None)
                    snapshot = [p.to_dict() for p in self._prune_presence_locked(sid, now).values()]
                    subs = list(self._presence_subs.get(sid, {}).values())
                if st is not None:
                    st.put_crdt(_NS_PRESENCE, f"{sid}:{pid}", {"session_id": sid, "node_id": pid}, deleted=True, origin_node_id=pid)
                ev = {"type": "presence.update", "session_id": sid, "devices": snapshot, "ts": now}
                _deliver_queue_event(subs, ev)
                self._publish_bus(ev)
                return {"accepted": True, "kind": "presence", "deleted": True}
            raw_cur = data.get("cursor_line")
            cursor_line: int | None = None
            if raw_cur is not None and not isinstance(raw_cur, bool):
                cur_val = float(raw_cur)
                if not math.isfinite(cur_val):
                    raise ValueError("non-finite cursor_line")
                cursor_line = max(0, min(10_000_000, int(cur_val)))
            entry = DevicePresence(
                session_id=sid,
                node_id=pid,
                device_name=str(data.get("device_name") or pid)[:128],
                active_file=str(data["active_file"])[:512] if data.get("active_file") else None,
                active_pty_id=str(data["active_pty_id"])[:128] if data.get("active_pty_id") else None,
                follow_mode=bool(data.get("follow_mode", False)),
                cursor_line=cursor_line,
                updated_at=now,
            )
            if st is not None:
                st.put_crdt(_NS_PRESENCE, f"{sid}:{pid}", entry.to_dict(), origin_node_id=pid)
            with self._lock:
                for ex_sid in list(self._presence.keys()):
                    self._prune_presence_locked(ex_sid, now)
                while len(self._presence) >= 256 and sid not in self._presence:
                    self._presence.pop(next(iter(self._presence)), None)
                items = self._prune_presence_locked(sid, now)
                if sid not in self._presence:
                    self._presence[sid] = items
                items[pid] = entry
                snapshot = [p.to_dict() for p in items.values()]
                subs = list(self._presence_subs.get(sid, {}).values())
            ev = {"type": "presence.update", "session_id": sid, "devices": snapshot, "ts": now}
            _deliver_queue_event(subs, ev)
            self._publish_bus(ev)
            return {"accepted": True, "kind": "presence", "session_id": sid}

        if k == "lease":
            sid = str(data.get("session_id") or "").strip()
            if not sid or len(sid) > 128:
                raise ValueError("lease push missing valid session_id")
            if st is not None:
                self.sync_from_crdt(st)
            if deleted:
                with self._lock:
                    cur = self._leases.get(sid)
                    if cur is not None and cur.holder_node_id != pid and cur.expires_at > now:
                        return {"accepted": False, "reason": "lease_held_by_other", "lease": cur.to_dict()}
                    self._leases.pop(sid, None)
                if st is not None:
                    st.put_crdt(
                        _NS_LEASE,
                        sid,
                        {"session_id": sid, "holder_node_id": pid, "released_at": now},
                        deleted=True,
                        origin_node_id=pid,
                    )
                self._publish_bus({"type": "steering.lease.released", "session_id": sid, "node_id": pid})
                return {"accepted": True, "kind": "lease", "deleted": True}
            raw_exp = data.get("expires_at")
            raw_acq = data.get("acquired_at")
            if raw_acq is not None and (isinstance(raw_acq, bool) or not isinstance(raw_acq, (int, float)) or not math.isfinite(float(raw_acq))):
                raise ValueError("invalid lease acquired_at")
            if raw_exp is not None and (isinstance(raw_exp, bool) or not isinstance(raw_exp, (int, float)) or not math.isfinite(float(raw_exp))):
                raise ValueError("invalid lease expires_at")
            acq = float(raw_acq) if raw_acq is not None else now
            exp = float(raw_exp) if raw_exp is not None else (now + 30.0)
            if exp <= now:
                return {"accepted": False, "reason": "lease_expired"}
            exp = min(now + 300.0, exp)
            lease = SteeringLease(session_id=sid, holder_node_id=pid, acquired_at=min(acq, now), expires_at=exp)
            with self._lock:
                for l_sid in [s for s, lv in self._leases.items() if lv.expires_at <= now]:
                    self._leases.pop(l_sid, None)
                cur = self._leases.get(sid)
                if cur is not None and cur.holder_node_id != pid and cur.expires_at > now:
                    return {"accepted": False, "reason": "lease_held", "lease": cur.to_dict()}
                while len(self._leases) >= 512 and sid not in self._leases:
                    self._leases.pop(next(iter(self._leases)), None)
                self._leases[sid] = lease
            if st is not None:
                st.put_crdt(_NS_LEASE, sid, lease.to_dict(), origin_node_id=pid)
            self._publish_bus({"type": "steering.lease.acquired", **lease.to_dict()})
            return {"accepted": True, "kind": "lease", "lease": lease.to_dict()}

        if k == "resource_lease":
            proj_id = str(data.get("project_id") or "").strip()
            if not proj_id or ":" in proj_id or len(proj_id) > 128:
                raise ValueError("resource_lease push missing valid project_id")
            norm_scope = _normalize_resource_scope(str(data.get("scope") or "*"))
            lease_key = f"{proj_id}:{norm_scope}"
            if st is not None:
                self.sync_from_crdt(st)
            if deleted:
                raw_del_tok = data.get("fencing_token")
                with self._lock:
                    if isinstance(raw_del_tok, int) and not isinstance(raw_del_tok, bool) and raw_del_tok > 0:
                        self._resource_fencing_hwm[proj_id] = max(self._resource_fencing_hwm.get(proj_id, 0), raw_del_tok)
                        self._resource_scope_hwm[lease_key] = max(self._resource_scope_hwm.get(lease_key, 0), raw_del_tok)
                    self._prune_resource_leases_locked(now)
                    cur = self._resource_leases.get(lease_key)
                    if cur is not None and cur.holder_node_id != pid and cur.expires_at > now:
                        return {"accepted": False, "reason": "resource_lease_held_by_other", "lease": cur.to_dict()}
                    self._resource_leases.pop(lease_key, None)
                if st is not None:
                    st.put_crdt(
                        _NS_RESOURCE_LEASE,
                        lease_key,
                        {
                            "lease_key": lease_key,
                            "project_id": proj_id,
                            "scope": norm_scope,
                            "holder_node_id": pid,
                            "fencing_token": raw_del_tok if isinstance(raw_del_tok, int) else 0,
                            "released_at": now,
                        },
                        deleted=True,
                        origin_node_id=pid,
                    )
                self._publish_bus({"type": "resource.lease.released", "lease_key": lease_key, "project_id": proj_id, "scope": norm_scope, "holder_node_id": pid})
                return {"accepted": True, "kind": "resource_lease", "deleted": True}
            raw_exp = data.get("expires_at")
            raw_acq = data.get("acquired_at")
            raw_tok = data.get("fencing_token", 1)
            if isinstance(raw_tok, bool) or not isinstance(raw_tok, int) or raw_tok < 1:
                raise ValueError("invalid resource_lease fencing_token")
            if raw_acq is not None and (isinstance(raw_acq, bool) or not isinstance(raw_acq, (int, float)) or not math.isfinite(float(raw_acq))):
                raise ValueError("invalid resource_lease acquired_at")
            if raw_exp is not None and (isinstance(raw_exp, bool) or not isinstance(raw_exp, (int, float)) or not math.isfinite(float(raw_exp))):
                raise ValueError("invalid resource_lease expires_at")
            acq = min(float(raw_acq) if raw_acq is not None else now, now)
            exp = float(raw_exp) if raw_exp is not None else (now + 60.0)
            if exp <= now:
                return {"accepted": False, "reason": "resource_lease_expired"}
            exp = min(now + 600.0, exp)
            lease_r = ResourceWriteLease(
                lease_key=lease_key,
                project_id=proj_id,
                scope=norm_scope,
                holder_node_id=pid,
                fencing_token=int(raw_tok),
                acquired_at=acq,
                expires_at=exp,
                reason=str(data.get("reason") or "")[:256],
            )
            with self._lock:
                self._prune_resource_leases_locked(now)
                known_hwm = max(
                    self._resource_fencing_hwm.get(proj_id, 0),
                    self._resource_scope_hwm.get(lease_key, 0),
                )
                if lease_r.fencing_token > known_hwm + 1000:
                    raise ValueError("resource_lease fencing_token jump exceeds allowed bound")
                superseded: list[str] = []
                for cur_k, cur in self._resource_leases.items():
                    if (
                        cur.project_id == proj_id
                        and _resource_scopes_overlap(norm_scope, cur.scope)
                    ):
                        if cur.holder_node_id != pid:
                            # Preemption of active foreign lease only if strictly higher & bounded
                            if (lease_r.fencing_token, pid) <= (cur.fencing_token, cur.holder_node_id):
                                return {"accepted": False, "reason": "resource_lease_conflict", "lease": cur.to_dict()}
                        if cur_k != lease_key:
                            superseded.append(cur_k)
                for sk in superseded:
                    self._resource_leases.pop(sk, None)
                self._resource_fencing_hwm[proj_id] = max(self._resource_fencing_hwm.get(proj_id, 0), lease_r.fencing_token)
                self._resource_scope_hwm[lease_key] = max(self._resource_scope_hwm.get(lease_key, 0), lease_r.fencing_token)
                while len(self._resource_leases) >= _MAX_RESOURCE_LEASES and lease_key not in self._resource_leases:
                    self._resource_leases.pop(next(iter(self._resource_leases)), None)
                self._resource_leases[lease_key] = lease_r
            if st is not None:
                st.put_crdt(
                    _NS_RESOURCE_FENCING,
                    lease_key,
                    {
                        "lease_key": lease_key,
                        "project_id": proj_id,
                        "scope": norm_scope,
                        "hwm": lease_r.fencing_token,
                        "updated_at": now,
                    },
                    origin_node_id=pid,
                )
                st.put_crdt(_NS_RESOURCE_LEASE, lease_key, lease_r.to_dict(), origin_node_id=pid)
            self._publish_bus({"type": "resource.lease.acquired", **lease_r.to_dict()})
            return {"accepted": True, "kind": "resource_lease", "lease": lease_r.to_dict()}

        if k == "runtime_snapshot":
            if deleted:
                with self._lock:
                    self._runtime_snapshots.pop(pid, None)
                if st is not None:
                    st.put_crdt(_NS_RUNTIME_SNAPSHOT, pid, {"node_id": pid, "deleted": True}, deleted=True, origin_node_id=pid)
                return {"accepted": True, "kind": "runtime_snapshot", "deleted": True}
            snap = _sanitize_runtime_snapshot(
                pid,
                data.get("active_processes"),
                data.get("listening_ports"),
                data.get("detected_runtimes"),
                now,
            )
            with self._lock:
                while len(self._runtime_snapshots) >= _MAX_RUNTIME_SNAPSHOTS and pid not in self._runtime_snapshots:
                    self._runtime_snapshots.pop(next(iter(self._runtime_snapshots)), None)
                self._runtime_snapshots[pid] = snap
            if st is not None:
                st.put_crdt(_NS_RUNTIME_SNAPSHOT, pid, snap.to_dict(), origin_node_id=pid)
            self._publish_bus({"type": "runtime.snapshot.update", **snap.to_dict()})
            return {"accepted": True, "kind": "runtime_snapshot", "snapshot": snap.to_dict()}

        if k == "clipboard":
            ws = str(data.get("workspace_id") or "default").strip()[:128] or "default"
            raw_str = str(data.get("text") or "")
            if len(raw_str.encode("utf-8", errors="replace")) > _MAX_CLIPBOARD_BYTES:
                raise ValueError("clipboard push exceeds max bytes")
            clean_hashes, clean_size = _validate_cas_hashes(
                data.get("cas_chunk_hashes") if isinstance(data.get("cas_chunk_hashes"), (list, tuple)) else (),
                data.get("byte_size", 0),
            )
            if not raw_str and not clean_hashes:
                raise ValueError("clipboard push text or cas_chunk_hashes must be non-empty")
            raw_ts = data.get("ts")
            if raw_ts is not None and (isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)) or not math.isfinite(float(raw_ts))):
                raise ValueError("invalid clipboard timestamp")
            if st is not None:
                self.sync_from_crdt(st)
            clean_text, redacted = self._scrub_clipboard_text(
                raw_str,
                ws,
                pre_redacted=bool(data.get("redacted", False)),
                record_audit=True,
                raise_on_block=True,
            )
            item_ts = min(float(raw_ts), now) if raw_ts is not None else now
            with self._lock:
                prev = self._clipboard_latest.get(ws)
                if prev is not None and math.isfinite(prev.ts) and item_ts < (prev.ts - 0.5):
                    return {"accepted": False, "reason": "stale_clipboard"}
                self._clip_seq = max(self._clip_seq, int(prev.seq) if prev is not None else 0) + 1
                while len(self._clipboard_latest) >= 128 and ws not in self._clipboard_latest:
                    self._clipboard_latest.pop(next(iter(self._clipboard_latest)), None)
                item = ClipboardItem(
                    seq=self._clip_seq,
                    source_node_id=pid,
                    workspace_id=ws,
                    mime_type=str(data.get("mime_type") or "text/plain")[:64],
                    text=clean_text,
                    redacted=redacted,
                    ts=item_ts,
                    cas_chunk_hashes=clean_hashes,
                    byte_size=clean_size,
                )
                self._clipboard_latest[ws] = item
                subs = list(self._clipboard_subs.get(ws, {}).values())
            if st is not None:
                st.put_crdt(_NS_CLIPBOARD, ws, item.to_dict(), origin_node_id=pid)
            ev = {"type": "clipboard.update", **item.to_dict()}
            _deliver_queue_event(subs, ev)
            self._publish_bus(ev)
            return {"accepted": True, "kind": "clipboard", "item": item.to_dict()}

        raise ValueError(f"unsupported continuity push kind: {kind!r}")

    def latest_clipboard(self, workspace_id: str = "default") -> ClipboardItem | None:
        ws = str(workspace_id or "default").strip() or "default"
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        with self._lock:
            return self._clipboard_latest.get(ws)

    def has_clipboard_chunk(self, chunk_hash: str) -> bool:
        """Return True if *chunk_hash* belongs to an active clipboard CAS item."""
        ch = str(chunk_hash or "").strip().lower()
        if not _SHA256_HEX_RE.fullmatch(ch):
            return False
        st = self._resolve_store()
        if st is not None:
            self.sync_from_crdt(st)
        with self._lock:
            return any(ch in item.cas_chunk_hashes for item in self._clipboard_latest.values())

    def sync_from_crdt(self, store: MeshStateStore | None = None) -> dict[str, int]:
        """Hydrate presence, steering leases, resource leases, runtime snapshots & clipboard via CRDT."""
        st = store if store is not None else self._resolve_store()
        if st is None:
            return {"presence": 0, "leases": 0, "resource_leases": 0, "runtime_snapshots": 0, "clipboard": 0}
        now = time.time()
        pres_rows = st.list_crdt(_NS_PRESENCE, include_deleted=True)
        lease_rows = st.list_crdt(_NS_LEASE, include_deleted=True)
        res_fencing_rows = st.list_crdt(_NS_RESOURCE_FENCING, include_deleted=False)
        res_lease_rows = st.list_crdt(_NS_RESOURCE_LEASE, include_deleted=True)
        snap_rows = st.list_crdt(_NS_RUNTIME_SNAPSHOT, include_deleted=True)
        clip_rows = st.list_crdt(_NS_CLIPBOARD, include_deleted=False)

        pres_count = 0
        lease_count = 0
        res_lease_count = 0
        snap_count = 0
        clip_count = 0
        changed_presence_sids: set[str] = set()
        clipboard_events: list[tuple[list[tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]]], dict[str, Any]]] = []
        presence_events: list[tuple[list[tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]]], dict[str, Any]]] = []

        revoked_cache: dict[str, bool] = {}

        def _is_revoked(nid: str) -> bool:
            if not nid:
                return False
            if nid not in revoked_cache:
                revoked_cache[nid] = st.is_revoked(nid)
            return revoked_cache[nid]

        with self._lock:
            for row in pres_rows:
                val = row.value if isinstance(row.value, dict) else {}
                orig = str(row.origin_node_id or "").strip()
                if not orig:
                    continue
                claimed_nid = str(val.get("node_id") or "").strip()
                if claimed_nid and claimed_nid != orig:
                    continue
                if ":" in str(row.key) and not str(row.key).endswith(f":{orig}"):
                    continue
                sid = str(val.get("session_id") or (str(row.key).rsplit(":", 1)[0] if ":" in str(row.key) else "")).strip()
                nid = orig
                if not sid:
                    continue
                if row.deleted or _is_revoked(nid):
                    bucket = self._presence.get(sid)
                    if bucket is not None and bucket.pop(nid, None) is not None:
                        changed_presence_sids.add(sid)
                        if not bucket:
                            self._presence.pop(sid, None)
                    continue
                raw_upd = float(val.get("updated_at") or row.updated_at or 0.0)
                updated_at = min(raw_upd, now + 60.0)
                if now - updated_at > _PRESENCE_TTL_S:
                    continue
                bucket = self._presence.setdefault(sid, {})
                cur = bucket.get(nid)
                if cur is None or updated_at > cur.updated_at:
                    bucket[nid] = DevicePresence(
                        session_id=sid,
                        node_id=nid,
                        device_name=str(val.get("device_name") or nid)[:128],
                        active_file=str(val["active_file"])[:512] if val.get("active_file") else None,
                        active_pty_id=str(val["active_pty_id"])[:128] if val.get("active_pty_id") else None,
                        follow_mode=bool(val.get("follow_mode", False)),
                        cursor_line=int(val["cursor_line"])
                        if val.get("cursor_line") is not None and not isinstance(val.get("cursor_line"), bool)
                        else None,
                        updated_at=updated_at,
                    )
                    changed_presence_sids.add(sid)
                    pres_count += 1

            for sid in changed_presence_sids:
                items = self._prune_presence_locked(sid, now)
                subs = list(self._presence_subs.get(sid, {}).values())
                if subs:
                    presence_events.append((
                        subs,
                        {
                            "type": "presence.update",
                            "session_id": sid,
                            "devices": [p.to_dict() for p in items.values()],
                            "ts": now,
                        },
                    ))

            for row in lease_rows:
                val = row.value if isinstance(row.value, dict) else {}
                sid = str(row.key or val.get("session_id") or "").strip()
                orig = str(row.origin_node_id or "").strip()
                if not sid or not orig:
                    continue
                claimed_holder = str(val.get("holder_node_id") or "").strip()
                if claimed_holder and claimed_holder != orig:
                    continue
                holder = orig
                if row.deleted or _is_revoked(holder):
                    self._leases.pop(sid, None)
                    continue
                expires_at = min(float(val.get("expires_at") or 0.0), now + 300.0)
                acquired_at = min(float(val.get("acquired_at") or 0.0), now + 60.0)
                if expires_at <= now:
                    continue
                cur = self._leases.get(sid)
                if cur is None or cur.expires_at <= now or acquired_at > cur.acquired_at:
                    self._leases[sid] = SteeringLease(
                        session_id=sid,
                        holder_node_id=holder,
                        acquired_at=acquired_at,
                        expires_at=expires_at,
                    )
                    lease_count += 1

            for row in res_fencing_rows:
                val = row.value if isinstance(row.value, dict) else {}
                lkey = str(row.key or val.get("lease_key") or "").strip()
                if not lkey or ":" not in lkey:
                    continue
                proj_id = str(val.get("project_id") or lkey.split(":", 1)[0]).strip()
                raw_hwm = val.get("hwm")
                if isinstance(raw_hwm, int) and not isinstance(raw_hwm, bool) and raw_hwm > 0:
                    self._resource_fencing_hwm[proj_id] = max(self._resource_fencing_hwm.get(proj_id, 0), raw_hwm)
                    self._resource_scope_hwm[lkey] = max(self._resource_scope_hwm.get(lkey, 0), raw_hwm)

            for row in res_lease_rows:
                val = row.value if isinstance(row.value, dict) else {}
                lkey = str(row.key or val.get("lease_key") or "").strip()
                orig = str(row.origin_node_id or "").strip()
                if not lkey or not orig or ":" not in lkey:
                    continue
                claimed_holder = str(val.get("holder_node_id") or "").strip()
                if claimed_holder and claimed_holder != orig:
                    continue
                holder = orig
                proj_id = str(val.get("project_id") or lkey.split(":", 1)[0]).strip()
                raw_tok = val.get("fencing_token")
                if isinstance(raw_tok, int) and not isinstance(raw_tok, bool) and raw_tok > 0:
                    self._resource_fencing_hwm[proj_id] = max(self._resource_fencing_hwm.get(proj_id, 0), raw_tok)
                    self._resource_scope_hwm[lkey] = max(self._resource_scope_hwm.get(lkey, 0), raw_tok)
                if row.deleted or _is_revoked(holder):
                    self._resource_leases.pop(lkey, None)
                    continue
                try:
                    norm_scope = _normalize_resource_scope(str(val.get("scope") or lkey.split(":", 1)[1]))
                except ValueError:
                    continue
                expires_at = min(float(val.get("expires_at") or 0.0), now + 600.0)
                acquired_at = min(float(val.get("acquired_at") or 0.0), now + 60.0)
                if expires_at <= now:
                    continue
                tok = max(1, int(raw_tok or 1))
                self._resource_fencing_hwm[proj_id] = max(self._resource_fencing_hwm.get(proj_id, 0), tok)
                self._resource_scope_hwm[lkey] = max(self._resource_scope_hwm.get(lkey, 0), tok)
                blocked = False
                superseded: list[str] = []
                for existing_k, existing_rl in self._resource_leases.items():
                    if existing_rl.project_id == proj_id and existing_rl.expires_at > now and _resource_scopes_overlap(norm_scope, existing_rl.scope):
                        if (tok, holder) <= (existing_rl.fencing_token, existing_rl.holder_node_id):
                            blocked = True
                            break
                        if existing_k != lkey:
                            superseded.append(existing_k)
                if blocked:
                    continue
                for sk in superseded:
                    self._resource_leases.pop(sk, None)
                self._resource_leases[lkey] = ResourceWriteLease(
                    lease_key=f"{proj_id}:{norm_scope}",
                    project_id=proj_id,
                    scope=norm_scope,
                    holder_node_id=holder,
                    fencing_token=tok,
                    acquired_at=acquired_at,
                    expires_at=expires_at,
                    reason=str(val.get("reason") or "")[:256],
                )
                res_lease_count += 1

            for row in snap_rows:
                val = row.value if isinstance(row.value, dict) else {}
                nid = str(row.key or val.get("node_id") or "").strip()
                orig = str(row.origin_node_id or "").strip()
                if not nid or not orig or nid != orig:
                    continue
                if row.deleted or _is_revoked(nid):
                    self._runtime_snapshots.pop(nid, None)
                    continue
                upd = min(float(val.get("updated_at") or row.updated_at or 0.0), now + 60.0)
                cur_snap = self._runtime_snapshots.get(nid)
                if cur_snap is None or upd > cur_snap.updated_at:
                    try:
                        self._runtime_snapshots[nid] = _sanitize_runtime_snapshot(
                            nid,
                            val.get("active_processes"),
                            val.get("listening_ports"),
                            val.get("detected_runtimes"),
                            upd,
                        )
                        snap_count += 1
                    except ValueError:
                        continue

            for row in clip_rows:
                val = row.value if isinstance(row.value, dict) else {}
                ws = str(row.key or val.get("workspace_id") or "default").strip() or "default"
                orig = str(row.origin_node_id or "").strip()
                if not orig or _is_revoked(orig):
                    continue
                claimed_src = str(val.get("source_node_id") or "").strip()
                if claimed_src and claimed_src != orig:
                    continue
                src_nid = orig
                raw_txt = str(val.get("text") or "")
                try:
                    clean_hashes, clean_size = _validate_cas_hashes(
                        val.get("cas_chunk_hashes") if isinstance(val.get("cas_chunk_hashes"), (list, tuple)) else (),
                        int(val.get("byte_size") or 0),
                    )
                except (ValueError, TypeError):
                    clean_hashes, clean_size = (), 0
                if not raw_txt and not clean_hashes:
                    continue
                encoded = raw_txt.encode("utf-8")
                if len(encoded) > _MAX_CLIPBOARD_BYTES:
                    raw_txt = encoded[:_MAX_CLIPBOARD_BYTES].decode("utf-8", errors="ignore")
                try:
                    raw_txt, redacted = self._scrub_clipboard_text(
                        raw_txt,
                        ws,
                        pre_redacted=bool(val.get("redacted", False)),
                        record_audit=False,
                        raise_on_block=False,
                    )
                except Exception:
                    redacted = bool(val.get("redacted", False))
                    if contains_secret_material(raw_txt):
                        after = remove_secrets(raw_txt, "[DLP REDACTED]")
                        if after != raw_txt:
                            raw_txt = after
                            redacted = True
                seq = int(val.get("seq") or row.lamport_ts or 0)
                ts = min(float(val.get("ts") or row.updated_at or 0.0), now + 60.0)
                cur = self._clipboard_latest.get(ws)
                if cur is None or (ts, seq) > (cur.ts, cur.seq):
                    self._clip_seq = max(self._clip_seq, seq)
                    item = ClipboardItem(
                        seq=seq,
                        source_node_id=src_nid,
                        workspace_id=ws,
                        mime_type=str(val.get("mime_type") or "text/plain")[:64],
                        text=raw_txt,
                        redacted=redacted,
                        ts=ts,
                        cas_chunk_hashes=clean_hashes,
                        byte_size=clean_size,
                    )
                    self._clipboard_latest[ws] = item
                    clip_count += 1
                    subs = list(self._clipboard_subs.get(ws, {}).values())
                    if subs:
                        clipboard_events.append((subs, {"type": "clipboard.update", **item.to_dict()}))

        for subs, ev in presence_events:
            _deliver_queue_event(subs, ev)
        for subs, ev in clipboard_events:
            _deliver_queue_event(subs, ev)
        return {
            "presence": pres_count,
            "leases": lease_count,
            "resource_leases": res_lease_count,
            "runtime_snapshots": snap_count,
            "clipboard": clip_count,
        }

    def subscribe_clipboard(self, workspace_id: str = "default") -> asyncio.Queue[dict[str, Any]]:
        ws = str(workspace_id or "default").strip() or "default"
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._lock:
            self._clipboard_subs.setdefault(ws, {})[id(q)] = (loop, q)
        return q

    def unsubscribe_clipboard(self, q: asyncio.Queue[dict[str, Any]], workspace_id: str = "default") -> None:
        ws = str(workspace_id or "default").strip() or "default"
        with self._lock:
            subs = self._clipboard_subs.get(ws)
            if subs is not None:
                subs.pop(id(q), None)
                if not subs:
                    self._clipboard_subs.pop(ws, None)

    def revoke_peer(self, node_id: str) -> None:
        nid = str(node_id or "").strip()
        if not nid:
            return
        tombstone_pres: list[str] = []
        tombstone_leases: list[str] = []
        tombstone_res_leases: list[str] = []
        with self._lock:
            for sid in list(self._presence.keys()):
                items = self._presence[sid]
                if items.pop(nid, None) is not None:
                    tombstone_pres.append(f"{sid}:{nid}")
                if not items:
                    self._presence.pop(sid, None)
            drop_leases = [sid for sid, lease in self._leases.items() if lease.holder_node_id == nid]
            for sid in drop_leases:
                self._leases.pop(sid, None)
                tombstone_leases.append(sid)
            drop_res = [lk for lk, rl in self._resource_leases.items() if rl.holder_node_id == nid]
            for lk in drop_res:
                self._resource_leases.pop(lk, None)
                tombstone_res_leases.append(lk)
            self._runtime_snapshots.pop(nid, None)
            drop_clips = [ws for ws, item in self._clipboard_latest.items() if item.source_node_id == nid]
            for ws in drop_clips:
                self._clipboard_latest.pop(ws, None)
        st = self._resolve_store()
        if st is not None:
            local_nid = st.get_identity().node_id
            for row in st.list_crdt(_NS_PRESENCE, include_deleted=False):
                val = row.value if isinstance(row.value, dict) else {}
                if str(val.get("node_id") or row.origin_node_id or "") == nid or row.key.endswith(f":{nid}"):
                    if row.key not in tombstone_pres:
                        tombstone_pres.append(row.key)
            for row in st.list_crdt(_NS_LEASE, include_deleted=False):
                val = row.value if isinstance(row.value, dict) else {}
                if str(val.get("holder_node_id") or row.origin_node_id or "") == nid:
                    if row.key not in tombstone_leases:
                        tombstone_leases.append(row.key)
            tombstone_clips: list[str] = []
            for row in st.list_crdt(_NS_RESOURCE_LEASE, include_deleted=False):
                val = row.value if isinstance(row.value, dict) else {}
                if str(val.get("holder_node_id") or row.origin_node_id or "") == nid:
                    if row.key not in tombstone_res_leases:
                        tombstone_res_leases.append(row.key)
            for row in st.list_crdt(_NS_CLIPBOARD, include_deleted=False):
                val = row.value if isinstance(row.value, dict) else {}
                if str(val.get("source_node_id") or row.origin_node_id or "") == nid:
                    if row.key not in tombstone_clips:
                        tombstone_clips.append(row.key)
            for k in tombstone_pres:
                st.put_crdt(_NS_PRESENCE, k, {"node_id": nid, "revoked": True}, deleted=True, origin_node_id=local_nid)
            for sid in tombstone_leases:
                st.put_crdt(_NS_LEASE, sid, {"session_id": sid, "holder_node_id": nid, "revoked": True}, deleted=True, origin_node_id=local_nid)
            for lk in tombstone_res_leases:
                st.put_crdt(_NS_RESOURCE_LEASE, lk, {"lease_key": lk, "holder_node_id": nid, "revoked": True}, deleted=True, origin_node_id=local_nid)
            for ws in tombstone_clips:
                st.put_crdt(_NS_CLIPBOARD, ws, {"workspace_id": ws, "source_node_id": nid, "revoked": True}, deleted=True, origin_node_id=local_nid)
            st.put_crdt(_NS_RUNTIME_SNAPSHOT, nid, {"node_id": nid, "revoked": True}, deleted=True, origin_node_id=local_nid)


_RUNTIME_PROBE_TOOLS = (
    "python3",
    "node",
    "npm",
    "pnpm",
    "uv",
    "go",
    "cargo",
    "rustc",
    "docker",
    "git",
    "ruff",
    "tsc",
)
_BLOCKED_DEV_PORTS = frozenset({2375, 2376, 5432, 6379, 18100, 18200})


def collect_local_runtime_snapshot() -> dict[str, Any]:
    """What this computer tells its peers of itself without being asked: its system and developer runtimes."""
    return {
        "os": sys.platform,
        "installed_runtimes": [name for name in _RUNTIME_PROBE_TOOLS if shutil.which(name) is not None],
    }


def collect_listening_ports(store: MeshStateStore | None = None) -> list[dict[str, Any]]:
    """The ports developer servers listen on here now, tunnelled ones first.

    Runs ``lsof``, or ``netstat`` on Windows, so only for somebody who asked: a peer
    (``/api/mesh/continuity/ports``) or a page of this computer.
    """
    ports: list[dict[str, Any]] = []
    seen: set[int] = set()

    def add(port: Any, label: str, protocol: str) -> None:
        if (isinstance(port, int) and 1024 <= port <= 65535 and port not in _BLOCKED_DEV_PORTS
                and port not in seen and len(ports) < 32):
            seen.add(port)
            ports.append({"port": port, "label": label, "protocol": protocol})

    with contextlib.suppress(Exception):
        for tun in (store or get_mesh_state_store()).list_port_tunnels(active_only=True):
            add(tun.get("remote_port") or tun.get("local_port"), str(tun.get("label") or "tunnel"),
                str(tun.get("protocol") or "http"))
    if sys.platform == "win32":
        with contextlib.suppress(OSError):
            for port, program in windows_listening_programs():
                add(port, program[:40], "http")
    elif shutil.which("lsof"):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            # Its exit status is 1 whenever one process may not be read; what it printed still holds.
            listing = subprocess.run(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN"],
                                     capture_output=True, text=True, timeout=3.0, check=False).stdout
            for line in listing.splitlines()[1:]:
                columns = line.removesuffix("(LISTEN)").split()
                if len(columns) >= 9 and columns[-1].rpartition(":")[2].isdigit():
                    add(int(columns[-1].rpartition(":")[2]), columns[0][:40], "http")
    return sorted(ports, key=lambda item: item["port"])


async def ask_listening_ports(coord: MeshCoordinator, *, node_id: str | None = None,
                              timeout_s: float = 5.0) -> dict[str, list[dict[str, Any]]]:
    """The listening ports of this computer and of every peer that answers, or of ``node_id`` alone."""
    store = coord.store()
    me = (await asyncio.to_thread(store.get_identity)).node_id
    asked: dict[str, Any] = {}
    if node_id in (None, me):
        asked[me] = asyncio.to_thread(collect_listening_ports, store)
    for peer in await asyncio.to_thread(store.list_peers):
        if peer.status != "revoked" and node_id in (None, peer.node_id):
            asked[peer.node_id] = asyncio.wait_for(
                coord._post_to_peer_or_relay(peer, "/api/mesh/continuity/ports", {}, visited=()), timeout_s)
    found: dict[str, list[dict[str, Any]]] = {}
    for node, answer in zip(asked, await asyncio.gather(*asked.values(), return_exceptions=True), strict=True):
        if isinstance(answer, dict):  # a peer's; one that is away, older or does not permit it gives none
            answer = _sanitize_runtime_snapshot(node, (), answer.get("ports"), None, time.time()).listening_ports
        if isinstance(answer, list):
            found[node] = answer
    return found


async def _fetch_clipboard_chunk_stream(
    relay_rpc: Any,
    target_peer: str,
    ch: str,
    *,
    timeout_s: float,
) -> bytes:
    """Fetch a streamed CAS chunk over ``relay_rpc.call_peer_stream`` with strict size/order bounds."""
    qpeer = quote(target_peer, safe="")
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
                or frame_total > _MAX_CLIPBOARD_MEDIA_BYTES
            ):
                stream_errors.append("invalid clipboard chunk stream total_size")
                return
            if expected_total is None:
                expected_total = frame_total
            elif frame_total != expected_total:
                stream_errors.append("inconsistent clipboard chunk stream total_size")
                return
        if bool(frame.get("done")):
            return
        raw_b64 = frame.get("chunk_b64")
        off = frame.get("offset")
        if not isinstance(raw_b64, str) or not isinstance(off, int) or isinstance(off, bool):
            stream_errors.append("malformed clipboard stream chunk frame")
            return
        if off != len(buf):
            stream_errors.append("out-of-order clipboard stream chunk offset")
            return
        try:
            piece = base64.b64decode(raw_b64.encode("ascii"), validate=True)
        except (ValueError, binascii.Error):
            stream_errors.append("invalid base64 in clipboard stream chunk")
            return
        cap = expected_total if expected_total is not None else _MAX_CLIPBOARD_MEDIA_BYTES
        if len(buf) + len(piece) > cap:
            stream_errors.append("clipboard chunk stream exceeds max cap")
            return
        buf.extend(piece)

    st_stream, _ = await relay_rpc.call_peer_stream(
        target_peer,
        "POST",
        f"/api/mesh/nodes/{qpeer}/sync/chunks/{ch}/stream",
        {},
        on_frame=_on_frame,
        idle_timeout_s=timeout_s,
    )
    if stream_errors:
        raise RuntimeError(f"clipboard CAS chunk stream failed for {ch}: {stream_errors[0]}")
    if st_stream != 200:
        raise RuntimeError(f"clipboard CAS chunk stream failed ({st_stream}) for {ch}")
    out = bytes(buf)
    if expected_total is not None and len(out) != expected_total:
        raise ValueError(f"clipboard CAS chunk stream size mismatch for {ch}")
    return out


async def hydrate_clipboard_cas_item(
    relay_rpc: Any,
    item: ClipboardItem,
    *,
    peer_node_id: str | None = None,
    state_dir: Path | None = None,
    fetch_chunk_fn: Any = None,
    timeout_s: float = 15.0,
) -> bytes:
    """Reassemble and SHA-256-verify CAS media chunks for a remote ``ClipboardItem``."""
    if not item.cas_chunk_hashes:
        return item.text.encode("utf-8", errors="replace") if item.text else b""
    chunks_root = (state_dir or get_state_dir()) / "mesh_sync_chunks"
    target_peer = str(peer_node_id or item.source_node_id or "").strip()
    assembled = bytearray()
    for raw_h in item.cas_chunk_hashes:
        ch = str(raw_h or "").strip().lower()
        if not _SHA256_HEX_RE.fullmatch(ch):
            raise ValueError(f"invalid clipboard CAS chunk hash: {raw_h!r}")
        local_path = chunks_root / ch[:2] / ch
        raw_chunk: bytes | None = None
        if not local_path.is_symlink() and local_path.is_file():
            cand = local_path.read_bytes()
            if hashlib.sha256(cand).hexdigest() == ch:
                raw_chunk = cand
        if raw_chunk is None:
            if callable(fetch_chunk_fn):
                fetched = fetch_chunk_fn(target_peer, ch)
                raw_chunk = await fetched if asyncio.iscoroutine(fetched) else bytes(fetched)
            elif relay_rpc is not None and target_peer:
                qpeer = quote(target_peer, safe="")
                st_code, payload = await relay_rpc.call_peer(
                    target_peer,
                    "GET",
                    f"/api/mesh/nodes/{qpeer}/sync/chunks/{ch}",
                    None,
                    timeout_s=timeout_s,
                )
                if st_code == 200 and isinstance(payload, dict) and isinstance(payload.get("content_b64"), str):
                    try:
                        raw_chunk = base64.b64decode(payload["content_b64"].encode("ascii"), validate=True)
                    except (ValueError, binascii.Error) as exc:
                        raise ValueError(f"invalid base64 in clipboard CAS chunk {ch}") from exc
                elif (
                    st_code == 200
                    and isinstance(payload, dict)
                    and payload.get("stream_required") is True
                    and hasattr(relay_rpc, "call_peer_stream")
                ):
                    raw_chunk = await _fetch_clipboard_chunk_stream(
                        relay_rpc,
                        target_peer,
                        ch,
                        timeout_s=timeout_s,
                    )
                else:
                    raise RuntimeError(f"clipboard CAS chunk fetch failed ({st_code}) for {ch}")
            else:
                raise FileNotFoundError(f"missing clipboard CAS chunk {ch}")
            if hashlib.sha256(raw_chunk).hexdigest() != ch:
                raise ValueError(f"clipboard CAS chunk digest mismatch for {ch}")
            local_path.parent.mkdir(parents=True, exist_ok=True)
            if not local_path.exists() and not local_path.is_symlink():
                tmp = local_path.with_name(f".{ch}.{time.time_ns()}.tmp")
                tmp.write_bytes(raw_chunk)
                replace_file(tmp, local_path)
        if len(assembled) + len(raw_chunk) > _MAX_CLIPBOARD_MEDIA_BYTES:
            raise ValueError("hydrated clipboard media exceeds 16 MiB cap")
        assembled.extend(raw_chunk)
    out = bytes(assembled)
    if item.byte_size > 0 and len(out) != item.byte_size:
        raise ValueError(f"clipboard media byte_size mismatch: expected {item.byte_size}, got {len(out)}")
    return out


_HUB_LOCK = threading.Lock()
_DEFAULT_HUB: MeshContinuityHub | None = None


def get_mesh_continuity_hub() -> MeshContinuityHub:
    global _DEFAULT_HUB
    with _HUB_LOCK:
        if _DEFAULT_HUB is None:
            _DEFAULT_HUB = MeshContinuityHub()
        return _DEFAULT_HUB


def reset_mesh_continuity_hub() -> None:
    global _DEFAULT_HUB
    with _HUB_LOCK:
        _DEFAULT_HUB = None


__all__ = [
    "ClipboardItem",
    "DevicePresence",
    "MeshContinuityHub",
    "NodeRuntimeSnapshot",
    "ResourceWriteLease",
    "SteeringLease",
    "ask_listening_ports",
    "collect_listening_ports",
    "collect_local_runtime_snapshot",
    "get_mesh_continuity_hub",
    "hydrate_clipboard_cas_item",
    "register_p2p_continuity_pusher",
    "reset_mesh_continuity_hub",
]
