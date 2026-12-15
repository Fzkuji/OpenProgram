"""Native agent-loop Bandit Cascade routing, turn reward feedback & playbook prefetch hooks."""
from __future__ import annotations

import logging
import time
from typing import Any, Mapping, Sequence

from openprogram.models.providers.streaming.bandit_router import (
    BanditModelRouter,
    BanditRouteDecision,
    DuplicateFeedbackError,
    get_bandit_model_router,
)
from openprogram.models.providers.streaming.native_bandit import (
    pop_session_bandit_decision,
    resolve_arm_to_model,
    select_native_bandit_decision,
    should_use_bandit_routing,
)
from openprogram.models.providers.types import Context, Model, SimpleStreamOptions
from openprogram.state.playbook_store import (
    get_playbook_store,
    has_initialized_playbook_store,
    render_skill_markdown,
)

_log = logging.getLogger(__name__)


def _workspace_from_config(config: Any) -> str:
    ws = getattr(config, "workspace_id", None)
    if isinstance(ws, str) and ws.strip():
        return ws.strip()
    meta = getattr(config, "metadata", None)
    if isinstance(meta, Mapping):
        mws = meta.get("workspace_id")
        if isinstance(mws, str) and mws.strip():
            return mws.strip()
    return "default"


def prefetch_promoted_playbooks(
    latest_user_text: str,
    *,
    workspace_id: str = "default",
    limit: int = 2,
) -> str:
    """Return XML-wrapped distilled playbooks matching ``latest_user_text`` for user-prefix injection."""
    from openprogram.state.standalone import is_standalone_run
    query = str(latest_user_text or "").strip()
    # Promoted playbooks are learned from the owner's conversations.
    if not query or is_standalone_run() or not has_initialized_playbook_store():
        return ""
    try:
        hits = get_playbook_store().search_playbooks(
            query,
            workspace_id=workspace_id,
            status="promoted",
            limit=limit,
            min_score=0.20,
        )
    except Exception:
        _log.debug("playbook prefetch lookup failed", exc_info=True)
        return ""
    if not hits:
        return ""
    import re as _re

    def _safe_xml_body(text: str) -> str:
        return _re.sub(r"</?(?:distilled_playbooks|playbook)\b[^>]*>", "", str(text or ""), flags=_re.IGNORECASE)

    blocks = ["<distilled_playbooks>"]
    for pb in hits:
        body = _safe_xml_body(render_skill_markdown(pb))
        safe_slug = _re.sub(r'[^A-Za-z0-9_.:/-]', "-", str(pb.get("slug") or ""))
        blocks.append(
            f'<playbook slug="{safe_slug}" version="{int(pb.get("version") or 1)}" match_score="{pb["match_score"]}">\n'
            f"{body[:2048]}\n"
            "</playbook>"
        )
    blocks.append("</distilled_playbooks>")
    return "\n".join(blocks)


def resolve_loop_bandit_route(
    context: Any,
    config: Any,
    llm_context: Context,
    stream_opts: SimpleStreamOptions | None,
    *,
    router: BanditModelRouter | None = None,
) -> tuple[Model, BanditRouteDecision | None, list[Model]]:
    """Resolve bandit primary & escalation models for a loop turn when auto/cascade routing is active."""
    if not should_use_bandit_routing(config.model, stream_opts):
        return config.model, None, []
    opts = stream_opts or SimpleStreamOptions()
    if not getattr(opts, "workspace_id", None):
        opts = opts.model_copy(update={"workspace_id": _workspace_from_config(config)})
    decision = select_native_bandit_decision(
        config.model,
        llm_context,
        opts,
        router=router,
    )
    if decision is None:
        return config.model, None, []
    primary = resolve_arm_to_model(decision.selected_arm, config.model)
    esc_models = [resolve_arm_to_model(arm, config.model) for arm in decision.escalation_chain]
    context._active_bandit_decision = {
        "decision": decision,
        "decision_id": decision.decision_id,
        "workspace_id": decision.workspace_id,
        "selected_arm": decision.selected_arm,
        "final_arm": decision.selected_arm,
        "recorded": False,
        "started_at": time.monotonic(),
    }
    return primary, decision, esc_models


def _tool_result_text(item: Any) -> str:
    content = getattr(item, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(getattr(c, "text", "") or "") for c in content)
    return ""


def compute_turn_reward(
    *,
    final_message: Any | None,
    tool_results: Sequence[Any] = (),
    verifier_passed: bool | None = None,
    user_rewound: bool = False,
) -> float:
    """Compute bounded ``[0.0, 1.0]`` bandit reward from turn completion, tools & verifiers."""
    stop_reason = str(getattr(final_message, "stop_reason", "") or "stop")
    ok_stop = final_message is not None and stop_reason not in ("error", "aborted")
    score = 0.90 if ok_stop else 0.10

    eff_verifier = verifier_passed
    if tool_results:
        ok_count = 0
        for tr in tool_results:
            is_err = bool(getattr(tr, "is_error", False))
            txt = _tool_result_text(tr)
            if "<mechanical-verification" in txt and "[error]" in txt:
                eff_verifier = False
            if not is_err:
                ok_count += 1
        ratio = ok_count / float(len(tool_results))
        score *= 0.5 + 0.5 * ratio

    if eff_verifier is False:
        score = min(score, 0.25)
    elif eff_verifier is True:
        score = min(1.0, score + 0.10)

    if user_rewound:
        score = min(score, 0.15)
    return round(max(0.0, min(1.0, score)), 4)


def finalize_turn_bandit_feedback(
    context: Any,
    *,
    final_message: Any | None,
    tool_results: Sequence[Any] = (),
    verifier_passed: bool | None = None,
    user_rewound: bool = False,
    latency_ms: float | None = None,
    router: BanditModelRouter | None = None,
) -> Any | None:
    """Back-propagate post-turn execution & verifier outcome into ``BanditRoutingStore``."""
    active = getattr(context, "_active_bandit_decision", None)
    if active is not None:
        context._active_bandit_decision = None
    session_id = getattr(getattr(final_message, "usage", None), "session_id", None) or getattr(
        context, "session_id", None
    )
    if active is None and session_id:
        active = pop_session_bandit_decision(str(session_id))
    if not isinstance(active, dict):
        return None

    rt = router or get_bandit_model_router()
    decision_id = str(active.get("decision_id") or "")
    ws = str(active.get("workspace_id") or "default")
    reward_q = compute_turn_reward(
        final_message=final_message,
        tool_results=tool_results,
        verifier_passed=verifier_passed,
        user_rewound=user_rewound,
    )
    decision = active.get("decision")
    if isinstance(decision, BanditRouteDecision) and not active.get("recorded"):
        started_at = float(active.get("started_at") or time.monotonic())
        lat = float(latency_ms) if latency_ms is not None else max(0.0, (time.monotonic() - started_at) * 1000.0)
        usage = getattr(final_message, "usage", None) if final_message is not None else None
        cost_obj = getattr(usage, "cost", None) if usage is not None else None
        actual_cost = float(getattr(cost_obj, "total", 0.0) or 0.0)
        final_arm = active.get("final_arm") or decision.selected_arm
        rec = rt.record_outcome(
            decision,
            final_arm=final_arm,
            escalated=bool(active.get("escalated", False)),
            escalation_reason=str(active.get("escalation_reason") or ""),
            actual_cost_usd=actual_cost,
            latency_ms=lat,
            quality_score=reward_q,
        )
        return rec

    if not decision_id:
        return None
    try:
        return rt.submit_feedback(
            decision_id,
            workspace_id=ws,
            quality_score=reward_q,
            accepted=not user_rewound and (reward_q >= 0.5),
            feedback_note="turn_outcome",
        )
    except DuplicateFeedbackError:
        return None


def report_rewind_bandit_penalty(
    session_id: str,
    *,
    decision_id: str | None = None,
    workspace_id: str = "default",
    router: BanditModelRouter | None = None,
) -> Any | None:
    """Apply a negative bandit feedback signal when the user rewinds or discards a turn."""
    rt = router or get_bandit_model_router()
    did = decision_id
    ws = workspace_id
    if not did:
        entry = pop_session_bandit_decision(session_id)
        if not entry:
            return None
        did = str(entry.get("decision_id") or "")
        ws = str(entry.get("workspace_id") or ws)
    if not did:
        return None
    try:
        return rt.submit_feedback(
            did,
            workspace_id=ws,
            quality_score=0.10,
            accepted=False,
            feedback_note="user_rewind",
        )
    except DuplicateFeedbackError:
        return None


__all__ = [
    "compute_turn_reward",
    "finalize_turn_bandit_feedback",
    "prefetch_promoted_playbooks",
    "report_rewind_bandit_penalty",
    "resolve_loop_bandit_route",
]
