"""Environment, shell, worktree, and per-turn date blocks for system prompts."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

_GUIDES = Path(__file__).with_name("guides")


def _git_root(cwd: str) -> str:
    try:
        from .agents_md import project_root
        root = project_root(Path(cwd).expanduser().resolve())
    except Exception:
        return ""
    return str(root) if root else ""


def _shell_line(profile: Any) -> str:
    syntax = profile.syntax
    return f"{profile.name} ({profile.path})" + (f" — {syntax}" if syntax else "")


def _command_shell_note(env: Any) -> str:
    """The shell the command tool runs in, as ``command_shell.resolve_shell``
    decides it for this environment and the sandbox in force.

    Not ``$SHELL`` or ``COMSPEC``: those name the user's terminal shell
    (zsh, cmd.exe), and a command never runs in cmd.exe. With the sandbox
    on it is the sandbox's shell, which on Windows is a Linux bash in WSL,
    or PowerShell without WSL; the host shell then runs only a command approved to leave the sandbox.
    A remote environment has its own line and its own shell.
    """
    try:
        from openprogram.host._platform.command_shell import resolve_shell
        profile = resolve_shell(env)
    except Exception:
        return ""
    if profile.kind == "remote":
        return ""
    if not profile.sandboxed:
        return f" · Shell: {_shell_line(profile)}"
    if profile.is_powershell:  # the sandbox of Windows without WSL2, host.sandbox.windows_write_limit
        return (f" · Shell: {_shell_line(profile)}. The sandbox lets a command write only in the project folder, "
                "the folders in sandbox.writable_roots and $env:TEMP. "
                f"A command approved to run outside the sandbox runs in {_shell_line(profile.host)}")
    note = f" · Shell: {profile.name} ({profile.path})"
    if profile.kind != "wsl-bash":
        return note
    return (f"{note} — sandboxed commands are Linux commands: write bash syntax and Linux paths; "
            "the working directory is the WSL path of the Windows one (C:\\ is usually /mnt/c). "
            f"A command approved to run outside the sandbox runs in {_shell_line(profile.host)}")


def worktree_notice(cwd: str) -> str:
    """One line when the turn runs in an agent worktree, as Claude Code's
    ``buildWorktreeNotice`` tells a forked agent: where the checkout is,
    that it is untouched, and that earlier paths and reads refer to it."""
    from openprogram.state.standalone import is_standalone_run
    if is_standalone_run():
        # A script runs where it was started; it is never an agent worktree.
        return ""
    try:
        from openprogram.state.worktree.store import active_at_path
        wt = active_at_path(cwd)
    except Exception:
        return ""
    if wt is None:
        return ""
    return (f"Isolated worktree: this work runs in a git worktree of {wt.source_repo} on branch "
            f"{wt.branch_name}. The checkout at {wt.source_repo} stays as it is until the person "
            "merges this work. Paths into that checkout from earlier messages name the same files "
            "here by their relative path; re-read a file here before editing it." + _prepared(cwd))


def _prepared(cwd: str) -> str:
    try:
        from openprogram.host.project_commands import standing_note
        note = standing_note(cwd)
    except Exception:
        return ""
    return f" {note}" if note else ""


def _remote_environment_lines(env: Any, tools: Optional[list]) -> list[str]:
    """Where a conversation on another machine runs, and that everything else stays here.

    The machine is named by its id and described by its connection method, so
    the text names no method. The sentence about this computer keeps a target
    without a machine from being read as the environment's.
    """
    where = env.describe()
    if env.remote_files:
        place = (f"Environment: machine {env.id} ({env.name}; {where}). This conversation's shell and file "
                 "tools act on that machine, and paths are its paths.")
    else:
        place = (f"Environment: machine {env.id} ({env.name}; {where}). This conversation's shell commands "
                 "run there; its working directories are mounted there at the same paths.")
    names = {getattr(tool, "name", tool) for tool in tools or ()}
    operated = (" computer_use calls without device act on this computer."
                if "computer_use" in names else "")
    here = (f"The chat itself and OpenProgram run on this computer, not on {env.id};" + operated
            if operated else f"The chat itself and OpenProgram run on this computer, not on {env.id}.")
    return [place, here]


def environment_block(tools: Optional[list] = None,
                      additional_working_dirs: Optional[list] = None,
                      channel: str = "") -> str:
    """Where the agent runs: machine, working directory, repository, remote
    environment, extra directories and how replies render — one block, as
    Codex's environment context is."""
    import os as _os
    import platform as _platform
    from openprogram.state.paths import get_default_workdir
    from openprogram.state.worktree.context import current_worktree_path

    try:
        osname = _platform.system() or _os.name
    except Exception:
        osname = _os.name
    try:
        from openprogram.host.machines import current_environment
        env = current_environment()
    except Exception:
        env = None
    cwd = current_worktree_path() or get_default_workdir()
    lines = [f"OS: {osname}" + _command_shell_note(env),
             f"Working directory: {cwd}"]
    root = _git_root(cwd)
    if root:
        lines.append(f"Git repository: {root}")
    notice = worktree_notice(str(cwd))
    if notice:
        lines.append(notice)
    if env is not None and env.remote_shell:
        lines.extend(_remote_environment_lines(env, tools))
    if additional_working_dirs:
        lines.append("Also writable: " + ", ".join(additional_working_dirs))
    from openprogram.state.directory_references import prompt_line as _references_line
    # References are folders on this computer: a conversation whose file
    # tools act on another machine cannot read them.
    references = None if env is not None and env.remote_files else _references_line()
    if references:
        lines.append(references)
    rules = _PLATFORM_RULES.get(channel or "", "")
    if channel == "web":
        rules = _web_rules()
    if rules:
        lines.append(rules)
    return "<environment>\n" + "\n".join(lines) + "\n</environment>"


def current_date_note(today: Any = None) -> str:
    """Today's date as the line a turn sends beside its message.

    Not part of the system prompt: the date changes at midnight with nothing
    else changing, and in the system prompt it would end every cached prefix
    (Codex's instructions come before tools and input). A turn's message
    carries the date it was sent on, stored on its node, so earlier turns
    render the same bytes after midnight; Codex sends the date the same way,
    in the environment context of the turn's input."""
    import datetime as _dt
    today = today or _dt.date.today()
    return today.strftime("Today is %A, %B %d, %Y.")


_PLATFORM_RULES: dict[str, str] = {
    "telegram": (
        "Telegram: use Markdown (bold/**/, italic/_/, code/`/, links). "
        "No tables. Messages over 4096 chars are split. "
        "Keep replies concise; use multiple messages for long output."
    ),
    "discord": (
        "Discord: use Markdown (bold/**/, italic/*/, code blocks/```/). "
        "Messages over 2000 chars are rejected — split long output. "
        "Use embeds sparingly. Mention users with <@id> format."
    ),
    "slack": (
        "Slack: use mrkdwn (*bold*, _italic_, `code`, ```code blocks```). "
        "NOT standard Markdown. No # headers. "
        "Messages over 40000 chars are rejected. "
        "Use Block Kit sections for structured output."
    ),
    "wechat": (
        "WeChat: plain text only, no Markdown rendering. "
        "Messages over 2048 chars may be truncated. "
        "No message editing after send. Keep replies short."
    ),
    "feishu": (
        "Feishu / Lark: use standard Markdown (bold/**/, italic/*/, code blocks/```/, links). "
        "Delivered in interactive Markdown cards; replies over 4000 chars are split."
    ),
    "dingtalk": (
        "DingTalk: use standard Markdown (bold/**/, italic/*/, code blocks/```/, links). "
        "No message editing after send; replies over 4000 chars are split."
    ),
    "web": "",
}


# The OpenProgram web/desktop chat draws ```visual blocks (HTML/SVG in a
# sandboxed view, apps/web/lib/chat/markdown/visual.ts). Drawing is on by
# default, so the guide is part of the prompt rather than a file to read first.
def _web_rules() -> str:
    return (_GUIDES / "visuals.md").read_text(encoding="utf-8").strip()


__all__ = [
    "current_date_note",
    "environment_block",
    "worktree_notice",
]
