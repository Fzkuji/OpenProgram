"""Which module of ``websocket_actions`` answers each WebSocket action.

The dispatcher imports an action's module the first time the action arrives,
on a worker thread (``server_runtime/websocket_dispatch.py`` ``ActionTable``),
so the Worker does not load every action's dependencies, the whole Programs
registry among them, before its port binds. ``MODULES`` is the order
``_build_ws_action_registry`` merges their ``ACTIONS`` in, a later module
winning; ``tests/contracts/core/test_import_budget.py`` checks this table
against those ``ACTIONS``. A new action is added to its module's line here.
"""
from __future__ import annotations

#: The modules, in merge order, and the actions each answers.
ACTIONS_OF: dict[str, tuple[str, ...]] = {
    "branch": (
        "attach_branch", "auto_name_branch", "branch_session", "checkout_branch", "delete_branch",
        "delete_branch_name", "list_branches", "rename_branch", "resolve_workspace_alignment",
    ),
    "dag_nodes": (
        "delete_nodes", "get_run_dag", "restore_deleted_nodes",
    ),
    "session": (
        "add_permission_rule", "apply_permission_preset", "archive_stale_sessions",
        "batch_delete_sessions", "batch_update_sessions", "close_view",
        "computer_use_apps", "delete_session", "follow_up_answer", "get_full_tool_output",
        "get_run_state", "get_running_sessions", "get_security_posture", "get_session_artifacts", "get_session_glance",
        "list_permission_presets", "list_permission_rules", "list_security_audit_events", "list_sessions", "load_session",
        "mark_session_read", "mark_sessions_read", "predict_next_prompt", "private_chats_open", "remove_permission_rule",
        "rename_session", "search_messages", "search_session", "set_message_chapter", "set_sandbox",
        "set_site_rule", "set_window_hidden", "set_working_dirs", "side_question", "test_permission_rule", "update_session_flags",
    ),
    "permissions": (
        "set_permission",
    ),
    "agent": (
        "add_agent", "delete_agent", "list_agents", "set_default_agent",
    ),
    "channel": (
        "add_binding", "add_channel_account", "attach_session", "detach_session",
        "list_channel_accounts", "list_channel_bindings", "list_session_aliases", "remove_binding",
        "remove_channel_account", "start_channel_login",
    ),
    "machines": (
        "connect_openprogram", "delete_machine", "list_machines", "list_ssh_hosts", "merge_machines", "save_machine",
        "set_machine_enabled", "test_machine",
    ),
    "my_devices": (
        "my_devices", "my_devices_edit", "my_devices_view",
    ),
    "runtime": (
        "execution.cancel", "execution.continue", "execution.fork", "execution.pause",
        "execution.replay", "execution.retry", "execution.steer", "execution.step",
        "execution.wait.answer", "execution.wait.decline", "list_models", "replay_frames",
        "revision.approve", "revision.draft.create", "revision.draft.discard", "revision.draft.get",
        "revision.draft.replace", "revision.publish", "revision.validate", "set_attended", "stats",
        "subscribe_execution_stream", "subscribe_sessions", "switch_model",
    ),
    "chat": (
        "chat", "compact", "operation.cancel", "retry_function", "rewind", "rewind_list",
        "rewind_marks", "rewind_redo", "rewind_undo", "sandbox", "set_conversation_channel",
        "waiting_message",
    ),
    "compare": (
        "compare_options", "compare_retry", "compare_state", "compare_stop", "compare_take",
    ),
    "context_commits": (
        "get_context_commit_detail", "list_context_commits",
    ),
    "turn_files": (
        "reapply_turn", "revert_turn", "review_agent", "review_agent_cancel", "review_agent_wait",
        "review_file_diff", "review_revert_hunk", "review_scope", "review_stage",
        "turn_history_state", "turn_operation_status",
    ),
    "files": (
        "project_file_copy", "project_file_create", "project_file_delete", "project_file_info",
        "project_file_operation_status", "project_file_read", "project_file_rename",
        "project_file_reveal", "project_file_search", "project_file_tree",
        "project_folder_size", "project_text_search",
    ),
    "harnesses": (
        "list_harnesses", "check_harness", "update_harness",
    ),
    "sub_agent": (
        "load_sub_agent_transcript", "spawn_agent",
    ),
    "merge": (
        "merge_branches",
    ),
    "job": (
        "get_job", "list_jobs", "spawn_job",
    ),
    "worktree": (
        "create_branch_worktree", "discard_worktree", "get_worktree", "keep_worktree",
        "list_worktrees", "merge_worktree", "session_worktrees",
    ),
    "folder_git": (
        "git_create_pr", "git_create_worktree", "git_folder_pull_request", "git_folder_status",
        "git_switch_branch",
    ),
    "pull_requests": (
        "git_pull_request", "git_pull_request_changes", "git_pull_request_comment",
        "git_pull_request_edit", "git_pull_request_merge", "git_pull_request_prepare",
        "git_pull_request_ready", "git_pull_request_repair", "git_pull_request_review",
        "git_pull_request_state", "git_pull_request_thread", "git_pull_request_update", "git_pull_requests",
    ),
    "project": (
        "add_session_workdir", "archive_project_chats", "cancel_project_worktree", "create_project",
        "create_project_worktree", "get_project_config", "list_machine_folder",
        "list_project_sessions", "list_projects", "list_session_workdirs",
        "move_session_to_project", "relocate_project", "remove_project", "remove_session_workdir",
        "rename_project", "restore_project", "set_project_config", "set_session_project", "update_project",
    ),
    "settings": (
        "get_settings", "set_setting",
    ),
    "user_error": (
        "acknowledge_user_error", "list_user_errors",
    ),
    "webtab": (
        "webtab_closed", "webtab_popup", "webtab_register", "webtab_result",
    ),
    "interface": (
        "application_windows", "changes_since", "client_language", "framework_interface_register",
        "framework_interface_result", "office_live_register", "office_live_result",
    ),
    "embedded_window": (
        "embedded_window_attach", "embedded_window_detach", "embedded_window_input",
        "embedded_window_layout", "embedded_window_state", "embedded_windows",
    ),
}

#: The order ``_build_ws_action_registry`` merges the modules in.
MODULES: tuple[str, ...] = tuple(ACTIONS_OF)

#: The module that answers each action.
MODULE_OF: dict[str, str] = {action: module for module, actions in ACTIONS_OF.items() for action in actions}

__all__ = ["ACTIONS_OF", "MODULES", "MODULE_OF"]
