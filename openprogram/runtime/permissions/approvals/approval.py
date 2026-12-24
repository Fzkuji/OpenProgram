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
from openprogram.runtime.permissions.identity import RISKY_TOOLS, page_script
from openprogram.runtime.permissions.policy import can_approve, one_shot_approval, permission_decision

EventCallback = Callable[[dict], None]


def _persist_always_allow_rule(session_id: str, tool_name: str, args: dict) -> bool:
    """把 "总是允许" 写成一条精确操作规则，落到**项目**层
    （<project>/.openprogram/settings.json 的 permission_rules.allow）。
    规则跟项目走——切会话仍生效、长期记住。见 docs/reference/design/runtime/security/permission-decision.html。"""
    if not session_id:
        return False
    try:
        from openprogram.runtime.permissions.rule import (
            exact_rule_for_call, rule_to_string,
        )
        from openprogram.state.store.project import project_store as _projects
        value = exact_rule_for_call(tool_name, args)
        if value is None:
            return False
        serialized = rule_to_string(value)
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


# Tools whose approval card offers "allow for this conversation": the grant
# is written as a session-layer rule, so it ends with the conversation.
_SESSION_SCOPE_TOOLS = {"computer_use"}


def _persist_session_allow_rule(session_id: str, tool_name: str, args: dict) -> bool:
    """Write "allow for this conversation" as an exact rule in the session layer."""
    try:
        from openprogram.runtime.permissions.rule import exact_rule_for_call, rule_to_string
        value = exact_rule_for_call(tool_name, args)
    except Exception:
        return False
    return value is not None and _persist_session_rule(session_id, rule_to_string(value))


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



# Tools that take sandbox_permissions="require_escalated": the model asks to
# leave the sandbox before the command runs, as Codex does, and the approval
# is published at the Agent safe point like any other.
ESCALATION_TOOLS = frozenset({"bash"})
ESCALATION_SUFFIX = "sandbox-escalation"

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

    if _live:
        from openprogram.runtime.permissions import wrap_live_permission
        return wrap_live_permission(agent_tool, req, on_event)

    orig_execute = agent_tool.execute
    name = agent_tool.name
    prepared_by_call: OrderedDict[str, Any] = OrderedDict()

    async def _permission_preflight(call_id, args, *, operation_id=None):
        ckey = str(call_id)
        if program_host.host().call_problem(name, args):
            prepared_by_call.pop(ckey, None)
            return
        from openprogram.runtime.permissions.auto_mode.auto_review import prepare_review
        review = await prepare_review(agent_tool, req, call_id, args, operation_id=operation_id)
        prepared_by_call[ckey] = review
        prepared_by_call.move_to_end(ckey)
        while len(prepared_by_call) > 256:
            prepared_by_call.popitem(last=False)

    def _fallback(call_id, args):
        prepared = prepared_by_call.get(str(call_id))
        return bool(prepared is not None and prepared.matches(call_id, args)
                    and prepared.verdict.code == "AUTO_CLASSIFIER_DENY"
                    and prepared.record and prepared.record["fallback"] and can_approve(req))

    def _interaction_manifest(call_id: str, args: dict) -> dict | None:
        """Describe an approval before the Agent loop dispatches its effect."""
        if program_host.host().call_problem(name, args):
            return None
        verdict = permission_decision(agent_tool, req, args)
        decision, reason = verdict.outcome, verdict.code
        if (decision != "deny" and req.permission_mode != "bypass"
                and _escalation_needed(name, args)
                and not _escalation_granted_for(req, args)
                and can_approve(req)):
            return _escalation_manifest(call_id, args)
        if decision != "deny" and can_approve(req):
            # Without someone to grant it, execution says what is missing instead of waiting.
            from openprogram.host.system_access import access_manifest_for_tool
            access = access_manifest_for_tool(name, args, _access_found)
            if access is not None:
                return access
        if decision == "allow":
            # A tool that shows the user a card of its own (``ask_user_question``)
            # describes it in its profile.
            asking = tool_profiles.profile(name)
            if asking is not None and asking.interaction_manifest is not None:
                return asking.interaction_manifest(args)
        if decision == "auto" and _fallback(call_id, args):
            decision, reason = "ask", "AUTO_REFUSAL_FALLBACK"
        if decision != "ask":
            return None
        from openprogram.state.worktree.context import current_worktree_path
        import os
        from openprogram.runtime.permissions.rule import exact_rule_for_call
        scopes = ["once"]
        asked_sites = _asked_sites(req, name, args)
        if asked_sites and reason == "SITE_ASK":
            # A yes to a website: for this call, or for that site in this conversation.
            scopes.append("session")
        elif reason != "AUTO_REFUSAL_FALLBACK" and not one_shot_approval(name, args) and exact_rule_for_call(name, args) is not None:
            if name in _SESSION_SCOPE_TOOLS:
                scopes.append("session")
            scopes.append("always")
        shown = _shown_args(name, args, req)
        detail = _approval_detail(name, shown)
        warning = site_rules.card_text(asked_sites) or _no_sandbox_warning(name)
        if warning:
            # The terminal UI and the chat channels show only the detail; the
            # web card shows the reason above the arguments instead.
            detail = f"{warning}\n\n{detail}"
        return {
            "kind": "approval",
            "prompt": f"允许执行 {tool_profiles.call_names(name, args)[-1]}？",
            "options": ["允许", "拒绝"],
            "allow_custom": False,
            "detail": detail,
            "request_metadata": {
                "tool": name, "args": args, "tool_call_id": str(call_id),
                **({"shown_args": shown} if shown is not args else {}),
                **_asker_metadata(req),
                "risk_level": _risk_level(name, args),
                "approval_reason": reason,
                **({"reason": warning} if warning else {}),
                **({"asked_sites": asked_sites} if asked_sites else {}),
                "allowed_scopes": scopes,
                "permission_version": getattr(req, "_permission_version", 0),
                "file_preconditions": capture_file_state(name, args),
                "accept_edits_safe": bool(getattr(agent_tool, "_accept_edits_safe", False)),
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

    def _escalation_manifest(call_id: str, args: dict) -> dict:
        from openprogram.state.worktree.context import current_worktree_path
        import os
        shown = _escalation_args(args)
        justification = str(args.get("justification") or "").strip()
        detail = _approval_detail(name, {"command": args.get("command"), "workdir": args.get("workdir")})
        if justification:
            detail = f"{justification}\n\n{detail}"
        scopes = ["once", "session"]
        return {
            "kind": "approval",
            "prompt": f"允许 {name} 在沙箱外执行？",
            "options": ["允许", "拒绝"],
            "allow_custom": False,
            "detail": detail,
            "request_metadata": {
                "tool": f"{name}:{ESCALATION_SUFFIX}", "args": shown, "tool_call_id": str(call_id),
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

    def _denied(item, *, rule=None, authority=None) -> "AgentToolResult":
        """The denied result of a refusal; every denied tool result comes from here."""
        from openprogram.runtime.permissions.execution import mark_refused
        mark_refused(item.code)
        if isinstance(item, refusal.Refusal):
            from openprogram.runtime.permissions.audit import log_permission_denied
            log_permission_denied(
                getattr(req, "session_id", "") or "",
                name,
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

        # A user may take time to answer. Acquire only once the call is allowed,
        # then recheck the files the approval pinned under that reservation.
        async with reserve(current_execution.get() or object(), agent_tool, args, cancel):
            return await _run_approved(call_id, args, cancel, on_update, asked_sites)

    async def _run_approved(call_id, args, cancel, on_update, asked_sites):
        try:
            from openprogram.runtime.permissions.approvals.file_state import check_current, current_files
            check_current()
            # Restored approvals retain a durable baseline across worker restarts.
            from openprogram.state.store.snapshot.read_tracking import mark_seen
            for path in current_files():
                mark_seen(path)
        except (OSError, ValueError) as exc:
            return _denied(refusal.stale("APPROVAL_FILE_CHANGED", str(exc)))
        from openprogram.runtime.permissions.approvals.file_state import file_scope
        from openprogram.runtime.permissions.execution import mark_started
        await mark_started()
        from openprogram.runtime.permissions.file_reservations import check_stop
        check_stop(cancel)
        from openprogram.runtime.permissions.recovery import uncertain_notice
        notice = uncertain_notice(req, agent_tool)
        from openprogram.runtime import permission_link
        async with permission_link.recorded_files(agent_tool, args) as files:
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
                "tool": name,
                "args": args,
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

    async def _escalate_then_run(call_id, args, cancel, on_update):
        """Run one command outside the sandbox the model asked to leave."""
        if req.permission_mode != "bypass":
            if not can_approve(req):
                if getattr(req, "run_note", None):
                    return _denied(refusal.non_interactive(
                        name, args, layer="sandbox", wanted="SANDBOX_ESCALATION"))
                if req.source == "agent_spawn":
                    return _denied(refusal.helper_cannot_ask(
                        name, args, layer="sandbox", wanted="SANDBOX_ESCALATION", mode=req.permission_mode))
                return _denied(refusal.no_one_to_approve(
                    name, args, source=req.source, mode=req.permission_mode,
                    wanted="SANDBOX_ESCALATION", layer="sandbox"))
            if not _escalation_granted_for(req, args):
                approved, reason, scope = await await_user_approval(
                    req=req, tool_name=f"{name}:{ESCALATION_SUFFIX}",
                    args=_escalation_args(args), on_event=on_event, tool_call_id=str(call_id),
                )
                if not approved:
                    note = reason.strip() if isinstance(reason, UserDeclineReason) else None
                    return _denied(refusal.escalation_declined(name, args, note))
                if scope == "session":
                    for target_sid in _approval_sessions(req):
                        _grant_escalation(target_sid, args)
        from openprogram.host.sandbox import escalated_policy
        with escalated_policy():
            return await _run_original(call_id, args, cancel, on_update)

    async def _approve_then_run(call_id, args, cancel, on_update, *, layer="mode", code=""):
        if not can_approve(req):
            return _denied(refusal.local_owner_required(name, args))
        approval_args = args
        if _self_update_retry(name, args):
            from openprogram.runtime import maintenance
            try:
                preview = maintenance.approval_preview(args.get("update_id"), args.get("candidate_sha"), req)
            except Exception as exc:
                return _denied(refusal.stale("SELF_UPDATE_RETRY_INVALID", str(exc)))
            approval_args = {**args, "candidate": preview}
        approved, reason, scope = await await_user_approval(
            req=req, tool_name=name, args=approval_args, on_event=on_event,
            tool_call_id=str(call_id))
        if not approved:
            if isinstance(reason, str) and reason.strip() and not isinstance(reason, UserDeclineReason):
                return _denied(refusal.stale("APPROVAL_DENIED", reason.strip()))
            note = reason.strip() if isinstance(reason, UserDeclineReason) else None
            return _denied(refusal.declined(name, args, layer=layer, note=note))
        if scope == "always" and not one_shot_approval(name, args):
            targets = _approval_sessions(req)
            if not targets or not all(_persist_always_allow_rule(target_sid, name, args) for target_sid in targets):
                return _denied(refusal.stale("APPROVAL_RULE_SAVE_FAILED",
                                             "Could not save the project approval rule, so the operation was not executed. Ask again."))
        # Each of them was on the card: ``await_user_approval`` has compared them.
        asked_sites = _asked_sites(req, name, args)
        if asked_sites and scope == "session" and code == "SITE_ASK":
            targets = _approval_sessions(req)
            if not targets or not all(_persist_session_rule(sid, site_rules.conversation_rule(name, host, why))
                                      for sid in targets for host, why in asked_sites):
                return _denied(refusal.stale("APPROVAL_RULE_SAVE_FAILED",
                                             "Could not save the conversation approval rule, so the operation was not executed. Ask again."))
        elif scope == "session" and name in _SESSION_SCOPE_TOOLS and code != "SITE_ASK":
            targets = _approval_sessions(req)
            if not targets or not all(_persist_session_allow_rule(target_sid, name, args) for target_sid in targets):
                return _denied(refusal.stale("APPROVAL_RULE_SAVE_FAILED",
                                             "Could not save the conversation approval rule, so the operation was not executed. Ask again."))
        prepared = prepared_by_call.get(str(call_id))
        if _fallback(call_id, args) and prepared is not None and prepared.history is not None:
            prepared.history.record(blocked=False, reason="owner approved operation",
                               code="AUTO_OWNER_APPROVED", approved=True)
        return await _run_original(call_id, args, cancel, on_update, asked_sites=asked_sites)

    async def _decide_then_run(call_id, args, cancel, on_update):
        ckey = str(call_id)
        try:
            verdict = permission_decision(agent_tool, req, args)
            if verdict.outcome == "deny":
                return _denied(verdict.refusal, rule=verdict.rule, authority=verdict.authority)
            if not can_approve(req):
                from openprogram.host.system_access import missing_access_error
                missing = missing_access_error(name, args, _access_found)
                if missing:
                    # Waiting would park this run forever: the wait has no timeout.
                    return _malformed(program_host.host().CallProblem("PERMISSION_MISSING", missing))
            if _escalation_needed(name, args):
                # The escalation card is the one approval: it also covers what
                # an ordinary "ask" would have asked.
                return await _escalate_then_run(call_id, args, cancel, on_update)
            if verdict.outcome == "ask":
                return await _approve_then_run(call_id, args, cancel, on_update, layer=verdict.layer, code=verdict.code)
            if verdict.outcome == "auto":
                prepared = prepared_by_call.get(ckey)
                if prepared is None or not prepared.matches(call_id, args):
                    await _permission_preflight(call_id, args)
                    prepared = prepared_by_call.get(ckey)
                if prepared is None or not prepared.matches(call_id, args):
                    return _denied(refusal.stale("PERMISSION_REVIEW_STALE", "The operation changed during review; submit it again."))
                from openprogram.runtime.permissions.approvals.file_state import validate
                import os
                from openprogram.state.worktree.context import current_worktree_path
                if prepared.working_dir != (current_worktree_path() or os.getcwd()):
                    return _denied(refusal.stale("PERMISSION_REVIEW_STALE", "The working directory changed during review; submit the operation again."))
                try:
                    validate(prepared.files)
                except (OSError, ValueError) as exc:
                    return _denied(refusal.stale("PERMISSION_REVIEW_STALE", str(exc)))
                if _fallback(call_id, args):
                    return await _approve_then_run(call_id, args, cancel, on_update)
                blocked, reason = prepared.verdict
                if blocked:
                    code = prepared.verdict.code
                    return _denied(refusal.stale(code, f"{reason}; submit the operation again.")
                                   if code == "PERMISSION_REVIEW_STALE"
                                   else refusal.auto(
                                       name,
                                       args,
                                       code,
                                       reason,
                                       standalone_mcp=bool(
                                           getattr(agent_tool, "_openprogram_mcp_standalone", False)
                                       ),
                                   ))
            return await _run_original(call_id, args, cancel, on_update)
        finally:
            prepared_by_call.pop(ckey, None)

    async def _gated_execute(call_id, args, cancel, on_update):
        problem = program_host.host().call_problem(name, args)
        if problem:
            return _malformed(problem)
        try:
            return await _decide_then_run(call_id, args, cancel, on_update)
        except refusal.Refused as refused:
            return _denied(refused.refusal)

    wrapped = AgentTool(
        name=agent_tool.name,
        description=agent_tool.description,
        parameters=agent_tool.parameters,
        label=getattr(agent_tool, "label", agent_tool.name) or agent_tool.name,
        execute=_gated_execute,
    )
    # Carry over sidecar flags the dispatcher reads downstream.
    # _is_agent_method in particular is how runtime-block rendering is
    # triggered for LLM-invoked Agent method calls.
    for _attr in (
        "_is_agent_method", "_python_callable", "_method_options", "_dag_expose", "_defer", "_tier", "_program_owner", "_package_owner", "_run_in_worker", "_mcp_server",
        "_runtime_implementation", "_requires_approval", "_accept_edits_safe", "_path_params",
        "_openprogram_mcp_standalone", "_sends_on_behalf", "_mcp_annotations",
        "_mcp_prompt_instructions",
    ):
        setattr(wrapped, _attr, getattr(agent_tool, _attr, None))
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


def _risk_level(tool_name: str, args: dict) -> str:
    """审批卡片的危险分级 "low"|"medium"|"high"，驱动前端高亮。"""
    from openprogram.runtime.permissions.auto_mode.risk_tier import assess_tool_risk

    tier = assess_tool_risk(tool_name, args).tier
    return "high" if tier in {"high", "critical"} else tier


def _self_update_retry(tool_name: str, args) -> bool:
    return tool_name == "self_update" and isinstance(args, dict) and args.get("action") == "retry"


def _shown_args(tool_name: str, args: dict, req) -> dict:
    """A retry approves a candidate, so its card shows that candidate's paths, tests and budget."""
    if not _self_update_retry(tool_name, args):
        return args
    from openprogram.runtime import maintenance
    try:
        return {**args, "candidate": maintenance.approval_preview(args.get("update_id"), args.get("candidate_sha"), req)}
    except Exception:
        # Execution rechecks the candidate and refuses it with the reason.
        return args


def _json_form(value):
    """Compare an approval as stored: the wait keeps JSON, the live call may hold tuples."""
    import json
    return json.loads(json.dumps(value, default=str))


def _asked_sites(req, name: str, args) -> list[tuple[str, str]]:
    """The websites this call is asked about, each with why. A call that runs another tool touches that one's."""
    calls = [(name, args)]
    if (other := tool_profiles.named_call(name, args)) is not None:
        held = args.get(other.held_in)
        calls.append((other.tool.name, {**other.arguments, **held} if isinstance(held, dict) else other.arguments))
    rules, session_id = getattr(req, "permission_rules", None), getattr(req, "session_id", None)
    return list(dict.fromkeys(item for called, given in calls
                              for item in site_rules.questions(called, given, rules, session_id)))


def _no_sandbox_warning(tool_name: str) -> str:
    """What the card says above code that nothing holds on this computer, or an empty string."""
    if tool_name != "ptc_execute":
        return ""
    from openprogram.host.sandbox import code_isolation
    if code_isolation() != "host":
        return ""
    return ("There is no sandbox for this code here: it runs with all your permissions.\n"
            "这里没有沙箱：这段代码以你的全部权限运行。")


def _approval_detail(tool_name: str, args: dict) -> str:
    """批准卡片的危险摘要：工具名 + 参数全文（超长截断，首尾保留）。
    第一版不做危险 token 高亮（docs/reference/design/ui/composer/composer-interaction-modes.html 决策）。"""
    try:
        import json
        body = json.dumps(args, ensure_ascii=False, indent=2) if args else ""
    except Exception:
        body = str(args)
    if (len(body) > 2000 and tool_name != "self_update"
            and not one_shot_approval(tool_name, args) and not page_script(tool_name, args)):
        body = body[:1200] + "\n…（已截断）…\n" + body[-600:]
    return f"{tool_name}\n{body}".rstrip()


class UserDeclineReason(str):
    """What the user typed when declining, as opposed to a system refusal."""


async def await_user_approval(
    *,
    req: "TurnRequest",
    tool_name: str,
    args: dict,
    on_event: EventCallback,
    timeout: float = 300.0,
    tool_call_id: str | None = None,
) -> tuple[bool, "str | None", str]:
    """Consume the resolved approval wait selected by the Agent safe point.
    返回 (approved, reason, scope)：approved=是否放行；reason=拒绝理由（可为 None）；
    scope ∈ {"once","session","always","always_path"}——"总是允许"经 canonical
    wait answer command 的 scope 字段带回。

    审批等待由 Agent safe-point handoff 预先发布，答案通过 canonical
    ``execution.wait.answer`` / ``execution.wait.decline`` command 写入 durable
    execution state；此函数只读取该结果，不创建第二个本地审批状态。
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
        if wait.request.get("approval_reason") == "AUTO_REFUSAL_FALLBACK":
            import os
            from openprogram.state.worktree.context import current_worktree_path
            if (wait.request.get("permission_version", 0) != getattr(req, "_permission_version", 0)
                    or wait.request.get("working_dir") != (current_worktree_path() or os.getcwd())):
                return False, "permission or working directory changed after this approval", "once"
        if wait.status is WaitStatus.RESOLVED:
            from openprogram.runtime.permissions.approvals.file_state import validate
            if tool_name in {"edit", "write", "apply_patch"} and "file_preconditions" not in wait.request:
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
            value = wait.answer
            answer, scope = (
                (value.get("answer"), value.get("scope", "once"))
                if isinstance(value, dict) else (value, "once")
            )
            allowed = (
                answer.strip() in ("允许", "approve", "yes", "y", "true", "ok", "是")
                if isinstance(answer, str) else bool(answer)
            )
            return allowed, None, (
                scope if scope in ("once", "session", "always", "always_path") else "once"
            )
        if wait.status is WaitStatus.DECLINED and isinstance(wait.answer, str) and wait.answer.strip():
            return False, UserDeclineReason(wait.answer.strip()), "once"
        if wait.status in {WaitStatus.DECLINED, WaitStatus.EXPIRED, WaitStatus.CANCELLED}:
            return False, None, "once"
        raise RuntimeError("approval continuation has no durable outcome")

    raise RuntimeError(
        "tool approval requires a pre-dispatch durable wait safe point"
    )
