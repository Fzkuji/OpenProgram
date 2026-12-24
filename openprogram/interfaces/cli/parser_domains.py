"""Argparse declarations for Wave A/B CLI domains.

Declarations only — no runtime or store imports at module load time so
CLI import isolation remains strict.
"""
from __future__ import annotations

import argparse


def add_core_domain_commands(sub) -> tuple[argparse.ArgumentParser, ...]:
    """Register ``projects``, ``harnesses``, ``models``, ``scheduler``, and ``mesh`` subparsers."""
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

    p_proj_commands = proj_sub.add_parser(
        "commands", help="Show or change the commands of a project: start, test, build, and what prepares a new worktree")
    p_proj_commands.add_argument("--path", default=None, help="The project's folder (default: this one)")
    p_proj_commands.add_argument("--add", nargs=2, metavar=("NAME", "COMMAND"), default=None, help="Add a command, or change yours of that name")
    p_proj_commands.add_argument("--below", default="", metavar="FOLDER", help="With --add: the folder in the project it starts in")
    p_proj_commands.add_argument("--remove", action="append", default=None, metavar="NAME", help="Remove your command, or hide an offered one")
    p_proj_commands.add_argument("--show-hidden", action="store_true", help="Show the hidden commands again")
    p_proj_commands.add_argument("--prepare", default=None, metavar="COMMAND", help='What prepares a new worktree; "" for nothing, auto for what the project\'s files say')
    p_proj_commands.add_argument("--prepare-new", choices=("on", "off"), default=None, help="Run it by itself in every new worktree")
    p_proj_commands.add_argument("--json", action="store_true", help="Emit JSON")

    p_proj_run = proj_sub.add_parser("run", help="Run a command of the project and show its output; its exit code is this one's")
    p_proj_run.add_argument("name", help="Name of the command, as `projects commands` lists it")
    p_proj_run.add_argument("--path", default=None, help="The project's folder (default: this one)")

    p_proj_prepare = proj_sub.add_parser("prepare", help="Run what prepares a folder or worktree, such as installing its packages")
    p_proj_prepare.add_argument("path", nargs="?", default=None, help="The folder (default: this one)")

    p_proj_trust = proj_sub.add_parser(
        "trust", help="Review the files of a folder that instruct the agent or run programs, and say whether they are used; "
                      "or show one file (skill, command, Agent, output style) and trust it")
    p_proj_trust.add_argument("path", nargs="?", default=None,
                              help="The folder, or one file of a project (default: this folder)")
    p_trust_answer = p_proj_trust.add_mutually_exclusive_group()
    p_trust_answer.add_argument("--yes", dest="answer", action="store_const", const="files", default="", help="Use the files as they are now")
    p_trust_answer.add_argument("--always", dest="answer", action="store_const", const="always", help="Use every file, later ones too")
    p_trust_answer.add_argument("--never", dest="answer", action="store_const", const="off", help="Use none and do not ask")
    p_trust_answer.add_argument("--reset", dest="answer", action="store_const", const="reset", help="Forget the answer and ask again")
    p_trust_answer.add_argument("--withdraw", action="store_true", help="Take the trust in the file back")
    p_proj_trust.add_argument("--only", action="append", default=None, metavar="FILE",
                              help="With --yes: use this file (repeatable) and leave the others out")
    p_proj_trust.add_argument("--agent", default="", metavar="HARNESS", help="Also the files an outside agent reads there, such as claude-code or codex")
    p_proj_trust.add_argument("--machine", default="", metavar="ID", help="The folder is on this machine, where the agent of --agent works")
    p_proj_trust.add_argument("--json", action="store_true", help="Emit JSON")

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

    p_h_check = harn_sub.add_parser(
        "check", help="Ask an agent whether it is signed in and which models it has",
        description="Starts the agent's own server for a few seconds; no message is sent.")
    p_h_check.add_argument("harness_id", help="Harness ID (e.g. opencode, acp-qwen-code)")
    p_h_check.add_argument("--json", action="store_true", help="Emit JSON")
    for verb in (p_h_list, p_h_show, p_h_models, p_h_check):
        verb.add_argument("--machine", metavar="ID",
                          help="The agents on this SSH host or WSL distribution (see `openprogram machines list`)")

    env_help = "An environment variable; NAME alone takes its value from this terminal. Can be repeated"
    p_h_add = harn_sub.add_parser(
        "add", help="Add an agent that has an Agent Client Protocol (ACP) server",
        description='Example: openprogram harnesses add "Qwen Code" "qwen --acp" --env QWEN_API_KEY')
    p_h_add.add_argument("name", help="The name it is listed under")
    p_h_add.add_argument("command_line", metavar="command", help="The command that starts its ACP server, in one pair of quotes")
    p_h_add.add_argument("--env", action="append", default=[], metavar="NAME[=VALUE]", help=env_help)
    p_h_add.add_argument("--json", action="store_true", help="Emit JSON")

    p_h_edit = harn_sub.add_parser("edit", help="Change an agent you added; what is not named stays")
    p_h_edit.add_argument("harness_id", help="Harness ID (acp-...)")
    p_h_edit.add_argument("--name", help="Another name; the ID stays")
    p_h_edit.add_argument("--command", dest="command_line", help="Another command")
    p_h_edit.add_argument("--env", action="append", default=[], metavar="NAME[=VALUE]", help=env_help)
    p_h_edit.add_argument("--unset", action="append", default=[], metavar="NAME", help="Drop an environment variable")
    p_h_edit.add_argument("--json", action="store_true", help="Emit JSON")

    p_h_remove = harn_sub.add_parser("remove", help="Remove an agent you added; its own files and sessions stay")
    p_h_remove.add_argument("harness_id", help="Harness ID (acp-...)")
    p_h_remove.add_argument("--json", action="store_true", help="Emit JSON")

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

    p_m_auto = mod_sub.add_parser(
        "auto", help="List the models Auto chooses from with their class, or allow or exclude some")
    auto_choice = p_m_auto.add_mutually_exclusive_group()
    auto_choice.add_argument("--allow", nargs="+", metavar="PROVIDER/MODEL", help="Let Auto use these models")
    auto_choice.add_argument("--exclude", nargs="+", metavar="PROVIDER/MODEL", help="Keep Auto from using these models")
    auto_choice.add_argument("--allow-all", action="store_true", help="Let Auto use every enabled model")
    p_m_auto.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- scheduler ---------------------------------------------------------
    from openprogram.interfaces.cli.commands.background_processes.event_tasks import add_event_options, add_verbs

    p_scheduler = sub.add_parser(
        "scheduler",
        help="Manage scheduled tasks (once, recurring, monitor, event, webhook)",
    )
    sch_sub = p_scheduler.add_subparsers(dest="scheduler_verb", metavar="verb")

    p_s_list = sch_sub.add_parser("list", help="List scheduled tasks")
    p_s_list.add_argument("--json", action="store_true", help="Emit JSON")

    p_s_show = sch_sub.add_parser("show", help="Show one scheduled task")
    p_s_show.add_argument("task_id", help="Scheduled task ID")
    p_s_show.add_argument("--json", action="store_true", help="Emit JSON")

    p_s_add = sch_sub.add_parser("add", help="Create a scheduled task")
    p_s_add.add_argument("--title", required=True, help="Task title")
    p_s_add.add_argument("--type", dest="task_type", required=True, choices=["once", "recurring", "monitor", "event", "webhook"], help="Schedule kind")
    p_s_add.add_argument("--prompt", default=None, help="Agent prompt to execute")
    p_s_add.add_argument("--command", dest="command_text", default=None, help="Shell command to execute")
    p_s_add.add_argument("--reminder", default=None, help="Reminder message to deliver")
    p_s_add.add_argument("--cron", default=None, help="Five-field cron expression or macro (for recurring/monitor; for event, how often to look)")
    p_s_add.add_argument("--run-at", default=None, help="ISO-8601 timestamp with timezone (for once)")
    p_s_add.add_argument("--cwd", default=None, help="Working directory for the task")
    p_s_add.add_argument("--notes", default="", help="Optional notes")
    p_s_add.add_argument("--watch", default=None, help="Watch pre-check shell command")
    add_event_options(p_s_add)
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
    add_event_options(p_s_update)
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
    add_verbs(sch_sub)

    # ---- mesh --------------------------------------------------------------
    p_mesh = sub.add_parser(
        "mesh",
        help="Manage serverless P2P multi-computer mesh networking, sync, tunnels, and remote exec",
    )
    mesh_sub = p_mesh.add_subparsers(dest="mesh_verb", metavar="verb")

    p_ms_status = mesh_sub.add_parser("status", help="Show local node identity, peer counts, and P2P UDP status")
    p_ms_status.add_argument("--json", action="store_true", help="Emit JSON")

    p_ms_peers = mesh_sub.add_parser("peers", help="List paired mesh peers and active routes")
    p_ms_peers.add_argument("--json", action="store_true", help="Emit JSON")

    p_ms_invite = mesh_sub.add_parser("invite", help="Create a serverless op2p://v1 invite URI")
    p_ms_invite.add_argument("--ttl", type=float, default=600.0, help="Invite validity in seconds (default: 600)")
    p_ms_invite.add_argument("--probe", action="store_true", help="Run STUN/IPv6 NAT probe before minting candidates")
    p_ms_invite.add_argument("--json", action="store_true", help="Emit JSON")

    p_ms_join = mesh_sub.add_parser("join", help="Join a peer via op2p:// URI, pairing link, or URL")
    p_ms_join.add_argument("target", help="op2p://v1/... invite URI or remote URL/link")
    p_ms_join.add_argument("--code", default=None, help="Pairing code when joining via HTTP URL")
    p_ms_join.add_argument("--json", action="store_true", help="Emit JSON")

    p_ms_sync = mesh_sub.add_parser("sync", help="Trigger delta sync with one or all mesh peers")
    p_ms_sync.add_argument("--peer", default=None, help="Specific peer node_id to sync")
    p_ms_sync.add_argument("--json", action="store_true", help="Emit JSON")

    p_ms_exec = mesh_sub.add_parser("exec", help="Execute a command on a local or paired remote computer")
    p_ms_exec.add_argument("--node", default=None, help="Target peer node_id (defaults to local node)")
    p_ms_exec.add_argument("--project", default="default", help="Project ID (default: default)")
    p_ms_exec.add_argument("--timeout", type=float, default=30.0, help="Command timeout in seconds (default: 30)")
    p_ms_exec.add_argument("--json", action="store_true", help="Emit JSON")
    # A destination named "command" would replace the name of the top-level command.
    p_ms_exec.add_argument("mesh_command", metavar="command", nargs=argparse.REMAINDER, help="Command tokens to execute")

    p_ms_handoff = mesh_sub.add_parser("handoff", help="Transfer a live session and working diff to another computer")
    p_ms_handoff.add_argument("session_id", help="Session ID to transfer")
    p_ms_handoff.add_argument("target_node_id", help="Destination peer node_id")
    p_ms_handoff.add_argument("--no-diff", action="store_true", help="Skip exporting current git diff patch")
    p_ms_handoff.add_argument("--apply-patch", action="store_true", help="Apply git patch automatically on destination")
    p_ms_handoff.add_argument("--json", action="store_true", help="Emit JSON")

    p_ms_models = mesh_sub.add_parser("models", help="List shared LLM/GPU models advertised across the mesh")
    p_ms_models.add_argument("--json", action="store_true", help="Emit JSON")

    p_ms_tunnels = mesh_sub.add_parser("tunnels", help="List E2EE mesh port tunnels")
    p_ms_tunnels.add_argument("--all", action="store_true", help="Include closed tunnels")
    p_ms_tunnels.add_argument("--json", action="store_true", help="Emit JSON")

    p_ms_revoke = mesh_sub.add_parser("revoke", help="Revoke and disconnect a paired mesh peer")
    p_ms_revoke.add_argument("node_id", help="Peer node_id to revoke")
    p_ms_revoke.add_argument("--reason", default="", help="Audit reason for revocation")
    p_ms_revoke.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- conversations -----------------------------------------------------
    # Without ``help`` it is not in the list of commands: no conversation is
    # kept in this form yet.
    p_conversations = sub.add_parser("conversations", description="The record of one conversation, as text and as files")
    conversations_sub = p_conversations.add_subparsers(dest="conversations_verb", metavar="verb")
    p_con_show = conversations_sub.add_parser("show", help="Print the last messages, or one message or call")
    p_con_show.add_argument("conversation", help="Its id, or the folder with its record.sqlite")
    p_con_show.add_argument("node", nargs="?", default=None, help="A message or call, with its input and output")
    p_con_show.add_argument("--branch", default="main", help="The branch to print (default: main)")
    p_con_show.add_argument("--items", type=int, default=60, help="How many parts of messages to print (default: 60)")
    p_con_show.add_argument("--json", action="store_true", help="Emit everything as JSON lines, as export writes it")
    p_con_export = conversations_sub.add_parser("export", help="Write record.jsonl and files/ to a new folder")
    p_con_export.add_argument("conversation", help="Its id, or the folder with its record.sqlite")
    p_con_export.add_argument("folder", help="The folder to make")
    p_con_export.add_argument("--withdrawn", action="store_true", help="With what was deleted or rewound and is still kept")
    p_con_import = conversations_sub.add_parser("import", help="Make a conversation of an exported folder")
    p_con_import.add_argument("folder", help="The folder with record.jsonl")
    p_con_import.add_argument("--id", default=None, help="Another id than the one it had")

    return (p_projects, p_harnesses, p_models, p_scheduler, p_mesh, p_conversations)


def add_observability_domain_commands(sub) -> tuple[argparse.ArgumentParser, ...]:
    """Register ``usage``, ``gateway``, ``worktrees``, ``goals``, ``remote-access``, ``share`` and ``voice`` subparsers."""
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

    p_gw_disconnect = gw_sub.add_parser("disconnect", help="Disconnect an external agent and restore its config and sign-in")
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

    # ---- compare -----------------------------------------------------------
    p_compare = sub.add_parser(
        "compare",
        help="Send one message to two to four models, see the replies with time, tokens and cost, go on from one",
        description="Send one message to two to four models. Each reply is a branch of one conversation.",
    )
    p_compare.add_argument("message", nargs="?", default=None,
        help="The message; '-' reads stdin, and piped stdin is appended to a given text. "
             "Left out with --session, the replies of its newest comparison are shown again")
    p_compare.add_argument("--model", dest="models", action="append", metavar="PROVIDER/MODEL[=EFFORT]", default=None,
        help="A model, with its thinking effort; give it two to four times (default: the models of the last comparison)")
    p_compare.add_argument("--tools", choices=("none", "read-only"), default=None,
        help="Tools the models may use (default: the setting compare.tools, at first none). Tools that change something are never offered: every model would make the same change")
    p_compare.add_argument("--session", metavar="ID", default=None,
        help="Ask in this conversation (default: a new one for the current folder)")
    p_compare.add_argument("--take", type=int, metavar="N", default=None,
        help="Go on from reply N of the newest comparison of --session; the others stay as branches")
    p_compare.add_argument("--again", type=int, metavar="N", default=None,
        help="Ask the model of reply N of the newest comparison of --session again; with one --model, that model in its place")
    p_compare.add_argument("--estimate", action="store_true", help="Print about what it costs and send nothing")
    p_compare.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- research ----------------------------------------------------------
    p_research = sub.add_parser(
        "research",
        help="Research a question in depth and write a report with numbered sources",
        description="Research a question in depth. The report goes to standard output or into --output; progress goes to "
                    "standard error. With --session and no question, show or go on with the research of a conversation.",
    )
    p_research.add_argument("question", nargs="?", default=None,
        help="What to find out; '-' reads stdin, and piped stdin is appended to a given text")
    p_research.add_argument("--session", metavar="ID", default=None,
        help="The conversation (default for a question: a new one for the current folder)")
    p_research.add_argument("--plan", action="store_true", help="Only write the plan; --session ID --start goes on with it")
    p_research.add_argument("--minutes", type=float, metavar="N", default=None, help="Time limit; 0 for none")
    p_research.add_argument("--cost", type=float, metavar="USD", default=None, help="Cost limit in US dollars; 0 for none")
    p_research.add_argument("--sources", type=int, metavar="N", default=None, help="How many sources to read at most; 0 for no limit")
    p_research.add_argument("--output", metavar="FILE", default=None, help="Write the report to this file: .md, .html, .pdf or .docx")
    p_research.add_argument("--format", choices=("md", "html", "pdf", "docx"), default=None,
        help="Format of the report (default: by the ending of --output, otherwise md)")
    p_research_next = p_research.add_mutually_exclusive_group()
    p_research_next.add_argument("--start", action="store_true", help="Begin the planned research of --session, or go on with a stopped one")
    p_research_next.add_argument("--finish", action="store_true", help="Stop searching and write the report from what was read")
    p_research_next.add_argument("--cancel", action="store_true", help="End the research of --session without a report")
    p_research.add_argument("--model", metavar="PROVIDER/MODEL", default=None, help="Model for this run")
    p_research.add_argument("--effort", metavar="LEVEL", default=None, help="Thinking effort for this run")
    p_research.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- board -------------------------------------------------------------
    p_board = sub.add_parser(
        "board",
        help="Show and work the board of a project: its tasks, who works on them, their results",
    )
    board_sub = p_board.add_subparsers(dest="board_verb", metavar="verb")

    def board_verb(name: str, help: str, *, task: bool = False) -> argparse.ArgumentParser:
        p_verb = board_sub.add_parser(name, help=help)
        if task:
            p_verb.add_argument("task", nargs="?", default=None, help="Task id, as the board shows it")
        # Suppressed defaults keep what was given before the verb.
        p_verb.add_argument("--project", default=argparse.SUPPRESS,
                            help="Project id, name or folder (default: the current folder's)")
        p_verb.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON")
        return p_verb

    p_board.add_argument("--project", default=None, help="Project id, name or folder (default: the current folder's)")
    p_board.add_argument("--json", action="store_true", help="Emit JSON")
    p_b_show = board_verb("show", "Show the board, or one task with its result", task=True)
    p_b_show.add_argument("--all", action="store_true", help="Also list every finished and every removed task")
    p_b_add = board_verb("add", "Add a task")
    p_b_edit = board_verb("edit", "Change a task that is not being worked on", task=True)
    p_b_add.add_argument("title", help="What is to be done")
    p_b_edit.add_argument("--title", default=None, help="New title")
    for p_verb in (p_b_add, p_b_edit):
        p_verb.add_argument("--details", default=None, help="What the agent needs to know")
        p_verb.add_argument("--agent", default=None, help="Agent or outside agent that does it (default: the default Agent)")
        p_verb.add_argument("--after", action="append", default=None, metavar="TASK",
                            help="Task it waits for; repeat for more" + (" (\"\" for none)" if p_verb is p_b_edit else ""))
    p_b_add.add_argument("--part-of", default=None, metavar="TASK", help="Task it is a part of")
    p_b_add.add_argument("--in-project-folder", action="store_true",
                         help="Work in the project folder itself instead of a git worktree")
    p_b_edit.add_argument("--worktree", choices=["on", "off"], default=None, help="Work in a git worktree of its own")
    board_verb("move", "Put a task before another one, or last", task=True).add_argument(
        "--before", default=None, metavar="TASK", help="The task it goes directly before")
    board_verb("split", "Divide a task into parts", task=True).add_argument(
        "parts", nargs="+", help="Titles of the parts")
    board_verb("start", "Start a task in a conversation of its own", task=True).add_argument(
        "--ready", action="store_true", help="Start every task that is ready")
    board_verb("stop", "Stop the work on a task, or take it out of the queue", task=True).add_argument(
        "--all", action="store_true", help="Stop everything on the board")
    board_verb("accept", "Accept a finished task and merge its changes", task=True).add_argument(
        "--no-merge", action="store_true", help="Keep the changes on their git branch instead")
    board_verb("send-back", "Tell the agent of a finished task what is missing", task=True).add_argument(
        "note", nargs="+", help="What is missing")
    board_verb("continue", "Go on with a task that was stopped, interrupted or failed", task=True)
    board_verb("done", "Mark a task as done without a run", task=True).add_argument("--note", default=None, help="What came of it")
    board_verb("reopen", "Put a finished task back to do", task=True)
    board_verb("remove", "Take a task off the board; restore brings it back", task=True)
    board_verb("restore", "Bring a removed task back", task=True)
    board_verb("delete", "Delete a removed task for good", task=True)
    p_b_plan = board_verb("plan", "Let an agent split a goal into tasks and follow them")
    p_b_plan.add_argument("goal", help="What is to be reached")
    p_b_plan.add_argument("--agent", default=None, help="Agent that coordinates")
    p_b_settings = board_verb("settings", "Show or change the limits of the board")
    p_b_settings.add_argument("--parallel", type=int, default=None, metavar="N", help="Tasks at the same time (1-20)")
    p_b_settings.add_argument("--budget", default=None, metavar="USD", help='Cost limit in US dollars, or "none"')
    p_b_settings.add_argument("--auto-start", choices=["on", "off"], default=None, help="Start ready tasks by themselves")
    p_b_settings.add_argument("--agent-accepts", choices=["on", "off"], default=None,
                              help="Let the coordinating agent accept finished tasks")

    # ---- goals -------------------------------------------------------------
    p_goals = sub.add_parser(
        "goals",
        help="Manage session Goals and their budgets through the selected profile’s Worker",
    )
    goal_sub = p_goals.add_subparsers(dest="goals_verb", metavar="verb")

    p_g_show = goal_sub.add_parser("show", help="Show the active goal state for a session")
    p_g_show.add_argument("session_id", help="Session ID")
    p_g_show.add_argument("--json", action="store_true", help="Emit JSON")

    p_g_start = goal_sub.add_parser("start", allow_abbrev=False, help="Start a Goal and admit its first chat turn")
    p_g_start.add_argument("session_id", help="Session ID")
    p_g_start.add_argument("objective", help="Goal objective description")
    p_g_start.add_argument("--client-request-id", help="Reuse the same ID and inputs to check a prior start")

    for verb, help_text in (
        ("pause", "Pause a running session goal"),
        ("resume", "Resume an eligible Goal and admit a new chat turn"),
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

    p_g_budget = goal_sub.add_parser("budget", allow_abbrev=False, help="Update the specified Goal limits")
    p_g_budget.add_argument("session_id", help="Session ID")
    for command in (p_g_start, p_g_budget):
        command.add_argument("--max-tokens", type=int, help="Total tokens allowed for the Goal (0 removes this limit)")
        command.add_argument("--max-elapsed", type=float, help="Active seconds allowed (0 removes this limit)")
        command.add_argument("--max-cost", type=float, help="Cost limit in USD (0 removes this limit)")
        command.add_argument("--json", action="store_true", help="Emit JSON")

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

    # ---- share -------------------------------------------------------------
    p_share = sub.add_parser(
        "share",
        help="Links to a copy of a conversation or a page, which this computer serves while it is on",
    )
    share_sub = p_share.add_subparsers(dest="share_verb", metavar="verb")

    p_sh_conversation = share_sub.add_parser("conversation", help="Share a conversation, whole or up to a message")
    p_sh_conversation.add_argument("session_id", metavar="conversation", help="Id or title of the conversation")
    p_sh_conversation.add_argument("--up-to", default="", metavar="MESSAGE",
                                   help="The last message to share: its number in the export, or its id")
    p_sh_conversation.add_argument("--files", action="store_true", help="With the files its messages name")
    p_sh_conversation.add_argument("--tools", action="store_true", help="With tool calls and their output")
    p_sh_conversation.add_argument("--thinking", action="store_true", help="With the model's thinking")
    p_sh_conversation.add_argument("--language", choices=["en", "zh"], default=None, help="Language of the page around the messages")

    p_sh_page = share_sub.add_parser("page", help="Share an HTML page and the files it names")
    p_sh_page.add_argument("file", help="The HTML file")
    p_sh_page.add_argument("--folder", action="store_true",
                           help="With every file of the page's folder, for a page that finds its files while it runs")

    p_sh_list = share_sub.add_parser("list", help="Show the links, who can open them, until when, and how often they were opened")

    p_sh_change = share_sub.add_parser("change", help="Change who can open a link, for how long, or its password")
    p_sh_update = share_sub.add_parser("update", help="Make the copy again from the conversation or page as it is now")
    p_sh_end = share_sub.add_parser("end", help="End a link, or every link with --all")
    for command in (p_sh_change, p_sh_update, p_sh_end):
        command.add_argument("share_id", metavar="link", nargs="?" if command is p_sh_end else None,
                             help="Id of the link from 'share list', or the address itself")
    p_sh_end.add_argument("--all", action="store_true", dest="all_links", help="End every link")
    for command in (p_sh_conversation, p_sh_page, p_sh_change):
        changes = command is p_sh_change
        command.add_argument("--network", choices=["lan", "tailnet", "both"], default=None if changes else "lan",
                             help="Who can open it: this local network" + ("" if changes else " (default)")
                                  + ", your own tailnet (Tailscale), or both")
        command.add_argument("--for", dest="duration", default=None if changes else "1d", metavar="TIME",
                             help="How long from now, such as 1h, 7d or 'forever'" + ("" if changes else " (default 1d)"))
        command.add_argument("--password", action="store_true", help="Ask for a password here, which a visitor has to give")
    p_sh_change.add_argument("--no-password", action="store_true", help="Take the password away")
    for command in (p_sh_conversation, p_sh_page, p_sh_list, p_sh_change, p_sh_update, p_sh_end):
        command.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- voice -------------------------------------------------------------
    p_voice = sub.add_parser(
        "voice",
        help="Configure speech engines, manage local models, transcribe WAV files, and read text aloud",
    )
    v_sub = p_voice.add_subparsers(dest="voice_verb", metavar="verb")

    p_v_status = v_sub.add_parser("status", help="Show active voice engine, language, model, and availability")
    p_v_status.add_argument("--json", action="store_true", help="Emit JSON")

    p_v_set = v_sub.add_parser("set", help="Set voice engine, language, or model preference")
    p_v_set.add_argument("--engine", choices=["auto", "openai", "groq", "local"], default=None, help="Speech recognition engine")
    p_v_set.add_argument("--language", choices=["auto", "zh", "en", "ja", "ko", "fr", "de", "es"], default=None, help="Preferred spoken language")
    p_v_set.add_argument("--model", default=None, help="Engine-specific model override")
    p_v_set.add_argument("--reader", choices=["none", "openai", "elevenlabs"], default=None,
                         help="Service that reads replies aloud; none is the system voice of the App and the browser")
    p_v_set.add_argument("--reader-voice", dest="reader_voice", default=None,
                         help="Voice name or id of that service; an empty value uses its default")
    p_v_set.add_argument("--json", action="store_true", help="Emit JSON")

    p_v_transcribe = v_sub.add_parser("transcribe", help="Transcribe a WAV audio file to text")
    p_v_transcribe.add_argument("wav_path", help="Path to the WAV audio file")
    p_v_transcribe.add_argument("--language", choices=["auto", "zh", "en", "ja", "ko", "fr", "de", "es"], default=None, help="Language hint (for --segments)")
    p_v_transcribe.add_argument("--segments", action="store_true", help="Return timed segments instead of plain text")
    p_v_transcribe.add_argument("--json", action="store_true", help="Emit JSON")

    p_v_speak = v_sub.add_parser("speak", help="Read text aloud with the chosen voice service")
    p_v_speak.add_argument("text", help="Text to read; '-' reads it from stdin")
    p_v_speak.add_argument("--output", metavar="FILE", default=None, help="Write the MP3 to FILE instead of playing it")
    p_v_speak.add_argument("--json", action="store_true", help="Emit JSON")

    p_v_dl = v_sub.add_parser("download-model", help="Download a local whisper.cpp model")
    p_v_dl.add_argument("model", nargs="?", default=None, help="Model name (defaults to configured local default)")
    p_v_dl.add_argument("--json", action="store_true", help="Emit JSON")

    p_v_rm = v_sub.add_parser("remove-models", help="Delete downloaded local voice models")
    p_v_rm.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- translate ---------------------------------------------------------
    p_translate = sub.add_parser(
        "translate",
        help="Translate a Word, PowerPoint, Excel or PDF file into another language",
        description="Writes a new file beside the original, such as report.de.docx, with the same styles, layout, pictures and "
                    "formulas. A PDF becomes a Word file. The texts go to the model in parts; Ctrl+C stops, and the same command "
                    "goes on where it was.",
    )
    p_translate.add_argument("file", help="The .docx, .pptx, .xlsx or .pdf file")
    p_translate.add_argument("--to", metavar="LANGUAGE", default=None,
                             help="The language, as a name or a code: German, zh-CN. Without it, the one in the setting documents.language")
    p_translate.add_argument("--glossary", metavar="FILE", default=None,
                             help="A text file with one `term = translation` on each line, added to the setting documents.glossary")
    p_translate.add_argument("--output", metavar="FILE", default=None, help="Name of the new file; it must not exist")
    p_translate.add_argument("--model", metavar="PROVIDER/MODEL", default=None, help="The model to use instead of the one used last")
    p_translate.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- live-control ------------------------------------------------------
    p_live = sub.add_parser(
        "live-control",
        help="See whether Live Control operates this computer, or stop it",
        description="Live Control operates the desktop while you speak or type. It starts in the desktop App, which shows "
                    "what it does and asks before it operates a program for the first time.",
    )
    live_sub = p_live.add_subparsers(dest="live_control_verb", metavar="verb")
    for verb, help_text in (("status", "Show whether a session is on and what it does"), ("stop", "End the session at once")):
        live_sub.add_parser(verb, help=help_text).add_argument("--json", action="store_true", help="Emit JSON")

    # ---- approvals ---------------------------------------------------------
    p_approvals = sub.add_parser(
        "approvals",
        help="Inspect and decide pending approval waits",
    )
    app_sub = p_approvals.add_subparsers(dest="approvals_verb", metavar="verb")

    p_ap_pending = app_sub.add_parser("pending", help="List open approval waits")
    p_ap_pending.add_argument("--session", dest="session_id", default=None, help="Filter by session ID")
    p_ap_pending.add_argument("--json", action="store_true", help="Emit JSON")

    p_ap_decide = app_sub.add_parser("decide", help="Approve or deny an open wait")
    p_ap_decide.add_argument("wait_id", help="Wait ID")
    p_ap_decide.add_argument("--decision", choices=["approve", "deny"], required=True, help="Approval decision")
    p_ap_decide.add_argument("--scope", choices=["once", "session", "always"], default="once", help="Approval grant scope")
    p_ap_decide.add_argument("--reason", default="", help="Optional decision reason")
    p_ap_decide.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- analytics ---------------------------------------------------------
    p_analytics = sub.add_parser(
        "analytics",
        help="Inspect recorded traces, prompt versions, and model health",
    )
    an_sub = p_analytics.add_subparsers(dest="analytics_verb", metavar="verb")

    p_an_traces = an_sub.add_parser("traces", help="Query persisted execution traces")
    p_an_traces.add_argument("--workspace", dest="workspace_id", default=None, help="Filter by workspace ID")
    p_an_traces.add_argument("--model", default=None, help="Filter by model ID")
    p_an_traces.add_argument("--prompt-version", default=None, help="Filter by prompt version")
    p_an_traces.add_argument("--limit", type=int, default=50, help="Max traces to return")
    p_an_traces.add_argument("--json", action="store_true", help="Emit JSON")

    p_an_prompts = an_sub.add_parser("prompts", help="List registered prompt versions")
    p_an_prompts.add_argument("--workspace", dest="workspace_id", default=None, help="Filter by workspace ID")
    p_an_prompts.add_argument("--json", action="store_true", help="Emit JSON")

    p_an_cmp = an_sub.add_parser("compare", help="Compare trace metrics between two prompt versions")
    p_an_cmp.add_argument("baseline", help="Baseline prompt version or hash")
    p_an_cmp.add_argument("candidate", help="Candidate prompt version or hash")
    p_an_cmp.add_argument("--workspace", dest="workspace_id", default=None, help="Filter by workspace ID")
    p_an_cmp.add_argument("--json", action="store_true", help="Emit JSON")

    p_an_health = an_sub.add_parser("models-health", help="Show adaptive model router health stats")
    p_an_health.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- compliance --------------------------------------------------------
    p_compliance = sub.add_parser(
        "compliance",
        help="Generate compliance evidence and manage WORM retention locks",
    )
    comp_sub = p_compliance.add_subparsers(dest="compliance_verb", metavar="verb")

    p_c_ev = comp_sub.add_parser("evidence", help="Build a signed compliance evidence bundle")
    p_c_ev.add_argument("--framework", choices=["soc2", "iso27001", "all"], default="all", help="Compliance framework scope")
    p_c_ev.add_argument("--workspace", dest="workspace_id", default=None, help="Filter by workspace ID")
    p_c_ev.add_argument("--json", action="store_true", help="Emit JSON")

    p_c_rl = comp_sub.add_parser("retention-list", help="List workspace WORM retention locks")
    p_c_rl.add_argument("--json", action="store_true", help="Emit JSON")

    p_c_rs = comp_sub.add_parser("retention-set", help="Set a workspace WORM retention lock")
    p_c_rs.add_argument("workspace_id", help="Workspace ID")
    p_c_rs.add_argument("--retain-until", type=float, required=True, help="Unix timestamp until deletion is blocked")
    p_c_rs.add_argument("--legal-hold", action="store_true", help="Enable indefinite legal hold")
    p_c_rs.add_argument("--reason", default="", help="Retention or legal hold justification")
    p_c_rs.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- routing -----------------------------------------------------------
    p_routing = sub.add_parser("routing", help="Manage gateway routing policy, shadow mirrors & cache")
    rt_sub = p_routing.add_subparsers(dest="routing_verb", metavar="verb")

    p_rt_get = rt_sub.add_parser("policy-get", help="Show workspace routing policy")
    p_rt_get.add_argument("--workspace", dest="workspace_id", default="default", help="Workspace ID")
    p_rt_get.add_argument("--json", action="store_true", help="Emit JSON")

    p_rt_set = rt_sub.add_parser("policy-set", help="Upsert workspace routing policy")
    p_rt_set.add_argument("--workspace", dest="workspace_id", default="default", help="Workspace ID")
    p_rt_set.add_argument("--soft-budget-ratio", type=float, default=None, help="Soft budget threshold ratio")
    p_rt_set.add_argument("--downgrade-json", default=None, help="JSON map of primary->downgrade model")
    p_rt_set.add_argument("--json", action="store_true", help="Emit JSON")

    p_rt_sh = rt_sub.add_parser("shadow-summary", help="Show shadow canary comparison metrics")
    p_rt_sh.add_argument("--workspace", dest="workspace_id", default=None, help="Filter by workspace ID")
    p_rt_sh.add_argument("--json", action="store_true", help="Emit JSON")

    p_rt_cs = rt_sub.add_parser("cache-stats", help="Show gateway response cache stats")
    p_rt_cs.add_argument("--workspace", dest="workspace_id", default=None, help="Filter by workspace ID")
    p_rt_cs.add_argument("--json", action="store_true", help="Emit JSON")

    p_rt_ci = rt_sub.add_parser("cache-invalidate", help="Invalidate cached gateway responses for workspace")
    p_rt_ci.add_argument("--workspace", dest="workspace_id", default="default", help="Workspace ID")
    p_rt_ci.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- policies ----------------------------------------------------------
    p_policies = sub.add_parser("policies", help="Inspect, simulate & delete declarative ABAC policies")
    pol_sub = p_policies.add_subparsers(dest="policies_verb", metavar="verb")

    p_pol_ls = pol_sub.add_parser("list", help="List ABAC policy rules")
    p_pol_ls.add_argument("--workspace", dest="workspace_id", default=None, help="Filter by workspace ID")
    p_pol_ls.add_argument("--json", action="store_true", help="Emit JSON")

    p_pol_sim = pol_sub.add_parser("simulate", help="Simulate ABAC policy decision")
    p_pol_sim.add_argument("action", help="Action string to evaluate (e.g. workflow:run)")
    p_pol_sim.add_argument("--workspace", dest="workspace_id", default="default", help="Workspace ID")
    p_pol_sim.add_argument("--role", default="member", help="Simulated actor role")
    p_pol_sim.add_argument("--json", action="store_true", help="Emit JSON")

    p_pol_del = pol_sub.add_parser("delete", help="Delete ABAC policy rule by ID")
    p_pol_del.add_argument("policy_id", help="Policy ID")
    p_pol_del.add_argument("--json", action="store_true", help="Emit JSON")

    # ---- quotas ------------------------------------------------------------
    p_quotas = sub.add_parser("quotas", help="Manage dynamic tenant rate limits & USD spend quotas")
    qt_sub = p_quotas.add_subparsers(dest="quotas_verb", metavar="verb")

    p_qt_ls = qt_sub.add_parser("list", help="List dynamic tenant quotas")
    p_qt_ls.add_argument("--org", dest="org_id", default=None, help="Filter by organization ID")
    p_qt_ls.add_argument("--json", action="store_true", help="Emit JSON")

    p_qt_get = qt_sub.add_parser("get", help="Get tenant quota by tenant/workspace ID")
    p_qt_get.add_argument("tenant_id", help="Tenant or workspace ID")
    p_qt_get.add_argument("--json", action="store_true", help="Emit JSON")

    p_qt_set = qt_sub.add_parser("set", help="Create or update tenant rate-limit & budget quota")
    p_qt_set.add_argument("tenant_id", help="Tenant or workspace ID")
    p_qt_set.add_argument("--rpm", type=int, default=120, help="Requests per minute limit")
    p_qt_set.add_argument("--burst", type=int, default=30, help="Burst token capacity")
    p_qt_set.add_argument("--max-concurrent", type=int, default=16, help="Max concurrent requests")
    p_qt_set.add_argument("--tpm", type=int, default=0, help="Tokens per minute limit")
    p_qt_set.add_argument("--spend-cap", dest="spend_cap_usd", type=float, default=None, help="Rolling window spend cap USD")
    p_qt_set.add_argument("--soft-budget-ratio", type=float, default=0.80, help="Soft budget warning/downgrade ratio")
    p_qt_set.add_argument("--json", action="store_true", help="Emit JSON")

    p_qt_del = qt_sub.add_parser("delete", help="Delete tenant quota override")
    p_qt_del.add_argument("tenant_id", help="Tenant or workspace ID")
    p_qt_del.add_argument("--json", action="store_true", help="Emit JSON")

    return (
        p_usage,
        p_gateway,
        p_board,
        p_compare,
        p_research,
        p_worktrees,
        p_goals,
        p_remote,
        p_share,
        p_voice,
        p_translate,
        p_live,
        p_approvals,
        p_analytics,
        p_compliance,
        p_routing,
        p_policies,
        p_quotas,
    )
