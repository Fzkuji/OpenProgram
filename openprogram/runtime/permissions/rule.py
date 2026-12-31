"""权限规则字符串的解析、序列化、匹配。

见 docs/reference/design/runtime/security/sandbox-architecture.html。

规则字符串语法：
    ToolName                 整工具（per-tool）。例：bash / write_file
    ToolName(content)        命令级（per-pattern）。例：bash(git:*) / read_file(/etc/**)

content 内的 ``(`` ``)`` ``\\`` 需转义（``\\( \\) \\\\``），因为它们是语法定界符。
parse_rule / rule_to_string 互为对偶。
"""
from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import shlex
import unicodedata
import urllib.parse
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Optional

from openprogram.host._platform.filesystem import drive_path
from openprogram.runtime.permissions import command_acts, command_text, tool_profiles

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PermissionRuleValue:
    tool_name: str
    pattern: Optional[str] = None   # None = per-tool；非 None = per-pattern


_SHELL_TOOLS = {"bash", "exec", "shell"}
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_RESOLUTION_ENV = frozenset({
    "PATH",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH",
})
_PATH_TOOLS = frozenset({
    "read", "read_file",
    "write", "write_file",
    "edit", "edit_file",
    "list", "list_dir",
    "apply_patch",
})
_URL_TOOLS = frozenset({"web_fetch"})
_PATCH_HEADERS = ("*** Add File:", "*** Update File:", "*** Delete File:", "*** Move to:")
_PATH_SEP = "\x1e"
_WILDCARD = re.compile(r"[*?\[]")
# One of them written so that it stands for itself.
_LITERAL_WILDCARD = re.compile(r"\[([*?\[])\]")


def _normalize_text(value: object) -> str:
    text = _ANSI_ESCAPE_RE.sub("", str(value)).replace("\x00", "")
    return unicodedata.normalize("NFKC", text)


def _own_shells() -> tuple[str, ...]:
    """The shells a command may run in: the one commands run in now, and
    the host shell an approved command leaves the sandbox for."""
    try:
        from openprogram.host._platform import command_shell
        from openprogram.host.machines import current_environment
        profile = command_shell.resolve_shell(current_environment())
    except Exception:  # noqa: BLE001 - unknown is read as each shell it can be
        import sys
        return ("posix", "powershell") if sys.platform == "win32" else ("posix",)
    return tuple(dict.fromkeys("powershell" if item.is_powershell else "posix"
                               for item in (profile, profile.host) if item is not None))


def _normalize_json(value):
    if isinstance(value, str):
        return _normalize_text(value)
    if isinstance(value, dict):
        return {
            _normalize_text(key): _normalize_json(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_normalize_json(item) for item in value]
    return value


def _unescape(s: str) -> str:
    # ``rule_to_string`` doubles every backslash, so its output never has one
    # in front of an ordinary character. A pattern that does was typed or
    # pasted as a plain Windows path, where a doubled backslash is the start
    # of a UNC name (two backslashes, server, share) and must stay doubled.
    typed = any(
        c == "\\" and (i + 1 >= len(s) or s[i + 1] not in "\\()")
        and not (i and s[i - 1] == "\\" and _is_escaped(s, i))
        for i, c in enumerate(s)
    )
    unescaped = "()" if typed else "\\()"
    out = []
    i = 0
    while i < len(s):
        c = s[i]
        # Only the rule grammar's own metacharacters are escaped. Consuming
        # arbitrary backslashes corrupts pasted Windows paths (e.g. C:\Users).
        if c == "\\" and i + 1 < len(s) and s[i + 1] in unescaped:
            out.append(s[i + 1])
            i += 2
        elif typed and c == "\\" and s[i + 1:i + 2] == "\\":
            out.append("\\\\")
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def parse_rule(s: str) -> PermissionRuleValue:
    """``bash`` → (bash, None)；``bash(git:*)`` → (bash, "git:*")。
    尾部必须是未转义的 ``)``；找第一个未转义的 ``(`` 作为 pattern 起点。"""
    s = s.strip()
    if not s.endswith(")") or _is_escaped(s, len(s) - 1):
        return PermissionRuleValue(tool_name=s)
    # 找第一个未转义的 "("
    open_idx = -1
    i = 0
    while i < len(s):
        if s[i] == "\\":
            i += 2
            continue
        if s[i] == "(":
            open_idx = i
            break
        i += 1
    if open_idx < 0:
        return PermissionRuleValue(tool_name=s)
    tool = s[:open_idx].strip()
    raw_pattern = s[open_idx + 1:len(s) - 1]
    return PermissionRuleValue(tool_name=tool, pattern=_unescape(raw_pattern))


def _is_escaped(s: str, idx: int) -> bool:
    """idx 处字符前有奇数个反斜杠则被转义。"""
    n = 0
    j = idx - 1
    while j >= 0 and s[j] == "\\":
        n += 1
        j -= 1
    return n % 2 == 1


def rule_to_string(v: PermissionRuleValue) -> str:
    if v.pattern is None:
        return v.tool_name
    return f"{v.tool_name}({_escape(v.pattern)})"


_WINDOWS_DRIVE_RE = re.compile(r"[A-Za-z]:")


def _windows_identity(path: str, *, literal: bool = False) -> str:
    r"""One spelling for the names Windows treats as the same file.

    ``\\?\C:\x`` and ``\\.\C:\x`` open ``C:\x``, and ``\\?\UNC\srv\share``
    opens ``\\srv\share``; ``realpath`` keeps the prefix it was given, so a
    rule written without it would never see the call. Win32 also drops
    trailing dots and spaces from a component and reads ``name::$DATA`` as
    ``name``. A ``\\?\`` path skips that trimming (``literal``): there the
    trailing dot is part of the name.
    """
    for prefix, replacement in (("\\\\?\\UNC\\", "\\\\"), ("\\\\?\\", ""), ("\\\\.\\", "")):
        if path[:len(prefix)].upper() == prefix:
            rest = path[len(prefix):]
            if replacement or _WINDOWS_DRIVE_RE.match(rest):
                path = replacement + rest
            break
    if literal:
        return path
    drive, tail = os.path.splitdrive(path)
    parts = tail.split("\\")
    for index, part in enumerate(parts):
        if part in ("", ".", "..") or any(ch in part for ch in "*?["):
            continue
        if index == len(parts) - 1 and part.upper().endswith("::$DATA"):
            part = part[:-len("::$DATA")]
        parts[index] = part.rstrip(". ") or part
    return drive + "\\".join(parts)


def _is_absolute(path: str) -> bool:
    # Python 3.13 deliberately stopped treating a single leading slash as
    # absolute on Windows. Model/tool calls still commonly use POSIX-style
    # paths there; what ``drive_path`` leaves of them (``/etc/x``) starts at
    # the root of the current drive.
    return os.path.isabs(path) or (
        os.name == "nt" and path.startswith(("/", "\\"))
    )


def _expand_tilde(path: str) -> str:
    if path == "~" or path.startswith(("~/", "~\\")):
        return os.path.expanduser(path)
    return path


def _canon_path(path: object) -> str:
    normalized = _normalize_text(path)
    if not normalized:
        return normalized
    normalized = drive_path(_expand_tilde(normalized))
    # Only absolute paths resolve here. Relative paths must stay relative:
    # callers (_path_is_safe, _targets_agentics) anchor them to the session
    # worktree, not the process cwd that realpath would use.
    if _is_absolute(normalized):
        return _resolved(normalized)
    return os.path.normpath(normalized)


def _patch_paths(args: dict) -> list[str]:
    """Every file a patch names, in order, as the tool that applies it reads them."""
    changes = tool_profiles.file_changes("apply_patch", args)
    if changes is not None:
        named = [path for change in changes for path in (change.path, change.moved_to)]
    else:
        # The tool will refuse this patch. A deny rule still sees what it names.
        named = [
            line[len(header):].strip()
            for line in str(args.get("patch") or "").splitlines()
            for header in _PATCH_HEADERS if line.startswith(header)
        ]
    return [_canon_path(path) for path in named if path]


def _realpath_glob_pattern(pattern: str) -> str:
    pattern = drive_path(_expand_tilde(pattern))
    idx = next((i for i, ch in enumerate(pattern) if ch in "*?["), None)
    if idx is None:
        return _resolved(pattern) if pattern else pattern
    head, tail = pattern[:idx], pattern[idx:]
    if not head:
        return pattern
    if head.endswith(("/", os.sep)):
        root = _resolved(head.rstrip("/\\") or "/")
        # The canonical value uses the native separator. A mixed
        # ``C:\etc/**`` pattern never matches ``C:\etc\passwd`` on Windows.
        return root.rstrip("/\\") + os.sep + tail
    parent, base = os.path.split(head)
    if not parent:
        return pattern
    return os.path.join(_resolved(parent), base) + tail


def _resolved(path: str) -> str:
    resolved = os.path.realpath(path)
    # A network drive can stand for a share of this computer.
    local = drive_path(resolved)
    if local != resolved:
        resolved = os.path.realpath(local)
    if os.name == "nt":
        resolved = _windows_identity(resolved, literal=path.startswith("\\\\?\\"))
    return resolved


def _deny_values(value: str) -> list[str]:
    """Every name a deny or ask rule must see for one call value.

    A file tool resolves a relative path against the conversation's working
    directory, so that is where the rule looks too; the process directory
    would let ``secret/a.txt`` pass a rule written for the absolute folder.
    """
    if not value:
        return [value]
    anchored = value
    if not _is_absolute(value):
        from openprogram.state.worktree.context import current_worktree_path
        base = current_worktree_path()
        if base:
            anchored = os.path.join(base, value)
    values = [value, _resolved(anchored)]
    if os.name == "nt":
        # A rule on a file covers its alternate data streams.
        for item in list(values):
            head, name = os.path.split(item)
            if ":" in name:
                values.append(os.path.join(head, name.split(":", 1)[0]))
    return values


def _rule_keyed(tool_name: str):
    """The profile of a tool that names the key its rules are written under, or ``None``."""
    found = tool_profiles.profile(tool_name)
    return found if found is not None and found.rule_key is not None else None


def is_command(tool_name: str, args: dict, shell: str | None = None) -> bool:
    """Whether a call runs the command text it holds."""
    return tool_name.lower() in _SHELL_TOOLS or bool(shell and args.get("command") is not None)


def parse_command(tool_name: str, args: dict) -> Optional[str]:
    """把工具参数归约成一个可比字符串（per-pattern 匹配用）。命令文本不在此列，见 ``holds_for`` 与 ``allowed_by``。
    - 路径工具 → realpath(args["path"] 或 file_path)
    - apply_patch → patch 文本里每个目标文件的 realpath
    - 其余工具 → canonical JSON，避免精确批准退化成整工具批准。"""
    if not isinstance(args, dict):
        return None
    low = tool_name.lower()
    if low == "apply_patch":
        paths = _patch_paths(args)
        if paths:
            return _PATH_SEP.join(paths)
    if low in _PATH_TOOLS:
        p = args.get("path") or args.get("file_path")
        if p is not None:
            return _canon_path(p)
    if low in _URL_TOOLS:
        url = args.get("url")
        if isinstance(url, str) and url.strip():
            return _normalize_text(url).strip()
    keyed = _rule_keyed(low)
    if keyed is not None:
        # One approval covers a screen, not one click on it. The tool (for
        # ``computer_use``, the target's provider) says what the call operates
        # and the key a rule for it is written under (``window calculator``,
        # ``browser chrome``, ``lab screen``); a call that operates nothing the
        # user is asked about has none.
        return keyed.rule_key(args)
    try:
        return json.dumps(
            _normalize_json(args), ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), default=str,
        )
    except (TypeError, ValueError):
        return _normalize_text(args)


def rule_aliases(tool_name: str, args: dict) -> tuple[str, ...]:
    """The other values of a call that deny and ask rules hold for, as its tool gives them."""
    keyed = _rule_keyed(tool_name.lower())
    if keyed is None or keyed.rule_aliases is None or not isinstance(args, dict):
        return ()
    return keyed.rule_aliases(args)


def earlier_rule_keys(tool_name: str, args: dict) -> tuple[str, ...]:
    """The values a call had before a rename, which every rule still holds for, as its tool gives them."""
    keyed = _rule_keyed(tool_name.lower())
    if keyed is None or keyed.earlier_rule_keys is None or not isinstance(args, dict):
        return ()
    return keyed.earlier_rule_keys(args)


def _literal(text: str) -> str:
    """``text`` as a pattern that matches it alone."""
    return _WILDCARD.sub(lambda mark: f"[{mark[0]}]", text)


def _names(pattern: str, text: str) -> bool:
    """Whether ``pattern`` is ``text``, written as it is or by :func:`_literal`."""
    return text in (pattern, _LITERAL_WILDCARD.sub(r"\1", pattern))


def exact_rule_for_call(tool_name: str, args: dict) -> PermissionRuleValue | None:
    """The narrow persistent rule for one operation of a tool that runs no command text."""
    if tool_name.lower() in _SHELL_TOOLS:
        return None
    value = parse_command(tool_name, args)
    if value is None:
        return None
    if _rule_keyed(tool_name.lower()) is not None and (_WILDCARD.search(value) or value.endswith(":*")):
        # The matcher would read the name as a wildcard covering other screens; it is allowed once only.
        return None
    return PermissionRuleValue(tool_name=tool_name, pattern=_literal(value))


# -- commands -------------------------------------------------------------------

# A rule may name a path with blanks without quotes; it ends at its suffix.
_RULE_PROGRAM = re.compile(
    r"""(['"])(?P<quoted>.+?)\1(?=\s|$)|(?P<path>\S*[\\/].*?\.(?:exe|cmd|bat|com|ps1))(?=\s|$)|(?P<word>\S+)""",
    re.IGNORECASE,
)


def _program_path(word: str) -> str:
    """The program ``word`` names, without its suffix and with its folder in the one spelling this computer uses."""
    folder, name = os.path.dirname(word), command_text.program(word)
    return os.path.join(os.path.normpath(drive_path(_expand_tilde(folder))), name) if folder else name


@lru_cache(maxsize=32)
def _spellings(text: str, shells: tuple[str, ...]) -> tuple[str, ...]:
    """A command text, and each command it may run in every form in which a deny or ask rule may name it."""
    found = [text]
    for command in command_text.every_command(text, shells):
        if not command.words:
            continue
        first, rest = command.words[0].fixed, [word.text for word in command.words[1:]]
        lowered = command_acts.posix_words(command)
        found += [command.source, shlex.join([first, *rest]), *(
            " ".join([name, *rest]) for name in (first, os.path.basename(first), command_text.program(first), _program_path(first)))]
        if (short := command_acts.from_subcommand(command.name, rest)) != rest:
            found.append(" ".join([command.name, *short]))  # ``git -C a push`` is a ``git push``.
        if lowered and (command.shell != "posix" or command.name == lowered[0]):
            found.append(" ".join(lowered))
    return tuple(dict.fromkeys(spelled.casefold() for spelled in found if spelled))


def _shells(shell: str | None) -> tuple[str, ...]:
    return command_text.SHELLS if shell == "windows" else (shell,) if shell else _own_shells()


def holds_for(pattern: str, args: dict, shell: str | None = None) -> bool | None:
    """Whether a deny or ask rule holds for a command call: for its text, or for a command it may run.

    ``None`` when the text hides what runs and the rule names a delete, a move or a copy, which it may be.
    ``risk:medium`` names every command that does more than read, ``risk:high``, ``risk:critical`` and
    ``risk:<reason>`` what the danger rating finds (``command_acts.is_rated``).
    """
    text = str(args.get("command") or "").strip()
    if pattern[:5].casefold() == "risk:":
        risk = pattern[5:].strip().casefold()
        return not command_only_reads(args, shell) if risk == "medium" else command_acts.is_rated(text, risk)
    shells = _shells(shell)
    spelled = _spellings(text, shells)
    named = _RULE_PROGRAM.match(pattern)
    program = named and (named["quoted"] or named["path"] or named["word"]) or ""
    for form in {pattern.casefold(), (_program_path(program) + pattern[named.end():]).casefold() if named else ""} - {""}:
        if form.endswith(":*"):
            holds = any(_begins(form[:-2], item) for item in spelled)
        elif _WILDCARD.search(form):
            holds = any(fnmatch.fnmatchcase(item, form) for item in spelled)
        else:
            holds = form in spelled
        if holds:
            return True
    name = command_text.program(program.removesuffix(":*"))
    return None if any(command_acts.may_be(name, command) for command in command_text.every_command(text, shells)) else False


def _commands(args: dict, shell: str | None = None) -> list[command_text.Command] | None:
    """What a call's command text runs for certain, in every shell it may run in; ``None`` when that is not known.

    ``shell`` is the one an outside agent runs it in, ``"windows"`` when it does not say."""
    text = str(args.get("command") or "")
    read = [command_text.commands(text, name) for name in _shells(shell)]
    return None if None in read else [command for commands in read for command in commands]


def _covers(pattern: str, command: command_text.Command) -> bool:
    """Whether the allow rule ``pattern`` covers one command of a text."""
    # What a command reads from a pipe can decide what it does, so an exact rule names the whole pipeline.
    if _names(pattern, command.pipeline) or (not command.fed and _names(pattern, command.text)):
        return True
    if command.writes:
        return False
    if not pattern.endswith(":*"):
        return bool(_WILDCARD.search(_LITERAL_WILDCARD.sub("", pattern))) and fnmatch.fnmatchcase(command.text, pattern)
    named = command_text.commands(pattern[:-2], command.shell)
    if not named or len(named) > 1 or named[0].writes or not all(named[0].literal):
        return False
    first = 0 if named[0].start else command.start
    if any(re.match(r"\w+", word)[0] in _RESOLUTION_ENV for word in command.argv[:first]):
        return False
    end = first + len(named[0].argv)
    return command.argv[first:end] == named[0].argv and all(command.literal[first:end])


def _reads(args: dict, commands: list[command_text.Command]):
    """The test whether one of the ``commands`` of a call only reads. None does when the call
    enters a folder outside the working directory or one with a repository of its own."""
    start = str(args.get("workdir") or "")
    entered = {shell: [command.argv[-1] for command in commands if command.shell == shell and command.name == "cd" and len(command.argv) > 1]
               for shell in {command.shell for command in commands}}
    inside = all(command_acts.stays_inside([start, *folders]) for folders in entered.values())

    def reads(command: command_text.Command) -> bool:
        folder = command_acts.git_folder(command)
        return inside and command_acts.only_reads(command) and (folder is None or (
            _is_absolute(folder) or not entered[command.shell]) and command_acts.stays_inside([start, folder]))

    return reads


def command_only_reads(args: dict, shell: str | None = None) -> bool:
    """Whether every command of a call's text only reads."""
    commands = _commands(args, shell)
    return bool(commands) and all(map(_reads(args, commands), commands))


def bash_reads_only(args: Mapping[str, Any] | None, shell: str | None = None) -> bool:
    """Whether a ``bash`` call is pure read-only, non-interactive, and safe to run concurrently."""
    if not isinstance(args, Mapping):
        return False
    command = args.get("command")
    if not isinstance(command, str) or not command.strip():
        return False
    if args.get("tty"):
        return False
    if str(args.get("sandbox_permissions") or "").strip():
        return False
    return command_only_reads(dict(args), shell)


def files_named(args: dict, shell: str | None = None) -> Iterator[tuple[str, str]]:
    """The files a call's command text may touch, each after ``"read"`` or ``"write"``."""
    found = command_text.every_command(str(args.get("command") or "").strip(), _shells(shell))
    return command_acts.files_named(found, str(args.get("workdir") or ""))


def files_written(args: dict, shell: str | None = None) -> Iterator[str]:
    """The files a call's command text writes, moves or deletes by what it says; not what a script does inside."""
    found = command_text.every_command(str(args.get("command") or "").strip(), _shells(shell))
    return command_acts.files_written(found, str(args.get("workdir") or ""))


def allowed_by(allow: Iterable[str], args: dict, shell: str | None = None) -> list[str]:
    """The allow rules under which a command call runs: every command of its text
    only reads or is covered by one. Empty when a command still asks."""
    patterns = {raw: parse_rule(raw).pattern for raw in allow}
    text = str(args.get("command") or "").strip()
    whole = next((raw for raw, pattern in patterns.items() if pattern in (None, "*") or _names(pattern, text)), None)
    if whole is not None:
        return [whole]
    used: dict[str, None] = {}
    commands = (_commands(args, shell) if patterns else None) or []
    reads = _reads(args, commands)
    for command in commands:
        covering = next((raw for raw, pattern in patterns.items() if _covers(pattern, command)), None)
        if covering is not None:
            used[covering] = None
        elif not reads(command):
            return []
    return list(used)


def rules_for_yes(tool_name: str, args: dict, allow: Iterable[str] = ()) -> list[str]:
    """The allow rules a yes to this call is kept as, beside those in ``allow``: for a
    command text one for each command that still asks, else the rule of the one operation."""
    if tool_name.lower() not in _SHELL_TOOLS:
        value = exact_rule_for_call(tool_name, args)
        return [rule_to_string(value)] if value is not None else []
    commands = _commands(args)
    if commands is None:
        patterns = [_literal(str(args.get("command") or "").strip())]
    else:
        reads = _reads(args, commands)
        held = [pattern for raw in allow if (pattern := parse_rule(raw).pattern) is not None]
        asking = [command for command in commands
                  if not reads(command) and not any(_covers(pattern, command) for pattern in held)]
        fed = {command.pipeline for command in asking if command.fed}
        patterns = [
            _literal(command.pipeline) if command.pipeline in fed
            else f"{name}:*" if (name := command_acts.name_kept(command)) else _literal(command.text)
            for command in asking
        ]
    return [rule_to_string(PermissionRuleValue(tool_name, pattern)) for pattern in dict.fromkeys(patterns)]


def load_merged_rules(session_id: str, *, branch_id: str | None = None):
    """合并各来源的权限规则，返回 PermissionRules（低→高：global < session）。
    见 docs/reference/design/runtime/security/permission-decision.html。

    落地三层真实载体——全局配置 < 项目（主要载体）< 会话（临时覆盖）。
    权限规则跟着**项目**走（<state>/projects/<id>/settings.json），所以切会话
    规则还在、"总是允许"能长期记住。会话层保留作最高优先的一次性覆盖。
    合并只是拼接三 list：deny/ask/allow 的总序由 match_rule 保证（命中即返回），
    来源顺序只影响同一 behavior 内的先后。见 docs/reference/design/runtime/security/permission-decision.html。"""
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.runtime.permissions.session_facts import facts

    merged = PermissionRules()

    def _extend(src: dict | None):
        if not src:
            return
        if not isinstance(src, dict):
            raise ValueError("permission_rules must be an object")
        for k in ("allow", "deny", "ask"):
            vals = src.get(k) or []
            if not isinstance(vals, (list, tuple)):
                raise ValueError(f"permission_rules.{k} must be a list")
            getattr(merged, k).extend(str(v) for v in vals if str(v))

    # 全局层（最低）。配置缺失是常态；读到了内容却解析失败则抛错。
    try:
        from openprogram.state.user.config import read_config
        cfg = read_config()
    except Exception as exc:
        _log.debug("permission rules: global config unavailable: %s", exc)
        cfg = None
    else:
        raw = ((cfg or {}).get("tools") or {}).get("permission_rules")
        if raw is not None:
            try:
                _extend(raw)
            except Exception:
                _log.warning("permission rules: global permission_rules unusable")
                raise

    # 项目层（主要载体）——session → project → project settings 的 permission_rules
    try:
        from openprogram.state.store.project import project_store as _projects
        proj = _projects.project_for_session(session_id)
    except Exception as exc:
        _log.debug("permission rules: project lookup failed: %s", exc)
        proj = None
    if proj is not None:
        try:
            settings = _projects.load_project_settings(proj.id)
            raw = settings.get("permission_rules") if isinstance(settings, dict) else None
            if settings is not None and not isinstance(settings, dict):
                raise ValueError("project settings must be an object")
            if raw is not None:
                _extend(raw)
        except Exception:
            _log.warning(
                "permission rules: project permission_rules unusable for session %s",
                session_id,
            )
            raise

    # 会话层（最高优先，一次性覆盖）
    try:
        if branch_id:
            from openprogram.state.store.session.branch_config import config_for_branch
            from openprogram.runtime.permissions.modes import as_permission_rules
            from openprogram.runtime.permissions.state import session_row
            sess = as_permission_rules(config_for_branch(session_row(session_id), branch_id).get("permission_rules"))
        else:
            sess = facts().session_rules(session_id)
    except Exception as exc:
        if branch_id:
            # Losing the owning branch must not silently remove its deny rules.
            raise
        _log.debug("permission rules: session config unavailable: %s", exc)
        sess = None
    else:
        if sess is not None:
            try:
                merged.allow.extend(sess.allow)
                merged.deny.extend(sess.deny)
                merged.ask.extend(sess.ask)
            except Exception:
                _log.warning(
                    "permission rules: session permission_rules unusable for session %s",
                    session_id,
                )
                raise

    return merged


def rule_origin(session_id: str, raw: str | None, behavior: str) -> str:
    """Which layer holds ``raw`` as a ``behavior`` rule, in the words the settings use.

    The same text can be an allow rule in one layer and an ask rule in another,
    and the refusal must send the owner to the one that decided.
    """
    from openprogram.runtime.permissions.session_facts import facts
    try:
        session = facts().session_rules(session_id)
        if session is not None and raw in getattr(session, behavior):
            return "this conversation"
        from openprogram.state.store.project import project_store as projects
        project = projects.project_for_session(session_id)
        rules = (projects.load_project_settings(project.id).get("permission_rules") or {}) if project else {}
        if raw in (rules.get(behavior) or ()):
            return "this project"
    except Exception as exc:  # noqa: BLE001 - only the wording of a refusal depends on this
        _log.debug("permission rule origin unavailable: %s", exc)
    return "global settings"


def _pattern_spellings(pattern: str) -> list[str]:
    """The pattern as written, plus tilde-expanded and native Windows forms."""
    spellings = [pattern]
    expanded = drive_path(_expand_tilde(pattern))
    if expanded != pattern:
        spellings.append(expanded)
    if os.name == "nt":
        for item in list(spellings):
            if "/" in item:
                alt = item.replace("/", "\\")
                if alt not in spellings:
                    spellings.append(alt)
    return spellings


def ascii_host(host: str) -> str:
    """``host`` in lower case, with each label in the ASCII form a browser shows (``xn--...``)."""
    from openprogram.host.security.url_policy import ascii_hostname

    labels = []
    for label in host.strip().lower().rstrip(".").split("."):
        try:
            labels.append(ascii_hostname(label) if not label.isascii() else label)
        except UnicodeError:
            labels.append(label)
    return ".".join(labels)


def _domain_matches(pattern: str, value: str) -> bool:
    """Match ``domain:<host>`` (or ``domain:*.host``) against a normalized URL."""
    wanted = ascii_host(pattern[len("domain:"):])
    if not wanted:
        return False
    try:
        host = ascii_host(urllib.parse.urlsplit(value).hostname or "")
    except ValueError:
        return False
    if not host:
        return False
    if any(ch in wanted for ch in "*?["):
        return fnmatch.fnmatchcase(host, wanted)
    return host == wanted or host.endswith("." + wanted)


def _begins(prefix: str, text: str, *, attached: bool = True) -> bool:
    """Whether ``text`` begins with the words of a rule ``prefix:*``. A prefix that ends in ``/``, ``=`` or ``~`` goes on in the same word."""
    return text == prefix or text.startswith(prefix if attached and prefix.endswith(("/", "=", "~")) else prefix + " ")


def _match_one(pattern: str, value: str, *, allow: bool) -> bool:
    if pattern[:7].lower() == "domain:":
        return _domain_matches(pattern, value)

    if pattern.endswith(":*"):
        return _begins(pattern[:-2], value, attached=False) if allow else _begins(pattern[:-2].casefold(), value.casefold())

    def _cmp(pat: str, val: str) -> bool:
        # A host path can mix Git/POSIX slashes with native separators.
        # normpath preserves case, so allow rules remain case-sensitive.
        if os.path.isabs(pat) and os.path.isabs(val):
            pat, val = os.path.normpath(pat), os.path.normpath(val)
        if any(ch in pat for ch in "*?["):
            # fnmatch() applies os.path.normcase() and therefore makes allow
            # rules case-insensitive on Windows. Allows stay exact/case-aware;
            # deny matching performs its own explicit casefold below.
            return fnmatch.fnmatchcase(val, pat)
        return val == pat

    if allow:
        if any(_cmp(pat, value) for pat in _pattern_spellings(pattern)):
            return True
        # The value is already the file's resolved name. Resolve the rule's
        # folder the same way, so ``/tmp/**`` or ``c:\users\me\proj\**``
        # allows what it names; the comparison itself stays case-sensitive.
        if not _is_absolute(pattern):
            return False
        canonical = _realpath_glob_pattern(pattern)
        return canonical != pattern and _cmp(canonical, value)

    seen: set[tuple[str, str]] = set()
    spellings = _pattern_spellings(pattern)
    if os.name == "nt" and re.match(r"\\[^\\/]", pattern):
        # ``\\srv/share/**`` reaches here with one leading backslash: the
        # rule grammar reads a doubled backslash as an escaped one unless
        # plain backslashes follow. Deny and ask also cover the share that
        # was typed, not only a folder of that name on the current drive.
        spellings.append("\\" + pattern)
    patterns = [
        pat for spelling in spellings
        for pat in (spelling, _realpath_glob_pattern(spelling))
    ]
    deny_inputs = _deny_values(value)
    for pat in patterns:
        for val in deny_inputs:
            key = (pat.casefold(), val.casefold())
            if key in seen:
                continue
            seen.add(key)
            if _cmp(*key):
                return True
    return False


def pattern_matches(pattern: str, value: str, *, allow: bool = False) -> bool:
    """per-pattern 匹配规则：
    - ``prefix:*`` → 前缀匹配（``git:*`` 匹配 "git status"、不匹配 "github"）。
    - 含 glob 元字符（``*?[``）→ fnmatch（``/etc/**`` 匹配 "/etc/passwd"）。
    - 否则 → 精确相等。
    deny 对路径做 realpath + casefold（宽松命中）；allow 保持原样匹配。
    命令文本不经过这里：deny 与 ask 由 ``holds_for``、allow 由 ``allowed_by`` 逐条命令判断。"""
    pattern = _normalize_text(pattern)
    if allow and _names(pattern, value):
        return True
    if os.name == "nt":
        # The extended-length prefix names the same file; its ``?`` is not
        # a wildcard.
        pattern = _windows_identity(pattern, literal=True)
    parts = [p for p in value.split(_PATH_SEP) if p] if _PATH_SEP in value else [value]
    if allow:
        return all(_match_one(pattern, part, allow=True) for part in parts)
    return any(_match_one(pattern, part, allow=False) for part in parts)
