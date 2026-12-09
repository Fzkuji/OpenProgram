"""Argparse declarations for Wave A/B CLI domains.

Declarations only — no runtime or store imports at module load time so
CLI import isolation remains strict.
"""
from __future__ import annotations

import argparse


def add_core_domain_commands(sub) -> tuple[argparse.ArgumentParser, ...]:
    """Register ``projects``, ``harnesses``, ``models``, and ``scheduler`` subparsers."""
    # ---- projects ----------------------------------------------------------
    p_projects = sub.add_parser(
        "projects",
        help="Manage workspace projects, locations, and per-project settings",
    )
    proj_sub = p_projects.add_subparsers(dest="projects_verb", metavar="verb")

    p_proj_list = proj_sub.add_parser("list", help="List workspace projects")
    p_proj_list.add_argument("--all", action="store_true", help="Include hidden projects")
    p_proj_list.add_argument("--json", action="store_true", help="Emit JSON")

    p_proj_show = proj_sub.add_parser("show", help="Show one project's details and settings")
    p_proj_show.add_argument("id", help="Project ID (e.g. default or p_...)")
    p_proj_show.add_argument("--json", action="store_true", help="Emit JSON")

    p_proj_add = proj_sub.add_parser("add", help="Register or bind a folder as a project")
    p_proj_add.add_argument("path", help="Filesystem path to the project directory")
    p_proj_add.add_argument("--name", default=None, help="Display name for the project")
    p_proj_add.add_argument("--machine", default=None, help="Machine ID hosting the directory")
    p_proj_add.add_argument("--json", action="store_true", help="Emit JSON")

    p_proj_update = proj_sub.add_parser("update", help="Update project metadata")
    p_proj_update.add_argument("id", help="Project ID")
    p_proj_update.add_argument("--name", default=None, help="New display name")
    p_proj_update.add_argument("--description", default=None, help="New project description")
    p_proj_update.add_argument("--icon", default=None, help="Project icon identifier")
    p_proj_update.add_argument("--json", action="store_true", help="Emit JSON")

    p_proj_hide = proj_sub.add_parser("hide", help="Hide a non-default project")
    p_proj_hide.add_argument("id", help="Project ID")
    p_proj_hide.add_argument("--json", action="store_true", help="Emit JSON")

    p_proj_restore = proj_sub.add_parser("restore", help="Restore a hidden project")
    p_proj_restore.add_argument("id", help="Project ID")
    p_proj_restore.add_argument("--json", action="store_true", help="Emit JSON")

    p_proj_relocate = proj_sub.add_parser("relocate", help="Point an existing project to a moved directory")
    p_proj_relocate.add_argument("id", help="Project ID")
    p_proj_relocate.add_argument("new_path", help="New filesystem path for the project")
    p_proj_relocate.add_argument("--json", action="store_true", help="Emit JSON")

    p_proj_settings = proj_sub.add_parser("settings", help="Read or update per-project settings")
    p_proj_settings.add_argument("id", help="Project ID")
    p_proj_settings.add_argument("--get", dest="get_key", default=None, metavar="KEY", help="Read a single project setting key")
    p_proj_settings.add_argument("--set", dest="set_pairs", action="append", default=[], metavar="KEY=VALUE", help="Set a project setting as KEY=VALUE (repeatable)")
    p_proj_settings.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- harnesses ---------------------------------------------------------
    p_harnesses = sub.add_parser(
        "harnesses",
        help="Inspect and update external execution harnesses (Codex, Claude Code, Antigravity, ...)",
    )
    harn_sub = p_harnesses.add_subparsers(dest="harnesses_verb", metavar="verb")

    p_h_list = harn_sub.add_parser("list", help="List detected external harnesses")
    p_h_list.add_argument("--refresh", action="store_true", help="Bypass cached detection and probe harnesses now")
    p_h_list.add_argument("--json", action="store_true", help="Emit JSON")

    p_h_show = harn_sub.add_parser("show", help="Show one harness's status, sign-in, and preset")
    p_h_show.add_argument("harness_id", help="Harness ID (e.g. codex, claude-code, antigravity)")
    p_h_show.add_argument("--refresh", action="store_true", help="Probe the harness now")
    p_h_show.add_argument("--json", action="store_true", help="Emit JSON")

    p_h_models = harn_sub.add_parser("models", help="List models offered by a harness")
    p_h_models.add_argument("harness_id", help="Harness ID")
    p_h_models.add_argument("--refresh", action="store_true", help="Probe the harness now")
    p_h_models.add_argument("--json", action="store_true", help="Emit JSON")

    p_h_update = harn_sub.add_parser("update", help="Update a supported harness CLI")
    p_h_update.add_argument("harness_id", help="Harness ID")
    p_h_update.add_argument("--json", action="store_true", help="Emit JSON")

    p_h_signin = harn_sub.add_parser("sign-in", help="Run interactive sign-in for a harness")
    p_h_signin.add_argument("harness_id", help="Harness ID")
    p_h_signin.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- models ------------------------------------------------------------
    p_models = sub.add_parser(
        "models",
        help="List, enable, disable, add, fetch, test, and set the default LLM model",
    )
    mod_sub = p_models.add_subparsers(dest="models_verb", metavar="verb")

    p_m_list = mod_sub.add_parser("list", help="List enabled models or all models for a provider")
    p_m_list.add_argument("--provider", default=None, help="Filter by provider ID")
    p_m_list.add_argument("--all", action="store_true", help="List every catalog model for --provider (including disabled)")
    p_m_list.add_argument("--refresh", action="store_true", help="Force a fresh provider model browse")
    p_m_list.add_argument("--json", action="store_true", help="Emit JSON")

    p_m_enable = mod_sub.add_parser("enable", help="Enable a model for chat and tools")
    p_m_enable.add_argument("provider", help="Provider ID")
    p_m_enable.add_argument("model_id", help="Model ID")
    p_m_enable.add_argument("--json", action="store_true", help="Emit JSON")

    p_m_disable = mod_sub.add_parser("disable", help="Disable a model")
    p_m_disable.add_argument("provider", help="Provider ID")
    p_m_disable.add_argument("model_id", help="Model ID")
    p_m_disable.add_argument("--json", action="store_true", help="Emit JSON")

    p_m_add = mod_sub.add_parser("add", help="Add a manual or custom model entry")
    p_m_add.add_argument("provider", help="Provider ID")
    p_m_add.add_argument("model_id", help="Model ID")
    p_m_add.add_argument("--name", default=None, help="Display name")
    p_m_add.add_argument("--context-window", type=int, default=None, help="Context window token limit")
    p_m_add.add_argument("--max-tokens", type=int, default=None, help="Max output tokens")
    p_m_add.add_argument("--json", action="store_true", help="Emit JSON")

    p_m_rm = mod_sub.add_parser("remove", help="Remove a custom or manual model")
    p_m_rm.add_argument("provider", help="Provider ID")
    p_m_rm.add_argument("model_id", help="Model ID")
    p_m_rm.add_argument("--json", action="store_true", help="Emit JSON")

    p_m_fetch = mod_sub.add_parser("fetch", help="Fetch live models from a provider API")
    p_m_fetch.add_argument("provider", help="Provider ID")
    p_m_fetch.add_argument("--json", action="store_true", help="Emit JSON")

    p_m_test = mod_sub.add_parser("test", help="Verify provider credentials and model response")
    p_m_test.add_argument("provider", help="Provider ID")
    p_m_test.add_argument("--model", default=None, help="Specific model ID to probe")
    p_m_test.add_argument("--json", action="store_true", help="Emit JSON")

    p_m_default = mod_sub.add_parser("default", help="Show, set, or clear the default model")
    p_m_default.add_argument("model_spec", nargs="?", default=None, help="Model as PROVIDER/MODEL")
    p_m_default.add_argument("--clear", action="store_true", help="Forget the recorded default model")
    p_m_default.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- scheduler ---------------------------------------------------------
    p_scheduler = sub.add_parser(
        "scheduler",
        help="Manage scheduled tasks (once, recurring, monitor, webhook)",
    )
    sch_sub = p_scheduler.add_subparsers(dest="scheduler_verb", metavar="verb")

    p_s_list = sch_sub.add_parser("list", help="List scheduled tasks")
    p_s_list.add_argument("--json", action="store_true", help="Emit JSON")

    p_s_show = sch_sub.add_parser("show", help="Show one scheduled task")
    p_s_show.add_argument("task_id", help="Scheduled task ID")
    p_s_show.add_argument("--json", action="store_true", help="Emit JSON")

    p_s_add = sch_sub.add_parser("add", help="Create a scheduled task")
    p_s_add.add_argument("--title", required=True, help="Task title")
    p_s_add.add_argument("--type", dest="task_type", required=True, choices=["once", "recurring", "monitor", "webhook"], help="Schedule kind")
    p_s_add.add_argument("--prompt", default=None, help="Agent prompt to execute")
    p_s_add.add_argument("--command", dest="command_text", default=None, help="Shell command to execute")
    p_s_add.add_argument("--reminder", default=None, help="Reminder message to deliver")
    p_s_add.add_argument("--cron", default=None, help="Five-field cron expression or macro (for recurring/monitor)")
    p_s_add.add_argument("--run-at", default=None, help="ISO-8601 timestamp with timezone (for once)")
    p_s_add.add_argument("--cwd", default=None, help="Working directory for the task")
    p_s_add.add_argument("--notes", default="", help="Optional notes")
    p_s_add.add_argument("--watch", default=None, help="Watch pre-check shell command")
    p_s_add.add_argument("--disabled", action="store_true", help="Create the task in disabled state")
    p_s_add.add_argument("--json", action="store_true", help="Emit JSON")

    p_s_update = sch_sub.add_parser("update", help="Update fields of a scheduled task")
    p_s_update.add_argument("task_id", help="Scheduled task ID")
    p_s_update.add_argument("--title", default=None, help="Updated title")
    p_s_update.add_argument("--prompt", default=None, help="Updated prompt")
    p_s_update.add_argument("--command", dest="command_text", default=None, help="Updated shell command")
    p_s_update.add_argument("--reminder", default=None, help="Updated reminder text")
    p_s_update.add_argument("--cron", default=None, help="Updated cron expression")
    p_s_update.add_argument("--run-at", default=None, help="Updated ISO-8601 timestamp")
    p_s_update.add_argument("--cwd", default=None, help="Updated working directory")
    p_s_update.add_argument("--notes", default=None, help="Updated notes")
    p_s_update.add_argument("--watch", default=None, help="Updated watch command")
    p_s_update.add_argument("--json", action="store_true", help="Emit JSON")

    p_s_enable = sch_sub.add_parser("enable", help="Enable a scheduled task")
    p_s_enable.add_argument("task_id", help="Scheduled task ID")
    p_s_enable.add_argument("--json", action="store_true", help="Emit JSON")

    p_s_disable = sch_sub.add_parser("disable", help="Disable a scheduled task")
    p_s_disable.add_argument("task_id", help="Scheduled task ID")
    p_s_disable.add_argument("--json", action="store_true", help="Emit JSON")

    p_s_remove = sch_sub.add_parser("remove", help="Delete a scheduled task")
    p_s_remove.add_argument("task_id", help="Scheduled task ID")
    p_s_remove.add_argument("--json", action="store_true", help="Emit JSON")

    return (p_projects, p_harnesses, p_models, p_scheduler)


def add_observability_domain_commands(sub) -> tuple[argparse.ArgumentParser, ...]:
    """Register ``usage``, ``gateway``, ``worktrees``, ``goals``, ``remote-access``, and ``voice`` subparsers."""
    # ---- usage -------------------------------------------------------------
    p_usage = sub.add_parser(
        "usage",
        help="Inspect token usage, costs, third-party harness usage, and tuning suggestions",
    )
    usage_sub = p_usage.add_subparsers(dest="usage_verb", metavar="verb")

    p_u_summary = usage_sub.add_parser("summary", help="Show overall token usage and cost totals")
    p_u_summary.add_argument("--days", type=int, default=None, help="Limit summary to the last N days")
    p_u_summary.add_argument("--json", action="store_true", help="Emit JSON")

    p_u_trend = usage_sub.add_parser("trend", help="Show daily or hourly token and cost trends")
    p_u_trend.add_argument("--days", type=int, default=30, help="Number of days to inspect (default: 30)")
    p_u_trend.add_argument("--bucket", choices=["day", "hour"], default="day", help="Time bucket granularity")
    p_u_trend.add_argument("--group", choices=["model_id", "call_kind", "call_label"], default=None, help="Optional grouping field")
    p_u_trend.add_argument("--json", action="store_true", help="Emit JSON")

    p_u_harnesses = usage_sub.add_parser("harnesses", help="Report local third-party harness usage (Claude Code, Codex, ...)")
    p_u_harnesses.add_argument("--days", type=int, default=30, help="Number of days to scan (default: 30)")
    p_u_harnesses.add_argument("--json", action="store_true", help="Emit JSON")

    p_u_tuning = usage_sub.add_parser("tuning", help="Recommend compaction and cache lifetime parameters")
    p_u_tuning.add_argument("--days", type=float, default=30.0, help="Days of ledger history to replay (1-90)")
    p_u_tuning.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- gateway -----------------------------------------------------------
    p_gateway = sub.add_parser(
        "gateway",
        help="Manage the local model gateway and external agent integrations",
    )
    gw_sub = p_gateway.add_subparsers(dest="gateway_verb", metavar="verb")

    p_gw_status = gw_sub.add_parser("status", help="Show gateway overview and connected agents")
    p_gw_status.add_argument("--json", action="store_true", help="Emit JSON")

    p_gw_agents = gw_sub.add_parser("agents", help="List external agents supported by the gateway")
    p_gw_agents.add_argument("--all", action="store_true", help="List all supported agents, including undetected ones")
    p_gw_agents.add_argument("--json", action="store_true", help="Emit JSON")

    p_gw_connect = gw_sub.add_parser("connect", help="Connect an external agent to OpenProgram's gateway")
    p_gw_connect.add_argument("agent_id", help="Gateway agent ID (e.g. claude-code, codex, opencode)")
    p_gw_connect.add_argument("--model", default=None, help="Default model ref to configure on connect")
    p_gw_connect.add_argument("--json", action="store_true", help="Emit JSON")

    p_gw_disconnect = gw_sub.add_parser("disconnect", help="Disconnect an external agent and restore its config")
    p_gw_disconnect.add_argument("agent_id", help="Gateway agent ID")
    p_gw_disconnect.add_argument("--json", action="store_true", help="Emit JSON")

    p_gw_dcall = gw_sub.add_parser("disconnect-all", help="Disconnect every connected gateway agent")
    p_gw_dcall.add_argument("--json", action="store_true", help="Emit JSON")

    p_gw_rewire = gw_sub.add_parser("rewire", help="Reapply gateway configuration to connected agents")
    p_gw_rewire.add_argument("--json", action="store_true", help="Emit JSON")

    p_gw_resync = gw_sub.add_parser("resync", help="Resynchronize gateway agent configs and enabled models")
    p_gw_resync.add_argument("--json", action="store_true", help="Emit JSON")

    p_gw_quotas = gw_sub.add_parser("quotas", help="Show provider quota windows")
    p_gw_quotas.add_argument("--kept", action="store_true", help="Include preserved model picks")
    p_gw_quotas.add_argument("--json", action="store_true", help="Emit JSON")

    p_gw_accounts = gw_sub.add_parser("accounts", help="List gateway account routing entries")
    p_gw_accounts.add_argument("--provider", default=None, help="Filter by provider ID")
    p_gw_accounts.add_argument("--json", action="store_true", help="Emit JSON")

    p_gw_statusline = gw_sub.add_parser("statusline", help="Show compact gateway statusline data")
    p_gw_statusline.add_argument("--model", default=None, help="Filter statusline for a model")
    p_gw_statusline.add_argument("--json", action="store_true", help="Emit JSON")

    p_gw_roq = gw_sub.add_parser("restore-on-quit", help="Read or toggle restoring connected agents when quitting")
    p_gw_roq.add_argument("state", nargs="?", choices=["on", "off"], default=None, help="Enable or disable restore-on-quit")
    p_gw_roq.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- worktrees ---------------------------------------------------------
    p_worktrees = sub.add_parser(
        "worktrees",
        help="Manage isolated git worktrees for agent tasks",
    )
    wt_sub = p_worktrees.add_subparsers(dest="worktrees_verb", metavar="verb")

    p_wt_list = wt_sub.add_parser("list", help="List recorded git worktrees")
    p_wt_list.add_argument("--session", dest="session_id", default=None, help="Filter by session ID")
    p_wt_list.add_argument(
        "--status",
        choices=["active", "committing", "merged", "discarded", "kept", "failed"],
        default=None,
        help="Filter by worktree lifecycle status",
    )
    p_wt_list.add_argument("--json", action="store_true", help="Emit JSON")

    p_wt_show = wt_sub.add_parser("show", help="Show details and git diff summary for one worktree")
    p_wt_show.add_argument("worktree_id", help="Worktree ID")
    p_wt_show.add_argument("--json", action="store_true", help="Emit JSON")

    p_wt_add = wt_sub.add_parser("add", help="Create a new isolated git worktree")
    p_wt_add.add_argument("repo_path", help="Path to the source git repository")
    p_wt_add.add_argument("--branch", default=None, help="Branch name to create")
    p_wt_add.add_argument("--base", dest="base_ref", default="HEAD", help="Base git ref (default: HEAD)")
    p_wt_add.add_argument("--label", default=None, help="Human-readable label")
    p_wt_add.add_argument("--session", dest="session_id", default=None, help="Associate with a session ID")
    p_wt_add.add_argument("--json", action="store_true", help="Emit JSON")

    p_wt_merge = wt_sub.add_parser("merge", help="Merge a worktree back into its source repository")
    p_wt_merge.add_argument("worktree_id", help="Worktree ID")
    p_wt_merge.add_argument("--strategy", choices=["ff-only", "squash", "no-ff", "auto"], default="ff-only", help="Git merge strategy")
    p_wt_merge.add_argument("--delete-branch", action="store_true", help="Delete the worktree branch after merging")
    p_wt_merge.add_argument("--commit-pending", action="store_true", help="Auto-commit uncommitted changes before merging")
    p_wt_merge.add_argument("--message", default=None, help="Commit message for squash/merge")
    p_wt_merge.add_argument("--json", action="store_true", help="Emit JSON")

    p_wt_discard = wt_sub.add_parser("discard", help="Remove a worktree and optionally its branch")
    p_wt_discard.add_argument("worktree_id", help="Worktree ID")
    p_wt_discard.add_argument("--force", action="store_true", help="Discard even if uncommitted changes exist")
    p_wt_discard.add_argument("--keep-branch", action="store_true", help="Retain the git branch after removing worktree")
    p_wt_discard.add_argument("--json", action="store_true", help="Emit JSON")

    p_wt_keep = wt_sub.add_parser("keep", help="Mark a worktree as kept for manual inspection")
    p_wt_keep.add_argument("worktree_id", help="Worktree ID")
    p_wt_keep.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- goals -------------------------------------------------------------
    p_goals = sub.add_parser(
        "goals",
        help="Manage autonomous session goals and execution budgets",
    )
    goal_sub = p_goals.add_subparsers(dest="goals_verb", metavar="verb")

    p_g_show = goal_sub.add_parser("show", help="Show the active goal state for a session")
    p_g_show.add_argument("session_id", help="Session ID")
    p_g_show.add_argument("--json", action="store_true", help="Emit JSON")

    p_g_start = goal_sub.add_parser("start", help="Attach a new autonomous goal to a session")
    p_g_start.add_argument("session_id", help="Session ID")
    p_g_start.add_argument("objective", help="Goal objective description")
    p_g_start.add_argument("--max-tokens", type=int, default=None, help="Maximum total token budget")
    p_g_start.add_argument("--max-elapsed", type=float, default=None, help="Maximum elapsed seconds budget")
    p_g_start.add_argument("--max-cost", type=float, default=None, help="Maximum USD cost budget")
    p_g_start.add_argument("--json", action="store_true", help="Emit JSON")

    for verb, help_text in (
        ("pause", "Pause a running session goal"),
        ("resume", "Resume a paused or stopped session goal"),
        ("stop", "Retry an outstanding stop request on a goal"),
        ("cancel", "Cancel a session goal"),
        ("clear", "Clear the active goal from a session"),
    ):
        p_g_act = goal_sub.add_parser(verb, help=help_text)
        p_g_act.add_argument("session_id", help="Session ID")
        p_g_act.add_argument("--json", action="store_true", help="Emit JSON")

    p_g_edit = goal_sub.add_parser("edit", help="Edit a session goal objective and pause for review")
    p_g_edit.add_argument("session_id", help="Session ID")
    p_g_edit.add_argument("prompt", help="Updated goal objective text")
    p_g_edit.add_argument("--json", action="store_true", help="Emit JSON")

    p_g_budget = goal_sub.add_parser("budget", help="Update a session goal's token/time/cost budget")
    p_g_budget.add_argument("session_id", help="Session ID")
    p_g_budget.add_argument("--max-tokens", type=int, default=None, help="Maximum total token budget")
    p_g_budget.add_argument("--max-elapsed", type=float, default=None, help="Maximum elapsed seconds budget")
    p_g_budget.add_argument("--max-cost", type=float, default=None, help="Maximum USD cost budget")
    p_g_budget.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- remote-access -----------------------------------------------------
    p_remote = sub.add_parser(
        "remote-access",
        help="Inspect or configure Same Wi-Fi (LAN) and Anywhere remote access",
    )
    rem_sub = p_remote.add_subparsers(dest="remote_access_verb", metavar="verb")

    p_r_status = rem_sub.add_parser("status", help="Show LAN and Anywhere remote access state")
    p_r_status.add_argument("--json", action="store_true", help="Emit JSON")

    p_r_set = rem_sub.add_parser("set", help="Enable or disable LAN or Anywhere remote access")
    p_r_set.add_argument("--lan", choices=["on", "off"], default=None, help="Enable or disable Same Wi-Fi LAN listener")
    p_r_set.add_argument("--anywhere", choices=["on", "off"], default=None, help="Enable or disable Anywhere remote tunnel")
    p_r_set.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- voice -------------------------------------------------------------
    p_voice = sub.add_parser(
        "voice",
        help="Configure speech-to-text engines, manage local models, and transcribe WAV files",
    )
    v_sub = p_voice.add_subparsers(dest="voice_verb", metavar="verb")

    p_v_status = v_sub.add_parser("status", help="Show active voice engine, language, model, and availability")
    p_v_status.add_argument("--json", action="store_true", help="Emit JSON")

    p_v_set = v_sub.add_parser("set", help="Set voice engine, language, or model preference")
    p_v_set.add_argument("--engine", choices=["auto", "openai", "groq", "local"], default=None, help="Speech recognition engine")
    p_v_set.add_argument("--language", choices=["auto", "zh", "en", "ja", "ko", "fr", "de", "es"], default=None, help="Preferred spoken language")
    p_v_set.add_argument("--model", default=None, help="Engine-specific model override")
    p_v_set.add_argument("--json", action="store_true", help="Emit JSON")

    p_v_transcribe = v_sub.add_parser("transcribe", help="Transcribe a WAV audio file to text")
    p_v_transcribe.add_argument("wav_path", help="Path to the WAV audio file")
    p_v_transcribe.add_argument("--language", choices=["auto", "zh", "en", "ja", "ko", "fr", "de", "es"], default=None, help="Language hint (for --segments)")
    p_v_transcribe.add_argument("--segments", action="store_true", help="Return timed segments instead of plain text")
    p_v_transcribe.add_argument("--json", action="store_true", help="Emit JSON")

    p_v_dl = v_sub.add_parser("download-model", help="Download a local whisper.cpp model")
    p_v_dl.add_argument("model", nargs="?", default=None, help="Model name (defaults to configured local default)")
    p_v_dl.add_argument("--json", action="store_true", help="Emit JSON")

    p_v_rm = v_sub.add_parser("remove-models", help="Delete downloaded local voice models")
    p_v_rm.add_argument("--json", action="store_true", help="Emit JSON")

    return (p_usage, p_gateway, p_worktrees, p_goals, p_remote, p_voice)
