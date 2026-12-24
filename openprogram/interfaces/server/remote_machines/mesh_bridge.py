"""Bridge MeshCoordinator peer projects, sessions, live streaming turns & HTTP proxy into the main UI/WS surface."""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import threading
from typing import Any, Callable, TypeVar
from urllib.parse import quote

import anyio
from starlette.responses import JSONResponse, Response

_log = logging.getLogger(__name__)

_STRIPPED_REQUEST_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "cookie",
        "authorization",
        "origin",
        "referer",
        "content-length",
        "x-openprogram-remote-hop",
        "x-openprogram-session-id",
    }
)
_STRIPPED_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "transfer-encoding",
        "content-encoding",
        "content-length",
        "set-cookie",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "upgrade",
    }
)
_PAGE_SEND_LOCK = threading.Lock()
_Found = TypeVar("_Found")


def _known_unused() -> bool:
    """The mesh is not in use, said without reading its database."""
    from openprogram.state import mesh_use

    use = mesh_use.kept()
    return use is not None and not use.in_use()


def active_mesh_store():
    """The mesh's store while the mesh is in use (``state.mesh_use``), or ``None``; never makes one."""
    from openprogram.state.mesh_use import mesh_in_use

    if not mesh_in_use():
        return None
    from openprogram.state import mesh_state as _ms

    return _ms.get_mesh_state_store()


async def find_owner(find: Callable[..., _Found], *arguments: Any, **named: Any) -> _Found:
    """Call ``find``, which looks for the computer a request belongs to.

    With a mesh it asks the mesh's database, which every other request would
    wait for on the event loop; without one it only reads memory.
    """
    if _known_unused():
        return find(*arguments, **named)
    # As in http_proxy, which also runs where the loop is not asyncio's.
    return await anyio.to_thread.run_sync(functools.partial(find, *arguments, **named))


def _active_peer(st: Any, node_id: str, *, required_permission: str | None = None):
    nid = str(node_id or "").strip()
    if not nid or st is None:
        return None
    ident = st.get_identity()
    if nid == ident.node_id or st.is_revoked(nid):
        return None
    peer = st.get_peer(nid)
    if peer is None or peer.status in {"offline", "revoked"}:
        return None
    if required_permission and required_permission not in peer.permissions:
        return None
    return peer


def is_mesh_peer(node_id: Any, *, required_permission: str | None = None) -> bool:
    """Return True if *node_id* is an active non-revoked peer in the mesh store."""
    st = active_mesh_store()
    if st is None:
        return False
    return _active_peer(st, str(node_id or ""), required_permission=required_permission) is not None


def mesh_owner_of(session_id: Any) -> str | None:
    """Return owning remote peer node_id for *session_id* if active & permitted."""
    sid = str(session_id or "").strip()
    if not sid:
        return None
    st = active_mesh_store()
    if st is None:
        return None
    owner = st.resolve_session_owner(sid)
    if not owner:
        return None
    peer = _active_peer(st, owner, required_permission="read_projects")
    return peer.node_id if peer is not None else None


def mesh_project_for(session_id: str) -> str | None:
    """Return unified ``@<node_id>/<project_id>`` key for a synced peer session."""
    sid = str(session_id or "").strip()
    if not sid:
        return None
    st = active_mesh_store()
    if st is None:
        return None
    owner = st.resolve_session_owner(sid)
    if not owner or _active_peer(st, owner, required_permission="read_projects") is None:
        return None
    for row in st.list_unified_sessions(owner_node_id=owner, include_offline=False):
        if row.get("session_id") == sid:
            mpid = str(row.get("mesh_project_id") or "").strip()
            if ":" in mpid:
                node_part, proj_part = mpid.split(":", 1)
                if node_part == owner and proj_part:
                    return f"@{owner}/{proj_part}"
            return f"@{owner}/default"
    return None


def mesh_remote_projects(
    local_session_ids: set[str],
    *,
    exclude_node_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return active mesh peers' projects formatted identically to ``links.remote_projects``."""
    st = active_mesh_store()
    if st is None:
        return []
    excl = exclude_node_ids or set()
    unified_projs = st.list_unified_projects(include_offline=False)
    unified_sessions = st.list_unified_sessions(include_offline=False)

    sessions_by_mpid: dict[str, list[str]] = {}
    for srow in unified_sessions:
        sid = str(srow.get("session_id") or "")
        mpid = str(srow.get("mesh_project_id") or "")
        if sid and sid not in local_session_ids and mpid:
            sessions_by_mpid.setdefault(mpid, []).append(sid)

    out: list[dict[str, Any]] = []
    for proj in unified_projs:
        if proj.get("local"):
            continue
        owner_nid = str(proj.get("owner_node_id") or "").strip()
        if not owner_nid or owner_nid in excl:
            continue
        peer = _active_peer(st, owner_nid, required_permission="read_projects")
        if peer is None:
            continue
        raw_pid = str(proj.get("project_id") or "").strip()
        if not raw_pid:
            continue
        mpid = str(proj.get("mesh_project_id") or f"{owner_nid}:{raw_pid}")
        sids = list(sessions_by_mpid.get(mpid, ()))
        out.append({
            "id": f"@{owner_nid}/{raw_pid}",
            "project_id": raw_pid,
            "mesh_project_id": mpid,
            "name": str(proj.get("name") or raw_pid),
            "path": str(proj.get("workdir") or ""),
            "machine_id": owner_nid,
            "machine_name": peer.display_name,
            "is_default": False,
            "session_count": len(sids),
            "unarchived_session_count": len(sids),
            "session_ids": sids,
            "status": "active",
            "hidden": False,
            "icon": "",
            "logo_url": "",
            "logo_version": "",
            "description": "",
            "remote": True,
            "mesh": True,
            "same_as": str(proj.get("repo_fingerprint") or ""),
            "linked_nodes": list(proj.get("linked_nodes") or [owner_nid]),
            "updated_at": float(proj.get("updated_at") or 0.0),
        })
    return out


def with_repo_fingerprints(projects: list[Any]) -> list[Any]:
    """Projects about to be published: each one registered here says its ``same_as``,
    whatever was given; another keeps what was given."""
    from openprogram.state.store.project.project_store import same_as_by_project

    same_as = same_as_by_project()
    return [
        {**proj, "repo_fingerprint": same_as[pid]}
        if isinstance(proj, dict) and (pid := str(proj.get("project_id") or proj.get("id") or "").strip()) in same_as
        else proj
        for proj in projects
    ]


def refresh_repo_fingerprints() -> None:
    """A published project follows its ``same_as``; the mesh's next synchronisation carries it."""
    st = active_mesh_store()
    if st is None:
        return
    from openprogram.state.store.project.project_store import same_as_by_project

    st.refresh_local_repo_fingerprints(same_as_by_project())


def mesh_remote_session_rows(
    local_ids: set[str],
    *,
    exclude_node_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Return active mesh peers' sessions formatted identically to ``links.remote_session_rows``."""
    st = active_mesh_store()
    if st is None:
        return []
    excl = exclude_node_ids or set()
    unified_projs = {
        str(p.get("mesh_project_id") or ""): p
        for p in st.list_unified_projects(include_offline=False)
    }
    rows: list[dict[str, Any]] = []
    for s in st.list_unified_sessions(include_offline=False):
        if s.get("local"):
            continue
        sid = str(s.get("session_id") or "").strip()
        owner_nid = str(s.get("owner_node_id") or "").strip()
        if not sid or sid in local_ids or not owner_nid or owner_nid in excl:
            continue
        peer = _active_peer(st, owner_nid, required_permission="read_projects")
        if peer is None:
            continue
        mpid = str(s.get("mesh_project_id") or "")
        proj_doc = unified_projs.get(mpid)
        if proj_doc is not None:
            raw_pid = str(proj_doc.get("project_id") or "default")
            proj_name = str(proj_doc.get("name") or raw_pid)
        elif ":" in mpid:
            raw_pid = mpid.split(":", 1)[1]
            proj_name = raw_pid
        else:
            raw_pid = "default"
            proj_name = "Default"
        meta = s.get("metadata") if isinstance(s.get("metadata"), dict) else {}
        upd = float(s.get("updated_at") or 0.0)
        title = str(s.get("title") or s.get("last_message_preview") or sid).strip()
        rows.append({
            "id": sid,
            "title": title,
            "created_at": float(meta.get("created_at") or upd),
            "updated_at": upd,
            "preview": str(s.get("last_message_preview") or "") or None,
            "status": str(s.get("status") or ""),
            "archived": bool(meta.get("archived", False)),
            "pinned": bool(meta.get("pinned", False)),
            "project": proj_name,
            "project_id": f"@{owner_nid}/{raw_pid}",
            "machine_id": owner_nid,
            "machine_name": peer.display_name,
            "remote": True,
            "mesh": True,
        })
    return rows


class _CaptureWS:
    """Virtual WebSocket sink capturing JSON frames emitted by local WS action handlers."""

    def __init__(
        self,
        *,
        peer_node_id: str,
        session_id: str | None = None,
        peer_permissions: tuple[str, ...] = (),
    ) -> None:
        self.frames: list[dict[str, Any]] = []
        self._total_bytes = 0
        self._focused_session_id = session_id
        perms = set(peer_permissions or ())
        granted_scopes: list[str] = []
        if "read_projects" in perms or "send_messages" in perms:
            granted_scopes.extend(["chat:read", "files:read", "branches:read", "executions:read"])
        if "send_messages" in perms:
            granted_scopes.extend(["chat:write", "branches:write", "executions:write"])
        role = "operator" if "send_messages" in perms else "viewer"
        self.scope: dict[str, Any] = {
            "state": {
                "session_id": None,
                "authority": {
                    "speaker_kind": "mesh_peer",
                    "speaker_id": f"mesh:{peer_node_id}",
                    "speaker_display": f"mesh:{peer_node_id}",
                    "principal_id": f"mesh:{peer_node_id}/{role}",
                    "authority_tier": "paired",
                    "interaction": "non-interactive",
                    "role": role,
                    "workspace_id": "default",
                    "scopes": granted_scopes,
                },
            }
        }

    async def send_text(self, text: str) -> None:
        if len(self.frames) >= 64:
            return
        raw = str(text or "").encode("utf-8", errors="replace")
        if self._total_bytes + len(raw) > 2 * 1024 * 1024:
            return
        self._total_bytes += len(raw)
        try:
            doc = json.loads(raw.decode("utf-8"))
        except ValueError:
            doc = {"type": "text", "text": text}
        if isinstance(doc, dict):
            self.frames.append(doc)

    async def send_json(self, obj: Any) -> None:
        if len(self.frames) >= 64:
            return
        if isinstance(obj, dict):
            encoded = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
            if self._total_bytes + len(encoded) > 2 * 1024 * 1024:
                return
            self._total_bytes += len(encoded)
            self.frames.append(dict(obj))


async def dispatch_local_ws_action_for_mesh(
    peer_node_id: str,
    action: str,
    cmd: dict[str, Any],
    peer_permissions: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Invoke a local WebSocket action handler safely inside a virtual peer-scoped sink."""
    from openprogram.interfaces.server.rbac import authorize_ws_action
    from openprogram.interfaces.server.server_runtime.websocket_dispatch import _build_ws_action_registry

    sid = str(cmd.get("session_id") or "").strip() or None
    sink = _CaptureWS(
        peer_node_id=peer_node_id,
        session_id=sid,
        peer_permissions=tuple(peer_permissions or ()),
    )
    allowed, reason = await asyncio.to_thread(authorize_ws_action, sink.scope, action, cmd=cmd)
    if not allowed:
        return [{"type": "operation_error", "error": reason or "forbidden", "code": "forbidden"}]
    registry = _build_ws_action_registry()
    handler = registry.get(action)
    if handler is None:
        return [{"type": "operation_error", "error": f"unknown ws action: {action}", "code": "unknown_action"}]
    await handler(sink, dict(cmd))
    return sink.frames


def install_mesh_ws_action_dispatcher() -> None:
    """Register the server WS action dispatcher into ``relay_rpc`` (layer-clean IoC)."""
    from openprogram.operations.mesh.relay_rpc import register_mesh_ws_action_dispatcher

    register_mesh_ws_action_dispatcher(dispatch_local_ws_action_for_mesh)


async def forward_ws_action_via_mesh(page: Any, node_id: str, cmd: dict[str, Any]) -> bool:
    """Execute a WebSocket command against a mesh peer and stream frames live back to *page*."""
    from openprogram.operations.mesh.coordinator import get_mesh_coordinator
    from openprogram.operations.mesh.turn_stream import get_mesh_turn_stream_broker

    st = active_mesh_store()
    if st is None:
        return False
    peer = await asyncio.to_thread(_active_peer, st, node_id)
    if peer is None:
        return False
    coord = get_mesh_coordinator()
    action = str(cmd.get("action") or "").strip()
    sid = str(cmd.get("session_id") or "").strip()
    req_id = cmd.get("request_id")

    async def _send_ws(payload: dict[str, Any]) -> None:
        await page.send_text(json.dumps(payload, ensure_ascii=False, default=str))

    if action in {"chat", "send_message"}:
        if "send_messages" not in peer.permissions:
            return False
        content = str(cmd.get("text") or cmd.get("content") or cmd.get("message") or "")
        project_id = str(cmd.get("project_id") or "").strip() or None
        client_msg_id = str(cmd.get("client_msg_id") or cmd.get("message_id") or "").strip() or None
        client_req_id = str(cmd.get("client_request_id") or "").strip() or None
        force_takeover = bool(cmd.get("force_takeover", False))
        sent_error = False
        ack_sent = False
        is_chat_surface = action == "chat" or client_req_id is not None

        async def _maybe_send_ack() -> None:
            nonlocal ack_sent
            if ack_sent or not is_chat_surface:
                return
            ack_sent = True
            ack_data: dict[str, Any] = {
                "session_id": sid,
                "text": content,
                "machine_id": node_id,
            }
            if client_req_id:
                ack_data["client_request_id"] = client_req_id
            await _send_ws({"type": "chat_ack", "data": ack_data})

        async def _on_frame(frame: dict[str, Any]) -> None:
            nonlocal sent_error
            ftype = str(frame.get("frame_type") or "delta")
            if ftype == "error":
                sent_error = True
            else:
                await _maybe_send_ack()
            fpayload = dict(frame.get("payload") or {})
            ws_msg: dict[str, Any] = {
                "type": f"mesh_stream_{ftype}" if ftype in {"start", "thinking", "tool_start", "tool_end", "diff", "wait"} else (
                    "stream_chunk" if ftype == "delta" else (
                        "chat_done" if ftype == "done" else "error"
                    )
                ),
                "frame_type": ftype,
                "stream_id": frame.get("stream_id"),
                "seq": frame.get("seq"),
                "session_id": sid,
                "machine_id": node_id,
                "origin_node_id": frame.get("origin_node_id") or node_id,
                "data": fpayload,
                **({"request_id": req_id} if req_id is not None else {}),
            }
            if ftype == "delta" and "text" in fpayload:
                ws_msg["content"] = fpayload["text"]
            elif ftype == "done":
                ws_msg["reply_text"] = fpayload.get("reply_text") or ""
            elif ftype == "error":
                ws_msg["error"] = fpayload.get("error") or "remote_stream_error"
            await _send_ws(ws_msg)
            if is_chat_surface:
                if ftype == "delta" and fpayload.get("text"):
                    await _send_ws({
                        "type": "chat_response",
                        "data": {
                            "type": "stream_event",
                            "session_id": sid,
                            "machine_id": node_id,
                            "event": {"type": "text", "text": fpayload["text"]},
                        },
                    })
                elif ftype == "thinking" and fpayload.get("text"):
                    await _send_ws({
                        "type": "chat_response",
                        "data": {
                            "type": "stream_event",
                            "session_id": sid,
                            "machine_id": node_id,
                            "event": {"type": "thinking", "text": fpayload["text"]},
                        },
                    })
                elif ftype == "done":
                    await _send_ws({
                        "type": "chat_response",
                        "data": {
                            "type": "result",
                            "session_id": sid,
                            "machine_id": node_id,
                        },
                    })
                elif ftype == "error":
                    err_data: dict[str, Any] = {
                        "type": "error",
                        "session_id": sid,
                        "machine_id": node_id,
                        "content": fpayload.get("error") or "remote_stream_error",
                    }
                    if client_req_id:
                        err_data["client_request_id"] = client_req_id
                    await _send_ws({"type": "chat_response", "data": err_data})

        try:
            await get_mesh_turn_stream_broker().dispatch_streaming_turn(
                coord,
                session_id=sid,
                content=content,
                target_node_id=node_id,
                project_id=project_id,
                client_msg_id=client_msg_id,
                force_takeover=force_takeover,
                on_frame=_on_frame,
            )
            return True
        except Exception as exc:
            _log.debug("mesh WS live turn forward to %s failed: %s", node_id, exc, exc_info=True)
            if not sent_error:
                err_text = str(exc) or exc.__class__.__name__
                await _send_ws({
                    "type": "error",
                    "frame_type": "error",
                    "session_id": sid,
                    "machine_id": node_id,
                    "error": err_text,
                    "data": {"error": err_text},
                    **({"request_id": req_id} if req_id is not None else {}),
                })
                if is_chat_surface:
                    err_data = {
                        "type": "error",
                        "session_id": sid,
                        "machine_id": node_id,
                        "content": err_text,
                    }
                    if client_req_id:
                        err_data["client_request_id"] = client_req_id
                    await _send_ws({"type": "chat_response", "data": err_data})
            return True

    if action in {"get_history", "load_session"}:
        if "read_projects" not in peer.permissions:
            return False
        msgs = await asyncio.to_thread(st.list_messages, sid, limit=200)
        if not msgs and sid:
            try:
                res = await coord.request_peer_http(
                    node_id,
                    "GET",
                    f"/api/mesh/sessions/{quote(sid, safe='')}/messages",
                    timeout_s=15.0,
                )
                if res is not None and res[0] == 200 and res[2]:
                    doc = json.loads(res[2].decode("utf-8"))
                    remote_msgs = doc.get("messages") if isinstance(doc, dict) else None
                    if isinstance(remote_msgs, list):
                        msgs = remote_msgs
            except (ValueError, UnicodeDecodeError, ConnectionError, TimeoutError):
                _log.debug("on-demand P2P session history fetch for %s failed", sid, exc_info=True)
        await _send_ws({
            "type": "history",
            "session_id": sid,
            "machine_id": node_id,
            "messages": msgs,
            **({"request_id": req_id} if req_id is not None else {}),
        })
        return True

    from openprogram.operations.mesh.relay_rpc import (
        allowed_permission_for_ws_action,
        sanitize_ws_action_cmd,
    )

    req_perm = allowed_permission_for_ws_action(action, cmd)
    if req_perm is None or req_perm not in peer.permissions:
        return False
    try:
        sanitized_cmd = sanitize_ws_action_cmd(action, cmd)
        envelope = json.dumps({"action": action, "cmd": sanitized_cmd}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        res = await coord.request_peer_http(
            node_id,
            "POST",
            "/api/mesh/ws/action",
            headers={"content-type": "application/json"},
            content=envelope,
            timeout_s=20.0,
        )
    except Exception:
        _log.debug("mesh WS action %r forward to %s failed", action, node_id, exc_info=True)
        return False
    if res is None or res[0] >= 400:
        return False
    try:
        doc = json.loads((res[2] or b"{}").decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    frames = doc.get("frames") if isinstance(doc, dict) else None
    if not isinstance(frames, list):
        return False
    for frame in frames:
        if not isinstance(frame, dict):
            continue
        out_frame = {
            **frame,
            "machine_id": node_id,
            **({"request_id": req_id} if req_id is not None else {}),
        }
        await _send_ws(out_frame)
    return True


async def proxy_http_via_mesh(
    node_id: str,
    method: str,
    path: str,
    query_items: list[tuple[str, str]],
    headers: list[tuple[bytes, bytes]],
    body: bytes,
) -> Response:
    """Proxy an authenticated local HTTP request to a paired mesh peer via ``/api/mesh/forward/http``."""
    import base64

    from openprogram.operations.mesh.coordinator import get_mesh_coordinator

    coord = get_mesh_coordinator()
    fwd_headers: dict[str, str] = {}
    for raw_k, raw_v in headers:
        k = raw_k.decode("latin-1")
        if k.lower() in _STRIPPED_REQUEST_HEADERS:
            continue
        fwd_headers[k] = raw_v.decode("latin-1")

    envelope_payload = json.dumps({
        "method": method.upper(),
        "path": path,
        "query": [[str(k), str(v)] for k, v in query_items],
        "headers": fwd_headers,
        "body_b64": base64.b64encode(body).decode("ascii") if body else "",
    }).encode("utf-8")

    res = await coord.request_peer_http(
        node_id,
        "POST",
        "/api/mesh/forward/http",
        headers={"content-type": "application/json"},
        content=envelope_payload,
        timeout_s=60.0,
    )
    if res is None:
        return JSONResponse({"detail": f"mesh peer '{node_id}' unreachable"}, status_code=502)
    status_code, _outer_hdrs, raw_outer = res
    if status_code >= 400:
        return Response(content=raw_outer, status_code=status_code, media_type="application/json")
    try:
        doc = json.loads(raw_outer.decode("utf-8"))
        inner_status = int(doc.get("status") or 200)
        inner_hdrs = {
            str(k): str(v)
            for k, v in (doc.get("headers") or {}).items()
            if str(k).lower() not in _STRIPPED_RESPONSE_HEADERS
        }
        raw_inner = base64.b64decode(str(doc.get("body_b64") or "").encode("ascii"))
        return Response(content=raw_inner, status_code=inner_status, headers=inner_hdrs)
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"detail": "malformed mesh HTTP proxy response"}, status_code=502)


__all__ = [
    "active_mesh_store",
    "dispatch_local_ws_action_for_mesh",
    "forward_ws_action_via_mesh",
    "install_mesh_ws_action_dispatcher",
    "is_mesh_peer",
    "mesh_owner_of",
    "mesh_project_for",
    "mesh_remote_projects",
    "mesh_remote_session_rows",
    "proxy_http_via_mesh",
]
