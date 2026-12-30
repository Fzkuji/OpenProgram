"""Live operation snapshots and canonical approval-wait reconciliation."""
from __future__ import annotations

from collections import OrderedDict
import copy
import dataclasses
import os

from openprogram.runtime.permissions import tool_profiles
from openprogram.runtime.permissions.state import one_reading, permission_state, read_once
from openprogram.state.worktree.context import current_worktree_path


def _merge_helper_rules(base_rules, *live_sets, own_allow=None):
    """Combine live session/project rules with a foreground helper's frozen Agent bounds."""
    from openprogram.runtime.permissions.modes import PermissionRules
    allow: list[str] = []
    deny: list[str] = list(getattr(base_rules, "deny", None) or (
        base_rules.get("deny") if isinstance(base_rules, dict) else ()
    ) or ())
    ask: list[str] = list(getattr(base_rules, "ask", None) or (
        base_rules.get("ask") if isinstance(base_rules, dict) else ()
    ) or ())
    for rules in live_sets:
        if rules is None:
            continue
        for r in getattr(rules, "allow", None) or ():
            if r and r not in allow:
                allow.append(r)
        for r in getattr(rules, "deny", None) or ():
            if r and r not in deny:
                deny.append(r)
        for r in getattr(rules, "ask", None) or ():
            if r and r not in ask:
                ask.append(r)
    if own_allow is not None:
        wanted = set(own_allow)
        allow = [r for r in allow if r in wanted]
    return PermissionRules(allow=allow, deny=deny, ask=ask)


def current_permission_request(request):
    """Snapshot the live override only for its authenticated local owner.

    Asked again at every operation, and read again each time: a mode or rule
    changed meanwhile, here or by another process, decides the next one.
    """
    with one_reading():
        return copy.copy(read_once(("request", id(request)), lambda: _current_permission_request(request)))


def _current_permission_request(request):
    from openprogram.runtime.permissions.policy import asks_through_caller
    from openprogram.runtime.permissions.rule import load_merged_rules

    req = copy.copy(request)
    if asks_through_caller(req) and getattr(req, "authority_tier", None) == "owner":
        route = getattr(req, "asks_through", None) or {}
        caller_sid = str(route.get("session_id") or "").strip()
        if not caller_sid:
            return req
        state = permission_state(caller_sid)
        if state.get("principal_id") == getattr(req, "principal_id", None):
            turn_settings = getattr(req, "turn_settings", None)
            sources = turn_settings.get("sources") if isinstance(turn_settings, dict) else None
            if isinstance(sources, dict) and sources.get("permission_mode") == "agent":
                from openprogram.runtime.permissions.delegation import stricter_mode
                req.permission_mode = stricter_mode(state["mode"], req.permission_mode) or state["mode"]
            else:
                req.permission_mode = state["mode"]
            req._permission_version = state["version"]
        caller_rules = load_merged_rules(caller_sid)
        target_sid = getattr(req, "session_id", None)
        target_rules = load_merged_rules(target_sid) if target_sid and target_sid != caller_sid else None
        profile = getattr(req, "profile_snapshot", None)
        own_perms = profile.get("permissions") if isinstance(profile, dict) and isinstance(profile.get("permissions"), dict) else None
        own_allow = own_perms.get("allow") if isinstance(own_perms, dict) and "allow" in own_perms else None
        req.permission_rules = copy.deepcopy(
            _merge_helper_rules(getattr(req, "permission_rules", None), caller_rules, target_rules, own_allow=own_allow)
        )
        return req
    if req.source not in {"web", "tui", "acp"} or req.authority_tier != "owner" or req.interaction != "interactive":
        return req
    branch = getattr(req, "branch_id", None)
    branch_args = {"branch_id": branch} if branch else {}
    state = permission_state(req.session_id, **branch_args)
    if state.get("principal_id") == req.principal_id:
        req.permission_mode = state["mode"]
        req._permission_version = state["version"]
    # Project rule edits apply at the next operation boundary, including
    # revocations made in History while this owner turn is running.
    req.permission_rules = load_merged_rules(req.session_id, **branch_args)
    req.permission_rules = copy.deepcopy(req.permission_rules)
    return req


def policy_changed(before, after, name: str, args: dict) -> bool:
    """Whether the policy that decides a call of ``name`` differs between two requests.

    Mode and version decide every call; of the rules, only those naming this
    call or one it amounts to do. A rule added or removed for another tool meanwhile (an agent
    started with a computer_use grant takes it back when it ends) leaves
    the call's decision as reviewed.
    """
    from openprogram.runtime.permissions.policy import judged_names, rules_for_tool
    if any(getattr(before, key, None) != getattr(after, key, None) for key in ("permission_mode", "_permission_version")):
        return True
    return any(rules_for_tool(getattr(before, "permission_rules", None), tool)
               != rules_for_tool(getattr(after, "permission_rules", None), tool) for tool in judged_names(name, args))


def spawn_permission_snapshot(store, parent, child):
    """Freeze policy only from the exact live, same-principal owner parent.

    Caller-supplied parent IDs, source labels and session settings alone cannot
    confer approval policy. Recovery retains the already admitted input.
    """
    from types import SimpleNamespace
    from openprogram.state.authority import normalize_authority
    from openprogram.runtime.permissions.modes import VALID_PERMISSION, PermissionRules
    from openprogram.runtime.permissions.session_facts import facts

    if (parent is None or child.source != "agent_spawn"
            or facts().current_execution_id() != parent.execution_id
            or facts().current_session_id() != parent.session_id
            or parent.status.value != "running" or parent.current_attempt_id is None
            or (child.caller_session_id or child.parent_session_id) != parent.session_id):
        return None
    payload = store.get_job_agent_input(parent.execution_id)
    if payload is not None:
        values = payload["turn_request"]
    else:
        payload = store.get_agent_turn_input(parent.execution_id)
        if payload is None or payload.get("kind") != "chat":
            return None
        values = payload["request"]
    parent_authority = normalize_authority(values)
    child_authority = normalize_authority(child)
    if (not parent_authority or not child_authority
            or parent_authority.get("authority_tier") != "owner"
            or child_authority.get("authority_tier") != "owner"
            or not parent_authority.get("principal_id")
            or parent_authority["principal_id"] != child_authority.get("principal_id")):
        return None
    request_values = copy.deepcopy(dict(values))
    request_values.setdefault("session_id", parent.session_id)
    request_values.setdefault("interaction", parent_authority.get("interaction"))
    request = current_permission_request(SimpleNamespace(**request_values))
    if request.permission_mode not in VALID_PERMISSION:
        raise ValueError("parent permission mode is invalid")
    rules = getattr(request, "permission_rules", None)
    if isinstance(rules, PermissionRules):
        # The snapshot is persisted in the child's Job input, which is JSON.
        rules = dataclasses.asdict(rules)
    snapshot = {"mode": request.permission_mode, "rules": copy.deepcopy(rules)}
    # The folders and Sandbox the caller's turn runs with travel too, so the
    # sub-agent's own Agent can only narrow them (permissions/delegation.py).
    dirs = values.get("additional_working_dirs")
    if isinstance(dirs, list) and dirs:
        snapshot["additional_working_dirs"] = [str(path) for path in dirs]
    enabled = _caller_sandbox(values, parent.session_id)
    if isinstance(enabled, bool):
        snapshot["sandbox_enabled"] = enabled
    return snapshot


def _caller_sandbox(values, session_id):
    """The Sandbox the caller's stored turn ``values`` run with, or ``None`` (the global default).

    A turn that left it to its project (``None``) is resolved here, against
    the caller's conversation, or a sub-agent in another conversation would
    read that conversation's project instead.
    """
    if not values.get("sandbox_config_frozen"):
        return None
    enabled = values.get("sandbox_enabled")
    if enabled is None:
        # The project's own switch, as session_config.sandbox_override_from_config
        # reads it for a turn that set none; read from the project store here
        # because permissions sit below the conversation package.
        try:
            from openprogram.state.sandbox.settings import MODE_WORKSPACE_WRITE
            from openprogram.state.store.project import project_store
            project = project_store.project_for_session(session_id) or project_store.get_default_project()
            mode = project_store.load_project_settings(project.id).get("sandbox_mode")
            enabled = str(mode).strip().lower() == MODE_WORKSPACE_WRITE if mode else None
        except Exception:  # noqa: BLE001 - no project setting: the global default applies to both
            enabled = None
    return enabled if isinstance(enabled, bool) else None


def _answers_questions(values) -> bool:
    """Whether a person is behind the stored turn ``values`` to answer an approval."""
    route = values.get("asks_through")
    if isinstance(route, dict) and route.get("session_id"):
        return True
    return (values.get("interaction") == "interactive" and values.get("speaker_kind") == "owner"
            and not values.get("detached"))


def spawn_question_route(store, parent, child, snapshot):
    """Where a foreground sub-agent's approval questions are shown, or ``None``.

    A sub-agent its caller waits on (``agent`` in the foreground, forked or
    fresh) in the caller's own conversation asks there, through the
    caller's existing approval card, named after the sub-agent: Claude
    Code's foreground subagents and its fork (``permissionMode: 'bubble'``)
    bubble their prompts up to the leader the same way. A foreground
    sub-agent forked into another conversation (``start_from="SID:MSG"``)
    asks in its caller's conversation too: its card is shown there
    (``asked_in_session``, ``waits.list_open``). Nobody waits on a
    background sub-agent or a delivered message, so those keep ``None`` and
    what would ask is refused at once (``refusal.helper_cannot_ask``).

    Only a caller whose policy froze into ``snapshot`` (the live
    same-principal owner parent) and that can answer itself qualifies.
    """
    if (snapshot is None or parent is None or child.source != "agent_spawn" or not child.wait
            or child.message_origin
            or (child.caller_session_id or child.parent_session_id) != parent.session_id):
        return None
    payload = store.get_job_agent_input(parent.execution_id)
    if payload is not None:
        values = payload["turn_request"]
    else:
        payload = store.get_agent_turn_input(parent.execution_id)
        if payload is None or payload.get("kind") != "chat":
            return None
        values = payload["request"]
    if not _answers_questions(values):
        return None
    label = str(child.label or child.subject or child.agent_id or "helper").strip()[:40]
    return {"session_id": parent.session_id, "execution_id": parent.execution_id, "label": label}


def wrap_live_permission(tool, request, on_event):
    """Pin a decision per operation, without modifying the admission request.

    A safe-point suspension leaves at most one pending wrapper per tool.
    Continuation rebuilds it using the latest confirmed policy.
    """
    from openprogram.runtime.events.hook_protocol import bind_call_hook_directives
    from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
    pending_by_call: OrderedDict[str, tuple] = OrderedDict()
    # The desktop operations whose macOS grants this turn has found: its first
    # application step probes for them, the later ones do not (see
    # system_access.required_access_state).
    access_found: set[str] = set()
    wrapped = copy.copy(tool)

    def _put_pending(ckey: str, entry: tuple) -> None:
        pending_by_call[ckey] = entry
        pending_by_call.move_to_end(ckey)
        while len(pending_by_call) > 256:
            pending_by_call.popitem(last=False)

    async def preflight(call_id, args, *, operation_id=None):
        import copy
        snapshot = copy.deepcopy(current_permission_request(request))
        reviewed_args = copy.deepcopy(args)
        working_dir = current_worktree_path() or os.getcwd()
        inner = wrap_with_approval(tool, snapshot, on_event, _live=False, _access_found=access_found)
        with bind_call_hook_directives(tool, str(call_id)):
            await inner._permission_preflight(call_id, reviewed_args, operation_id=operation_id)
        _put_pending(str(call_id), (call_id, inner, reviewed_args, snapshot, working_dir))

    def manifest(call_id, args):
        ckey = str(call_id)
        pending = pending_by_call.get(ckey)
        if pending is not None and pending[0] == call_id:
            if pending[2] != args:
                return None
            inner = pending[1]
        else:
            snapshot = current_permission_request(request)
            inner = wrap_with_approval(tool, snapshot, on_event, _live=False, _access_found=access_found)
            import copy
            _put_pending(ckey, (call_id, inner, copy.deepcopy(args), snapshot, current_worktree_path() or os.getcwd()))
        with bind_call_hook_directives(tool, ckey):
            return inner._interaction_manifest(call_id, args)

    async def execute(call_id, args, cancel, on_update):
        ckey = str(call_id)
        existing = pending_by_call.get(ckey)
        if existing is None or existing[0] != call_id:
            await preflight(call_id, args)
        operation = pending_by_call.pop(ckey, None)
        with bind_call_hook_directives(tool, ckey):
            if operation is not None and operation[0] == call_id:
                current = current_permission_request(request)
                stale = operation[2] != args or operation[4] != (current_worktree_path() or os.getcwd())
                if not stale and policy_changed(operation[3], current, tool.name, args):
                    # The policy moved while this operation waited (the owner switched
                    # mode during an approval, say). The review stands only where the
                    # policy now allows the call outright; anything else reviews anew.
                    from openprogram.runtime.permissions.policy import permission_decision
                    from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
                    stale = permission_decision(tool, current, args).outcome != "allow"
                    if not stale:
                        operation = (*operation[:1],
                                     wrap_with_approval(tool, current, on_event, _live=False,
                                                        _access_found=access_found),
                                     *operation[2:])
                if stale:
                    from openprogram.runtime.permissions import refusal
                    return refusal.tool_result(refusal.stale(
                        "PERMISSION_REVIEW_STALE", "Permission policy or arguments changed during review; submit a new operation."))
                inner = operation[1]
            return await inner.execute(call_id, args, cancel, on_update)

    def visible():
        from openprogram.runtime import program_host
        current = current_permission_request(request)
        if not epoch_visible():
            return False
        if tool.name == "exit_plan_mode":
            return current.permission_mode == "plan"
        return not (current.permission_mode == "plan"
                    and "plan" in program_host.host().unsafe_in_for(tool.name))

    def epoch_visible():
        """Whether the tool goes in the tools array of a new epoch: every
        call of it refused (a whole-tool deny rule, an identity without its
        capability) leaves it out. The mode does not: plan mode keeps the
        array as it is and refuses the calls (``permission_decision``), as
        Codex does, so entering or leaving it changes no request bytes."""
        from openprogram.runtime.permissions.rule import parse_rule
        from openprogram.runtime.permissions.tool_authority import lacks_static_capability
        current = current_permission_request(request)
        if lacks_static_capability(current, tool.name):
            return False
        rules = getattr(current, "permission_rules", None)
        return not any(rule.tool_name == tool.name and rule.pattern in (None, "")
                       for rule in (parse_rule(raw) for raw in (getattr(rules, "deny", None) or ())))

    wrapped._permission_visible = visible
    wrapped._permission_epoch_visible = epoch_visible
    wrapped._unwrapped_tool = tool
    wrapped._permission_managed = True
    wrapped.execute = execute
    wrapped._permission_preflight = preflight
    wrapped._interaction_manifest = manifest
    return wrapped


async def reconcile_permission_waits(session_id: str, *, service=None, force: bool = False) -> None:
    """Resume every approval the current policy no longer asks about, through canonical wait commands.

    ``force`` re-decides an owner's wait even though the conversation's
    permission version has not moved: the policy changed underneath it, as in
    the one-time open-permissions migration. Only a decision of ``allow``
    resumes such a wait.
    """
    from types import SimpleNamespace
    from openprogram.state.authority import LOCAL_OWNER_SPEAKER
    from openprogram.runtime.permissions.policy import permission_decision
    from openprogram.runtime.permissions.session_facts import facts
    from openprogram.runtime.execution import default_control_service
    from openprogram.runtime.execution.store import ExecutionConflict
    from openprogram.runtime.execution.waits import DurableWaitStore
    from openprogram.state.worktree.context import set_worktree, reset_worktree

    service = service or default_control_service()
    store = service.executions
    for wait in DurableWaitStore(store).list_open(session_id=session_id):
        if wait.kind != "approval":
            continue
        execution = store.get_execution(wait.execution_id)
        if execution is None:
            continue
        turn_input = store.get_agent_turn_input(wait.execution_id)
        job_input = None if turn_input is not None else store.get_job_agent_input(wait.execution_id)
        if turn_input is None and job_input is None:
            continue
        if facts().turn_running(execution.session_id, wait.execution_id):
            # The driver repeats reconciliation after its old frame exits.
            continue
        if turn_input is not None:
            request = facts().turn_request_for(store, execution)
        else:
            from openprogram.runtime.permissions.modes import as_permission_rules
            req_values = copy.deepcopy(dict(job_input.get("turn_request") or {}))
            if isinstance(req_values.get("permission_rules"), dict):
                req_values["permission_rules"] = as_permission_rules(req_values["permission_rules"])
            asked_in = wait.request.get("asked_in_session")
            if asked_in and not isinstance(req_values.get("asks_through"), dict):
                req_values["asks_through"] = {"session_id": str(asked_in)}
            request = SimpleNamespace(**req_values)
        current = current_permission_request(request)
        version = getattr(current, "_permission_version", 0)
        if wait.request.get("approval_reason") in {"PLAN_EXIT", "HOOK_ASK"}:
            # Leaving Plan or answering a PreToolUse hook ask needs the owner's own answer.
            continue
        if force:
            # Only the owner at this machine: a chat turn's stored tier dates
            # from when any approved sender counted as the owner.
            if current.authority_tier != "owner" or getattr(current, "speaker_id", None) != LOCAL_OWNER_SPEAKER:
                continue
        elif version <= wait.request.get("permission_version", 0):
            continue
        wait_tool_name = str(wait.request.get("tool") or "")
        wait_args = dict(wait.request.get("args") or {})
        expected_runs = wait.request.get("runs")
        tool = SimpleNamespace(name=wait_tool_name, _accept_edits_safe=wait.request.get("accept_edits_safe", False))
        unresolved_runs = False
        with facts().bind_execution(execution.execution_id):
            token = set_worktree(wait.request.get("working_dir"))
            try:
                if expected_runs and tool_profiles.call_names(wait_tool_name, wait_args)[-1] != str(expected_runs):
                    unresolved_runs = True
                else:
                    decision = permission_decision(tool, current, wait_args).outcome
            finally:
                reset_worktree(token)
        if unresolved_runs:
            continue
        if decision != "allow" and (force or not (decision == "auto" and wait.request.get("approval_reason") == "MODE_APPROVAL")):
            continue
        try:
            await service.request_wait_answer(
                command_id=f"permission:{wait.wait_id}:{version}", execution_id=wait.execution_id,
                expected_version=execution.status_version, actor={
                    "principal_id": current.principal_id, "authority_tier": "owner",
                    "surface": "permission-setting", "permission_version": version,
                }, wait_id=wait.wait_id, generation=wait.claim_generation,
                answer={"answer": "approve", "scope": "once"},
            )
        except (ExecutionConflict, PermissionError):
            # A concurrent answer, cancellation, timeout, or quorum policy owns the outcome.
            continue
