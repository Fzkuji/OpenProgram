"""Top-level OpenProgram CLI argument grammar.

This module contains declarations only. Command execution remains in
``openprogram.interfaces.cli.application`` so documentation and tests can inspect the parser without
mixing its structure with dispatch logic.
"""

import argparse
from collections.abc import Sequence

from openprogram.host._platform.language import current


def _add_provider_args(parser):
    """Add --provider and --model arguments to a subcommand parser."""
    parser.add_argument(
        "--provider", "-p",
        default=None,
        help="LLM provider: claude-code, openai-codex, gemini-cli, anthropic, openai, gemini. "
             "Auto-detected if not specified.",
    )
    parser.add_argument(
        "--model", "-m",
        default=None,
        help="Model name override (e.g. sonnet, gpt-4o, claude-sonnet-4-6).",
    )




#: What ``--output-format`` takes.
OUTPUT_FORMATS = ("text", "json", "stream-json")

#: What ``--input-format`` takes.
INPUT_FORMATS = ("text", "stream-json")


def _add_headless_options(parser, *, suppress: bool) -> None:
    """The ``--print`` options added for headless runs, on the top level and
    on ``tui`` (where an option written before the verb must not be reset)."""
    default = (lambda value: argparse.SUPPRESS) if suppress else (lambda value: value)
    parser.add_argument("--standalone", action="store_true", default=default(False),
        help="Run in this process instead of the running App's Worker")
    parser.add_argument("--output-format", dest="output_format", choices=OUTPUT_FORMATS,
        default=default(None),
        help="What a --print call writes on stdout: text (the reply), json (one "
             "record of how the run ended) or stream-json (one event per line, "
             "init first and result last)")
    parser.add_argument("--input-format", dest="input_format", choices=INPUT_FORMATS,
        default=default(None),
        help="How a --print call reads input from stdin: text (one prompt) or "
             "stream-json (NDJSON turn requests for multi-turn piping)")
    parser.add_argument("--include-partial-messages", dest="include_partial_messages",
        action="store_true", default=default(False),
        help="With --output-format stream-json, also stream text and reasoning deltas")
    parser.add_argument("--permission-mode", dest="print_permission_mode", metavar="MODE",
        choices=("ask", "acceptEdits", "plan", "auto", "bypass"), default=default(None),
        help="Permission mode for this --print turn only (ask, acceptEdits, plan, "
             "auto, bypass); not saved to the conversation")
    parser.add_argument("--continue", "-c", dest="print_continue", action="store_true",
        default=default(False),
        help="Continue the most recently updated conversation of this folder's project")
    parser.add_argument("--session-id", dest="print_session_id", metavar="ID",
        default=default(None),
        help="Start the --print conversation with this id; fails if it exists")
    parser.add_argument("--at", dest="print_at", metavar="REF", default=default(None),
        help="With --resume or --continue: run on this branch, or after this "
             "message (a message inside a branch starts a new branch)")
    parser.add_argument("--no-project-binding", dest="no_project_binding",
        action="store_true", default=default(False),
        help="Do not bind a new --print conversation to this folder: nothing is "
             "written here, the conversation is kept in the profile")
    parser.add_argument("--no-web", dest="no_web", action="store_true",
        default=default(False),
        help="Run this --print turn without any web tool (search, fetch) and "
             "without the provider's own web search")
    parser.add_argument("--max-turns", dest="max_turns", metavar="N", type=int,
        default=default(None),
        help="Limit this --print run to at most N agent rounds")
    parser.add_argument("--max-budget-usd", dest="max_budget_usd", metavar="USD", type=float,
        default=default(None),
        help="Stop this --print run once its model spend reaches USD")
    parser.add_argument("--fallback-model", dest="fallback_models", metavar="PROVIDER/MODEL",
        action="append", default=default(None),
        help="Fallback model for this --print turn if the primary fails "
             "(PROVIDER/MODEL; repeatable or comma-separated)")
    parser.add_argument("--allowed-tools", dest="allowed_tools", metavar="TOOLS",
        action="append", default=default(None),
        help="Restrict this --print turn to these tools (comma-separated or repeatable)")
    parser.add_argument("--disallowed-tools", dest="disallowed_tools", metavar="TOOLS",
        action="append", default=default(None),
        help="Exclude these tools from this --print turn (comma-separated or repeatable)")
    parser.add_argument("--append-system-prompt", dest="append_system_prompt", metavar="TEXT",
        default=default(None),
        help="Append extra instructions to the system prompt for this --print turn only")


_BRANCH_SUBVERBS = frozenset({"list", "checkout", "rename", "delete", "fork"})


def _normalize_sessions_branches_argv(argv: list[str]) -> list[str]:
    """Rewrite ``sessions branches <target> ...`` to ``sessions branches list <target> ...``."""
    idx = 0
    while idx < len(argv):
        tok = argv[idx]
        if tok == "--profile" and idx + 1 < len(argv):
            idx += 2
            continue
        if tok.startswith("--profile="):
            idx += 1
            continue
        break
    if idx + 1 >= len(argv) or argv[idx] != "sessions" or argv[idx + 1] != "branches":
        return argv
    tail = argv[idx + 2:]
    if any(tok in ("-h", "--help") for tok in tail):
        return argv
    first_pos = next((tok for tok in tail if not tok.startswith("-")), None)
    if first_pos is not None and first_pos not in _BRANCH_SUBVERBS:
        return [*argv[:idx + 2], "list", *tail]
    return argv


class _OpenProgramArgumentParser(argparse.ArgumentParser):
    def parse_known_args(self, args=None, namespace=None):
        import sys as _sys

        raw = list(_sys.argv[1:] if args is None else args)
        return super().parse_known_args(_normalize_sessions_branches_argv(raw), namespace)

    def _check_value(self, action, value):
        if isinstance(action, argparse._SubParsersAction) and value not in action.choices:
            from openprogram.interfaces.cli.usage import unknown_command

            unknown_command(self, value)
            self.exit(2)
        super()._check_value(action, value)

    def _get_formatter(self):
        formatter = super()._get_formatter()
        if current() != "zh":
            return formatter
        from openprogram.interfaces.cli.help_language import fit_formatter

        return fit_formatter(formatter)

    def format_help(self):
        if current() != "zh":
            return super().format_help()
        from openprogram.interfaces.cli.help_language import help_in_chinese

        return help_in_chinese(self, super().format_help)

    def error(self, message):
        from openprogram.interfaces.cli.usage import refuse

        refuse(self, message)
        self.exit(2)

    def print_commands(self) -> None:
        """The sub-commands in short, for a command typed without one."""
        from openprogram.interfaces.cli.usage import print_commands

        print_commands(self)


def _create_root_parser() -> argparse.ArgumentParser:
    """Create the top-level parser with its epilog and chat-mode options."""
    parser = _OpenProgramArgumentParser(
        prog="openprogram",
        description="OpenProgram — build, run, and chat with agentic programs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "commands:\n"
            "  chat / run\n"
            "    (none)          open the chat (terminal UI)\n"
            "    web             open the browser UI at http://localhost:18100\n"
            "    --print \"...\"   one-shot prompt; print reply and exit\n"
            "                    (--model provider/id, --effort LEVEL,\n"
            "                    --usage-file PATH, --transcript-file PATH)\n"
            "                    exit: 0 done, 1 failed, 2 usage, 3/4 structured\n"
            "                    output unsupported/failed, 129 SIGHUP,\n"
            "                    130 SIGINT, 143 SIGTERM or SIGBREAK\n"
            "    --resume <id>   resume a prior chat session\n"
            "\n"
            "  background service\n"
            "    status          is the background service running? (PID, port, uptime)\n"
            "    stop            stop it (web UI stays up until you do)\n"
            "    restart         restart it (after changing code / config)\n"
            "    upgrade         update the code, then restart only if it works\n"
            "\n"
            "  setup & config\n"
            "    setup           first-run setup wizard\n"
            "    providers       manage LLM providers / keys (login, available, status)\n"
            "    models          manage enabled models, custom entries, and default model\n"
            "    gateway         connect external agents and inspect quotas\n"
            "    harnesses       inspect and update external execution harnesses\n"
            "    voice           configure speech-to-text and transcribe audio\n"
            "    live-control    see whether Live Control is on, or stop it\n"
            "    remote-access   configure Same Wi-Fi and Anywhere remote access\n"
            "    share           links to a conversation or a page, served by this computer\n"
            "    config          view / change settings\n"
            "    language        language of the command line and the terminal: auto, en, zh\n"
            "    permissions     explain, test, and apply permission rule presets\n"
            "    recordings      record, replay, inspect, and prune provider calls\n"
            "    ports           show / set the web UI ports\n"
            "    terminal-setup  configure Shift+Enter newline in terminal UI\n"
            "    mcp             manage MCP servers\n"
            "\n"
            "  content\n"
            "    agents          manage agents (model, skills, tools per persona)\n"
            "    projects        manage workspace projects and per-project settings\n"
            "    sessions        manage chat sessions\n"
            "    chat-link       print a link that prepares a new conversation\n"
            "    goals           manage autonomous session goals and budgets\n"
            "    compare         one message to several models, replies side by side\n"
            "    translate       a Word, PowerPoint, Excel or PDF file in another language\n"
            "    research        research a question in depth, report with numbered sources\n"
            "    board           the tasks of a project: add, start, accept, let an agent plan\n"
            "    worktrees       manage isolated git worktrees for agent tasks\n"
            "    scheduler       manage scheduled tasks (once, recurring, monitor, event, webhook)\n"
            "    subagent        spawn, inspect, or merge subagent sessions\n"
            "    execution       inspect or control running executions\n"
            "    jobs            inspect background job resource state\n"
            "    transcript      export or inspect conversation transcripts\n"
            "    trace           inspect persisted session traces and token usage\n"
            "    usage           inspect token usage, cost trends, and tuning\n"
            "    programs        list, run, check, install and enable Programs\n"
            "    skills          manage the SKILL.md registry\n"
            "    routines        run, schedule and share work saved as a routine\n"
            "    plugins         manage installed plugins\n"
            "    references      name folders and repositories for @name in messages\n"
            "    channels        chat-channel bots (Telegram, Discord, Slack, WeChat, Feishu, DingTalk)\n"
            "    machines        computers OpenProgram reaches; where conversations run\n"
            "    computers       same setup on your paired computers; move conversations between them\n"
            "    mesh            serverless P2P multi-computer mesh network & sync\n"
            "    memory          inspect / manage persistent memory\n"
            "    knowledge       collections of documents that conversations search\n"
            "    gitlab          GitLab servers and sign-in for merge requests\n"
            "    trash           list / restore / clean recoverable deletions\n"
            "    backup          snapshot / restore your profile state\n"
            "    storage         what uses the disk, by kind and by conversation; clear it\n"
            "    import          bring over the setup of Claude Code, Codex, Cursor, ...\n"
            "\n"
            "  maintenance\n"
            "    doctor          health checks\n"
            "    diagnostics     inspect runtime diagnostics and health\n"
            "    performance     run local performance checks\n"
            "    features        list / install / update / uninstall optional downloads\n"
            "    rescue          diagnose problems, print fix commands\n"
            "    versions        list kept versions or roll back\n"
            "    self-update     inspect or explicitly recover an in-chat App update\n"
            "    dev             development instance: status, deploy, sign-in\n"
            "    logs            view log files\n"
            "    acp             serve Agent Client Protocol on stdio\n"
            "    worker install  run as a login service (auto-start, crash-restart)\n"
            "    completion      emit a shell autocompletion script\n"
            "    uninstall       remove OpenProgram; asks whether to keep your data\n"
            "\n"
            "Run `openprogram <command> -h` for a command's own help "
            "(e.g. `openprogram providers -h`)."
        ),
    )
    # Top-level options for bare ``openprogram`` (chat mode). All other
    # modes are subcommands — see ``openprogram web``, ``openprogram
    # programs``, etc. The ``--web`` / ``--cli`` / ``--tui`` / ``--no-tui``
    # flags from earlier versions are gone; use the equivalent verb
    # (``openprogram web``) or just bare ``openprogram`` (chat).
    parser.add_argument("--print", "-p", dest="print_prompt", metavar="PROMPT",
        nargs="?", const="-",
        help="One-shot prompt; send, print reply, exit. '-' or no value reads the "
             "prompt from stdin; text with piped stdin appends it as a <stdin> block")
    _add_headless_options(parser, suppress=False)
    from openprogram.host._platform.environment import package_version as _resolve_package_version
    from openprogram.interfaces.cli.build_info import version_text
    package_version = _resolve_package_version() or "unknown"
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {version_text(package_version)}",
    )
    parser.add_argument("--json-schema", dest="json_schema", metavar="PATH",
        help="Require JSON Schema output for a one-shot --print call; '-' reads stdin")
    parser.add_argument("--model", dest="print_model", metavar="PROVIDER/MODEL",
        help="Model for a one-shot --print call in a new conversation, "
             "e.g. anthropic/claude-sonnet-4-6; the provider needs a saved key "
             "(`openprogram providers login <provider> --api-key-stdin`)")
    parser.add_argument("--effort", dest="print_effort", metavar="LEVEL",
        choices=("off", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"),
        help="Reasoning effort for a one-shot --print call (off, minimal, low, "
             "medium, high, xhigh, max, ultra, persistent; none is off); without it the Agent's own "
             "effort applies. Not saved to the conversation")
    parser.add_argument("--usage-file", dest="usage_file", metavar="PATH",
        help="After a one-shot --print call, write its token usage, cost, "
             "model, rounds and how it ended to PATH as JSON")
    parser.add_argument("--transcript-file", dest="transcript_file", metavar="PATH",
        help="After a one-shot --print call, write its turn to PATH as JSON lines: "
             "every model request, reply text, tool call with its arguments and "
             "tool result, in order, with times")
    parser.add_argument("--profile", default=None,
        help="State-dir profile name. Reroutes config/sessions/logs to "
             "~/.openprogram-<name>/ so parallel workspaces don't share state. "
             "Env: OPENPROGRAM_PROFILE.")
    parser.add_argument("--resume", default=None, metavar="SESSION_ID",
        help="Resume a prior CLI chat session. Find ids via "
             "`openprogram sessions list` or the Web UI sidebar.")
    parser.add_argument("--no-alt-screen", action="store_true",
        help="Render the TUI inline and preserve terminal scrollback.")
    parser.add_argument("--screen-reader", action="store_true",
        help="Use an assistive-technology-friendly inline TUI without mouse tracking.")
    parser.add_argument("--private", action="store_true",
        help="Start the terminal chat with a private chat: kept nowhere, deleted when you leave it. "
             "With --print: the call's conversation is deleted once its output is written.")
    return parser


def _add_maintenance_commands(sub):
    """Add rescue, dev, self-update, logs and completion."""
    # ---- rescue (crestodian-style first-aid diagnostic) -------------------
    sub.add_parser(
        "rescue",
        help="Diagnose common openprogram problems and print fix commands "
             "(deterministic — works when LLM/agent path is broken)",
    )
    p_dev = sub.add_parser("dev",
        help="The development instance (port 18200) beside the official App")
    dev_sub = p_dev.add_subparsers(dest="dev_verb", metavar="verb")
    p_dev_status = dev_sub.add_parser("status",
        help="Show both instances and the dev commits not deployed yet")
    p_dev_status.add_argument("--json", action="store_true", help="Emit JSON")
    p_dev_deploy = dev_sub.add_parser("deploy",
        help="Build a commit into the development instance and restart only what it changed")
    p_dev_deploy.add_argument("ref", nargs="?", default="dev",
        help="Commit or branch to deploy (default: dev)")
    p_dev_deploy.add_argument("--json", action="store_true",
        help="Emit what was restarted, why, and how long each phase took as JSON")
    p_dev_checks = dev_sub.add_parser("checks",
        help="Show which checks a deploy makes, or switch one on or off for this machine")
    p_dev_checks.add_argument("check", nargs="?", choices=("harness", "performance", "docs", "gate", "uncommitted", "all"),
        help="Check to switch; without it, list them all")
    p_dev_checks.add_argument("state", nargs="?", choices=("on", "off"),
        help="Whether later deploys make this check")
    p_dev_checks.add_argument("--json", action="store_true", help="Emit JSON")
    p_dev_open = dev_sub.add_parser("open",
        help="Open the development instance in the default browser or desktop App, signed in")
    p_dev_open.add_argument("--app", action="store_true",
        help="Open /Applications/OpenProgram Dev.app instead of the browser (macOS)")
    p_dev_open.add_argument("-s", "--session", default=None,
        help="Jump directly to this session id once opened")
    dev_sub.add_parser("copy-models",
        help="Copy the stable instance's provider settings, API keys and "
             "CLI-delegated logins to the development instance (OAuth logins "
             "are not shared)")
    p_dev_auth_url = dev_sub.add_parser("auth-url",
        help="Print a sign-in link for the development instance; a deploy "
             "that restarts its worker makes earlier links and browser "
             "sign-ins expire")
    p_dev_auth_url.add_argument("-s", "--session", default=None,
        help="Include ?open_session=<id> so opening the link jumps straight to the session")
    p_dev_live = dev_sub.add_parser("live",
        help="Hot-reload Web UI edits on the development instance without restarting or rebuilding")
    p_dev_live.add_argument("live_action", nargs="?", choices=("start", "stop", "status"), default="start",
        help="Start, stop, or inspect the live HMR frontend proxy (default: start)")
    p_dev_live.add_argument("--port", type=int, default=18201,
        help="Local port for the managed Next.js dev server (default: 18201)")
    p_dev_live.add_argument("--json", action="store_true", help="Emit JSON")
    p_versions = sub.add_parser("versions",
        help="List the versions this install keeps, or go back to one; runs outside every version")
    versions_sub = p_versions.add_subparsers(dest="versions_verb", metavar="verb", required=True)
    versions_sub.add_parser("list",
        help="List retained versions with their commit, date and which is current, last good or previous good")
    p_versions_use = versions_sub.add_parser("use",
        help="Stop the worker, switch to a retained version and start it")
    p_versions_use.add_argument("version", help="Version id from `openprogram versions list`")
    p_versions_restore = versions_sub.add_parser("restore-data",
        help="Restore a data snapshot taken before a destructive migration, with the worker stopped")
    p_versions_restore.add_argument("backup", help="Backup name, starting with pre-switch-")
    versions_sub.add_parser("rebuild-pointer",
        help="Rebuild a lost version pointer from the newest version on the local line")
    p_self_update = sub.add_parser("self-update", help="Inspect or explicitly recover a conversational App update")
    self_update_sub = p_self_update.add_subparsers(dest="self_update_verb", required=True)
    p_self_status = self_update_sub.add_parser("status", help="Read update maintenance and owner recovery status")
    p_self_status.add_argument("update_id", nargs="?")
    p_self_status.add_argument("--json", action="store_true", help="Emit JSON")
    p_self_repair = self_update_sub.add_parser("repair", help="Confirm a bounded recovery using the original trusted controller")
    p_self_repair.add_argument("update_id", help="Exact update id to inspect and confirm interactively")

    # ---- logs (structured log viewer) -------------------------------------
    p_logs = sub.add_parser(
        "logs",
        help="Inspect worker / runtime / ink-startup log files",
    )
    logs_sub = p_logs.add_subparsers(dest="logs_verb", metavar="verb")
    logs_sub.add_parser("list", help="Show all log files (size, age)")
    p_l_path = logs_sub.add_parser("path", help="Print absolute path to a log")
    p_l_path.add_argument("name", nargs="?", default=None,
        help="Log name (worker / runtime / ink). Default: worker.")
    p_l_tail = logs_sub.add_parser("tail", help="Print last N lines (optionally follow)")
    p_l_tail.add_argument("name", nargs="?", default=None,
        help="Log name (worker / runtime / ink). Default: worker.")
    p_l_tail.add_argument("-n", "--lines", type=int, default=50,
        help="Number of trailing lines to print (default 50)")
    p_l_tail.add_argument("-f", "--follow", action="store_true",
        help="Keep streaming new appends until Ctrl-C")

    # ---- completion (shell autocomplete) ----------------------------------
    p_completion = sub.add_parser(
        "completion",
        help="Emit shell autocompletion script (bash / zsh / powershell)",
    )
    p_completion.add_argument(
        "shell",
        choices=["bash", "zsh", "powershell", "pwsh"],
        help="Target shell — pipe stdout into your shell rc or eval it.",
    )
    return p_logs


def _add_chat_command(sub):
    """Add the ``tui`` verb (alias ``chat``) for the default chat mode."""
    # ---- tui (alias: chat) — explicit verb for the default chat mode -----
    # Bare ``openprogram`` already launches the terminal UI; this verb
    # lets users write ``openprogram tui`` for clarity and parity with
    # other verbs (``openprogram web``, ``openprogram programs``, etc).
    # ``chat`` is accepted as an alias because it reads more naturally
    # for newcomers. Both ``--print`` and ``--resume`` are re-declared
    # on the subparser so they work after the verb
    # (``openprogram tui --print "hi"``) the same way they work at top
    # level (``openprogram --print "hi"``).
    p_tui = sub.add_parser(
        "tui",
        aliases=["chat"],
        help="Launch the terminal UI (Ink when raw input is available, "
             "otherwise Rich). Same as running `openprogram` with no verb.",
    )
    # Suppress subparser defaults so an option written before the verb is not
    # overwritten while still accepting the more natural post-verb form.
    p_tui.add_argument("--print", "-p", dest="print_prompt", metavar="PROMPT",
        nargs="?", const="-", default=argparse.SUPPRESS,
        help="One-shot prompt; send, print reply, exit")
    _add_headless_options(p_tui, suppress=True)
    p_tui.add_argument("--json-schema", dest="json_schema", metavar="PATH",
        default=argparse.SUPPRESS,
        help="Require JSON Schema output for a one-shot --print call; '-' reads stdin")
    p_tui.add_argument("--model", dest="print_model", metavar="PROVIDER/MODEL",
        default=argparse.SUPPRESS,
        help="Model for a one-shot --print call in a new conversation")
    p_tui.add_argument("--effort", dest="print_effort", metavar="LEVEL",
        choices=("off", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"),
        default=argparse.SUPPRESS,
        help="Reasoning effort for a one-shot --print call")
    p_tui.add_argument("--usage-file", dest="usage_file", metavar="PATH",
        default=argparse.SUPPRESS,
        help="After a one-shot --print call, write its usage summary to PATH as JSON")
    p_tui.add_argument("--transcript-file", dest="transcript_file", metavar="PATH",
        default=argparse.SUPPRESS,
        help="After a one-shot --print call, write its turn to PATH as JSON lines")
    p_tui.add_argument("--resume", default=argparse.SUPPRESS, metavar="SESSION_ID",
        help="Resume a prior CLI chat session.")
    p_tui.add_argument("--no-alt-screen", action="store_true", default=argparse.SUPPRESS,
        help="Render inline and preserve terminal scrollback.")
    p_tui.add_argument("--screen-reader", action="store_true", default=argparse.SUPPRESS,
        help="Use an assistive-technology-friendly inline TUI without mouse tracking.")
    p_tui.add_argument("--private", action="store_true", default=argparse.SUPPRESS,
        help="Start with a private chat: kept nowhere, deleted when you leave it.")


def _add_programs_command(sub):
    """Add the ``programs`` group."""
    # ---- programs ---------------------------------------------------------
    # One group for every Program: built-in tools and applications, and the
    # user's Programs in ~/.openprogram/programs/.
    p_programs = sub.add_parser(
        "programs",
        help="List, run, check, install and enable Programs",
        description=(
            "Programs are everything the Agent can use: built-in tools, built-in "
            "applications, and your own Programs in ~/.openprogram/programs/<name>/. "
            "A Program there is a Python package with PROGRAM_ENTRIES (its own Git "
            "repository; only a clean, committed package loads), an application "
            "directory with application.json, or both. Applications installed from "
            "elsewhere are recorded in ~/.openprogram/programs/catalog.json and load "
            "from their own directory."
        ),
    )
    programs_sub = p_programs.add_subparsers(dest="programs_verb", metavar="verb")
    p_p_list = programs_sub.add_parser(
        "list",
        help="List every Program with its kind, owner, load state, directory and exposure tiers",
        description=(
            "Lists built-in tools, built-in applications, your packages and applications, "
            "and installed harnesses, with each entry's exposure tier (resident, deferred or "
            "hidden). Applications other than the built-in ones load in the background "
            "service; their state here comes from the catalog."
        ),
    )
    p_p_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_p_run = programs_sub.add_parser(
        "run",
        help="Run a Program entry, or start an application operation",
        description=(
            "With one name, calls that Program entry in this process with --arg values. "
            "With an application id and an operation, starts that Agent-visible operation "
            "in the background service and prints its run; follow it with "
            "`openprogram programs status RUN_ID`."
        ),
    )
    p_p_run.add_argument("name", help="Entry name, or an application id when OPERATION is given")
    p_p_run.add_argument("operation", nargs="?", default=None,
        help="Application operation to start (one marked agent: true)")
    p_p_run.add_argument("--arg", "-a", action="append", default=[],
        help="Entry argument as key=value (repeatable)")
    p_p_run.add_argument("--input", default="{}", help="Operation input as JSON")
    p_p_run.add_argument("--project", default="", help="Project ID for a project-scoped application")
    p_p_run.add_argument("--request-key", default=None, help="Stable key that makes a retried start safe")
    _add_provider_args(p_p_run)
    for verb, text in (("status", "Show an application operation run and its events"),
                       ("cancel", "Cancel an application operation run")):
        programs_sub.add_parser(verb, help=text).add_argument("run_id", help="Run ID printed by run")
    p_p_check = programs_sub.add_parser(
        "check",
        help="Validate a Program; test and commit a package so it can be called",
        description=(
            "For a Python package: imports it in a separate process, checks PROGRAM_ENTRIES, "
            "runs tests/ in the OS sandbox and commits to the package's own Git repository "
            "when everything passes; the committed version is what loads. For an "
            "application directory: validates application.json, the package tree and the "
            "backend's declared operations. A directory with both gets both checks."
        ),
    )
    p_p_check.add_argument("directory", help="Program directory, e.g. ~/.openprogram/programs/<name>")
    p_p_check.add_argument("-m", "--message", default="", help="Commit message")
    p_p_check.add_argument("--json", action="store_true", help="Emit a JSON report")
    p_p_inst = programs_sub.add_parser(
        "install",
        help="Install a Program from a directory or a git source",
        description=(
            "A local application directory is recorded in the catalog and loads from where "
            "it is; nothing is copied. A local package repository, a git URL or GitHub "
            "owner/repo is cloned into ~/.openprogram/programs/<name>; an application in the "
            "clone is recorded, a harness (<package>/agentics/__init__.py) gets its declared "
            "dependencies."
        ),
    )
    p_p_inst.add_argument("source",
        help="Directory, git URL or GitHub owner/repo")
    p_p_inst.add_argument("--upgrade", "-U", action="store_true",
        help="Pull the latest commits of an existing clone")
    p_p_inst.add_argument("--replace", action="store_true",
        help="Accept a changed digest for an already recorded application")
    p_p_inst.add_argument("--trust", action="store_true",
        help="Authorize the reviewed Python backend of an application to run, "
             "and files.project.write to write project files")
    p_p_un = programs_sub.add_parser(
        "uninstall",
        help="Unregister an application, or set aside a directory in ~/.openprogram/programs",
        description=(
            "An application id is unregistered; its data is kept and a compatible reinstall "
            "restores it. A directory name in ~/.openprogram/programs/ is moved to "
            "~/.openprogram/programs/.removed/, never deleted."
        ),
    )
    p_p_un.add_argument("name", help="Application id or directory name")
    p_p_exp = programs_sub.add_parser(
        "export",
        help="Export an application as software of its own",
        description=(
            "Writes the application package, a launcher and, when this OpenProgram runs on a "
            "Python that can be copied (the App's runtime), that Python trimmed to what one "
            "application needs, into a macOS .app or a folder. Launched, it runs the "
            "application's operations, state and recordings without the App, in its own "
            "window and data folder, and takes model and voice settings from this "
            "computer's OpenProgram. No settings, keys or data are copied. Applications "
            "that declare chat or have project scope cannot run on their own."
        ),
    )
    p_p_exp.add_argument("name", help="Application id (built in or installed) or application folder")
    p_p_exp.add_argument("--output", "-o", default=".", help="Folder to write into (default: here)")
    p_p_exp.add_argument("--format", choices=("app", "dir"), default=None,
        help="A macOS .app (default on macOS) or a folder with run.sh and run.cmd")
    p_p_exp.add_argument("--python", choices=("auto", "bundle", "reference"), default="auto",
        help="Copy the Python runtime into the export (bundle), name this one (reference), "
             "or copy it when it can be copied (auto)")
    p_p_exp.add_argument("--json", action="store_true", help="Emit JSON")
    for verb, text in (("enable", "Enable an application, built in or installed: its UI, resource, "
                                  "services and entries load"),
                       ("disable", "Disable an application, built in or installed: its UI, resource, "
                                   "services and entries are removed (tools cannot be disabled)")):
        programs_sub.add_parser(verb, help=text).add_argument("id", help="Application id")
    return p_programs


def _add_skills_and_plugins_commands(sub):
    """Add the ``skills`` and ``plugins`` groups."""
    # ---- skills -----------------------------------------------------------
    p_skills = sub.add_parser("skills", help="Manage SKILL.md registry")
    skills_sub = p_skills.add_subparsers(dest="skills_verb", metavar="verb")
    p_sk_list = skills_sub.add_parser("list", help="List discovered skills")
    p_sk_list.add_argument("--dir", "-d", action="append", default=None,
        help="Override search dir (repeatable). Default: every source, with this folder's skills/")
    p_sk_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_sk_doc = skills_sub.add_parser("doctor", help="Scan skill dirs for problems")
    p_sk_doc.add_argument("--dir", "-d", action="append", default=None, help="Skill directory to scan (repeatable; default: standard dirs)")
    p_sk_inst = skills_sub.add_parser("install",
        help="Install a skill from ClawHub or a discovery source")
    p_sk_inst.add_argument("spec",
        help="Skill slug (default source: ClawHub). Or 'clawhub:<slug>' / 'github:owner/repo' prefix form.")
    p_sk_inst.add_argument("--source", "-s", default=None,
        help="Discovery source URL (clawhub://, https://github.com/..., or JSON index)")

    p_sk_search = skills_sub.add_parser("search",
        help="Search for skills in a discovery source (default: ClawHub)")
    p_sk_search.add_argument("query", help="Query string")
    p_sk_search.add_argument("--source", "-s", default=None, help="Limit the search to one skill source/registry")
    p_sk_search.add_argument("--limit", "-n", type=int, default=20, help="Maximum results to show (default: 20)")

    p_sk_update = skills_sub.add_parser("update",
        help="Re-pull outdated skills (compare local SKILL.md hash against upstream)")
    p_sk_update.add_argument("name", nargs="?",
        help="Skill name to update (omit when --all is set)")
    p_sk_update.add_argument("--all", action="store_true",
        help="Update every outdated skill across all registered sources")

    p_sk_remove = skills_sub.add_parser("remove",
        help="Delete an installed skill (project/user/remote-cache only)")
    p_sk_remove.add_argument("name", help="Skill name")

    p_sk_trust = skills_sub.add_parser("trust",
        help="Show a skill of this folder's project and trust it, so its conversations can use it")
    p_sk_trust.add_argument("name", help="Skill name")

    # ---- routines ---------------------------------------------------------
    p_routines = sub.add_parser("routines",
        help="Run, schedule and share work that was saved as a routine")
    routines_sub = p_routines.add_subparsers(dest="routines_verb", metavar="verb")
    p_ro_list = routines_sub.add_parser("list", help="List the saved routines with their inputs and schedules")
    p_ro_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_ro_show = routines_sub.add_parser("show", help="Show a routine's inputs, steps, checks and corrections")
    p_ro_show.add_argument("name", help="Routine name")
    p_ro_show.add_argument("--json", action="store_true", help="Emit JSON")
    p_ro_run = routines_sub.add_parser("run", help="Run a routine in a new conversation and print the reply")
    p_ro_run.add_argument("name", help="Routine name")
    p_ro_run.add_argument("inputs", nargs="*", metavar="INPUT=VALUE",
        help="Inputs of this run; one that is left out takes the routine's default")
    p_ro_run.add_argument("--model", default=None, metavar="PROVIDER/MODEL", help="Model of this run")
    p_ro_schedule = routines_sub.add_parser("schedule",
        help="Run a routine again and again; without CRON, show its schedule")
    p_ro_schedule.add_argument("name", help="Routine name")
    p_ro_schedule.add_argument("cron", nargs="?", default="", metavar="CRON",
        help='Five-field cron expression in local time, for example "0 9 * * 1", or off to end the schedule')
    p_ro_schedule.add_argument("inputs", nargs="*", metavar="INPUT=VALUE", help="Inputs of every scheduled run")
    p_ro_undo = routines_sub.add_parser("undo", help="Take the last change of a routine back; again, and the change returns")
    p_ro_undo.add_argument("name", help="Routine name")
    p_ro_export = routines_sub.add_parser("export", help="Write a routine to one file to share, without its schedule")
    p_ro_export.add_argument("name", help="Routine name")
    p_ro_export.add_argument("file", nargs="?", default="",
        help="File or folder to write to (the current folder by default), or - for standard output")
    p_ro_import = routines_sub.add_parser("import", help="Show the routine in a file; --save keeps it")
    p_ro_import.add_argument("file", help="A routine's file")
    p_ro_import.add_argument("--save", action="store_true", help="Save it after you have read it")
    p_ro_import.add_argument("--name", default=None, help="Save it under this name")
    p_ro_import.add_argument("--replace", action="store_true", help="Replace the saved routine of the same name")
    p_ro_remove = routines_sub.add_parser("remove", help="Delete a routine and its schedule")
    p_ro_remove.add_argument("name", help="Routine name")
    p_routines.set_defaults(_cmd_parser=p_routines)

    # ---- chat-link --------------------------------------------------------
    p_chat_link = sub.add_parser("chat-link",
        help="Print a link that prepares a new conversation; it is read and sent by whoever opens it")
    p_chat_link.add_argument("message", nargs="*", help="Text of the message box, at most 10,000 characters; - reads standard input")
    p_chat_link.add_argument("--project", default="", help="Project to choose: its name, folder or id")
    p_chat_link.add_argument("--model", default="", metavar="PROVIDER/MODEL", help="Model to choose")
    p_chat_link.add_argument("--web", action="store_true",
        help="A link to this computer's web page instead of the desktop App (openprogram://)")

    # ---- references -------------------------------------------------------
    p_references = sub.add_parser("references",
        help="Name folders and repositories that @name in a message refers to")
    references_sub = p_references.add_subparsers(dest="references_verb", metavar="verb")
    p_ref_list = references_sub.add_parser("list", help="List the registered references")
    p_ref_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_ref_add = references_sub.add_parser("add",
        help="Register a folder or a repository URL under a name (replaces that name)")
    p_ref_add.add_argument("name", help="The name @name refers to: letters, digits, '.', '_', '-'")
    p_ref_add.add_argument("target",
        help="A folder (relative to the current directory, or absolute), or an https://, "
             "ssh:// or git@host:path repository URL, cloned into the profile's references folder")
    p_ref_add.add_argument("--writable", action="store_true",
        help="Let the agent write in the folder (references are read-only otherwise; "
             "a cloned repository is always read-only)")
    p_ref_add.add_argument("--branch", default=None, help="Branch of a repository to clone")
    p_ref_add.add_argument("--description", default=None,
        help="When the reference is useful; shown to the model next to its name")
    p_ref_remove = references_sub.add_parser("remove",
        help="Unregister a reference (a clone no other reference uses is deleted)")
    p_ref_remove.add_argument("name", help="Reference name")
    p_ref_refresh = references_sub.add_parser("refresh",
        help="Update a cloned repository to its remote branch")
    p_ref_refresh.add_argument("name", help="Reference name")
    p_references.set_defaults(_cmd_parser=p_references)

    # ---- knowledge --------------------------------------------------------
    p_knowledge = sub.add_parser("knowledge",
        help="Collections of files, folders, web pages and notes that conversations search")
    knowledge_sub = p_knowledge.add_subparsers(dest="knowledge_verb", metavar="verb")
    p_kn_list = knowledge_sub.add_parser("list", help="List the collections and who uses them")
    p_kn_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_kn_show = knowledge_sub.add_parser("show", help="Show the sources of a collection and what could not be read")
    p_kn_show.add_argument("name", help="Name of the collection")
    p_kn_show.add_argument("--json", action="store_true", help="Emit JSON")
    p_kn_add = knowledge_sub.add_parser("add",
        help="Add files, folders and web pages to a collection and read them; makes the collection when it is new")
    p_kn_add.add_argument("name", help="Name of the collection")
    p_kn_add.add_argument("targets", nargs="*", metavar="target", help="A file, a folder or an http(s) address")
    p_kn_add.add_argument("--json", action="store_true", help="Emit JSON")
    p_kn_note = knowledge_sub.add_parser("note", help="Add a note to a collection; makes the collection when it is new")
    p_kn_note.add_argument("name", help="Name of the collection")
    p_kn_note.add_argument("text", nargs="?", default=None, help="Text of the note; read from standard input when left out")
    p_kn_note.add_argument("--title", default=None, help="Title of the note (its first line otherwise)")
    p_kn_note.add_argument("--json", action="store_true", help="Emit JSON")
    p_kn_update = knowledge_sub.add_parser("update",
        help="Read what is new or changed, fetch the web pages again and retry what could not be read")
    p_kn_update.add_argument("names", nargs="*", metavar="name", help="Collections to update; all when left out")
    p_kn_update.add_argument("--json", action="store_true", help="Emit JSON")
    p_kn_search = knowledge_sub.add_parser("search", help="Print the passages a conversation would get for these words")
    p_kn_search.add_argument("words", nargs="+", metavar="word", help="Words to look for")
    p_kn_search.add_argument("--in", dest="collection", default=None, help="Search this collection only")
    p_kn_search.add_argument("--limit", type=int, default=8, help="Passages to print, at most 20 (default 8)")
    p_kn_search.add_argument("--json", action="store_true", help="Emit JSON")
    p_kn_edit = knowledge_sub.add_parser("edit", help="Rename a collection, describe it, or choose who uses it")
    p_kn_edit.add_argument("name", help="Name of the collection")
    p_kn_edit.add_argument("--name", dest="rename", default=None, help="New name")
    p_kn_edit.add_argument("--description", default=None, help="What it holds; the model reads it beside the name")
    p_kn_who = p_kn_edit.add_mutually_exclusive_group()
    p_kn_who.add_argument("--everywhere", action="store_true", help="Every conversation uses it")
    p_kn_who.add_argument("--selected", action="store_true",
        help="Only its projects and Agents use it, and the conversations that choose it")
    p_kn_edit.add_argument("--project", dest="projects", action="append", default=None,
        help="A project that uses it, by name, id or folder; repeat for several, none for no project")
    p_kn_edit.add_argument("--agent", dest="agents", action="append", default=None,
        help="An Agent that uses it, by name or id; repeat for several, none for no Agent")
    p_kn_remove = knowledge_sub.add_parser("remove",
        help="Remove a collection, or one of its sources; the files themselves stay")
    p_kn_remove.add_argument("name", help="Name of the collection")
    p_kn_remove.add_argument("source", nargs="?", default=None, help="Only this source: its id, path, address or title")
    p_kn_remove.add_argument("--forever", action="store_true", help="Delete a collection that was removed before for good")
    p_kn_remove.add_argument("-y", "--yes", action="store_true", help="Delete a note or a copied file without asking")
    p_kn_restore = knowledge_sub.add_parser("restore", help="Bring back a removed collection, for 30 days")
    p_kn_restore.add_argument("name", help="Name of the collection")
    p_knowledge.set_defaults(_cmd_parser=p_knowledge)

    # ---- plugins ----------------------------------------------------------
    p_plugins = sub.add_parser("plugins", help="Manage installed plugins")
    plugins_sub = p_plugins.add_subparsers(dest="plugins_verb", metavar="verb")
    p_pl_list = plugins_sub.add_parser("list", help="List installed plugins")
    p_pl_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_pl_srch = plugins_sub.add_parser("search",
        help="Search configured marketplaces for plugins matching <query>")
    p_pl_srch.add_argument("query", help="Search text to match plugin names/descriptions")
    p_pl_inst = plugins_sub.add_parser("install",
        help="Install a declarative plugin from npm / git / path (a manifest that names code is refused)")
    p_pl_inst.add_argument("source", choices=["npm", "git", "path"], help="Where to install the plugin from")
    p_pl_inst.add_argument("spec", help="Package name / URL / absolute path")
    p_pl_inst.add_argument("--ref", help="Git ref (branch/tag/sha) for source=git")
    p_pl_un = plugins_sub.add_parser("uninstall", help="Remove an installed plugin")
    p_pl_un.add_argument("name", help="Plugin name to uninstall")
    p_pl_up = plugins_sub.add_parser("update",
        help="Re-install (upgrade) plugins from npm")
    p_pl_up.add_argument("name", nargs="?", help="Plugin name (omit when --all)")
    p_pl_up.add_argument("--all", action="store_true", help="Update every installed plugin")
    p_pl_en = plugins_sub.add_parser("enable", help="Enable an installed plugin")
    p_pl_en.add_argument("name", help="Plugin name to enable")
    p_pl_dis = plugins_sub.add_parser("disable", help="Disable a loaded plugin")
    p_pl_dis.add_argument("name", help="Plugin name to disable")
    p_pl_rel = plugins_sub.add_parser("reload",
        help="Re-read a plugin's manifest and files and load it again")
    p_pl_rel.add_argument("name", help="Plugin name to reload")
    p_pl_ins = plugins_sub.add_parser("inspect",
        help="Show what a plugin may contain (manifest keys, hook events), what is refused, "
             "and every registered entry with its exposure tier")
    p_pl_ins.add_argument("--json", action="store_true", help="Emit JSON")
    return p_skills, p_plugins


def _add_diagnostic_commands(sub):
    """Add permissions, doctor, diagnostics, performance and acp."""
    # ---- permission rule diagnostics --------------------------------------
    p_permissions = sub.add_parser("permissions", help="Explain and test permission rules without executing tools")
    permission_sub = p_permissions.add_subparsers(dest="permission_action", required=True)
    for action in ("check", "test"):
        item = permission_sub.add_parser(action, help="Explain one operation" if action == "check" else "Validate expected rule decisions")
        item.add_argument("--rules", required=(action == "test"), metavar="FILE", help="JSON object containing allow, ask and deny rule lists")
        if action == "check":
            item.add_argument("--global", dest="use_global", action="store_true", help="Read rules from global config instead of a rules file")
            item.add_argument("--project", metavar="ID", help="Read merged global + project permission rules")
            item.add_argument("--session", metavar="ID", help="Read merged global + project + session permission rules")
            item.add_argument("--tool", required=True, help="Exact registered tool name")
            item.add_argument("--args", required=True, help="Tool arguments as a JSON object; never executed")
            item.add_argument("--expect", choices=["deny", "ask", "allow", "unmatched"], help="Exit 1 if the rule decision differs")
        else:
            item.add_argument("--cases", required=True, metavar="FILE", help="JSON array of tool, args and expected decision cases")
    permission_sub.add_parser("presets", help="List built-in security policy presets")
    p_apply_preset = permission_sub.add_parser("apply-preset", help="Merge a built-in security preset into global or project rules")
    p_apply_preset.add_argument("preset_id", choices=["standard", "strict", "readonly"], help="Security preset id to apply")
    p_apply_preset.add_argument("--global", dest="use_global", action="store_true", help="Apply preset to global rules (default)")
    p_apply_preset.add_argument("--project", metavar="ID", help="Apply preset to a specific project")
    permission_sub.add_parser("status", help="Show the current security posture summary")
    p_audit = permission_sub.add_parser("audit", help="Show recent metadata-only security audit events")
    p_audit.add_argument("--limit", type=int, default=50, help="Maximum number of events to return")
    p_audit.add_argument("--session", metavar="ID", help="Filter audit events by session id")

    # ---- doctor -----------------------------------------------------------
    p_doctor = sub.add_parser("doctor",
        help="Run sanity checks: python, node, skills, plugins, providers, mcp, cache, worker")
    p_doctor.add_argument("--json", action="store_true", help="Emit JSON")
    p_doctor.add_argument(
        "topic", nargs="?", choices=["credentials"],
        help="credentials: report disabled credential filesystem checks")

    # ---- terminal-setup ---------------------------------------------------
    p_terminal = sub.add_parser("terminal-setup",
        help="Set up this terminal so Shift+Enter adds a new line in the terminal UI",
        description="Detects the terminal and lists the configuration it would change; "
                    "--apply backs each file up and makes the change.")
    p_terminal.add_argument("--apply", action="store_true",
        help="Make the listed changes (without it, only list them)")
    p_terminal.add_argument("--terminal", default=None, metavar="NAME",
        help="Set up this terminal instead of the detected one "
             "(vscode, cursor, windsurf, vscode-insiders, windows-terminal, alacritty, apple-terminal, "
             "iterm2, ghostty, wezterm, kitty)")

    # ---- diagnostics ------------------------------------------------------
    p_diagnostics = sub.add_parser(
        "diagnostics",
        help="Build a redacted support bundle (version, config, logs, probes) as a zip",
    )
    p_diagnostics.add_argument(
        "--output", metavar="PATH",
        help="Write the zip here (default: ./openprogram-diagnostics-<date>.zip)",
    )

    # ---- performance ------------------------------------------------------
    p_performance = sub.add_parser(
        "performance",
        help="Summarize the local performance log (long frames, Worker lag, slow replies)",
    )
    performance_sub = p_performance.add_subparsers(dest="performance_verb", metavar="verb")
    p_performance_report = performance_sub.add_parser(
        "report",
        help="Print the worst long frames, event-loop lags and slow replies of the last days, "
             "and how the running deploy compares with the days before it",
    )
    p_performance_report.add_argument("--days", type=float, default=7.0,
        help="How many days back to read (default: 7)")
    p_performance_report.add_argument("--top", type=int, default=10,
        help="Groups listed per table (default: 10)")
    shown = p_performance_report.add_mutually_exclusive_group()
    shown.add_argument("--execution", metavar="ID",
        help="Show only conversation timings for this execution ID or its local digest")
    shown.add_argument("--since-deploy", action="store_true",
        help="Only the comparison of the running deploy with the days before it")

    # ---- profiles ---------------------------------------------------------
    p_profiles = sub.add_parser(
        "profiles",
        help="List and inspect local OpenProgram profile instances",
    )
    p_profiles.add_argument("--json", action="store_true", help="Emit JSON")
    profiles_sub = p_profiles.add_subparsers(dest="profiles_verb", metavar="verb")
    p_profiles_list = profiles_sub.add_parser("list", help="List all discovered profile instances")
    p_profiles_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON")
    p_profiles_status = profiles_sub.add_parser("status", help="Show status for one or all profiles")
    p_profiles_status.add_argument("name", nargs="?", help="Profile name (omit to show all)")
    p_profiles_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Emit JSON")

    p_acp = sub.add_parser("acp",
        help="Serve the Agent Client Protocol on stdio, for editors like Zed")
    p_acp.add_argument("--agent", default="main",
                       help="Agent id to run sessions as (default: main)")
    p_acp.add_argument("--permission", default=None,
                       choices=["ask", "acceptEdits", "plan", "auto", "bypass"],
                       help="Permission mode for tool calls (default: bypass)")


def _add_features_command(sub):
    """Add ``features``: what is downloaded only when asked (Settings > Features)."""
    p_features = sub.add_parser(
        "features",
        help="List, download or uninstall optional features such as the background browser",
    )
    features_sub = p_features.add_subparsers(dest="features_verb", metavar="verb")
    p_list = features_sub.add_parser("list", help="Each feature, whether it is installed, and your browsers")
    p_list.add_argument("--json", action="store_true", help="The whole report as JSON")
    p_install = features_sub.add_parser("install", help="Download a feature here, showing its progress")
    p_install.add_argument("feature", help="Feature id from `features list`, e.g. background_browser")
    features_sub.add_parser("update", help="Download again now what an earlier version installed")
    p_uninstall = features_sub.add_parser("uninstall", help="Delete a downloaded feature")
    p_uninstall.add_argument("feature", help="Feature id from `features list`")
    return p_features


def _add_trash_and_backup_commands(sub):
    """Add the ``trash`` and ``backup`` groups."""
    # ---- recoverable local deletions -------------------------------------
    p_trash = sub.add_parser(
        "trash",
        help="List or restore what agent commands deleted",
    )
    trash_sub = p_trash.add_subparsers(dest="trash_verb", metavar="verb")
    p_trash_list = trash_sub.add_parser("list", help="List recorded deletions and their status")
    p_trash_restore = trash_sub.add_parser(
        "restore", help="Restore one recorded deletion without overwriting"
    )
    p_trash_restore.add_argument("entry_id", help="Deletion id from `trash list`")
    for p in (p_trash_list, p_trash_restore):
        p.add_argument("--machine", metavar="ID", default=None,
                       help="An SSH or WSL machine, whose trash is kept there")
    trash_sub.add_parser(
        "clean", help="Remove deleted files past the retention settings now"
    )

    # ---- backup -----------------------------------------------------------
    p_backup = sub.add_parser(
        "backup",
        help="Snapshot / restore the profile state dir (memory, sessions, "
             "config, bindings)",
    )
    backup_sub = p_backup.add_subparsers(dest="backup_verb", metavar="verb")
    p_bk_create = backup_sub.add_parser(
        "create", help="Write a tar.gz snapshot into <state>/backups/")
    p_bk_create.add_argument(
        "--include-credentials", action="store_true",
        help="Also archive auth/ and mcp_tokens/ — plaintext secrets, "
             "off by default")
    backup_sub.add_parser("list", help="List existing backups with size + contents")
    p_bk_restore = backup_sub.add_parser(
        "restore", help="Restore a backup over the current state dir")
    p_bk_restore.add_argument(
        "name", help="Backup filename from `backup list`, or a path")
    p_bk_restore.add_argument(
        "--dry-run", action="store_true",
        help="Show what would be overwritten, change nothing")
    p_bk_restore.add_argument(
        "-y", "--yes", action="store_true", help="Skip the confirmation prompt")
    p_bk_prune = backup_sub.add_parser(
        "prune", help="Delete all but the newest N backups")
    p_bk_prune.add_argument(
        "--keep", type=int, default=5,
        help="Number of newest backups to keep (default: 5)")
    return p_trash, p_backup


def _add_storage_commands(sub):
    """Add ``storage`` and ``uninstall``."""
    p_storage = sub.add_parser(
        "storage", help="Show what uses the disk, and clear what may go",
        description="What OpenProgram keeps on this computer by kind, with its size, and the free space of the disk. "
                    "Sizes from the last day are shown again; older ones are measured now.")
    p_storage.add_argument("--measure", action="store_true", help="Measure now, also when the last sizes are recent")
    p_storage.add_argument("--json", action="store_true", help="Print JSON")
    verbs = p_storage.add_subparsers(dest="storage_verb", metavar="verb")
    p_conversations = verbs.add_parser("conversations", help="List the conversations by size, largest first")
    p_conversations.add_argument("--limit", type=int, default=20, help="How many to list (default: 20)")
    p_clear = verbs.add_parser("clear", help="Delete one kind of data, after a question that says what is lost")
    p_clear.add_argument("name", help="Its name in the list of `openprogram storage`, such as caches")
    p_clear.add_argument("-y", "--yes", action="store_true", help="Do not ask")
    p_recordings = verbs.add_parser(
        "recordings", help="List the tasks you recorded, newest first, or delete one",
        description="Tasks shown once or recorded for a workflow, with the conversations that show them. One that waits "
                    "is used on the Routines tab of the Skills page.")
    p_recordings.add_argument("--unused", action="store_true", help="Only those that no conversation shows")
    p_recordings.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print JSON")
    p_recording_delete = p_recordings.add_subparsers(dest="recordings_action", metavar="verb").add_parser(
        "delete", help="Delete one recording with its pictures, after a question")
    p_recording_delete.add_argument("id", help="Its ID in the list")
    p_recording_delete.add_argument("-y", "--yes", action="store_true", help="Do not ask")
    for verb in (p_conversations,):
        verb.add_argument("--measure", action="store_true", default=argparse.SUPPRESS,
                          help="Measure now, also when the last sizes are recent")
        verb.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print JSON")

    p_uninstall = sub.add_parser(
        "uninstall", help="Remove OpenProgram from this computer; asks whether to keep your data",
        description="Stops the background service and removes it, the command and the downloaded versions, and gives "
                    "Apps connected to OpenProgram's models their own settings back. Your data is kept unless you "
                    "say otherwise, and the question names its folder.")
    p_uninstall.add_argument("-y", "--yes", action="store_true",
                             help="Do not ask; keeps the data unless --remove-data is given")
    choice = p_uninstall.add_mutually_exclusive_group()
    choice.add_argument("--keep-data", action="store_true", help="Keep conversations, Memory, settings and sign-ins")
    choice.add_argument("--remove-data", action="store_true",
                        help="Delete them too, with the backups in the same folder; they cannot be restored")


def _add_gitlab_command(sub):
    """Add ``gitlab``: the servers whose merge requests are shown, and the sign-in at each."""
    p_language = sub.add_parser(
        "language", help="Show or choose the language of the command line and the terminal interface",
        description="Show or choose the language of the command line and the terminal interface. Chat channels use it where "
                    "a message does not tell its language. For one start: OPENPROGRAM_LANG=zh openprogram status. Output "
                    "that goes into a file or another program, and every --json answer, stay English.",
    )
    p_language.add_argument("language", nargs="?", choices=["auto", "en", "zh"],
                            help="auto follows the computer; without it the language in use is shown")
    p_language.add_argument("--json", action="store_true", help="Emit JSON")

    p_gitlab = sub.add_parser(
        "gitlab", help="GitLab servers for merge requests: sign in, add your own server, read a job's log",
        description="Merge requests of gitlab.com and of your own GitLab servers appear in the git menu, on the phone "
                    "and under /pull-requests in the terminal. Without a verb: the servers and the sign-in at each. "
                    "A server the GitLab CLI (glab) is signed in to needs nothing here.")
    p_gitlab.add_argument("--json", action="store_true", help="Print JSON")
    verbs = p_gitlab.add_subparsers(dest="gitlab_verb", metavar="verb")
    p_list = verbs.add_parser("list", help="Show the servers and the sign-in at each")
    p_add = verbs.add_parser("add", help="Add a GitLab server of your own, or change its certificate")
    p_add.add_argument("address", help="Its web address, such as https://gitlab.example.com")
    p_add.add_argument("--certificate", metavar="FILE",
                       help="The file with the certificate it is signed with, when this computer does not know it")
    p_add.add_argument("--ssh-host", action="append", metavar="HOST", help="Another host name remotes use for it, such as the one for SSH; may repeat")
    p_add.add_argument("--unchecked", action="store_true", help="Add it although it does not answer now")
    p_remove = verbs.add_parser("remove", help="Remove a server with its token and certificate")
    p_remove.add_argument("address", help="Its address in the list")
    p_in = verbs.add_parser("sign-in", help="Sign in with an access token; the token is asked for")
    p_in.add_argument("address", nargs="?", default="https://gitlab.com", help="The server (default: https://gitlab.com)")
    p_in.add_argument("--stdin", action="store_true", help="Read the token from standard input")
    p_out = verbs.add_parser("sign-out", help="Remove the token kept on this computer")
    p_out.add_argument("address", nargs="?", default="https://gitlab.com", help="The server (default: https://gitlab.com)")
    p_check = verbs.add_parser("check", help="Ask a server whether the sign-in works now")
    p_check.add_argument("address", nargs="?", default="https://gitlab.com", help="The server (default: https://gitlab.com)")
    p_log = verbs.add_parser("log", help="Print the end of a CI job's log")
    p_log.add_argument("url", help="The address of the job, such as https://gitlab.com/group/project/-/jobs/123")
    for verb in (p_list, p_add, p_remove, p_in, p_out, p_check):
        verb.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print JSON")


def _add_redaction_command(sub):
    """Add ``redaction``: the secrets hidden from model providers."""
    p_redaction = sub.add_parser(
        "redaction",
        help="Secrets hidden from model providers: what was hidden, your own entries, values the model may see",
        description="Keys, tokens and passwords go to a model provider as placeholders. Without a verb: what was "
                    "hidden, your own entries and the values you allow. No value is ever printed.")
    p_redaction.add_argument("--json", action="store_true", help="Print JSON")
    verbs = p_redaction.add_subparsers(dest="redaction_verb", metavar="verb")
    p_status = verbs.add_parser("status", help="Show what was hidden, your own entries and the values you allow")
    p_status.add_argument("--session", metavar="ID", help="Only what was hidden in this conversation")
    p_add = verbs.add_parser("add", help="Hide a value or a pattern of your own; the value is asked for")
    p_add.add_argument("name", help="What lists call it")
    p_add.add_argument("--pattern", help="Hide what matches instead of one value: * is any run of letters, digits, "
                                         "- and _, ? is one of them, as in acme_live_*")
    p_add.add_argument("--stdin", action="store_true", help="Read the value from standard input")
    verbs.add_parser("remove", help="Remove an entry of your own").add_argument("id", help="The entry's id")
    p_allow = verbs.add_parser("allow", help="Send a hidden value to model providers as it is")
    p_allow.add_argument("id", help="The hidden value's id, as status shows it")
    p_allow.add_argument("--project", metavar="ID|NAME", help="Only in this project (default: everywhere)")
    verbs.add_parser("revoke", help="Hide an allowed value again").add_argument("id", help="The allowed value's id")
    p_check = verbs.add_parser("check", help="Show what a request would hide of a file, by line")
    p_check.add_argument("file", help="A file, or - for standard input")
    verbs.add_parser("forget", help="Remove the values kept encrypted for reasoning only the provider can read")
    for verb in (p_status, p_add, p_allow, p_check):
        verb.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="Print JSON")


def _add_import_command(sub):
    """Add ``import``: the setup of other agents on this computer."""
    p_import = sub.add_parser(
        "import",
        help="Bring over MCP servers, skills, plugins, hooks, instructions, memories and settings "
             "from Claude Code, Claude Desktop, Codex, Cursor, Antigravity and Hermes",
        description="Lists what the other apps on this computer have, asks, and copies what is new or "
                    "changed. Their files are not changed. Conversations: `openprogram sessions import`.")
    p_import.add_argument("items", nargs="*", metavar="ID",
        help="Only these items, by the ids --list shows (default: every one marked with *)")
    p_import.add_argument("--from", dest="import_from", default="all",
        choices=["all", "claude-code", "claude-desktop", "codex", "cursor", "antigravity", "hermes", "projects"],
        help="Whose setup to bring over; projects is what the folders of projects hold for them (default: all)")
    p_import.add_argument("--only", action="append", metavar="KIND",
        choices=["mcp", "skill", "command", "plugin", "hook", "instructions", "rule_file", "memory", "setting"],
        help="Only this kind; may be repeated: mcp, skill, command, plugin, hook, instructions, rule_file, "
             "memory, setting")
    p_import.add_argument("--with-secrets", action="store_true",
        help="Copy the keys and tokens in the chosen items too; without it they are named and left out")
    p_import.add_argument("--list", action="store_true", dest="list_only",
        help="Show what there is and what is here already, and import nothing")
    p_import.add_argument("--show", metavar="ID", default="",
        help="Print what one item would bring, for an update the difference to what is here")
    p_import.add_argument("--history", action="store_true", help="List the imports made")
    p_import.add_argument("--undo", metavar="IMPORT", nargs="?", const="", default=None,
        help="Take an import back, by the id --history shows (default: the last one)")
    p_import.add_argument("-y", "--yes", action="store_true", help="Import without asking")
    p_import.add_argument("--json", action="store_true", help="Print JSON")


def _add_sessions_command(sub):
    """Add the ``sessions`` group."""
    # ---- sessions ---------------------------------------------------------
    p_sessions = sub.add_parser("sessions",
        help="Manage chat sessions (list, create, send, read, watch, stop, update, merge, branch, ...)")
    sessions_sub = p_sessions.add_subparsers(dest="sessions_verb", metavar="verb")
    p_ss_list = sessions_sub.add_parser("list",
        help="List chat sessions across native and external harnesses")
    p_ss_list.add_argument("--chat", action="store_true",
        help="List chat sessions from the session store (default)")
    p_ss_list.add_argument("--follow-up", dest="follow_up", action="store_true",
        help="List legacy waiting follow-up sessions instead of chat sessions")
    scope_grp = p_ss_list.add_mutually_exclusive_group()
    scope_grp.add_argument("--archived", action="store_true",
        help="List archived chat sessions instead of active ones")
    scope_grp.add_argument("--all", action="store_true", dest="all_scope",
        help="List archived and active chat sessions together")
    p_ss_list.add_argument("--harness", default=None,
        help="Filter by execution harness (e.g. openprogram, codex, claude-code, antigravity, cursor, hermes)")
    p_ss_list.add_argument("--status", choices=("busy", "idle"), default=None,
        help="Filter by live session activity (busy or idle)")
    list_show = p_ss_list.add_mutually_exclusive_group()
    list_show.add_argument("--running", action="store_const", const="running", dest="show", default="all",
        help="Only sessions that run now")
    list_show.add_argument("--attention", action="store_const", const="attention", dest="show",
        help="Only sessions that wait for you or failed unseen")
    p_ss_list.add_argument("--limit", type=int, default=None, metavar="N",
        help="Rows to print (default: the 10 most recent on a terminal, all in a pipe and in JSON; 0 prints all)")
    p_ss_list.add_argument("--query", default=None,
        help="Case-insensitive substring filter over id, title, workdir, harness, model, or branch name")
    p_ss_list.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_overview = sessions_sub.add_parser("overview",
        help="Conversations by computer and project, with what each is doing now")
    p_ss_overview.add_argument("--group", choices=("computer", "state", "date"), default="computer",
        help="Group by computer and project (default), by state or by date")
    overview_show = p_ss_overview.add_mutually_exclusive_group()
    overview_show.add_argument("--running", action="store_const", const="running", dest="show", default="all",
        help="Only conversations that run now")
    overview_show.add_argument("--attention", action="store_const", const="attention", dest="show",
        help="Only conversations that wait for you or failed unseen")
    p_ss_overview.add_argument("--limit", type=int, default=5, metavar="N",
        help="Rows per project or section (default 5; 0 lists all)")
    p_ss_overview.add_argument("--watch", "-w", action="store_true",
        help="Keep the list current until Ctrl+C; with --json, print one line per change")
    p_ss_overview.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_show = sessions_sub.add_parser("show", help="Show details and resolved settings for a session")
    p_ss_show.add_argument("session_id", help="Session id to inspect")
    p_ss_show.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_new = sessions_sub.add_parser("new", help="Create a new empty chat session")
    p_ss_new.add_argument("--title", default="", help="Optional session title")
    p_ss_new.add_argument("--agent", default="main", help="Agent persona id (default: main)")
    p_ss_new.add_argument("--project", dest="project_id", default=None, help="Bind the session to this project id")
    p_ss_new.add_argument("--cwd", default=None, help="Bind the session to the project at this directory path")
    p_ss_new.add_argument("--harness", default=None, help="External execution harness override")
    p_ss_new.add_argument("--model", default=None, help="Model override as PROVIDER/MODEL or MODEL")
    p_ss_new.add_argument("--permission-mode", choices=("ask", "acceptEdits", "plan", "auto", "bypass"), default=None,
        help="Initial permission mode for the session")
    p_ss_new.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_send = sessions_sub.add_parser("send",
        help="Send or mid-turn steer a message to any session, branch, title, or saved Agent")
    p_ss_send.add_argument("session_id", metavar="to",
        help="Target session ID, SID:HEAD, session title, branch name, or saved Agent")
    p_ss_send.add_argument("prompt", metavar="message", nargs="?", default=None,
        help="Message text (or '-' / piped stdin)")
    p_ss_send.add_argument("--from", dest="from_session", default=None,
        help="Caller session ID or title for cross-session attribution and reply notices")
    wait_grp = p_ss_send.add_mutually_exclusive_group()
    wait_grp.add_argument("--wait", dest="wait_reply", action="store_true", default=True,
        help="Wait for the target's reply and output it (default)")
    wait_grp.add_argument("--no-wait", dest="wait_reply", action="store_false",
        help="Return immediately after admission/queueing with execution_id")
    p_ss_send.add_argument("--steer", action="store_true",
        help="Inject mid-turn into a busy steerable session instead of waiting in inbox")
    p_ss_send.add_argument("--timeout", type=int, default=300,
        help="Maximum seconds to wait for a reply with --wait, including stream-json (positive integer, default 300, capped at 3600)")
    p_ss_send.add_argument("--model", default=None, help="Model override as PROVIDER/MODEL for standalone turns")
    p_ss_send.add_argument("--effort", choices=("off", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"), default=None, help="Reasoning effort override for standalone turns")
    p_ss_send.add_argument("--permission-mode", choices=("ask", "acceptEdits", "plan", "auto", "bypass"), default=None, help="Permission mode override for standalone turns")
    p_ss_send.add_argument("--output-format", dest="send_output_format", choices=OUTPUT_FORMATS, default=None, help="Stdout output format (text, json, stream-json)")
    p_ss_send.add_argument("--standalone", dest="send_standalone", action="store_true",
        help="Resume a whole session in this process. Requires --wait and excludes --from and --steer.")
    p_ss_send.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_read = sessions_sub.add_parser("read",
        help="Read any session transcript, SID:HEAD, title, or execution_id status and output")
    p_ss_read.add_argument("target",
        help="Session ID, SID:HEAD, session title, branch name, or execution_id")
    p_ss_read.add_argument("--head", dest="head_id", default=None,
        help="Specific branch tip message ID to read")
    p_ss_read.add_argument("--start-turn", type=int, default=0,
        help="1-based start turn (negative counts from the end)")
    p_ss_read.add_argument("--end-turn", type=int, default=0,
        help="1-based inclusive end turn (0 means through the last turn)")
    p_ss_read.add_argument("--last", type=int, default=None,
        help="Read only the last K turns")
    p_ss_read.add_argument("--no-tools", action="store_true",
        help="Omit tool and function call details from the transcript")
    p_ss_read.add_argument("--max-chars", type=int, default=60000,
        help="Maximum transcript character budget (default: 60000)")
    p_ss_read.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_watch = sessions_sub.add_parser("watch",
        help="Wait until a busy session, branch, or execution goes idle and output its latest reply; exit 3 at once when it needs your answer")
    p_ss_watch.add_argument("target",
        help="Session ID, SID:HEAD, session title, branch name, or execution_id")
    p_ss_watch.add_argument("--timeout", type=int, default=300,
        help="Maximum seconds to wait (default: 300)")
    p_ss_watch.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_stop = sessions_sub.add_parser("stop",
        help="Stop running work on a session, SID:HEAD, or execution_id")
    p_ss_stop.add_argument("target",
        help="Session ID, SID:HEAD, session title, branch name, or execution_id")
    p_ss_stop.add_argument("--archive", action="store_true",
        help="Also archive the stopped session or branch")
    p_ss_stop.add_argument("--reason", default="",
        help="Optional stop or archive reason")
    p_ss_stop.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_upd = sessions_sub.add_parser("update",
        help="Update session title, working directory, harness, model, agent, permissions, or archive state")
    p_ss_upd.add_argument("target",
        help="Session ID or exact session title")
    p_ss_upd.add_argument("--title", default=None, help="New session title")
    p_ss_upd.add_argument("--cwd", default=None, help="Bind session to the project at this working directory")
    p_ss_upd.add_argument("--harness", default=None, help="Set execution harness (openprogram, codex, claude-code, ...)")
    p_ss_upd.add_argument("--model", default=None, help="Set model override (PROVIDER/MODEL or MODEL)")
    p_ss_upd.add_argument("--agent", default=None, help="Bind session agent persona ID")
    p_ss_upd.add_argument("--permission-mode", choices=("ask", "acceptEdits", "plan", "auto", "bypass"), default=None,
        help="Set permission mode")
    arc_grp = p_ss_upd.add_mutually_exclusive_group()
    arc_grp.add_argument("--archive", dest="archive_state", action="store_const", const=True, default=None,
        help="Archive the session")
    arc_grp.add_argument("--unarchive", dest="archive_state", action="store_const", const=False,
        help="Unarchive the session")
    p_ss_upd.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_merge = sessions_sub.add_parser("merge",
        help="Merge one or more peer session branches into a target session")
    p_ss_merge.add_argument("target", help="Target session ID or exact title")
    p_ss_merge.add_argument("peers", nargs="+", help="Peer branches to merge (SID, SID:HEAD, branch name, or title)")
    p_ss_merge.add_argument("-m", "--message", default="", help="Merge instruction for the merge turn")
    p_ss_merge.add_argument("--base", default=None,
        help="0-based peer index or peer address to continue directly as the merge base")
    p_ss_merge.add_argument("--agent", default="main", help="Agent persona ID for the merge turn (default: main)")
    p_ss_merge.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_rename = sessions_sub.add_parser("rename", help="Rename a chat session")
    p_ss_rename.add_argument("session_id", help="Session id to rename")
    p_ss_rename.add_argument("title", help="New session title")
    p_ss_rename.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_del = sessions_sub.add_parser("delete", help="Permanently delete a chat session")
    p_ss_del.add_argument("session_id", help="Session id to delete")
    p_ss_del.add_argument("--yes", "-y", action="store_true",
        help="Delete without asking; needed where nobody can answer (a script, --json)")
    p_ss_del.add_argument("--force", action="store_true", help="Delete even if a run appears active")
    p_ss_del.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_search = sessions_sub.add_parser("search", help="Search session titles and message content")
    p_ss_search.add_argument("query", help="Search query string")
    p_ss_search.add_argument("--session", dest="session_id", default=None, help="Restrict search to one session id")
    p_ss_search.add_argument("--agent", dest="agent_id", default=None, help="Filter by agent id")
    p_ss_search.add_argument("--archived", action="store_true", help="Look at the titles of archived sessions too")
    p_ss_search.add_argument("--limit", type=int, default=20, help="Maximum results per section (default: 20)")
    p_ss_search.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_move = sessions_sub.add_parser("move", help="Move a session into another project")
    p_ss_move.add_argument("session_id", help="Session id to move")
    p_ss_move.add_argument("project_id", help="Destination project id")
    p_ss_move.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_settings = sessions_sub.add_parser("settings", help="Inspect or update per-session runtime settings")
    p_ss_settings.add_argument("session_id", help="Session id")
    p_ss_settings.add_argument("--branch", default=None, help="Target branch id (defaults to active branch)")
    p_ss_settings.add_argument("--agent", default=None, help="Bind session agent id")
    p_ss_settings.add_argument("--harness", default=None, help="Set execution harness id")
    p_ss_settings.add_argument("--harness-agent", default=None, help="Set nested harness agent id")
    p_ss_settings.add_argument("--model", default=None, help="Set session model as PROVIDER/MODEL")
    p_ss_settings.add_argument("--permission-mode", choices=("ask", "acceptEdits", "plan", "auto", "bypass"), default=None, help="Set permission mode")
    p_ss_settings.add_argument("--effort", choices=("off", "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"), default=None, help="Set thinking effort")
    p_ss_settings.add_argument("--sandbox", choices=("on", "off"), default=None, help="Enable or disable sandbox override")
    p_ss_settings.add_argument("--web-search", choices=("on", "off"), default=None, help="Enable or disable web search override")
    p_ss_settings.add_argument("--fast", choices=("on", "off"), default=None, help="Enable or disable fast service tier")
    p_ss_settings.add_argument("--json", action="store_true", help="Emit JSON")

    p_ss_branches = sessions_sub.add_parser(
        "branches",
        help="List, checkout, rename, delete, or fork conversation branches",
    )
    branches_sub = p_ss_branches.add_subparsers(dest="branches_verb", metavar="verb")
    p_br_list = branches_sub.add_parser("list", help="List branches in a session")
    p_br_list.add_argument("session_id", help="Session id or exact title")
    p_br_list.add_argument("--archived", action="store_true", help="List archived branches instead of active ones")
    p_br_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_br_co = branches_sub.add_parser("checkout", help="Move session HEAD to a message id")
    p_br_co.add_argument("session_id", help="Session id")
    p_br_co.add_argument("msg_id", help="Target message id")
    p_br_co.add_argument("--json", action="store_true", help="Emit JSON")
    p_br_ren = branches_sub.add_parser("rename", help="Rename a branch head")
    p_br_ren.add_argument("session_id", help="Session id")
    p_br_ren.add_argument("head_msg_id", help="Branch head message id")
    p_br_ren.add_argument("name", help="New branch label")
    p_br_ren.add_argument("--json", action="store_true", help="Emit JSON")
    p_br_del = branches_sub.add_parser("delete", help="Delete a forked branch tail")
    p_br_del.add_argument("session_id", help="Session id")
    p_br_del.add_argument("head_msg_id", help="Branch head message id")
    p_br_del.add_argument("--json", action="store_true", help="Emit JSON")
    p_br_fork = branches_sub.add_parser("fork", help="Copy a conversation prefix up to a message into a new session")
    p_br_fork.add_argument("session_id", help="Source session id")
    p_br_fork.add_argument("msg_id", help="Message id to fork at")
    p_br_fork.add_argument("--title", default=None, help="Optional title for the new session")
    p_br_fork.add_argument("--json", action="store_true", help="Emit JSON")
    p_ss_arc = sessions_sub.add_parser("archive",
        help="Hide a chat session from the default list (reversible, "
             "deletes nothing)")
    p_ss_arc.add_argument("session_id", help="Chat session id to archive")
    p_ss_unarc = sessions_sub.add_parser("unarchive",
        help="Return an archived chat session to the default list")
    p_ss_unarc.add_argument("session_id", help="Chat session id to unarchive")
    p_ss_res = sessions_sub.add_parser("resume", help="Answer a waiting session")
    p_ss_res.add_argument("session_id", help="Session id of the waiting session to answer")
    p_ss_res.add_argument("answer", help="Text to send back as the user's reply")
    p_ss_att = sessions_sub.add_parser("attach",
        help="Route a channel user's messages into this session.")
    p_ss_att.add_argument("session_id",
        help="Existing session id (e.g. local_abc123def0)")
    p_ss_att.add_argument("--channel", required=True, help="Channel id (e.g. discord, slack, wechat)",
        choices=["wechat", "telegram", "discord", "slack", "feishu", "dingtalk"])
    p_ss_att.add_argument("--account", default="default",
        help="Account id (default: 'default')")
    p_ss_att.add_argument("--peer", required=True,
        help="External peer id — WeChat openid / Telegram chat_id / "
             "<channel_id>_<user_id> for Discord/Slack")
    p_ss_att.add_argument("--peer-kind", default="direct", help="Peer kind: direct | group (default: direct)",
        choices=["direct", "group", "channel"])
    p_ss_det = sessions_sub.add_parser("detach",
        help="Remove the alias for a channel peer (peer returns to "
             "default scope-based routing)")
    p_ss_det.add_argument("--channel", required=True, help="Channel id the binding is on",
        choices=["wechat", "telegram", "discord", "slack", "feishu", "dingtalk"])
    p_ss_det.add_argument("--account", default="default", help="Channel account id (default: default)")
    p_ss_det.add_argument("--peer", required=True, help="Peer id (user/chat) to detach")
    p_ss_det.add_argument("--peer-kind", default="direct", help="Peer kind: direct | group (default: direct)",
        choices=["direct", "group", "channel"])
    sessions_sub.add_parser("aliases",
        help="List every session↔channel-peer alias")
    p_ss_exp = sessions_sub.add_parser("export",
        help="Export a session as a Markdown, HTML or PDF file")
    p_ss_exp.add_argument("session_id", help="Session id to export")
    p_ss_exp.add_argument("--format", dest="export_format", default="md",
        choices=["md", "html", "pdf"],
        help="Output format: md (default), html (one file) or pdf (made with an installed Chrome, Edge or Chromium)")
    p_ss_exp.add_argument("--output", default=None,
        help="Write here instead of ./<session-id>.<format>")

    p_ss_imp = sessions_sub.add_parser("import",
        help="Import Claude Code / Codex conversations as sessions "
             "(re-running only adds what is new)")
    p_ss_imp.add_argument("paths", nargs="*",
        help="Transcript files to import, or session IDs of an ACP agent (default: every one found)")
    p_ss_imp.add_argument("--from", dest="import_from", default="all",
        metavar="AGENT",
        help="Which agent's conversations to import: claude-code, codex, or an ACP agent by its harness ID "
             "(opencode, copilot, acp-...), which is started to list them. Default: all, Claude Code's and Codex's")
    p_ss_imp.add_argument("--since", type=float, default=None, metavar="DAYS",
        help="Only conversations active in the last DAYS days")
    p_ss_imp.add_argument("--list", action="store_true", dest="list_only",
        help="List what would be imported, and what already was, without importing")
    p_ss_imp.add_argument("--dry-run", action="store_true", dest="dry_run",
        help="Show only what this import would create or append to, and import nothing")
    return p_sessions, p_ss_branches


def _add_execution_and_jobs_commands(sub):
    """Add the ``execution`` and ``jobs`` groups."""
    # ---- execution --------------------------------------------------------
    p_execution = sub.add_parser(
        "execution",
        help="Control a single execution",
    )
    execution_sub = p_execution.add_subparsers(
        dest="execution_verb", metavar="verb",
    )
    for _verb, _help in (
        ("pause", "Pause at the next safe point"),
        ("continue", "Continue a paused execution"),
        ("step", "Apply exactly one managed action"),
        ("steer", "Apply a bounded instruction at the next safe point"),
        ("cancel", "Cancel one execution"),
        ("fork", "Create a child execution from a checkpoint and revision"),
        ("retry", "Create a same-revision child from a legal checkpoint"),
    ):
        _parser = execution_sub.add_parser(_verb, help=_help)
        _parser.add_argument("execution_id", help="Execution id")
        _parser.add_argument(
            "--expected-version", required=True, type=int,
            help="Exact execution status_version observed by the caller",
        )
        _parser.add_argument(
            "--command-id", default=None,
            help="Caller command id for idempotent retry",
        )
        if _verb == "steer":
            _parser.add_argument("--message", required=True, help="Bounded steering instruction")
        elif _verb == "fork":
            _parser.add_argument("--checkpoint-id", required=True, help="Published source checkpoint id")
            _parser.add_argument("--manifest-id", required=True, help="Published revision manifest id")
            _parser.add_argument("--proof-hash", required=True, help="Validated revision frontier proof hash")
        elif _verb == "retry":
            _parser.add_argument("--checkpoint-id", default=None, help="Optional published source checkpoint id")

    for _verb, _help in (
        ("wait-answer", "Answer one durable question or approval"),
        ("wait-decline", "Decline one durable question or approval"),
    ):
        _parser = execution_sub.add_parser(_verb, help=_help)
        _parser.add_argument("execution_id", help="Execution id")
        _parser.add_argument("wait_id", help="Exact durable wait id")
        _parser.add_argument("generation", type=int, help="Observed wait generation")
        _parser.add_argument("--expected-version", required=True, type=int, help="Exact execution status_version observed by the caller")
        _parser.add_argument("--command-id", default=None, help="Caller command id for idempotent retry")
        _parser.add_argument("--answer-json" if _verb == "wait-answer" else "--reason", dest="wait_value", default=None, help="JSON answer" if _verb == "wait-answer" else "Optional decline reason")

    p_wait_fill = execution_sub.add_parser(
        "wait-fill", help="Type what a protected form asks for: a password, a PIN or a one-time code",
        description="Shows the protected form that waits in a conversation, the site or command that asks, "
                    "and reads each field without showing it. The values go into the page or the command and are not kept.")
    p_wait_fill.add_argument("session_id", help="Conversation id")
    p_wait_fill.add_argument("--wait-id", default=None, help="Which form, when several wait")

    p_exec_traj = execution_sub.add_parser("trajectory", help="Export redacted execution trajectory")
    p_exec_traj.add_argument("execution_id", help="Execution id")
    p_exec_traj.add_argument("--format", default="json", choices=("json", "jsonl", "openai_eval"), help="Output format")
    p_exec_traj.add_argument("--include-audit", action="store_true", help="Include execution audit events")

    p_exec_cf = execution_sub.add_parser("counterfactual", help="Run counterfactual replay from a trajectory fork point")
    p_exec_cf.add_argument("execution_id", help="Execution id")
    p_exec_cf.add_argument("--fork-at-step", type=int, default=0, help="Step index to fork from")
    p_exec_cf.add_argument("--override-model", default=None, help="Replacement model id")
    p_exec_cf.add_argument("--override-prompt", default=None, help="Replacement prompt text")
    p_exec_cf.add_argument("--override-tool-results", default="{}", help="JSON map of step index or tool name -> output")

    p_exec_sig = execution_sub.add_parser("signal", help="Deliver a durable workflow signal to an execution")
    p_exec_sig.add_argument("execution_id", help="Execution id")
    p_exec_sig.add_argument("--signal-key", required=True, help="Signal identifier")
    p_exec_sig.add_argument("--payload", default="null", help="Optional JSON signal payload")

    p_exec_fork = execution_sub.add_parser("fork-live", help="Create a live counterfactual branch execution")
    p_exec_fork.add_argument("execution_id", help="Execution id")
    p_exec_fork.add_argument("--fork-at-step", type=int, default=0, help="Step index to fork from")
    p_exec_fork.add_argument("--override-model", default=None, help="Replacement model id")
    p_exec_fork.add_argument("--override-prompt", default=None, help="Replacement prompt text")
    p_exec_fork.add_argument("--override-tool-results", default="{}", help="JSON map of overrides")

    p_exec_ch = execution_sub.add_parser("cache-health", help="Show prompt prefix-cache efficiency")
    p_exec_ch.add_argument("--workspace-id", default=None, help="Optional workspace id filter")
    p_exec_ch.add_argument("--since", type=float, default=None, help="Filter metrics since epoch timestamp")

    p_exec_inv = execution_sub.add_parser("invoices", help="Show workspace usage invoice reconciliation")
    p_exec_inv.add_argument("--workspace-id", default=None, help="Optional workspace id filter")
    p_exec_inv.add_argument("--period-start", type=float, default=None, help="Invoice period start epoch seconds")
    p_exec_inv.add_argument("--period-end", type=float, default=None, help="Invoice period end epoch seconds")

    p_exec_purge = execution_sub.add_parser("workspace-purge", help="Purge all data stored for a workspace")
    p_exec_purge.add_argument("workspace_id", help="Workspace id")
    p_exec_purge.add_argument("--no-delete-sessions", action="store_true", help="Keep session directories")
    p_exec_purge.add_argument("--no-anonymize-audit", action="store_true", help="Keep literal workspace id in purge audit")
    p_exec_purge.add_argument("--dry-run", action="store_true", help="Count affected records without deleting")

    # ---- jobs -------------------------------------------------------------
    p_jobs = sub.add_parser(
        "jobs", help="Inspect and control background job resource state",
    )
    jobs_sub = p_jobs.add_subparsers(dest="jobs_verb", metavar="verb")
    p_jobs_list = jobs_sub.add_parser("list", help="List job resource DTOs")
    p_jobs_list.add_argument(
        "--session", dest="session_id", default=None,
        help="Restrict jobs to one session id",
    )
    p_jobs_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_jobs_get = jobs_sub.add_parser("get", help="Get one job resource DTO")
    p_jobs_get.add_argument("job_id", help="Job id")
    p_jobs_get.add_argument("--json", action="store_true", help="Emit JSON")
    p_jobs_cancel = jobs_sub.add_parser("cancel", help="Cancel a running background job")
    p_jobs_cancel.add_argument("job_id", help="Job id")
    p_jobs_cancel.add_argument("--reason", default=None, help="Optional cancellation reason")
    p_jobs_cancel.add_argument("--json", action="store_true", help="Emit JSON")
    p_jobs_logs = jobs_sub.add_parser("logs", help="Show execution event logs for a job")
    p_jobs_logs.add_argument("job_id", help="Job id")
    p_jobs_logs.add_argument("--after", type=int, default=0, help="Only events after this sequence number")
    p_jobs_logs.add_argument("--json", action="store_true", help="Emit JSON")
    return p_execution, p_jobs


def _add_subagent_command(sub):
    """Add the ``subagent`` group."""
    # ---- subagent ----------------------------------------------------------
    # Subagent spawn / merge ops. See ``openprogram/runtime/conversation/peer_agents/sub_agent_run.py``
    # and ``openprogram/runtime/conversation/peer_agents/merge.py`` for the model. These commands run
    # against the in-process SessionStore singleton — no WS, no webui.
    p_subagent = sub.add_parser("subagent",
        help="Spawn, inspect, or merge subagent sessions.")
    subagent_sub = p_subagent.add_subparsers(
        dest="subagent_verb", metavar="verb",
    )

    p_sa_spawn = subagent_sub.add_parser("spawn",
        help="Spawn an agent in the given session as a new branch.")
    p_sa_spawn.add_argument("--session", required=True,
        help="Session id to spawn into (the new branch / root lives here)")
    p_sa_spawn.add_argument("--prompt", required=True,
        help="Prompt the spawned agent receives as its only user turn")
    p_sa_spawn.add_argument("--parent-msg", default=None,
        help="Specific node id to fork off in inherit mode "
             "(defaults to the session's current HEAD)")
    p_sa_spawn.add_argument("--label", default=None,
        help="1-3 word label used as the branch name")
    p_sa_spawn.add_argument("--agent", default="main",
        help="Agent profile id to run the spawn under (default: main)")
    p_sa_spawn.add_argument("--context", default="inherit",
        choices=["inherit", "clean"],
        help="inherit (default): forks off the parent turn, inheriting "
             "the conversation chain. clean: new root in the same "
             "session, the agent sees only the prompt.")
    p_sa_spawn.add_argument("--clean", action="store_true",
        help="Shortcut for --context clean")
    p_sa_spawn.add_argument("--no-json", action="store_true",
        help="Print human-readable summary instead of JSON")

    p_sa_merge = subagent_sub.add_parser("merge",
        help="Merge N subagent sessions into the target with a new turn.")
    p_sa_merge.add_argument("--target", required=True,
        help="Target session id (gets the merge reply + multi-parent commit)")
    p_sa_merge.add_argument("--branch", action="append", default=[],
        metavar="SID", required=True,
        help="Subagent session id to include in the merge "
             "(repeat for multiple)")
    p_sa_merge.add_argument("--message", default="",
        help="Merge instruction (the merge agent reads this alongside "
             "each branch's final text)")
    p_sa_merge.add_argument("--agent", default="main",
        help="Agent profile to run the merge under (default: main)")
    p_sa_merge.add_argument("--base", type=int, default=None,
        metavar="N",
        help="0-based index into --branch list. Marks that branch as the "
             "merge BASE — the reply is written as a continuation of "
             "it, with the others as supplemental context "
             "(attach-style merge).")
    p_sa_merge.add_argument("--no-json", action="store_true",
        help="Print human-readable summary instead of JSON")

    p_sa_list = subagent_sub.add_parser("list",
        help="List canonical resource views for jobs in a session.")
    p_sa_list.add_argument("--session", required=True,
        help="Session id whose jobs should be listed")
    p_sa_list.add_argument("--json", action="store_true",
        help="Print the canonical job resource views as JSON")

    p_sa_show = subagent_sub.add_parser("show",
        help="Show one job's canonical resource view.")
    p_sa_show.add_argument("job_id", help="Execution id to inspect")
    p_sa_show.add_argument("--json", action="store_true",
        help="Print the canonical job resource view as JSON")
    return p_subagent


def _add_web_and_settings_commands(sub):
    """Add web, ports, config and recordings."""
    # ---- web --------------------------------------------------------------
    p_web = sub.add_parser("web", help="Start the Web UI")
    p_web.add_argument("--web-port", type=int, default=None,
        help="Web UI port for this run (default: stored pref, then 18100)")
    p_web.add_argument("--no-browser", action="store_true", help="Don't open browser")
    web_sub = p_web.add_subparsers(dest="web_verb", metavar="verb")
    p_web_auth_url = web_sub.add_parser(
        "auth-url",
        help="Print an authenticated browser bootstrap URL for the active Web server",
    )
    p_web_auth_url.add_argument(
        "--base-url",
        required=True,
        help="Canonical browser Origin, for example https://agent.example.com",
    )
    p_web_pair = web_sub.add_parser(
        "pair",
        help="Print a one-time link (and QR code) that signs another device in",
    )
    p_web_pair.add_argument(
        "--base-url", default=None,
        help="Origin the other device opens (default: the first non-loopback Origin)",
    )
    p_web_pair.add_argument(
        "--label", default=None,
        help="Name for the device (default: its browser and system)",
    )
    p_web_pair.add_argument(
        "--only-this-computer", action="store_true",
        help="The device is not one of yours: it opens this computer and does not join your devices",
    )
    p_web_devices = web_sub.add_parser(
        "devices", help="List paired devices, or revoke one",
    )
    p_web_devices.add_argument("--json", action="store_true", help="Emit JSON")
    devices_sub = p_web_devices.add_subparsers(dest="devices_verb", metavar="verb")
    p_web_devices_revoke = devices_sub.add_parser(
        "revoke", help="Sign a paired device out and forget it; one of your devices is removed from all of them",
    )
    p_web_devices_revoke.add_argument("device_id", help="Device id from `web devices`")

    p_ports = sub.add_parser("ports",
        help="Show or set the web UI port; takes effect next start")
    p_ports.add_argument("--port", type=int, default=None, metavar="PORT",
        help="Persist the single web UI port. Default 18100.")

    # ---- config (scriptable settings: the same schema the TUI edits) ------
    p_config = sub.add_parser("config",
        help="View or change settings (`config list` / `config get KEY` / `config set KEY VALUE`)")
    config_sub = p_config.add_subparsers(dest="config_verb", metavar="verb")
    config_sub.add_parser("list", help="List every setting with its value, group, and apply mode")
    p_cget = config_sub.add_parser("get", help="Print one setting's current value")
    p_cget.add_argument("key", help="Setting id, e.g. ui.web_port (see `config list`)")
    p_cset = config_sub.add_parser("set", help="Change one setting; some take effect on next start")
    p_cset.add_argument("key", help="Setting id, e.g. ui.web_port")
    p_cset.add_argument("value", help="New value")

    # ---- provider request recordings ------------------------------------
    p_recordings = sub.add_parser(
        "recordings", help="Configure and manage provider request recordings"
    )
    recordings_sub = p_recordings.add_subparsers(dest="recordings_verb", metavar="verb")
    p_rec_status = recordings_sub.add_parser("status", help="Show configured mode and file")
    p_rec_status.add_argument("--json", action="store_true")
    p_rec_record = recordings_sub.add_parser("record", help="Record provider calls next start")
    p_rec_record.add_argument("--name", default=None, help="Managed recording ID")
    p_rec_replay = recordings_sub.add_parser("replay", help="Replay a recording next start")
    p_rec_replay.add_argument("selector", help="Managed ID or explicit file path")
    recordings_sub.add_parser("off", help="Disable record/replay next start")
    p_rec_list = recordings_sub.add_parser("list", help="List managed recordings")
    p_rec_list.add_argument("--json", action="store_true")
    p_rec_show = recordings_sub.add_parser("show", help="Show recording metadata")
    p_rec_show.add_argument("selector", help="Managed ID or explicit file path")
    p_rec_show.add_argument("--json", action="store_true")
    p_rec_show.add_argument("--content", action="store_true")
    p_rec_delete = recordings_sub.add_parser("delete", help="Delete one managed recording")
    p_rec_delete.add_argument("recording_id", help="Managed recording ID")
    p_rec_delete.add_argument("--yes", action="store_true")
    p_rec_prune = recordings_sub.add_parser("prune", help="Delete old managed recordings")
    p_rec_prune.add_argument("--older-than-days", type=int, required=True, metavar="N")
    p_rec_prune.add_argument("--dry-run", action="store_true")
    p_rec_prune.add_argument("--yes", action="store_true")
    return p_config, p_recordings


def _add_memory_command(sub):
    """Add the ``memory`` group."""
    # ---- memory (persistent, machine-wide knowledge) ----------------------
    p_memory = sub.add_parser("memory",
        help="Inspect / manage persistent memory (topics + sources + core).")
    memory_sub = p_memory.add_subparsers(dest="memory_verb", metavar="verb")
    memory_sub.add_parser("status",
        help="Show workspace contents, revision, writer health, and pending turns.")
    p_mr = memory_sub.add_parser("recall",
        help="Search memory and print the matching paragraphs.")
    p_mr.add_argument("query", nargs="+", help="Words to recall memories for")
    p_ms = memory_sub.add_parser("show",
        help="Print one memory file, e.g. topics/people/dave.md.")
    p_ms.add_argument("path", help="Path of the memory file to print")
    p_med = memory_sub.add_parser("edit",
        help="Open a memory file in $EDITOR; the edit lands only if it validates.")
    p_med.add_argument("path", help="Path of the memory file to open")
    p_msleep = memory_sub.add_parser("sleep",
        help="Reorganise topic files now, project memory included, instead of waiting for tonight.")
    p_msleep.add_argument("--model", default=None,
        help="Model to reorganise with (default: whatever your own CLI uses)")
    p_mregroup = memory_sub.add_parser("regroup",
        help="File memory notes into folders that follow meaning: one folder per company, person, paper or project.")
    p_mregroup.add_argument("--root", default=None,
        help="One memory workspace to regroup (default: personal memory and every project's)")
    p_mregroup.add_argument("--plan", default=None,
        help="JSON file of moves ({\"topics/a.md\": \"topics/kind/a/overview.md\"}) to apply to --root, without a model")
    p_mregroup.add_argument("--dry-run", action="store_true",
        help="Report what would move and what breaks the filing rule; change nothing")
    p_mregroup.add_argument("--model", default=None,
        help="Model that decides the grouping (default: whatever your own CLI uses)")
    p_mexp = memory_sub.add_parser("export",
        help="Tar+gzip the entire memory dir to a path.")
    p_mexp.add_argument("--out", default=None,
        help="Output path (default: ./openprogram-memory-<date>.tar.gz)")
    return p_memory


def _add_service_commands(sub):
    """Add worker, the stop/status/restart aliases and upgrade."""
    # ---- worker (persistent backend process) ------------------------------
    p_worker = sub.add_parser("worker",
        help="Manage the persistent worker process (webui + channels). "
             "All TUI / Web UI front-ends connect to this single process, "
             "so multiple front-ends and external channels share state.")
    worker_sub = p_worker.add_subparsers(dest="worker_verb", metavar="verb")
    worker_sub.add_parser("run",
        help="Run the worker in the foreground (blocking). Useful for "
             "debugging — Ctrl-C stops it.")
    worker_sub.add_parser("start",
        help="Spawn a detached worker in the background and return.")
    worker_sub.add_parser("stop",
        help="Stop the running worker; an installed service stays stopped until the next start or login.")
    worker_sub.add_parser("restart",
        help="Stop the running worker and start a fresh one.")
    worker_sub.add_parser("status",
        help="Show whether the worker is running, its PID, port, and uptime.")
    worker_sub.add_parser("install",
        help="Install as a login service (launchd on macOS, systemd --user "
             "on Linux, Task Scheduler on Windows). Auto-starts at login "
             "and restarts on crash.")
    worker_sub.add_parser("uninstall",
        help="Remove the system service.")

    # Top-level aliases that hide the internal "worker" noun. Running
    # `openprogram` already auto-starts the background service, so the only
    # verbs a user needs are stop / status / restart.
    sub.add_parser("stop",
        help="Stop the background OpenProgram service. The web UI stays "
             "reachable after you close the terminal until you run this.")
    sub.add_parser("status",
        help="Show whether the background service is running (PID, port, uptime).")
    sub.add_parser("restart",
        help="Restart the background service (picks up new code / config).")

    # ---- upgrade ----------------------------------------------------------
    p_upgrade = sub.add_parser("upgrade",
        help="Install the latest complete stable Release. In a source checkout, "
             "run the gated Git/build/probe/restart pipeline instead.")
    upgrade_sub = p_upgrade.add_subparsers(dest="upgrade_verb", metavar="verb")
    p_upgrade_status = upgrade_sub.add_parser("status",
        help="Show current/target version or SHA and whether an update is "
             "available. Read-only; source checkouts persist an explicit "
             "--channel.")
    # Repeated on the subparser so both `upgrade --json status` and the
    # natural `upgrade status --json` work.
    p_upgrade_status.add_argument("--json", action="store_true",
        help="Emit JSON")
    p_upgrade_status.add_argument("--channel", metavar="NAME",
        help="For a source checkout, report against and persist this channel "
             "instead of the configured one.")
    p_upgrade.add_argument("--channel", metavar="NAME",
        help="Release line to follow (default: stable). Source checkouts "
             "persist it as the `update.channel` setting.")
    p_upgrade.add_argument("--from", dest="release_directory", metavar="DIR",
        help="Version-store installs: read the update from a local copy of the "
             "update files (channel.json, its signature and the packs) in this directory.")
    p_upgrade.add_argument("--dry-run", action="store_true",
        help="Print planned steps without changing checkout, worker, or "
             "upgrade state. A source checkout still persists an explicit "
             "--channel.")
    p_upgrade.add_argument("--no-restart", action="store_true",
        help="Source checkout only: stop after the probe without restarting.")
    p_upgrade.add_argument("--yes", "-y", action="store_true",
        help="Source checkout only: allow a confirmed Git downgrade.")
    p_upgrade.add_argument("--json", action="store_true", help="Emit JSON")
    p_upgrade.add_argument("--check", action="store_true",
        help="Only report whether a stable update is available.")
    p_upgrade.add_argument("--prepare", action="store_true",
        help="Version-store installs: download, build and try the update, then "
             "hold it; the next `openprogram upgrade` switches to it.")
    p_upgrade.add_argument("--apply-held", action="store_true",
        help="Version-store installs: switch straight to an already-prepared "
             "update without checking the network first.")
    return p_worker, p_upgrade


def _add_machines_command(sub):
    """Add the ``machines`` group."""
    # ---- machines ----------------------------------------------------------
    p_machines = sub.add_parser("machines",
        help="Manage the machines OpenProgram reaches; a project is a folder on one of them")
    machines_sub = p_machines.add_subparsers(dest="machines_verb", metavar="verb")
    p_list = machines_sub.add_parser("list",
        help="List machines")
    p_list.add_argument("--kinds", action="store_true",
        help="Also list the connection methods and their settings")
    p_add = machines_sub.add_parser("add",
        help="Add or replace a machine")
    p_add.add_argument("id",
        help="Short id: lowercase letters, digits, '-' or '_'; it never changes")
    p_add.add_argument("--name", default="",
        help="Display name (default: the id)")
    p_add.add_argument("connection", nargs="+", metavar="METHOD [KEY=VALUE ...]",
        help="How the machine is reached: its connection method (ssh, wsl, docker, osworld, ...), then its "
             "settings as KEY=VALUE; `machines list --kinds` shows them")
    p_remove = machines_sub.add_parser("remove", help="Remove a machine")
    p_remove.add_argument("id", help="Machine id")
    p_enable = machines_sub.add_parser("enable", help="Switch a machine on")
    p_enable.add_argument("id", help="Machine id")
    p_disable = machines_sub.add_parser("disable",
        help="Switch a machine off: no feature uses it and its projects do not run")
    p_disable.add_argument("id", help="Machine id")
    p_test = machines_sub.add_parser("test",
        help="Check that a machine answers")
    p_test.add_argument("id", help="Machine id")


def _add_computers_command(sub):
    """Add the ``computers`` group."""
    p_computers = sub.add_parser("computers",
        help="Keep the setup the same on your paired computers, and move conversations between them")
    computers_sub = p_computers.add_subparsers(dest="computers_verb", metavar="verb")
    share_help = "What is shared, separated by commas: settings, skills, commands, mcp, instructions, models, keys"

    def verb(name, *, help, computer=None, yes=False):
        item = computers_sub.add_parser(name, help=help)
        if computer is not None:
            item.add_argument("computer", nargs=computer, help="Name or id of the paired computer; not needed when there is one")
        if yes:
            item.add_argument("-y", "--yes", action="store_true", help="Go ahead without asking")
        item.add_argument("--json", action="store_true", help="Emit JSON")
        return item

    verb("list", help="The paired computers, the last changes and the conversations on their way")
    for name, text in (("compare", "Show what differs; nothing is changed"),
                       ("share", "Make both the same after showing what changes, and keep them so")):
        item = verb(name, help=text, computer="?", yes=name == "share")
        item.add_argument("--share", metavar="KINDS", help=share_help)
        item.add_argument("--choose", action="append", metavar="ID=here|there|apart",
                          help="For one item: this computer's, the other one's, or a different one on each; can be repeated")
        item.add_argument("--all", choices=["here", "there", "apart"], help="The same for every item that differs on both")
    verb("sync", help="Compare now and take over what changed", computer="?")
    verb("off", help="No longer keep them the same; nothing is removed", computer="?")
    p_undo = verb("undo", help="Take back a change of the setup on both computers", yes=True)
    p_undo.add_argument("run", nargs="?", help="Its id from the list; without one the last")
    for name, text in (("move", "Continue a conversation on another computer"),
                       ("fetch", "Continue a conversation of another computer on this one")):
        item = computers_sub.add_parser(name, help=text)
        item.add_argument("session", help="Conversation id")
        item.add_argument("computer", nargs="?", help="Name or id of the paired computer; not needed when there is one")
        item.add_argument("--project", choices=["forward", "worktree", "new", "none"],
                          help="Where its project goes: into the project there, in a worktree beside it, in a new folder, or nowhere")
        item.add_argument("--folder", metavar="PATH", help="The new folder on the computer it goes to")
        item.add_argument("--ignored", action="append", metavar="FILE",
                          help="A file Git ignores, such as .env, that goes along too; can be repeated")
        item.add_argument("-y", "--yes", action="store_true", help="Go ahead without asking")
        item.add_argument("--json", action="store_true", help="Emit JSON")
    for name, text in (("again", "Go on with a move that broke off"), ("cancel", "Give up a move that is not finished")):
        verb(name, help=text).add_argument("move", help="Its id from the list")
    verb("stay", help="Use the copy here after all of a conversation that went on elsewhere").add_argument(
        "session", help="Conversation id")


def _add_group_users_command(accounts_sub):
    """Add ``channels accounts group-users``: who the Agent answers in groups."""
    channel_choices = ["telegram", "discord", "slack", "feishu", "dingtalk"]
    p_group_users = accounts_sub.add_parser("group-users",
        help="Choose who the Agent answers in group chats (telegram, discord, "
             "slack, feishu, dingtalk). A bound contact always has full access. Add others by "
             "platform user id, with full access (runs as you, with every "
             "tool) or chat access (replies and memory only). Anyone not "
             "listed gets no reaction at all. Applies to the next message.")
    verbs = p_group_users.add_subparsers(dest="group_users_verb", metavar="verb")

    def add_common(parser, *, group_required=False):
        parser.add_argument("channel", help="Channel id", choices=channel_choices)
        parser.add_argument("--id", default="default",
            help="Account id (default: 'default')")
        parser.add_argument("--group", required=group_required, default=None,
            help="Group id (Telegram chat id, Discord channel id, Slack "
                 "channel id). A group with lists of its own ignores the "
                 "account's lists. Omit for the account's lists.")

    p_list = verbs.add_parser("list", help="Show who has access")
    add_common(p_list)
    p_add = verbs.add_parser("add",
        help="Give a user access, or change the access they have")
    add_common(p_add)
    p_add.add_argument("user_id",
        help="Stable platform user id (numeric on Telegram and Discord, "
             "U... on Slack), never a username or display name")
    p_add.add_argument("--access", required=True, choices=["full", "chat"],
        help="full: runs as you with every tool. chat: replies and memory only")
    p_remove = verbs.add_parser("remove", help="Take a user off the lists")
    add_common(p_remove)
    p_remove.add_argument("user_id", help="Stable platform user id")
    p_reset = verbs.add_parser("reset",
        help="Drop a group's own lists so the account's lists apply to it again")
    add_common(p_reset, group_required=True)


def _add_channels_command(sub):
    """Add the ``channels`` group with its accounts, access and bindings."""
    # ---- channels ---------------------------------------------------------
    p_channels = sub.add_parser("channels",
        help="Run / inspect chat-channel bots (Telegram, Discord, Slack, WeChat, Feishu, DingTalk)")
    channels_sub = p_channels.add_subparsers(dest="channels_verb", metavar="verb")
    channels_sub.add_parser("list", help="Show per-platform enable + config status")
    channels_sub.add_parser("setup",
        help="Interactive wizard — pick channel, log in (QR / token), "
             "bind to an agent. One command instead of "
             "`accounts add` + `accounts login` + `bindings add`. "
             "Channels run inside the background service — start it by "
             "running `openprogram`.")
    # ---- channels accounts --------------------------------------------
    p_chacct = channels_sub.add_parser("accounts",
        help="Manage channel bot accounts (WeChat, Telegram, etc.)")
    p_chacct_sub = p_chacct.add_subparsers(dest="accounts_verb",
                                            metavar="verb")
    p_chacct_sub.add_parser("list", help="List every channel account")
    p_chacct_add = p_chacct_sub.add_parser("add",
        help="Create a new channel account and prompt for credentials")
    p_chacct_add.add_argument("channel", help="Channel id (telegram, discord, slack, wechat, feishu, dingtalk)",
        choices=["wechat", "telegram", "discord", "slack", "feishu", "dingtalk"])
    p_chacct_add.add_argument("--id", default="default",
        help="Account id (default: 'default')")
    p_chacct_rm = p_chacct_sub.add_parser("rm",
        help="Delete a channel account (also drops its bindings)")
    p_chacct_rm.add_argument("channel", help="Channel id the account belongs to",
        choices=["wechat", "telegram", "discord", "slack", "feishu", "dingtalk"])
    p_chacct_rm.add_argument("account_id", help="Account id to remove")
    p_chacct_login = p_chacct_sub.add_parser("login",
        help="Re-run the login flow for an account (e.g. WeChat QR)")
    p_chacct_login.add_argument("channel", help="Channel id to log into",
        choices=["wechat", "telegram", "discord", "slack", "feishu", "dingtalk"])
    p_chacct_login.add_argument("--id", default="default",
        help="Account id (default: 'default')")
    p_chacct_set = p_chacct_sub.add_parser("set",
        help="Set an account behavior setting: require_mention=on|off "
             "and ack_reaction=on|off (telegram, discord, slack, feishu, dingtalk; apply "
             "to the next message), group_sessions=shared|per-user "
             "(telegram; restart the worker to apply), "
             "sender_access=owner|paired (all channels; owner, the "
             "default, gives bound contacts and a group's full-access "
             "users the local owner's tools and approvals, paired limits "
             "everyone on the account to replies and memory). Who may talk "
             "in a group is set with `group-users`.")
    p_chacct_set.add_argument("channel", help="Channel id",
        choices=["wechat", "telegram", "discord", "slack", "feishu", "dingtalk"])
    p_chacct_set.add_argument("key", help="Setting key (see channel docs)")
    p_chacct_set.add_argument("value", help="Setting value")
    p_chacct_set.add_argument("--id", default="default",
        help="Account id (default: 'default')")
    _add_group_users_command(p_chacct_sub)

    # ---- channels access ------------------------------------------------
    p_chaccess = channels_sub.add_parser("access",
        help="Inbound sender access control: allowlist + pairing codes. "
             "Unknown senders get a pairing code instead of driving the "
             "agent; approve them here (never from the chat itself). An "
             "account takes any number of approved senders — they share one "
             "agent and one memory, which records who said what.")
    p_chaccess_sub = p_chaccess.add_subparsers(dest="access_verb",
                                               metavar="verb")
    p_cha_list = p_chaccess_sub.add_parser("list",
        help="Show policy, allowlist and pending pairing codes")
    p_cha_list.add_argument("channel", nargs="?", default=None,
        help="Limit to one channel (optional)")
    p_cha_approve = p_chaccess_sub.add_parser("approve",
        help="Approve a pending sender by pairing code")
    p_cha_approve.add_argument("channel",
        choices=["wechat", "telegram", "discord", "slack", "feishu", "dingtalk"])
    p_cha_approve.add_argument("code", help="Pairing code the sender received")
    p_cha_approve.add_argument("--id", default="default",
        help="Account id (default: 'default')")
    p_cha_allow = p_chaccess_sub.add_parser("allow",
        help="Allowlist a platform user id directly (no pairing code needed)")
    p_cha_allow.add_argument("channel",
        choices=["wechat", "telegram", "discord", "slack", "feishu", "dingtalk"])
    p_cha_allow.add_argument("user_id", help="Platform-native sender id")
    p_cha_allow.add_argument("--id", default="default",
        help="Account id (default: 'default')")
    p_cha_revoke = p_chaccess_sub.add_parser("revoke",
        help="Remove a sender from the allowlist (and pending list)")
    p_cha_revoke.add_argument("channel",
        choices=["wechat", "telegram", "discord", "slack", "feishu", "dingtalk"])
    p_cha_revoke.add_argument("user_id", help="Platform-native sender id")
    p_cha_revoke.add_argument("--id", default="default",
        help="Account id (default: 'default')")
    # ---- channels bindings --------------------------------------------
    p_chb = channels_sub.add_parser("bindings",
        help="Route inbound channel messages to agents")
    p_chb_sub = p_chb.add_subparsers(dest="bindings_verb", metavar="verb")
    p_chb_sub.add_parser("list", help="Show every routing rule")
    p_chb_add = p_chb_sub.add_parser("add",
        help="Add a binding: inbound messages matching (channel, account, "
             "optional peer) go to the given agent")
    p_chb_add.add_argument("agent_id", help="Agent that matching inbound messages route to")
    p_chb_add.add_argument("--channel", required=True, help="Channel id this binding matches",
        choices=["wechat", "telegram", "discord", "slack", "feishu", "dingtalk"])
    p_chb_add.add_argument("--account", default=None,
        help="Account id (omit for channel-wide)")
    p_chb_add.add_argument("--peer", default=None,
        help="Specific peer id (user_id / chat_id) — omit for broad rule")
    p_chb_add.add_argument("--peer-kind", default="direct", help="Peer kind: direct | group (default: direct)",
        choices=["direct", "group", "channel"])
    p_chb_rm = p_chb_sub.add_parser("rm",
        help="Remove a binding by its id (see `bindings list`)")
    p_chb_rm.add_argument("binding_id", help="Binding id to remove (see `channels bindings list`)")
    return p_channels, p_chacct, p_chaccess, p_chb


def _add_mcp_command(sub):
    """Add the ``mcp`` group."""
    # ---- mcp -------------------------------------------------------------
    p_mcp = sub.add_parser("mcp",
        help="Manage MCP (Model Context Protocol) servers. Talks to "
             "the background service — start it first by running "
             "`openprogram`. Same backend as the webui /mcp page and "
             "the TUI /mcp command.")
    p_mcp_sub = p_mcp.add_subparsers(dest="mcp_verb", metavar="verb")
    p_mcp_token = p_mcp_sub.add_parser(
        "token", help="Manage the independent stdio MCP server token"
    )
    p_mcp_token_sub = p_mcp_token.add_subparsers(
        dest="mcp_token_verb", metavar="verb"
    )
    p_mcp_token_sub.add_parser(
        "create", help="Create and print a new stdio MCP server token"
    )
    p_mcp_token.set_defaults(_cmd_parser=p_mcp_token)
    p_mcp_sub.add_parser("serve", help="Serve authenticated MCP over local stdio")
    p_mcp_sub.add_parser("list", help="List every configured MCP server with state")
    p_mcp_show = p_mcp_sub.add_parser("show", help="Show one server's tools + full schemas")
    p_mcp_show.add_argument("name", help="MCP server name to show")
    p_mcp_add = p_mcp_sub.add_parser("add",
        help="Add a server by the command that starts it, or a remote one by "
             "its address, and connect it at once.")
    p_mcp_add.add_argument("name", help="Short identifier (used as tool prefix)")
    p_mcp_add.add_argument("server_command", metavar="command", nargs="+",
        help="Command and args to spawn the server, e.g. `npx -y @drawio/mcp`, "
             "or the https:// address of a remote server. A remote server signs "
             "in in the browser unless one of the options below says otherwise")
    p_mcp_add.add_argument("--env", action="append", default=None,
        metavar="KEY=VALUE",
        help="Env var to inject into the subprocess (repeatable)")
    p_mcp_add.add_argument("--timeout", type=float, default=30.0,
        help="Seconds for the start and for listings; a tool call may take at least as long (default: 30)")
    p_mcp_add.add_argument("--disabled", action="store_true",
        help="Create the entry but don't start it")
    p_mcp_add.add_argument("--token", action="store_true",
        help="Remote: ask for a bearer token instead of a sign-in")
    p_mcp_add.add_argument("--no-auth", action="store_true",
        help="Remote: the server needs neither a sign-in nor a token")
    p_mcp_add.add_argument("--sse", action="store_true",
        help="Remote: the address speaks the older SSE transport")
    p_mcp_add.add_argument("--client-id", default="",
        help="Remote: sign in with this OAuth client you registered yourself")
    p_mcp_add.add_argument("--client-secret", action="store_true",
        help="Remote: ask for the secret of that client")
    p_mcp_add.add_argument("--redirect-port", type=int, default=0,
        help="Remote: port of the redirect address registered with that client")
    p_mcp_add.add_argument("--scope", default="",
        help="Remote: OAuth scopes to ask for (default: the ones the server names)")
    p_mcp_sub.add_parser("services",
        help="List the services that connect by name, such as github or gmail")
    p_mcp_connect = p_mcp_sub.add_parser("connect",
        help="Connect one of the services: opens its sign-in page, or asks for "
             "the token or the OAuth client it needs")
    p_mcp_connect.add_argument("name", help="Service name (see `mcp services`)")
    p_mcp_connect.add_argument("--client-id", default="",
        help="OAuth client ID you registered with the service's maker")
    p_mcp_connect.add_argument("--client-of", default="", metavar="NAME",
        help="Use the client already entered for the server NAME of the same maker")
    p_mcp_signin = p_mcp_sub.add_parser("signin",
        help="Sign in to a server again, also with another account; "
             "the present sign-in stays in use until the new one is finished")
    p_mcp_signin.add_argument("name", help="MCP server name to sign in to")
    p_mcp_finish = p_mcp_sub.add_parser("finish",
        help="Finish a sign-in done in a browser on another computer: asks for "
             "the address that browser ended on")
    p_mcp_finish.add_argument("name", help="MCP server name that waits for a sign-in")
    p_mcp_cancel = p_mcp_sub.add_parser("cancel", help="Stop waiting for a sign-in")
    p_mcp_cancel.add_argument("name", help="MCP server name that waits for a sign-in")
    p_mcp_set = p_mcp_sub.add_parser("set",
        help="Change when and where a server runs, for which project, and how long its calls may take")
    p_mcp_set.add_argument("name", help="MCP server name to change")
    p_mcp_set.add_argument("--keep-running", choices=["on", "off"], default=None,
        help="Local: on keeps it running, off starts it at the first call")
    p_mcp_set.add_argument("--idle-minutes", default=None, metavar="MINUTES",
        help="Local: stop it after this long without use; `default` is 30")
    p_mcp_set.add_argument("--tool-timeout", default=None, metavar="SECONDS",
        help="How long a tool call may stay silent; `default` is 300")
    p_mcp_set.add_argument("--project", default=None, metavar="PROJECT",
        help="Offer it only in the conversations of this project (its folder, name or id); `all` for every one")
    p_mcp_set.add_argument("--cwd", default=None, metavar="FOLDER",
        help="Local: the folder it starts in; `default` is OpenProgram's own")
    p_mcp_rm = p_mcp_sub.add_parser("rm", help="Remove a server (stop + delete config)")
    p_mcp_rm.add_argument("name", help="MCP server name to remove")
    p_mcp_rs = p_mcp_sub.add_parser("restart", help="Stop + respawn one server")
    p_mcp_rs.add_argument("name", help="MCP server name to restart")
    p_mcp_en = p_mcp_sub.add_parser("enable", help="Enable + spawn")
    p_mcp_en.add_argument("name", help="MCP server name to enable")
    p_mcp_dis = p_mcp_sub.add_parser("disable", help="Stop + mark disabled (config kept)")
    p_mcp_dis.add_argument("name", help="MCP server name to disable")
    p_mcp_sub.add_parser("edit",
        help="Removed: raw editing exposed stored secrets. Use add/rm or the "
             "MCP settings page.")
    p_mcp_test = p_mcp_sub.add_parser("test",
        help="Spawn an ad-hoc config and verify the server starts + "
             "returns a tool list. Doesn't write disk.")
    p_mcp_test.add_argument("name", help="Name to label this MCP server under")
    p_mcp_test.add_argument("server_command", metavar="command", nargs="+",
        help="Command and args that launch the MCP server")
    p_mcp_test.add_argument("--env", action="append", default=None, help="Extra env var as KEY=VALUE (repeatable)",
        metavar="KEY=VALUE")
    p_mcp_test.add_argument("--timeout", type=float, default=30.0, help="Startup timeout in seconds (default: 30)")
    return p_mcp


def _add_agents_command(sub):
    """Add the ``agents`` group."""
    # ---- agents ----------------------------------------------------------
    p_agents = sub.add_parser("agents",
        help="Manage agents (each agent is a named persona with its own "
             "model, skills, tools, and session store)")
    p_agents_sub = p_agents.add_subparsers(dest="agents_verb", metavar="verb")
    p_ag_list = p_agents_sub.add_parser("list", help="List every agent")
    p_ag_list.add_argument("--json", action="store_true", help="Emit JSON")
    p_ag_add = p_agents_sub.add_parser("add",
        help="Create a new agent record")
    p_ag_add.add_argument("id", help="Agent id (e.g. main, family, work)")
    p_ag_add.add_argument("--name", default="",
        help="Human-readable name")
    p_ag_add.add_argument("--provider", default="",
        help="LLM provider (claude-code, openai-codex, anthropic, ...)")
    p_ag_add.add_argument("--model", default="",
        help="Model id within that provider")
    p_ag_add.add_argument("--effort", default="medium",
        choices=["low", "medium", "high", "xhigh", "max", "ultra", "persistent"],
        help="Default reasoning effort")
    p_ag_add.add_argument("--default", action="store_true",
        help="Mark this agent as the default")
    p_ag_add.add_argument("--json", action="store_true", help="Emit JSON")
    p_ag_upd = p_agents_sub.add_parser("update", help="Update an existing agent's configuration")
    p_ag_upd.add_argument("id", help="Agent id to update")
    p_ag_upd.add_argument("--name", default=None, help="Updated display name")
    p_ag_upd.add_argument("--description", default=None, help="Updated description")
    p_ag_upd.add_argument("--provider", default=None, help="Updated provider id")
    p_ag_upd.add_argument("--model", default=None, help="Updated model id")
    p_ag_upd.add_argument("--effort", choices=["low", "medium", "high", "xhigh", "max", "ultra", "persistent"], default=None, help="Updated reasoning effort")
    p_ag_upd.add_argument("--system-prompt", default=None, help="Inline system prompt text")
    p_ag_upd.add_argument("--system-prompt-file", default=None, help="Read system prompt text from file")
    p_ag_upd.add_argument("--always-on", choices=["on", "off"], default=None, help="Enable or disable always-on mode")
    p_ag_upd.add_argument("--json", action="store_true", help="Emit JSON")
    p_ag_dup = p_agents_sub.add_parser("duplicate", help="Clone an existing agent record")
    p_ag_dup.add_argument("id", help="Source agent id")
    p_ag_dup.add_argument("--target-id", default=None, help="New agent id (optional)")
    p_ag_dup.add_argument("--name", default=None, help="Display name for the duplicated agent")
    p_ag_dup.add_argument("--json", action="store_true", help="Emit JSON")
    p_ag_rm = p_agents_sub.add_parser("rm",
        help="Delete an agent and all its sessions")
    p_ag_rm.add_argument("id", help="Agent id to remove")
    p_ag_rm.add_argument("--json", action="store_true", help="Emit JSON")
    p_ag_show = p_agents_sub.add_parser("show",
        help="Print one agent's full record")
    p_ag_show.add_argument("id", help="Agent id to show (config + channel bindings)")
    p_ag_show.add_argument("--json", action="store_true", help="Emit JSON")
    p_ag_def = p_agents_sub.add_parser("set-default",
        help="Mark an agent as the default")
    p_ag_def.add_argument("id", help="Agent id to make the default")
    p_ag_def.add_argument("--json", action="store_true", help="Emit JSON")
    return p_agents


def _add_scheduler_and_providers_commands(sub):
    """Add scheduler-worker and the ``providers`` group."""
    # ---- scheduler-worker -------------------------------------------------
    p_cron = sub.add_parser("scheduler-worker", aliases=["cron-worker"],
        help="Foreground loop that fires Scheduler tasks")
    p_cron.add_argument("--once", action="store_true",
        help="Evaluate one tick and exit")
    p_cron.add_argument("--list", action="store_true",
        help="Show each entry with match status")

    # ---- providers --------------------------------------------------------
    p_providers = sub.add_parser("providers",
        aliases=["secrets"],
        help="Manage LLM providers / stored credentials "
             "(login, list, status, doctor, ...). `secrets` is an alias.")
    providers_sub = p_providers.add_subparsers(dest="providers_cmd", metavar="verb")
    from openprogram.interfaces.cli.commands.providers import build_parser as _build_provider_verbs
    _build_provider_verbs(providers_sub)
    return p_providers


def _add_setup_command(sub):
    """Add the ``setup`` verb."""
    # ---- setup (unified) — first-run wizard, menu loop, or jump-to-section
    # Three usage shapes under one verb. All three are positional — no
    # mode flags — so the help reads as one consistent grammar:
    #
    #   openprogram setup                  # full wizard (default — first-run)
    #   openprogram setup menu             # interactive section picker
    #   openprogram setup <section>        # jump to one section
    #
    # The positional accepts ``menu`` (special) plus every section name:
    # view, model, tools, agent, skills, ui, memory, profile, search, tts,
    # channels, backend. Provider configuration lives under
    # ``openprogram providers setup`` — it has its own login / profile
    # flows that don't fit the section model, so we don't duplicate it.
    SETUP_SECTIONS = (
        "view", "model", "tools", "agent", "skills", "ui", "memory",
        "profile", "search", "tts", "channels", "backend",
    )
    SETUP_TARGETS = ("menu",) + SETUP_SECTIONS
    p_setup = sub.add_parser(
        "setup",
        help="Run the setup wizard (first-run by default; "
             "`menu` for picker, `<section>` to jump).",
    )
    p_setup.add_argument(
        "target", nargs="?", default=None, choices=SETUP_TARGETS,
        metavar="[menu | <section>]",
        help="``menu`` opens the interactive picker; a section name "
             "(view / model / tools / agent / skills / ui / memory / profile / "
             "search / tts / channels / backend) jumps to that section; "
             "omit for the full first-run wizard.",
    )


def _add_transcript_command(sub) -> None:
    """``openprogram transcript``: a ``--print`` run's transcript rebuilt
    from its state, for a run killed before it wrote ``--transcript-file``."""
    p_transcript = sub.add_parser(
        "transcript",
        help="Rebuild a --print run's transcript from its stored state",
        description="Write the transcript of the --print run a state directory "
                    "holds, one JSON record per line, as --transcript-file writes it.")
    p_transcript.add_argument("--state", metavar="DIR", default=None,
        help="State directory to read (default: the active profile's)")
    p_transcript.add_argument("--session", metavar="ID", default=None,
        help="Conversation to read; needed when the state holds more than one")
    p_transcript.add_argument("--output", "-o", metavar="PATH", default=None,
        help="Write the transcript here instead of stdout")


def _add_trace_command(sub):
    """Add the ``trace`` group."""
    p_trace = sub.add_parser(
        "trace",
        help="Inspect persisted session traces, DAG call trees, and token usage",
    )
    trace_sub = p_trace.add_subparsers(dest="trace_verb", metavar="verb")
    p_trace_show = trace_sub.add_parser(
        "show",
        help="Show sessions, DAG call tree, and token usage from a trace directory",
    )
    p_trace_show.add_argument(
        "directory",
        help="Trace directory created by run_scope(trace_dir=...) or OPENPROGRAM_TRACE_DIR",
    )
    p_trace_show.add_argument(
        "--session",
        dest="session_id",
        default=None,
        help="Inspect only one session id",
    )
    p_trace_show.add_argument("--json", action="store_true", help="Emit JSON")
    return p_trace


def _add_evals_command(sub):
    """Add the ``evals`` group."""
    p_evals = sub.add_parser("evals", help="Manage and run trajectory/counterfactual eval suites")
    evals_sub = p_evals.add_subparsers(dest="evals_verb", metavar="verb")
    p_evals_list = evals_sub.add_parser("list", help="List registered eval suites")
    p_evals_list.add_argument("--limit", type=int, default=100, help="Max suites to list")
    p_evals_run = evals_sub.add_parser("run", help="Run an eval suite")
    p_evals_run.add_argument("suite_id", help="Eval suite id")
    p_evals_run.add_argument("--version", type=int, default=None, help="Eval suite version")
    p_evals_diff = evals_sub.add_parser("diff", help="Diff two eval runs for regressions and improvements")
    p_evals_diff.add_argument("baseline_id", help="Baseline eval run id")
    p_evals_diff.add_argument("candidate_id", help="Candidate eval run id")
    p_evals_matrix = evals_sub.add_parser("matrix", help="Run an A/B counterfactual variant matrix")
    p_evals_matrix.add_argument("suite_id", help="Eval suite id")
    p_evals_matrix.add_argument("--variants", required=True, help="JSON list of variant configs")
    p_evals_matrix.add_argument("--version", type=int, default=None, help="Eval suite version")
    return p_evals


def _add_core_domain_commands(sub):
    from openprogram.interfaces.cli.parser_domains import add_core_domain_commands

    return add_core_domain_commands(sub)


def _add_observability_domain_commands(sub):
    from openprogram.interfaces.cli.parser_domains import add_observability_domain_commands

    return add_observability_domain_commands(sub)


# Ordered subcommand groups and their top-level verb names (including aliases).
# Keeping exact insertion order preserves full ``build_parser()`` output for
# shell completions, reference docs, and tests while letting argv-aware builds
# instantiate only the single group needed for the invoked command.
_SUBCOMMAND_GROUPS: tuple[tuple[frozenset[str], object], ...] = (
    (frozenset({"completion", "dev", "logs", "rescue", "self-update", "versions"}), _add_maintenance_commands),
    (frozenset({"chat", "tui"}), _add_chat_command),
    (frozenset({"programs"}), _add_programs_command),
    (frozenset({"chat-link", "knowledge", "plugins", "references", "routines", "skills"}), _add_skills_and_plugins_commands),
    (frozenset({"acp", "diagnostics", "doctor", "performance", "permissions", "profiles", "terminal-setup"}), _add_diagnostic_commands),
    (frozenset({"backup", "trash"}), _add_trash_and_backup_commands),
    (frozenset({"storage", "uninstall"}), _add_storage_commands),
    (frozenset({"import"}), _add_import_command),
    (frozenset({"redaction"}), _add_redaction_command),
    (frozenset({"gitlab", "language"}), _add_gitlab_command),
    (frozenset({"features"}), _add_features_command),
    (frozenset({"sessions"}), _add_sessions_command),
    (frozenset({"execution", "jobs"}), _add_execution_and_jobs_commands),
    (frozenset({"evals"}), _add_evals_command),
    (frozenset({"subagent"}), _add_subagent_command),
    (frozenset({"config", "ports", "recordings", "web"}), _add_web_and_settings_commands),
    (frozenset({"memory"}), _add_memory_command),
    (frozenset({"restart", "status", "stop", "upgrade", "worker"}), _add_service_commands),
    (frozenset({"machines"}), _add_machines_command),
    (frozenset({"computers"}), _add_computers_command),
    (frozenset({"channels"}), _add_channels_command),
    (frozenset({"mcp"}), _add_mcp_command),
    (frozenset({"agents"}), _add_agents_command),
    (frozenset({"cron-worker", "providers", "scheduler-worker", "secrets"}), _add_scheduler_and_providers_commands),
    (frozenset({"setup"}), _add_setup_command),
    (frozenset({"transcript"}), _add_transcript_command),
    (frozenset({"trace"}), _add_trace_command),
    (frozenset({"conversations", "harnesses", "mesh", "models", "projects", "scheduler"}), _add_core_domain_commands),
    (frozenset({
        "analytics", "approvals", "board", "compare", "compliance", "gateway",
        "goals", "live-control", "policies", "quotas", "remote-access",
        "research", "routing", "share", "translate", "usage", "voice", "worktrees",
    }), _add_observability_domain_commands),
)

_COMMAND_BUILDERS: dict[str, object] = {
    name: builder
    for names, builder in _SUBCOMMAND_GROUPS
    for name in names
}

_ROOT_BOOL_FLAGS = frozenset({
    "-h", "--help", "--version",
    "--standalone", "--include-partial-messages", "--continue", "-c",
    "--no-project-binding", "--no-web", "--no-alt-screen", "--screen-reader", "--private",
})
_ROOT_VALUE_FLAGS = frozenset({
    "--output-format", "--permission-mode", "--session-id", "--at",
    "--json-schema", "--model", "--effort", "--usage-file", "--transcript-file",
    "--profile", "--resume",
    "--max-turns", "--max-budget-usd", "--fallback-model",
    "--allowed-tools", "--disallowed-tools", "--append-system-prompt",
})
_ROOT_OPTIONAL_VALUE_FLAGS = frozenset({"--print", "-p"})


def _detect_lazy_builder(argv: Sequence[str]) -> tuple[bool, object | None]:
    """Identify the single subcommand group builder needed for ``argv``.

    Returns ``(True, None)`` when only the root parser is needed (bare chat,
    ``--print``, ``--help``, ``--version``), ``(True, builder)`` when one
    known top-level verb is invoked, or ``(False, None)`` when ambiguous or
    unknown tokens require the full parser (e.g. typo suggestions).
    """
    idx = 0
    total = len(argv)
    while idx < total:
        tok = argv[idx]
        if tok == "--":
            return False, None
        if tok in ("-h", "--help", "--version"):
            return True, None
        if tok in _ROOT_VALUE_FLAGS:
            idx += 2
            continue
        if tok in _ROOT_OPTIONAL_VALUE_FLAGS:
            if idx + 1 < total and not argv[idx + 1].startswith("-"):
                idx += 2
            else:
                idx += 1
            continue
        if tok in _ROOT_BOOL_FLAGS:
            idx += 1
            continue
        if tok.startswith("-"):
            opt, sep, _ = tok.partition("=")
            if sep and (opt in _ROOT_VALUE_FLAGS or opt in _ROOT_OPTIONAL_VALUE_FLAGS):
                idx += 1
                continue
            return False, None
        builder = _COMMAND_BUILDERS.get(tok)
        if builder is not None:
            return True, builder
        return False, None
    return True, None


def _attach_cmd_parser_defaults(created) -> None:
    if created is None:
        return
    if isinstance(created, argparse.ArgumentParser):
        created.set_defaults(_cmd_parser=created)
        return
    for item in created:
        if isinstance(item, argparse.ArgumentParser):
            item.set_defaults(_cmd_parser=item)


def build_parser(argv: Sequence[str] | None = None) -> argparse.ArgumentParser:
    """The ``openprogram`` argument parser.

    Separate from ``main()`` so tools (docs reference generator, shell
    completions, tests) can walk the full command tree when called with no
    arguments. When ``argv`` is passed by the CLI entrypoint, only the
    invoked subcommand group's parser is constructed (avoiding ~70–80 ms of
    unused subparser instantiation on ``--help``, ``--print``, and single-verb
    commands).
    """
    parser = _create_root_parser()

    # help=SUPPRESS hides argparse's default flat, add-order subcommand dump
    # (rescue/logs/completion first, daily commands scattered mid-list). The
    # grouped, curated list in ``epilog`` replaces it. Each sub-parser keeps
    # its own ``help=`` so ``openprogram <verb> -h`` still works.
    sub = parser.add_subparsers(dest="command", metavar="<command>",
                                help=argparse.SUPPRESS)

    if argv is not None:
        can_lazy, builder = _detect_lazy_builder(argv)
        if can_lazy:
            if builder is not None:
                _attach_cmd_parser_defaults(builder(sub))
            return parser

    # main() 的 dispatch 需要这些子 parser(缺 verb 时打印对应 help),
    # 但它们是本函数局部变量 — 经 set_defaults 盖进 args,嵌套子命令
    # 由更深一层覆盖,args._cmd_parser 恒为选中路径上最深的一个。
    for _, group_builder in _SUBCOMMAND_GROUPS:
        _attach_cmd_parser_defaults(group_builder(sub))

    return parser
