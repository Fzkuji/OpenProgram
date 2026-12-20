"""send_message — the one way to reach an agent that already exists.

Deliver a message to an EXISTING agent → it runs one turn → its reply
comes back to the sender as a notice. ``to`` names the target:

  * ``"sid:head"``       — a branch. The node names the BRANCH, not a fork
                           point: delivery always lands on the branch's
                           current tip.
  * ``"<branch name>"``  — a named branch, or a helper by its description.
  * a conversation's id or exact title, or a saved Agent's name or id —
                           that conversation (the always-on handoff's
                           addressing, which this tool took over together
                           with ``agent(to=…)``).

Every message is a tracked Job (``runtime.conversation.peer_agents
.dispatch``) with an ``execution_id``; a busy target queues it and is never
interrupted. The chain limits are ``jobs.chain_budgets``': 4 hops
and 20 sends per conversation per hour, no approval between agents. How a
message is addressed, delivered and steered belongs to the conversation
runtime, which also drains the inbox at turn end; this tool is its
surface for the model.

Creating agents is the ``agent`` tool's job.

Design: docs/reference/design/runtime/collaboration/agent-collaboration.html.
"""
from __future__ import annotations

import contextlib

import logging

from openprogram.programs._host.runtime import function

from openprogram.runtime.conversation.peer_agents.addressing import (
    AddressRefused,
    _parse_to,
    resolve_conversation,
    resolve_existing_target,
)
from openprogram.runtime.conversation.peer_agents.delivery import target_label
from openprogram.runtime.jobs.chain_budgets import (
    claim_send,
    closes_cycle,
    current_chain_ancestors,
    current_chain_generations,
    current_chain_messages,
    hops_left,
    max_hops,
    max_messages,
    max_sends_per_hour,
    release_send,
)
from .prompt import DESCRIPTION

_log = logging.getLogger(__name__)


def _resolve_parent() -> tuple[str | None, str | None, str | None]:
    """Current (session_id, turn_id, agent_id) for anchoring the send.

    Reads the dispatcher's ContextVars first (same as the ``agent``
    tool). ``_current_turn_id`` isn't always bound on every execution
    path (e.g. a followup turn, or some sub-call stacks), so when it's
    missing we fall back to the session's current head — that head IS a
    valid parent anchor, which is what callers actually need. This is
    what fixes the "no active parent turn" the model sometimes hit."""
    try:
        from openprogram.runtime.execution.run_control.binding import (
            _current_session_id,
        )
        sid = _current_session_id.get(None)
    except Exception:
        sid = None
    try:
        from openprogram.state.store import _current_turn_id
        aid = _current_turn_id.get()
    except Exception:
        aid = None
    agent_id = None
    if sid:
        try:
            from openprogram.runtime.context.session_database import default_db
            from openprogram.runtime.conversation.peer_agents.addressing import _session_meta
            sess = _session_meta(default_db(), sid) or {}
            agent_id = sess.get("agent_id")
            if not aid:
                # Fall back to the session head as the parent anchor.
                aid = sess.get("head_id")
        except Exception:
            agent_id = None
    return sid, aid, agent_id


def _resolve_target(to: str, sid: str) -> tuple[str, object]:
    """``to`` as a branch (``SID:HEAD``, a branch or helper name), else as a
    conversation (its id or exact title), else as a saved Agent's name or
    id, which reaches that Agent's one conversation."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents.addressing import (
        _session_meta,
        addressable_conversation,
    )

    clean_to = (to or "").strip()
    db = default_db()
    # Fast O(1) path: when ``to`` is an exact session_id, resolve directly
    # without entering any 200-session branch-name scan.
    if clean_to and ":" not in clean_to:
        direct_meta = _session_meta(db, clean_to)
        if direct_meta is not None:
            if clean_to != sid and not addressable_conversation(direct_meta):
                return "error", (
                    "That conversation cannot take messages: it is archived, "
                    "a static import without a harness, a sub-agent's or a Try chat."
                )
            head = direct_meta.get("head_id")
            if not head:
                return "ok", (str(direct_meta["id"]), "")
            return resolve_existing_target(f"{direct_meta['id']}:{head}", sid)

    status, payload = resolve_existing_target(clean_to, sid)
    if status == "ok":
        return status, payload
    # If ``to`` was ``SID:HEAD`` for an existing session ``SID`` and failed
    # (e.g. archived session/branch, ambiguous ancestor, or unknown node on SID),
    # return that authoritative error directly in O(1) instead of scanning titles.
    cand_sid, colon, cand_head = clean_to.partition(":")
    if colon and cand_sid and _session_meta(db, cand_sid) is not None:
        if not cand_head:
            return "error", payload
        return "error", payload
    try:
        target = resolve_conversation(sid, clean_to)
    except AddressRefused as exc:
        return "error", (f"{payload} As a conversation or Agent: {exc} To start a "
                         "saved Agent that has no conversation, use agent(agent=…).")
    except Exception:  # noqa: BLE001 — an unreadable store leaves the branch answer
        _log.debug("conversation addressing failed for %r", clean_to, exc_info=True)
        return "error", payload
    head = target.get("head_id")
    if not head:
        # A title match comes from a listing row, which may not carry the head.
        try:
            head = (_session_meta(db, target.get("id")) or {}).get("head_id")
        except Exception:  # noqa: BLE001
            head = None
    if not head:
        # A conversation nobody has written in yet: the message is its
        # first turn (the always-on hand-off reached these too).
        return "ok", (str(target["id"]), "")
    return resolve_existing_target(f"{target['id']}:{head}", sid)


def _extract_execution_id(text: str) -> str | None:
    import re
    match = re.search(r"\bexecution_id=([^\s\n]+)", text or "")
    return match.group(1) if match else None


def _await_inline_reply(
    execution_id: str,
    run_session: str,
    target_tip: str,
    *,
    sender_session_id: str,
    timeout_seconds: int,
    initial_output: str,
) -> str:
    """Wait up to ``timeout_seconds`` for a delivered or steered turn and return its reply inline."""
    import time
    from openprogram.runtime.jobs import agent_result, get_runner, notices
    from openprogram.runtime.jobs.types import is_terminal

    timeout = max(5, min(int(timeout_seconds), 1800))
    runner = get_runner()
    known_job = runner.get_job(execution_id)
    if known_job is not None:
        job = runner.await_job(execution_id, timeout=float(timeout))
        if job is None or not is_terminal(job.status):
            return (
                f"{initial_output}\n[timed out waiting {timeout}s — still running in the "
                "background; the reply will still arrive automatically when finished.]"
            )
        if (job.caller_session_id or job.parent_session_id) == sender_session_id:
            try:
                notices.consume(job)
            except Exception:  # noqa: BLE001
                _log.debug("inline reply notice consume skipped for %s", job.id, exc_info=True)
        rendered = agent_result.render(job)
        head = job.head_id or target_tip or ""
        addr = f"{run_session}:{head}" if head else run_session
        return f"[reply] execution_id={job.id} target={addr}\n{rendered}"

    # Non-job foreground execution (steered via steer=True): wait for the
    # target execution / foreground turn to settle, then read its latest reply.
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents.addressing import (
        _normalize_existing_target,
        _session_meta,
    )
    from openprogram.runtime.conversation.run_control import is_turn_running
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.model import TERMINAL_EXECUTION_STATUSES

    deadline = time.monotonic() + float(timeout)
    exec_store = default_store()
    while True:
        ex = exec_store.get_execution(execution_id)
        done = (ex is None or ex.status in TERMINAL_EXECUTION_STATUSES) and not is_turn_running(run_session)
        if done:
            break
        if time.monotonic() >= deadline:
            return (
                f"{initial_output}\n[timed out waiting {timeout}s — target turn is still running.]"
            )
        try:
            from openprogram.host.cancellation import check_cancelled
            check_cancelled()
        except Exception:
            break
        time.sleep(0.1)

    head = target_tip or ""
    if head:
        st, snapped = _normalize_existing_target(run_session, head)
        if st == "ok" and isinstance(snapped, str):
            head = snapped
    if not head:
        head = str((_session_meta(default_db(), run_session) or {}).get("head_id") or "")
    reply_text = notices.tip_reply(run_session, head or None) or "(no text)"
    addr = f"{run_session}:{head}" if head else run_session
    return f"[reply] execution_id={execution_id} target={addr}\n{reply_text}"


def _closes_branch_or_session_cycle(run_session: str, branch_from: str) -> bool:
    if closes_cycle(run_session, branch_from):
        return True
    if not branch_from:
        return False
    waiting = current_chain_ancestors()
    if not waiting:
        return False
    from openprogram.runtime.conversation.peer_agents.addressing import (
        _normalize_existing_target,
    )
    prefix = f"{run_session}:"
    for entry in waiting:
        if entry.startswith(prefix):
            anc_node = entry[len(prefix):]
            if anc_node:
                st, snapped = _normalize_existing_target(run_session, anc_node)
                if st == "ok" and snapped == branch_from:
                    return True
    return False


def _is_own_running_foreground_branch(sid: str, branch_from: str) -> bool:
    """True when a foreground turn on ``sid`` addresses its own running active branch."""
    if not sid:
        return False
    if not branch_from:
        return True
    try:
        from openprogram.runtime.conversation.run_control import is_turn_running
        if not is_turn_running(sid):
            return False
        from openprogram.runtime.jobs.runner import _current_job_id
        cur_job_id = _current_job_id.get()
        if cur_job_id is not None:
            from openprogram.runtime.jobs import get_runner
            from openprogram.runtime.jobs.types import branch_nodes
            cur_job = get_runner().get_job(cur_job_id)
            if cur_job is not None and not cur_job.advance_head:
                return branch_from in branch_nodes(cur_job)
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.conversation.peer_agents.addressing import _session_meta
        current_head = (_session_meta(default_db(), sid) or {}).get("head_id")
        return bool(current_head and branch_from == current_head)
    except Exception:
        return False


def _send_message_impl(
    message: str,
    to: str = "",
    agent_id: str = "",
    notify_when_idle: bool = False,
    steer: bool = False,
    wait_for_reply: bool = False,
    timeout_seconds: int = 300,
) -> str:
    """Implementation body, pulled out of the @function binding so tests
    can drive it with their own ContextVars."""
    sid, aid, parent_agent = _resolve_parent()
    if not sid or not aid:
        return (
            "[send_message error] no active parent turn — must be called "
            "from inside an assistant turn (the dispatcher sets the session "
            "+ turn ContextVars on entry)."
        )
    from openprogram.runtime.permissions import refusal
    from openprogram.runtime.permissions.authority import authority_from_message
    caller_authority = authority_from_message(sid, aid)

    # Chain budget: the older message budget when someone set it, and the
    # hop limit taken over from handoff (wider for orchestrator Agents).
    messages = current_chain_messages()
    generations = current_chain_generations()
    limit = max_messages()
    if limit and messages >= limit:
        raise refusal.agent_budget("send_message", "messages", limit,
                                   "finish the work here instead of delegating further")
    if not hops_left(agent_id=parent_agent):
        raise refusal.agent_budget("send_message", "hops", max_hops(agent_id=parent_agent),
                                   "finish the work here and answer with what you have")

    chosen_agent = (agent_id or "").strip() or parent_agent or "main"
    kind, _, _ = _parse_to(to)
    if kind == "spawn_syntax":
        return (
            f"[send_message error] to={to!r} is not a valid target — "
            "send_message only talks to EXISTING agents. To create a "
            "new agent, use the `agent` tool."
        )
    if not (to or "").strip():
        return (
            "[send_message error] `to` is required — an agent's name, a "
            "conversation's title or id, or a SID:HEAD address (see list_agents)."
        )

    # Resolution normalizes stale heads onto the branch tip BEFORE the
    # self-target guard below, so an old head of the sender's own chain
    # still trips the loop check.
    status, payload = _resolve_target(to.strip(), sid)
    if status != "ok":
        return f"[send_message error] {payload}"
    run_session, branch_from = payload  # type: ignore[misc]
    if run_session == sid and (branch_from == aid or _is_own_running_foreground_branch(sid, branch_from)):
        return (
            "[send_message refused] target is your own current turn — "
            "that's a direct loop. Pick a different agent, or use the "
            "`agent` tool to start a new one."
        )
    if _closes_branch_or_session_cycle(run_session, branch_from):
        # A→B→A (cross-session or same-session branch hop): the caller is
        # already waiting on this chain, and its answer reaches it on its own.
        return (
            f"[send_message refused] {to!r} is already waiting on this chain of "
            "messages; your final reply goes back to it on its own. Answer "
            "there instead of sending it a new message."
        )
    if run_session != sid and not (agent_id or "").strip():
        # Another conversation answers as its own Agent, as a handoff did.
        with contextlib.suppress(Exception):
            from openprogram.runtime.context.session_database import default_db
            from openprogram.runtime.conversation.peer_agents.addressing import _session_meta
            chosen_agent = (_session_meta(default_db(), run_session) or {}).get("agent_id") or chosen_agent

    # A watch, not a message: one notice when the target goes idle.
    if notify_when_idle and not (message or "").strip():
        return _watch(sid, aid, parent_agent or chosen_agent, run_session, branch_from,
                      messages, generations, caller_authority)
    if not (message or "").strip():
        return (
            "[send_message error] `message` is required — provide text to send, "
            "or pass notify_when_idle=true with an empty message to watch until idle."
        )

    if not claim_send(sid, agent_id=parent_agent):
        raise refusal.agent_budget("send_message", "sends this hour", max_sends_per_hour(agent_id=parent_agent),
                                   "wait, or finish the work here")
    from openprogram.runtime.conversation.peer_agents.dispatch import deliver
    # Who waits on the message from here on: this chain's waiters, this branch
    # anchor (for same-session branch cycle detection), and across sessions, sid.
    ancestors = [*current_chain_ancestors()]
    branch_anc = f"{sid}:{aid}"
    if branch_anc not in ancestors:
        ancestors.append(branch_anc)
    if run_session != sid and sid not in ancestors:
        ancestors.append(sid)
    out = deliver(
        message=message, sid=sid, aid=aid, parent_agent=parent_agent,
        chosen_agent=chosen_agent, run_session=run_session, target_tip=branch_from,
        caller_authority=caller_authority, messages=messages, generations=generations,
        ancestors=ancestors, steer=bool(steer),
    )
    if out.startswith("[send_message error]") or out.startswith("[send_message] duplicate"):
        release_send(sid)
        return out
    if wait_for_reply and (
        out.startswith("[delivered]")
        or out.startswith("[queued]")
        or out.startswith("[steering]")
    ):
        exec_id = _extract_execution_id(out)
        if exec_id:
            return _await_inline_reply(
                exec_id, run_session, branch_from,
                sender_session_id=sid,
                timeout_seconds=timeout_seconds, initial_output=out,
            )
    return out


def _watch(sid, aid, agent_id, run_session, branch_from, messages, generations, authority) -> str:
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.runtime.jobs import notices
    address = f"{run_session}:{branch_from}" if branch_from else run_session
    tip = branch_from or None
    if not inbox.target_busy(run_session, tip, sid):
        reply = notices.tip_reply(run_session, tip) or "(no text)"
        # The sender has this reply now; a notice for the job that wrote it
        # would only repeat it.
        if tip:
            notices.consume_reply(sid, run_session, tip)
        return f"[idle] {address} is not running anything. Its latest reply:\n{reply}"
    if not notices.watch(
        sender_session_id=sid, target_session_id=run_session, target_head_id=branch_from or "",
        label=target_label(run_session, branch_from, sid), agent_id=agent_id, chain_messages=messages,
        chain_generations=generations, authority=authority,
    ):
        return "[send_message error] this session cannot hold a watch"
    return (
        f"[watching] {address} is busy. You will get one notice with its "
        "latest reply when it goes idle. You are not blocked — continue."
    )


@function(
    name="send_message",
    description=DESCRIPTION,
    toolset=["core"],
)
def send_message(
    to: str,
    message: str = "",
    notify_when_idle: bool = False,
    steer: bool = False,
    wait_for_reply: bool = False,
    timeout_seconds: int = 300,
) -> str:
    """Send a message to an existing agent; its reply comes back to the
    sender automatically when the target finishes, or inline when
    ``wait_for_reply=True``.

    Args:
        to: Who to reach: a saved Agent's name (reaches its conversation),
            a conversation's title or id, a helper's name, or a SID:HEAD
            address from list_agents.
        message: What to tell the target. Leave it empty together with
            ``notify_when_idle`` to only watch the target.
        notify_when_idle: With an empty message, send nothing and get
            one notice carrying the target's latest reply when it next
            goes idle (it answers at once if the target is idle now).
        steer: When true and the target is busy on a steerable engine
            (Codex, Claude Code, native OpenProgram), inject into its
            live turn instead of waiting in the inbox.
        wait_for_reply: Block up to ``timeout_seconds`` and return the
            target's reply inline instead of waiting for an async notice.
        timeout_seconds: Maximum wait when ``wait_for_reply=True`` (5..1800).
    """
    return _send_message_impl(
        message=message,
        to=to,
        notify_when_idle=notify_when_idle,
        steer=steer,
        wait_for_reply=wait_for_reply,
        timeout_seconds=timeout_seconds,
    )
