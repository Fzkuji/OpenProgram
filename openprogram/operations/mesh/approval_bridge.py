"""Cross-computer approval, four-eyes quorum & question wait federation across paired nodes."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from openprogram.operations.mesh.coordinator import MeshCoordinator

_log = logging.getLogger(__name__)

MESH_WAITS_NS = "mesh:waits"
_P2P_APPROVAL_PUSH_LOCK = threading.Lock()
_P2P_APPROVAL_PUSH_FN: Any | None = None


def register_p2p_approval_pusher(fn: Any | None) -> None:
    """Register or clear the event-driven P2P approval/wait delta fan-out callback."""
    global _P2P_APPROVAL_PUSH_FN
    with _P2P_APPROVAL_PUSH_LOCK:
        _P2P_APPROVAL_PUSH_FN = fn


def notify_approval_wait_changed(event_kind: str, wait_id: str, execution_id: str = "") -> None:
    """Trigger immediate P2P publication + peer push when a local wait opens or settles."""
    with _P2P_APPROVAL_PUSH_LOCK:
        fn = _P2P_APPROVAL_PUSH_FN
    if fn is not None:
        with contextlib.suppress(Exception):
            fn({"event_kind": event_kind, "wait_id": wait_id, "execution_id": execution_id})


def _scrub_wait_summary(text: str, workspace_id: str | None = None) -> str:
    raw = str(text or "")
    if not raw:
        return ""
    try:
        from openprogram.state.safeguards.dlp import get_dlp_engine

        dec = get_dlp_engine().scrub_text(raw, workspace_id=workspace_id or "default")
        clean = str(getattr(dec, "sanitized_text", "") or raw)
    except Exception:
        clean = raw
    from openprogram.operations.mesh.session_sync import _scrub_mesh_text

    clean2, _ = _scrub_mesh_text(clean)
    return clean2[:512]


def _resolve_wait_ws(wait: Any, exec_rec: Any) -> str:
    req = wait.request if isinstance(getattr(wait, "request", None), dict) else {}
    ws = str(req.get("workspace_id") or "").strip()
    if ws:
        return ws
    if exec_rec is not None and getattr(exec_rec, "session_id", None):
        with contextlib.suppress(Exception):
            from openprogram.runtime.execution.projections.public import project_id_for_session

            pws = str(project_id_for_session(exec_rec.session_id) or "").strip()
            if pws:
                return pws
    return "default"


class MeshApprovalBridge:
    """Replicates open approval/question waits across paired computers and routes remote decisions."""

    def publish_local_waits(
        self,
        coord: MeshCoordinator,
        *,
        wait_store: Any | None = None,
    ) -> dict[str, Any]:
        """Publish local non-system open/claimed waits into CRDT ``mesh:waits`` and tombstone resolved ones."""
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.waits import DurableWaitStore

        st = coord.store()
        ident = st.get_identity()
        wstore = wait_store if wait_store is not None else DurableWaitStore(default_store())
        exec_store = wstore.executions

        open_waits = wstore.list_open()
        active_ids: set[str] = set()
        existing_map = {e.key: e for e in st.list_crdt(namespace=MESH_WAITS_NS)}
        published = 0
        changed_entries: list[dict[str, Any]] = []
        for wait in open_waits:
            if wait.kind == "system_access":
                continue
            exec_rec = exec_store.get_execution(wait.execution_id)
            ws = _resolve_wait_ws(wait, exec_rec)
            req = dict(wait.request) if isinstance(wait.request, dict) else {}
            raw_summary = str(req.get("summary") or req.get("question") or req.get("tool") or req.get("action") or wait.kind)
            payload = {
                "wait_id": wait.wait_id,
                "execution_id": wait.execution_id,
                "session_id": getattr(exec_rec, "session_id", None) if exec_rec is not None else req.get("session_id"),
                "kind": wait.kind,
                "status": wait.status.value,
                "claim_generation": int(wait.claim_generation),
                "workspace_id": ws,
                "node_id": ident.node_id,
                "display_name": ident.display_name,
                "summary": _scrub_wait_summary(raw_summary, workspace_id=ws),
                "expires_at": float(wait.expires_at or 0.0),
                "created_at": float(wait.created_at or time.time()),
            }
            active_ids.add(wait.wait_id)
            existing_entry = existing_map.get(wait.wait_id)
            if (
                existing_entry is not None
                and not existing_entry.deleted
                and existing_entry.value == payload
            ):
                continue
            entry, applied = st.put_crdt(
                MESH_WAITS_NS,
                wait.wait_id,
                payload,
                origin_node_id=ident.node_id,
            )
            if applied:
                published += 1
                changed_entries.append(entry.to_dict())

        tombstoned = 0
        for entry in existing_map.values():
            if entry.deleted or entry.origin_node_id != ident.node_id:
                continue
            if entry.key not in active_ids:
                tomb_entry, tomb_applied = st.put_crdt(
                    MESH_WAITS_NS,
                    entry.key,
                    None,
                    deleted=True,
                    origin_node_id=ident.node_id,
                )
                tombstoned += 1
                if tomb_applied:
                    changed_entries.append(tomb_entry.to_dict())

        return {
            "published": published,
            "tombstoned": tombstoned,
            "active_count": len(active_ids),
            "changed_entries": changed_entries,
        }

    async def push_local_waits_delta(
        self,
        coord: MeshCoordinator,
        *,
        wait_store: Any | None = None,
    ) -> dict[str, Any]:
        """Publish local wait changes to CRDT and push deltas immediately to permitted peers."""
        res = await asyncio.to_thread(self.publish_local_waits, coord, wait_store=wait_store)
        deltas = res.get("changed_entries") or []
        pushed = 0
        for entry_doc in deltas[:32]:
            await coord.broadcast_event_to_peers(
                {"type": "mesh.crdt_updated", "entry": entry_doc},
                required_permission="read_projects",
            )
            pushed += 1
        return {**res, "pushed_deltas": pushed}

    def list_mesh_pending_waits(
        self,
        coord: MeshCoordinator,
        *,
        session_id: str | None = None,
        execution_id: str | None = None,
        include_all: bool = False,
    ) -> list[dict[str, Any]]:
        """Return active open waits from non-revoked online peer computers."""
        st = coord.store()
        ident = st.get_identity()
        peers = {p.node_id: p for p in st.list_peers()}
        entries = st.list_crdt(namespace=MESH_WAITS_NS)
        now = time.time()
        items: list[dict[str, Any]] = []
        for entry in entries:
            if entry.deleted or not isinstance(entry.value, dict):
                continue
            origin_nid = str(entry.origin_node_id or entry.value.get("node_id") or "").strip()
            if not origin_nid or origin_nid == ident.node_id or st.is_revoked(origin_nid):
                continue
            peer = peers.get(origin_nid)
            if peer is None or peer.status in {"offline", "revoked"}:
                continue
            if "read_projects" not in peer.permissions:
                continue
            doc = dict(entry.value)
            wkind = str(doc.get("kind") or "")
            if wkind == "system_access":
                continue
            if not include_all and wkind != "approval":
                continue
            if session_id is not None and str(doc.get("session_id") or "") != session_id:
                continue
            if execution_id is not None and str(doc.get("execution_id") or "") != execution_id:
                continue
            exp = float(doc.get("expires_at") or 0.0)
            if 0.0 < exp <= now:
                continue
            items.append({
                "wait_id": str(doc.get("wait_id") or entry.key),
                "execution_id": str(doc.get("execution_id") or ""),
                "session_id": doc.get("session_id"),
                "kind": wkind,
                "status": str(doc.get("status") or "open"),
                "claim_generation": int(doc.get("claim_generation") or 0),
                "workspace_id": str(doc.get("workspace_id") or "default"),
                "expires_at": exp,
                "created_at": float(doc.get("created_at") or 0.0),
                "request": {"summary": str(doc.get("summary") or wkind), "workspace_id": doc.get("workspace_id")},
                "remote": True,
                "mesh": True,
                "node_id": origin_nid,
                "machine_id": origin_nid,
                "machine_name": peer.display_name,
            })
        items.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
        return items

    async def resolve_remote_wait(
        self,
        coord: MeshCoordinator,
        wait_id: str,
        *,
        decision: str = "",
        reason: str = "",
        scope: str = "once",
        actor_principal: str | None = None,
        answer: Any = None,
        target_node_id: str | None = None,
    ) -> dict[str, Any]:
        """Forward a wait decision/question answer to the owning peer computer."""
        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        owner_nid = str(target_node_id or "").strip()
        if not owner_nid:
            entry = await asyncio.to_thread(
                lambda: next(
                    (
                        e
                        for e in st.list_crdt(namespace=MESH_WAITS_NS)
                        if not e.deleted and e.key == wait_id and isinstance(e.value, dict)
                    ),
                    None,
                )
            )
            if entry is not None:
                owner_nid = str(entry.origin_node_id or entry.value.get("node_id") or "").strip()
        if not owner_nid or owner_nid == ident.node_id:
            raise LookupError(f"remote mesh wait not found: {wait_id}")

        if await asyncio.to_thread(st.is_revoked, owner_nid):
            raise PermissionError(f"peer {owner_nid!r} is revoked")
        peer = await asyncio.to_thread(st.get_peer, owner_nid)
        if peer is None or peer.status == "revoked":
            raise LookupError(f"unknown owning node {owner_nid!r} for wait {wait_id}")
        if "send_messages" not in peer.permissions:
            raise PermissionError(f"peer {owner_nid!r} lacks send_messages permission")

        eff_principal = str(actor_principal or f"{ident.node_id}/owner").strip()
        res = await coord._post_to_peer_or_relay(
            peer,
            f"/api/mesh/waits/{wait_id}/resolve",
            {
                "decision": str(decision or ""),
                "reason": str(reason or ""),
                "scope": str(scope or "once"),
                "actor_principal": eff_principal,
                "answer": answer,
                "origin_node_id": ident.node_id,
            },
            visited=(),
        )
        if res is None:
            raise ConnectionError(f"owning node {owner_nid!r} unreachable for wait resolution")

        status_val = str(res.get("status") or "").lower()
        if res.get("wait_resolved") or status_val in {"resolved", "approved", "declined", "denied"}:
            await asyncio.to_thread(
                st.put_crdt,
                MESH_WAITS_NS,
                wait_id,
                None,
                deleted=True,
                origin_node_id=ident.node_id,
            )
        return {**res, "remote": True, "node_id": owner_nid}

    def handle_incoming_wait_resolution(
        self,
        wait_id: str,
        *,
        decision: str = "",
        reason: str = "",
        scope: str = "once",
        actor_principal: str = "mesh-peer",
        answer: Any = None,
        peer_node_id: str = "",
        wait_store: Any | None = None,
        coord: MeshCoordinator | None = None,
    ) -> dict[str, Any]:
        """Apply an authenticated remote owner's approval/question decision on this node."""
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.model import CommandKind
        from openprogram.runtime.execution.store import ExecutionConflict
        from openprogram.runtime.execution.waits import DurableWaitStore
        from openprogram.runtime.permissions.approvals.escalation import (
            get_approval_escalation_router,
        )

        wstore = wait_store if wait_store is not None else DurableWaitStore(default_store())
        exec_store = wstore.executions
        wait = wstore.get_wait(wait_id)
        if wait is None:
            raise LookupError(f"wait not found: {wait_id}")
        if wait.kind == "system_access":
            raise PermissionError("system_access waits cannot be resolved over mesh")

        eff_actor_id = str(actor_principal or (f"mesh:{peer_node_id}" if peer_node_id else "mesh-peer")).strip()
        actor_doc = {
            "kind": "owner",
            "speaker_kind": "owner",
            "authority_tier": "owner",
            "principal_id": eff_actor_id,
            "id": eff_actor_id,
            "mesh_peer_node_id": peer_node_id,
        }
        norm_dec = str(decision or "").strip().lower()  # An approval that names none is refused.

        if wait.kind == "approval" or (wait.kind == "confirm" and answer is None):
            out = get_approval_escalation_router().resolve_durable_wait(
                wait_id,
                decision=norm_dec,
                scope=str(scope or "once"),
                reason=str(reason or ""),
                actor=actor_doc,
                store=exec_store,
            )
        else:
            exec_rec = exec_store.get_execution(wait.execution_id)
            exp_ver = int(exec_rec.status_version) if exec_rec is not None else 0
            decline = norm_dec in {"deny", "decline", "reject"}
            cmd_kind = CommandKind.WAIT_DECLINE if decline else CommandKind.WAIT_ANSWER
            cmd_answer = str(reason or "Declined via paired computer") if decline else (True if answer is None else answer)
            try:
                _cmd, updated_wait, dup = wstore.resolve_with_command(
                    command_id=f"cmd_mw_{wait_id[:12]}_{secrets.token_hex(4)}",
                    execution_id=wait.execution_id,
                    expected_version=exp_ver,
                    actor=actor_doc,
                    kind=cmd_kind,
                    wait_id=wait_id,
                    generation=wait.claim_generation,
                    answer=cmd_answer,
                )
            except ExecutionConflict as exc:
                raise ValueError(str(exc)) from exc
            out = {
                "wait_id": wait_id,
                "execution_id": wait.execution_id,
                "status": updated_wait.status.value,
                "outcome": updated_wait.outcome,
                "decision": norm_dec,
                "wait_resolved": updated_wait.status.value in {"resolved", "declined"},
                "already_resolved": dup,
            }

        if coord is not None:
            with contextlib.suppress(Exception):
                self.publish_local_waits(coord, wait_store=wstore)
        return out


_DEFAULT_BRIDGE: MeshApprovalBridge | None = None
_BRIDGE_LOCK = threading.Lock()


def get_mesh_approval_bridge() -> MeshApprovalBridge:
    global _DEFAULT_BRIDGE
    with _BRIDGE_LOCK:
        if _DEFAULT_BRIDGE is None:
            _DEFAULT_BRIDGE = MeshApprovalBridge()
        return _DEFAULT_BRIDGE


def reset_mesh_approval_bridge() -> None:
    global _DEFAULT_BRIDGE
    with _BRIDGE_LOCK:
        _DEFAULT_BRIDGE = None


__all__ = [
    "MESH_WAITS_NS",
    "MeshApprovalBridge",
    "get_mesh_approval_bridge",
    "notify_approval_wait_changed",
    "register_p2p_approval_pusher",
    "reset_mesh_approval_bridge",
]
