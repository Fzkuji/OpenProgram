"""Streamable HTTP MCP server transport (JSON-RPC + SSE over /v1/mcp and /api/mcp/http)."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import threading
import time
from typing import Any, Callable
import uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError
from mcp.shared.exceptions import McpError

from openprogram.interfaces.mcp_server.auth import (
    MCP_TOKEN_ENV,
    MCPTokenError,
    authenticate_from_environment,
)
from openprogram.interfaces.mcp_server.contracts import (
    build_structured_content,
    get_mcp_tools,
    validate_tool_call,
)
from openprogram.interfaces.mcp_server.oauth21 import (
    build_www_authenticate_header,
    canonical_origin,
)
from openprogram.interfaces.mcp_server.service import MCPClientContext, MCPService
from openprogram.interfaces.mcp_server.tools import json_result, to_mcp_content
from openprogram.runtime.permissions.authority import mcp_client_authority
from openprogram.state.protocols.mcp_tasks import get_mcp_task_store

_log = logging.getLogger(__name__)
_MCP_PROTOCOL_VERSION = "2025-11-25"
_SUPPORTED_PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")
_MAX_MCP_HTTP_BODY_BYTES = 1_048_576  # 1 MiB
_MCP_HTTP_PATHS = ("/v1/mcp", "/api/mcp/http")
_MCP_SESSIONS_KV_NS = "mcp_http_sessions"
_MCP_EVENTS_KV_NS = "mcp_http_events"
_MCP_ELICIT_REQ_KV_NS = "mcp_elicit_req"
_MCP_ELICIT_RESP_KV_NS = "mcp_elicit_resp"
_MCP_TASK_CANCEL_KV_NS = "mcp_task_cancel"
_MAX_REPLAY_EVENTS = 256
_MAX_RESOURCE_SUBS_PER_SESSION = 128
_MAX_RESOURCE_URI_CHARS = 2048
_MAX_MCP_BATCH_SIZE = 32
_MCP_CLIENT_REQ_KV_NS = "mcp_client_req"
_MCP_CLIENT_RESP_KV_NS = "mcp_client_resp"
_MCP_SESSION_PUBSUB_PREFIX = "mcp:session:"
_MCP_RPC_PUBSUB_PREFIX = "mcp:rpc:"
_LOG_LEVEL_SEVERITY = {
    "debug": 0,
    "info": 1,
    "notice": 2,
    "warning": 3,
    "error": 4,
    "critical": 5,
    "alert": 6,
    "emergency": 7,
}


@dataclass
class MCPHttpSession:
    session_id: str
    client_id: str
    service: MCPService
    created_at: float
    last_used_at: float
    workspace_id: str | None = None
    org_id: str | None = None
    bound_session: str | None = None
    is_wildcard: bool = False
    protocol_version: str = _MCP_PROTOCOL_VERSION
    client_capabilities: dict[str, Any] = field(default_factory=dict)
    logging_level: str = "info"
    notifications: asyncio.Queue[Any] = field(default_factory=lambda: asyncio.Queue(maxsize=256))


_MAX_CONCURRENT_TASKS_PER_SESSION = 16
_MAX_PENDING_ELICITATIONS_PER_SESSION = 32


def _kv_get_raw_and_json(adapter: Any, ns: str, key: str) -> tuple[bytes | None, dict[str, Any] | None]:
    raw = adapter.get(ns, key)
    if raw is None:
        return None, None
    if isinstance(raw, dict):
        encoded = json.dumps(raw, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return encoded, raw
    raw_bytes = bytes(raw) if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8")
    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
        return raw_bytes, obj if isinstance(obj, dict) else None
    except (ValueError, UnicodeDecodeError):
        return raw_bytes, None


def _kv_get_json(adapter: Any, ns: str, key: str) -> dict[str, Any] | None:
    _, obj = _kv_get_raw_and_json(adapter, ns, key)
    return obj


def _kv_set_json(adapter: Any, ns: str, key: str, payload: dict[str, Any], *, ttl_s: float) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    adapter.set(ns, key, encoded, ttl_s=float(ttl_s))


def _kv_delete(adapter: Any, ns: str, key: str) -> None:
    adapter.delete(ns, key)


class MCPHttpSessionManager:
    """Bounded LRU session manager tracking ``Mcp-Session-Id`` lifecycles with HA KV replication."""

    def __init__(
        self,
        *,
        max_sessions: int = 128,
        idle_ttl_s: float = 1800.0,
        clock: Callable[[], float] = time.monotonic,
        adapter: Any | None = None,
    ) -> None:
        self.max_sessions = max(1, int(max_sessions))
        self.idle_ttl_s = max(10.0, float(idle_ttl_s))
        self._clock = clock
        self._adapter = adapter
        self._lock = threading.Lock()
        self._sessions: "OrderedDict[str, MCPHttpSession]" = OrderedDict()
        self._event_logs: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        self._next_seq: dict[str, int] = {}
        self._running_tasks: dict[str, asyncio.Task[Any]] = {}
        self._task_session: dict[str, str] = {}
        self._pending_elicitations: dict[str, tuple[str, asyncio.Future[dict[str, Any]], dict[str, Any] | None]] = {}
        self._pending_client_requests: dict[str, tuple[str, str, asyncio.Future[dict[str, Any]]]] = {}
        self._active_tool_cancels: dict[tuple[str, str], asyncio.Event] = {}
        self._resource_subs: dict[str, set[str]] = {}

    def _resolve_adapter(self) -> Any | None:
        if self._adapter is not None:
            return self._adapter
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                return get_state_backend_adapter()
        except Exception:
            _log.debug("MCP session adapter lookup skipped", exc_info=True)
        return None

    def _evict_expired_locked(self, now: float) -> list[MCPHttpSession]:
        evicted: list[MCPHttpSession] = []
        for sid, sess in list(self._sessions.items()):
            if (now - sess.last_used_at) >= self.idle_ttl_s:
                evicted.append(self._sessions.pop(sid))
                self._event_logs.pop(sid, None)
                self._next_seq.pop(sid, None)
                self._resource_subs.pop(sid, None)
        return evicted

    def _session_meta(self, sess: MCPHttpSession) -> dict[str, Any]:
        now_wall = time.time()
        with self._lock:
            subs = sorted(self._resource_subs.get(sess.session_id, ()))
        return {
            "session_id": sess.session_id,
            "client_id": sess.client_id,
            "workspace_id": sess.workspace_id,
            "org_id": sess.org_id,
            "bound_session": sess.bound_session,
            "is_wildcard": bool(sess.is_wildcard),
            "protocol_version": sess.protocol_version,
            "logging_level": sess.logging_level,
            "client_capabilities": sess.client_capabilities,
            "resource_subs": subs,
            "created_at": now_wall,
            "last_used_at": now_wall,
        }

    def _active_tasks_for_session(self, session_id: str) -> int:
        with self._lock:
            return sum(1 for sid in self._task_session.values() if sid == session_id)

    async def _close_evicted_sessions(self, sessions: list[MCPHttpSession]) -> None:
        if not sessions:
            return
        sids = {s.session_id for s in sessions}
        to_cancel: list[asyncio.Task[Any]] = []
        with self._lock:
            for tid, task_sid in list(self._task_session.items()):
                if task_sid in sids:
                    t = self._running_tasks.pop(tid, None)
                    self._task_session.pop(tid, None)
                    if t is not None and not t.done():
                        to_cancel.append(t)
            for eid, (elicit_sid, fut, _schema) in list(self._pending_elicitations.items()):
                if elicit_sid in sids:
                    self._pending_elicitations.pop(eid, None)
                    if not fut.done():
                        fut.set_result({"action": "cancel"})
            for rid, (req_sid, _kind, fut) in list(self._pending_client_requests.items()):
                if req_sid in sids:
                    self._pending_client_requests.pop(rid, None)
                    if not fut.done():
                        fut.set_result({"error": {"code": -32002, "message": "Session closed"}})
            for (c_sid, c_req), ev in list(self._active_tool_cancels.items()):
                if c_sid in sids:
                    self._active_tool_cancels.pop((c_sid, c_req), None)
                    ev.set()
        for t in to_cancel:
            t.cancel()
        for old_sess in sessions:
            try:
                await old_sess.service.aclose()
            except Exception:
                _log.debug("evicted MCP HTTP session close failed", exc_info=True)

    async def create(
        self,
        client_id: str,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
        bound_session: str | None = None,
        is_wildcard: bool = False,
    ) -> MCPHttpSession:
        sid = f"mcp_{secrets.token_urlsafe(32)}"
        now = self._clock()
        ctx = MCPClientContext(client_id, mcp_client_authority(client_id))
        service = MCPService(
            ctx,
            workspace_id=workspace_id,
            org_id=org_id,
            bound_session=bound_session,
            is_wildcard=is_wildcard,
        )
        sess = MCPHttpSession(
            session_id=sid,
            client_id=client_id,
            service=service,
            created_at=now,
            last_used_at=now,
            workspace_id=workspace_id,
            org_id=org_id,
            bound_session=bound_session,
            is_wildcard=is_wildcard,
        )
        evicted: list[MCPHttpSession] = []
        with self._lock:
            evicted.extend(self._evict_expired_locked(now))
            self._sessions[sid] = sess
            while len(self._sessions) > self.max_sessions:
                old_sid, old_sess = self._sessions.popitem(last=False)
                self._event_logs.pop(old_sid, None)
                self._next_seq.pop(old_sid, None)
                self._resource_subs.pop(old_sid, None)
                evicted.append(old_sess)
        adapter = self._resolve_adapter()
        if adapter is not None:
            meta = self._session_meta(sess)
            await asyncio.to_thread(
                _kv_set_json,
                adapter,
                _MCP_SESSIONS_KV_NS,
                sid,
                meta,
                ttl_s=float(self.idle_ttl_s),
            )
        await self._close_evicted_sessions(evicted)
        return sess

    async def get(self, session_id: str) -> MCPHttpSession | None:
        sess, _err = await self.get_owned(session_id, client_id=None)
        return sess

    async def get_owned(
        self,
        session_id: str,
        *,
        client_id: str | None,
    ) -> tuple[MCPHttpSession | None, int]:
        sid = str(session_id or "").strip()
        if not sid:
            return None, 400
        now = self._clock()
        evicted: list[MCPHttpSession] = []
        err = 0
        with self._lock:
            evicted.extend(self._evict_expired_locked(now))
            sess = self._sessions.get(sid)
            if sess is None:
                err = 404
            elif client_id is not None and not hmac.compare_digest(sess.client_id, client_id):
                sess = None
                err = 403
            else:
                sess.last_used_at = now
                self._sessions.move_to_end(sid)
        await self._close_evicted_sessions(evicted)

        adapter = self._resolve_adapter()
        if adapter is None:
            return sess, err

        raw_before, remote_meta = await asyncio.to_thread(_kv_get_raw_and_json, adapter, _MCP_SESSIONS_KV_NS, sid)
        if not isinstance(remote_meta, dict):
            if sess is not None:
                with self._lock:
                    popped = self._sessions.pop(sid, None)
                    self._event_logs.pop(sid, None)
                    self._next_seq.pop(sid, None)
                    self._resource_subs.pop(sid, None)
                    self._resource_subs.pop(sid, None)
                if popped is not None:
                    try:
                        await popped.service.aclose()
                    except Exception:
                        _log.debug("remotely closed MCP session cleanup failed", exc_info=True)
            return None, (403 if err == 403 else 404)

        owner_cid = str(remote_meta.get("client_id") or "")
        if client_id is not None and not hmac.compare_digest(owner_cid, client_id):
            return None, 403

        if sess is None:
            ctx = MCPClientContext(owner_cid, mcp_client_authority(owner_cid))
            ws_val = remote_meta.get("workspace_id")
            org_val = remote_meta.get("org_id")
            bound_val = remote_meta.get("bound_session")
            wildcard_val = bool(remote_meta.get("is_wildcard", False))
            restored_level = str(remote_meta.get("logging_level") or "info").strip().lower()
            if restored_level not in _LOG_LEVEL_SEVERITY:
                restored_level = "info"
            svc = MCPService(
                ctx,
                workspace_id=ws_val,
                org_id=org_val,
                bound_session=bound_val,
                is_wildcard=wildcard_val,
            )
            svc.set_logging_level(restored_level)
            hydrated = MCPHttpSession(
                session_id=sid,
                client_id=owner_cid,
                service=svc,
                created_at=now,
                last_used_at=now,
                workspace_id=ws_val,
                org_id=org_val,
                bound_session=bound_val,
                is_wildcard=wildcard_val,
                protocol_version=str(remote_meta.get("protocol_version") or _MCP_PROTOCOL_VERSION),
                logging_level=restored_level,
                client_capabilities=(
                    dict(remote_meta["client_capabilities"])
                    if isinstance(remote_meta.get("client_capabilities"), dict)
                    else {}
                ),
            )
            evicted_hyd: list[MCPHttpSession] = []
            with self._lock:
                existing = self._sessions.get(sid)
                if existing is not None:
                    sess = existing
                    sess.last_used_at = now
                    self._sessions.move_to_end(sid)
                else:
                    self._sessions[sid] = hydrated
                    sess = hydrated
                    raw_subs = remote_meta.get("resource_subs")
                    if isinstance(raw_subs, list) and raw_subs:
                        self._resource_subs[sid] = {str(u) for u in raw_subs if isinstance(u, str) and u.strip()}
                    while len(self._sessions) > self.max_sessions:
                        old_sid, old_sess = self._sessions.popitem(last=False)
                        self._event_logs.pop(old_sid, None)
                        self._next_seq.pop(old_sid, None)
                        self._resource_subs.pop(old_sid, None)
                        evicted_hyd.append(old_sess)
            await self._close_evicted_sessions([s for s in evicted_hyd if s is not sess])

        updated_raw = json.dumps(
            {**remote_meta, "last_used_at": time.time()},
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        cas_ok = await asyncio.to_thread(
            adapter.cas,
            _MCP_SESSIONS_KV_NS,
            sid,
            raw_before,
            updated_raw,
            ttl_s=float(self.idle_ttl_s),
        )
        if not cas_ok:
            still_present = await asyncio.to_thread(_kv_get_json, adapter, _MCP_SESSIONS_KV_NS, sid)
            if still_present is None:
                with self._lock:
                    popped = self._sessions.pop(sid, None)
                    self._event_logs.pop(sid, None)
                    self._next_seq.pop(sid, None)
                    self._resource_subs.pop(sid, None)
                if popped is not None:
                    try:
                        await popped.service.aclose()
                    except Exception:
                        _log.debug("CAS race close cleanup failed", exc_info=True)
                return None, 404
        return sess, 0

    async def is_session_alive(self, session_id: str) -> bool:
        """Return True while ``session_id`` remains active locally and in shared KV."""
        sid = str(session_id or "").strip()
        if not sid:
            return False
        adapter = self._resolve_adapter()
        if adapter is None:
            with self._lock:
                return sid in self._sessions
        return await asyncio.to_thread(_kv_get_json, adapter, _MCP_SESSIONS_KV_NS, sid) is not None

    async def publish_notification(self, session_id: str, payload: dict[str, Any]) -> int:
        """Persist and enqueue a sequenced notification for resumable ``Last-Event-ID`` SSE replay."""
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id must not be empty")
        note = dict(payload)
        adapter = self._resolve_adapter()
        if adapter is not None:
            def _append_remote() -> int:
                for _attempt in range(32):
                    if _kv_get_json(adapter, _MCP_SESSIONS_KV_NS, sid) is None:
                        raise LookupError(f"MCP session {sid!r} does not exist")
                    raw_before, doc = _kv_get_raw_and_json(adapter, _MCP_EVENTS_KV_NS, sid)
                    events = list(doc.get("events") or ()) if isinstance(doc, dict) else []
                    prev_seq = int(doc.get("next_seq") or 0) if isinstance(doc, dict) else 0
                    seq = prev_seq + 1
                    events.append({"id": seq, "payload": note})
                    if len(events) > _MAX_REPLAY_EVENTS:
                        events = events[-_MAX_REPLAY_EVENTS:]
                    encoded = json.dumps(
                        {"next_seq": seq, "events": events},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode("utf-8")
                    if adapter.cas(
                        _MCP_EVENTS_KV_NS,
                        sid,
                        raw_before,
                        encoded,
                        ttl_s=float(self.idle_ttl_s),
                    ):
                        return seq
                raise RuntimeError(f"failed to append MCP notification after CAS retries for {sid!r}")

            seq = await asyncio.to_thread(_append_remote)
            pub_fn = getattr(adapter, "publish", None)
            if callable(pub_fn):
                with contextlib.suppress(Exception):
                    wire_note = json.dumps(
                        {"id": seq, "payload": note},
                        ensure_ascii=False,
                        separators=(",", ":"),
                        default=str,
                    )
                    await asyncio.to_thread(pub_fn, f"{_MCP_SESSION_PUBSUB_PREFIX}{sid}", wire_note)
            with self._lock:
                log = self._event_logs.setdefault(sid, [])
                log.append((seq, note))
                if len(log) > _MAX_REPLAY_EVENTS:
                    del log[: len(log) - _MAX_REPLAY_EVENTS]
                self._next_seq[sid] = max(self._next_seq.get(sid, 0), seq)
                sess = self._sessions.get(sid)
        else:
            with self._lock:
                seq = self._next_seq.get(sid, 0) + 1
                self._next_seq[sid] = seq
                log = self._event_logs.setdefault(sid, [])
                log.append((seq, note))
                if len(log) > _MAX_REPLAY_EVENTS:
                    del log[: len(log) - _MAX_REPLAY_EVENTS]
                sess = self._sessions.get(sid)
        if sess is not None:
            try:
                sess.notifications.put_nowait((seq, note))
            except asyncio.QueueFull:
                try:
                    sess.notifications.get_nowait()
                    sess.notifications.put_nowait((seq, note))
                except Exception:
                    _log.debug("enqueue MCP notification queue overflow for %s", sid, exc_info=True)
            except Exception:
                _log.debug("enqueue MCP notification skipped for %s", sid, exc_info=True)
        return seq

    async def replay_notifications(
        self,
        session_id: str,
        *,
        after_id: int = 0,
    ) -> list[tuple[int, dict[str, Any]]]:
        """Return buffered notifications with ``seq > after_id`` in ascending sequence order."""
        sid = str(session_id or "").strip()
        threshold = max(0, int(after_id))
        adapter = self._resolve_adapter()
        out: list[tuple[int, dict[str, Any]]] = []
        if adapter is not None:
            doc = await asyncio.to_thread(_kv_get_json, adapter, _MCP_EVENTS_KV_NS, sid)
            raw_events = doc.get("events") if isinstance(doc, dict) else ()
            if isinstance(raw_events, list):
                for item in raw_events:
                    if not isinstance(item, dict):
                        continue
                    try:
                        seq = int(item.get("id") or 0)
                    except (TypeError, ValueError):
                        continue
                    pl = item.get("payload")
                    if seq > threshold and isinstance(pl, dict):
                        out.append((seq, dict(pl)))
        else:
            with self._lock:
                for seq, pl in self._event_logs.get(sid, ()):
                    if seq > threshold:
                        out.append((seq, dict(pl)))
        out.sort(key=lambda pair: pair[0])
        return out

    async def close(self, session_id: str) -> bool:
        return await self.close_owned(session_id, client_id=None) == 200

    async def close_owned(self, session_id: str, *, client_id: str | None) -> int:
        sid = str(session_id or "").strip()
        adapter = self._resolve_adapter()
        with self._lock:
            sess = self._sessions.get(sid)
            if sess is not None and client_id is not None and not hmac.compare_digest(sess.client_id, client_id):
                return 403
        if adapter is not None:
            remote_meta = await asyncio.to_thread(_kv_get_json, adapter, _MCP_SESSIONS_KV_NS, sid)
            if isinstance(remote_meta, dict):
                owner_cid = str(remote_meta.get("client_id") or "")
                if client_id is not None and not hmac.compare_digest(owner_cid, client_id):
                    return 403
            elif sess is None:
                return 404
            await asyncio.to_thread(_kv_delete, adapter, _MCP_SESSIONS_KV_NS, sid)
            await asyncio.to_thread(_kv_delete, adapter, _MCP_EVENTS_KV_NS, sid)

        with self._lock:
            sess = self._sessions.pop(sid, None)
            self._event_logs.pop(sid, None)
            self._next_seq.pop(sid, None)
            self._resource_subs.pop(sid, None)
        if sess is None and adapter is None:
            return 404
        to_cancel: list[asyncio.Task[Any]] = []
        with self._lock:
            for tid, task_sid in list(self._task_session.items()):
                if task_sid == sid:
                    t = self._running_tasks.pop(tid, None)
                    self._task_session.pop(tid, None)
                    if t is not None and not t.done():
                        to_cancel.append(t)
            for eid, (elicit_sid, fut, _schema) in list(self._pending_elicitations.items()):
                if elicit_sid == sid:
                    self._pending_elicitations.pop(eid, None)
                    if not fut.done():
                        fut.set_result({"action": "cancel"})
            for rid, (req_sid, _kind, fut) in list(self._pending_client_requests.items()):
                if req_sid == sid:
                    self._pending_client_requests.pop(rid, None)
                    if not fut.done():
                        fut.set_result({"error": {"code": -32002, "message": "Session closed"}})
            for (c_sid, c_req), ev in list(self._active_tool_cancels.items()):
                if c_sid == sid:
                    self._active_tool_cancels.pop((c_sid, c_req), None)
                    ev.set()
        for t in to_cancel:
            t.cancel()
        if sess is not None:
            await sess.service.aclose()
        return 200

    async def aclose_all(self) -> int:
        with self._lock:
            items = list(self._sessions.values())
            running = list(self._running_tasks.values())
            elicits = list(self._pending_elicitations.values())
            reqs = list(self._pending_client_requests.values())
            tool_cancels = list(self._active_tool_cancels.values())
            self._sessions.clear()
            self._event_logs.clear()
            self._next_seq.clear()
            self._running_tasks.clear()
            self._task_session.clear()
            self._pending_elicitations.clear()
            self._pending_client_requests.clear()
            self._active_tool_cancels.clear()
            self._resource_subs.clear()
        for ev in tool_cancels:
            ev.set()
        for t in running:
            if not t.done():
                t.cancel()
        for _sid, fut, _schema in elicits:
            if not fut.done():
                fut.set_result({"action": "cancel"})
        for _sid, _kind, fut in reqs:
            if not fut.done():
                fut.set_result({"error": {"code": -32002, "message": "Server shutting down"}})
        for sess in items:
            try:
                await sess.service.aclose()
            except Exception:
                _log.debug("MCP HTTP session shutdown close failed", exc_info=True)
        return len(items)

    def register_background_task(self, task_id: str, session_id: str, task: asyncio.Task[Any]) -> None:
        with self._lock:
            self._running_tasks[task_id] = task
            self._task_session[task_id] = session_id

        def _cleanup(_t: asyncio.Task[Any]) -> None:
            with self._lock:
                self._running_tasks.pop(task_id, None)
                self._task_session.pop(task_id, None)

        task.add_done_callback(_cleanup)

    def cancel_background_task(self, task_id: str) -> bool:
        with self._lock:
            t = self._running_tasks.pop(task_id, None)
            self._task_session.pop(task_id, None)
        if t is not None and not t.done():
            t.cancel()
            return True
        return False

    async def cancel_background_task_async(self, task_id: str) -> bool:
        if self.cancel_background_task(task_id):
            return True
        adapter = self._resolve_adapter()
        if adapter is not None:
            await asyncio.to_thread(adapter.set, _MCP_TASK_CANCEL_KV_NS, task_id, b"1", ttl_s=300.0)
            return True
        return False

    def subscribe_resource(self, session_id: str, uri: str) -> None:
        sid = str(session_id or "").strip()
        target_uri = str(uri or "").strip()
        if not sid or not target_uri or len(target_uri) > _MAX_RESOURCE_URI_CHARS:
            raise ValueError("invalid resource uri")
        with self._lock:
            subs = self._resource_subs.setdefault(sid, set())
            if target_uri not in subs and len(subs) >= _MAX_RESOURCE_SUBS_PER_SESSION:
                raise RuntimeError("too many resource subscriptions for session")
            subs.add(target_uri)

    def unsubscribe_resource(self, session_id: str, uri: str) -> bool:
        sid = str(session_id or "").strip()
        target_uri = str(uri or "").strip()
        with self._lock:
            subs = self._resource_subs.get(sid)
            if not subs or target_uri not in subs:
                return False
            subs.discard(target_uri)
            if not subs:
                self._resource_subs.pop(sid, None)
            return True

    def subscribed_resources(self, session_id: str) -> set[str]:
        sid = str(session_id or "").strip()
        with self._lock:
            return set(self._resource_subs.get(sid, ()))

    def has_running_task(self, task_id: str) -> bool:
        with self._lock:
            return task_id in self._running_tasks

    async def _sync_resource_subs_to_kv(self, session_id: str) -> None:
        adapter = self._resolve_adapter()
        if adapter is None:
            return
        with self._lock:
            subs = sorted(self._resource_subs.get(session_id, ()))

        def _cas_subs() -> None:
            for _ in range(16):
                raw_before, meta = _kv_get_raw_and_json(adapter, _MCP_SESSIONS_KV_NS, session_id)
                if not isinstance(meta, dict):
                    return
                updated = {**meta, "resource_subs": subs}
                encoded = json.dumps(updated, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                if adapter.cas(_MCP_SESSIONS_KV_NS, session_id, raw_before, encoded, ttl_s=float(self.idle_ttl_s)):
                    return

        await asyncio.to_thread(_cas_subs)

    async def subscribe_resource_async(self, session_id: str, uri: str) -> None:
        self.subscribe_resource(session_id, uri)
        await self._sync_resource_subs_to_kv(session_id)

    async def unsubscribe_resource_async(self, session_id: str, uri: str) -> bool:
        removed = self.unsubscribe_resource(session_id, uri)
        if removed:
            await self._sync_resource_subs_to_kv(session_id)
        return removed

    async def notify_resource_updated(self, uri: str, *, workspace_id: str | None = None) -> int:
        target_uri = str(uri or "").strip()
        if not target_uri:
            return 0
        with self._lock:
            targets = [
                sess.session_id
                for sid, sess in self._sessions.items()
                if target_uri in self._resource_subs.get(sid, ())
                and (
                    workspace_id is None
                    or sess.is_wildcard
                    or sess.workspace_id == workspace_id
                )
            ]
        notified = 0
        notified_ids: list[str] = []
        frame = {
            "jsonrpc": "2.0",
            "method": "notifications/resources/updated",
            "params": {"uri": target_uri},
        }
        for sid in targets:
            with contextlib.suppress(Exception):
                await self.publish_notification(sid, frame)
                notified += 1
                notified_ids.append(sid)
        adapter = self._resolve_adapter()
        if adapter is not None:
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    adapter.publish,
                    "mcp_res_updated",
                    json.dumps(
                        {"uri": target_uri, "workspace_id": workspace_id, "already_notified": notified_ids},
                        separators=(",", ":"),
                    ),
                )
        return notified

    async def request_elicitation(
        self,
        session_id: str,
        *,
        message: str,
        requested_schema: dict[str, Any] | None = None,
        url: str | None = None,
        timeout_s: float = 30.0,
    ) -> dict[str, Any]:
        """Push an ``elicitation/create`` server->client request over SSE and await response."""
        sid = str(session_id or "").strip()
        safe_url: str | None = None
        if url is not None:
            from openprogram.host.security.url_policy import URLPolicyError, URLTrustClass, evaluate_url

            try:
                decision = await asyncio.to_thread(
                    evaluate_url,
                    "mcp_elicitation",
                    "GET",
                    str(url),
                    trust_class=URLTrustClass.UNTRUSTED_PUBLIC,
                )
                safe_url = decision.normalized_url
            except URLPolicyError as exc:
                raise ValueError(f"forbidden elicitation URL: {exc.reason}") from exc
        if requested_schema is not None:
            Draft202012Validator.check_schema(requested_schema)
        elicit_req_id = f"elicit_{secrets.token_urlsafe(10)}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        with self._lock:
            pending_for_sid = sum(1 for owner, _f, _s in self._pending_elicitations.values() if owner == sid)
            if pending_for_sid >= _MAX_PENDING_ELICITATIONS_PER_SESSION:
                raise RuntimeError("too many pending elicitations for session")
            self._pending_elicitations[elicit_req_id] = (sid, fut, requested_schema)
        params: dict[str, Any] = {"message": str(message or "")}
        if safe_url is not None:
            params["mode"] = "url"
            params["url"] = safe_url
            params["elicitationId"] = elicit_req_id
        else:
            params["mode"] = "form"
            if requested_schema is not None:
                params["requestedSchema"] = requested_schema

        adapter = self._resolve_adapter()
        eff_timeout = max(0.05, float(timeout_s))
        rpc_ch = f"{_MCP_RPC_PUBSUB_PREFIX}{elicit_req_id}"
        rpc_cursor = 0
        if adapter is not None:
            head_fn = getattr(adapter, "head_seq", None)
            if callable(head_fn):
                with contextlib.suppress(Exception):
                    rpc_cursor = max(0, int(await asyncio.to_thread(head_fn, rpc_ch)))
            await asyncio.to_thread(
                _kv_set_json,
                adapter,
                _MCP_ELICIT_REQ_KV_NS,
                elicit_req_id,
                {"session_id": sid, "schema": requested_schema},
                ttl_s=max(10.0, eff_timeout + 5.0),
            )

        async def _poll_remote_response() -> None:
            nonlocal rpc_cursor
            if adapter is None:
                return
            replay_fn = getattr(adapter, "replay_since", None)
            while not fut.done():
                if callable(replay_fn):
                    with contextlib.suppress(Exception):
                        rows = await asyncio.to_thread(replay_fn, rpc_ch, rpc_cursor, limit=4)
                        for rseq, rraw in rows:
                            rpc_cursor = max(rpc_cursor, int(rseq))
                            rdoc = json.loads(rraw) if isinstance(rraw, str) else rraw
                            if isinstance(rdoc, dict) and not fut.done():
                                fut.set_result(rdoc)
                                return
                remote_resp = await asyncio.to_thread(
                    _kv_get_json, adapter, _MCP_ELICIT_RESP_KV_NS, elicit_req_id
                )
                if isinstance(remote_resp, dict) and not fut.done():
                    fut.set_result(remote_resp)
                    return
                await asyncio.sleep(0.02)

        poll_task = asyncio.create_task(_poll_remote_response()) if adapter is not None else None
        try:
            await self.publish_notification(
                sid,
                {"jsonrpc": "2.0", "id": elicit_req_id, "method": "elicitation/create", "params": params},
            )
            return await asyncio.wait_for(fut, timeout=eff_timeout)
        except TimeoutError:
            return {"action": "cancel"}
        finally:
            if poll_task is not None and not poll_task.done():
                poll_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await poll_task
            with self._lock:
                self._pending_elicitations.pop(elicit_req_id, None)
            if adapter is not None:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(adapter.delete, _MCP_ELICIT_REQ_KV_NS, elicit_req_id)
                    await asyncio.to_thread(adapter.delete, _MCP_ELICIT_RESP_KV_NS, elicit_req_id)

    @staticmethod
    def _validate_elicitation_payload(
        payload: dict[str, Any],
        schema: dict[str, Any] | None,
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        if "error" in payload and isinstance(payload["error"], dict):
            return True, None, {"action": "decline", "error": payload["error"]}
        res = payload.get("result")
        if not isinstance(res, dict):
            return False, "elicitation response result must be an object", None
        action = str(res.get("action") or "").strip().lower()
        if action not in {"accept", "decline", "cancel"}:
            return False, f"invalid elicitation action: {action!r}", None
        content = res.get("content")
        if action == "accept" and schema is not None:
            try:
                Draft202012Validator(schema).validate(content if isinstance(content, dict) else {})
            except JsonSchemaValidationError as exc:
                return False, f"elicitation content failed schema validation: {exc.message}", None
        out: dict[str, Any] = {"action": action}
        if action == "accept" and content is not None:
            out["content"] = content
        return True, None, out

    def resolve_client_response(self, session_id: str, req_id: str, payload: dict[str, Any]) -> tuple[bool, str | None]:
        """Match an incoming client JSON-RPC response against pending server-initiated requests."""
        key = str(req_id or "").strip()
        with self._lock:
            entry = self._pending_elicitations.get(key)
            if entry is not None:
                owner_sid, fut, schema = entry
                if owner_sid != session_id:
                    return False, "session mismatch"
                ok, err, out = self._validate_elicitation_payload(payload, schema)
                if not ok or out is None:
                    return False, err
                self._pending_elicitations.pop(key, None)
                if not fut.done():
                    fut.set_result(out)
                return True, None
            req_entry = self._pending_client_requests.get(key)
            if req_entry is None:
                return False, "unknown request id"
            owner_sid, kind, fut = req_entry
            if owner_sid != session_id:
                return False, "session mismatch"
            ok, err, out = self._validate_generic_client_payload(kind, payload)
            if not ok or out is None:
                return False, err
            self._pending_client_requests.pop(key, None)
            if not fut.done():
                fut.set_result(out)
        return True, None

    @staticmethod
    def _validate_generic_client_payload(
        kind: str,
        payload: dict[str, Any],
    ) -> tuple[bool, str | None, dict[str, Any] | None]:
        if "error" in payload and isinstance(payload["error"], dict):
            return True, None, {"error": payload["error"]}
        res = payload.get("result")
        if not isinstance(res, dict):
            return False, f"{kind} response result must be an object", None
        if kind == "roots/list" and not isinstance(res.get("roots"), list):
            return False, "roots/list response result.roots must be a list", None
        return True, None, res

    async def _request_client_rpc(
        self,
        session_id: str,
        *,
        method: str,
        prefix: str,
        params: dict[str, Any],
        timeout_s: float,
    ) -> dict[str, Any]:
        sid = str(session_id or "").strip()
        rpc_id = f"{prefix}_{secrets.token_urlsafe(10)}"
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        with self._lock:
            pending_for_sid = sum(
                1 for owner, _k, _f in self._pending_client_requests.values() if owner == sid
            )
            if pending_for_sid >= _MAX_PENDING_ELICITATIONS_PER_SESSION:
                raise RuntimeError("too many pending server-to-client requests for session")
            self._pending_client_requests[rpc_id] = (sid, method, fut)

        adapter = self._resolve_adapter()
        eff_timeout = max(0.05, float(timeout_s))
        rpc_ch = f"{_MCP_RPC_PUBSUB_PREFIX}{rpc_id}"
        rpc_cursor = 0
        if adapter is not None:
            head_fn = getattr(adapter, "head_seq", None)
            if callable(head_fn):
                with contextlib.suppress(Exception):
                    rpc_cursor = max(0, int(await asyncio.to_thread(head_fn, rpc_ch)))
            await asyncio.to_thread(
                _kv_set_json,
                adapter,
                _MCP_CLIENT_REQ_KV_NS,
                rpc_id,
                {"session_id": sid, "method": method},
                ttl_s=max(10.0, eff_timeout + 5.0),
            )

        async def _poll_remote_response() -> None:
            nonlocal rpc_cursor
            if adapter is None:
                return
            replay_fn = getattr(adapter, "replay_since", None)
            while not fut.done():
                if callable(replay_fn):
                    with contextlib.suppress(Exception):
                        rows = await asyncio.to_thread(replay_fn, rpc_ch, rpc_cursor, limit=4)
                        for rseq, rraw in rows:
                            rpc_cursor = max(rpc_cursor, int(rseq))
                            rdoc = json.loads(rraw) if isinstance(rraw, str) else rraw
                            if isinstance(rdoc, dict) and not fut.done():
                                fut.set_result(rdoc)
                                return
                remote_resp = await asyncio.to_thread(
                    _kv_get_json, adapter, _MCP_CLIENT_RESP_KV_NS, rpc_id
                )
                if isinstance(remote_resp, dict) and not fut.done():
                    fut.set_result(remote_resp)
                    return
                await asyncio.sleep(0.02)

        poll_task = asyncio.create_task(_poll_remote_response()) if adapter is not None else None
        try:
            await self.publish_notification(
                sid,
                {"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params},
            )
            return await asyncio.wait_for(fut, timeout=eff_timeout)
        except TimeoutError:
            return {"error": {"code": -32000, "message": f"{method} timed out"}}
        finally:
            if poll_task is not None and not poll_task.done():
                poll_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await poll_task
            with self._lock:
                self._pending_client_requests.pop(rpc_id, None)
            if adapter is not None:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(adapter.delete, _MCP_CLIENT_REQ_KV_NS, rpc_id)
                    await asyncio.to_thread(adapter.delete, _MCP_CLIENT_RESP_KV_NS, rpc_id)

    async def request_sampling(
        self,
        session_id: str,
        *,
        messages: list[dict[str, Any]],
        system_prompt: str | None = None,
        model_preferences: dict[str, Any] | None = None,
        max_tokens: int = 1024,
        include_context: str = "none",
        tools: list[dict[str, Any]] | None = None,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        """Push a ``sampling/createMessage`` server->client request over SSE and await response."""
        params: dict[str, Any] = {
            "messages": list(messages),
            "maxTokens": max(1, int(max_tokens)),
            "includeContext": include_context,
        }
        if system_prompt is not None:
            params["systemPrompt"] = system_prompt
        if model_preferences is not None:
            params["modelPreferences"] = dict(model_preferences)
        if tools is not None:
            params["tools"] = list(tools)
        return await self._request_client_rpc(
            session_id,
            method="sampling/createMessage",
            prefix="sample",
            params=params,
            timeout_s=timeout_s,
        )

    async def request_roots(
        self,
        session_id: str,
        *,
        timeout_s: float = 15.0,
    ) -> dict[str, Any]:
        """Push a ``roots/list`` server->client request over SSE and await response."""
        return await self._request_client_rpc(
            session_id,
            method="roots/list",
            prefix="roots",
            params={},
            timeout_s=timeout_s,
        )

    async def notify_log(
        self,
        session_id: str,
        *,
        level: str,
        data: Any,
        logger_name: str | None = None,
    ) -> bool:
        """Emit ``notifications/message`` if ``level`` meets the session's severity threshold."""
        norm = str(level or "info").strip().lower()
        sev = _LOG_LEVEL_SEVERITY.get(norm)
        if sev is None:
            return False
        sess, err = await self.get_owned(session_id, client_id=None)
        if err or sess is None:
            return False
        threshold = _LOG_LEVEL_SEVERITY.get(sess.logging_level, 1)
        if sev < threshold:
            return False
        params: dict[str, Any] = {"level": norm, "data": data}
        if logger_name:
            params["logger"] = str(logger_name)
        await self.publish_notification(
            session_id,
            {"jsonrpc": "2.0", "method": "notifications/message", "params": params},
        )
        return True

    async def resolve_client_response_async(
        self,
        session_id: str,
        req_id: str,
        payload: dict[str, Any],
    ) -> tuple[bool, str | None]:
        """Resolve server-to-client requests locally or forward validated response via distributed KV."""
        ok, err = self.resolve_client_response(session_id, req_id, payload)
        if ok or err != "unknown request id":
            return ok, err
        adapter = self._resolve_adapter()
        if adapter is None:
            return False, err
        key = str(req_id or "").strip()
        meta = await asyncio.to_thread(_kv_get_json, adapter, _MCP_ELICIT_REQ_KV_NS, key)
        if isinstance(meta, dict):
            if str(meta.get("session_id") or "") != session_id:
                return False, "session mismatch"
            schema = meta.get("schema") if isinstance(meta.get("schema"), dict) else None
            v_ok, v_err, out = self._validate_elicitation_payload(payload, schema)
            if not v_ok or out is None:
                return False, v_err
            await asyncio.to_thread(_kv_set_json, adapter, _MCP_ELICIT_RESP_KV_NS, key, out, ttl_s=60.0)
            pub_fn = getattr(adapter, "publish", None)
            if callable(pub_fn):
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        pub_fn,
                        f"{_MCP_RPC_PUBSUB_PREFIX}{key}",
                        json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str),
                    )
            return True, None
        cmeta = await asyncio.to_thread(_kv_get_json, adapter, _MCP_CLIENT_REQ_KV_NS, key)
        if not isinstance(cmeta, dict):
            return False, "unknown request id"
        if str(cmeta.get("session_id") or "") != session_id:
            return False, "session mismatch"
        kind = str(cmeta.get("method") or "client")
        v_ok, v_err, out = self._validate_generic_client_payload(kind, payload)
        if not v_ok or out is None:
            return False, v_err
        await asyncio.to_thread(_kv_set_json, adapter, _MCP_CLIENT_RESP_KV_NS, key, out, ttl_s=60.0)
        pub_fn = getattr(adapter, "publish", None)
        if callable(pub_fn):
            with contextlib.suppress(Exception):
                await asyncio.to_thread(
                    pub_fn,
                    f"{_MCP_RPC_PUBSUB_PREFIX}{key}",
                    json.dumps(out, ensure_ascii=False, separators=(",", ":"), default=str),
                )
        return True, None


def _jsonrpc_error(req_id: Any, code: int, message: str, *, data: Any = None) -> dict[str, Any]:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _session_allowed_for_caller(session: MCPHttpSession, target_session_id: str) -> bool:
    if session.is_wildcard:
        return True
    sid = str(target_session_id or "").strip()
    if not sid:
        return False
    if session.bound_session is not None and sid != session.bound_session:
        return False
    if not session.workspace_id:
        return False
    try:
        from openprogram.runtime.execution.projections.public import project_id_for_session

        return project_id_for_session(sid) == session.workspace_id
    except Exception:
        return False


def _filter_sessions_list_result(session: MCPHttpSession, result: Any) -> Any:
    if session.is_wildcard or getattr(result, "is_error", False):
        return result
    content = getattr(result, "content", None) or ()
    if not content:
        return result
    raw_text = getattr(content[0], "text", "")
    try:
        rows = json.loads(raw_text)
    except ValueError:
        return json_result([], is_error=False)
    if not isinstance(rows, list):
        return json_result([], is_error=False)
    filtered = [
        row
        for row in rows
        if isinstance(row, dict) and _session_allowed_for_caller(session, str(row.get("id") or ""))
    ]
    return json_result(filtered)


async def _execute_mcp_tool_call(
    session: MCPHttpSession,
    name: str,
    arguments: dict[str, Any],
    call_req_id: str,
    *,
    manager: MCPHttpSessionManager | None = None,
) -> tuple[dict[str, Any] | None, tuple[int, str] | None]:
    """Execute one validated MCP wrapper tool call and return ``(call_tool_result_dict, rpc_err)``."""
    service = session.service
    if name == "sessions_list":
        result = await asyncio.to_thread(service.sessions_list)
        result = await asyncio.to_thread(_filter_sessions_list_result, session, result)
    elif name == "session_get":
        target_sid = str(arguments["session_id"])
        if not await asyncio.to_thread(_session_allowed_for_caller, session, target_sid):
            return None, (-32003, "Forbidden: cross-workspace session access denied")
        result = await asyncio.to_thread(service.session_get, target_sid)
    elif name == "prompt_send":
        target_sid = arguments.get("session_id")
        if not session.is_wildcard:
            if not isinstance(target_sid, str) or not target_sid.strip():
                return None, (-32003, "Forbidden: scoped callers must specify an owned session_id")
            if not await asyncio.to_thread(_session_allowed_for_caller, session, target_sid):
                return None, (-32003, "Forbidden: cross-workspace session access denied")
        result = await service.prompt_send(
            arguments["prompt"],
            session_id=target_sid,
            request_id=call_req_id,
        )
    elif name == "prompt_cancel":
        target_sid = str(arguments["session_id"])
        if not await asyncio.to_thread(_session_allowed_for_caller, session, target_sid):
            return None, (-32003, "Forbidden: cross-workspace session access denied")
        result = await service.prompt_cancel(target_sid)
    elif name == "tools_list":
        result = await asyncio.to_thread(service.tools_list)
    elif name == "live_status":
        result = await asyncio.to_thread(service.live_status)
    elif name == "live_annotate":
        result = await asyncio.to_thread(
            service.live_annotate,
            arguments["x"],
            arguments["y"],
            width=arguments.get("width", 0.0),
            height=arguments.get("height", 0.0),
            label=arguments.get("label", ""),
            kind=arguments.get("kind", "pin"),
        )
    elif name == "live_request":
        result = await service.live_request(arguments["task"])
    else:
        if not session.is_wildcard:
            return None, (-32003, "Forbidden: runtime tool_call requires owner/wildcard scope")
        cancel_ev = asyncio.Event()
        if manager is not None:
            with manager._lock:
                manager._active_tool_cancels[(session.session_id, call_req_id)] = cancel_ev
        try:
            result = await service.tool_call(
                arguments["name"],
                arguments.get("arguments", {}),
                call_id=call_req_id,
                cancel_event=cancel_ev,
                on_progress=None,
            )
        finally:
            if manager is not None:
                with manager._lock:
                    manager._active_tool_cancels.pop((session.session_id, call_req_id), None)
    content = [
        block.model_dump(mode="json", exclude_none=True)
        for block in to_mcp_content(result)
    ]
    call_res: dict[str, Any] = {"content": content, "isError": bool(result.is_error)}
    structured = build_structured_content(name, result)
    if structured is not None:
        call_res["structuredContent"] = structured
    return call_res, None


async def handle_jsonrpc_message(
    session: MCPHttpSession,
    payload: dict[str, Any],
    *,
    manager: MCPHttpSessionManager | None = None,
    is_local_loopback: bool = False,
) -> dict[str, Any] | None:
    """Dispatch a single MCP JSON-RPC 2.0 request/notification against ``session.service``."""
    method = str(payload.get("method") or "").strip()
    has_id = "id" in payload and payload.get("id") is not None
    req_id = payload.get("id")
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

    if payload.get("jsonrpc") != "2.0" or not method:
        return _jsonrpc_error(req_id, -32600, "Invalid JSON-RPC request")

    if method == "notifications/cancelled" and not has_id:
        req_cancel_id = params.get("requestId")
        task_cancel_id = params.get("taskId")
        reason = str(params.get("reason") or "cancelled").strip() or "cancelled"
        if task_cancel_id:
            tid = str(task_cancel_id).strip()
            await asyncio.to_thread(get_mcp_task_store().cancel_task, tid, client_id=session.client_id)
            if manager is not None:
                await manager.cancel_background_task_async(tid)
        if req_cancel_id is not None:
            req_key = str(req_cancel_id)
            if manager is not None:
                with manager._lock:
                    tool_ev = manager._active_tool_cancels.get((session.session_id, req_key))
                if tool_ev is not None:
                    tool_ev.set()
            await session.service.cancel_request(req_key, reason=reason)
        return None

    if method == "notifications/initialized" and not has_id:
        return None

    if method == "initialize":
        req_ver = str(params.get("protocolVersion") or "").strip()
        negotiated = req_ver if req_ver in _SUPPORTED_PROTOCOL_VERSIONS else _MCP_PROTOCOL_VERSION
        session.protocol_version = negotiated
        caps = params.get("capabilities")
        if isinstance(caps, dict):
            session.client_capabilities = dict(caps)
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"subscribe": True, "listChanged": False},
                    "prompts": {"listChanged": False},
                    "completions": {},
                    "logging": {},
                    "tasks": {
                        "list": {},
                        "cancel": {},
                        "requests": {"tools": {"call": {}}},
                    },
                },
                "serverInfo": {"name": "openprogram", "version": "1"},
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        allow_live = bool(is_local_loopback and session.service.live_control_enabled())
        tools_payload = [
            t.model_dump(mode="json", exclude_none=True)
            for t in get_mcp_tools(include_live_control=allow_live)
        ]
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools_payload}}

    if method == "tools/call":
        name = str(params.get("name") or "").strip()
        raw_args = params.get("arguments")
        if raw_args is not None and not isinstance(raw_args, dict):
            return _jsonrpc_error(req_id, -32602, "arguments must be an object")
        task_params = params.get("task")
        allow_live = bool(is_local_loopback and session.service.live_control_enabled())
        try:
            arguments = validate_tool_call(name, raw_args, include_live_control=allow_live)
            call_req_id = str(req_id if req_id is not None else uuid.uuid4().hex[:12])

            if isinstance(task_params, dict):
                if manager is not None and manager._active_tasks_for_session(session.session_id) >= _MAX_CONCURRENT_TASKS_PER_SESSION:
                    return _jsonrpc_error(req_id, -32002, "Too many concurrent background tasks for session")
                ttl_ms = task_params.get("ttl")
                poll_ms = task_params.get("pollInterval")
                if ttl_ms is not None and (
                    isinstance(ttl_ms, bool)
                    or not isinstance(ttl_ms, (int, float))
                    or not math.isfinite(ttl_ms)
                ):
                    return _jsonrpc_error(req_id, -32602, "task.ttl must be a finite integer")
                if poll_ms is not None and (
                    isinstance(poll_ms, bool)
                    or not isinstance(poll_ms, (int, float))
                    or not math.isfinite(poll_ms)
                ):
                    return _jsonrpc_error(req_id, -32602, "task.pollInterval must be a finite integer")
                tstore = get_mcp_task_store()
                trec = await asyncio.to_thread(
                    tstore.create_task,
                    session_id=session.session_id,
                    client_id=session.client_id,
                    tool_name=name,
                    workspace_id=session.workspace_id,
                    org_id=session.org_id,
                    ttl_ms=int(ttl_ms) if isinstance(ttl_ms, (int, float)) else None,
                    poll_interval_ms=int(poll_ms) if isinstance(poll_ms, (int, float)) else None,
                    status_message=f"Running {name}",
                )

                async def _run_task_bg() -> None:
                    bg_self = asyncio.current_task()
                    adapter = manager._resolve_adapter() if manager is not None else None
                    cancel_watcher: asyncio.Task[None] | None = None

                    async def _watch_mcp_cancel() -> None:
                        if adapter is None:
                            return
                        while True:
                            await asyncio.sleep(0.25)
                            raw = await asyncio.to_thread(adapter.get, _MCP_TASK_CANCEL_KV_NS, trec.task_id)
                            if raw is not None and bg_self is not None and not bg_self.done():
                                bg_self.cancel()
                                return

                    if adapter is not None:
                        cancel_watcher = asyncio.create_task(_watch_mcp_cancel())
                    try:
                        call_res, rpc_err = await _execute_mcp_tool_call(
                            session, name, arguments, call_req_id, manager=manager
                        )
                        if rpc_err is not None:
                            updated = await asyncio.to_thread(
                                tstore.update_task,
                                trec.task_id,
                                status="failed",
                                status_message=rpc_err[1],
                                error={"code": rpc_err[0], "message": rpc_err[1]},
                            )
                        else:
                            assert call_res is not None
                            st = "failed" if call_res.get("isError") else "completed"
                            updated = await asyncio.to_thread(
                                tstore.update_task,
                                trec.task_id,
                                status=st,
                                status_message="Completed" if st == "completed" else "Tool returned error",
                                result=call_res,
                            )
                    except asyncio.CancelledError:
                        updated = await asyncio.to_thread(
                            tstore.update_task,
                            trec.task_id,
                            status="cancelled",
                            status_message="Cancelled",
                        )
                        if updated is not None and manager is not None:
                            try:
                                await manager.publish_notification(
                                    session.session_id,
                                    {
                                        "jsonrpc": "2.0",
                                        "method": "notifications/tasks/status",
                                        "params": updated.to_mcp_task_dict(),
                                    },
                                )
                            except Exception:
                                _log.debug("task cancel notification skipped", exc_info=True)
                        raise
                    except Exception:
                        updated = await asyncio.to_thread(
                            tstore.update_task,
                            trec.task_id,
                            status="failed",
                            status_message="MCP tool execution failed",
                            error={"code": -32000, "message": "MCP tool execution failed"},
                        )
                    finally:
                        if cancel_watcher is not None and not cancel_watcher.done():
                            cancel_watcher.cancel()
                            with contextlib.suppress(asyncio.CancelledError, Exception):
                                await cancel_watcher
                        if adapter is not None:
                            with contextlib.suppress(Exception):
                                await asyncio.to_thread(adapter.delete, _MCP_TASK_CANCEL_KV_NS, trec.task_id)
                    if updated is not None and manager is not None:
                        try:
                            await manager.publish_notification(
                                session.session_id,
                                {
                                    "jsonrpc": "2.0",
                                    "method": "notifications/tasks/status",
                                    "params": updated.to_mcp_task_dict(),
                                },
                            )
                        except Exception:
                            _log.debug("task status notification publish skipped", exc_info=True)

                bg_task = asyncio.create_task(_run_task_bg(), name=f"mcp-task:{trec.task_id}")
                if manager is not None:
                    manager.register_background_task(trec.task_id, session.session_id, bg_task)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"task": trec.to_mcp_task_dict()},
                }

            call_res, rpc_err = await _execute_mcp_tool_call(
                session, name, arguments, call_req_id, manager=manager
            )
            if rpc_err is not None:
                return _jsonrpc_error(req_id, rpc_err[0], rpc_err[1])
            return {"jsonrpc": "2.0", "id": req_id, "result": call_res}
        except McpError as exc:
            return _jsonrpc_error(
                req_id,
                getattr(exc.error, "code", -32602),
                getattr(exc.error, "message", "Invalid MCP parameters"),
                data=getattr(exc.error, "data", None),
            )
        except Exception:
            _log.debug("MCP HTTP tools/call failed for %s", name, exc_info=True)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": "MCP tool execution failed"}],
                    "isError": True,
                },
            }

    if method == "tasks/get":
        tid = str(params.get("taskId") or "").strip()
        trec, terr = await asyncio.to_thread(get_mcp_task_store().get_task, tid, client_id=session.client_id)
        if terr == 403:
            return _jsonrpc_error(req_id, -32003, "Forbidden: task owned by another client")
        if trec is None:
            return _jsonrpc_error(req_id, -32001, "Unknown or expired taskId")
        return {"jsonrpc": "2.0", "id": req_id, "result": trec.to_mcp_task_dict()}

    if method == "tasks/result":
        tid = str(params.get("taskId") or "").strip()
        trec, terr = await asyncio.to_thread(get_mcp_task_store().get_task, tid, client_id=session.client_id)
        if terr == 403:
            return _jsonrpc_error(req_id, -32003, "Forbidden: task owned by another client")
        if trec is None:
            return _jsonrpc_error(req_id, -32001, "Unknown or expired taskId")
        if trec.status in ("working", "input_required") and manager is not None:
            bg: asyncio.Task[Any] | None = None
            with manager._lock:
                bg = manager._running_tasks.get(tid)
            if bg is not None and not bg.done():
                try:
                    await asyncio.wait_for(asyncio.shield(bg), timeout=10.0)
                except (TimeoutError, asyncio.CancelledError):
                    pass
                trec, terr = await asyncio.to_thread(get_mcp_task_store().get_task, tid, client_id=session.client_id)
                if trec is None:
                    return _jsonrpc_error(req_id, -32001, "Unknown or expired taskId")
        if trec.status == "cancelled":
            return _jsonrpc_error(req_id, -32002, "Task was cancelled")
        if trec.error is not None and trec.result is None:
            return _jsonrpc_error(
                req_id,
                int(trec.error.get("code", -32000)),
                str(trec.error.get("message", "Task failed")),
            )
        if trec.result is not None:
            res_payload = dict(trec.result)
            meta = dict(res_payload.get("_meta") or {}) if isinstance(res_payload.get("_meta"), dict) else {}
            meta["io.modelcontextprotocol/related-task"] = {"taskId": trec.task_id}
            res_payload["_meta"] = meta
            return {"jsonrpc": "2.0", "id": req_id, "result": res_payload}
        return _jsonrpc_error(req_id, -32002, f"Task is not completed (status={trec.status})")

    if method == "tasks/list":
        cursor = params.get("cursor")
        limit = params.get("limit", 50)
        eff_limit = int(limit) if isinstance(limit, int) and not isinstance(limit, bool) else 50
        recs, next_cur = await asyncio.to_thread(
            get_mcp_task_store().list_tasks,
            client_id=session.client_id,
            cursor=str(cursor) if cursor is not None else None,
            limit=eff_limit,
        )
        res_doc: dict[str, Any] = {"tasks": [r.to_mcp_task_dict() for r in recs]}
        if next_cur is not None:
            res_doc["nextCursor"] = next_cur
        return {"jsonrpc": "2.0", "id": req_id, "result": res_doc}

    if method == "tasks/cancel":
        tid = str(params.get("taskId") or "").strip()
        trec, terr = await asyncio.to_thread(get_mcp_task_store().cancel_task, tid, client_id=session.client_id)
        if terr == 403:
            return _jsonrpc_error(req_id, -32003, "Forbidden: task owned by another client")
        if terr == 404:
            return _jsonrpc_error(req_id, -32001, "Unknown or expired taskId")
        if terr == 409 or trec is None:
            return _jsonrpc_error(req_id, -32002, "Task already in terminal state")
        if manager is not None:
            was_local = manager.has_running_task(tid)
            await manager.cancel_background_task_async(tid)
            if not was_local:
                try:
                    await manager.publish_notification(
                        session.session_id,
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/tasks/status",
                            "params": trec.to_mcp_task_dict(),
                        },
                    )
                except Exception:
                    _log.debug("task cancel notification skipped", exc_info=True)
        return {"jsonrpc": "2.0", "id": req_id, "result": trec.to_mcp_task_dict()}

    if method == "resources/subscribe":
        raw_uri = params.get("uri")
        if not isinstance(raw_uri, str) or not raw_uri.strip() or len(raw_uri.strip()) > _MAX_RESOURCE_URI_CHARS:
            return _jsonrpc_error(req_id, -32602, "uri must be a valid non-empty string")
        uri = raw_uri.strip()
        low_uri = uri.lower()
        if not session.is_wildcard:
            if low_uri.startswith("openprogram://session/"):
                target_sid = uri[len("openprogram://session/") :].split("/", 1)[0].strip()
                if not await asyncio.to_thread(_session_allowed_for_caller, session, target_sid):
                    return _jsonrpc_error(req_id, -32003, "Forbidden: cross-workspace resource access denied")
            elif low_uri.startswith("openprogram://workspace/"):
                target_ws = uri[len("openprogram://workspace/") :].split("/", 1)[0].strip()
                if not session.workspace_id or target_ws != session.workspace_id:
                    return _jsonrpc_error(req_id, -32003, "Forbidden: cross-workspace resource access denied")
            else:
                return _jsonrpc_error(
                    req_id,
                    -32003,
                    "Forbidden: scoped callers may only subscribe to session or workspace URIs",
                )
        if manager is not None:
            try:
                await manager.subscribe_resource_async(session.session_id, uri)
            except RuntimeError as exc:
                return _jsonrpc_error(req_id, -32002, str(exc))
            except ValueError as exc:
                return _jsonrpc_error(req_id, -32602, str(exc))
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "resources/unsubscribe":
        raw_uri = params.get("uri")
        if not isinstance(raw_uri, str) or not raw_uri.strip() or len(raw_uri.strip()) > _MAX_RESOURCE_URI_CHARS:
            return _jsonrpc_error(req_id, -32602, "uri must be a valid non-empty string")
        if manager is not None:
            await manager.unsubscribe_resource_async(session.session_id, raw_uri.strip())
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "resources/list":
        try:
            cursor = params.get("cursor")
            limit = params.get("limit", 50)
            res = await asyncio.to_thread(
                session.service.list_resources,
                cursor=str(cursor) if cursor is not None else None,
                limit=int(limit) if isinstance(limit, int) and not isinstance(limit, bool) else 50,
            )
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        except McpError as exc:
            return _jsonrpc_error(req_id, getattr(exc.error, "code", -32602), getattr(exc.error, "message", "Invalid parameters"))

    if method == "resources/templates/list":
        res = await asyncio.to_thread(session.service.list_resource_templates)
        return {"jsonrpc": "2.0", "id": req_id, "result": res}

    if method == "resources/read":
        raw_uri = params.get("uri")
        if not isinstance(raw_uri, str) or not raw_uri.strip():
            return _jsonrpc_error(req_id, -32602, "uri must be a non-empty string")
        try:
            res = await asyncio.to_thread(session.service.read_resource, raw_uri.strip())
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        except McpError as exc:
            return _jsonrpc_error(req_id, getattr(exc.error, "code", -32001), getattr(exc.error, "message", "Resource read failed"))

    if method == "prompts/list":
        try:
            cursor = params.get("cursor")
            limit = params.get("limit", 50)
            res = await asyncio.to_thread(
                session.service.list_prompts,
                cursor=str(cursor) if cursor is not None else None,
                limit=int(limit) if isinstance(limit, int) and not isinstance(limit, bool) else 50,
            )
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        except McpError as exc:
            return _jsonrpc_error(req_id, getattr(exc.error, "code", -32602), getattr(exc.error, "message", "Invalid parameters"))

    if method == "prompts/get":
        pname = str(params.get("name") or "").strip()
        pargs = params.get("arguments")
        if pargs is not None and not isinstance(pargs, dict):
            return _jsonrpc_error(req_id, -32602, "arguments must be an object")
        try:
            res = await asyncio.to_thread(session.service.get_prompt, pname, pargs)
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        except McpError as exc:
            return _jsonrpc_error(req_id, getattr(exc.error, "code", -32001), getattr(exc.error, "message", "Prompt get failed"))

    if method == "completion/complete":
        ref = params.get("ref")
        argument = params.get("argument")
        ctx = params.get("context")
        if not isinstance(ref, dict) or not isinstance(argument, dict):
            return _jsonrpc_error(req_id, -32602, "ref and argument must be objects")
        if ctx is not None and not isinstance(ctx, dict):
            return _jsonrpc_error(req_id, -32602, "context must be an object")
        try:
            res = await asyncio.to_thread(session.service.complete, ref, argument, ctx)
            return {"jsonrpc": "2.0", "id": req_id, "result": res}
        except McpError as exc:
            return _jsonrpc_error(req_id, getattr(exc.error, "code", -32602), getattr(exc.error, "message", "Completion failed"))

    if method == "logging/setLevel":
        raw_level = params.get("level")
        try:
            norm_level = session.service.set_logging_level(str(raw_level or ""))
            session.logging_level = norm_level
            if manager is not None:
                adapter = manager._resolve_adapter()
                if adapter is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(
                            _kv_set_json,
                            adapter,
                            _MCP_SESSIONS_KV_NS,
                            session.session_id,
                            manager._session_meta(session),
                            ttl_s=float(manager.idle_ttl_s),
                        )
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        except McpError as exc:
            return _jsonrpc_error(req_id, getattr(exc.error, "code", -32602), getattr(exc.error, "message", "Invalid logging level"))

    return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")


def _authenticate_mcp_request(request: Request) -> tuple[dict[str, Any] | None, int]:
    from openprogram.runtime.permissions.authority import AuthorityError, owner_authority
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope, normalize_authority

    state = request.scope.get("state") if isinstance(request.scope, dict) else None
    authority = state.get("authority") if isinstance(state, dict) else None
    normalized = normalize_authority(authority)
    if normalized:
        principal_id = normalized.get("principal_id")
        if isinstance(principal_id, str) and principal_id:
            allowed = False
            is_owner = normalized.get("authority_tier") == "owner"
            if normalized.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
                allowed = authority_has_scope(authority, "mcp:invoke")
            elif is_owner:
                try:
                    allowed = normalized == owner_authority(principal_id) and authority_has_scope(
                        authority, "mcp:invoke"
                    )
                except AuthorityError:
                    return None, 401
            else:
                return None, 403
            if not allowed:
                return None, 403
            raw_auth = authority if isinstance(authority, dict) else normalized
            ident = (
                str(
                    raw_auth.get("speaker_id")
                    or raw_auth.get("client_id")
                    or principal_id
                    or "mcp_http"
                ).strip()
                or "mcp_http"
            )
            scopes = raw_auth.get("scopes") or ()
            is_wildcard = is_owner or ("*" in scopes)
            bound_sess = state.get("session_id") if isinstance(state, dict) else None
            ws_id = raw_auth.get("workspace_id")
            org_id = raw_auth.get("org_id")
            ws_key = ws_id if isinstance(ws_id, str) and ws_id else ""
            org_key = org_id if isinstance(org_id, str) and org_id else ""
            tenant_ident = f"{ident}|{principal_id}|{ws_key}|{org_key}"
            return {
                "client_id": hashlib.sha256(tenant_ident.encode("utf-8")).hexdigest()[:16],
                "workspace_id": ws_key or None,
                "org_id": org_key or None,
                "bound_session": bound_sess if isinstance(bound_sess, str) and bound_sess else None,
                "is_wildcard": bool(is_wildcard),
            }, 0

    auth_header = str(request.headers.get("authorization") or "").strip()
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
        if token:
            try:
                client_id = authenticate_from_environment({**os.environ, MCP_TOKEN_ENV: token})
                return {
                    "client_id": client_id,
                    "workspace_id": None,
                    "org_id": None,
                    "bound_session": None,
                    "is_wildcard": True,
                }, 0
            except MCPTokenError:
                return None, 401
    return None, 401


def _prefers_sse(accept_header: str) -> bool:
    raw = str(accept_header or "").lower()
    if "text/event-stream" not in raw:
        return False
    if "application/json" not in raw:
        return True
    return raw.find("text/event-stream") < raw.find("application/json")


def _is_loopback_host(host: str) -> bool:
    import ipaddress

    cleaned = str(host or "").strip().lower().strip("[]")
    if not cleaned:
        return False
    if cleaned == "localhost" or cleaned.endswith(".localhost"):
        return True
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


def _is_local_loopback_request(request: Request) -> bool:
    """Return True only for unproxied local loopback HTTP requests."""
    from urllib.parse import urlsplit

    client_host = getattr(getattr(request, "client", None), "host", "")
    if not _is_loopback_host(client_host):
        return False
    headers = getattr(request, "headers", None) or {}
    if any(
        str(key).lower() == "forwarded" or str(key).lower().startswith("x-forwarded-")
        for key in headers
    ):
        return False
    url_host = getattr(getattr(request, "url", None), "hostname", "") or ""
    if url_host and not _is_loopback_host(url_host):
        return False
    origin = str(headers.get("origin") or "").strip()
    if origin:
        try:
            origin_host = urlsplit(origin).hostname or ""
        except ValueError:
            return False
        if not _is_loopback_host(origin_host):
            return False
    return True


def register_mcp_http_routes(
    app: FastAPI,
    *,
    manager: MCPHttpSessionManager | None = None,
    adapter: Any | None = None,
) -> MCPHttpSessionManager:
    """Mount Streamable HTTP MCP endpoints on ``/v1/mcp`` and ``/api/mcp/http``."""
    session_mgr = manager or MCPHttpSessionManager(adapter=adapter)
    app.state.mcp_http_sessions = session_mgr

    async def api_mcp_post(request: Request):
        caller, err_code = await asyncio.to_thread(_authenticate_mcp_request, request)
        if err_code or caller is None:
            auth_hdr = build_www_authenticate_header(
                canonical_origin(request),
                request.url.path,
                scope="mcp:invoke",
                error="invalid_token" if err_code == 401 else "insufficient_scope",
            )
            return JSONResponse(
                {"error": "unauthorized" if err_code == 401 else "forbidden"},
                status_code=err_code or 401,
                headers={"WWW-Authenticate": auth_hdr},
            )

        raw_len = request.headers.get("content-length")
        if raw_len is not None:
            try:
                if int(raw_len) > _MAX_MCP_HTTP_BODY_BYTES:
                    return JSONResponse(
                        _jsonrpc_error(None, -32600, "Payload too large"),
                        status_code=413,
                    )
            except ValueError:
                pass
        raw = await request.body()
        if len(raw) > _MAX_MCP_HTTP_BODY_BYTES:
            return JSONResponse(
                _jsonrpc_error(None, -32600, "Payload too large"),
                status_code=413,
            )
        def _reject_json_constant(token: str) -> Any:
            raise ValueError(f"Non-standard JSON constant {token!r} is not permitted")

        try:
            payload = json.loads(raw, parse_constant=_reject_json_constant) if raw and raw.strip() else None
        except ValueError as exc:
            return JSONResponse(
                _jsonrpc_error(None, -32700, f"Parse error: {exc}"),
                status_code=400,
            )
        if not isinstance(payload, (dict, list)):
            return JSONResponse(
                _jsonrpc_error(None, -32600, "JSON-RPC payload must be an object or array"),
                status_code=400,
            )
        if isinstance(payload, list):
            if not payload or len(payload) > _MAX_MCP_BATCH_SIZE:
                return JSONResponse(
                    _jsonrpc_error(None, -32600, f"JSON-RPC batch must contain 1..{_MAX_MCP_BATCH_SIZE} items"),
                    status_code=400,
                )

        items: list[Any] = payload if isinstance(payload, list) else [payload]
        first_dict = next((it for it in items if isinstance(it, dict)), {})
        first_method = str(first_dict.get("method") or "").strip()
        sid = str(request.headers.get("mcp-session-id") or "").strip()
        session: MCPHttpSession | None = None
        if sid:
            session, sess_err = await session_mgr.get_owned(sid, client_id=caller["client_id"])
            if session is None:
                msg = "Forbidden: MCP session owned by another client" if sess_err == 403 else "Unknown or expired MCP session"
                return JSONResponse(
                    _jsonrpc_error(first_dict.get("id"), -32001, msg),
                    status_code=sess_err or 404,
                )
        elif first_method == "initialize" and isinstance(payload, dict):
            session = await session_mgr.create(
                caller["client_id"],
                workspace_id=caller["workspace_id"],
                org_id=caller["org_id"],
                bound_session=caller["bound_session"],
                is_wildcard=caller["is_wildcard"],
            )
        else:
            return JSONResponse(
                _jsonrpc_error(first_dict.get("id"), -32000, "Mcp-Session-Id header is required"),
                status_code=400,
            )

        headers = {
            "Mcp-Session-Id": session.session_id,
            "MCP-Protocol-Version": session.protocol_version,
        }

        is_loopback = _is_local_loopback_request(request)

        async def _dispatch_one(msg_item: Any) -> dict[str, Any] | None:
            if not isinstance(msg_item, dict):
                return _jsonrpc_error(None, -32600, "Invalid JSON-RPC request item")
            item_method = str(msg_item.get("method") or "").strip()
            is_client_resp = (
                not item_method
                and "id" in msg_item
                and msg_item.get("id") is not None
                and ("result" in msg_item or "error" in msg_item)
            )
            if is_client_resp:
                matched, err_msg = await session_mgr.resolve_client_response_async(
                    session.session_id, str(msg_item.get("id")), msg_item
                )
                if not matched:
                    return _jsonrpc_error(msg_item.get("id"), -32602, err_msg or "Invalid client response")
                return None
            return await handle_jsonrpc_message(
                session, msg_item, manager=session_mgr, is_local_loopback=is_loopback
            )

        if isinstance(payload, list):
            batch_responses: list[dict[str, Any]] = []
            for item in items:
                resp = await _dispatch_one(item)
                if resp is not None:
                    batch_responses.append(resp)
            headers["MCP-Protocol-Version"] = session.protocol_version
            if not batch_responses:
                return JSONResponse({"ok": True}, status_code=202, headers=headers)
            return JSONResponse(batch_responses, headers=headers)

        item_method = str(payload.get("method") or "").strip()
        is_client_response = (
            not item_method
            and "id" in payload
            and payload.get("id") is not None
            and ("result" in payload or "error" in payload)
        )
        if is_client_response:
            matched, err_msg = await session_mgr.resolve_client_response_async(
                session.session_id, str(payload.get("id")), payload
            )
            if not matched:
                return JSONResponse(
                    _jsonrpc_error(payload.get("id"), -32602, err_msg or "Invalid elicitation response"),
                    status_code=400,
                    headers=headers,
                )
            return JSONResponse({"ok": True}, status_code=202, headers=headers)

        response_obj = await handle_jsonrpc_message(
            session, payload, manager=session_mgr, is_local_loopback=is_loopback
        )
        headers["MCP-Protocol-Version"] = session.protocol_version
        if response_obj is None:
            return JSONResponse({"ok": True}, status_code=202, headers=headers)

        if _prefers_sse(request.headers.get("accept", "")):
            frame = f"event: message\ndata: {json.dumps(response_obj, ensure_ascii=False, default=str)}\n\n"

            async def _single_event():
                yield frame

            return StreamingResponse(
                _single_event(),
                media_type="text/event-stream",
                headers={**headers, "Cache-Control": "no-cache"},
            )
        return JSONResponse(response_obj, headers=headers)

    async def api_mcp_get(request: Request, once: bool = False):
        caller, err_code = await asyncio.to_thread(_authenticate_mcp_request, request)
        if err_code or caller is None:
            auth_hdr = build_www_authenticate_header(
                canonical_origin(request),
                request.url.path,
                scope="mcp:invoke",
                error="invalid_token" if err_code == 401 else "insufficient_scope",
            )
            return JSONResponse(
                {"error": "unauthorized" if err_code == 401 else "forbidden"},
                status_code=err_code or 401,
                headers={"WWW-Authenticate": auth_hdr},
            )
        sid = str(request.headers.get("mcp-session-id") or "").strip()
        if not sid:
            return JSONResponse({"error": "Mcp-Session-Id header is required"}, status_code=400)
        session, sess_err = await session_mgr.get_owned(sid, client_id=caller["client_id"])
        if session is None:
            msg = "Forbidden: MCP session owned by another client" if sess_err == 403 else "Unknown or expired MCP session"
            return JSONResponse({"error": msg}, status_code=sess_err or 404)

        raw_after = request.headers.get("last-event-id") or request.query_params.get("last_event_id")
        try:
            after_id = max(0, int(raw_after)) if raw_after is not None else 0
        except (TypeError, ValueError):
            after_id = 0
        replayed = await session_mgr.replay_notifications(session.session_id, after_id=after_id)

        def _unwrap_note(raw: Any) -> tuple[int | None, dict[str, Any]]:
            if isinstance(raw, tuple) and len(raw) == 2 and isinstance(raw[1], dict):
                return int(raw[0]), raw[1]
            return None, raw

        def _format_sse_note(seq: int | None, note: dict[str, Any]) -> str:
            body = json.dumps(note, ensure_ascii=False, default=str)
            prefix = f"id: {seq}\n" if seq is not None else ""
            return f"{prefix}event: message\ndata: {body}\n\n"

        async def _sse_stream():
            ready_payload = json.dumps({"session_id": session.session_id, "client_id": session.client_id})
            yield f"event: ready\ndata: {ready_payload}\n\n"
            last_sent = after_id
            for seq, note in replayed:
                last_sent = max(last_sent, seq)
                yield _format_sse_note(seq, note)
            while not session.notifications.empty():
                seq, note = _unwrap_note(await session.notifications.get())
                if seq is not None and seq <= last_sent:
                    continue
                if seq is not None:
                    last_sent = max(last_sent, seq)
                yield _format_sse_note(seq, note)
            if once:
                return
            has_shared = session_mgr._resolve_adapter() is not None
            shared_adapter = session_mgr._resolve_adapter() if has_shared else None
            res_cursor = 0
            sess_ch = f"{_MCP_SESSION_PUBSUB_PREFIX}{session.session_id}"
            sess_cursor = 0
            if shared_adapter is not None:
                head_fn = getattr(shared_adapter, "head_seq", None)
                if callable(head_fn):
                    with contextlib.suppress(Exception):
                        res_cursor = max(0, int(await asyncio.to_thread(head_fn, "mcp_res_updated")))
                    with contextlib.suppress(Exception):
                        sess_cursor = max(0, int(await asyncio.to_thread(head_fn, sess_ch)))
            poll_interval_s = 0.05 if has_shared else 15.0
            keepalive_elapsed = 0.0
            while True:
                if await request.is_disconnected():
                    break
                if has_shared:
                    if not await session_mgr.is_session_alive(session.session_id):
                        break
                    if shared_adapter is not None:
                        replay_fn = getattr(shared_adapter, "replay_since", None)
                        if callable(replay_fn):
                            with contextlib.suppress(Exception):
                                pub_rows = await asyncio.to_thread(replay_fn, sess_ch, sess_cursor, limit=100)
                                for pseq, praw in pub_rows:
                                    sess_cursor = max(sess_cursor, int(pseq))
                                    pdoc = json.loads(praw) if isinstance(praw, str) else praw
                                    if not isinstance(pdoc, dict):
                                        continue
                                    ev_seq = int(pdoc.get("id") or 0)
                                    ev_payload = pdoc.get("payload")
                                    if ev_seq > last_sent and isinstance(ev_payload, dict):
                                        last_sent = ev_seq
                                        yield _format_sse_note(ev_seq, ev_payload)
                    for seq, note in await session_mgr.replay_notifications(
                        session.session_id, after_id=last_sent
                    ):
                        last_sent = max(last_sent, seq)
                        yield _format_sse_note(seq, note)
                    if shared_adapter is not None:
                        with contextlib.suppress(Exception):
                            res_rows = await asyncio.to_thread(
                                shared_adapter.replay_since,
                                "mcp_res_updated",
                                res_cursor,
                                limit=50,
                            )
                            subs_now = session_mgr.subscribed_resources(session.session_id)
                            for rseq, rraw in res_rows:
                                res_cursor = max(res_cursor, int(rseq))
                                rdoc = json.loads(rraw) if isinstance(rraw, str) else {}
                                if not isinstance(rdoc, dict):
                                    continue
                                ruri = str(rdoc.get("uri") or "").strip()
                                if not ruri or ruri not in subs_now:
                                    continue
                                rws = rdoc.get("workspace_id")
                                if rws is not None and not session.is_wildcard and session.workspace_id != rws:
                                    continue
                                already = rdoc.get("already_notified") or ()
                                if session.session_id in already:
                                    continue
                                yield _format_sse_note(
                                    None,
                                    {
                                        "jsonrpc": "2.0",
                                        "method": "notifications/resources/updated",
                                        "params": {"uri": ruri},
                                    },
                                )
                try:
                    raw_item = await asyncio.wait_for(session.notifications.get(), timeout=poll_interval_s)
                    seq, note = _unwrap_note(raw_item)
                    if seq is not None and seq <= last_sent:
                        continue
                    if seq is not None:
                        last_sent = max(last_sent, seq)
                    keepalive_elapsed = 0.0
                    yield _format_sse_note(seq, note)
                except TimeoutError:
                    keepalive_elapsed += poll_interval_s
                    if keepalive_elapsed >= 15.0:
                        keepalive_elapsed = 0.0
                        yield ": keepalive\n\n"

        return StreamingResponse(
            _sse_stream(),
            media_type="text/event-stream",
            headers={"Mcp-Session-Id": session.session_id, "Cache-Control": "no-cache"},
        )

    async def api_mcp_delete(request: Request):
        caller, err_code = await asyncio.to_thread(_authenticate_mcp_request, request)
        if err_code or caller is None:
            auth_hdr = build_www_authenticate_header(
                canonical_origin(request),
                request.url.path,
                scope="mcp:invoke",
                error="invalid_token" if err_code == 401 else "insufficient_scope",
            )
            return JSONResponse(
                {"error": "unauthorized" if err_code == 401 else "forbidden"},
                status_code=err_code or 401,
                headers={"WWW-Authenticate": auth_hdr},
            )
        sid = str(request.headers.get("mcp-session-id") or "").strip()
        if not sid:
            return JSONResponse({"error": "Mcp-Session-Id header is required"}, status_code=400)
        status_code = await session_mgr.close_owned(sid, client_id=caller["client_id"])
        if status_code == 403:
            return JSONResponse({"error": "Forbidden: MCP session owned by another client"}, status_code=403)
        if status_code != 200:
            return JSONResponse({"error": "Unknown or expired MCP session"}, status_code=404)
        return JSONResponse({"ok": True, "closed": True, "session_id": sid})

    for mount_path in _MCP_HTTP_PATHS:
        app.post(mount_path)(api_mcp_post)
        app.get(mount_path)(api_mcp_get)
        app.delete(mount_path)(api_mcp_delete)

    return session_mgr


__all__ = [
    "MCPHttpSession",
    "MCPHttpSessionManager",
    "handle_jsonrpc_message",
    "register_mcp_http_routes",
]
