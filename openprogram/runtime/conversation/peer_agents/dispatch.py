"""How a message reaches an existing agent: always as a tracked Job.

Every ``send_message`` admits a Job on the target branch and returns its
``execution_id`` (this was ``agent(to=…)``'s path; the untracked message
form is gone, because tracking is what lets a Worker restart recover the
delivery and the reply). The target's final reply comes back to the sender
as a notice turn, which has no timeout, so a reply is never dropped while
the sender is busy: it waits in the sender's ``notices.json`` until the
sender is free (OpenCode pushes a child's result the same way).

A busy target never gets interrupted: the Job is admitted first, its inbox
entry travels on the Job (``Job.deferred_inbox``), and the target runs it
when its current turn ends.
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Literal

_log = logging.getLogger(__name__)


def should_advance_head(
    run_session: str,
    sender_session: str | None,
    tip: str | None,
) -> bool:
    """Whether a message sent to ``run_session`` should advance its conversation head.

    Same-session messages target side/helper branches and must never steal the
    caller's head. Cross-session messages advance the target session's head
    when they start an empty session or continue its current active head.
    """
    if not run_session or run_session == sender_session:
        return False
    if not tip:
        return True
    try:
        from openprogram.runtime.context.session_database import default_db
        from .addressing import _session_meta
        sess = _session_meta(default_db(), run_session) or {}
        head = sess.get("head_id")
        return (not head) or (head == tip)
    except Exception:  # noqa: BLE001
        return False


def resolve_branch_harness_model(
    run_session: str,
    target_tip: str | None,
) -> str | None:
    """Return the outside harness model ref for a helper branch, or None.

    When a helper was spawned via ``agent(agent="codex", ...)`` (or any other
    outside harness), its ``model_override`` lives on the branch's turns/job
    rather than the caller session's branch config. Follow-up ``send_message``
    turns (both same-session and cross-session) inherit that harness model so
    they stay on the helper's harness — unless ``target_tip`` is a recorded
    branch whose ``branch_config`` was explicitly switched to a native provider.
    """
    if not run_session or not target_tip:
        return None
    try:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.harness_link import is_harness_provider
        from openprogram.state.store.session.branch_config import (
            BranchConfigConflict,
            config_for_branch,
        )
        from .addressing import _session_meta
        db = default_db()
        meta = _session_meta(db, run_session) or {}
        refs = meta.get("branch_refs") if isinstance(meta.get("branch_refs"), dict) else {}
        matched_bid = None
        for bid, ref in refs.items():
            if isinstance(ref, dict) and ref.get("status") != "aborted" and ref.get("head_id") == target_tip:
                matched_bid = str(bid)
                break
        if matched_bid is None and meta.get("head_id") == target_tip:
            matched_bid = meta.get("active_branch_id")
        if matched_bid is not None or (meta.get("head_id") == target_tip and not refs):
            try:
                cfg = config_for_branch(meta, matched_bid)
            except (BranchConfigConflict, Exception):
                cfg = meta
            if not cfg.get("harness") and not meta.get("harness"):
                prov = str(cfg.get("provider_override") or meta.get("provider_override") or "").strip()
                if prov and not is_harness_provider(prov):
                    return None
                if isinstance(meta.get("imported_from"), dict) and not prov:
                    return None

        chain = db.get_branch(run_session, target_tip) or []
        for msg in reversed(chain):
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            settings = msg.get("turn_settings")
            values = settings.get("values") if isinstance(settings, dict) else None
            candidate = (values.get("model_override") if isinstance(values, dict) else None) or msg.get("model_override")
            if isinstance(candidate, str) and "/" in candidate:
                provider = candidate.partition("/")[0]
                if is_harness_provider(provider):
                    return candidate
                # A newer user turn on this branch explicitly ran on a native
                # non-harness provider; do not resurrect an older harness turn.
                return None
        from .addressing import _fast_jobs
        msg_ids = {m.get("id") for m in chain if isinstance(m, dict) and m.get("id")}
        for job in sorted(_fast_jobs(run_session)[:200], key=lambda j: j.created_at or 0, reverse=True):
            if not job.model_override or "/" not in job.model_override:
                continue
            provider = job.model_override.partition("/")[0]
            if not is_harness_provider(provider):
                continue
            if job.head_id == target_tip or (job.head_id and job.head_id in msg_ids):
                return job.model_override
    except Exception:  # noqa: BLE001
        _log.debug("harness model lookup failed for %s:%s", run_session, target_tip, exc_info=True)
    return None


@dataclass(frozen=True)
class DeliveryAdmission:
    """The durable identity of a delivery, independent of its human-readable notice."""

    kind: Literal["steering", "queued", "delivered"]
    session_id: str
    target_tip: str
    execution_id: str
    command_id: str | None = None


def deliver(
    *,
    message: str,
    sid: str,
    aid: str,
    parent_agent: str | None,
    chosen_agent: str,
    run_session: str,
    target_tip: str,
    caller_authority: dict,
    messages: int,
    generations: int,
    subject: str = "",
    job_id: str | None = None,
    ancestors: list[str] | None = None,
    steer: bool = False,
    on_admitted: Callable[[DeliveryAdmission], None] | None = None,
) -> str:
    """Admit the delivery Job and start or queue it; the tool's result text.

    ``job_id``: a fixed id, so delivering the same thing twice (a migrated
    hand-off after a crash) admits one Job. ``ancestors``: who waits above
    this message (send_message's cycle check), carried by the Job.
    ``steer``: when True and the target session is busy on a steerable engine,
    inject into its live turn instead of waiting in the inbox."""
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.state.authority import normalize_authority
    from .delivery import (
        external_harness_header,
        external_harness_steer_header,
        sender_header,
        sender_name,
        steer_header,
        target_label,
        target_uses_harness,
    )

    def admitted(kind, execution_id: str, command_id: str | None = None) -> None:
        if on_admitted is not None:
            on_admitted(DeliveryAdmission(kind, run_session, target_tip, execution_id, command_id))

    # Named after the target branch, so the reply notice says who answered.
    label = target_label(run_session, target_tip, sid)
    from_name = sender_name(sid, run_session)
    tip = target_tip or None
    target_addr = f"{run_session}:{target_tip}" if target_tip else run_session
    advance_head = should_advance_head(run_session, sid, tip)
    target_model = resolve_branch_harness_model(run_session, tip) if tip else None
    use_external_header = (
        run_session != sid and target_uses_harness(run_session, tip)
    )
    header = (
        external_harness_header(sid, from_name)
        if use_external_header
        else sender_header(sid, aid, from_name, other_conversation=run_session != sid)
    )
    delivery_message = header + message
    ancestors = list(ancestors or []) or None

    # An empty tip is a conversation with no turn yet: the message starts it.
    busy = inbox.target_busy(run_session, tip, sid)
    if busy:
        steered = _steer_own_helper(
            admitted=admitted,
            message=message, delivery_message=delivery_message, sid=sid, aid=aid,
            parent_agent=parent_agent, chosen_agent=chosen_agent, run_session=run_session,
            target_tip=target_tip, caller_authority=caller_authority, messages=messages,
            generations=generations, from_name=from_name, label=label, ancestors=ancestors,
        )
        if steered is not None:
            return steered
        if steer:
            steered = _steer_active_session(
                admitted=admitted,
                message=message,
                delivery_message=delivery_message,
                use_external_header=use_external_header,
                external_harness_steer_header=external_harness_steer_header,
                steer_header=steer_header,
                sid=sid,
                aid=aid,
                parent_agent=parent_agent,
                chosen_agent=chosen_agent,
                run_session=run_session,
                target_tip=target_tip,
                caller_authority=caller_authority,
                messages=messages,
                generations=generations,
                from_name=from_name,
                label=label,
                ancestors=ancestors,
            )
            if steered is not None:
                return steered
    if busy:
        from openprogram.runtime.jobs import get_runner
        from openprogram.runtime.jobs.runner import _current_job_id
        from openprogram.runtime.jobs.types import Job, JobStatus, mint_job_id
        job_id = job_id or mint_job_id()
        # The inbox entry travels on the Job from admission on, so a Worker
        # that dies before (or after) queuing it recreates it exactly once.
        intent = {
            "message": message,
            "sender_session_id": sid,
            "sender_msg_id": aid,
            "sender_agent_id": parent_agent,
            "agent_id": chosen_agent,
            "chain_messages": messages,
            "chain_generations": generations,
            "target_head_id": tip,
            "job_id": job_id,
            "tracked_job": False,
            "authority": caller_authority,
            "scope": "session" if run_session != sid else "branch",
            "sender_name": from_name,
            "label": label,
            "chain_ancestors": ancestors,
            "advance_head": advance_head,
            **({"model_override": target_model} if target_model else {}),
        }
        job = Job(
            id=job_id,
            parent_session_id=run_session,
            prompt=delivery_message,
            agent_id=chosen_agent,
            subject=subject or message[:60],
            description=delivery_message,
            context_mode="inherit" if tip else "clean",
            parent_msg_id=tip,
            parent_job_id=_current_job_id.get(),
            label=label or None,
            wait=False,
            caller_msg_id=aid,
            caller_session_id=sid,
            creates_agent=False,
            advance_head=advance_head,
            model_override=target_model,
            relation="linked",
            origin_turn_id=aid,
            message_origin="agent_delivery",
            chain_messages=messages + 1,
            chain_generations=generations,
            caller_chain_generations=generations,
            deferred_inbox=intent,
            chain_ancestors=ancestors,
            status=JobStatus.PENDING,
            **normalize_authority(caller_authority),
        )
        runner = get_runner()
        try:
            runner.admit_job_entity(
                job, creates_agent=False, caller_turn_id=aid, dispatch_ready=False,
            )
        except Exception as e:  # noqa: BLE001
            return f"[send_message error] {type(e).__name__}: {e}"
        try:
            queued = inbox.enqueue(run_session, **intent)
        except Exception as e:  # noqa: BLE001
            try:
                # Admitted canonically before the inbox write: cancel that
                # exact execution so every record converges on one outcome.
                runner.cancel_execution(job.id, reason=f"inbox enqueue failed: {e}")
            except Exception as cancel_error:  # noqa: BLE001
                return (f"[send_message error] {type(e).__name__}: {e}; cleanup failed: "
                        f"{type(cancel_error).__name__}: {cancel_error}")
            return f"[send_message error] {type(e).__name__}: {e}"
        if queued == "duplicate":
            try:
                runner.cancel_execution(job.id, reason="duplicate message")
            except Exception as cancel_error:  # noqa: BLE001
                return ("[send_message error] duplicate message cleanup failed: "
                        f"{type(cancel_error).__name__}: {cancel_error}")
            return ("[send_message] duplicate message ignored — an identical message "
                    "from you is already queued for this target (sent within the last 60s).")
        admitted("queued", job.id)
        hold_for_relay(job)
        # Race window: the target may have finished between the busy check
        # and the enqueue; drain runs only what is ready.
        try:
            inbox.drain(run_session)
        except Exception:
            _log.debug("inbox drain failed for session %s", run_session, exc_info=True)
        return (
            f"[queued] execution_id={job.id} target={target_addr}\n"
            "The target is busy; your message runs when its current turn ends. "
            "Its reply comes back to you automatically. You are not blocked — continue."
        )

    from openprogram.runtime.events import emit_safe
    emit_safe("branch.message_sent", "agent",
              {"from": f"{sid}:{aid}", "to": target_addr})
    try:
        from openprogram.runtime.conversation.peer_agents.sub_agent_run import run_agent_turn_async
        job_id = run_agent_turn_async(
            session_id=run_session,
            prompt=delivery_message,
            agent_id=chosen_agent,
            branch_from=tip,
            context_mode="inherit" if tip else "clean",
            label=label or None,
            subject=subject or message[:60],
            description=delivery_message,
            caller_msg_id=aid,
            caller_session_id=sid,
            chain_messages=messages + 1,
            # No agent is created, so the target and the reply turn both
            # run at the generation count this send was made at.
            chain_generations=generations,
            caller_chain_generations=generations,
            authority=caller_authority,
            creates_agent=False,
            advance_head=advance_head,
            model_override=target_model,
            message_origin="agent_delivery",
            job_id=job_id,
            chain_ancestors=ancestors,
        )
    except Exception as e:  # noqa: BLE001
        return f"[send_message error] {type(e).__name__}: {e}"
    admitted("delivered", job_id)
    if run_session != sid:
        inbox.note_session_delivery(run_session, job_id)
    hold_for_relay(job_id)
    return (
        f"[delivered] execution_id={job_id} target={target_addr}\n"
        "The target is running your message as its next turn; its reply comes "
        "back to you automatically when it finishes. You are not blocked — "
        "continue, or end your turn to wait."
    )


def _enqueue_steer_fallback(
    *, execution_id: str, command_id: str, message: str, sid: str, aid: str,
    parent_agent: str | None, chosen_agent: str, run_session: str, target_tip: str,
    caller_authority: dict, messages: int, generations: int, from_name: str,
    label: str, ancestors: list[str] | None,
) -> None:
    """Keep a queued fallback in ``inbox`` so an unconsumed steer delivers at turn end."""
    from openprogram.runtime.conversation.peer_agents import inbox
    try:
        inbox.enqueue(
            run_session, message=message, sender_session_id=sid, sender_msg_id=aid,
            sender_agent_id=parent_agent, agent_id=chosen_agent, chain_messages=messages,
            chain_generations=generations, target_head_id=target_tip or None,
            authority=caller_authority, scope="session" if run_session != sid else "branch",
            sender_name=from_name, label=label, chain_ancestors=ancestors,
            steer={"command_id": command_id, "execution_id": execution_id}, dedup=False,
        )
    except Exception:  # noqa: BLE001 - the steer itself is stored with the execution
        _log.warning("steer fallback entry not queued for %s", execution_id, exc_info=True)


def _steer_own_helper(
    *, admitted, message: str, delivery_message: str, sid: str, aid: str, parent_agent: str | None,
    chosen_agent: str, run_session: str, target_tip: str, caller_authority: dict,
    messages: int, generations: int, from_name: str, label: str,
    ancestors: list[str] | None,
) -> str | None:
    """A message to a running helper this turn started reaches it at its
    next tool boundary (``steer.py``); None when the target is not one, or
    its execution cannot take a steer now, and the message queues instead."""
    from . import steer

    helper = steer.spawned_running_job(run_session, target_tip or None, sid)
    if helper is None:
        return None
    command_id = steer.submit(
        helper.id, delivery_message, sender_session_id=sid, sender_name=from_name,
        authority=caller_authority,
    )
    if command_id is None:
        return None
    admitted("steering", helper.id, command_id)
    _enqueue_steer_fallback(
        execution_id=helper.id, command_id=command_id, message=message, sid=sid, aid=aid,
        parent_agent=parent_agent, chosen_agent=chosen_agent, run_session=run_session,
        target_tip=target_tip, caller_authority=caller_authority, messages=messages,
        generations=generations, from_name=from_name, label=label, ancestors=ancestors,
    )
    target_addr = f"{run_session}:{target_tip}" if target_tip else run_session
    return (
        f"[steering] execution_id={helper.id} target={target_addr}\n"
        "It is your helper and still running: your message reaches it at its "
        "next tool step. Its result comes back to you as before. You are not "
        "blocked — continue."
    )


def _steer_active_session(
    *,
    admitted,
    message: str,
    delivery_message: str,
    use_external_header: bool,
    external_harness_steer_header,
    steer_header,
    sid: str,
    aid: str,
    parent_agent: str | None,
    chosen_agent: str,
    run_session: str,
    target_tip: str,
    caller_authority: dict,
    messages: int,
    generations: int,
    from_name: str,
    label: str,
    ancestors: list[str] | None,
) -> str | None:
    """Explicit mid-turn steer (``steer=True``) into a busy target session when supported."""
    from . import steer

    exec_id = steer.active_steerable_execution(run_session, target_tip or None, sender_session_id=sid)
    if exec_id is None:
        return None

    auto_returns = False
    try:
        from openprogram.runtime.jobs import get_runner
        steered_job = get_runner().get_job(exec_id)
        if steered_job is not None and (steered_job.caller_session_id or steered_job.parent_session_id) == sid:
            auto_returns = True
    except Exception:  # noqa: BLE001
        auto_returns = False

    if auto_returns:
        steered_text = delivery_message
    else:
        hdr = (
            external_harness_steer_header(sid, from_name)
            if use_external_header
            else steer_header(sid, aid, from_name, other_conversation=run_session != sid)
        )
        steered_text = hdr + message

    command_id = steer.submit(
        exec_id, steered_text, sender_session_id=sid, sender_name=from_name,
        authority=caller_authority,
    )
    if command_id is None:
        return None
    admitted("steering", exec_id, command_id)
    _enqueue_steer_fallback(
        execution_id=exec_id, command_id=command_id, message=message, sid=sid, aid=aid,
        parent_agent=parent_agent, chosen_agent=chosen_agent, run_session=run_session,
        target_tip=target_tip, caller_authority=caller_authority, messages=messages,
        generations=generations, from_name=from_name, label=label, ancestors=ancestors,
    )
    target_addr = f"{run_session}:{target_tip}" if target_tip else run_session
    if auto_returns:
        return (
            f"[steering] execution_id={exec_id} target={target_addr}\n"
            "Injected into the target's running turn at its next safe point; its "
            "reply comes back to you automatically when the turn completes. You are "
            "not blocked — continue."
        )
    return (
        f"[steering] execution_id={exec_id} target={target_addr}\n"
        "Injected into the target's running foreground turn at its next safe point. "
        "Because that turn is not a delivery job owned by this session, no automatic "
        "reply notice will be pushed back — pass wait_for_reply=true, "
        f"notify_when_idle=true, or read_conversation({run_session!r}) when you need "
        "its final output."
    )


def hold_for_relay(sent) -> None:
    """When this send passes on a message the turn was itself sent (A asked
    B; B, in that turn, asks C), A's answer waits for C's reply to reach B
    and for B's turn on it to end, so A gets B's real answer rather than
    "I asked C" (the hand-off's ``owed_after`` chain). ``sent``: the
    delivery Job, or its id."""
    try:
        from openprogram.runtime.jobs import get_runner, notices
        from openprogram.runtime.jobs.runner import _current_job_id
        current = _current_job_id.get()
        if not current:
            # The conversation's own turn: nobody waits on it.
            return
        runner = get_runner()
        if isinstance(sent, str):
            sent = runner.get_job(sent)
            if sent is None:
                return
        passing_on = runner.get_job(current)
        if (passing_on is None or passing_on.message_origin != "agent_delivery"
                or passing_on.wait or passing_on.id == sent.id):
            return
        notices.hold(passing_on, waits_on=sent)
    except Exception:  # noqa: BLE001 - without a hold A hears B's own turn
        _log.warning("relay hold not recorded for %s", getattr(sent, "id", "?"), exc_info=True)
