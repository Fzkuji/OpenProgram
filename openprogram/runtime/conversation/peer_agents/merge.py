"""Merge N peer sessions into one target reply.

In the peer-session model, ``merge`` is the symmetric counterpart of
``attach``:

  * ``attach`` makes a branch's reply visible inside another point
    in the DAG via a pointer node (written by ``run_agent_turn``).
  * ``merge`` aggregates N peer sessions' results into one new turn
    on a designated target session, recording the ancestry as a
    multi-parent ContextCommit.

There's no parent / child between the sessions themselves — those
labels are just node-level relationships ("this attach node lives
on session X", "this merge node had these N parents"). The sessions
are equal peers.

Pipeline:

  1. For each input session: load its latest ContextCommit (so the
     ``commit_parents`` we write can point at a real commit, not a stub),
     and pull its final assistant text from the session's HEAD chain
     (one short string we can drop into the merge prompt).
  2. Build a prompt with ``<session label="...">…</session>`` blocks
     plus the user's merge instruction.
  3. Run ``process_user_turn`` on the target session
     (``history_override=[]`` — the prompt is self-contained).
  4. Save a fresh ContextCommit on the target with
     ``commit_parents = [target's prior commit id, *peer commit ids]``.

The merge result lands on the target session as a regular assistant
turn; the multi-parent ContextCommit records the lineage so the UI
timeline can show where the merge drew from.
"""
from __future__ import annotations

import logging
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Optional

_log = logging.getLogger(__name__)


@dataclass
class MergeTurnResult:
    target_session_id: str = ""
    target_assistant_id: Optional[str] = None
    commit_id: Optional[str] = None
    commit_parents: list[str] = field(default_factory=list)
    final_text: str = ""
    failed: bool = False
    error: Optional[str] = None
    base_peer: Optional[int] = None
    """Index into ``peers`` that the caller marked as the "base"
    (attach-style merge — one peer carries forward, the rest are
    supplemental context). None = symmetric merge, all peers equal."""
    branch_id: Optional[str] = None
    """The target branch the merge reply was written to."""


def _peer_final_text(
    store, sid: str, head_id: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """Pull the most recent assistant content + resolved head id from a
    peer branch. ``head_id=None`` falls back to the session's current
    head — i.e. "whatever the user is looking at". A specific head_id
    lets the caller pick a branch tip (sibling head, historical fork
    point, etc.) within the same session.

    Returns (text, head_id). Empty text + None head means the branch
    has no assistant turns or the session is unknown."""
    pair = store._open(sid)
    if not pair:
        return "", None
    _session_log, idx = pair
    head = head_id or idx.head_id
    if not head or head not in idx.nodes_by_id:
        return "", None
    visited: set[str] = set()
    cur = head
    while cur and cur not in visited:
        visited.add(cur)
        node = idx.nodes_by_id.get(cur)
        if node is None:
            break
        if (node.role or "") in ("assistant", "llm") and (node.output or "").strip():
            return str(node.output), head
        # Conversation edge only: at a spawn branch root
        # (predecessor=None, caller=<spawning node>) the caller
        # fallback walked out into the PARENT branch and returned
        # that branch's text as this peer's latest.
        cur = node.predecessor or None
    return "", head


def _peer_latest_commit_id(
    store, sid: str, head_id: Optional[str], *, explicit_head: bool = False,
) -> Optional[str]:
    """Best-available ContextCommit id for a peer branch — load the
    branch-specific commit for ``head_id`` first, falling back to the
    session-global latest commit ONLY when ``head_id`` is that session's
    active ``head_id`` (never for an unrelated side branch)."""
    if not head_id:
        return None
    try:
        from openprogram.state.store.session.context_commit.store import load_commit_for_head
        c = load_commit_for_head(store, sid, head_id)
        if c is not None:
            return c.id
    except Exception:
        _log.debug("head commit lookup failed for session %s head %s", sid, head_id, exc_info=True)
    sess_head = (store.get_session(sid) or {}).get("head_id")
    if (explicit_head or sess_head) and head_id != sess_head:
        return None
    try:
        from openprogram.state.store.session.context_commit.store import load_latest_commit
        c = load_latest_commit(store, sid)
        if c is not None:
            return c.id
    except Exception:
        # No commit id: the peer merges as plain text.
        _log.debug("latest commit lookup failed for session %s", sid, exc_info=True)
    return None


def _build_prompt(
    peers: list[dict], message: str, base_peer: Optional[int] = None,
) -> str:
    """Build the user-text shown to the merge agent.

    The peers' full content has been injected into context via attach
    pointers (see ``process_merge_turn`` — it writes one attach pointer
    per peer before triggering the turn, and the generator expands each
    into a delimited [Attached from "label"] / [End of attached content]
    block). This prompt is therefore just the *instruction* layer:
    label list + any user-supplied merge instruction + base-peer
    framing.

    Per the design (docs/design/context/overview.md scenario D),
    this avoids paying for the peers' text twice (once embedded as
    attached items, once embedded inline in the prompt body).
    """
    parts: list[str]
    if base_peer is not None and 0 <= base_peer < len(peers):
        base_label = (
            peers[base_peer].get("label")
            or peers[base_peer].get("session_id")
            or "peer"
        )
        parts = [
            "Multiple peer branches' content is attached above as "
            "[Attached from \"...\"] blocks.",
            f"BASE branch: \"{base_label}\" — write your reply as a "
            "coherent continuation of it, folding the other branches' "
            "content in as supplemental context.",
        ]
    else:
        parts = [
            "Multiple peer branches' content is attached above as "
            "[Attached from \"...\"] blocks.",
            "Consolidate them into a single coherent answer; treat all "
            "branches as equally authoritative.",
        ]
    labels = [
        (p.get("label") or p.get("session_id") or "peer") for p in peers
    ]
    if labels:
        parts.append("Branches: " + ", ".join(f'"{lbl}"' for lbl in labels))
        # Compatibility: tests / older log scanners look for
        # `session label="..."` substrings — keep that surface so the
        # base_peer attribute is discoverable in the prompt log.
        decorated: list[str] = []
        for i, lbl in enumerate(labels):
            attr = ' role="base"' if (base_peer is not None and i == base_peer) else ""
            decorated.append(f'<session label="{lbl}"{attr}/>')
        parts.append(" ".join(decorated))
    if message and message.strip():
        parts.append("")
        parts.append("Merge instruction:")
        parts.append(message.strip())
    return "\n".join(parts)


def _commit_id() -> str:
    return f"commit_{secrets.token_hex(8)}"


def _attach_id() -> str:
    """Mint a short hex id for a merge-temp attach pointer node."""
    return secrets.token_hex(6)


def process_merge_turn(
    target_session_id: str,
    sub_sessions: Optional[list] = None,
    message: str = "",
    agent_id: str = "main",
    *,
    peers: Optional[list[dict]] = None,
    base_peer: Optional[int] = None,
    target_branch_id: Optional[str] = None,
) -> MergeTurnResult:
    """Aggregate N branches onto ``target_session_id``.

    A "branch" here is a ``(session_id, head_id)`` pair. The two input
    forms (``peers`` taking dicts, ``sub_sessions`` taking session ids)
    coexist for back-compat — internally we normalize to one list of
    ``{session_id, head_id}`` records. ``head_id=None`` falls back to
    that session's current head.

    Same-session and cross-session merges go through the same code:
    pass two entries with the same ``session_id`` and different
    ``head_id``s to merge two siblings in one DAG; pass entries from
    different sessions to merge peer agents.

    ``base_peer`` (int, optional): index into the resolved peers list
    marking which branch is the "base" — the merge agent is told to
    write its reply as a continuation of that branch, with the others
    as supplemental context. None ⇒ symmetric merge, all peers equal.
    Attach-style ("graft B onto A") = ``base_peer = <A's index>``.

    ``target_branch_id`` is the target's branch the merge was started on;
    the reply continues that branch even if another one is selected by the
    time it is written. ``None`` takes the branch selected now.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.context_commit.store import save_commit, load_commit_for_head
    from openprogram.state.store.session.context_commit.types import (
        ContextCommit, CURRENT_RULES_VERSION,
    )

    store = default_db()
    if store._open(target_session_id) is None:
        return MergeTurnResult(
            target_session_id=target_session_id,
            failed=True,
            error=f"target session {target_session_id!r} not found",
        )

    raw_peers: list[dict] = []
    if peers:
        for p in peers:
            if not isinstance(p, dict):
                continue
            sid = (p.get("session_id") or "").strip()
            if not sid:
                continue
            raw_peers.append({
                "session_id": sid,
                "head_id": (p.get("head_id") or None),
            })
    if sub_sessions:
        for sid in sub_sessions:
            sid_s = (str(sid) if sid is not None else "").strip()
            if not sid_s:
                continue
            raw_peers.append({"session_id": sid_s, "head_id": None})

    if not raw_peers:
        return MergeTurnResult(
            target_session_id=target_session_id,
            failed=True,
            error="no peer branches provided",
        )

    resolved: list[dict] = []
    missing: list[str] = []
    base_idx: Optional[int] = None
    for orig_idx, p in enumerate(raw_peers):
        sid = p["session_id"]
        head_id_in = p["head_id"]
        text, head_id = _peer_final_text(store, sid, head_id_in)
        if not text and head_id is None:
            missing.append(f"{sid}:{head_id_in or 'HEAD'}")
            continue
        if base_peer is not None and orig_idx == base_peer:
            base_idx = len(resolved)
        resolved.append({
            "session_id": sid,
            "text": text,
            "head_id": head_id,
            "label": _label_for(store, sid, head_id),
            "commit_id": _peer_latest_commit_id(
                store, sid, head_id, explicit_head=bool(head_id_in),
            ),
        })

    if not resolved:
        return MergeTurnResult(
            target_session_id=target_session_id,
            failed=True,
            error=(
                "no peer branches yielded content; "
                f"missing={missing!r}"
            ),
        )
    peers = resolved

    target_sess = store.get_session(target_session_id) or {}
    target_branch_id, target_head = _target_branch(target_sess, target_branch_id)
    merge_prompt = _build_prompt(peers, message, base_peer=base_idx)
    import asyncio
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter, STOPPED_BEFORE_START

    # ``history_override=None`` lets the dispatcher load the active
    # branch, so the attach pointers just written are part of the
    # history the merge turn renders.
    from openprogram.runtime.conversation.session_settings.session_config import conversation_permission
    from openprogram.runtime.permissions.authority import authority_from_message
    from openprogram.state.authority import runtime_authority
    _parent_authority = authority_from_message(
        target_session_id, target_head or "",
    )
    req = TurnRequest(
        session_id=target_session_id,
        user_text=merge_prompt,
        agent_id=agent_id,
        source="merge_turn",
        history_override=None,
        **({"branch_id": target_branch_id} if target_branch_id else {}),
        **conversation_permission(target_session_id),
        **runtime_authority(_parent_authority, "merge_turn"),
    )
    try:
        from openprogram.runtime.events import emit_ws_frame
        # The merge turn streams to the open chat like any turn.
        adapter = CanonicalAgentAdapter(event_sink=emit_ws_frame)
        admission = adapter.admit(
            req,
            trusted_actor=_parent_authority,
            user_message_id=req.user_msg_id,
            config_snapshot_ref=f"merge:{target_session_id}",
        )
    except Exception as e:  # noqa: BLE001
        return MergeTurnResult(
            target_session_id=target_session_id,
            failed=True,
            error=f"{type(e).__name__}: {e}",
        )

    # Pre-merge attach injection (D1/D7 of scenario D, see
    # docs/design/context/overview.md). The bounded merge payload has now
    # been admitted; only then persist these temporary content pointers and
    # guarantee they are cleaned up on every exit path.
    attach_node_ids: list[str] = []
    keep_terminalized_attaches = False

    def _terminalize_attach_nodes(reason: str, detail: str = "") -> None:
        if not attach_node_ids:
            return
        try:
            from openprogram.state.store import SessionNodeWriter

            writer = SessionNodeWriter(store, target_session_id)
            for node_id in attach_node_ids:
                writer.update(
                    node_id,
                    output={"error": detail or reason},
                    metadata={"status": "failed", "reason_code": reason},
                )
        except Exception:
            _log.warning(
                "merge attach nodes left non-terminal in session %s (%s)",
                target_session_id,
                reason,
                exc_info=True,
            )

    try:
        if target_head is None and not store.message_exists(target_session_id, "ROOT"):
            try:
                from openprogram.state.store.session.nodes import Call as _RootCall, ROLE_USER as _ROLE_USER
                from openprogram.state.store import SessionNodeWriter as _RootWriter
                _RootWriter(store, target_session_id, advance_head=False).append(_RootCall(
                    id="ROOT", created_at=time.time(), role=_ROLE_USER,
                    output="", metadata={"display": "root"},
                ))
            except Exception:
                _log.warning("failed seeding ROOT for empty merge target %s", target_session_id, exc_info=True)

        attach_pred = target_head or "ROOT"
        for i, p in enumerate(peers):
            attach_node_id = _attach_id()
            attach_msg = {
                "id": attach_node_id,
                "role": "assistant",
                "display": "runtime",
                "function": "attach",
                "content": (p.get("text") or "(no output)").strip(),
                "predecessor": attach_pred,
                "timestamp": time.time(),
                "agent_id": agent_id,
                "extra": json.dumps({
                    "attach": {
                        "session_id": p.get("session_id"),
                        "head_id": p.get("head_id"),
                        "label": p.get("label") or "",
                        "manual": False,
                        "source_commit_id": p.get("commit_id"),
                        "is_base": (base_idx is not None and i == base_idx),
                        "merge_temp": True,
                    },
                }, default=str),
            }
            try:
                store.append_message(target_session_id, attach_msg, advance_head=False)
                attach_node_ids.append(attach_node_id)
                if target_head is None:
                    attach_pred = attach_node_id
            except Exception:
                # The merge still runs; this peer just has no attach card.
                _log.warning("merge attach node not recorded in session %s", target_session_id, exc_info=True)

        try:
            activated = asyncio.run(adapter.activate(admission))
        except Exception as e:  # noqa: BLE001
            try:
                adapter.fail_admission(
                    admission, reason_code="agent_runner_error", failure_text=f"{type(e).__name__}: {e}",
                )
            except Exception:
                _log.warning("merge admission not failed for session %s", target_session_id, exc_info=True)
            return MergeTurnResult(
                target_session_id=target_session_id,
                failed=True,
                error=f"{type(e).__name__}: {e}",
            )
        if activated is None:
            # A stop reached the merge turn before it ran; it ended cancelled.
            _terminalize_attach_nodes("stopped_before_start", STOPPED_BEFORE_START)
            keep_terminalized_attaches = True
            return MergeTurnResult(
                target_session_id=target_session_id,
                failed=True,
                error=STOPPED_BEFORE_START,
            )
        _active, turn = activated

        if turn.failed:
            return MergeTurnResult(
                target_session_id=target_session_id,
                target_assistant_id=turn.assistant_msg_id,
                final_text=turn.final_text or "",
                failed=True,
                error=turn.error,
            )

        parents: list[str] = []
        prev = load_commit_for_head(store, target_session_id, turn.assistant_msg_id)
        if prev is not None and prev.id:
            parents.append(prev.id)
        for p in peers:
            if p.get("commit_id"):
                parents.append(p["commit_id"])

        commit = ContextCommit(
            id=_commit_id(),
            session_id=target_session_id,
            commit_parent=parents[0] if parents else None,
            commit_parents=parents,
            created_at=time.time(),
            head_node_id=turn.assistant_msg_id,
            rules_version=CURRENT_RULES_VERSION,
            total_tokens=len(turn.final_text or "") // 4,
            items=[],
            summary="merge: " + ", ".join(p["label"] for p in peers),
        )
        try:
            save_commit(store, commit)
        except Exception as e:  # noqa: BLE001
            return MergeTurnResult(
                target_session_id=target_session_id,
                target_assistant_id=turn.assistant_msg_id,
                commit_id=None,
                commit_parents=parents,
                final_text=turn.final_text or "",
                failed=True,
                error=f"save_commit failed: {type(e).__name__}: {e}",
            )
    finally:
        if attach_node_ids and not keep_terminalized_attaches:
            temp_set = set(attach_node_ids)
            if target_head is None and req.user_msg_id:
                try:
                    found_user = store.get_messages_by_id(target_session_id, [req.user_msg_id])
                    if found_user and found_user[0].get("predecessor") in temp_set:
                        store.update_node(target_session_id, req.user_msg_id, predecessor="ROOT")
                except Exception:
                    _log.warning("empty-target merge user node not reparented in %s", target_session_id, exc_info=True)
            for nid in attach_node_ids:
                try:
                    store.drop_message(target_session_id, nid)
                except Exception:
                    _log.warning("merge_temp attach %s not dropped in session %s", nid, target_session_id, exc_info=True)

    # Retire only prior manual attach pointers on ``target_head`` that match
    # the exact ``(session_id, head_id)`` peer pairs folded into this merge;
    # never scan other branches or delete historical spawn attach cards.
    peer_pairs = {
        (str(p.get("session_id") or target_session_id).strip(), str(p["head_id"]).strip())
        for p in peers
        if p.get("head_id")
    }
    if target_head and peer_pairs:
        try:
            existing = store.get_messages(target_session_id) or []
        except Exception:
            existing = []
        for m in existing:
            if m.get("function") != "attach":
                continue
            if m.get("predecessor") != target_head and m.get("caller") != target_head:
                continue
            attach_data = m.get("attach")
            if not isinstance(attach_data, dict) or attach_data.get("manual") is not True:
                continue
            ref_sid = str(attach_data.get("session_id") or target_session_id).strip()
            ref_head = str(attach_data.get("head_id") or "").strip()
            if (ref_sid, ref_head) in peer_pairs:
                try:
                    store.drop_message(target_session_id, m["id"])
                except Exception:
                    _log.warning("stale manual attach %s not dropped in session %s", m.get("id"), target_session_id, exc_info=True)

    # Hide consumed same-session non-base side branches from the target
    # session's Branches panel. Never mark foreign peer sessions' heads as
    # merged, and never mark the target session's own active branch head.
    same_session_heads: list[str] = []
    for idx_p, p in enumerate(peers):
        sid = p.get("session_id") or target_session_id
        hid = p.get("head_id")
        if (
            sid == target_session_id
            and hid
            and hid != target_head
            and hid != turn.assistant_msg_id
            and (base_idx is None or idx_p != base_idx)
            and hid not in same_session_heads
        ):
            same_session_heads.append(hid)
    if same_session_heads:
        try:
            store.mark_merged(target_session_id, same_session_heads)
        except Exception:
            # Cosmetic: merged heads still show as branch tips.
            _log.warning("merged heads not marked in session %s", target_session_id, exc_info=True)


    return MergeTurnResult(
        target_session_id=target_session_id,
        target_assistant_id=turn.assistant_msg_id,
        commit_id=commit.id,
        commit_parents=parents,
        final_text=turn.final_text or "",
        failed=False,
        base_peer=base_idx,
        branch_id=target_branch_id,
    )


def still_selected(session_id: str, branch_id: str | None) -> bool:
    """Whether the merge's branch is still the selected one, so the
    conversation's head may follow its reply. A merge on a branch the person
    left only moves that branch (the store already did)."""
    if not branch_id:
        return True
    from openprogram.runtime.context.session_database import default_db
    return (default_db().get_session(session_id) or {}).get("active_branch_id") == branch_id


def _target_branch(session: dict, branch_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """The merge's target branch and its tip: the named branch's record,
    else the selected branch and the conversation's head."""
    active = session.get("active_branch_id")
    branch_id = branch_id or active
    if branch_id and branch_id != active:
        ref = (session.get("branch_refs") or {}).get(branch_id)
        if isinstance(ref, dict) and ref.get("head_id") and ref.get("status") != "aborted":
            return branch_id, ref["head_id"]
        branch_id = active
    return branch_id, session.get("head_id")


def _label_for(store, sid: str, head_id: Optional[str] = None) -> str:
    """Human-readable handle for a peer branch in the merge prompt.

    Same-session branches are disambiguated by suffixing a short head
    id (e.g. ``Main@d80a74``) so a merge prompt that bundles two
    sibling forks doesn't list them with the same label."""
    try:
        sess = store.get_session(sid) or {}
        base = ""
        for k in ("label", "title"):
            v = sess.get(k)
            if isinstance(v, str) and v.strip():
                base = v.strip()[:32]
                break
        if not base:
            base = sid
        if head_id and sess.get("head_id") != head_id:
            return f"{base}@{head_id[:6]}"
        return base
    except Exception:
        return sid
