"""The ``context_manage`` tool — CLM-Epoch curation, staging, commit, and lossless LCM zoom-in.

Kept strictly lazy-importing so loading the tool registry does not pull
``epoch``, ``staging``, ``persistence``, ``session_store``, or tokenizers into
the worker startup module budget.
"""
from __future__ import annotations

import logging
from typing import Any, Mapping

from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles

_log = logging.getLogger(__name__)

_READ_ACTIONS = frozenset({"status", "inspect", "search", "expand"})
_VALID_ACTIONS = frozenset({
    "status", "inspect", "pin", "unpin", "note", "stage_prune", "commit_epoch", "search", "expand",
})

_DESC = (
    "Context epochs & archive. action=status|pin|unpin|note|stage_prune|commit_epoch|search|expand; "
    "target=node|epoch|span|turns:a-b; text=note|reason|query; section=note section/pin label; "
    "commit_epoch uses working_state, pins, spans."
)


def _action_of(args: Mapping[str, Any] | None) -> str:
    return str((args or {}).get("action") or "").strip().lower()


def _reads_only(args: Mapping[str, Any] | None) -> bool:
    return _action_of(args) in _READ_ACTIONS


def _capability(args: Mapping[str, Any] | None) -> str:
    return "fs.read" if _reads_only(args) else "runtime.control"


tool_profiles.register(
    "context_manage",
    tool_profiles.ToolProfile(
        capability=_capability,
        reads_only=_reads_only,
    ),
)


@function(
    name="context_manage",
    description=_DESC,
    toolset=["core"],
)
def context_manage(
    action: str,
    target: str = "",
    text: str = "",
    section: str = "",
    line_range: list[int] | None = None,
    working_state: str = "",
    pins: list[Any] | None = None,
    spans: list[Any] | None = None,
    keep_recent_turns: int = 2,
    max_chars: int = 12000,
) -> str:
    """Manage context epochs and lossless history archive."""
    return _context_manage_impl(
        action=action,
        target=target,
        text=text,
        section=section,
        line_range=line_range,
        working_state=working_state,
        pins=pins,
        spans=spans,
        keep_recent_turns=keep_recent_turns,
        max_chars=max_chars,
    )


def _resolve_session_and_db(
    session_id: str | None = None,
    db: Any = None,
) -> tuple[str | None, Any, str | None]:
    from openprogram.programs._authoring.helpers import current_session_id

    sid = (session_id or current_session_id() or "").strip()
    if not sid:
        return None, None, "[context_manage error] no active session bound to this call."
    if db is None:
        from openprogram.runtime.context import session_database

        db = session_database.turn_store(sid)
    return sid, db, None


def _resolve_caller_authority(
    session_id: str,
    explicit_authority: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Resolve runtime-owned caller authority (fail-closed; never trusts tool args)."""
    from openprogram.state.authority import is_scoped_principal, normalize_authority

    if explicit_authority is not None:
        return dict(explicit_authority)

    candidates: list[dict[str, Any]] = []
    try:
        from openprogram.runtime.agent.turns.request import get_turn_request
        from openprogram.runtime.permissions.approvals.lifecycle import current_permission_request

        req = get_turn_request()
        if req is not None:
            live_req = current_permission_request(req)
            req_auth = normalize_authority(live_req)
            if req_auth:
                candidates.append(req_auth)
            elif any(
                getattr(live_req, field, None) is not None
                for field in ("authority_tier", "speaker_kind", "speaker_id", "principal_id", "interaction")
            ):
                return {
                    "authority_tier": getattr(live_req, "authority_tier", None),
                    "speaker_kind": getattr(live_req, "speaker_kind", None),
                    "speaker_id": getattr(live_req, "speaker_id", None),
                    "speaker_display": getattr(live_req, "speaker_display", None),
                    "principal_id": getattr(live_req, "principal_id", None),
                    "interaction": getattr(live_req, "interaction", None),
                }
    except Exception:
        _log.debug("could not read live turn_request authority", exc_info=True)

    try:
        from openprogram.state.store import _current_turn_id

        turn_id = _current_turn_id.get()
        if turn_id and session_id:
            from openprogram.runtime.permissions.authority import turn_origin

            _origin_id, origin_auth = turn_origin(session_id, str(turn_id))
            if origin_auth:
                candidates.append(origin_auth)
    except Exception:
        _log.debug("could not read turn_origin authority", exc_info=True)

    if not candidates:
        return None
    for auth in candidates:
        if is_scoped_principal(auth) or auth.get("authority_tier") != "owner":
            return auth
    return candidates[0]


def _resolve_memory_readable(
    explicit: bool | None = None,
    *,
    graph: Any = None,
    head_id: str | None = None,
    active_summary: Any = None,
) -> bool:
    if explicit is not None:
        return bool(explicit)
    from openprogram.runtime.context.scope import memory_readable

    if not memory_readable():
        return False
    if active_summary is not None:
        mp = (getattr(active_summary, "metadata", None) or {}).get("memory_policy")
        if isinstance(mp, Mapping) and mp.get("mode") == "off":
            return False
    if graph is not None and head_id and head_id in graph.nodes:
        mp = (graph.nodes[head_id].metadata or {}).get("memory_policy")
        if isinstance(mp, Mapping) and mp.get("mode") == "off":
            return False
    return True


def _compaction_audience_for(mem_readable: bool) -> str:
    from openprogram.runtime.context.prompt_assembly.turn_context import OWN_PROMPT, without_recall

    return OWN_PROMPT if mem_readable else without_recall(OWN_PROMPT)


def _find_commit_cut_index(history: list[dict[str, Any]], keep_recent_turns: int) -> int:
    """Return index ``cut_idx`` in rendered ``history`` keeping ``keep_recent_turns`` recent user turns."""
    n = len(history)
    if n < 2:
        return 0
    keep = max(1, int(keep_recent_turns or 1))
    user_indices = [
        idx
        for idx, row in enumerate(history)
        if str(row.get("role") or "").strip().lower() == "user"
        and not row.get("compaction")
        and (row.get("function") or "") != "context/summary"
    ]
    if len(user_indices) > keep:
        cut_idx = user_indices[-keep]
        if 0 < cut_idx < n:
            return cut_idx
    # Fallback when history has few user turns (e.g. single long turn or synthetic rows):
    # keep at least the final turn/message while covering earlier rows.
    if keep <= 1 and n >= 2:
        if user_indices and user_indices[-1] > 0:
            return user_indices[-1]
        return n - 1
    return 0


def _merge_staged_notes(working_state: str, stage: Any) -> str:
    ws = str(working_state or "").strip()
    staged_md = stage.render_notes_markdown() if stage is not None else ""
    if not staged_md:
        return ws
    if not ws:
        return staged_md
    # Append only staged note lines not already present verbatim in working_state.
    missing_notes = [n for n in stage.notes if n.text and n.text not in ws]
    if not missing_notes:
        return ws
    from openprogram.runtime.context.compaction.staging import StageManifest

    subset = StageManifest(
        branch_id=stage.branch_id,
        epoch_anchor=stage.epoch_anchor,
        notes=tuple(missing_notes),
    )
    extra = subset.render_notes_markdown()
    return f"{ws}\n\n{extra}" if extra else ws


def _format_tokens_k(tokens: int) -> str:
    if tokens >= 1_000:
        return f"{tokens:,} (~{tokens / 1_000:.1f}K)"
    return f"{tokens:,}"


def _action_status(
    db: Any,
    session_id: str,
    *,
    branch_id: str | None = None,
    head_id: str | None = None,
    memory_readable: bool | None = None,
) -> str:
    from openprogram.runtime.context.compaction.epoch import EpochPayload, is_epoch_v2
    from openprogram.runtime.context.compaction.persistence import rendered_history
    from openprogram.runtime.context.compaction.staging import (
        get_stage,
        peek_pending_epoch_commit,
        resolve_branch_and_anchor,
    )
    from openprogram.runtime.context.session_dag.render import render_dag_messages
    from openprogram.runtime.context.token_accounting import context_record
    from openprogram.runtime.context.token_accounting.session_stats import session_model_window
    from openprogram.runtime.context.token_accounting.tokens import _text_tokens, estimate_history_tokens
    from openprogram.state.store.session.nodes import MODEL_CALL, call_as_read
    from openprogram.state.store.session.reading.summaries import active_summary_for_chain, is_summary
    from openprogram.state.store.session.reading.visibility import render_context, render_path, render_spine

    sess = db.get_session(session_id) or {}
    resolved_branch, resolved_head, resolved_anchor, graph = resolve_branch_and_anchor(
        db, session_id, branch_id=branch_id, head_id=head_id,
    )
    active_summary = None
    if graph is not None and resolved_head and resolved_head in graph.nodes:
        active_summary = active_summary_for_chain(graph, render_spine(graph, resolved_head))

    mem_ok = _resolve_memory_readable(
        memory_readable, graph=graph, head_id=resolved_head, active_summary=active_summary,
    )
    stage = get_stage(
        session_id,
        branch_id=resolved_branch,
        head_id=resolved_head,
        epoch_anchor=resolved_anchor,
        filter_to_chain=True,
        memory_readable=mem_ok,
        graph=graph,
        db=db,
    )

    model_id, window = session_model_window(sess)
    stored_count = context_record.at_head(session_id, resolved_head, db=db) if resolved_head else None
    rendered_tokens = 0
    if stored_count is not None and stored_count.get("input_used"):
        rendered_tokens = int(stored_count["input_used"])
        if not window and stored_count.get("context_window"):
            window = int(stored_count["context_window"])
    elif graph is not None and resolved_head and resolved_head in graph.nodes:
        ids = render_context(graph, head_id=resolved_head, frame_entry_seq=-1)
        msgs = render_dag_messages(graph, ids, audience=_compaction_audience_for(mem_ok))
        rendered_tokens = estimate_history_tokens(msgs)

    history_rows = rendered_history(db, session_id, resolved_head) if resolved_head else []
    tail_rows = [
        r for r in history_rows
        if not r.get("compaction") and (r.get("function") or "") != "context/summary"
    ]

    lines: list[str] = [
        f"Context status (session={session_id}, branch={resolved_branch}, head={resolved_head or 'none'}):",
    ]
    if window:
        pct = round((rendered_tokens / window) * 100.0, 1)
        lines.append(
            f"- Occupancy: {_format_tokens_k(rendered_tokens)} / {window:,} tokens ({pct}%)"
            + (f" [{model_id}]" if model_id else "")
        )
    else:
        lines.append(f"- Occupancy: {_format_tokens_k(rendered_tokens)} tokens (model window unknown)")

    if active_summary is not None:
        if is_epoch_v2(active_summary):
            ep = EpochPayload.from_node(active_summary)
            tr = f"{ep.covered_turn_range[0]}-{ep.covered_turn_range[1]}"
            lines.append(
                f"- Active epoch: ep{ep.epoch_seq} ({active_summary.id}, mode={ep.compaction_mode}, "
                f"turns={tr}, pins={len(ep.pinned_items)}, spans={len(ep.spans)}, saved={ep.tokens_saved:,} tok)"
            )
        else:
            lines.append(f"- Active epoch: legacy v1 summary ({active_summary.id})")
    else:
        lines.append("- Active epoch: none (uncompacted branch)")

    lines.append(f"- Active tail: {len(tail_rows)} uncovered message(s)")

    # Surface the largest visible tool calls in the active tail so the model knows exact node_ids.
    if graph is not None and resolved_head and resolved_head in graph.nodes:
        retracted = set(getattr(graph, "retracted", ()) or ())
        tail_ids = {str(r.get("id")) for r in tail_rows if r.get("id")}
        heavy_calls: list[tuple[int, str, str]] = []
        for nid in render_path(graph, resolved_head):
            if nid in retracted:
                continue
            node = graph.nodes.get(nid)
            if node is None or not node.is_code() or is_summary(node):
                continue
            if node.caller not in tail_ids:
                continue
            md = node.metadata or {}
            if md.get("expose") == "hidden" or md.get("retracted"):
                continue
            seen = call_as_read(node)
            tname = (seen[0] if seen is not None else node.name) or "tool"
            raw_out = seen[2] if (MODEL_CALL in md and seen is not None) else node.output
            tok = _text_tokens(raw_out if isinstance(raw_out, str) else str(raw_out or ""))
            if tok >= 200:
                heavy_calls.append((tok, node.id, tname))
        if heavy_calls:
            heavy_calls.sort(reverse=True)
            top = ", ".join(f"{nid} ({tname}, ~{tok:,} tok)" for tok, nid, tname in heavy_calls[:6])
            lines.append(f"- Largest tail tool nodes: {top}")

    stale_note = f", {stage.stale_dropped} off-branch/stale ignored" if stage.stale_dropped else ""
    lines.append(
        f"- Staged scratchpad: {len(stage.pins)} pin(s), {len(stage.notes)} note(s), "
        f"{len(stage.prunes)} prune(s){stale_note}"
    )
    if stage.pins:
        pin_preview = ", ".join(
            f"{p.node_id}" + (f"[{p.line_range[0]}-{p.line_range[1]}]" if p.line_range else "")
            + (f" ({p.label})" if p.label else "")
            for p in stage.pins[:8]
        )
        lines.append(f"  staged pins: {pin_preview}")
    if stage.notes:
        by_sec: dict[str, int] = {}
        for note in stage.notes:
            by_sec[note.section] = by_sec.get(note.section, 0) + 1
        sec_str = ", ".join(f"{k}={v}" for k, v in sorted(by_sec.items()))
        lines.append(f"  staged notes by section: {sec_str}")

    pending = peek_pending_epoch_commit(session_id, resolved_branch)
    if pending is not None:
        lines.append(
            f"- Pending epoch switch: ep{pending.epoch_seq} ({pending.epoch_id}, "
            f"saved {pending.tokens_saved:,} tok)"
        )

    if active_summary is not None and is_epoch_v2(active_summary):
        ep = EpochPayload.from_node(active_summary)
        if ep.epoch_index:
            lines.append(f"- Archived epochs ({len(ep.epoch_index)}):")
            for entry in ep.epoch_index:
                tr = f"{entry.turn_range[0]}-{entry.turn_range[1]}"
                leaves = f", leaves={len(entry.effective_leaf_ids)}" if entry.depth > 0 else ""
                lines.append(
                    f"  - {entry.epoch_id} (ep{entry.epoch_seq}, d{entry.depth}, "
                    f"turns {tr}, {entry.tokens_covered:,} tok{leaves}): {entry.topic}"
                )
        else:
            lines.append("- Archived epochs: (none beyond active epoch)")
    else:
        lines.append("- Archived epochs: (none)")

    return "\n".join(lines)


def _resolve_clm_settings() -> dict[str, Any]:
    """Read live Slice E ``clm_compaction_settings()`` with safe fallback to epoch defaults."""
    from openprogram.runtime.context.compaction.epoch import (
        DEFAULT_MAX_INDEX_EPOCHS,
        DEFAULT_MAX_PINNED_TOKENS,
        DEFAULT_MAX_WORKING_STATE_TOKENS,
        DEFAULT_MIN_SAVED_TOKENS,
        DEFAULT_ROLLUP_BATCH_SIZE,
    )

    defaults: dict[str, Any] = {
        "compaction_mode": "clm_epoch",
        "max_working_state_tokens": DEFAULT_MAX_WORKING_STATE_TOKENS,
        "max_pinned_tokens": DEFAULT_MAX_PINNED_TOKENS,
        "max_index_epochs": DEFAULT_MAX_INDEX_EPOCHS,
        "rollup_batch_size": DEFAULT_ROLLUP_BATCH_SIZE,
        "min_saved_tokens": DEFAULT_MIN_SAVED_TOKENS,
    }
    try:
        from openprogram.state import settings as state_settings

        getter = getattr(state_settings, "clm_compaction_settings", None)
        if callable(getter):
            cfg = getter()
            return {
                "compaction_mode": str(getattr(cfg, "compaction_mode", "clm_epoch") or "clm_epoch"),
                "max_working_state_tokens": int(
                    getattr(cfg, "clm_max_working_state_tokens", defaults["max_working_state_tokens"])
                ),
                "max_pinned_tokens": int(
                    getattr(cfg, "clm_max_pinned_tokens", defaults["max_pinned_tokens"])
                ),
                "max_index_epochs": int(
                    getattr(cfg, "clm_max_index_epochs", defaults["max_index_epochs"])
                ),
                "rollup_batch_size": int(
                    getattr(cfg, "clm_rollup_batch_size", defaults["rollup_batch_size"])
                ),
                "min_saved_tokens": int(
                    getattr(cfg, "clm_min_saved_tokens", defaults["min_saved_tokens"])
                ),
            }
    except Exception:
        _log.debug("clm_compaction_settings unavailable; using epoch defaults", exc_info=True)
    return defaults


def _action_commit_epoch(
    db: Any,
    session_id: str,
    *,
    working_state: str,
    text: str,
    pins: list[Any] | None,
    spans: list[Any] | None,
    keep_recent_turns: int,
    branch_id: str | None = None,
    head_id: str | None = None,
    caller_authority: Mapping[str, Any] | None = None,
    memory_readable: bool | None = None,
) -> str:
    import time as _time

    from openprogram.runtime.context.compaction.epoch import (
        EpochPayload,
        PinRequest,
        assemble_epoch_payload,
        find_previous_epoch,
        render_candidate_epoch_messages,
        validate_epoch_commit,
    )
    from openprogram.runtime.context.compaction.persistence import covered_chain_ids, default_persister
    from openprogram.runtime.context.compaction.restore import restored
    from openprogram.runtime.context.compaction.staging import (
        PendingEpochCommit,
        clear_stage,
        get_stage,
        record_pending_epoch_commit,
        resolve_branch_and_anchor,
    )
    from openprogram.runtime.context.compaction.view import load_compaction_view
    from openprogram.runtime.context.token_accounting.session_stats import session_model_window
    from openprogram.runtime.context.token_accounting.tokens import estimate_history_tokens
    from openprogram.state.store.session.reading.summaries import active_summary_for_chain
    from openprogram.state.store.session.reading.visibility import render_spine

    clm_cfg = _resolve_clm_settings()
    if clm_cfg["compaction_mode"] == "classic":
        return (
            "[context_manage commit_epoch rejected (MODE_CLASSIC)] "
            "CLM epoch self-commit is disabled while context.compaction_mode='classic'."
        )

    resolved_branch, resolved_head, prev_anchor, pre_graph = resolve_branch_and_anchor(
        db, session_id, branch_id=branch_id, head_id=head_id,
    )
    if not resolved_head:
        return "[context_manage commit_epoch rejected (EMPTY_COVERAGE)] Session has no messages to compact."

    active_summary = None
    if pre_graph is not None and resolved_head in pre_graph.nodes:
        active_summary = active_summary_for_chain(pre_graph, render_spine(pre_graph, resolved_head))

    mem_ok = _resolve_memory_readable(
        memory_readable, graph=pre_graph, head_id=resolved_head, active_summary=active_summary,
    )
    authority = _resolve_caller_authority(session_id, caller_authority)

    view = load_compaction_view(
        db,
        session_id,
        resolved_head,
        audience=_compaction_audience_for(mem_ok),
    )
    history = view.history
    cut_idx = _find_commit_cut_index(history, keep_recent_turns)
    if cut_idx <= 0 or cut_idx >= len(history):
        return (
            f"[context_manage commit_epoch rejected (EMPTY_COVERAGE)] "
            f"Not enough history to compact ({len(history)} items; keep_recent_turns={keep_recent_turns})."
        )
    if cut_idx == 1 and (
        history[0].get("compaction") or (history[0].get("function") or "") == "context/summary"
    ):
        return (
            "[context_manage commit_epoch rejected (EMPTY_COVERAGE)] "
            "No new turns beyond the active epoch summary to compact."
        )

    covered_rows = history[:cut_idx]
    covers_ids = covered_chain_ids(covered_rows)
    if not covers_ids:
        return "[context_manage commit_epoch rejected (EMPTY_COVERAGE)] Covered range resolved to zero nodes."

    stage = get_stage(
        session_id,
        branch_id=resolved_branch,
        head_id=view.head_id,
        epoch_anchor=prev_anchor,
        filter_to_chain=True,
        memory_readable=mem_ok,
        graph=view.graph,
        db=db,
    )

    # Combine staged pins with any explicit commit_epoch pin requests.
    combined_pins: list[PinRequest | Mapping[str, Any] | str] = list(stage.to_pin_requests())
    for raw_pin in pins or ():
        combined_pins.append(raw_pin)

    combined_ws = _merge_staged_notes(working_state or text, stage)
    restored_text, restored_files = restored(session_id, view.graph, view.head_id, covers_ids)

    sess = db.get_session(session_id) or {}
    model_id, context_window = session_model_window(sess)
    prev_epoch = find_previous_epoch(view.graph, covers_ids)
    tokens_before = estimate_history_tokens(view.messages)
    covered_tokens = sum(int(row.get("_context_tokens") or 0) for row in covered_rows)

    current_policy = None
    try:
        from openprogram.state.memory.policy import current as current_memory_policy

        current_policy = current_memory_policy()
    except Exception:
        current_policy = None

    max_ws_tokens = clm_cfg["max_working_state_tokens"]
    max_pin_tokens = clm_cfg["max_pinned_tokens"]
    max_idx_epochs = clm_cfg["max_index_epochs"]
    rollup_batch = clm_cfg["rollup_batch_size"]
    min_saved = clm_cfg["min_saved_tokens"]

    payload, rejected_pins = assemble_epoch_payload(
        graph=view.graph,
        head_id=view.head_id,
        covers_ids=covers_ids,
        working_state=combined_ws,
        pin_requests=combined_pins,
        spans=list(spans or ()),
        previous_epoch=prev_epoch,
        restored_state=restored_text,
        restored_files=restored_files,
        compaction_mode="clm_epoch",
        trigger="clm_self",
        model=model_id,
        authored_by="model",
        caller_authority=authority,
        covered_rows=covered_rows,
        tokens_before=tokens_before,
        tokens_after=0,
        memory_readable=mem_ok,
        current_memory_policy=current_policy,
        max_working_state_tokens=max_ws_tokens,
        max_pinned_tokens=max_pin_tokens,
        max_index_epochs=max_idx_epochs,
        rollup_batch_size=rollup_batch,
    )

    first_pred = covered_rows[0].get("predecessor") or None
    candidate_msgs = render_candidate_epoch_messages(
        view.graph,
        view.head_id,
        payload,
        covers_ids,
        predecessor=first_pred,
        audience=view.audience,
        reasoning_for=view.reasoning_for,
    )
    tokens_after = estimate_history_tokens(candidate_msgs)
    tokens_saved = max(0, tokens_before - tokens_after)

    # Stamp measured tokens_after / tokens_saved before final gate check & persistence.
    attrs_with_counts = payload.to_attrs()
    attrs_with_counts["tokens_before"] = tokens_before
    attrs_with_counts["tokens_after"] = tokens_after
    attrs_with_counts["tokens_saved"] = tokens_saved

    measured_payload = EpochPayload.from_node(attrs_with_counts)

    chain_unchanged = view.unchanged(db, session_id)
    gate = validate_epoch_commit(
        measured_payload,
        caller_authority=authority,
        branch_requires_owner=True,
        tokens_before=tokens_before,
        tokens_after=tokens_after,
        covered_tokens=covered_tokens,
        covers_ids=covers_ids,
        trigger="clm_self",
        chain_unchanged=chain_unchanged,
        memory_readable=mem_ok,
        max_working_state_tokens=max_ws_tokens,
        max_pinned_tokens=max_pin_tokens,
        min_saved_tokens=min_saved,
    )
    if not gate.allowed:
        return f"[context_manage commit_epoch rejected ({gate.reason_code})] {gate.message}"

    epoch_id = default_persister.insert_epoch_node(
        session_id,
        payload=measured_payload,
        cut_idx=cut_idx,
        history=history,
        facts={
            "trigger": "clm_self",
            "model": model_id,
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            "tokens_saved": tokens_saved,
            "summarised_count": len(covers_ids),
            "staged_prunes_count": len(stage.prunes),
            "compacted_at": _time.time(),
        },
        context_window=int(context_window or 0),
        restored_state=restored_text,
        restored_files=restored_files,
        memory_readable=mem_ok,
        db=db,
    )
    if not epoch_id:
        return "[context_manage commit_epoch error] Failed to persist epoch node."

    # Clear staged scratchpad atomically now that the epoch committed cleanly.
    clear_stage(
        session_id,
        branch_id=resolved_branch,
        head_id=view.head_id,
        epoch_anchor=prev_anchor,
        db=db,
    )

    # Reset stale occupancy/fork anchors and announce intentional prefix break.
    try:
        from openprogram.runtime.context.token_accounting import measure

        measure.forget(session_id, branch_id=resolved_branch)
    except Exception:
        _log.debug("measure.forget skipped after commit_epoch", exc_info=True)
    try:
        from openprogram.runtime.context.compaction import fork

        fork.forget(session_id, anchor_ids=[row.get("id") for row in history])
    except Exception:
        _log.debug("fork.forget skipped after commit_epoch", exc_info=True)
    try:
        from openprogram.models.usage import prefix_fingerprint

        expect_clm = getattr(prefix_fingerprint, "expect_clm_epoch_commit", None)
        if callable(expect_clm):
            expect_clm(session_id)
        else:
            prefix_fingerprint.expect_break(session_id, "clm_epoch_commit")
    except Exception:
        _log.debug("expect_break skipped after commit_epoch", exc_info=True)
    try:
        from openprogram.state.memory.writing import note_compacted

        note_compacted(session_id)
    except Exception:
        _log.debug("note_compacted skipped after commit_epoch", exc_info=True)

    record_pending_epoch_commit(
        PendingEpochCommit(
            session_id=session_id,
            epoch_id=epoch_id,
            branch_id=resolved_branch,
            head_id=view.head_id,
            covers_ids=tuple(covers_ids),
            epoch_seq=measured_payload.epoch_seq,
            tokens_before=tokens_before,
            tokens_after=tokens_after,
            tokens_saved=tokens_saved,
            committed_at=_time.time(),
        )
    )

    pct_saved = round((tokens_saved / tokens_before) * 100.0) if tokens_before > 0 else 0
    receipt = (
        f"[context_manage] committed ep{measured_payload.epoch_seq} ({epoch_id}): "
        f"covered {len(covers_ids)} node(s) "
        f"({tokens_before:,} -> {tokens_after:,} tokens, -{pct_saved}%); "
        f"{len(measured_payload.pinned_items)} verbatim pin(s) kept; "
        'archived turns remain retrievable via context_manage(action="search"|"expand").'
    )
    if rejected_pins:
        rej = ", ".join(f"{r.get('node_id') or '?'}:{r.get('reason')}" for r in rejected_pins[:6])
        receipt += f"\nNote: {len(rejected_pins)} pin(s) skipped ({rej})."
    return receipt


def _action_search(
    db: Any,
    session_id: str,
    *,
    query: str,
    epoch_id: str,
    max_chars: int,
    head_id: str | None = None,
    memory_readable: bool | None = None,
) -> str:
    from openprogram.runtime.context.compaction.staging import search_archive

    res = search_archive(
        session_id,
        query,
        head_id=head_id,
        epoch_id=epoch_id.strip() or None,
        max_chars=max_chars,
        memory_readable=memory_readable,
        db=db,
    )
    if res.error:
        return f"[context_manage search error] {res.error}"
    if not res.hits:
        scope = f" in {epoch_id}" if epoch_id.strip() else ""
        return f"[context_manage search] No matches for {res.query!r}{scope}."
    lines = [
        f"Archive search for {res.query!r}: showing {len(res.hits)} of {res.total_hits} match(es)"
        + (" (truncated)" if res.truncated else "")
        + ":"
    ]
    for hit in res.hits:
        role_tag = f"tool:{hit.tool_name}" if hit.role == "tool" and hit.tool_name else hit.role
        ep_tag = f" epoch={hit.epoch_id}" if hit.epoch_id else " active"
        spill_tag = " [spilled]" if hit.spilled else ""
        lines.append(
            f"- [T{hit.turn_index} node={hit.node_id} {role_tag}{ep_tag}{spill_tag}] "
            f"{hit.snippet}"
        )
    lines.append('Zoom in with context_manage(action="expand", target="<node_id or epoch_id>").')
    return "\n".join(lines)


def _action_expand(
    db: Any,
    session_id: str,
    *,
    target: str,
    line_range: list[int] | None,
    offset: int,
    max_chars: int,
    head_id: str | None = None,
    memory_readable: bool | None = None,
) -> str:
    from openprogram.runtime.context.compaction.staging import expand_archive

    raw_target = (target or "").strip()
    eff_offset = int(offset or 0)
    if "#offset=" in raw_target:
        base_target, _, off_str = raw_target.partition("#offset=")
        try:
            eff_offset = max(0, int(off_str.strip()))
            raw_target = base_target.strip()
        except ValueError:
            pass

    res = expand_archive(
        session_id,
        target=raw_target,
        head_id=head_id,
        line_range=line_range,
        offset=eff_offset,
        max_chars=max_chars,
        memory_readable=memory_readable,
        db=db,
    )
    if res.error:
        return f"[context_manage expand error] {res.error}"
    if not res.items:
        return f"[context_manage expand] No content returned for {res.target!r}."

    ep_info = f" leaves={','.join(res.resolved_epoch_ids)}" if res.resolved_epoch_ids else ""
    lines = [
        f"Archive expand ({res.target_kind} target={res.target}{ep_info}; "
        f"items {res.offset + 1}-{res.offset + len(res.items)} of {res.total_items}):"
    ]
    for item in res.items:
        role_tag = f"tool:{item.tool_name}" if item.role == "tool" and item.tool_name else item.role
        spill_tag = " spilled" if item.spilled else ""
        lines.append(
            f"--- [T{item.turn_index} node={item.node_id} {role_tag} "
            f"speaker={item.speaker_kind} authority={item.authority_tier}{spill_tag}] ---"
        )
        lines.append(item.content)
    if res.truncated and res.next_offset is not None:
        lines.append(
            f'[truncated: pass target="{res.target}#offset={res.next_offset}" to read more]'
        )
    return "\n".join(lines)


def _context_manage_impl(
    action: str,
    target: str = "",
    text: str = "",
    section: str = "",
    line_range: list[int] | None = None,
    working_state: str = "",
    pins: list[dict[str, Any]] | None = None,
    spans: list[dict[str, Any]] | None = None,
    keep_recent_turns: int = 2,
    offset: int = 0,
    max_chars: int = 12000,
    *,
    session_id: str | None = None,
    branch_id: str | None = None,
    head_id: str | None = None,
    caller_authority: Mapping[str, Any] | None = None,
    memory_readable: bool | None = None,
    db: Any = None,
) -> str:
    act = str(action or "").strip().lower()
    if act not in _VALID_ACTIONS:
        return (
            f"[context_manage error] unknown action {action!r} — use one of: "
            "status, pin, unpin, note, stage_prune, commit_epoch, search, expand."
        )
    sid, store, err = _resolve_session_and_db(session_id, db)
    if err or not sid or store is None:
        return err or "[context_manage error] session unavailable."

    if act in ("status", "inspect"):
        return _action_status(
            store, sid, branch_id=branch_id, head_id=head_id, memory_readable=memory_readable,
        )

    if act == "search":
        query = (text or "").strip() or (target or "").strip()
        epoch_filter = (target or "").strip() if (text or "").strip() else ""
        return _action_search(
            store,
            sid,
            query=query,
            epoch_id=epoch_filter,
            max_chars=max_chars,
            head_id=head_id,
            memory_readable=memory_readable,
        )

    if act == "expand":
        return _action_expand(
            store,
            sid,
            target=target,
            line_range=line_range,
            offset=offset,
            max_chars=max_chars,
            head_id=head_id,
            memory_readable=memory_readable,
        )

    if act == "commit_epoch":
        return _action_commit_epoch(
            store,
            sid,
            working_state=working_state,
            text=text,
            pins=pins,
            spans=spans,
            keep_recent_turns=keep_recent_turns,
            branch_id=branch_id,
            head_id=head_id,
            caller_authority=caller_authority,
            memory_readable=memory_readable,
        )

    # Staged mid-epoch scratchpad mutations (zero cache break).
    from openprogram.runtime.context.compaction.staging import (
        StageError,
        stage_note,
        stage_pin,
        stage_prune,
        unstage_pin,
    )

    try:
        if act == "pin":
            manifest = stage_pin(
                sid,
                target,
                label=(section or text or "").strip(),
                line_range=line_range,
                branch_id=branch_id,
                head_id=head_id,
                memory_readable=memory_readable,
                db=store,
            )
            return (
                f"[context_manage] staged pin {target.strip()} "
                f"(staged: {len(manifest.pins)} pin(s), {len(manifest.notes)} note(s), "
                f"{len(manifest.prunes)} prune(s)). Takes effect on next commit_epoch or auto-compact."
            )
        if act == "unpin":
            manifest, removed = unstage_pin(
                sid,
                target,
                line_range=line_range,
                branch_id=branch_id,
                head_id=head_id,
                db=store,
            )
            return (
                f"[context_manage] unstaged {removed} pin(s) for {target.strip()} "
                f"({len(manifest.pins)} pin(s) remain staged)."
            )
        if act == "note":
            manifest = stage_note(
                sid,
                text or working_state,
                section=section or "general",
                branch_id=branch_id,
                head_id=head_id,
                memory_readable=memory_readable,
                db=store,
            )
            return (
                f"[context_manage] staged note in {section.strip() or 'general'} "
                f"(staged: {len(manifest.pins)} pin(s), {len(manifest.notes)} note(s), "
                f"{len(manifest.prunes)} prune(s))."
            )
        if act == "stage_prune":
            manifest = stage_prune(
                sid,
                target,
                reason=text,
                branch_id=branch_id,
                head_id=head_id,
                db=store,
            )
            return (
                f"[context_manage] staged prune for {target.strip()} "
                f"(staged: {len(manifest.pins)} pin(s), {len(manifest.notes)} note(s), "
                f"{len(manifest.prunes)} prune(s))."
            )
    except StageError as exc:
        return f"[context_manage {act} error] {exc}"

    return f"[context_manage error] unhandled action {act!r}."


__all__ = ["context_manage"]
