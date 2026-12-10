"""Live Multi-Device Session Presence, Turn-Steering Lease & DLP-Scrubbed Universal Clipboard."""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import asdict, dataclass
import json
import math
import threading
import time
from typing import Any

from openprogram.state import mesh_state as _mesh_state
from openprogram.state.backend_adapter import (
    distributed_coordination_enabled,
    get_state_backend_adapter,
)
from openprogram.state.dlp import get_dlp_engine
from openprogram.state.mesh_state import MeshStateStore, get_mesh_state_store
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import configured_relational_dialect
from openprogram.state.secret_removal import remove_secrets
from openprogram.state.taint_ledger import contains_secret_material

_MAX_CLIPBOARD_BYTES = 64 * 1024  # 64 KiB
_PRESENCE_TTL_S = 60.0
_NS_PRESENCE = "continuity:presence"
_NS_LEASE = "continuity:lease"
_NS_CLIPBOARD = "continuity:clipboard"
_PRESENCE_PUSH_COALESCE_S = 0.25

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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
        if (
            _mesh_state._DEFAULT_STORE is not None
            or (get_state_dir() / "agents" / "mesh_federation.db").exists()
            or configured_relational_dialect() == "postgres"
        ):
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

    def push_clipboard(
        self,
        text: str,
        *,
        source_node_id: str,
        workspace_id: str = "default",
        mime_type: str = "text/plain",
    ) -> ClipboardItem:
        raw_str = str(text or "")
        raw_bytes = raw_str.encode("utf-8", errors="replace")
        if len(raw_bytes) > _MAX_CLIPBOARD_BYTES:
            raise ValueError(f"clipboard payload exceeds maximum of {_MAX_CLIPBOARD_BYTES} bytes")
        if not raw_str:
            raise ValueError("clipboard text must be non-empty")

        ws = str(workspace_id or "default").strip() or "default"
        # Always enforce DLP + literal credential scrubbing (defense-in-depth) before broadcast.
        engine = get_dlp_engine()
        redacted = False
        clean_text = raw_str
        if engine.is_active(workspace_id=ws):
            dec = engine.inspect_text(
                raw_str,
                direction="mesh_clipboard",
                tool_name="mesh_clipboard",
                workspace_id=ws,
                record_audit=True,
            )
            if dec.blocked:
                raise PermissionError(f"dlp_blocked: {dec.reason or 'sensitive content rejected from mesh clipboard'}")
            if dec.matched:
                clean_text = dec.sanitized_text
                redacted = True
        if contains_secret_material(clean_text):
            after = remove_secrets(clean_text, "[DLP REDACTED]")
            if after != clean_text:
                clean_text = after
                redacted = True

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
            if k == "clipboard" and "sync_memory" not in perms:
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
            exp = min(now + 300.0, max(now + 1.0, exp))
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

        if k == "clipboard":
            ws = str(data.get("workspace_id") or "default").strip()[:128] or "default"
            raw_str = str(data.get("text") or "")
            if not raw_str:
                raise ValueError("clipboard push text must be non-empty")
            if len(raw_str.encode("utf-8", errors="replace")) > _MAX_CLIPBOARD_BYTES:
                raise ValueError("clipboard push exceeds max bytes")
            raw_ts = data.get("ts")
            if raw_ts is not None and (isinstance(raw_ts, bool) or not isinstance(raw_ts, (int, float)) or not math.isfinite(float(raw_ts))):
                raise ValueError("invalid clipboard timestamp")
            if st is not None:
                self.sync_from_crdt(st)
            engine = get_dlp_engine()
            redacted = bool(data.get("redacted", False))
            clean_text = raw_str
            if engine.is_active(workspace_id=ws):
                dec = engine.inspect_text(
                    raw_str,
                    direction="mesh_clipboard",
                    tool_name="mesh_clipboard",
                    workspace_id=ws,
                    record_audit=True,
                )
                if dec.blocked:
                    raise PermissionError(f"dlp_blocked: {dec.reason or 'sensitive content rejected from mesh clipboard'}")
                if dec.matched:
                    clean_text = dec.sanitized_text
                    redacted = True
            if contains_secret_material(clean_text):
                after = remove_secrets(clean_text, "[DLP REDACTED]")
                if after != clean_text:
                    clean_text = after
                    redacted = True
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

    def sync_from_crdt(self, store: MeshStateStore | None = None) -> dict[str, int]:
        """Hydrate presence, steering leases, and clipboard entries replicated via ``MeshStateStore`` CRDT."""
        st = store if store is not None else self._resolve_store()
        if st is None:
            return {"presence": 0, "leases": 0, "clipboard": 0}
        now = time.time()
        pres_rows = st.list_crdt(_NS_PRESENCE, include_deleted=True)
        lease_rows = st.list_crdt(_NS_LEASE, include_deleted=True)
        clip_rows = st.list_crdt(_NS_CLIPBOARD, include_deleted=False)

        pres_count = 0
        lease_count = 0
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
                if not raw_txt:
                    continue
                encoded = raw_txt.encode("utf-8")
                if len(encoded) > _MAX_CLIPBOARD_BYTES:
                    raw_txt = encoded[:_MAX_CLIPBOARD_BYTES].decode("utf-8", errors="ignore")
                redacted = bool(val.get("redacted", False))
                try:
                    dlp = get_dlp_engine()
                    if dlp.is_active(workspace_id=ws):
                        dec = dlp.inspect_text(
                            raw_txt,
                            direction="clipboard",
                            tool_name="mesh_continuity",
                            workspace_id=ws,
                            record_audit=False,
                        )
                        if dec.blocked:
                            raw_txt = "[DLP BLOCKED]"
                            redacted = True
                        elif dec.matched:
                            raw_txt = dec.sanitized_text
                            redacted = True
                except Exception:
                    _log.debug("DLP clipboard CRDT check fallback", exc_info=True)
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
        return {"presence": pres_count, "leases": lease_count, "clipboard": clip_count}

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
            for k in tombstone_pres:
                st.put_crdt(_NS_PRESENCE, k, {"node_id": nid, "revoked": True}, deleted=True, origin_node_id=local_nid)
            for sid in tombstone_leases:
                st.put_crdt(_NS_LEASE, sid, {"session_id": sid, "holder_node_id": nid, "revoked": True}, deleted=True, origin_node_id=local_nid)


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
    "SteeringLease",
    "get_mesh_continuity_hub",
    "register_p2p_continuity_pusher",
    "reset_mesh_continuity_hub",
]
