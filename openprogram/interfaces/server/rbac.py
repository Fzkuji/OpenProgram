"""What a caller of the server may do: its scopes, its workspace and the conversations and projects it names."""
from __future__ import annotations

from contextlib import contextmanager
import logging
from typing import Any, Iterator

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.state.authority import (
    SCOPED_SPEAKER_KINDS,
    authority_has_scope,
    extract_tenant_context,
    is_scoped_principal,
    normalize_authority,
)

_log = logging.getLogger(__name__)

WS_READ_ACTIONS = frozenset({
    "ping",
    "get_sessions",
    "get_history",
    "list_sessions",
    "get_session",
    "get_context",
    "get_models",
    "get_providers",
    "get_skills",
    "get_plugins",
    "get_mcp_servers",
    "list_jobs",
    "get_job",
    "get_execution_snapshot",
    "replay_execution",
    "get_config",
    "subscribe_sessions",
    "replay_frames",
    "attach_session",
    "changes_since",
    "client_language",
    "compare_options",
    "compare_state",
    "computer_use_apps",
    "detach_session",
    "embedded_windows",
    "execution.replay",
    "get_context_commit_detail",
    "get_full_tool_output",
    "get_project_config",
    "get_run_state",
    "get_running_sessions",
    "get_security_posture",
    "get_run_dag",
    "get_session_artifacts",
    "get_session_glance",
    "get_settings",
    "get_worktree",
    "git_folder_pull_request",
    "git_folder_status",
    "git_pull_request",
    "git_pull_request_changes",
    "git_pull_request_prepare",
    "git_pull_requests",
    "list_agents",
    "list_branches",
    "list_channel_accounts",
    "list_channel_bindings",
    "list_context_commits",
    "list_harnesses",
    "list_machine_folder",
    "list_machines",
    "list_models",
    "list_permission_presets",
    "list_permission_rules",
    "list_project_sessions",
    "list_projects",
    "list_security_audit_events",
    "list_session_aliases",
    "list_session_workdirs",
    "list_ssh_hosts",
    "list_user_errors",
    "list_worktrees",
    "load_session",
    "load_sub_agent_transcript",
    "my_devices_view",
    "predict_next_prompt",
    "project_file_info",
    "project_file_operation_status",
    "project_file_read",
    "project_file_search",
    "project_text_search",
    "project_file_tree",
    "project_folder_size",
    "review_file_diff",
    "review_scope",
    "rewind_list",
    "rewind_marks",
    "search_messages",
    "search_session",
    "session_worktrees",
    "stats",
    "subscribe_execution_stream",
    "turn_history_state",
    "turn_operation_status",
})
WS_EXEC_CONTROL_ACTIONS = frozenset({
    "pause",
    "continue",
    "step",
    "steer",
    "cancel",
    "fork",
    "retry",
    "execution_control",
    "execution.cancel",
    "execution.continue",
    "execution.fork",
    "execution.pause",
    "execution.retry",
    "execution.steer",
    "execution.step",
    "execution.wait.answer",
    "execution.wait.decline",
    "operation.cancel",
    "retry_function",
    "spawn_job",
})
WS_CHAT_WRITE_ACTIONS = frozenset({
    "chat",
    "waiting_message",
    "send_message",
    "stop_generation",
    "new_session",
    "create_session",
    "answer_question",
    "resolve_question",
    "switch_branch",
    "compact",
    "set_model",
    "set_agent",
    "set_thinking_effort",
    "steer_message",
    "acknowledge_user_error",
    "archive_project_chats",
    "archive_stale_sessions",
    "attach_branch",
    "auto_name_branch",
    "batch_update_sessions",
    "branch_session",
    "checkout_branch",
    "close_view",
    "compare_retry",
    "compare_stop",
    "compare_take",
    "delete_branch",
    "delete_branch_name",
    "delete_nodes",
    "follow_up_answer",
    "mark_session_read",
    "mark_sessions_read",
    "merge_branches",
    "move_session_to_project",
    "private_chats_open",
    "reapply_turn",
    "rename_branch",
    "rename_session",
    "resolve_workspace_alignment",
    "restore_deleted_nodes",
    "revert_turn",
    "review_agent",
    "review_agent_cancel",
    "review_agent_wait",
    "review_revert_hunk",
    "review_stage",
    "revision.approve",
    "revision.draft.create",
    "revision.draft.discard",
    "revision.draft.get",
    "revision.draft.replace",
    "revision.publish",
    "revision.validate",
    "rewind",
    "rewind_redo",
    "rewind_undo",
    "set_attended",
    "set_message_chapter",
    "set_session_project",
    "set_window_hidden",
    "side_question",
    "spawn_agent",
    "switch_model",
    "update_session_flags",
})
WS_FILE_WRITE_ACTIONS = frozenset({
    "project_file_delete",
    "cancel_project_worktree",
    "create_branch_worktree",
    "create_project_worktree",
    "discard_worktree",
    "git_create_pr",
    "git_create_worktree",
    "git_pull_request_comment",
    "git_pull_request_edit",
    "git_pull_request_merge",
    "git_pull_request_ready",
    "git_pull_request_repair",
    "git_pull_request_review",
    "git_pull_request_state",
    "git_pull_request_thread",
    "git_pull_request_update",
    "git_switch_branch",
    "keep_worktree",
    "merge_worktree",
    "project_file_copy",
    "project_file_create",
    "project_file_rename",
    "project_file_reveal",
})
WS_CHANNEL_MANAGE_ACTIONS = frozenset({
    "application_windows",
    "add_channel_account",
    "remove_channel_account",
    "add_binding",
    "embedded_window_attach",
    "embedded_window_detach",
    "embedded_window_input",
    "embedded_window_layout",
    "embedded_window_state",
    "framework_interface_register",
    "framework_interface_result",
    "office_live_register",
    "office_live_result",
    "remove_binding",
    "set_conversation_channel",
    "start_channel_login",
    "webtab_closed",
    "webtab_popup",
    "webtab_register",
    "webtab_result",
})
WS_ADMIN_ACTIONS = frozenset({
    "set_setting",
    "set_permission",
    "add_permission_rule",
    "apply_permission_preset",
    "set_sandbox",
    "set_site_rule",
    "set_working_dirs",
    "save_machine",
    "delete_machine",
    "connect_openprogram",
    "merge_machines",
    "my_devices",
    "my_devices_edit",
    "update_harness",
    "check_harness",
    "delete_session",
    "add_agent",
    "add_session_workdir",
    "batch_delete_sessions",
    "create_project",
    "delete_agent",
    "relocate_project",
    "remove_permission_rule",
    "remove_project",
    "remove_session_workdir",
    "rename_project",
    "restore_project",
    "sandbox",
    "set_default_agent",
    "set_machine_enabled",
    "set_project_config",
    "test_machine",
    "test_permission_rule",
    "update_project",
})
ALL_MAPPED_WS_ACTIONS = (
    WS_READ_ACTIONS
    | WS_EXEC_CONTROL_ACTIONS
    | WS_CHAT_WRITE_ACTIONS
    | WS_FILE_WRITE_ACTIONS
    | WS_CHANNEL_MANAGE_ACTIONS
    | WS_ADMIN_ACTIONS
)


def limited_access(scope: Any) -> bool:
    """Whether the request or connection of an ASGI ``scope`` has less than the owner's access.

    The owner's token, cookie and paired devices have all of it. A client that
    signed in over OAuth does not, whatever its scopes, nor does a
    speaker of a kind not known here, whatever its tier, nor a connection
    bound to one conversation, nor a request without an authority:
    it came in by a public path or by a token of its own that the route checks.
    """
    state = scope.get("state") if isinstance(scope, dict) else None
    authority = state.get("authority") if isinstance(state, dict) else None
    if not isinstance(authority, dict) or not authority:
        return True
    return bool(
        state.get("session_id")
        or authority.get("speaker_kind") != "owner"
        or is_scoped_principal(authority)
        or ("scopes" in authority and "*" not in (authority.get("scopes") or ()))
    )


def authorize_route_actor(
    request: Request,
    required_scope: str,
    *,
    workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, int]:
    """Authenticate route caller via canonical owner OR as a caller with scopes.

    Returns ``(actor, bound_session, error_status)``. ``error_status == 0``
    indicates success; otherwise ``401`` (unauthenticated) or ``403`` (forbidden).
    """
    from openprogram.runtime.permissions.authority import AuthorityError, owner_authority

    state = request.scope.get("state") if isinstance(request.scope, dict) else None
    if not isinstance(state, dict):
        return None, None, 401
    authority = state.get("authority")
    normalized = normalize_authority(authority)
    if not normalized:
        return None, None, 401
    principal_id = normalized.get("principal_id")
    if not isinstance(principal_id, str) or not principal_id:
        return None, None, 401

    raw_session = state.get("session_id")
    bound_session = raw_session if isinstance(raw_session, str) and raw_session else None

    if normalized.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        if not authority_has_scope(authority, required_scope, workspace_id=workspace_id):
            return None, None, 403
        return dict(authority) if isinstance(authority, dict) else normalized, bound_session, 0

    if normalized.get("authority_tier") != "owner":
        return None, None, 403
    try:
        canonical = owner_authority(principal_id)
    except AuthorityError:
        return None, None, 401
    if normalized != canonical:
        return None, None, 401
    if not authority_has_scope(authority, required_scope, workspace_id=workspace_id):
        return None, None, 403
    return dict(authority) if isinstance(authority, dict) else normalized, bound_session, 0


@contextmanager
def request_usage_scope(scope: Any) -> Iterator[None]:
    """Bind the authenticated principal/tenant/workspace from ASGI ``scope`` into UsageContext."""
    from openprogram.models.usage.context import usage_scope

    state = scope.get("state") if isinstance(scope, dict) else None
    authority = state.get("authority") if isinstance(state, dict) else None
    ctx = extract_tenant_context(authority)
    if (
        ctx["principal_id"] is None
        and ctx["tenant_id"] is None
        and ctx["workspace_id"] is None
        and ctx["org_id"] is None
    ):
        yield
        return
    with usage_scope(
        principal_id=ctx["principal_id"],
        tenant_id=ctx["tenant_id"],
        workspace_id=ctx["workspace_id"],
        org_id=ctx["org_id"],
    ):
        yield


def resolve_project_workspace_id(project_id: str) -> str:
    """The workspace *project_id* is in: the project itself."""
    return str(project_id or "").strip() or "default"


def _organization_only(authority: Any) -> bool:
    """A caller of an organization with no workspace of its own; no project or conversation here is an organization's."""
    ctx = extract_tenant_context(authority)
    return ctx["org_id"] is not None and ctx["workspace_id"] is None


_WS_UNSCOPED_TENANT_MUTATIONS = frozenset({
    "archive_stale_sessions",
    "archive_project_chats",
    "batch_update_sessions",
    "batch_delete_sessions",
    "remove_project",
    "restore_project",
    "relocate_project",
    "rename_project",
    "update_project",
})


#: What a limited caller is never answered: a turn of the owner waits for
#: ``follow_up_answer``, and ``merge_branches`` starts one; ``compare_retry``, ``compare_stop`` and ``compare_take``
#: repeat, end or continue answers the owner asked for, and ``side_question`` asks a model outside every turn;
#: ``git_pull_request*`` use the owner's sign-in at GitHub or GitLab; the others tell of, or change, the whole
#: computer whatever their frame names.
_WS_OWNER_ACTIONS = frozenset({
    "compare_retry",
    "compare_stop",
    "compare_take",
    "computer_use_apps",
    "detach_session",
    "embedded_windows",
    "follow_up_answer",
    "git_create_worktree",
    "git_folder_pull_request",
    "git_folder_status",
    "git_pull_request",
    "git_pull_request_changes",
    "git_pull_request_comment",
    "git_pull_request_edit",
    "git_pull_request_merge",
    "git_pull_request_prepare",
    "git_pull_request_ready",
    "git_pull_request_repair",
    "git_pull_request_review",
    "git_pull_request_state",
    "git_pull_request_thread",
    "git_pull_request_update",
    "git_pull_requests",
    "git_switch_branch",
    "list_channel_accounts",
    "list_channel_bindings",
    "list_machine_folder",
    "list_machines",
    "list_projects",
    "list_session_aliases",
    "list_ssh_hosts",
    "merge_branches",
    "my_devices_edit",
    "my_devices_view",
    "side_question",
    "stats",
})

#: What a limited caller has to name in these, which else answer for every
#: conversation of this computer or for a folder at any path.
_WS_NAMED_BY = {
    "archive_project_chats": "project_id",
    "archive_stale_sessions": "project_id",
    "git_create_pr": "worktree_id",
    "list_jobs": "session_id",
    "list_security_audit_events": "session_id",
    "list_sessions": "project_id",
    "list_worktrees": "session_id",
    "search_messages": "project_id",
}

#: What a limited caller may ask without naming a project or a conversation:
#: what is the same for everyone, what is about the connection itself, a
#: message that starts a conversation, and what its handler checks by the run
#: or the revision it names.
_WS_NAMES_NOTHING = frozenset({
    "acknowledge_user_error",
    "changes_since",
    "chat",
    "client_language",
    "close_view",
    "execution.cancel",
    "execution.continue",
    "execution.fork",
    "execution.pause",
    "execution.replay",
    "execution.retry",
    "execution.steer",
    "execution.step",
    "execution.wait.answer",
    "execution.wait.decline",
    "get_running_sessions",
    "get_security_posture",
    "get_settings",
    "list_agents",
    "list_harnesses",
    "list_models",
    "list_permission_presets",
    "list_user_errors",
    "mark_session_read",
    "mark_sessions_read",
    "ping",
    "private_chats_open",
    "replay_frames",
    "review_agent_cancel",
    "review_agent_wait",
    "revision.approve",
    "revision.draft.create",
    "revision.draft.discard",
    "revision.draft.get",
    "revision.draft.replace",
    "revision.publish",
    "revision.validate",
    "set_window_hidden",
    "subscribe_sessions",
}) | WS_CHANNEL_MANAGE_ACTIONS | WS_ADMIN_ACTIONS

#: The actions on the files of a project (``websocket_actions/files``). They
#: keep to the project's folder, which for the home project is the whole home.
WS_PROJECT_FILE_ACTIONS = frozenset({
    "project_file_copy",
    "project_file_create",
    "project_file_delete",
    "project_file_info",
    "project_file_operation_status",
    "project_file_read",
    "project_file_rename",
    "project_file_reveal",
    "project_file_search",
    "project_file_tree",
    "project_folder_size",
    "project_text_search",
})


def _limited_refusal(act: str, cmd: Any, target_sids: list[str]) -> str | None:
    """Why a limited caller is not answered this command, or ``None``."""
    if act in _WS_OWNER_ACTIONS:
        return f"forbidden: {act} is for the owner of this computer"
    if act in _WS_NAMES_NOTHING:
        return None
    field = _WS_NAMED_BY.get(act)
    value = cmd.get(field or "project_id")
    named = isinstance(value, str) and bool(value.strip()) or field is None and bool(target_sids)
    # These two look at the name only when the frame says so.
    if act == "list_worktrees" and cmd.get("scope") not in (None, "", "session"):
        named = False
    if act == "git_create_pr" and not cmd.get("verified"):
        named = False
    return None if named else f"forbidden: {act} must name a project or a conversation"


def authorize_session_tenant(
    authority: Any,
    session_id: str,
    required_scope: str,
    *,
    bound_session: str | None = None,
    require_session_id: bool = False,
) -> tuple[bool, str | None]:
    """Verify scoped actor is authorized to access *session_id* across bound_session and workspace."""
    if not isinstance(authority, dict):
        return False, "missing authority"
    if authority.get("speaker_kind") == "owner" and "*" in (authority.get("scopes") or ()):
        return True, None
    sid = str(session_id or "").strip()
    if not sid:
        if require_session_id:
            return False, "forbidden: session_id required"
        return True, None
    if bound_session and sid != bound_session:
        return False, "forbidden: session mismatch"
    auth_sessions = authority.get("session_ids")
    if isinstance(auth_sessions, (list, tuple, set, frozenset)) and sid not in auth_sessions:
        return False, "forbidden: session not in scope"

    has_ws_ids = bool(authority.get("workspace_ids")) and isinstance(
        authority["workspace_ids"], (list, tuple, set, frozenset))
    has_sess_ids = isinstance(auth_sessions, (list, tuple, set, frozenset)) and bool(auth_sessions)
    has_ws = extract_tenant_context(authority)["workspace_id"] is not None
    if _organization_only(authority) or (
        authority.get("speaker_kind") != "owner" and not has_ws and not has_ws_ids and not has_sess_ids
    ):
        return False, "forbidden: unscoped tenant actor"
    if has_ws or has_ws_ids:
        try:
            from openprogram.state.store.project import project_for_session

            proj = project_for_session(sid)
        except Exception:
            _log.debug("project lookup failed during session tenant check for %s", sid, exc_info=True)
            return False, "forbidden: session tenant unresolved"
        sess_ws = "default" if proj is None or getattr(proj, "is_default", False) else resolve_project_workspace_id(proj.id)
        if not authority_has_scope(authority, required_scope, workspace_id=sess_ws):
            return False, "forbidden: cross-tenant session"
    return True, None


def named_session_ids(cmd: Any) -> list[str]:
    """Every conversation a WebSocket command names."""
    named = [cmd.get(key) for key in (
        "session_id",
        "source_session_id",
        "target_session_id",
        "anchor_session_id",
        "current_session_id",
    )]
    listed = cmd.get("session_ids")
    if isinstance(listed, (list, tuple)):
        named.extend(listed)
    return [sid.strip() for sid in named if isinstance(sid, str) and sid.strip()]


def authorize_ws_action(
    ws_scope: Any,
    action: str,
    *,
    cmd: Any = None,
) -> tuple[bool, str | None]:
    """Authorize a single WebSocket command frame.

    The owner may send any. A limited caller (``limited_access``) needs the
    scope of the action and, with ``cmd``, the right to what the frame names;
    an action that would tell of the whole computer has to name a project or
    a conversation.
    """
    from collections.abc import Mapping

    if not limited_access(ws_scope):
        return True, None
    state = ws_scope.get("state") if isinstance(ws_scope, dict) else None
    authority = state.get("authority") if isinstance(state, dict) else None
    if not isinstance(authority, dict) or not authority:
        return False, "unauthorized"
    act = str(action or "").strip()
    if act in WS_READ_ACTIONS:
        req = "chat:read"
    elif act in WS_EXEC_CONTROL_ACTIONS:
        req = "executions:write"
    elif act in WS_CHAT_WRITE_ACTIONS:
        req = "chat:write"
    elif act in WS_FILE_WRITE_ACTIONS:
        req = "files:write"
    elif act in WS_CHANNEL_MANAGE_ACTIONS:
        req = "channels:manage"
    elif act in WS_ADMIN_ACTIONS:
        req = "system:reload"
    else:
        if "*" in (authority.get("scopes") or ()):
            req = "*"
        else:
            return False, f"unmapped ws action {act or '?'}"
    if req != "*" and not authority_has_scope(authority, req):
        return False, f"missing scope {req}"

    if isinstance(cmd, Mapping):
        raw_bound = state.get("session_id") if isinstance(state, dict) else None
        bound_session = raw_bound if isinstance(raw_bound, str) and raw_bound else None

        target_ws = cmd.get("workspace_id")
        has_ws = isinstance(target_ws, str) and bool(target_ws.strip())
        if has_ws:
            t_ws = target_ws.strip()
            if not authority_has_scope(authority, req if req != "*" else "chat:read", workspace_id=t_ws):
                return False, "forbidden: cross-tenant workspace"
            if _organization_only(authority):
                return False, "forbidden: cross-org workspace"

        target_pid = cmd.get("project_id")
        has_pid = isinstance(target_pid, str) and bool(target_pid.strip())
        if has_pid:
            eff_ws = resolve_project_workspace_id(target_pid.strip())
            if not authority_has_scope(authority, req if req != "*" else "chat:read", workspace_id=eff_ws):
                return False, "forbidden: cross-tenant project"
            if _organization_only(authority):
                return False, "forbidden: cross-org project"
            if act in WS_PROJECT_FILE_ACTIONS:
                from openprogram.interfaces.server.routes.files.limited_callers import is_home_project

                if is_home_project(target_pid.strip()):
                    return False, "forbidden: the files of the home project are for the owner of this computer"

        target_sids = named_session_ids(cmd)

        raw_wt = cmd.get("worktree_id")
        if isinstance(raw_wt, str) and raw_wt.strip():
            try:
                from openprogram.state.worktree.manager import get_manager

                wt = get_manager().get_worktree(raw_wt.strip())
                wt_sid = getattr(wt, "parent_session", None) if wt is not None else None
                if wt is None or not wt_sid:
                    return False, "forbidden: worktree tenant unresolved"
                target_sids.append(str(wt_sid).strip())
            except Exception:
                _log.debug("worktree lookup failed during ws auth for %s", raw_wt, exc_info=True)
                return False, "forbidden: worktree tenant unresolved"

        raw_job = cmd.get("job_id")
        if act == "get_job" and isinstance(raw_job, str) and raw_job.strip():
            from openprogram.runtime.jobs import get_runner

            job = get_runner().get_job(raw_job.strip())
            if job is None:
                return False, "forbidden: job tenant unresolved"
            target_sids.append(job.parent_session_id)

        if act in _WS_UNSCOPED_TENANT_MUTATIONS and not has_ws and not has_pid and not target_sids:
            return False, f"forbidden: {act} requires tenant scope"
        refusal = _limited_refusal(act, cmd, target_sids)
        if refusal is not None:
            return False, refusal

        for sid in target_sids:
            ok_sess, err_sess = authorize_session_tenant(
                authority,
                sid,
                req if req != "*" else "chat:read",
                bound_session=bound_session,
            )
            if not ok_sess:
                return False, err_sess
    return True, None


def require_route_scope(
    request: Request,
    required_scope: str,
    *,
    workspace_id: str | None = None,
) -> tuple[dict[str, Any] | None, str | None, JSONResponse | None]:
    """Convenience wrapper returning ``(actor, bound_session, error_response)``."""
    actor, bound_session, err_code = authorize_route_actor(
        request, required_scope, workspace_id=workspace_id
    )
    if err_code:
        msg = "unauthorized" if err_code == 401 else "forbidden"
        return None, None, JSONResponse({"error": msg}, status_code=err_code)
    return actor, bound_session, None


def authorize_session_request(
    request: Request,
    session_id: str,
    required_scope: str,
    *,
    owner_only: bool = False,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Authenticate route caller and enforce multi-tenant ownership of *session_id*.

    With ``owner_only`` a limited caller is refused also in a conversation it
    may write in: the request acts on what a turn of the owner does.
    """
    actor, bound_session, auth_err = require_route_scope(request, required_scope)
    if auth_err is not None:
        return None, auth_err
    ok_sess, _ = authorize_session_tenant(
        actor,
        session_id,
        required_scope,
        bound_session=bound_session,
        require_session_id=True,
    )
    if not ok_sess or (owner_only and limited_access(request.scope)):
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    return actor, None


def require_owner_route(
    request: Request,
    required_scope: str = "*",
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Require an unscoped host-owner route caller (rejecting scoped multi-tenant actors)."""
    actor, _bound, auth_err = require_route_scope(request, required_scope)
    if auth_err is not None or actor is None:
        return None, auth_err
    if actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        return None, JSONResponse({"error": "forbidden"}, status_code=403)
    return actor, None


__all__ = [
    "ALL_MAPPED_WS_ACTIONS",
    "WS_ADMIN_ACTIONS",
    "WS_CHANNEL_MANAGE_ACTIONS",
    "WS_CHAT_WRITE_ACTIONS",
    "WS_EXEC_CONTROL_ACTIONS",
    "WS_FILE_WRITE_ACTIONS",
    "WS_READ_ACTIONS",
    "authorize_route_actor",
    "authorize_session_request",
    "authorize_session_tenant",
    "authorize_ws_action",
    "limited_access",
    "named_session_ids",
    "request_usage_scope",
    "require_owner_route",
    "require_route_scope",
    "resolve_project_workspace_id",
]
