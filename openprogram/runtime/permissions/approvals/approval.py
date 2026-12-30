"""Bind permission decisions to durable approval waits and tool execution.

The Agent safe point publishes manifests before effects start. Execution
consumes only the resolved wait for the exact session, execution and tool call.
"""
from __future__ import annotations

from collections import OrderedDict
import threading
from typing import Any, Callable
import logging

_log = logging.getLogger(__name__)

# A turn request: the conversation package's ``TurnRequest`` or any object
# with its fields. Permission code reads the fields; it never imports it.
TurnRequest = Any

from openprogram.runtime.permissions.approvals.file_state import capture as capture_file_state

from openprogram.runtime import program_host
from openprogram.runtime.permissions import refusal, site_rules, tool_profiles
from openprogram.runtime.permissions.approvals.card_text import ESCALATION_SUFFIX
from openprogram.runtime.permissions.identity import RISKY_TOOLS
from openprogram.runtime.permissions.policy import can_approve, kept_rules, permission_decision

EventCallback = Callable[[dict], None]


def _persist_project_rule(session_id: str, serialized: str) -> bool:
    """把 "总是允许" 的一条规则落到**项目**层
    （<state>/projects/<id>/settings.json 的 permission_rules.allow）。
    规则跟项目走——切会话仍生效、长期记住。见 docs/reference/design/runtime/security/permission-decision.html。"""
    if not session_id:
        return False
    try:
        from openprogram.state.store.project import project_store as _projects
        proj = _projects.project_for_session(session_id) or _projects.get_default_project()
        settings = _projects.load_project_settings(proj.id)
        rules = settings.get("permission_rules") or {"allow": [], "deny": [], "ask": []}
        allow = rules.setdefault("allow", [])
        if serialized not in allow:
            allow.append(serialized)
        settings["permission_rules"] = rules
        _projects.save_project_settings(proj.id, settings)
        saved = _projects.load_project_settings(proj.id)
        return serialized in (saved.get("permission_rules") or {}).get("allow", [])
    except Exception:
        return False


def _persist_session_rule(session_id: str, serialized: str) -> bool:
    """Add one allow rule to the conversation's own layer."""
    if not session_id:
        return False
    try:
        from openprogram.runtime.permissions.session_facts import facts
        from openprogram.runtime.context.session_database import default_db
        row = default_db().get_session(session_id)
        if row is None:
            return False
        rules = facts().session_rules(session_id)
        allow = list(rules.allow) if rules is not None else []
        if serialized not in allow:
            allow.append(serialized)
        facts().save_session_rules(session_id, row.get("agent_id"), {
            "allow": allow,
            "deny": list(rules.deny) if rules is not None else [],
            "ask": list(rules.ask) if rules is not None else [],
        })
        saved = facts().session_rules(session_id)
        return saved is not None and serialized in saved.allow
    except Exception:
        return False


def save_allow_rules(sessions: list[str], rules: list[str], scope: str) -> bool:
    """Keep a yes as ``rules``: for each conversation, or for its project when the scope is "always"."""
    save = {"session": _persist_session_rule, "always": _persist_project_rule}.get(scope)
    return save is None or not rules or bool(sessions) and all(
        [save(session_id, rule) for session_id in sessions for rule in rules])

# Tools that take sandbox_permissions="require_escalated": the model asks to
# leave the sandbox before the command runs, as Codex does, and the approval
# is published at the Agent safe point like any other.
ESCALATION_TOOLS = frozenset({"bash"})

# "Allow for this conversation" on an escalation: the exact commands, in
# memory, so a worker restart asks again. Never written as a permission rule,
# because an allow rule would also skip the sandbox's own approval.
_session_escalations: dict[str, set[str]] = {}
_session_escalations_lock = threading.Lock()


def _escalation_needed(tool_name: str, args) -> bool:
    if tool_name not in ESCALATION_TOOLS or not isinstance(args, dict):
        return False
    if args.get("sandbox_permissions") != "require_escalated":
        return False
    from openprogram.host.sandbox import resolve_policy
    return resolve_policy() is not None


def _escalation_args(args: dict) -> dict:
    from openprogram.host.sandbox import denial_backend
    escalation = {
        "from": denial_backend(),
        "to": "hard-constraints-only",
    }
    justification = str(args.get("justification") or "").strip()
    if justification:
        escalation["justification"] = justification
    return {**args, "_sandbox_escalation": escalation}


def _escalation_granted(session_id: str, args: dict) -> bool:
    cmd = str(args.get("command") or "")
    with _session_escalations_lock:
        return cmd in _session_escalations.get(session_id or "", set())


def _grant_escalation(session_id: str, args: dict) -> None:
    if session_id:
        cmd = str(args.get("command") or "")
        with _session_escalations_lock:
            _session_escalations.setdefault(session_id, set()).add(cmd)


def _asked_in_session(req) -> str | None:
    """The caller conversation showing ``req``'s approval card when cross-session."""
    from openprogram.runtime.permissions.policy import asks_through_caller
    if not asks_through_caller(req):
        return None
    route = getattr(req, "asks_through", None) or {}
    sid = str(route.get("session_id") or "").strip()
    if sid and sid != getattr(req, "session_id", None):
        return sid
    return None


def _approval_sessions(req) -> list[str]:
    """Conversations where a persistent grant from ``req`` is recorded:
    both ``asked_in_session`` (where the user clicked Allow) and ``req.session_id``."""
    out: list[str] = []
    for sid in (_asked_in_session(req), str(getattr(req, "session_id", "") or "").strip()):
        if sid and sid not in out:
            out.append(sid)
    return out


def _escalation_granted_for(req, args: dict) -> bool:
    sessions = _approval_sessions(req)
    return any(_escalation_granted(sid, args) for sid in sessions) if sessions else False


def wrap_with_approval(
    agent_tool,
    req: "TurnRequest",
    on_event: EventCallback,
    *,
    _live: bool = True,
    _access_found: set[str] | None = None,
):
    """Return a copy of ``agent_tool`` whose ``execute`` first checks
    approval, awaiting (not blocking) the user's response. Falls back
    to the original tool when permission_mode is "bypass" or the
    tool's per-tool gate decides no approval is needed.

    Why a wrapper layer (vs. inspecting tool_execution_start in the
    drain): agent_loop schedules ``await tool.execute(...)`` directly
    after pushing tool_execution_start. The dispatcher's async-for
    consumer can't reliably block the tool from running because the
    tool already runs as a thread-pool task in parallel. Gating
    inside the tool's own coroutine is the only safe seam.
    """
    from openprogram.models.providers.types import AgentTool, AgentToolResult
    from openprogram.models.providers.types import TextContent
    from openprogram.runtime.events.hook_protocol import (
        active_hook_directive,
        bind_call_hook_directives,
        clear_call_hook_directives,
    )

    if _live:
        from openprogram.runtime.permissions import wrap_live_permission
        return wrap_live_permission(agent_tool, req, on_event)

    orig_execute = agent_tool.execute
    name = agent_tool.name
    prepared_by_call: OrderedDict[str, Any] = OrderedDict()
    perm_hook_by_call: OrderedDict[str, tuple[dict, str, str, str | None]] = OrderedDict()
    _NON_BYPASSABLE_ASK = frozenset({
        "PLAN_EXIT",
        "SANDBOX_ESCALATION",
        "RULE_OUTBOUND_HOLD",
        "HOOK_ASK",
        "ABAC_APPROVAL",
        "TAINT_FIREWALL_ASK",
        "TAINT_ESCALATION",
        "AUTO_REFUSAL_FALLBACK",
        "AUTO_HIGH_RISK",
        "AUTO_OUTSIDE_WORKSPACE",
        "SITE_ASK",
        "RULE_ASK",
    })

    def _effective(args: dict):
        unwrapped = tool_profiles.unwrap_proxy(name, args)
        if unwrapped is not None:
            return unwrapped
        return agent_tool, name, args, None

    def _stored_perm_hook(call_id, args) -> tuple[str, str, str | None] | None:
        entry = perm_hook_by_call.get(str(call_id))
        if entry is None or entry[0] != args:
            return None
        return entry[1], entry[2], entry[3]

    def _build_permission_request_event(ckey: str, *, ask_reason: str, eff_tool, eff_name: str, eff_args: dict):
        import copy
        import os
        from openprogram.runtime.events.bus import make_event
        from openprogram.runtime.permissions.auto_mode.risk_tier import card_level
        from openprogram.state.worktree.context import current_worktree_path

        sid = getattr(req, "session_id", "") or ""
        return make_event(
            "permission.request",
            "system",
            {
                "session_id": sid,
                "tool": eff_name,
                "tool_call_id": ckey,
                "args": copy.deepcopy(eff_args),
                "approval_reason": ask_reason,
                "risk_level": card_level(eff_name, eff_args, agent_tool=eff_tool),
                "working_dir": current_worktree_path() or os.getcwd(),
            },
            metadata={"session": sid} if sid else None,
        )

    def _resolve_permission_request_outcome(ev, outcome, *, ask_reason: str) -> tuple[str, str, str | None]:
        from openprogram.runtime.events.hook_protocol import get_hook_directives, merge_hook_directives

        merged = merge_hook_directives(get_hook_directives(ev))
        if not outcome.allowed:
            return (
                "deny",
                "; ".join(outcome.reasons) or "denied by PermissionRequest hook",
                outcome.sources[0] if outcome.sources else (merged.hook_name or None),
            )
        if (
            merged.decision == "allow"
            and ask_reason not in _NON_BYPASSABLE_ASK
            and getattr(req, "permission_mode", None) != "plan"
        ):
            return (
                "allow",
                merged.reason or "allowed by PermissionRequest hook",
                merged.hook_name or None,
            )
        return ("ask", merged.reason or "", merged.hook_name or None)

    async def _run_permission_request_hook(call_id, args, *, ask_reason: str, eff_tool, eff_name: str, eff_args: dict) -> tuple[str, str, str | None] | None:
        from openprogram.runtime.events.bus import get_event_bus

        bus = get_event_bus()
        if not can_approve(req) or not bus.has_gates("permission.request"):
            return None
        ckey = str(call_id)
        existing = _stored_perm_hook(ckey, args)
        if existing is not None:
            return existing
        import copy

        ev = _build_permission_request_event(
            ckey, ask_reason=ask_reason, eff_tool=eff_tool, eff_name=eff_name, eff_args=eff_args,
        )
        outcome = await bus.emit_gate_async(ev)
        result = _resolve_permission_request_outcome(ev, outcome, ask_reason=ask_reason)
        perm_hook_by_call[ckey] = (copy.deepcopy(args), *result)
        perm_hook_by_call.move_to_end(ckey)
        while len(perm_hook_by_call) > 256:
            perm_hook_by_call.popitem(last=False)
        return result

    async def _permission_preflight(call_id, args, *, operation_id=None):
        ckey = str(call_id)
        eff_tool, eff_name, eff_args, other = _effective(args)
        if other is not None and getattr(eff_tool, "_unavailable_reason", None):
            prepared_by_call.pop(ckey, None)
            perm_hook_by_call.pop(ckey, None)
            return
        if program_host.host().call_problem(name, args):
            prepared_by_call.pop(ckey, None)
            perm_hook_by_call.pop(ckey, None)
            return
        from openprogram.runtime.permissions.auto_mode.auto_review import prepare_review
        with bind_call_hook_directives(agent_tool, ckey):
            review = await prepare_review(agent_tool, req, call_id, args, operation_id=operation_id)
            verdict = permission_decision(agent_tool, req, args)
        prepared_by_call[ckey] = review
        prepared_by_call.move_to_end(ckey)
        while len(prepared_by_call) > 256:
            prepared_by_call.popitem(last=False)
        ask_reason = None
        if (verdict.outcome != "deny" and req.permission_mode != "bypass"
                and _escalation_needed(eff_name, eff_args)
                and not _escalation_granted_for(req, eff_args)):
            ask_reason = "SANDBOX_ESCALATION"
        elif verdict.outcome == "ask":
            ask_reason = verdict.code
        elif verdict.outcome == "auto" and _fallback(call_id, args):
            ask_reason = "AUTO_REFUSAL_FALLBACK"
        elif verdict.outcome == "auto" and _auto_asked(call_id, args):
            ask_reason = "AUTO_CLASSIFIER_ASK"
        if ask_reason is not None:
            await _run_permission_request_hook(
                call_id, args, ask_reason=ask_reason, eff_tool=eff_tool, eff_name=eff_name, eff_args=eff_args,
            )

    def _fallback(call_id, args):
        prepared = prepared_by_call.get(str(call_id))
        return bool(prepared is not None and prepared.matches(call_id, args)
                    and prepared.verdict.code == "AUTO_CLASSIFIER_DENY"
                    and prepared.record and prepared.record["fallback"] and can_approve(req))

    def _auto_asked(call_id, args):
        prepared = prepared_by_call.get(str(call_id))
        return bool(prepared is not None and prepared.matches(call_id, args)
                    and prepared.verdict.code == "AUTO_CLASSIFIER_ASK"
                    and can_approve(req))

    def _interaction_manifest(call_id: str, args: dict) -> dict | None:
        """Describe an approval before the Agent loop dispatches its effect."""
        eff_tool, eff_name, eff_args, other = _effective(args)
        if other is not None and getattr(eff_tool, "_unavailable_reason", None):
            return None
        if program_host.host().call_problem(name, args):
            return None
        with bind_call_hook_directives(agent_tool, str(call_id)):
            verdict = permission_decision(agent_tool, req, args)
            hook_dir = active_hook_directive(eff_name) or active_hook_directive()
        decision, reason = verdict.outcome, verdict.code
        stored_perm_hook = _stored_perm_hook(call_id, args)
        if stored_perm_hook is not None and stored_perm_hook[0] == "deny":
            return None
        if (decision != "deny" and req.permission_mode != "bypass"
                and _escalation_needed(eff_name, eff_args)
                and not _escalation_granted_for(req, eff_args)
                and can_approve(req)):
            return _escalation_manifest(call_id, eff_args, tool_name=eff_name)
        if decision != "deny" and can_approve(req):
            # Without someone to grant it, execution says what is missing instead of waiting.
            from openprogram.host.system_access import access_manifest_for_tool
            access = access_manifest_for_tool(eff_name, eff_args, _access_found)
            if access is not None:
                return access
        if decision == "allow":
            # A tool that shows the user a card of its own (``ask_user_question``)
            # describes it in its profile.
            asking = tool_profiles.profile(eff_name)
            if asking is not None and asking.interaction_manifest is not None:
                return asking.interaction_manifest(eff_args)
        if decision == "auto" and _fallback(call_id, args):
            decision, reason = "ask", "AUTO_REFUSAL_FALLBACK"
        elif decision == "auto" and _auto_asked(call_id, args):
            decision, reason = "ask", "AUTO_CLASSIFIER_ASK"
        if decision != "ask":
            return None
        if stored_perm_hook is not None and stored_perm_hook[0] == "allow" and reason not in _NON_BYPASSABLE_ASK:
            return None
        from openprogram.state.worktree.context import current_worktree_path
        import os
        scopes, kept = ["once"], []
        asked_sites = _asked_sites(req, name, args)
        if asked_sites and reason == "SITE_ASK":
            # A yes to a website: for this call, or for that site in this conversation.
            scopes.append("session")
        elif verdict.layer == "mode" and reason not in {"AUTO_REFUSAL_FALLBACK", "AUTO_CLASSIFIER_ASK"}:
            # An allow rule is read before the mode, so what the mode asks about can be kept.
            kept = kept_rules(name, args, getattr(req, "permission_rules", None), agent_tool=eff_tool)
            scopes += ["session", "always"] if kept else []
        shown = _shown_args(name, args, req)
        # The rating of a call is loaded with the first card, not with the Worker.
        from openprogram.runtime.permissions.auto_mode.risk_tier import card_level
        runs = tool_profiles.call_names(name, args)[-1]
        # The computer showing the card may have a different sandbox.
        isolation = {}
        if runs == "ptc_execute":
            from openprogram.host.sandbox import code_isolation
            isolation = {"code_isolation": code_isolation()}
        hook_reason = hook_dir.reason if (reason == "HOOK_ASK" and hook_dir is not None and hook_dir.reason) else ""
        auto_ask_reason = ""
        if reason == "AUTO_CLASSIFIER_ASK":
            prepared = prepared_by_call.get(str(call_id))
            if prepared is not None and prepared.verdict.reason:
                auto_ask_reason = prepared.verdict.reason
        card_reason = hook_reason or auto_ask_reason
        return {
            # What the card says of it: ``approvals/card_text.py``.
            "kind": "approval",
            "allow_custom": False,
            "request_metadata": {
                "tool": name, "args": args, "tool_call_id": str(call_id),
                **({"runs": runs} if runs != name else {}),
                **isolation,
                **({"shown_args": shown} if shown is not args else {}),
                **_asker_metadata(req),
                "risk_level": card_level(eff_name, eff_args, agent_tool=eff_tool),
                "approval_reason": reason,
                **({"reason": card_reason} if card_reason else {}),
                "kept_rules": kept,
                **({"asked_sites": asked_sites} if asked_sites else {}),
                "allowed_scopes": scopes,
                "permission_version": getattr(req, "_permission_version", 0),
                "file_preconditions": capture_file_state(eff_name, eff_args),
                "accept_edits_safe": bool(getattr(eff_tool, "_accept_edits_safe", False)),
                "working_dir": current_worktree_path() or os.getcwd(),
            },
            "policy_snapshot": {
                # A refusal is an answer for the model, not a failed run.
                "version": 1, "kind": "approval", "on_answer": "continue",
                "on_decline": "continue", "on_timeout": "fail",
                "allowed_scopes": scopes,
            },
            "timeout": None,
        }

    def _escalation_manifest(call_id: str, args: dict, *, tool_name: str = name) -> dict:
        from openprogram.state.worktree.context import current_worktree_path
        import os
        shown = _escalation_args(args)
        scopes = ["once", "session"]
        return {
            "kind": "approval",
            "allow_custom": False,
            "request_metadata": {
                "tool": f"{tool_name}:{ESCALATION_SUFFIX}", "args": shown, "tool_call_id": str(call_id),
                **_asker_metadata(req),
                "risk_level": "high",
                "approval_reason": "SANDBOX_ESCALATION",
                "allowed_scopes": scopes,
                "permission_version": getattr(req, "_permission_version", 0),
                "file_preconditions": {},
                "accept_edits_safe": False,
                "working_dir": current_worktree_path() or os.getcwd(),
            },
            "policy_snapshot": {
                "version": 1, "kind": "approval", "on_answer": "continue",
                "on_decline": "continue", "on_timeout": "fail",
                "allowed_scopes": scopes,
            },
            "timeout": None,
        }

    def _denied(item, *, rule=None, authority=None, tool_name: str | None = None) -> "AgentToolResult":
        """The denied result of a refusal; every denied tool result comes from here."""
        from openprogram.runtime.permissions.execution import mark_refused
        mark_refused(item.code)
        if isinstance(item, refusal.Refusal):
            from openprogram.runtime.permissions.audit import log_permission_denied
            log_permission_denied(
                getattr(req, "session_id", "") or "",
                tool_name or name,
                item.layer,
                item.code,
            )
        return refusal.tool_result(item, rule=rule, mode=req.permission_mode, authority=authority)

    def _malformed(problem) -> "AgentToolResult":
        """A call that cannot run as written goes back to the model; it was not refused."""
        return AgentToolResult(
            content=[TextContent(text=problem.text)],
            details={"reason_code": problem.code, "outcome": "not_started", "execution_started": False},
            is_error=True,
        )

    def _sandbox_metadata(result) -> dict | None:
        details = getattr(result, "details", None)
        if not isinstance(details, dict):
            return None
        direct = details.get("sandbox")
        nested = details.get("json")
        value = direct if isinstance(direct, dict) else (
            nested.get("sandbox") if isinstance(nested, dict) else None
        )
        return value if isinstance(value, dict) else None

    async def _run_original(call_id, args, cancel, on_update, *, asked_sites=()):
        """Run the tool; ``asked_sites`` are the websites the user was asked about and allowed."""
        from openprogram.runtime.permissions.execution import current_execution
        from openprogram.runtime.permissions.file_reservations import reserve

        eff_tool, _eff_name, eff_args, _other = _effective(args)
        # A user may take time to answer. Acquire only once the call is allowed,
        # then recheck the files the approval pinned under that reservation.
        async with reserve(current_execution.get() or object(), eff_tool, eff_args, cancel):
            return await _run_approved(call_id, args, cancel, on_update, asked_sites)

    async def _run_approved(call_id, args, cancel, on_update, asked_sites):
        eff_tool, eff_name, eff_args, _other = _effective(args)
        try:
            from openprogram.runtime.permissions.approvals.file_state import check_current, current_files
            check_current()
            # Restored approvals retain a durable baseline across worker restarts.
            from openprogram.state.store.snapshot.read_tracking import mark_seen
            for path in current_files():
                mark_seen(path)
        except (OSError, ValueError) as exc:
            return _denied(refusal.stale("APPROVAL_FILE_CHANGED", str(exc)), tool_name=eff_name)
        from openprogram.runtime.permissions.approvals.file_state import file_scope
        from openprogram.runtime.permissions.execution import mark_started
        await mark_started()
        from openprogram.runtime.permissions.file_reservations import check_stop
        check_stop(cancel)
        from openprogram.runtime.permissions.recovery import uncertain_notice
        notice = uncertain_notice(req, eff_tool)
        from openprogram.runtime import permission_link
        async with permission_link.recorded_files(eff_tool, eff_args) as files:
            check_stop(cancel)
            with file_scope(), site_rules.decided(asked_sites):
                result = files.result = await orig_execute(call_id, args, cancel, on_update)
        if notice and isinstance(result, AgentToolResult):
            result.content = [TextContent(text=notice), *result.content]
        sandbox = _sandbox_metadata(result)
        if not sandbox or sandbox.get("kind") != "denied":
            return result

        event = {
            "type": "sandbox.violation",
            "data": {
                "session_id": req.session_id,
                "tool": eff_name,
                "args": eff_args,
                "sandbox": sandbox,
            },
        }
        try:
            on_event(event)
        except Exception:
            # Caller-supplied callback: the denial below still reaches the model.
            _log.warning("sandbox violation event not delivered for session %s", req.session_id, exc_info=True)

        # The denial text tells the model to call again with
        # sandbox_permissions="require_escalated". Asking here, after the
        # command ran, cannot work: approvals are published at the Agent
        # safe point, before any effect starts.
        return result

    async def _escalate_then_run(call_id, args, cancel, on_update, *, esc_name: str = name, esc_args: dict | None = None):
        """Run one command outside the sandbox the model asked to leave."""
        target_args = args if esc_args is None else esc_args
        if req.permission_mode != "bypass":
            if not can_approve(req):
                if getattr(req, "run_note", None):
                    return _denied(refusal.non_interactive(
                        esc_name, target_args, layer="sandbox", wanted="SANDBOX_ESCALATION"), tool_name=esc_name)
                if req.source == "agent_spawn":
                    return _denied(refusal.helper_cannot_ask(
                        esc_name, target_args, layer="sandbox", wanted="SANDBOX_ESCALATION", mode=req.permission_mode),
                        tool_name=esc_name)
                return _denied(refusal.no_one_to_approve(
                    esc_name, target_args, source=req.source, mode=req.permission_mode,
                    wanted="SANDBOX_ESCALATION", layer="sandbox"), tool_name=esc_name)
            if not _escalation_granted_for(req, target_args):
                approved, reason, scope = await await_user_approval(
                    req=req, tool_name=f"{esc_name}:{ESCALATION_SUFFIX}",
                    args=_escalation_args(target_args), on_event=on_event, tool_call_id=str(call_id),
                )
                if not approved:
                    note = reason.strip() if isinstance(reason, UserDeclineReason) else None
                    return _denied(refusal.escalation_declined(esc_name, target_args, note), tool_name=esc_name)
                if scope == "session":
                    for target_sid in _approval_sessions(req):
                        _grant_escalation(target_sid, target_args)
        from openprogram.host.sandbox import escalated_policy
        with escalated_policy():
            return await _run_original(call_id, args, cancel, on_update)

    async def _approve_then_run(call_id, args, cancel, on_update, *, layer="mode", code=""):
        _eff_tool, eff_name, eff_args, _other = _effective(args)
        if not can_approve(req):
            return _denied(refusal.local_owner_required(eff_name, eff_args), tool_name=eff_name)
        approval_args = args
        if (retry_info := _self_update_retry_args(name, args)) is not None:
            retry_args, held_in = retry_info
            from openprogram.runtime import maintenance
            try:
                preview = maintenance.approval_preview(
                    retry_args.get("update_id"), retry_args.get("candidate_sha"), req
                )
            except Exception as exc:
                return _denied(refusal.stale("SELF_UPDATE_RETRY_INVALID", str(exc)), tool_name=eff_name)
            approval_args = _with_retry_preview(args, retry_args, held_in, preview)
        approved, reason, scope = await await_user_approval(
            req=req, tool_name=name, args=approval_args, on_event=on_event,
            tool_call_id=str(call_id))
        if not approved:
            if isinstance(reason, str) and reason.strip() and not isinstance(reason, UserDeclineReason):
                return _denied(refusal.stale("APPROVAL_DENIED", reason.strip()), tool_name=eff_name)
            note = reason.strip() if isinstance(reason, UserDeclineReason) else None
            return _denied(refusal.declined(eff_name, eff_args, layer=layer, note=note), tool_name=eff_name)
        # Each of them was on the card: ``await_user_approval`` has compared them.
        asked_sites = _asked_sites(req, name, args)
        rules = [] if scope == "once" else (
            _site_conversation_rules(req, name, args, asked_sites)
            if asked_sites and code == "SITE_ASK" else _rules_on_the_card(req, name, args))
        if not save_allow_rules(_approval_sessions(req), rules, scope):
            return _denied(refusal.stale("APPROVAL_RULE_SAVE_FAILED",
                                         "Could not save the approval rule, so the operation was not executed. Ask again."),
                           tool_name=eff_name)
        prepared = prepared_by_call.get(str(call_id))
        if (_fallback(call_id, args) or _auto_asked(call_id, args)) and prepared is not None and prepared.history is not None:
            prepared.history.record(blocked=False, reason="owner approved operation",
                               code="AUTO_OWNER_APPROVED", approved=True)
        return await _run_original(call_id, args, cancel, on_update, asked_sites=asked_sites)

    async def _decide_then_run(call_id, args, cancel, on_update):
        ckey = str(call_id)
        try:
            eff_tool, eff_name, eff_args, other = _effective(args)
            if other is not None and (unavailable_why := getattr(eff_tool, "_unavailable_reason", None)):
                return refusal.tool_result(refusal.unavailable(eff_name, eff_args, unavailable_why))
            with bind_call_hook_directives(agent_tool, ckey):
                verdict = permission_decision(agent_tool, req, args)
                if verdict.outcome == "deny":
                    return _denied(verdict.refusal, rule=verdict.rule, authority=verdict.authority, tool_name=eff_name)
                if not can_approve(req):
                    from openprogram.host.system_access import missing_access_error
                    missing = missing_access_error(eff_name, eff_args, _access_found)
                    if missing:
                        # Waiting would park this run forever: the wait has no timeout.
                        return _malformed(program_host.host().CallProblem("PERMISSION_MISSING", missing))
                if _escalation_needed(eff_name, eff_args):
                    if req.permission_mode != "bypass" and not _escalation_granted_for(req, eff_args):
                        perm_res = await _run_permission_request_hook(
                            call_id, args, ask_reason="SANDBOX_ESCALATION",
                            eff_tool=eff_tool, eff_name=eff_name, eff_args=eff_args,
                        )
                        if perm_res is not None and perm_res[0] == "deny":
                            return _denied(
                                refusal.hook(eff_name, eff_args, perm_res[1], hook_name=perm_res[2]).refusal,
                                tool_name=eff_name,
                            )
                    if verdict.outcome == "ask" and (
                        req.permission_mode == "bypass" or _escalation_granted_for(req, eff_args)
                    ):
                        perm_res = await _run_permission_request_hook(
                            call_id, args, ask_reason=verdict.code,
                            eff_tool=eff_tool, eff_name=eff_name, eff_args=eff_args,
                        )
                        if perm_res is not None and perm_res[0] == "deny":
                            return _denied(
                                refusal.hook(eff_name, eff_args, perm_res[1], hook_name=perm_res[2]).refusal,
                                tool_name=eff_name,
                            )
                        from openprogram.host.sandbox import escalated_policy
                        with escalated_policy():
                            if perm_res is not None and perm_res[0] == "allow" and verdict.code not in _NON_BYPASSABLE_ASK:
                                return await _run_original(call_id, args, cancel, on_update)
                            return await _approve_then_run(
                                call_id, args, cancel, on_update, layer=verdict.layer, code=verdict.code,
                            )
                    # The escalation card is the one approval: it also covers what
                    # an ordinary "ask" would have asked.
                    return await _escalate_then_run(
                        call_id, args, cancel, on_update, esc_name=eff_name, esc_args=eff_args,
                    )
                if verdict.outcome == "ask":
                    perm_res = await _run_permission_request_hook(
                        call_id, args, ask_reason=verdict.code,
                        eff_tool=eff_tool, eff_name=eff_name, eff_args=eff_args,
                    )
                    if perm_res is not None:
                        if perm_res[0] == "deny":
                            return _denied(
                                refusal.hook(eff_name, eff_args, perm_res[1], hook_name=perm_res[2]).refusal,
                                tool_name=eff_name,
                            )
                        if perm_res[0] == "allow" and verdict.code not in _NON_BYPASSABLE_ASK:
                            return await _run_original(call_id, args, cancel, on_update)
                    return await _approve_then_run(call_id, args, cancel, on_update, layer=verdict.layer, code=verdict.code)
                if verdict.outcome == "auto":
                    prepared = prepared_by_call.get(ckey)
                    if prepared is None or not prepared.matches(call_id, args):
                        await _permission_preflight(call_id, args)
                        prepared = prepared_by_call.get(ckey)
                    if prepared is None or not prepared.matches(call_id, args):
                        return _denied(
                            refusal.stale("PERMISSION_REVIEW_STALE", "The operation changed during review; submit it again."),
                            tool_name=eff_name,
                        )
                    from openprogram.runtime.permissions.approvals.file_state import validate
                    import os
                    from openprogram.state.worktree.context import current_worktree_path
                    if prepared.working_dir != (current_worktree_path() or os.getcwd()):
                        return _denied(
                            refusal.stale("PERMISSION_REVIEW_STALE", "The working directory changed during review; submit the operation again."),
                            tool_name=eff_name,
                        )
                    try:
                        validate(prepared.files)
                    except (OSError, ValueError) as exc:
                        return _denied(refusal.stale("PERMISSION_REVIEW_STALE", str(exc)), tool_name=eff_name)
                    if _fallback(call_id, args) or _auto_asked(call_id, args):
                        ask_code = "AUTO_REFUSAL_FALLBACK" if _fallback(call_id, args) else "AUTO_CLASSIFIER_ASK"
                        perm_res = await _run_permission_request_hook(
                            call_id, args, ask_reason=ask_code,
                            eff_tool=eff_tool, eff_name=eff_name, eff_args=eff_args,
                        )
                        if perm_res is not None:
                            if perm_res[0] == "deny":
                                return _denied(
                                    refusal.hook(eff_name, eff_args, perm_res[1], hook_name=perm_res[2]).refusal,
                                    tool_name=eff_name,
                                )
                            if perm_res[0] == "allow" and ask_code not in _NON_BYPASSABLE_ASK:
                                if prepared.history is not None:
                                    prepared.history.record(
                                        blocked=False,
                                        reason=perm_res[1],
                                        code="AUTO_HOOK_APPROVED",
                                        approved=False,
                                    )
                                return await _run_original(call_id, args, cancel, on_update)
                        if ask_code == "AUTO_REFUSAL_FALLBACK":
                            return await _approve_then_run(call_id, args, cancel, on_update)
                        return await _approve_then_run(call_id, args, cancel, on_update, layer="mode", code="AUTO_CLASSIFIER_ASK")
                    blocked, reason = prepared.verdict
                    if blocked:
                        code = prepared.verdict.code
                        return _denied(refusal.stale(code, f"{reason}; submit the operation again.")
                                       if code == "PERMISSION_REVIEW_STALE"
                                       else refusal.auto(
                                           eff_name,
                                           eff_args,
                                           code,
                                           reason,
                                           standalone_mcp=bool(
                                               getattr(eff_tool, "_openprogram_mcp_standalone", False)
                                           ),
                                       ),
                                       tool_name=eff_name)
                return await _run_original(call_id, args, cancel, on_update)
        finally:
            prepared_by_call.pop(ckey, None)
            perm_hook_by_call.pop(ckey, None)
            clear_call_hook_directives(agent_tool, ckey)

    async def _gated_execute(call_id, args, cancel, on_update):
        problem = program_host.host().call_problem(name, args)
        if problem:
            return _malformed(problem)
        try:
            return await _decide_then_run(call_id, args, cancel, on_update)
        except refusal.Refused as refused:
            _eff_tool, eff_name, _eff_args, _other = _effective(args)
            return _denied(refused.refusal, tool_name=eff_name)

    wrapped = AgentTool(
        name=agent_tool.name,
        description=agent_tool.description,
        parameters=agent_tool.parameters,
        label=getattr(agent_tool, "label", agent_tool.name) or agent_tool.name,
        execute=_gated_execute,
        output_schema=getattr(agent_tool, "output_schema", None),
    )
    # Carry over sidecar flags the dispatcher reads downstream.
    # _is_agent_method in particular is how runtime-block rendering is
    # triggered for LLM-invoked Agent method calls.
    for _attr in (
        "_is_agent_method", "_python_callable", "_method_options", "_dag_expose", "_defer", "_tier", "_program_owner", "_package_owner", "_run_in_worker", "_mcp_server",
        "_mcp_raw_tool_name", "_search_hint", "_may_change_files", "_mcp_pin_sha256",
        "_mcp_instructions", "_mcp_always_load", "_openprogram_caller_trusted", "_source_module",
        "_runtime_implementation", "_requires_approval", "_accept_edits_safe", "_path_params",
        "_openprogram_mcp_standalone", "_sends_on_behalf", "_mcp_annotations",
        "_mcp_prompt_instructions", "_ready_named",
    ):
        setattr(wrapped, _attr, getattr(agent_tool, _attr, None))
    object.__setattr__(wrapped, "_unwrapped_tool", agent_tool)
    object.__setattr__(wrapped, "_permission_managed", True)
    object.__setattr__(wrapped, "_permission_preflight", _permission_preflight)
    object.__setattr__(wrapped, "_interaction_manifest", _interaction_manifest)
    return wrapped


def _asker_metadata(req) -> dict:
    """The sub-agent a card asks for, kept on the wait (``question_frame_data``):
    each surface names it beside the request, so the prompt text stays the
    same whoever asks."""
    from openprogram.runtime.permissions.policy import asks_through_caller
    if not asks_through_caller(req):
        return {}
    route = getattr(req, "asks_through", None) or {}
    out = {"asked_by": str(route.get("label") or ""),
           "asked_for_execution": str(route.get("execution_id") or "")}
    if route.get("session_id") and route.get("session_id") != getattr(req, "session_id", None):
        # Forked into another conversation: the card is shown in the
        # caller's, where the person waits (waits.list_open).
        out["asked_in_session"] = str(route["session_id"])
    return out


def _self_update_retry_args(tool_name: str, args) -> tuple[dict, str | None] | None:
    """When this call (direct or proxied) is a ``self_update`` retry, return ``(retry_args, held_in)``."""
    if not isinstance(args, dict):
        return None
    unwrapped = tool_profiles.unwrap_proxy(tool_name, args)
    if unwrapped is not None:
        _eff_tool, eff_name, eff_args, first_hop = unwrapped
        if eff_name == "self_update" and isinstance(eff_args, dict) and eff_args.get("action") == "retry":
            return eff_args, first_hop.held_in or None
        return None
    if tool_name == "self_update" and args.get("action") == "retry":
        return args, None
    return None


def _self_update_retry(tool_name: str, args) -> bool:
    return _self_update_retry_args(tool_name, args) is not None


def _with_retry_preview(args: dict, retry_args: dict, held_in: str | None, preview: dict) -> dict:
    if held_in:
        return {**args, held_in: {**retry_args, "candidate": preview}}
    return {**args, "candidate": preview}


def _shown_args(tool_name: str, args: dict, req) -> dict:
    """A retry approves a candidate, so its card shows that candidate's paths, tests and budget."""
    found = _self_update_retry_args(tool_name, args)
    if found is None:
        return args
    retry_args, held_in = found
    from openprogram.runtime import maintenance
    try:
        preview = maintenance.approval_preview(retry_args.get("update_id"), retry_args.get("candidate_sha"), req)
    except Exception:
        # Execution rechecks the candidate and refuses it with the reason.
        return args
    return _with_retry_preview(args, retry_args, held_in, preview)


def _json_form(value):
    """Compare an approval as stored: the wait keeps JSON, the live call may hold tuples."""
    import json
    return json.loads(json.dumps(value, default=str))


def _asked_sites(req, name: str, args) -> list[tuple[str, str]]:
    """The websites this call is asked about, each with why. A call that runs another tool touches that one's."""
    calls: list[tuple[str, Any]] = [(name, args)]
    for other, step_args in tool_profiles.named_call_steps(name, args):
        calls.append((other.tool.name, step_args))
    rules, session_id = getattr(req, "permission_rules", None), getattr(req, "session_id", None)
    return list(dict.fromkeys(item for called, given in calls
                              for item in site_rules.questions(called, given, rules, session_id)))


def _site_conversation_rules(req, name: str, args, asked_sites: list[tuple[str, str]]) -> list[str]:
    """Build session-scoped ``domain:`` allow rules named for the tool that asked about each site."""
    rules, session_id = getattr(req, "permission_rules", None), getattr(req, "session_id", None)
    unwrapped = tool_profiles.unwrap_proxy(name, args)
    base_name = unwrapped[1] if unwrapped is not None else name
    base_args = unwrapped[2] if unwrapped is not None else args
    calls: list[tuple[str, Any]] = [(base_name, base_args)]
    for other, step_args in tool_profiles.named_call_steps(base_name, base_args):
        calls.append((other.tool.name, step_args))
    owner_by_item: dict[tuple[str, str], str] = {}
    for called, given in calls:
        for item in site_rules.questions(called, given, rules, session_id):
            owner_by_item.setdefault(item, called)
    return list(dict.fromkeys(
        site_rules.conversation_rule(owner_by_item.get((host, why), base_name), host, why)
        for host, why in asked_sites
    ))


def _rules_on_the_card(req, name: str, args: dict) -> list[str]:
    """The rules the answered card named. A card opened by an earlier version named none; they are made now."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.waits import DurableWaitStore
    from openprogram.runtime.permissions.session_facts import facts
    wait_id = facts().preapproved_wait_id()
    wait = DurableWaitStore(default_store()).get_wait(wait_id) if wait_id else None
    named = wait.request.get("kept_rules") if wait is not None else None
    return kept_rules(name, args, getattr(req, "permission_rules", None)) if named is None else list(named)


class UserDeclineReason(str):
    """What the user typed when declining, as opposed to a system refusal."""


async def await_user_approval(
    *,
    req: "TurnRequest",
    tool_name: str,
    args: dict,
    on_event: EventCallback,
    tool_call_id: str | None = None,
) -> tuple[bool, "str | None", str]:
    """Consume the resolved approval wait selected by the Agent safe point.
    返回 (approved, reason, scope)：approved=是否放行；reason=拒绝理由（可为 None）；
    scope ∈ {"once","session","always"}——"总是允许"经 canonical
    wait answer command 的 scope 字段带回。

    审批等待由 Agent safe-point handoff 预先发布，答案通过 canonical
    ``execution.wait.answer`` / ``execution.wait.decline`` command 写入 durable
    execution state；此函数只读取该结果，不创建第二个本地审批状态。
    答案就是等待的状态：RESOLVED 是同意（写入时只接受明确的同意），其余都不是。
    """
    from openprogram.runtime.permissions.session_facts import facts
    preapproved_wait_id = facts().preapproved_wait_id()
    if preapproved_wait_id:
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.waits import DurableWaitStore, WaitStatus

        wait = DurableWaitStore(default_store()).get_wait(preapproved_wait_id)
        if wait is None or wait.kind != "approval":
            raise RuntimeError("preapproved wait is unavailable")
        execution = default_store().get_execution(wait.execution_id)
        current_execution = facts().current_execution_id()
        if (execution is None or execution.session_id != req.session_id
                or wait.request.get("tool") != tool_name
                or _json_form(wait.request.get("shown_args", wait.request.get("args"))) != _json_form(args)
                or (current_execution and current_execution != wait.execution_id)
                or (tool_call_id and wait.request.get("tool_call_id") != tool_call_id)):
            return False, "approval does not authorize this operation", "once"
        if wait.request.get("approval_reason") in {"AUTO_REFUSAL_FALLBACK", "AUTO_CLASSIFIER_ASK"}:
            import os
            from openprogram.state.worktree.context import current_worktree_path
            if (wait.request.get("permission_version", 0) != getattr(req, "_permission_version", 0)
                    or wait.request.get("working_dir") != (current_worktree_path() or os.getcwd())):
                return False, "permission or working directory changed after this approval", "once"
        if wait.status is WaitStatus.RESOLVED:
            from openprogram.runtime.permissions.approvals.file_state import validate
            checked_tools = set(tool_profiles.call_names(tool_name, args))
            if wait.request.get("runs"):
                checked_tools.add(str(wait.request["runs"]))
            if checked_tools & {"edit", "write", "apply_patch"} and "file_preconditions" not in wait.request:
                return False, "This file approval has no saved file state. Read the current file and request a new approval.", "once"
            try:
                validate(dict(wait.request.get("file_preconditions") or {}))
            except (OSError, ValueError) as exc:
                return False, str(exc), "once"
            # The user or a redirect can have taken the tab to another site while the card was shown.
            on_card = [tuple(item) for item in wait.request.get("asked_sites") or ()]
            if moved := site_rules.not_answered(_asked_sites(req, tool_name, args), site_rules.answered_by(on_card)):
                return False, (f"the call now touches {', '.join(host for host, _ in moved)}, which the user was not "
                               "asked about; repeat it and they are asked"), "once"
            return True, None, wait.answer["scope"]
        if wait.status is WaitStatus.DECLINED and isinstance(wait.answer, str) and wait.answer.strip():
            return False, UserDeclineReason(wait.answer.strip()), "once"
        if wait.status in {WaitStatus.DECLINED, WaitStatus.EXPIRED, WaitStatus.CANCELLED}:
            return False, None, "once"
        raise RuntimeError("approval continuation has no durable outcome")

    raise RuntimeError(
        "tool approval requires a pre-dispatch durable wait safe point"
    )
