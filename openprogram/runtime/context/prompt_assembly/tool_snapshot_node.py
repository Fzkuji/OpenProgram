"""Persist the exact tool classification used by a provider request."""
from __future__ import annotations

import json
import time
import uuid
import weakref
from typing import Any, NamedTuple, Optional

from openprogram.runtime.context.prompt_assembly.system_prompt_node import (
    _active_head_id,
    _branch_anchor_ids,
    _id_of,
    _legacy_snapshot_anchors,
    _snapshot_on_branch,
)

NODE_NAME = "context/tool_snapshot"


class _InForce(NamedTuple):
    """The record a conversation's branch stood at when this process last looked."""

    anchor_head_id: str | None
    node_id: str
    payload: str


#: Per store, each conversation's last answer: every request of a turn asks,
#: and finding it goes through all messages of the conversation.
_in_force: weakref.WeakKeyDictionary[Any, dict[str, _InForce]] = weakref.WeakKeyDictionary()
_IN_FORCE_LIMIT = 256


def _remember(known: dict[str, _InForce], session_id: str, record: _InForce) -> None:
    if session_id not in known and len(known) >= _IN_FORCE_LIMIT:
        known.clear()
    known[session_id] = record


def latest_recorded_tool_snapshot(
    store: Any,
    session_id: str,
    head_id: str | None = None,
) -> Optional[dict]:
    found = _latest_record(store, session_id, head_id)
    return found[1] if found is not None else None


def _latest_record(store: Any, session_id: str, head_id: str | None) -> Optional[tuple[str, dict]]:
    """The id and the value of the branch's last readable record."""
    try:
        nodes = store.get_nodes(session_id) or []
    except Exception:
        return None
    branch_anchors = _branch_anchor_ids(store, session_id, head_id)
    if branch_anchors == set():
        return None
    legacy_anchors = _legacy_snapshot_anchors(nodes)
    for node in reversed(nodes):
        if (_name_of(node) != NODE_NAME
                or not _snapshot_on_branch(
                    node,
                    branch_anchors,
                    legacy_anchor=legacy_anchors.get(_id_of(node)),
                )):
            continue
        try:
            value = json.loads(_output_of(node))
        except (TypeError, ValueError):
            return None
        return (_id_of(node), value) if isinstance(value, dict) else None
    return None


def record_tool_snapshot(
    store: Any,
    session_id: str | None,
    tools: list[Any],
    epoch: Optional[dict] = None,
) -> Optional[str]:
    """Record priced loaded/deferred rows after the turn toolset is frozen.

    ``epoch`` is the record of the request's tool epoch
    (``agent.loop.tool_epoch``), kept with the rows so a restarted Worker
    sends the same array for the rest of the epoch.

    Only into a conversation that exists: internal model calls (titles,
    say) carry a Runtime's ``op-…`` cache id, and writing there created
    an empty conversation per call.
    """
    if not session_id:
        return None
    try:
        from openprogram.runtime.context.token_accounting.budget import estimate_tools_breakdown

        rows = []
        for tool, estimate in zip(tools, estimate_tools_breakdown(tools)):
            rows.append({
                "name": estimate.get("name") or getattr(tool, "name", "") or "",
                "tokens": int(estimate.get("tokens") or 0),
                "deferred": bool(estimate.get("deferred")),
                "server": str(getattr(tool, "_mcp_server", None) or ""),
            })
        value: dict[str, Any] = {"tools": rows}
        if epoch:
            value["epoch"] = epoch
        payload = json.dumps(value, ensure_ascii=False, sort_keys=True)
        anchor_head_id = _active_head_id(store, session_id)
        known = _in_force.setdefault(store, {})
        kept = known.get(session_id)
        if kept is not None and kept.anchor_head_id == anchor_head_id and kept.payload == payload:
            node = store.get_node(session_id, kept.node_id)
            if node is not None and _name_of(node) == NODE_NAME:
                return None  # Still there: only a turn on this message records under it.
        if store.get_session(session_id) is None:
            return None
        previous = _latest_record(store, session_id, anchor_head_id)
        if previous is not None:
            old = json.dumps(previous[1], ensure_ascii=False, sort_keys=True)
            if old == payload:
                _remember(known, session_id, _InForce(anchor_head_id, previous[0], payload))
                return None

        from openprogram.state.store.session.nodes import Call, ROLE_CODE
        from openprogram.state.store import SessionNodeWriter

        node = Call(
            id="ctxtools_" + uuid.uuid4().hex[:10],
            created_at=time.time(),
            role=ROLE_CODE,
            name=NODE_NAME,
            output=payload,
            caller="ROOT",
            predecessor=None,
            metadata={
                "display": "runtime",
                "anchor_head_id": anchor_head_id or "",
            },
        )
        SessionNodeWriter(store, session_id).append(node)
        _remember(known, session_id, _InForce(anchor_head_id, node.id, payload))
        return node.id
    except Exception:
        return None


def _name_of(node: Any) -> str:
    if isinstance(node, dict):
        return str(node.get("name") or node.get("function") or "")
    return str(getattr(node, "name", "") or "")


def _output_of(node: Any) -> str:
    if isinstance(node, dict):
        return str(node.get("output") or node.get("content") or "")
    return str(getattr(node, "output", "") or "")


__all__ = ["NODE_NAME", "latest_recorded_tool_snapshot", "record_tool_snapshot"]
