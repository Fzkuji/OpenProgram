"""Native provider-layer Contextual Bandit + Draft-Verify Cascade streaming adapter."""
from __future__ import annotations

from collections import OrderedDict
import logging
import threading
import time
from typing import Any, AsyncGenerator, AsyncIterator, Callable, Mapping, Sequence

from openprogram.models.providers.catalog.models import find_model_ref, get_model, split_model_ref
from openprogram.models.providers.streaming.bandit_router import (
    BanditModelRouter,
    BanditRouteDecision,
    get_bandit_model_router,
    is_auto_routing_alias,
    make_policy_override,
)
from openprogram.models.providers.streaming.cascade_executor import verify_draft_response
from openprogram.models.providers.streaming.routing import get_adaptive_model_router
from openprogram.models.providers.streams.progress import StreamProgress
from openprogram.models.providers.streams.stream_retry import check_dispatch
from openprogram.models.providers.types import (
    AssistantMessage,
    AssistantMessageEvent,
    Context,
    Model,
    SimpleStreamOptions,
    TextContent,
)
from openprogram.state.bandit_routing import CascadeTierArm

_log = logging.getLogger(__name__)
_MAX_SESSION_DECISIONS = 512
_MAX_DRAFT_BUFFER_CHARS = 512 * 1024
_MAX_DRAFT_BUFFER_EVENTS = 2048

_SESSION_DECISIONS_LOCK = threading.Lock()
_SESSION_DECISIONS: OrderedDict[str, dict[str, Any]] = OrderedDict()


def should_use_bandit_routing(model: Model, options: SimpleStreamOptions | None) -> bool:
    """Return True when native bandit/cascade routing should intercept ``stream_simple``."""
    model_id = str(getattr(model, "id", "") or "").strip()
    if is_auto_routing_alias(model_id):
        return True
    if options is None:
        return False
    if bool(getattr(options, "bandit_cascade", False)):
        return True
    if getattr(options, "routing_policy", None):
        return True
    return False


def _message_text(msg: Any) -> str:
    content = getattr(msg, "content", None)
    if content is None and isinstance(msg, Mapping):
        content = msg.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping):
                txt = item.get("text")
            else:
                txt = getattr(item, "text", None)
            if isinstance(txt, str) and txt:
                parts.append(txt)
        return "\n".join(parts)
    return ""


def extract_context_for_bandit(context: Context) -> tuple[str, list[dict[str, Any]], int]:
    """Extract latest prompt text, normalized message dicts, and tool count from ``Context``."""
    msgs: list[dict[str, Any]] = []
    latest_user = ""
    for msg in list(getattr(context, "messages", None) or ()):
        role = str(getattr(msg, "role", None) or (msg.get("role") if isinstance(msg, Mapping) else "") or "user")
        text = _message_text(msg)
        msgs.append({"role": role, "content": text})
        if role == "user" and text.strip():
            latest_user = text
    if not latest_user and getattr(context, "system_prompt", None):
        latest_user = str(context.system_prompt or "")
    tools_count = len(list(getattr(context, "tools", None) or ()))
    return latest_user, msgs, tools_count


def resolve_arm_to_model(arm: CascadeTierArm, fallback_model: Model) -> Model:
    """Resolve a ``CascadeTierArm`` onto a runnable catalog or adapted ``Model``."""
    hint_provider = arm.provider or getattr(fallback_model, "provider", None) or "openai"
    found = find_model_ref(arm.model, hint_provider)
    if found is not None:
        return found
    prov, mid = split_model_ref(arm.model, hint_provider)
    if prov and mid:
        direct = get_model(prov, mid)
        if direct is not None:
            return direct
    target_provider = str(prov or hint_provider or fallback_model.provider)
    target_id = str(mid or arm.model or fallback_model.id)
    return fallback_model.model_copy(update={"id": target_id, "provider": target_provider})


def record_session_bandit_decision(
    session_id: str | None,
    *,
    decision_id: str,
    workspace_id: str,
    final_model: str,
    recorded: bool = True,
) -> None:
    """Track latest active bandit decision per session for post-turn tool/verifier reward."""
    sid = str(session_id or "").strip()
    if not sid or not decision_id:
        return
    with _SESSION_DECISIONS_LOCK:
        _SESSION_DECISIONS.pop(sid, None)
        _SESSION_DECISIONS[sid] = {
            "decision_id": decision_id,
            "workspace_id": workspace_id,
            "final_model": final_model,
            "recorded": bool(recorded),
            "ts": time.monotonic(),
        }
        while len(_SESSION_DECISIONS) > _MAX_SESSION_DECISIONS:
            _SESSION_DECISIONS.popitem(last=False)


def pop_session_bandit_decision(session_id: str | None) -> dict[str, Any] | None:
    """Consume and return the latest bandit decision recorded for ``session_id``."""
    sid = str(session_id or "").strip()
    if not sid:
        return None
    with _SESSION_DECISIONS_LOCK:
        return _SESSION_DECISIONS.pop(sid, None)


def peek_session_bandit_decision(session_id: str | None) -> dict[str, Any] | None:
    """Inspect without consuming the latest bandit decision recorded for ``session_id``."""
    sid = str(session_id or "").strip()
    if not sid:
        return None
    with _SESSION_DECISIONS_LOCK:
        entry = _SESSION_DECISIONS.get(sid)
        return dict(entry) if entry is not None else None


def _arm_matches_pin(arm: CascadeTierArm, pinned: tuple[str, str], fallback_provider: str) -> bool:
    pin_prov, pin_mid = pinned
    prov, mid = split_model_ref(arm.model, arm.provider or fallback_provider)
    return (mid == pin_mid or arm.model == pin_mid) and (not pin_prov or prov == pin_prov)


def _apply_prefix_affinity(
    decision: BanditRouteDecision,
    *,
    session_id: str | None,
    fallback_provider: str,
) -> BanditRouteDecision:
    """Keep prefix-cache affinity when a warm pinned arm is competitive within 10% score."""
    if not session_id:
        return decision
    adaptive = get_adaptive_model_router()
    pinned = adaptive.get_pinned_route(session_id)
    if pinned is None:
        return decision
    if _arm_matches_pin(decision.selected_arm, pinned, fallback_provider):
        return decision
    score_by_id = {c["arm_id"]: float(c.get("score") or 0.0) for c in decision.scored_candidates}
    threshold = abs(decision.score) * 0.10 + 0.05
    for idx, arm in enumerate(decision.escalation_chain):
        if not _arm_matches_pin(arm, pinned, fallback_provider):
            continue
        if arm.max_complexity + 0.05 < decision.complexity.score:
            continue
        cand_score = score_by_id.get(arm.arm_id, decision.score)
        if decision.score - cand_score <= threshold:
            new_chain = (
                decision.selected_arm,
                *decision.escalation_chain[:idx],
                *decision.escalation_chain[idx + 1:],
            )
            return BanditRouteDecision(
                decision_id=decision.decision_id,
                workspace_id=decision.workspace_id,
                endpoint=decision.endpoint,
                requested_model=decision.requested_model,
                selected_arm=arm,
                escalation_chain=new_chain,
                complexity=decision.complexity,
                algorithm=decision.algorithm,
                score=cand_score,
                frontier_baseline_model=decision.frontier_baseline_model,
                frontier_baseline_cost_per_1k=decision.frontier_baseline_cost_per_1k,
                confidence_threshold=decision.confidence_threshold,
                max_cascades=decision.max_cascades,
                est_tokens=decision.est_tokens,
                dry_run=decision.dry_run,
                scored_candidates=decision.scored_candidates,
            )
    return decision


def select_native_bandit_decision(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None,
    *,
    router: BanditModelRouter | None = None,
    available_models: Sequence[str] | None = None,
    dry_run: bool = False,
) -> BanditRouteDecision | None:
    """Resolve contextual bandit arm + escalation chain for a native ``stream_simple`` request."""
    rt = router or get_bandit_model_router()
    opts = options or SimpleStreamOptions()
    meta = opts.metadata if isinstance(getattr(opts, "metadata", None), Mapping) else {}
    workspace_id = str(getattr(opts, "workspace_id", None) or meta.get("workspace_id") or "default").strip() or "default"
    org_id = str(meta["org_id"]).strip() if isinstance(meta.get("org_id"), str) and meta["org_id"].strip() else None

    policy_spec = getattr(opts, "routing_policy", None)
    policy_override = None
    requested_model = str(getattr(model, "id", "") or "auto").strip() or "auto"
    if isinstance(policy_spec, Mapping):
        policy_override = make_policy_override(workspace_id, policy_spec)
    elif isinstance(policy_spec, str) and policy_spec.strip():
        requested_model = policy_spec.strip()
    elif not is_auto_routing_alias(requested_model):
        requested_model = "auto"

    latest_user, _msgs, tools_count = extract_context_for_bandit(context)
    decision = rt.select_route(
        workspace_id=workspace_id,
        org_id=org_id,
        prompt_text=latest_user,
        requested_model=requested_model,
        endpoint="native.agent_loop",
        tools_count=tools_count,
        has_structured_output=getattr(opts, "response_format", None) is not None,
        conversation_turns=max(1, len(list(getattr(context, "messages", None) or ()))),
        available_models=available_models,
        policy_override=policy_override,
        dry_run=dry_run,
    )
    if decision is None:
        return None
    return _apply_prefix_affinity(
        decision,
        session_id=getattr(opts, "session_id", None),
        fallback_provider=str(getattr(model, "provider", "") or "openai"),
    )


def _extract_event_text(event: Any) -> str:
    final_msg = getattr(event, "message", None)
    if isinstance(final_msg, AssistantMessage):
        parts = [b.text for b in (final_msg.content or ()) if isinstance(b, TextContent)]
        return "\n".join(parts)
    if getattr(event, "type", None) == "error":
        err_msg = getattr(event, "error", None)
        return str(getattr(err_msg, "error_message", "") or "")
    return ""


def _extract_cost_usd(final_msg: AssistantMessage | None, arm: CascadeTierArm, est_tokens: int) -> float:
    if final_msg is not None:
        usage = getattr(final_msg, "usage", None)
        cost_obj = getattr(usage, "cost", None) if usage is not None else None
        total = getattr(cost_obj, "total", 0.0) if cost_obj is not None else 0.0
        if isinstance(total, (int, float)) and total > 0.0:
            return float(total)
    return max(0.0, (max(1, est_tokens) / 1000.0) * max(0.0, arm.unit_cost_per_1k))


async def bandit_stream_simple(
    model: Model,
    context: Context,
    options: SimpleStreamOptions | None,
    *,
    deliver_fn: Callable[[Model, Context, SimpleStreamOptions | None], AsyncIterator[AssistantMessageEvent]],
    router: BanditModelRouter | None = None,
) -> AsyncGenerator[AssistantMessageEvent, None]:
    """Execute draft-then-verify cascade over ``deliver_fn`` with bandit & prefix-cache logging."""
    rt = router or get_bandit_model_router()
    opts = options or SimpleStreamOptions()
    check_dispatch(opts.signal)
    decision = select_native_bandit_decision(model, context, opts, router=rt)
    if decision is None:
        async for ev in deliver_fn(model, context, options):
            yield ev
        return

    arms_to_try: list[CascadeTierArm] = [
        decision.selected_arm,
        *decision.escalation_chain[: max(0, decision.max_cascades - 1)],
    ]
    t_start = time.monotonic()
    total_cost = 0.0
    escalated = False
    escalation_reason = ""
    draft_conf: float | None = None
    final_arm = decision.selected_arm
    final_msg: AssistantMessage | None = None
    final_ok = False
    final_q = 0.0
    recorded_outcome = False

    try:
        for idx, arm in enumerate(arms_to_try):
            check_dispatch(opts.signal)
            final_arm = arm
            cand_model = resolve_arm_to_model(arm, model)
            is_last = idx == len(arms_to_try) - 1

            if is_last:
                text_chunks: list[str] = []
                seen_tool_calls: list[Any] = []
                last_stream = deliver_fn(cand_model, context, opts)
                last_exhausted = False
                try:
                    async for ev in last_stream:
                        ev_type = ev.get("type") if isinstance(ev, Mapping) else getattr(ev, "type", None)
                        if ev_type == "retry" and (
                            ev.get("restart") if isinstance(ev, Mapping) else getattr(ev, "restart", False)
                        ):
                            text_chunks.clear()
                            seen_tool_calls.clear()
                        elif ev_type == "text_delta":
                            delta = ev.get("delta", "") if isinstance(ev, Mapping) else getattr(ev, "delta", "")
                            if isinstance(delta, str):
                                text_chunks.append(delta)
                        elif ev_type == "toolcall_end":
                            tc = ev.get("tool_call") if isinstance(ev, Mapping) else getattr(ev, "tool_call", None)
                            if tc is not None:
                                seen_tool_calls.append(tc)
                        elif ev_type == "done":
                            final_msg = ev.get("message") if isinstance(ev, Mapping) else getattr(ev, "message", None)
                            final_ok = True
                        elif ev_type == "error":
                            final_msg = ev.get("error") if isinstance(ev, Mapping) else getattr(ev, "error", None)
                            final_ok = False
                        yield ev
                    last_exhausted = True
                finally:
                    if not last_exhausted:
                        from openprogram.models.providers.streams.event_stream import close_stream

                        await close_stream(last_stream)
                total_cost += _extract_cost_usd(final_msg, arm, decision.est_tokens)
                out_text = _extract_event_text(type("_W", (), {"message": final_msg})()) if final_msg else "".join(text_chunks)
                last_stop = (
                    final_msg.get("stop_reason")
                    if isinstance(final_msg, Mapping)
                    else getattr(final_msg, "stop_reason", None)
                )
                ver = verify_draft_response(
                    out_text,
                    complexity=decision.complexity,
                    ok=final_ok,
                    expect_json=getattr(opts, "response_format", None) is not None,
                    threshold=decision.confidence_threshold,
                    tool_calls=seen_tool_calls,
                    stop_reason=last_stop,
                    payload=final_msg,
                )
                if idx == 0:
                    draft_conf = ver.confidence
                final_q = ver.confidence if final_ok else 0.0
                break

            # Draft arm with escalation backup: buffer bounded response to verify before emitting
            buffered: list[AssistantMessageEvent] = []
            text_chunks = []
            seen_tool_calls = []
            char_total = 0
            draft_msg: AssistantMessage | None = None
            draft_ok = False
            draft_exc: BaseException | None = None
            draft_stream = deliver_fn(cand_model, context, opts)
            draft_exhausted = False
            progress = StreamProgress()
            try:
                async for ev in draft_stream:
                    ev_type = progress.observe(ev)
                    if progress.irreversible:
                        # The draft is now the selected reply. Flush its prefix
                        # once, then stream directly, without a buffer limit or
                        # verifier-triggered second provider request.
                        for previous in buffered:
                            yield previous
                        buffered.clear()
                    elif ev_type == "retry" and (
                        ev.get("restart") if isinstance(ev, Mapping) else getattr(ev, "restart", False)
                    ):
                        buffered = [
                            b for b in buffered
                            if (b.get("type") if isinstance(b, Mapping) else getattr(b, "type", None)) == "start"
                        ][:1]
                        text_chunks.clear()
                        seen_tool_calls.clear()
                        char_total = 0
                    if not progress.irreversible:
                        if len(buffered) >= _MAX_DRAFT_BUFFER_EVENTS:
                            draft_ok = False
                            escalation_reason = "draft_buffer_event_limit"
                            break
                        buffered.append(ev)
                    if ev_type == "text_delta":
                        delta = ev.get("delta", "") if isinstance(ev, Mapping) else getattr(ev, "delta", "")
                        if isinstance(delta, str) and char_total < _MAX_DRAFT_BUFFER_CHARS:
                            take = delta[: _MAX_DRAFT_BUFFER_CHARS - char_total]
                            text_chunks.append(take)
                            char_total += len(take)
                    elif ev_type == "toolcall_end":
                        tc = ev.get("tool_call") if isinstance(ev, Mapping) else getattr(ev, "tool_call", None)
                        if tc is not None:
                            seen_tool_calls.append(tc)
                    elif ev_type == "done":
                        draft_msg = ev.get("message") if isinstance(ev, Mapping) else getattr(ev, "message", None)
                        draft_ok = True
                    elif ev_type == "error":
                        draft_msg = ev.get("error") if isinstance(ev, Mapping) else getattr(ev, "error", None)
                        draft_ok = False
                    if progress.irreversible:
                        if ev_type in ("done", "error"):
                            final_msg, final_ok = draft_msg, draft_ok
                        yield ev
                else:
                    draft_exhausted = True
            except Exception as exc:
                if progress.irreversible or getattr(exc, "replay_blocked", False):
                    raise progress.failure(exc)
                draft_exc = exc
                draft_ok = False
            finally:
                if not draft_exhausted:
                    from openprogram.models.providers.streams.event_stream import close_stream

                    await close_stream(draft_stream)

            total_cost += _extract_cost_usd(draft_msg, arm, decision.est_tokens)
            draft_text = "".join(text_chunks)
            if not draft_text and draft_msg is not None:
                draft_text = _message_text(draft_msg)

            draft_stop = (
                draft_msg.get("stop_reason")
                if isinstance(draft_msg, Mapping)
                else getattr(draft_msg, "stop_reason", None)
            )
            ver = verify_draft_response(
                draft_text,
                complexity=decision.complexity,
                ok=draft_ok and draft_exc is None,
                expect_json=getattr(opts, "response_format", None) is not None,
                threshold=decision.confidence_threshold,
                tool_calls=seen_tool_calls,
                stop_reason=draft_stop,
                payload=draft_msg,
            )
            if idx == 0:
                draft_conf = ver.confidence

            if progress.irreversible:
                final_q = ver.confidence if final_ok else 0.0
                break

            if ver.passed and draft_ok and draft_exc is None:
                final_msg = draft_msg
                final_ok = True
                final_q = ver.confidence
                for ev in buffered:
                    yield ev
                break

            escalated = True
            escalation_reason = ver.reason if draft_exc is None else f"draft_error:{type(draft_exc).__name__}"
    finally:
        if not recorded_outcome:
            recorded_outcome = True
            total_lat_ms = max(0.0, (time.monotonic() - t_start) * 1000.0)
            try:
                rt.record_outcome(
                    decision,
                    final_arm=final_arm,
                    escalated=escalated,
                    escalation_reason=escalation_reason,
                    draft_confidence=draft_conf,
                    actual_cost_usd=total_cost,
                    latency_ms=total_lat_ms,
                    quality_score=final_q,
                )
            except Exception:
                _log.debug("native bandit record_outcome failed", exc_info=True)
            session_id = getattr(opts, "session_id", None)
            if session_id:
                try:
                    adaptive = get_adaptive_model_router()
                    prov, mid = split_model_ref(final_arm.model, final_arm.provider or model.provider)
                    eff_prov = str(prov or model.provider)
                    eff_mid = str(mid or final_arm.model)
                    adaptive.record_outcome(
                        eff_prov,
                        eff_mid,
                        latency_ms=total_lat_ms,
                        ok=final_ok,
                        cost_per_1k=final_arm.unit_cost_per_1k,
                    )
                    if final_ok:
                        adaptive.record_prefix_affinity(session_id, eff_prov, eff_mid)
                except Exception:
                    _log.debug("adaptive prefix pin update skipped", exc_info=True)
            record_session_bandit_decision(
                session_id,
                decision_id=decision.decision_id,
                workspace_id=decision.workspace_id,
                final_model=final_arm.model,
                recorded=True,
            )


__all__ = [
    "bandit_stream_simple",
    "extract_context_for_bandit",
    "peek_session_bandit_decision",
    "pop_session_bandit_decision",
    "record_session_bandit_decision",
    "resolve_arm_to_model",
    "select_native_bandit_decision",
    "should_use_bandit_routing",
]
