"""Bidirectional secret-scrubbed SessionStore DAG replication across paired mesh computers."""
from __future__ import annotations

import json
import logging
import re
import time
from contextlib import nullcontext
from typing import Any

from openprogram.state.safeguards.dlp import get_dlp_engine
from openprogram.state.mesh_state import MeshStateStore, get_mesh_state_store
from openprogram.state.secrets.removal import remove_secrets
from openprogram.state.store.session.reading.parts import written_form
from openprogram.state.safeguards.taint_ledger import contains_secret_material

_log = logging.getLogger(__name__)
_REPL_ROLES = frozenset({"user", "assistant", "tool"})
_DAG_CRDT_NS = "mesh_session_dag"
_MAX_DAG_META_BYTES = 65_536
_SAFE_MESH_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _scrub_structured_value(val: Any, *, workspace_id: str, depth: int = 0) -> Any:
    """Recursively DLP-scrub and bound structured DAG fields (tool calls/results/thinking)."""
    if depth >= 4:
        return None
    if val is None or isinstance(val, (bool, int, float)):
        return val
    if isinstance(val, str):
        clean, _ = _scrub_mesh_text(val[:2048], workspace_id=workspace_id)
        return clean
    if isinstance(val, list):
        return [_scrub_structured_value(item, workspace_id=workspace_id, depth=depth + 1) for item in val[:16]]
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(val.items()):
            if idx >= 16:
                break
            sk = str(k)[:128]
            out[sk] = _scrub_structured_value(v, workspace_id=workspace_id, depth=depth + 1)
        return out
    clean_s, _ = _scrub_mesh_text(str(val)[:1024], workspace_id=workspace_id)
    return clean_s


def _extract_dag_metadata(msg: dict[str, Any], *, workspace_id: str) -> dict[str, Any] | None:
    meta: dict[str, Any] = {}
    for field_name in ("parent_id", "branch_id", "tool_call_id", "tool_name"):
        val = msg.get(field_name)
        if isinstance(val, str) and val.strip():
            meta[field_name] = val.strip()[:128]
    for struct_key in ("tool_calls", "tool_results", "thinking", "thinking_blocks"):
        if msg.get(struct_key) is not None:
            scrubbed = _scrub_structured_value(msg.get(struct_key), workspace_id=workspace_id)
            if scrubbed:
                meta[struct_key] = scrubbed
    if not meta:
        return None
    encoded = json.dumps(meta, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 16_384:
        meta = {k: v for k, v in meta.items() if k in {"parent_id", "branch_id", "tool_call_id", "tool_name"}}
    return meta or None


def _is_safe_mesh_id(val: str) -> bool:
    return bool(val and _SAFE_MESH_ID_RE.match(val) and val not in {".", ".."} and ".." not in val)


def _initialized_session_store(session_store: Any | None = None, *, create_default: bool = False) -> Any | None:
    if session_store is not None:
        return session_store
    from openprogram.state.store.session.session_store import shared

    if shared._default_store is not None:
        return shared._default_store
    if create_default:
        return shared.default_store()
    return None


def _scrub_mesh_text(text: str, *, workspace_id: str = "default") -> tuple[str, bool]:
    raw = str(text or "")
    if not raw:
        return "", False
    ws = str(workspace_id or "default").strip() or "default"
    clean = raw
    redacted = False
    engine = get_dlp_engine()
    if engine.is_active(workspace_id=ws):
        dec = engine.inspect_text(
            raw,
            direction="mesh_sync",
            tool_name="mesh_session_sync",
            workspace_id=ws,
            record_audit=False,
        )
        if dec.blocked:
            return "[DLP BLOCKED]", True
        if dec.matched:
            clean = dec.sanitized_text
            redacted = True
    if contains_secret_material(clean):
        after = remove_secrets(clean, "[DLP REDACTED]")
        if after != clean:
            clean = after
            redacted = True
    return clean, redacted


def export_session_to_mesh(
    session_id: str,
    *,
    mesh_store: MeshStateStore | None = None,
    session_store: Any | None = None,
    max_messages: int = 500,
    workspace_id: str = "default",
) -> dict[str, Any]:
    """Export un-replicated local SessionStore user/assistant turns into *mesh_store*."""
    sid = str(session_id or "").strip()
    if not _is_safe_mesh_id(sid):
        return {"session_id": sid, "exported": 0, "invalid_session_id": True}
    ss = _initialized_session_store(session_store)
    if ss is None:
        return {"session_id": sid, "exported": 0}

    st = mesh_store if mesh_store is not None else get_mesh_state_store()
    ident = st.get_identity()
    mesh_sess = st.get_session(sid)
    if mesh_sess is not None and str(mesh_sess.get("owner_node_id") or "") != ident.node_id:
        # Never re-claim ownership of a remotely owned session during local export.
        return {"session_id": sid, "exported": 0, "skipped_remote_owner": True}

    meta = ss.get_session(sid)
    msgs = ss.get_messages(sid, limit=max(1, int(max_messages)))
    if meta is None and not msgs:
        return {"session_id": sid, "exported": 0}
    if mesh_sess is None and isinstance(meta, dict) and str(meta.get("source") or "") == "mesh":
        remote_owner = str(meta.get("mesh_owner_node_id") or "").strip()
        if remote_owner and remote_owner != ident.node_id:
            return {"session_id": sid, "exported": 0, "skipped_remote_owner": True}

    mpid = (meta or {}).get("mesh_project_id") or (mesh_sess or {}).get("mesh_project_id")
    ws_eff = str((meta or {}).get("workspace_id") or workspace_id or "default")
    clean_title, _ = _scrub_mesh_text(str((meta or {}).get("title") or ""), workspace_id=ws_eff)
    st.upsert_sessions(
        ident.node_id,
        [
            {
                "session_id": sid,
                "title": clean_title,
                "mesh_project_id": mpid,
                "status": str((meta or {}).get("status") or "active"),
                "updated_at": float((meta or {}).get("updated_at") or time.time()),
                "message_count": len(msgs),
            }
        ],
    )

    exported = 0
    for msg in msgs:
        if not isinstance(msg, dict):
            continue
        # The list of calls goes as it was written; the mesh's copy has the same key.
        msg = {**msg, "tool_calls": written_form(msg)["tool_calls"]}
        role = str(msg.get("role") or "").strip().lower()
        if role not in _REPL_ROLES:
            continue
        msg_id = str(msg.get("id") or "").strip()
        if not msg_id:
            continue
        raw_content = str(msg.get("content") or "")
        dag_meta = _extract_dag_metadata(msg, workspace_id=ws_eff)
        has_structured = bool(
            dag_meta and any(k in dag_meta for k in ("tool_calls", "tool_results", "thinking", "thinking_blocks"))
        )
        if not raw_content.strip() and not has_structured:
            continue
        clean_content, _ = _scrub_mesh_text(raw_content, workspace_id=ws_eff)
        explicit_cid = str(msg.get("mesh_client_msg_id") or "").strip()
        client_msg_id = explicit_cid or f"ss:{sid}:{msg_id}"
        origin_nid = str(msg.get("mesh_origin_node_id") or ident.node_id)
        _rec, created = st.record_message(
            client_msg_id,
            session_id=sid,
            owner_node_id=ident.node_id,
            origin_node_id=origin_nid,
            role=role,
            content=clean_content,
            status="delivered",
            reply_text=None,
            mesh_project_id=mpid,
        )
        if dag_meta is not None:
            dag_payload = json.dumps({"role": role, **dag_meta}, ensure_ascii=False, separators=(",", ":"))
            st.put_crdt(_DAG_CRDT_NS, f"{sid}:{msg_id}", dag_payload)
        if created:
            exported += 1
    return {"session_id": sid, "exported": exported}


def export_local_sessions_to_mesh(
    *,
    mesh_store: MeshStateStore | None = None,
    session_store: Any | None = None,
    max_sessions: int = 50,
    max_messages_per_session: int = 200,
) -> dict[str, int]:
    """Export recent local SessionStore conversations into *mesh_store* for peer delta sync."""
    ss = _initialized_session_store(session_store)
    if ss is None:
        return {"sessions": 0, "messages": 0}
    st = mesh_store if mesh_store is not None else get_mesh_state_store()
    try:
        rows = ss.list_sessions(limit=max(1, int(max_sessions)), include_archived=False)
    except TypeError:
        rows = ss.list_sessions()[: max(1, int(max_sessions))]
    sessions_touched = 0
    messages_exported = 0
    for row in rows:
        if not isinstance(row, dict):
            continue
        sid = str(row.get("id") or "").strip()
        if not _is_safe_mesh_id(sid):
            continue
        # Every recent conversation is read whole here; none of them stays in memory for it.
        with ss.passing_through(sid) if hasattr(ss, "passing_through") else nullcontext():
            res = _export_listed_session(
                ss, st, row, sid, max_messages=max_messages_per_session,
            )
        exp = int(res.get("exported") or 0)
        if exp > 0:
            sessions_touched += 1
            messages_exported += exp
    return {"sessions": sessions_touched, "messages": messages_exported}


def _export_listed_session(
    ss: Any, st: MeshStateStore, row: dict[str, Any], sid: str, *, max_messages: int,
) -> dict[str, Any]:
    meta = ss.get_session(sid) or {}
    if (
        row.get("archived")
        or meta.get("archived")
        or str(row.get("status") or meta.get("status") or "") == "archived"
    ):
        return {}
    row_ws = str(meta.get("workspace_id") or row.get("workspace_id") or "default").strip() or "default"
    if row_ws != "default" and not bool(meta.get("mesh_sync") or row.get("mesh_sync")):
        return {}
    return export_session_to_mesh(sid, mesh_store=st, session_store=ss, max_messages=max_messages)


def hydrate_mesh_session_into_store(
    session_id: str,
    *,
    mesh_store: MeshStateStore | None = None,
    session_store: Any | None = None,
    max_messages: int = 500,
    workspace_id: str = "default",
) -> dict[str, Any]:
    """Hydrate replicated mesh session metadata & messages into the local ``SessionStore`` DAG."""
    sid = str(session_id or "").strip()
    if not _is_safe_mesh_id(sid):
        return {"session_id": sid, "hydrated": 0, "invalid_session_id": True}
    ss = _initialized_session_store(session_store)
    if ss is None:
        return {"session_id": sid, "hydrated": 0}

    st = mesh_store if mesh_store is not None else get_mesh_state_store()
    mesh_sess = st.get_session(sid)
    mesh_msgs = st.list_messages(sid, limit=max(1, int(max_messages)))
    if mesh_sess is None and not mesh_msgs:
        return {"session_id": sid, "hydrated": 0}

    if ss.get_session(sid) is None:
        clean_title, _ = _scrub_mesh_text(str((mesh_sess or {}).get("title") or ""), workspace_id=workspace_id)
        ss.create_session(
            sid,
            "default",
            title=clean_title,
            source="mesh",
            mesh_owner_node_id=str((mesh_sess or {}).get("owner_node_id") or ""),
            mesh_project_id=(mesh_sess or {}).get("mesh_project_id"),
            created_at=float((mesh_sess or {}).get("created_at") or time.time()),
            updated_at=float((mesh_sess or {}).get("updated_at") or time.time()),
        )

    existing_msgs = ss.get_messages(sid)
    seen_ids = {str(m.get("id") or "") for m in existing_msgs if isinstance(m, dict) and m.get("id")}
    seen_cids = {
        str(m.get("mesh_client_msg_id") or "")
        for m in existing_msgs
        if isinstance(m, dict) and m.get("mesh_client_msg_id")
    }

    ordered = sorted(
        mesh_msgs,
        key=lambda m: (
            int(m.get("lamport_ts") or 0),
            float(m.get("created_at") or 0.0),
            str(m.get("client_msg_id") or ""),
        ),
    )
    dag_meta_by_msg_id: dict[str, dict[str, Any]] = {}
    with_prefix = f"{sid}:"
    for entry in st.list_crdt(_DAG_CRDT_NS):
        ekey = entry.key
        if not ekey.startswith(with_prefix) or entry.deleted:
            continue
        raw_val = entry.value
        if not isinstance(raw_val, str) or not raw_val.strip() or len(raw_val.encode("utf-8", errors="ignore")) > _MAX_DAG_META_BYTES:
            continue
        try:
            parsed_meta = json.loads(raw_val)
            if isinstance(parsed_meta, dict):
                scrubbed_meta = _extract_dag_metadata(parsed_meta, workspace_id=workspace_id) or {}
                raw_role = parsed_meta.get("role")
                if isinstance(raw_role, str) and raw_role.strip().lower() in _REPL_ROLES:
                    scrubbed_meta["role"] = raw_role.strip().lower()
                if scrubbed_meta:
                    dag_meta_by_msg_id[ekey[len(with_prefix) :]] = scrubbed_meta
        except ValueError:
            continue

    prefix = f"ss:{sid}:"
    hydrated = 0
    for msg in ordered:
        if not isinstance(msg, dict):
            continue
        cid = str(msg.get("client_msg_id") or "").strip()
        if not cid or cid in seen_cids:
            continue
        node_id = cid[len(prefix) :] if cid.startswith(prefix) and len(cid) > len(prefix) else f"mesh_{cid}"
        if not _is_safe_mesh_id(node_id):
            continue
        dag_meta = dag_meta_by_msg_id.get(node_id) or {}
        role = str(dag_meta.get("role") or msg.get("role") or "user").strip().lower()
        if role not in _REPL_ROLES:
            role = "user"
        clean_content, _ = _scrub_mesh_text(str(msg.get("content") or ""), workspace_id=workspace_id)
        has_structured = any(k in dag_meta for k in ("tool_calls", "tool_results", "thinking", "thinking_blocks"))
        if node_id not in seen_ids and not ss.message_exists(sid, node_id) and (clean_content or has_structured):
            msg_doc: dict[str, Any] = {
                "id": node_id,
                "role": role,
                "content": clean_content,
                "timestamp": float(msg.get("created_at") or time.time()),
                "mesh_origin_node_id": str(msg.get("origin_node_id") or ""),
                "mesh_client_msg_id": cid,
            }
            for id_field in ("parent_id", "branch_id", "tool_call_id"):
                val = dag_meta.get(id_field)
                if isinstance(val, str) and _is_safe_mesh_id(val):
                    msg_doc[id_field] = val
            for field_name in ("tool_name", "tool_calls", "tool_results", "thinking", "thinking_blocks"):
                if field_name in dag_meta:
                    msg_doc[field_name] = dag_meta[field_name]
            parent_ref = msg_doc.get("parent_id")
            if isinstance(parent_ref, str) and (parent_ref in seen_ids or ss.message_exists(sid, parent_ref)):
                msg_doc["predecessor"] = parent_ref
                ss.append_message(sid, msg_doc)
            else:
                ss.append_after_head(sid, msg_doc)
            seen_ids.add(node_id)
            seen_cids.add(cid)
            hydrated += 1

        reply_raw = msg.get("reply_text")
        if reply_raw is not None and str(reply_raw).strip():
            reply_id = f"{node_id}_reply"
            reply_cid = f"{cid}:reply"
            if (
                reply_id not in seen_ids
                and reply_cid not in seen_cids
                and not ss.message_exists(sid, reply_id)
            ):
                clean_reply, _ = _scrub_mesh_text(str(reply_raw), workspace_id=workspace_id)
                if clean_reply:
                    ss.append_after_head(
                        sid,
                        {
                            "id": reply_id,
                            "role": "assistant",
                            "content": clean_reply,
                            "timestamp": float(msg.get("updated_at") or msg.get("created_at") or time.time()),
                            "mesh_origin_node_id": str(msg.get("owner_node_id") or ""),
                            "mesh_client_msg_id": reply_cid,
                        },
                    )
                    seen_ids.add(reply_id)
                    seen_cids.add(reply_cid)
                    hydrated += 1

    return {"session_id": sid, "hydrated": hydrated}


def hydrate_mesh_sessions_into_store(
    *,
    mesh_store: MeshStateStore | None = None,
    session_store: Any | None = None,
    limit: int = 100,
) -> dict[str, int]:
    """Hydrate all replicated mesh sessions present in *mesh_store* into local ``SessionStore``."""
    ss = _initialized_session_store(session_store)
    if ss is None:
        return {"sessions": 0, "messages": 0}
    st = mesh_store if mesh_store is not None else get_mesh_state_store()
    sessions = st.list_unified_sessions()[: max(1, int(limit))]
    sessions_touched = 0
    messages_hydrated = 0
    for s in sessions:
        sid = str(s.get("session_id") or "").strip()
        if not sid:
            continue
        res = hydrate_mesh_session_into_store(sid, mesh_store=st, session_store=ss)
        cnt = int(res.get("hydrated") or 0)
        if cnt > 0:
            sessions_touched += 1
            messages_hydrated += cnt
    return {"sessions": sessions_touched, "messages": messages_hydrated}


__all__ = [
    "export_local_sessions_to_mesh",
    "export_session_to_mesh",
    "hydrate_mesh_session_into_store",
    "hydrate_mesh_sessions_into_store",
]
