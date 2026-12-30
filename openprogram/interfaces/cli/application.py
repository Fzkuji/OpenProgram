"""
OpenProgram CLI.

Single-verb model (openclaw / gh / docker style). The top-level grammar
is:

    openprogram                           launch the terminal UI
                                          (Ink when the terminal supports raw
                                          input, otherwise Rich)
    openprogram tui                       same as bare openprogram
    openprogram chat                      alias for `openprogram tui`
    openprogram --print "prompt"          one-shot — send prompt,
                                          print reply, exit
    openprogram --resume <session-id>     resume a prior chat session

    openprogram <verb> ...                everything else (web, programs,
                                          skills, providers, ...)

Examples:

    openprogram
    openprogram tui
    openprogram chat
    openprogram tui --print "summarise this file"
    openprogram tui --resume local_a1b2c3

    openprogram web                       browser UI (frontend + backend)

    openprogram programs list
    openprogram programs run my_func --arg key=value

    openprogram skills list
    openprogram skills install --target claude

    openprogram sessions list
    openprogram sessions resume <id> "answer"

    openprogram providers list
    openprogram providers login anthropic

Note on retired flags: ``--tui`` / ``--no-tui`` / ``--web`` / ``--cli``
are gone. The chat mode is now implicit (``openprogram`` is chat); the
    browser is a verb (``openprogram web``); the REPL is the line-oriented
    fallback when Ink can't initialise. ``--no-tui`` had no good
analogue (the verb-based design wins where the flag would have lost),
so it's removed entirely.
"""

import logging
import os
import sys
import json
from pathlib import Path

from openprogram.host._platform.environment import ensure_utf8_stdio as _ensure_utf8_stdio
from openprogram.host._platform.environment import tui_child_requires_direct_stdio_inheritance
from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.parser import build_parser

_DEFAULT_BUILD_PARSER = build_parser

_log = logging.getLogger(__name__)


# --- Validated TUI TTY redirect ---------------------------------------------
# When the user is launching the Ink TUI (no subcommand or just `--resume`),
# we want a clean terminal for startup output. main() performs this dup2 only
# after argparse accepts the complete invocation and applies --profile, so CLI
# errors stay visible and later startup noise lands in a log file. The original
# tty fds are exposed as module attributes so cli_ink can hand them to Node.

_TUI_TTY_OUT: int | None = None
_TUI_TTY_ERR: int | None = None


def _looks_like_tui_invocation(argv: list[str]) -> bool:
    """Return True iff ``argv`` launches the interactive TUI.

    Bare ``openprogram``, ``openprogram tui``, ``openprogram chat``, and
    ``openprogram --resume <id>`` launch the TUI. Any ``--print`` / ``-p`` /
    ``--help`` / ``--version`` flag or any other subcommand (current or future)
    keeps plain stdio with no startup log redirect.
    """
    bypass_flags = {
        "--print", "-p", "--help", "-h", "--version", "--print-prompt",
    }
    value_flags = {
        "--profile", "--resume", "--output-format", "--permission-mode",
        "--session-id", "--at", "--json-schema", "--model", "--effort",
        "--usage-file", "--transcript-file",
        "--max-turns", "--max-budget-usd", "--fallback-model",
        "--allowed-tools", "--disallowed-tools", "--append-system-prompt",
    }
    bool_flags = {
        "--standalone", "--include-partial-messages", "--continue", "-c",
        "--no-project-binding", "--no-web", "--no-alt-screen", "--screen-reader",
        "--private",
    }
    skip_value = False
    for arg in argv:
        if skip_value:
            skip_value = False
            continue
        if arg in bypass_flags or arg.startswith("--print=") or arg.startswith("-p="):
            return False
        if arg in value_flags:
            skip_value = True
            continue
        if any(arg.startswith(flag + "=") for flag in value_flags):
            continue
        if arg in bool_flags:
            continue
        if arg.startswith("-"):
            continue
        return arg in ("tui", "chat")
    return True


def _early_profile_from_argv(argv: list[str]) -> str | None:
    """Read the top-level profile without reparsing so startup logs follow it."""
    for index, arg in enumerate(argv):
        if arg == "--profile" and index + 1 < len(argv):
            return argv[index + 1]
        if arg.startswith("--profile="):
            return arg.partition("=")[2]
    return None


def _tui_startup_log_path(argv: list[str] | None = None) -> Path:
    """Return the active profile's Ink startup log path."""
    from openprogram.state.paths import get_logs_dir, set_active_profile

    profile = _early_profile_from_argv(sys.argv[1:] if argv is None else argv)
    if profile is not None:
        set_active_profile(profile)
    return get_logs_dir() / "ink-startup.log"


def _maybe_redirect_for_tui() -> None:
    global _TUI_TTY_OUT, _TUI_TTY_ERR
    # Ink must receive the original Windows console handles by inheritance.
    # The compatibility seam owns the platform decision; skipping this log
    # redirect does not disable the TUI or its Rich fallback.
    if tui_child_requires_direct_stdio_inheritance():
        return
    try:
        if not sys.stdout.isatty():
            return
    except Exception:
        return
    if not _looks_like_tui_invocation(sys.argv[1:]):
        return
    try:
        log_path = _tui_startup_log_path()
        log_dir = log_path.parent
        log_dir.mkdir(parents=True, exist_ok=True)
        _TUI_TTY_OUT = os.dup(1)
        _TUI_TTY_ERR = os.dup(2)
        fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)
    except Exception:
        # If anything goes wrong with the redirect we'd rather have a noisy
        # terminal than block the launch.
        _TUI_TTY_OUT = None
        _TUI_TTY_ERR = None


def _is_cli_process() -> bool:
    """Return whether this package was imported by an OpenProgram entry point."""
    executable = Path(sys.argv[0]).name.lower()
    if executable in {
        "openprogram",
        "openprogram.exe",
        "openprogram-script.py",
    }:
        return True
    if executable != "__main__.py":
        return False
    # `python -m openprogram` or `python -m openprogram.interfaces.cli`.
    parent = Path(sys.argv[0]).parent
    return parent.name == "openprogram" or parent.parts[-3:] == (
        "openprogram", "interfaces", "cli",
    )


def _need_subcommand(parser) -> None:
    """A container verb was run with no subcommand: print its subcommands in
    short and exit 2, so a bare ``openprogram <verb>`` never silently does
    nothing or exits 0."""
    parser.print_commands()
    sys.exit(2)


def _editor_command() -> list[str]:
    """The user's editor and its arguments: ``VISUAL``, ``EDITOR``, or the system's own."""
    import shutil

    from openprogram.host._platform.terminal import split_command

    wanted = (os.environ.get("VISUAL") or os.environ.get("EDITOR") or "").strip()
    if not wanted:
        return ["notepad.exe" if sys.platform == "win32" else "vi"]
    # A program whose path has blanks may be named without quotes.
    return [wanted] if shutil.which(wanted) else split_command(wanted)


def _run_editor(draft) -> str | None:
    """Edit ``draft`` in the user's editor; the reason when the editor does not start."""
    import subprocess

    from openprogram.host._platform.terminal import executable_cmd

    try:
        editor = _editor_command()
        subprocess.call(executable_cmd([*editor, str(draft)]))
    except (OSError, ValueError) as exc:
        return tr(f"{exc}. Set EDITOR to the command of your editor, for example: code --wait",
                  f"{exc}。请把 EDITOR 设为你的编辑器命令，例如：code --wait")
    return None


def _editing_ended() -> bool:
    """Wait until the person has finished with a draft that is unchanged when the editor returns.

    ``code`` without --wait hands the file to a window and returns, after any
    length of time, while the person still edits. False when nobody can answer.
    """
    from openprogram.interfaces.cli.terminal import is_tty

    if not is_tty(sys.stdin):
        return False
    try:
        input(tr("The file is unchanged. If it is still open in your editor, save it there. Then press Enter: ",
                 "文件没有改动。如果它仍在编辑器中打开，请先在那里保存，然后按回车："))
    except EOFError:
        return False
    return True


def _memory_edit(root, path: str) -> int:
    """Open one memory file in $EDITOR and land the result transactionally.

    The editor is pointed at a scratch copy, never at the committed file.
    A hand edit can drop a block ID or strand a footnote, and the check for
    that runs against the tree as it was *before* the edit — so it has to be
    read before anything is written. Editing the real file in place would
    make the file its own baseline, which is how a deleted block ID used to
    pass validation.

    A rejected edit therefore changes nothing on disk, and the scratch copy
    is left behind so the work that was rejected is not lost with it. So is an
    unchanged copy when nobody can say that the editor is done with it.
    """
    import shutil
    import tempfile
    from pathlib import Path

    from openprogram.state.memory.management.transaction import (
        TransactionError, staged_edit, validate_writable_path,
    )
    from openprogram.state.memory.workspace_layout import resolve_within

    name = path if path.endswith(".md") else path + ".md"
    target = resolve_within(root, name)
    if target is None:
        print(tr(f"{path!r} is outside the memory workspace.", f"{path!r} 不在记忆空间内。"))
        return 1
    relative = target.relative_to(Path(root).resolve()).as_posix()
    try:
        validate_writable_path(relative)
    except TransactionError as exc:
        print(tr(f"Cannot edit {relative}: {exc.message}", f"不能编辑 {relative}：{said(exc)}"))
        return 1
    if not target.is_file():
        print(tr(f"No memory file at {relative!r}.", f"没有记忆文件 {relative!r}。"))
        return 1

    before = target.read_text(encoding="utf-8")
    scratch = Path(tempfile.mkdtemp(prefix="openprogram-memory-edit-"))
    draft = scratch / target.name
    draft.write_text(before, encoding="utf-8")
    failure = _run_editor(draft)
    if failure is not None:
        shutil.rmtree(scratch, ignore_errors=True)
        print(tr(f"The editor could not be started: {failure}", f"无法启动编辑器：{failure}"))
        return 1
    kept = tr(f"{relative} is unchanged; your edit is kept at {draft}", f"{relative} 没有改动；你的修改保留在 {draft}")
    ended = True
    try:
        edited = draft.read_text(encoding="utf-8-sig")
        if edited == before:
            ended = _editing_ended()
            edited = draft.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:
        print(tr("Rejected: the edited file is not UTF-8 text.", "未接受：编辑后的文件不是 UTF-8 文本。") + f"\n{kept}")
        return 1
    if edited == before:
        print(tr(f"{relative} unchanged.", f"{relative} 没有改动。"))
        if ended:
            shutil.rmtree(scratch, ignore_errors=True)
        else:
            print(tr(f"The draft is kept at {draft}, in case your editor still has it open. "
                     "What you save there is not read again; set EDITOR to a command that waits, for example: code --wait",
                     f"草稿保留在 {draft}，以防编辑器仍打开着它。"
                     "之后在那里保存的内容不会再读取；请把 EDITOR 设为会等待的命令，例如：code --wait"))
        return 0

    ok, message = staged_edit(
        root,
        lambda stage: (stage / relative).write_text(edited, encoding="utf-8"),
        commit_message=f"memory: edit {relative}",
    )
    if not ok:
        print(tr(f"Rejected: {message}", f"未接受：{said(message)}"))
        print(kept)
        return 1
    shutil.rmtree(scratch, ignore_errors=True)
    print(tr(f"{relative} validated and derived views rebuilt", f"{relative} 已通过验证，派生视图已重建"))
    if message:
        print(tr(f"Warning: {message}", f"警告：{said(message)}"))
    return 0


def _needs_first_run_setup() -> bool:
    """True when no LLM provider is configured yet.

    Lets a bare ``openprogram`` first run open the setup wizard automatically
    instead of dropping the user into an unconfigured chat — the same
    "configured?" test the doctor uses (an auth pool with ≥1 credential).
    """
    try:
        from openprogram.models.auth.store import get_store
        store = get_store()
        return not any(p.credentials for p in store.list_pools())
    except Exception:
        return False  # never block startup on a detection hiccup


def _restore_tui_tty() -> bool:
    """Point stdout/stderr back at the real terminal; True if it was redirected.

    The pre-Ink redirect (:func:`_maybe_redirect_for_tui`) sends stdio to a log
    file so Ink starts on a clean terminal. But the bare-``openprogram``
    path runs INTERACTIVE steps before Ink — the first-run setup wizard and
    the TUI-vs-web menu. With stdio still pointed at the log those prompts
    were invisible on POSIX (the terminal just sat there), and ``isatty()``
    being False skipped the surface menu entirely — macOS went straight to
    the TUI while Windows (no redirect) asked. Restore the tty for the
    interactive stretch; call :func:`_re_redirect_tui_log` before launching
    Ink.
    """
    if _TUI_TTY_OUT is None or _TUI_TTY_ERR is None:
        return False
    try:
        os.dup2(_TUI_TTY_OUT, 1)
        os.dup2(_TUI_TTY_ERR, 2)
        return True
    except Exception:
        return False


def _re_redirect_tui_log() -> None:
    """Re-point stdout/stderr at the profile's startup log before Ink."""
    try:
        log_path = _tui_startup_log_path()
        log_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(log_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND)
        os.dup2(fd, 1)
        os.dup2(fd, 2)
        os.close(fd)
    except Exception:
        # Ink then draws over a terminal that still shows startup output;
        # cosmetic, never a reason to abort launch.
        _log.debug("TUI startup log redirect failed", exc_info=True)


def _choose_surface() -> str:
    """Ask whether to open the terminal UI or the web UI; returns 'tui' or 'web'.

    Only for a bare ``openprogram`` (no surface given). ``openprogram tui`` /
    ``openprogram web`` skip this and launch directly. Non-interactive → 'tui'.
    Caller must have restored the real tty first (:func:`_restore_tui_tty`).
    """
    from openprogram.interfaces.cli.terminal import is_tty

    if not (is_tty(sys.stdin) and is_tty(sys.stdout)):
        return "tui"
    try:
        import questionary
        ans = questionary.select(
            tr("Start OpenProgram in:", "用哪种界面启动 OpenProgram："),
            choices=[
                questionary.Choice(tr("Terminal UI — chat right here", "终端界面：直接在这里对话"), value="tui"),
                questionary.Choice(tr("Web UI — browser at http://localhost:18100", "网页界面：浏览器打开 http://localhost:18100"), value="web"),
            ],
        ).ask()
        return ans if ans in ("tui", "web") else "tui"
    except Exception:
        try:
            print(tr("Start OpenProgram in:\n  1) Terminal UI (default)\n  2) Web UI (browser)",
                     "用哪种界面启动 OpenProgram：\n  1) 终端界面（默认）\n  2) 网页界面（浏览器）"))
            return "web" if input(tr("Choice [1]: ", "选择 [1]：")).strip() == "2" else "tui"
        except (EOFError, KeyboardInterrupt):
            return "tui"


def _parse_arguments():
    """Build the parser and parse ``sys.argv`` into ``(parser, args)``."""
    # ``openprogram help`` → ``openprogram --help`` (bare ``help`` isn't a
    # subcommand; users type it anyway). Only when it's the first token, so
    # ``openprogram config help`` etc. still reach their own sub-parser.
    if len(sys.argv) > 1 and sys.argv[1] == "help":
        sys.argv[1] = "--help"

    parser = (
        build_parser(sys.argv[1:])
        if build_parser is _DEFAULT_BUILD_PARSER
        else build_parser()
    )

    args = parser.parse_args()
    printing = _runs_print(args)
    if getattr(args, "json_schema", None) and not printing:
        parser.error("--json-schema requires --print")
    for flag, dest in (("--model", "print_model"), ("--effort", "print_effort"),
                       ("--usage-file", "usage_file"),
                       ("--transcript-file", "transcript_file"),
                       ("--standalone", "standalone"), ("--output-format", "output_format"),
                       ("--input-format", "input_format"),
                       ("--include-partial-messages", "include_partial_messages"),
                       ("--permission-mode", "print_permission_mode"),
                       ("--continue", "print_continue"), ("--session-id", "print_session_id"),
                       ("--at", "print_at"), ("--no-project-binding", "no_project_binding"),
                       ("--no-web", "no_web")):
        if getattr(args, dest, None) and not printing:
            parser.error(f"{flag} requires --print")
    for flag, dest in (("--max-turns", "max_turns"),
                       ("--max-budget-usd", "max_budget_usd"),
                       ("--fallback-model", "fallback_models"),
                       ("--allowed-tools", "allowed_tools"),
                       ("--disallowed-tools", "disallowed_tools"),
                       ("--append-system-prompt", "append_system_prompt")):
        if getattr(args, dest, None) is not None and not printing:
            parser.error(f"{flag} requires --print")
    if (getattr(args, "input_format", None) == "stream-json"
            and getattr(args, "output_format", None) not in (None, "stream-json")):
        parser.error("--input-format stream-json requires --output-format stream-json (or omit --output-format)")
    effective_output = (
        getattr(args, "output_format", None)
        or ("stream-json" if getattr(args, "input_format", None) == "stream-json" else None)
    )
    if (getattr(args, "include_partial_messages", False)
            and effective_output != "stream-json"):
        parser.error("--include-partial-messages requires --output-format stream-json")
    if getattr(args, "print_continue", False) and getattr(args, "resume", None):
        parser.error("--continue and --resume cannot be used together")
    if getattr(args, "print_session_id", None) and (
            getattr(args, "resume", None) or getattr(args, "print_continue", False)):
        parser.error("--session-id starts a new conversation: not with --resume or --continue")
    if getattr(args, "print_at", None) and not (
            getattr(args, "resume", None) or getattr(args, "print_continue", False)):
        parser.error("--at requires --resume or --continue")
    if args.private:
        if args.resume or getattr(args, "print_continue", False):
            parser.error("--private starts a new conversation: not with --resume or --continue")
        if not printing and args.command not in (None, "tui", "chat"):
            parser.error("--private is for the terminal chat and --print")
    if getattr(args, "print_model", None):
        from openprogram.interfaces.cli.print_mode.print_turn import parse_model
        try:
            provider, model_id = parse_model(args.print_model)
        except ValueError as exc:
            parser.error(said(exc))
        args.print_model = f"{provider}/{model_id}"
    if any(getattr(args, dest, None) is not None for dest in (
            "max_turns", "max_budget_usd", "fallback_models",
            "allowed_tools", "disallowed_tools", "append_system_prompt")):
        from openprogram.interfaces.cli.print_mode.print_turn import (
            parse_fallback_models,
            parse_tool_list,
            validate_append_system_prompt,
            validate_max_budget_usd,
            validate_max_turns,
        )
        try:
            if getattr(args, "max_turns", None) is not None:
                args.max_turns = validate_max_turns(args.max_turns)
            if getattr(args, "max_budget_usd", None) is not None:
                args.max_budget_usd = validate_max_budget_usd(args.max_budget_usd)
            if getattr(args, "fallback_models", None) is not None:
                args.fallback_models = parse_fallback_models(args.fallback_models)
            if getattr(args, "allowed_tools", None) is not None:
                args.allowed_tools = parse_tool_list(args.allowed_tools, flag="--allowed-tools")
            if getattr(args, "disallowed_tools", None) is not None:
                args.disallowed_tools = parse_tool_list(args.disallowed_tools, flag="--disallowed-tools")
            if getattr(args, "append_system_prompt", None) is not None:
                args.append_system_prompt = validate_append_system_prompt(args.append_system_prompt)
        except ValueError as exc:
            parser.error(said(exc))
    return parser, args


#: Commands whose ``session_id``, ``--session`` and, for ``subagent``, targets
#: name stored conversations. ``sessions`` looks its own up, titles included.
_TAKES_A_SESSION = {"approvals", "compare", "goals", "jobs", "permissions", "research", "subagent", "trace", "transcript", "worktrees"}


def _expand_short_ids(args) -> None:
    """Put the full id where an argument has a short one, as lists print it."""
    names = ["resume"]
    if args.command in _TAKES_A_SESSION or getattr(args, "mesh_verb", None) == "handoff":
        names += ["session_id", "session", *(("target", "branch") if args.command == "subagent" else ())]
    for name in names:
        typed = getattr(args, name, None)
        if not typed:
            continue
        from openprogram.interfaces.cli.commands.conversations.targets import full_id

        setattr(args, name, [full_id(each) for each in typed] if isinstance(typed, list) else full_id(typed))


def _prepare_environment(args) -> None:
    """Activate ``--profile`` and, for the CLI process, the TUI stdio redirect."""
    # --profile must land in the env BEFORE any later code reads a path
    # (setup config, session dir, logs dir, ...). get_active_profile
    # checks the env each call so setting it here is enough.
    if args.profile:
        from openprogram.state.paths import set_active_profile
        set_active_profile(args.profile)
    if args.screen_reader:
        from openprogram.interfaces.cli.terminal import set_screen_reader
        set_screen_reader(True)
    _expand_short_ids(args)

    # Never redirect before argparse has accepted the complete invocation.
    # Otherwise errors such as ``--bogus`` or a missing ``--profile`` value
    # disappear into ink-startup.log and the terminal appears to do nothing.
    # Module imports may be slightly noisier as a result, but CLI diagnostics
    # must remain visible on the terminal that launched the process.
    if _is_cli_process():
        _maybe_redirect_for_tui()


def _dispatch_maintenance_command(args) -> None:
    """Run rescue, dev, self-update, logs, completion, doctor, diagnostics, performance, features, trash, backup, import and terminal-setup."""
    if args.command == "terminal-setup":
        from openprogram.interfaces.cli.commands.maintenance.terminal_setup import cmd_terminal_setup
        sys.exit(cmd_terminal_setup(args))
    if args.command == "rescue":
        from openprogram.interfaces.cli.commands.maintenance.rescue import _cmd_rescue
        sys.exit(_cmd_rescue())

    if args.command == "dev":
        from openprogram.interfaces.cli.commands.updates.dev import _cmd_dev
        sys.exit(_cmd_dev(args))
    if args.command == "versions":
        from openprogram.interfaces.cli.commands.updates.versions import _cmd_versions
        sys.exit(_cmd_versions(args))
    if args.command == "self-update":
        from openprogram.interfaces.cli.commands.updates.self_update import _cmd_self_update
        sys.exit(_cmd_self_update(args))

    if args.command == "logs":
        from openprogram.interfaces.cli.commands.maintenance.logs import (
            _cmd_logs_list, _cmd_logs_path, _cmd_logs_tail,
        )
        verb = getattr(args, "logs_verb", None)
        if verb == "list" or verb is None:
            sys.exit(_cmd_logs_list())
        if verb == "path":
            sys.exit(_cmd_logs_path(args.name))
        if verb == "tail":
            sys.exit(_cmd_logs_tail(args.name, args.lines, args.follow))
        _need_subcommand(args._cmd_parser)

    if args.command == "completion":
        from openprogram.interfaces.cli.commands.completion import _cmd_completion
        sys.exit(_cmd_completion(args.shell))

    if args.command == "doctor":
        as_json = getattr(args, "json", False)
        if getattr(args, "topic", None) == "credentials":
            from openprogram.interfaces.cli.commands.maintenance.doctor import _cmd_doctor_credentials
            sys.exit(_cmd_doctor_credentials(as_json=as_json))
        from openprogram.interfaces.cli.commands.maintenance.doctor import _cmd_doctor
        sys.exit(_cmd_doctor(as_json))

    if args.command == "diagnostics":
        from openprogram.interfaces.cli.commands.maintenance.diagnostics import _cmd_diagnostics
        sys.exit(_cmd_diagnostics(getattr(args, "output", None)))

    if args.command == "performance":
        from openprogram.interfaces.cli.commands.maintenance.performance import _cmd_performance
        sys.exit(_cmd_performance(args))

    if args.command == "profiles":
        from openprogram.interfaces.cli.commands.maintenance.profiles import cmd_profiles
        sys.exit(cmd_profiles(args))

    if args.command == "features":
        from openprogram.interfaces.cli.commands.maintenance import features as features_command
        verb = getattr(args, "features_verb", None)
        if verb == "install":
            sys.exit(features_command.cmd_features_install(args.feature))
        if verb == "uninstall":
            sys.exit(features_command.cmd_features_uninstall(args.feature))
        if verb == "update":
            sys.exit(features_command.cmd_features_update())
        sys.exit(features_command.cmd_features_list(getattr(args, "json", False)))

    if args.command == "trash":
        from openprogram.interfaces.cli.commands.maintenance.trash import (
            _cmd_trash_clean,
            _cmd_trash_list,
            _cmd_trash_restore,
        )

        verb = getattr(args, "trash_verb", None)
        if verb == "list":
            sys.exit(_cmd_trash_list(args.machine))
        if verb == "restore":
            sys.exit(_cmd_trash_restore(args.entry_id, args.machine))
        if verb == "clean":
            sys.exit(_cmd_trash_clean())
        _need_subcommand(args._cmd_parser)

    if args.command == "storage":
        from openprogram.interfaces.cli.commands.maintenance.storage import cmd_storage
        sys.exit(cmd_storage(args))

    if args.command == "uninstall":
        from openprogram.interfaces.cli.commands.maintenance.uninstall import cmd_uninstall
        sys.exit(cmd_uninstall(args))

    if args.command == "import":
        from openprogram.interfaces.cli.commands.maintenance.app_import import cmd_import
        sys.exit(cmd_import(args))

    if args.command == "language":
        from openprogram.interfaces.cli.language import cmd_language
        sys.exit(cmd_language(args))

    if args.command == "gitlab":
        from openprogram.interfaces.cli.commands.maintenance.gitlab import cmd_gitlab
        sys.exit(cmd_gitlab(args))

    if args.command == "redaction":
        from openprogram.interfaces.cli.commands.maintenance.redaction import cmd_redaction
        sys.exit(cmd_redaction(args))

    if args.command == "backup":
        from openprogram.interfaces.cli.commands.maintenance.backup import (
            _cmd_backup_create, _cmd_backup_list, _cmd_backup_prune,
            _cmd_backup_restore,
        )

        verb = getattr(args, "backup_verb", None)
        if verb == "create":
            sys.exit(_cmd_backup_create(
                include_credentials=getattr(args, "include_credentials", False)))
        if verb == "list":
            sys.exit(_cmd_backup_list())
        if verb == "restore":
            sys.exit(_cmd_backup_restore(
                args.name,
                dry_run=getattr(args, "dry_run", False),
                yes=getattr(args, "yes", False),
            ))
        if verb == "prune":
            sys.exit(_cmd_backup_prune(args.keep))
        _need_subcommand(args._cmd_parser)


def _runs_print(args) -> bool:
    """Whether the invocation is a ``--print`` run. ``-p ""`` is one, with
    an empty prompt (a usage error, exit 2), not the interactive chat: only
    an absent ``-p`` leaves ``print_prompt`` ``None``."""
    return getattr(args, "print_prompt", None) is not None


def _run_print_prompt(args, parser, tui_enabled) -> None:
    """Run one ``--print`` turn, with an optional ``--json-schema`` response format.

    The prompt is the argument, standard input, or both
    (``print_input.resolve_prompt``); a usage error exits 2."""
    from openprogram.interfaces.cli.print_mode.print_input import PromptInputError, resolve_prompt

    response_format = None
    schema_path = getattr(args, "json_schema", None)
    if getattr(args, "input_format", None) == "stream-json":
        if schema_path == "-":
            parser.error("--json-schema - cannot be used with --input-format stream-json")
        if args.print_prompt == "-":
            args.print_prompt = None
    else:
        try:
            args.print_prompt = resolve_prompt(args.print_prompt,
                                               schema_from_stdin=schema_path == "-")
        except PromptInputError as exc:
            parser.error(said(exc))
    if not args.resume and not getattr(args, "no_project_binding", False):
        from openprogram.interfaces.cli.commands.conversations.project_folder import notice

        if left_out := notice(os.getcwd()):
            print(left_out, file=sys.stderr)
    if schema_path:
        from openprogram.models.providers.structured_output import (
            StructuredOutputError,
            StructuredOutputSchemaError,
            StructuredOutputUnsupportedError,
            normalize_response_format,
        )
        try:
            from openprogram.interfaces.cli.terminal import decoded, read_all

            if schema_path == "-":
                raw_schema = read_all(sys.stdin)
            else:
                from pathlib import Path
                try:
                    raw_schema = decoded(Path(schema_path).read_bytes())
                except OSError as exc:
                    raise StructuredOutputSchemaError(
                        "JSON schema file could not be read",
                        code="invalid_schema",
                    ) from exc
            try:
                parsed_schema = json.loads(raw_schema)
            except (
                TypeError,
                ValueError,
                RecursionError,
                json.JSONDecodeError,
            ) as exc:
                raise StructuredOutputSchemaError(
                    "JSON schema file is not valid JSON", code="invalid_schema"
                ) from exc
            response_format = normalize_response_format(parsed_schema)
            _cmd("_cmd_cli_chat")(
                oneshot=args.print_prompt,
                resume=args.resume,
                tui=tui_enabled,
                response_format=response_format,
                no_alt_screen=args.no_alt_screen,
                screen_reader=args.screen_reader,
                **_print_options(args),
            )
        except StructuredOutputError as exc:
            if isinstance(exc, StructuredOutputSchemaError):
                print(tr(f"{exc.code}: Structured output request is invalid", f"{exc.code}：结构化输出的请求无效"), file=sys.stderr)
                raise SystemExit(2) from None
            if isinstance(exc, StructuredOutputUnsupportedError):
                print(tr(f"{exc.code}: Structured output is unsupported", f"{exc.code}：不支持结构化输出"), file=sys.stderr)
                raise SystemExit(3) from None
            print(tr(f"{exc.code}: Structured output generation failed", f"{exc.code}：没有生成结构化输出"), file=sys.stderr)
            raise SystemExit(4) from None
    else:
        _cmd("_cmd_cli_chat")(
            oneshot=args.print_prompt,
            resume=args.resume,
            tui=tui_enabled,
            no_alt_screen=args.no_alt_screen,
            screen_reader=args.screen_reader,
            **_print_options(args),
        )


def _print_options(args) -> dict:
    """The options of a ``--print`` call that were given (``--model``,
    ``--effort``, the files, the transport, output and session options)."""
    options = {}
    if getattr(args, "print_model", None):
        options["model"] = args.print_model
    if getattr(args, "print_effort", None):
        options["effort"] = args.print_effort
    if getattr(args, "usage_file", None):
        options["usage_file"] = args.usage_file
    if getattr(args, "transcript_file", None):
        options["transcript_file"] = args.transcript_file
    for dest, name in (("standalone", "standalone"), ("output_format", "output_format"),
                       ("input_format", "input_format"),
                       ("include_partial_messages", "include_partial_messages"),
                       ("print_permission_mode", "permission_mode"),
                       ("print_continue", "continue_last"), ("print_session_id", "new_session_id"),
                       ("print_at", "at"), ("no_project_binding", "no_project_binding"),
                       ("no_web", "no_web"), ("private", "private")):
        if getattr(args, dest, None):
            options[name] = getattr(args, dest)
    for dest, name in (("max_turns", "max_turns"),
                       ("max_budget_usd", "max_budget_usd"),
                       ("fallback_models", "fallback_models"),
                       ("allowed_tools", "allowed_tools"),
                       ("disallowed_tools", "disallowed_tools"),
                       ("append_system_prompt", "append_system_prompt")):
        if getattr(args, dest, None) is not None:
            options[name] = getattr(args, dest)
    return options


def _run_interactive_chat(args, tui_enabled) -> None:
    """Run first-run setup and the surface choice, then open the interactive chat."""
    # Interactive pre-Ink stretch (first-run wizard + surface menu) needs
    # the REAL terminal — the post-argparse redirect already pointed stdio
    # at the ink-startup log, which otherwise hides prompts on POSIX.
    restored = _restore_tui_tty()
    # First-run onboarding: a brand-new user just types `openprogram`, not
    # `openprogram setup`. If nothing is configured yet, run the setup
    # wizard automatically, then open the chat — no separate command needed.
    if not args.resume and _needs_first_run_setup():
        try:
            from openprogram.interfaces.cli.setup_sections import wizard as _sw
            _sw.run_full_setup()
        except KeyboardInterrupt:
            print(tr("\nSetup cancelled. Run `openprogram setup` any time.", "\n设置已取消。随时可以运行 `openprogram setup`。"))
            return
    # Bare `openprogram` (no surface given) → let the user pick terminal vs web.
    # The explicit `openprogram tui` / `openprogram chat` (here) and
    # `openprogram web` (its own subcommand) skip the prompt and launch directly.
    if args.command is None and not args.resume and not args.private and _choose_surface() == "web":
        _cmd("_cmd_web")(None, None)
        return
    # Ink takes the terminal next — put stray module noise back in the log.
    if restored:
        _re_redirect_tui_log()
    _cmd("_cmd_cli_chat")(
        oneshot=None,
        resume=args.resume,
        tui=tui_enabled,
        no_alt_screen=args.no_alt_screen,
        screen_reader=args.screen_reader,
        **({"private": True} if args.private else {}),
    )


def _dispatch_catalog_command(args) -> None:
    """Run the programs, skills, permissions, routines, knowledge, references and plugins commands."""
    if args.command == "programs":
        verb = getattr(args, "programs_verb", None)
        if verb == "list":
            sys.exit(_cmd("_cmd_list")(as_json=args.json))
        elif verb == "run":
            if args.operation:
                _cmd("_cmd_run_operation")(args.name, args.operation, args.input,
                                           project=args.project, request_key=args.request_key)
            else:
                _cmd("_cmd_run")(args.name, args.arg, args.provider, args.model)
        elif verb in ("status", "cancel"):
            _cmd("_cmd_run_status")(args.run_id, cancel=verb == "cancel")
        elif verb == "check":
            sys.exit(_cmd("_cmd_check")(args.directory, message=args.message, as_json=args.json))
        elif verb == "install":
            _cmd("_cmd_install")(args.source, upgrade=args.upgrade, replace=args.replace, trust=args.trust)
        elif verb == "uninstall":
            _cmd("_cmd_uninstall")(args.name)
        elif verb in ("enable", "disable"):
            _cmd("_cmd_enable")(args.id, verb == "enable")
        elif verb == "export":
            sys.exit(_cmd("_cmd_export")(args.name, args.output, format=args.format, python=args.python,
                                         as_json=args.json))
        else:
            _need_subcommand(args._cmd_parser)
        return

    if args.command == "skills":
        verb = getattr(args, "skills_verb", None)
        if verb == "list":
            sys.exit(_cmd("_cmd_skills_list")(args.dir, args.json))
        elif verb == "doctor":
            sys.exit(_cmd("_cmd_skills_doctor")(args.dir))
        elif verb == "install":
            sys.exit(_cmd("_cmd_skills_install")(args.spec, source=args.source))
        elif verb == "search":
            sys.exit(_cmd("_cmd_skills_search")(args.query, source=args.source, limit=args.limit))
        elif verb == "update":
            sys.exit(_cmd("_cmd_skills_update")(args.all, args.name))
        elif verb == "remove":
            sys.exit(_cmd("_cmd_skills_remove")(args.name))
        elif verb == "trust":
            sys.exit(_cmd("_cmd_skills_trust")(args.name))
        else:
            _need_subcommand(args._cmd_parser)
        return

    if args.command == "permissions":
        from openprogram.interfaces.cli.commands.conversations.permissions import run
        sys.exit(run(args))

    if args.command == "routines":
        from openprogram.interfaces.cli.commands.capabilities.routines import run as run_routines
        sys.exit(run_routines(args))

    if args.command == "knowledge":
        from openprogram.interfaces.cli.commands.capabilities.knowledge import run as run_knowledge
        sys.exit(run_knowledge(args))

    if args.command == "chat-link":
        from openprogram.interfaces.cli.commands.conversations.chat_link import run as run_chat_link
        sys.exit(run_chat_link(args))

    if args.command == "references":
        from openprogram.interfaces.cli.commands.capabilities.references import run as run_references
        sys.exit(run_references(args))

    if args.command == "plugins":
        from openprogram.interfaces.cli.commands.capabilities.plugins import (
            _cmd_plugins_list, _cmd_plugins_search, _cmd_plugins_install,
            _cmd_plugins_uninstall, _cmd_plugins_update,
            _cmd_plugins_enable, _cmd_plugins_disable,
            _cmd_plugins_reload, _cmd_plugins_inspect,
        )
        verb = getattr(args, "plugins_verb", None)
        if verb == "list":
            sys.exit(_cmd_plugins_list(args.json))
        elif verb == "search":
            sys.exit(_cmd_plugins_search(args.query))
        elif verb == "install":
            sys.exit(_cmd_plugins_install(args.source, args.spec, ref=args.ref))
        elif verb == "uninstall":
            sys.exit(_cmd_plugins_uninstall(args.name))
        elif verb == "update":
            sys.exit(_cmd_plugins_update(args.all, args.name))
        elif verb == "enable":
            sys.exit(_cmd_plugins_enable(args.name))
        elif verb == "disable":
            sys.exit(_cmd_plugins_disable(args.name))
        elif verb == "reload":
            sys.exit(_cmd_plugins_reload(args.name))
        elif verb == "inspect":
            sys.exit(_cmd_plugins_inspect(args.json))
        else:
            _need_subcommand(args._cmd_parser)
        return


def _dispatch_sessions_command(args) -> None:
    """Run the sessions command and its verbs."""
    if args.command == "sessions":
        from openprogram.interfaces.cli.commands.conversations.targets import resolve_arguments

        verb = getattr(args, "sessions_verb", None)
        refused = resolve_arguments(args)
        if refused is not None:
            sys.exit(refused)
        if verb == "list":
            as_json = bool(getattr(args, "json", False))
            if getattr(args, "follow_up", False):
                _cmd("_cmd_sessions")(as_json=as_json)
            else:
                scope = ("archived" if getattr(args, "archived", False)
                         else "all" if getattr(args, "all_scope", False) else "active")
                sys.exit(_cmd("_cmd_chat_sessions")(
                    scope,
                    harness=getattr(args, "harness", None),
                    status=getattr(args, "status", None),
                    query=getattr(args, "query", None),
                    as_json=as_json,
                    show=getattr(args, "show", "all"),
                    limit=getattr(args, "limit", None),
                ))
        elif verb == "overview":
            from openprogram.interfaces.cli.commands.conversations.overview import _cmd_sessions_overview
            sys.exit(_cmd_sessions_overview(
                group=args.group, show=args.show, limit=args.limit, watch=args.watch, as_json=args.json,
            ))
        elif verb == "show":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_show
            sys.exit(_cmd_session_show(args.session_id, as_json=bool(getattr(args, "json", False))))
        elif verb == "new":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_new
            sys.exit(_cmd_session_new(
                title=getattr(args, "title", ""),
                agent=getattr(args, "agent", "main"),
                project_id=getattr(args, "project_id", None),
                cwd=getattr(args, "cwd", None),
                harness=getattr(args, "harness", None),
                model=getattr(args, "model", None),
                permission_mode=getattr(args, "permission_mode", None),
                as_json=bool(getattr(args, "json", False)),
            ))
        elif verb == "send":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_send
            sys.exit(_cmd_session_send(args, args._cmd_parser))
        elif verb == "read":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_read
            sys.exit(_cmd_session_read(args))
        elif verb == "watch":
            from openprogram.interfaces.cli.commands.conversations.watch import _cmd_session_watch
            sys.exit(_cmd_session_watch(args))
        elif verb == "stop":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_stop
            sys.exit(_cmd_session_stop(args))
        elif verb == "update":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_update
            sys.exit(_cmd_session_update(args))
        elif verb == "merge":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_merge
            sys.exit(_cmd_session_merge(args))
        elif verb == "rename":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_rename
            sys.exit(_cmd_session_rename(args.session_id, args.title, as_json=bool(getattr(args, "json", False))))
        elif verb == "delete":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_delete
            sys.exit(_cmd_session_delete(
                args.session_id,
                force=bool(getattr(args, "force", False)),
                yes=bool(getattr(args, "yes", False)),
                as_json=bool(getattr(args, "json", False)),
            ))
        elif verb == "search":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_search
            sys.exit(_cmd_session_search(
                args.query,
                session_id=getattr(args, "session_id", None),
                agent_id=getattr(args, "agent_id", None),
                limit=getattr(args, "limit", 20),
                archived=bool(getattr(args, "archived", False)),
                as_json=bool(getattr(args, "json", False)),
            ))
        elif verb == "move":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_move
            sys.exit(_cmd_session_move(
                args.session_id,
                args.project_id,
                as_json=bool(getattr(args, "json", False)),
            ))
        elif verb == "settings":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_settings
            sys.exit(_cmd_session_settings(args))
        elif verb == "branches":
            from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_branches
            sys.exit(_cmd_session_branches(args, args._cmd_parser))
        elif verb == "archive":
            _cmd("_cmd_session_archive")(args.session_id, True)
        elif verb == "unarchive":
            _cmd("_cmd_session_archive")(args.session_id, False)
        elif verb == "resume":
            _cmd("_cmd_resume")(args.session_id, args.answer)
        elif verb == "attach":
            from openprogram.runtime.agent_registry import session_aliases as _a
            from openprogram.interfaces.server import persistence as _persist
            owner = _persist.resolve_agent_for_conv(args.session_id)
            if owner is None:
                print(tr(f"[error] no session {args.session_id!r} found under any agent.",
                         f"[错误] 所有 Agent 下都没有对话 {args.session_id!r}。"))
                sys.exit(1)
            # Also auto-start the persistent worker since the user has
            # now explicitly asked for external routing.
            from openprogram.operations.worker import current_worker_pid, spawn_detached
            _row, replaced = _a.attach(
                channel=args.channel, account_id=args.account,
                peer_kind=args.peer_kind, peer_id=args.peer,
                agent_id=owner, session_id=args.session_id,
            )
            peer = f"{args.channel}:{args.account}:{args.peer_kind}:{args.peer}"
            print(tr(f"Attached {peer} → agent={owner}, session={args.session_id}",
                     f"已绑定 {peer} → Agent {owner}，对话 {args.session_id}"))
            if replaced is not None:
                print(tr(f"  (replaced previous binding → session {replaced.get('session_id')})",
                         f"  （替换了原来的绑定 → 对话 {replaced.get('session_id')}）"))
            if current_worker_pid() is None:
                print(tr("Starting openprogram worker in the background...", "正在后台启动 openprogram worker..."))
                spawn_detached()
        elif verb == "detach":
            from openprogram.runtime.agent_registry import session_aliases as _a
            removed = _a.detach(
                channel=args.channel, account_id=args.account,
                peer_kind=args.peer_kind, peer_id=args.peer,
            )
            if removed:
                print(tr("Detached ", "已解除绑定 ") + f"{args.channel}:{args.account}:{args.peer_kind}:{args.peer}")
            else:
                print(tr("No matching alias.", "没有匹配的绑定。"))
        elif verb == "export":
            _cmd("_cmd_sessions_export")(args.session_id, args.export_format,
                                         args.output)
        elif verb == "import":
            _cmd("_cmd_sessions_import")(args.paths, args.import_from, args.since,
                                         args.list_only, args.dry_run)
        elif verb == "aliases":
            from openprogram.runtime.agent_registry import session_aliases as _a
            rows = _a.list_all()
            if not rows:
                print(tr("No session aliases. "
                         "Inbound channel messages fall back to "
                         "binding → session_scope routing.",
                         "没有对话绑定。渠道收到的消息按 binding → session_scope 路由。"))
                return
            print(_columns((tr("channel", "渠道"), 10), (tr("account", "账号"), 12), (tr("peer", "对端"), 28), ("agent", 12),
                          (tr("session", "对话"), 0)))
            for r in rows:
                peer = r["peer"]
                peer_str = f"{peer['kind']}:{peer['id']}"
                print(f"{r['channel']:10} {r['account_id']:12} "
                      f"{peer_str[:27]:28} {r['agent_id']:12} "
                      f"{r['session_id']}")
        else:
            _need_subcommand(args._cmd_parser)
        return


def _dispatch_execution_command(args) -> None:
    """Run the execution and jobs commands."""
    if args.command == "execution":
        from openprogram.interfaces.cli.commands.conversations.execution import (
            _cmd_execution_cache_health,
            _cmd_execution_control,
            _cmd_execution_counterfactual,
            _cmd_execution_fork_live,
            _cmd_execution_invoices,
            _cmd_execution_signal,
            _cmd_execution_trajectory,
            _cmd_execution_wait,
            _cmd_execution_workspace_purge,
        )

        verb = getattr(args, "execution_verb", None)
        if verb in {"pause", "continue", "step", "steer", "cancel", "fork", "retry"}:
            payload = {}
            if verb == "steer":
                payload = {"message": args.message}
            elif verb == "retry" and args.checkpoint_id:
                payload = {"checkpoint_id": args.checkpoint_id}
            elif verb == "fork":
                payload = {
                    "manifest_id": args.manifest_id,
                    "checkpoint_id": args.checkpoint_id,
                    "proof_hash": args.proof_hash,
                }
            sys.exit(_cmd_execution_control(
                verb,
                args.execution_id,
                expected_version=args.expected_version,
                command_id=args.command_id,
                payload=payload,
            ))
        if verb in {"wait-answer", "wait-decline"}:
            sys.exit(_cmd_execution_wait(
                verb.replace("-", "_"), args.execution_id,
                expected_version=args.expected_version, command_id=args.command_id,
                wait_id=args.wait_id, generation=args.generation,
                value=args.wait_value,
            ))
        if verb == "wait-fill":
            from openprogram.interfaces.cli.commands.conversations.secure_form import fill

            sys.exit(fill(args.session_id, wait_id=args.wait_id))
        if verb == "trajectory":
            sys.exit(_cmd_execution_trajectory(
                args.execution_id,
                fmt=args.format,
                include_audit=args.include_audit,
            ))
        if verb == "counterfactual":
            sys.exit(_cmd_execution_counterfactual(
                args.execution_id,
                fork_at_step=args.fork_at_step,
                override_model=args.override_model,
                override_prompt=args.override_prompt,
                override_tool_results_json=args.override_tool_results,
            ))
        if verb == "signal":
            sys.exit(_cmd_execution_signal(
                args.execution_id,
                signal_key=args.signal_key,
                payload_json=args.payload,
            ))
        if verb == "fork-live":
            sys.exit(_cmd_execution_fork_live(
                args.execution_id,
                fork_at_step=args.fork_at_step,
                override_model=args.override_model,
                override_prompt=args.override_prompt,
                override_tool_results_json=args.override_tool_results,
            ))
        if verb == "cache-health":
            sys.exit(_cmd_execution_cache_health(workspace_id=args.workspace_id, since=args.since))
        if verb == "invoices":
            sys.exit(_cmd_execution_invoices(
                workspace_id=args.workspace_id,
                period_start=args.period_start,
                period_end=args.period_end,
            ))
        if verb == "workspace-purge":
            sys.exit(_cmd_execution_workspace_purge(
                args.workspace_id,
                delete_sessions=not args.no_delete_sessions,
                anonymize_audit=not args.no_anonymize_audit,
                dry_run=args.dry_run,
            ))
        _need_subcommand(args._cmd_parser)

    if args.command == "evals":
        from openprogram.interfaces.cli.commands.conversations.execution import (
            _cmd_evals_diff,
            _cmd_evals_list,
            _cmd_evals_matrix,
            _cmd_evals_run,
        )

        verb = getattr(args, "evals_verb", None)
        if verb == "list":
            sys.exit(_cmd_evals_list(limit=args.limit))
        if verb == "run":
            sys.exit(_cmd_evals_run(args.suite_id, version=args.version))
        if verb == "diff":
            sys.exit(_cmd_evals_diff(args.baseline_id, args.candidate_id))
        if verb == "matrix":
            sys.exit(_cmd_evals_matrix(
                args.suite_id,
                variants_json=args.variants,
                version=args.version,
            ))
        _need_subcommand(args._cmd_parser)

    if args.command == "jobs":
        from openprogram.interfaces.cli.commands.conversations.jobs import (
            _cmd_jobs_cancel,
            _cmd_jobs_get,
            _cmd_jobs_list,
            _cmd_jobs_logs,
        )

        verb = getattr(args, "jobs_verb", None)
        if verb == "list":
            sys.exit(_cmd_jobs_list(args.session_id, as_json=args.json))
        if verb == "get":
            sys.exit(_cmd_jobs_get(args.job_id, as_json=args.json))
        if verb == "cancel":
            sys.exit(_cmd_jobs_cancel(args.job_id, reason=getattr(args, "reason", None), as_json=args.json))
        if verb == "logs":
            sys.exit(_cmd_jobs_logs(args.job_id, after=getattr(args, "after", 0), as_json=args.json))
        _need_subcommand(args._cmd_parser)


def _columns(*columns: tuple[str, int]) -> str:
    """One line of a table, each text padded to its width in terminal cells."""
    from openprogram.interfaces.cli.terminal import cells

    return " ".join(name + " " * (width - cells(name)) for name, width in columns)


def _dispatch_settings_command(args) -> None:
    """Run the web, ports and config commands."""
    if args.command == "web":
        if getattr(args, "web_verb", None) == "auth-url":
            from openprogram.interfaces.cli.commands.background_processes.web import _cmd_web_auth_url

            sys.exit(_cmd_web_auth_url(args.base_url))
        if getattr(args, "web_verb", None) == "pair":
            from openprogram.interfaces.cli.commands.background_processes.web_devices import cmd_web_pair

            sys.exit(cmd_web_pair(args.base_url, args.label, mine=not args.only_this_computer))
        if getattr(args, "web_verb", None) == "devices":
            from openprogram.interfaces.cli.commands.background_processes.web_devices import cmd_web_devices

            sys.exit(cmd_web_devices(getattr(args, "devices_verb", None),
                                     getattr(args, "device_id", None),
                                     as_json=args.json))
        _cmd("_cmd_web")(getattr(args, "web_port", None),
                         False if args.no_browser else None)
        return

    if args.command == "ports":
        from openprogram.state.user.preferences import set_ui_ports

        def _valid(p):
            return p is None or 1 <= p <= 65535

        if not _valid(args.port):
            print(tr("Port must be in 1–65535.", "端口必须在 1–65535 之间。"))
            return
        if args.port is None:
            from openprogram.operations.worker.lifecycle import resolve_worker_port

            print(tr("web UI (API + WebSocket + frontend):  ", "网页界面（API、WebSocket 和前端）：  ") + str(resolve_worker_port()))
            print()
            print(tr("Change with:  openprogram ports --port <port>", "更改：  openprogram ports --port <端口>"))
            print(tr("Override one run via env:  OPENPROGRAM_WEB_PORT", "只对一次运行生效的环境变量：  OPENPROGRAM_WEB_PORT"))
            return
        prefs = set_ui_ports(web_port=args.port)
        print(tr("Saved. Takes effect on the next `openprogram web` / `openprogram worker` start.",
                 "已保存。下次启动 `openprogram web` 或 `openprogram worker` 时生效。"))
        print(tr("  web UI:  ", "  网页界面：  ") + str(prefs["web_port"]))
        return

    if args.command == "config":
        from openprogram.interfaces.cli.terminal import fit
        from openprogram.state.settings import get_settings
        verb = getattr(args, "config_verb", None)
        is_set = tr("(set)", "（已设置）")
        rows = get_settings()
        by_key = {r["key"]: r for r in rows}

        if verb in (None, "list"):
            group = None
            for r in rows:
                if r["group"] != group:
                    group = r["group"]
                    print("\n" + tr(group, r.get("group_zh") or group))
                val = fit(is_set, 10, right=True) if r.get("set") else f"{str(r.get('value')):>10}"
                tag = tr("  · next start", "  · 下次启动后生效") if r["apply"] == "next_start" else ""
                print(f"  {r['key']:24} {val}{tag}")
            print(tr("\nChange with:  openprogram config set <key> <value>", "\n更改：  openprogram config set <设置> <值>"))
            return

        if verb == "get":
            r = by_key.get(args.key)
            if r is None:
                print(tr(f"unknown setting: {args.key}  (see `openprogram config list`)", f"没有设置 {args.key}（见 `openprogram config list`）"))
                sys.exit(1)
            print(is_set if r.get("set") else r.get("value"))
            return

        if verb == "set":
            from openprogram.interfaces.cli.commands.maintenance.config import set_value
            sys.exit(set_value(args.key, args.value, by_key))


def _dispatch_memory_command(args) -> None:
    """Run the recordings and memory commands."""
    if args.command == "recordings":
        from openprogram.models.providers.recording.recording import dispatch_recordings

        sys.exit(dispatch_recordings(args))

    if args.command == "memory":
        from openprogram.state.memory import DISABLED_MESSAGE, is_enabled

        if not is_enabled():
            print(tr(DISABLED_MESSAGE, "记忆已停用（memory.backend=none）"))
            sys.exit(1)
        verb = getattr(args, "memory_verb", None)
        from openprogram.state.memory import store as _mstore
        from openprogram.state.memory.retrieval import inspect as _inspect
        if verb == "status":
            root = _mstore.ensure()
            import json as _json
            print(tr(f"memory root:     {root}", f"记忆目录：       {root}"))
            # The local terminal is the owner's own surface, so the path
            # belongs here — unlike the tool result a model can quote.
            print(_json.dumps(
                _inspect.status(root, include_path=True),
                indent=2, ensure_ascii=False,
            ))
            sys.exit(0)
        if verb == "recall":
            root = _mstore.ensure()
            q = " ".join(args.query)
            found = _inspect.search(root, q, top_k=8)
            results = found.get("results", [])
            if not results:
                print(tr(f"No memories matched {q!r}.", f"没有与 {q!r} 匹配的记忆。"))
                sys.exit(0)
            for hit in results:
                block = hit.get("event_id")
                head = hit.get("path", "?") + (f"#^{block}" if block else "")
                print(f"--- {head}")
                print(hit.get("content", "").strip())
                print()
            sys.exit(0)
        if verb == "show":
            root = _mstore.ensure()
            try:
                found = _inspect.read_file(root, args.path)
            except Exception as exc:  # noqa: BLE001
                print(tr(f"Cannot read {args.path!r}: {exc}", f"无法读取 {args.path!r}：{said(exc)}"))
                sys.exit(1)
            print(found.get("content", ""))
            sys.exit(0)
        if verb == "edit":
            sys.exit(_memory_edit(_mstore.ensure(), args.path))
        if verb == "sleep":
            import openprogram.runtime  # noqa: F401 - registers the memory writer agent
            from openprogram.state.memory.scheduler import reorganize_projects
            from openprogram.state.memory.writing import reorganize
            import json as _json
            model = getattr(args, "model", None)
            report = reorganize(model=model)
            projects = reorganize_projects(model=model)
            if projects:
                report = {**report, "projects": projects}
            print(_json.dumps(report, indent=2, ensure_ascii=False))
            sys.exit(0)
        if verb == "regroup":
            import json as _json
            from openprogram.state.memory.management import filing as _filing
            from openprogram.state.memory.writing import regroup as _regroup
            plan_file = getattr(args, "plan", None)
            dry_run = bool(getattr(args, "dry_run", False))
            if not plan_file and not dry_run:
                import openprogram.runtime  # noqa: F401 - registers the memory writer agent
            try:
                report = _regroup(
                    root=getattr(args, "root", None),
                    plan=_filing.load_plan(plan_file) if plan_file else None,
                    dry_run=dry_run,
                    model=getattr(args, "model", None),
                )
            except (OSError, ValueError) as exc:
                print(tr(f"Cannot regroup: {exc}", f"无法重新归类：{said(exc)}"))
                sys.exit(1)
            print(_json.dumps(report, indent=2, ensure_ascii=False))
            sys.exit(0)
        if verb == "export":
            import datetime as _dt
            import tarfile as _tar
            out = getattr(args, "out", None) or (
                f"./openprogram-memory-{_dt.date.today().isoformat()}.tar.gz"
            )
            with _tar.open(out, "w:gz") as t:
                t.add(str(_mstore.root()), arcname="memory")
            print(tr(f"exported to {out}", f"已导出到 {out}"))
            sys.exit(0)
        _need_subcommand(args._cmd_parser)


def _dispatch_worker_command(args) -> None:
    """Run the background-service aliases and the worker command."""
    # Top-level aliases for the background service — no "worker" noun.
    if args.command == "stop":
        from openprogram.operations import worker as _worker
        sys.exit(_worker.stop_worker())
    if args.command == "restart":
        from openprogram.operations import worker as _worker
        sys.exit(_worker.restart_worker())
    if args.command == "upgrade":
        from openprogram.interfaces.cli.commands.updates.upgrade import _cmd_upgrade
        sys.exit(_cmd_upgrade(args))
    if args.command == "status":
        from openprogram.interfaces.cli.commands.background_processes.status import cmd_status
        sys.exit(cmd_status())

    if args.command == "worker":
        verb = getattr(args, "worker_verb", None)
        from openprogram.operations import worker as _worker
        if verb == "run":
            sys.exit(_worker.run_foreground())
        if verb == "start":
            sys.exit(_worker.spawn_detached())
        if verb == "stop":
            sys.exit(_worker.stop_worker())
        if verb == "restart":
            sys.exit(_worker.restart_worker())
        if verb == "status":
            from openprogram.interfaces.cli.commands.background_processes.status import cmd_status
            sys.exit(cmd_status())
        if verb == "install":
            from openprogram.operations.worker import services as _services
            sys.exit(_services.install())
        if verb == "uninstall":
            from openprogram.operations.worker import services as _services
            sys.exit(_services.uninstall())
        _need_subcommand(args._cmd_parser)


def _dispatch_integration_command(args) -> None:
    """Run the machines, channels and mcp commands."""
    if args.command == "computers":
        from openprogram.interfaces.cli.commands.conversations.computers import dispatch as dispatch_computers
        sys.exit(dispatch_computers(args))

    if args.command == "machines":
        from openprogram.interfaces.cli.commands.conversations.machines import dispatch
        sys.exit(dispatch(args))

    if args.command == "channels":
        verb = getattr(args, "channels_verb", None)
        if verb == "list":
            from openprogram.interfaces.channels import list_status
            rows = list_status()
            if not rows:
                print(tr("No channel accounts configured. "
                         "Run `openprogram channels accounts add <channel>`.",
                         "还没有配置渠道账号。用 `openprogram channels accounts add <渠道>` 添加。"))
                return
            print(_columns((tr("channel", "渠道"), 10), (tr("account", "账号"), 14), (tr("enabled", "已启用"), 8),
                          (tr("configured", "已配置"), 12), (tr("impl", "已实现"), 6)))
            for r in rows:
                yes_no = ((tr(str(r[name]), "是" if r[name] else "否"), width)
                          for name, width in (("enabled", 8), ("configured", 12), ("implemented", 6)))
                print(_columns((r["platform"], 10), (r["account_id"], 14), *yes_no))
            return
        if verb == "setup":
            from openprogram.interfaces.cli.commands.background_processes import channels_setup as _ch_setup
            sys.exit(_ch_setup.run())
        if verb == "accounts":
            _cmd("_dispatch_accounts_verb")(args, args._cmd_parser)
            return
        if verb == "access":
            _cmd("_dispatch_access_verb")(args, args._cmd_parser)
            return
        if verb == "bindings":
            _cmd("_dispatch_bindings_verb")(args, args._cmd_parser)
            return
        _need_subcommand(args._cmd_parser)
        return

    if args.command == "mcp":
        verb = getattr(args, "mcp_verb", None)
        if verb == "token":
            token_verb = getattr(args, "mcp_token_verb", None)
            if token_verb == "create":
                sys.exit(_cmd("_cmd_mcp_token_create")())
            _need_subcommand(args._cmd_parser)
        if verb == "list":
            sys.exit(_cmd("_cmd_mcp_list")())
        if verb == "serve":
            sys.exit(_cmd("_cmd_mcp_serve")())
        if verb == "show":
            sys.exit(_cmd("_cmd_mcp_show")(args.name))
        if verb == "add":
            sys.exit(_cmd("_cmd_mcp_add")(args.name, args.server_command,
                                          env=args.env,
                                          timeout=args.timeout,
                                          enabled=not args.disabled,
                                          **{option: value for option in (
                                              "token", "no_auth", "sse", "client_id", "client_secret",
                                              "redirect_port", "scope") if (value := getattr(args, option))}))
        if verb == "services":
            sys.exit(_cmd("_cmd_mcp_services")())
        if verb == "connect":
            sys.exit(_cmd("_cmd_mcp_connect")(args.name, client_id=args.client_id, client_of=args.client_of))
        if verb == "finish":
            sys.exit(_cmd("_cmd_mcp_finish")(args.name))
        if verb == "signin":
            sys.exit(_cmd("_cmd_mcp_signin")(args.name))
        if verb == "cancel":
            sys.exit(_cmd("_cmd_mcp_cancel")(args.name))
        if verb == "set":
            sys.exit(_cmd("_cmd_mcp_set")(args.name, keep_running=args.keep_running,
                                          idle_minutes=args.idle_minutes, tool_timeout=args.tool_timeout,
                                          project=args.project, cwd=args.cwd))
        if verb == "rm":
            sys.exit(_cmd("_cmd_mcp_rm")(args.name))
        if verb == "restart":
            sys.exit(_cmd("_cmd_mcp_restart")(args.name))
        if verb == "enable":
            sys.exit(_cmd("_cmd_mcp_enable")(args.name))
        if verb == "disable":
            sys.exit(_cmd("_cmd_mcp_disable")(args.name))
        if verb == "edit":
            sys.exit(_cmd("_cmd_mcp_edit_removed")())
        if verb == "test":
            sys.exit(_cmd("_cmd_mcp_test")(args.name, args.server_command,
                                           env=args.env, timeout=args.timeout))
        _need_subcommand(args._cmd_parser)


def _dispatch_agent_command(args) -> None:
    """Run the acp, agents, subagent and scheduler-worker commands."""
    if args.command == "acp":
        from openprogram.interfaces.cli.commands.background_processes.acp import _cmd_acp
        sys.exit(_cmd_acp(getattr(args, "agent", "main"),
                          getattr(args, "permission", "ask")))

    if args.command == "agents":
        _cmd("_dispatch_agents_verb")(args, args._cmd_parser)
        return

    if args.command == "subagent":
        verb = getattr(args, "subagent_verb", None)
        if verb == "spawn":
            as_json = not getattr(args, "no_json", False)
            context = getattr(args, "context", "inherit") or "inherit"
            if getattr(args, "clean", False):
                context = "clean"
            sys.exit(_cmd("_cmd_subagent_spawn")(
                session=args.session,
                prompt=args.prompt,
                parent_msg=getattr(args, "parent_msg", None),
                label=getattr(args, "label", None),
                agent_id=getattr(args, "agent", "main"),
                context=context,
                as_json=as_json,
            ))
        if verb == "merge":
            as_json = not getattr(args, "no_json", False)
            sys.exit(_cmd("_cmd_subagent_merge")(
                target=args.target,
                branches=list(getattr(args, "branch", []) or []),
                message=getattr(args, "message", ""),
                agent_id=getattr(args, "agent", "main"),
                base_branch=getattr(args, "base", None),
                as_json=as_json,
            ))
        if verb == "list":
            sys.exit(_cmd("_cmd_subagent_list")(
                session=args.session,
                as_json=getattr(args, "json", False),
            ))
        if verb == "show":
            sys.exit(_cmd("_cmd_subagent_show")(
                job_id=args.job_id,
                as_json=getattr(args, "json", False),
            ))
        _need_subcommand(args._cmd_parser)

    if args.command in ("scheduler-worker", "cron-worker"):
        _cmd("_cmd_cron_worker")(args.once, args.list)
        return


def _dispatch_setup_command(args) -> None:
    """Run the providers/secrets and setup commands."""
    if args.command in ("providers", "secrets"):
        from openprogram.interfaces.cli.commands.providers import dispatch as _providers_dispatch
        if getattr(args, "providers_cmd", None) is None:
            args.providers_cmd = "list"
            args.account = None
            args.json = False
            rc = _providers_dispatch(args)
            print(
                tr("\nMore commands:\n"
                   "  openprogram providers setup     # interactive first-time wizard\n"
                   "  openprogram providers doctor    # diagnose credentials\n"
                   "  openprogram providers aliases   # show short-name table\n"
                   "  openprogram providers login <prov>   # connect a provider\n",
                   "\n更多命令：\n"
                   "  openprogram providers setup     # 首次设置向导\n"
                   "  openprogram providers doctor    # 诊断凭据\n"
                   "  openprogram providers aliases   # 显示短名称表\n"
                   "  openprogram providers login <prov>   # 连接服务商\n")
            )
            sys.exit(rc)
        sys.exit(_providers_dispatch(args))

    if args.command == "setup":
        from openprogram.interfaces.cli.setup_sections import wizard as _sw
        target = getattr(args, "target", None)
        if target == "menu":
            # Interactive picker that loops back to itself between
            # sections (old ``configure`` verb behaviour).
            sys.exit(_sw.run_configure_menu())
        if target:
            # Jump straight to one section.
            handlers = {
                "view":     _sw.run_view_section,
                "model":    _sw.run_model_section,
                "tools":    _sw.run_tools_section,
                "agent":    _sw.run_agent_section,
                "skills":   _sw.run_skills_section,
                "ui":       _sw.run_ui_section,
                "memory":   _sw.run_memory_section,
                "profile":  _sw.run_profile_section,
                "search":   _sw.run_search_section,
                "tts":      _sw.run_tts_section,
                "channels": _sw.run_channels_section,
                "backend":  _sw.run_backend_section,
            }
            sys.exit(handlers[target]())
        # Default: full first-run wizard.
        sys.exit(_sw.run_full_setup())


def _dispatch_transcript_command(args) -> None:
    """``openprogram transcript``: rebuild a ``--print`` run's transcript
    from its state (``print_turn.transcript_from_state``); exit 1 when the
    state names no single run."""
    from openprogram.interfaces.cli.print_mode import print_turn

    try:
        with print_turn.state_directory(args.state):
            records = print_turn.transcript_from_state(args.session)
    except print_turn.PrintTurnError as exc:
        print(tr("[error] ", "[错误] ") + said(exc), file=sys.stderr)
        sys.exit(1)
    print_turn.write_transcript_records(args.output, records)


def _dispatch_trace_command(args) -> None:
    """Run the trace inspection commands."""
    if args.command == "trace":
        verb = getattr(args, "trace_verb", None)
        if verb == "show":
            from openprogram.interfaces.cli.commands.conversations.trace import _cmd_trace_show
            sys.exit(_cmd_trace_show(
                args.directory,
                session_id=getattr(args, "session_id", None),
                as_json=getattr(args, "json", False),
            ))
        _need_subcommand(args._cmd_parser)


def _dispatch_domain_command(args) -> None:
    """Dispatch Wave A/B CLI domain subcommands."""
    if args.command == "projects":
        from openprogram.interfaces.cli.commands.conversations.projects import dispatch_projects
        sys.exit(dispatch_projects(args, args._cmd_parser))
    if args.command == "conversations":
        from openprogram.interfaces.cli.commands.conversations.record import dispatch_conversations
        sys.exit(dispatch_conversations(args, args._cmd_parser))
    if args.command == "harnesses":
        from openprogram.interfaces.cli.commands.capabilities.harnesses import dispatch_harnesses
        sys.exit(dispatch_harnesses(args, args._cmd_parser))
    if args.command == "models":
        from openprogram.interfaces.cli.commands.providers.models import dispatch_models
        sys.exit(dispatch_models(args, args._cmd_parser))
    if args.command == "scheduler":
        from openprogram.interfaces.cli.commands.background_processes.scheduler import dispatch_scheduler
        sys.exit(dispatch_scheduler(args, args._cmd_parser))
    if args.command == "mesh":
        from openprogram.interfaces.cli.commands.capabilities.mesh import dispatch_mesh
        sys.exit(dispatch_mesh(args, args._cmd_parser))
    if args.command == "usage":
        from openprogram.interfaces.cli.commands.maintenance.usage import dispatch_usage
        sys.exit(dispatch_usage(args, args._cmd_parser))
    if args.command == "gateway":
        from openprogram.interfaces.cli.commands.providers.gateway import dispatch_gateway
        sys.exit(dispatch_gateway(args, args._cmd_parser))
    if args.command == "research":
        from openprogram.interfaces.cli.commands.conversations.research import dispatch_research
        sys.exit(dispatch_research(args, args._cmd_parser))
    if args.command == "compare":
        from openprogram.interfaces.cli.commands.conversations.compare import dispatch_compare
        sys.exit(dispatch_compare(args, args._cmd_parser))
    if args.command == "board":
        from openprogram.interfaces.cli.commands.conversations.board import dispatch_board
        sys.exit(dispatch_board(args, args._cmd_parser))
    if args.command == "worktrees":
        from openprogram.interfaces.cli.commands.conversations.worktrees import dispatch_worktrees
        sys.exit(dispatch_worktrees(args, args._cmd_parser))
    if args.command == "goals":
        from openprogram.interfaces.cli.commands.conversations.goals import dispatch_goals
        sys.exit(dispatch_goals(args, args._cmd_parser))
    if args.command == "remote-access":
        from openprogram.interfaces.cli.commands.background_processes.remote_access import dispatch_remote_access
        sys.exit(dispatch_remote_access(args, args._cmd_parser))
    if args.command == "share":
        from openprogram.interfaces.cli.commands.conversations.shares import dispatch_share
        sys.exit(dispatch_share(args, args._cmd_parser))
    if args.command == "voice":
        from openprogram.interfaces.cli.commands.capabilities.voice import dispatch_voice
        sys.exit(dispatch_voice(args, args._cmd_parser))
    if args.command == "translate":
        from openprogram.interfaces.cli.commands.capabilities.translate import cmd_translate
        sys.exit(cmd_translate(args))
    if args.command == "live-control":
        from openprogram.interfaces.cli.commands.capabilities.live_control import dispatch_live_control
        sys.exit(dispatch_live_control(args, args._cmd_parser))
    if args.command == "approvals":
        from openprogram.interfaces.cli.commands.maintenance.enterprise import dispatch_approvals
        sys.exit(dispatch_approvals(args, args._cmd_parser))
    if args.command == "analytics":
        from openprogram.interfaces.cli.commands.maintenance.enterprise import dispatch_analytics
        sys.exit(dispatch_analytics(args, args._cmd_parser))
    if args.command == "compliance":
        from openprogram.interfaces.cli.commands.maintenance.enterprise import dispatch_compliance
        sys.exit(dispatch_compliance(args, args._cmd_parser))
    if args.command == "routing":
        from openprogram.interfaces.cli.commands.maintenance.enterprise import dispatch_routing
        sys.exit(dispatch_routing(args, args._cmd_parser))
    if args.command == "policies":
        from openprogram.interfaces.cli.commands.maintenance.enterprise import dispatch_policies
        sys.exit(dispatch_policies(args, args._cmd_parser))
    if args.command == "quotas":
        from openprogram.interfaces.cli.commands.maintenance.enterprise import dispatch_quotas
        sys.exit(dispatch_quotas(args, args._cmd_parser))


# Subcommand name -> the helper that runs its family.
_COMMAND_DISPATCH = {
    "projects": _dispatch_domain_command,
    "conversations": _dispatch_domain_command,
    "harnesses": _dispatch_domain_command,
    "models": _dispatch_domain_command,
    "scheduler": _dispatch_domain_command,
    "mesh": _dispatch_domain_command,
    "usage": _dispatch_domain_command,
    "gateway": _dispatch_domain_command,
    "board": _dispatch_domain_command,
    "compare": _dispatch_domain_command,
    "research": _dispatch_domain_command,
    "worktrees": _dispatch_domain_command,
    "goals": _dispatch_domain_command,
    "remote-access": _dispatch_domain_command,
    "share": _dispatch_domain_command,
    "voice": _dispatch_domain_command,
    "translate": _dispatch_domain_command,
    "live-control": _dispatch_domain_command,
    "approvals": _dispatch_domain_command,
    "analytics": _dispatch_domain_command,
    "compliance": _dispatch_domain_command,
    "routing": _dispatch_domain_command,
    "policies": _dispatch_domain_command,
    "quotas": _dispatch_domain_command,
    "transcript": _dispatch_transcript_command,
    "trace": _dispatch_trace_command,
    "rescue": _dispatch_maintenance_command,
    "dev": _dispatch_maintenance_command,
    "versions": _dispatch_maintenance_command,
    "self-update": _dispatch_maintenance_command,
    "logs": _dispatch_maintenance_command,
    "completion": _dispatch_maintenance_command,
    "doctor": _dispatch_maintenance_command,
    "terminal-setup": _dispatch_maintenance_command,
    "diagnostics": _dispatch_maintenance_command,
    "performance": _dispatch_maintenance_command,
    "profiles": _dispatch_maintenance_command,
    "trash": _dispatch_maintenance_command,
    "features": _dispatch_maintenance_command,
    "backup": _dispatch_maintenance_command,
    "storage": _dispatch_maintenance_command,
    "uninstall": _dispatch_maintenance_command,
    "import": _dispatch_maintenance_command,
    "redaction": _dispatch_maintenance_command,
    "gitlab": _dispatch_maintenance_command,
    "language": _dispatch_maintenance_command,
    "programs": _dispatch_catalog_command,
    "skills": _dispatch_catalog_command,
    "permissions": _dispatch_catalog_command,
    "plugins": _dispatch_catalog_command,
    "references": _dispatch_catalog_command,
    "chat-link": _dispatch_catalog_command,
    "knowledge": _dispatch_catalog_command,
    "routines": _dispatch_catalog_command,
    "sessions": _dispatch_sessions_command,
    "execution": _dispatch_execution_command,
    "evals": _dispatch_execution_command,
    "jobs": _dispatch_execution_command,
    "web": _dispatch_settings_command,
    "ports": _dispatch_settings_command,
    "config": _dispatch_settings_command,
    "recordings": _dispatch_memory_command,
    "memory": _dispatch_memory_command,
    "stop": _dispatch_worker_command,
    "restart": _dispatch_worker_command,
    "upgrade": _dispatch_worker_command,
    "status": _dispatch_worker_command,
    "worker": _dispatch_worker_command,
    "machines": _dispatch_integration_command,
    "computers": _dispatch_integration_command,
    "channels": _dispatch_integration_command,
    "mcp": _dispatch_integration_command,
    "acp": _dispatch_agent_command,
    "agents": _dispatch_agent_command,
    "subagent": _dispatch_agent_command,
    "scheduler-worker": _dispatch_agent_command,
    "cron-worker": _dispatch_agent_command,
    "providers": _dispatch_setup_command,
    "secrets": _dispatch_setup_command,
    "setup": _dispatch_setup_command,
}


#: ``agy.START_USAGE`` in Chinese.
_AGY_USAGE_ZH = """openprogram agy run [参数…]   启动 agy；它的模型属于 OpenProgram 时，通过 OpenProgram 运行

启动 PATH 中的 agy，并带上 GEMINI_API_KEY、GOOGLE_GEMINI_BASE_URL、
--settings <OpenProgram 的设置文件> 和 --model <它的模型>（你自己给出 --model 时不带）；
其余参数都交给 agy。使用其他模型或 remote-control 时，按原样启动。
OpenProgram 写入 shell 配置文件的函数 agy 运行的就是这条命令。

openprogram agy env           启动 agy 时使用的变量和模型，每行一个 NAME=value；
                              不通过 OpenProgram 运行时不输出。
                              加 --escaped 时，% 和非 ASCII 字符写成 %XX
"""


def _agent_passthrough(argv: list[str]) -> int | None:
    """``openprogram [--profile X] agy|dim run|env …`` and ``fast-tools …``:
    what the shell functions agy and dima and agy's fast-tools plugin run. Every argument
    after them is theirs, so they skip argparse; None for anything else."""
    rest = list(argv)
    profile = None
    if rest[:1] == ["--profile"] and len(rest) >= 2:
        profile, rest = rest[1], rest[2:]
    elif rest and rest[0].startswith("--profile="):
        profile, rest = rest[0].partition("=")[2], rest[1:]
    if not rest or rest[0] not in ("agy", "dim", "fast-tools"):
        return None
    if rest[0] != "fast-tools" and (len(rest) < 2 or rest[1] not in ("run", "env")):
        from openprogram.interfaces.cli import language as cli_language

        cli_language.begin(rest, profile=profile)
        if rest[0] == "agy":
            from openprogram.models.gateway.agents import agy
            usage = tr(agy.START_USAGE, _AGY_USAGE_ZH)
        else:
            usage = tr("openprogram dim run [args…]   start dima, on OpenProgram while Dim's daemon can't take its model\n"
                       "openprogram dim env           the variables it starts dima with, a NAME=value a line\n",
                       "openprogram dim run [参数…]   启动 dima；Dim 的守护进程无法使用所选模型时，通过 OpenProgram 运行\n"
                       "openprogram dim env           启动 dima 时使用的变量，每行一个 NAME=value\n")
        print(usage, end="", file=sys.stderr)
        return 2
    if profile:
        from openprogram.state.paths import set_active_profile
        set_active_profile(profile)
    if rest[0] == "fast-tools":
        from openprogram.models.gateway.agents.fasttools import run
        return run(rest[1:])
    if rest[0] == "dim":
        from openprogram.models.gateway.agents import dim as started
    else:
        from openprogram.models.gateway.agents import agy as started
    if rest[1] == "env":
        for line in started.env_lines(escaped="--escaped" in rest[2:]):
            print(line)
        return 0
    return started.run(rest[2:])


def _fast_version_exit(argv: list[str]) -> bool:
    """Handle bare ``--version`` without building the argparse tree or loading worker runtime."""
    if argv != ["--version"]:
        return False
    from openprogram.host._platform.environment import package_version as _resolve_package_version
    from openprogram.interfaces.cli.build_info import version_text

    pkg_version = _resolve_package_version() or "unknown"
    print(f"openprogram {version_text(pkg_version)}")
    return True


def main():
    if _fast_version_exit(sys.argv[1:]):
        sys.exit(0)
    code = _agent_passthrough(sys.argv[1:])
    if code is not None:
        sys.exit(code)
    from openprogram.host._platform.runtime_layout import apply_base_environment
    from openprogram.operations.worker.lifecycle import use_named_runtime_for_cli
    apply_base_environment()
    use_named_runtime_for_cli()
    _ensure_utf8_stdio()
    from openprogram.interfaces.cli import language as cli_language

    # Before the words are parsed: their help and what is wrong with them is told in the language too.
    cli_language.begin(sys.argv[1:], profile=_early_profile_from_argv(sys.argv[1:]))
    parser, args = _parse_arguments()
    cli_language.end_for_scripts(args)
    _prepare_environment(args)
    from openprogram.host.process_logging import configure_process_logging

    configure_process_logging("WARNING")  # the chat shares this terminal: warnings and errors only

    # -------- TUI launch (bare openprogram OR `openprogram tui/chat`) --
    # Chat is the default experience on every platform. Ink is attempted when
    # the invocation owns a TTY; its raw-mode startup check is the capability
    # boundary. Unsupported terminals fall back to the Rich REPL with their
    # stdio restored, including Git Bash / MinTTY on Windows.
    tui_enabled = True

    if args.command in (None, "tui", "chat"):
        if _runs_print(args):
            _run_print_prompt(args, parser, tui_enabled)
            return
        _run_interactive_chat(args, tui_enabled)
        return

    # -------- Subcommand dispatch --------
    dispatch = _COMMAND_DISPATCH.get(args.command)
    if dispatch is not None:
        try:
            dispatch(args)
        except Exception as error:
            from openprogram.state.store.record.old_form import StillOld

            if not isinstance(error, StillOld):
                raise
            from openprogram.interfaces.cli.commands._output import emit_error
            from openprogram.interfaces.server.server_runtime.old_conversations import explanation

            problem = explanation(error)
            message = tr(problem["message"], "这个对话正在转换为新格式，请稍后重试。" if problem["retryable"]
                         else "这个对话无法转换为新格式，已原样保留。" + f"（{error.reason[:120]}）")
            sys.exit(emit_error(message, as_json=bool(getattr(args, "json", False))))


# ---------------------------------------------------------------------------
# Subcommand handlers live in this application's ``commands`` package. They are
# resolved lazily on attribute access or dispatch so lightweight CLI invocations
# and Worker-routed ``--print`` calls never import unused command stacks.
# ---------------------------------------------------------------------------

_LAZY_CMD_EXPORTS: dict[str, str] = {
    "_get_runtime": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_check": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_configure": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_enable": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_export": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_install": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_list": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_run": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_run_operation": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_run_status": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_uninstall": "openprogram.interfaces.cli.commands.capabilities.programs",
    "_cmd_skills_list": "openprogram.interfaces.cli.commands.capabilities.skills",
    "_cmd_skills_doctor": "openprogram.interfaces.cli.commands.capabilities.skills",
    "_cmd_skills_search": "openprogram.interfaces.cli.commands.capabilities.skills",
    "_cmd_skills_install": "openprogram.interfaces.cli.commands.capabilities.skills",
    "_cmd_skills_update": "openprogram.interfaces.cli.commands.capabilities.skills",
    "_cmd_skills_remove": "openprogram.interfaces.cli.commands.capabilities.skills",
    "_cmd_skills_trust": "openprogram.interfaces.cli.commands.capabilities.skills",
    "_cmd_subagent_spawn": "openprogram.interfaces.cli.commands.conversations.subagent",
    "_cmd_subagent_merge": "openprogram.interfaces.cli.commands.conversations.subagent",
    "_cmd_subagent_list": "openprogram.interfaces.cli.commands.conversations.subagent",
    "_cmd_subagent_show": "openprogram.interfaces.cli.commands.conversations.subagent",
    "_cmd_chat_sessions": "openprogram.interfaces.cli.commands.conversations.listing",
    "_cmd_resume": "openprogram.interfaces.cli.commands.conversations.sessions",
    "_cmd_session_archive": "openprogram.interfaces.cli.commands.conversations.sessions",
    "_cmd_sessions": "openprogram.interfaces.cli.commands.conversations.sessions",
    "_cmd_sessions_export": "openprogram.interfaces.cli.commands.conversations.sessions",
    "_cmd_sessions_import": "openprogram.interfaces.cli.commands.conversations.sessions",
    "_dispatch_agents_verb": "openprogram.interfaces.cli.commands.conversations.agents",
    "_dispatch_access_verb": "openprogram.interfaces.cli.commands.background_processes.channels",
    "_dispatch_accounts_verb": "openprogram.interfaces.cli.commands.background_processes.channels",
    "_dispatch_bindings_verb": "openprogram.interfaces.cli.commands.background_processes.channels",
    "_login_account": "openprogram.interfaces.cli.commands.background_processes.channels",
    "_cmd_web": "openprogram.interfaces.cli.commands.background_processes.web",
    "_cmd_cli_chat": "openprogram.interfaces.cli.commands.conversations.chat",
    "_cmd_cron_worker": "openprogram.interfaces.cli.commands.background_processes.cron",
    "_cmd_mcp_serve": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_token_create": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_list": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_show": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_add": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_services": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_connect": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_finish": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_signin": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_cancel": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_set": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_rm": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_restart": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_enable": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_disable": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_edit_removed": "openprogram.interfaces.cli.commands.capabilities.mcp",
    "_cmd_mcp_test": "openprogram.interfaces.cli.commands.capabilities.mcp",
}


def _cmd(name: str):
    """Resolve a lazy subcommand handler, respecting monkeypatched globals."""
    if name in globals():
        return globals()[name]
    import importlib

    value = getattr(importlib.import_module(_LAZY_CMD_EXPORTS[name]), name)
    globals()[name] = value
    return value


def __getattr__(name: str):
    if name in _LAZY_CMD_EXPORTS:
        return _cmd(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")



if __name__ == "__main__":
    main()
