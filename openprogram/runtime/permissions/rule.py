"""权限规则字符串的解析、序列化、匹配。

见 docs/reference/design/runtime/security/sandbox-architecture.html。

规则字符串语法：
    ToolName                 整工具（per-tool）。例：bash / write_file
    ToolName(content)        命令级（per-pattern）。例：bash(git:*) / read_file(/etc/**)

content 内的 ``(`` ``)`` ``\\`` 需转义（``\\( \\) \\\\``），因为它们是语法定界符。
parse_rule / rule_to_string 互为对偶。
"""
from __future__ import annotations

import base64
import fnmatch
import json
import logging
import os
import re
import shlex
import unicodedata
import urllib.parse
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Optional

from openprogram.host._platform.filesystem import drive_path
from openprogram.runtime.permissions import command_acts, command_text, powershell_words, tool_profiles
from openprogram.runtime.permissions.heredocs import without_heredocs

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class PermissionRuleValue:
    tool_name: str
    pattern: Optional[str] = None   # None = per-tool；非 None = per-pattern


_SHELL_TOOLS = {"bash", "exec", "shell"}
_COMPLEX_SHELL_PREFIX = "\x1fcomplex-shell:"
# On Windows the value also carries other readings of the command, each after
# this separator: the program by the name a rule knows it by (``git`` for
# ``C:\Git\cmd\git.exe``) and, where commands run in PowerShell, the command
# lowered to POSIX words (``powershell_words``).
_POWERSHELL_READING = "\x1d"
# The reading of a command ``powershell_words`` cannot read that may still
# delete, move or copy files: a deny rule for those reads it as ask.
_POWERSHELL_UNKNOWN = "\x1fpowershell-unknown"
_ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_ASSIGNMENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
_RESOLUTION_ENV = frozenset({
    "PATH",
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH",
})
_ENV_NO_ARG = {"-i", "--ignore-environment", "-0", "--null"}
_ENV_WITH_ARG = {"-u", "--unset", "-C", "--chdir", "--argv0"}
_SHELL_OPERATORS = {";", "&", "&&", "|", "||", "(", ")", "<", ">", "<<", ">>"}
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


# What Windows finds a program without: ``git`` starts ``git.exe``.
_PROGRAM_SUFFIXES = (".exe", ".cmd", ".bat", ".com", ".ps1")


def _program_name(word: str) -> str:
    """The name a rule knows the program ``word`` by: no folder, and on Windows no suffix."""
    name = os.path.basename(word)
    if os.name == "nt":
        stem, suffix = os.path.splitext(name)
        if stem and suffix.lower() in _PROGRAM_SUFFIXES:
            return stem
    return name


def _windows_program(word: str) -> str:
    """``word`` without its suffix; a path in the one spelling Windows uses."""
    folder = os.path.dirname(word)
    if not folder:
        return _program_name(word)
    return os.path.join(os.path.normpath(drive_path(folder)), _program_name(word))


# A rule may name a path with blanks without quotes; it ends at its suffix.
_RULE_PROGRAM_RE = re.compile(
    r"""(['"])(?P<quoted>.+?)\1(?=\s|$)|(?P<path>\S*[\\/].*?\.(?:exe|cmd|bat|com|ps1))(?=\s|$)|(?P<word>\S+)""",
    re.IGNORECASE,
)


def _windows_rule_command(text: str) -> str:
    """A rule's command with its program spelled as :func:`_windows_program` spells it."""
    found = _RULE_PROGRAM_RE.match(text)
    if found is None:
        return text
    return _windows_program(found["quoted"] or found["path"] or found["word"]) + text[found.end():]


def _shell_tokens(command: str, *, quotes: str = "'\"", escape: str = "\\") -> tuple[list[str], bool]:
    """Return normalized shell tokens and whether shell interpretation is complex."""
    complex_syntax = "\n" in command or "\r" in command or "`" in command
    try:
        lexer = shlex.shlex(
            command, posix=True, punctuation_chars="();<>|&",
        )
        lexer.whitespace_split = True
        lexer.commenters = ""
        lexer.quotes, lexer.escape = quotes, escape
        tokens = list(lexer)
    except ValueError:
        return [], True
    if any(
        token in _SHELL_OPERATORS
        or "$" in token
        or any(char in token for char in "*?[")
        or token.startswith("~")
        or token.startswith("#")
        for token in tokens
    ):
        complex_syntax = True
    return tokens, complex_syntax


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


def _canonical_shell(command: object, shell: str | None = None) -> str:
    """The value deny and ask rules compare for ``command``.

    ``shell`` is ``"powershell"`` or ``"cmd"`` for a command another program
    runs in that shell. Without it the command runs where OpenProgram's own
    commands do.
    """
    normalized = _normalize_text(command).strip()
    tokens, complex_syntax = _shell_tokens(normalized)
    powershell = shell is not None or "powershell" in _own_shells()
    if powershell and not complex_syntax:
        # A backslash quotes nothing in these shells: ``echo C:\\x\\; rm x`` is two commands.
        complex_syntax = _shell_tokens(normalized, escape="")[1]
    if shell == "cmd" and not complex_syntax:
        complex_syntax = _shell_tokens(normalized, quotes='"', escape="")[1]
    if complex_syntax or not tokens:
        base = _COMPLEX_SHELL_PREFIX + normalized
    else:
        base = shlex.join(tokens)
    if not normalized:
        return base
    extra: list[str] = []
    nested: list[str] = []
    unread = False
    if os.name == "nt":
        nested = _shell_deny_candidates(normalized)
        if tokens and not complex_syntax:
            extra.append(shlex.join([_program_name(tokens[0]), *tokens[1:]]))
            if any(_names_windows_program(command) for command in nested):
                # A complex command is taken apart while it is matched.
                extra += nested
    if shell == "cmd":
        scripts = _windows_inline_scripts("cmd", ["/c", normalized])
        unread = _POWERSHELL_UNKNOWN in scripts
        extra += [_COMPLEX_SHELL_PREFIX + text for text in scripts if text != _POWERSHELL_UNKNOWN]
    if powershell:
        for text in _powershell_texts(normalized):
            if text != normalized:
                extra.append(_COMPLEX_SHELL_PREFIX + text)
                if os.name == "nt":
                    nested = [*nested, *_shell_deny_candidates(text)]
        readings = powershell_words.posix_readings(normalized)
        for argv in readings or ():
            extra += [shlex.join(argv), shlex.join([_program_name(argv[0]), *argv[1:]])]
        unread = unread or (readings is None and powershell_words.may_run(normalized))
    extra = [text for text in extra if text != _POWERSHELL_UNKNOWN]
    if unread or _POWERSHELL_UNKNOWN in nested:
        extra.append(_POWERSHELL_UNKNOWN)
    return base + "".join(_POWERSHELL_READING + text for text in dict.fromkeys(extra) if text != base)


def _powershell_texts(script: str) -> list[str]:
    """``script`` for the POSIX reading.

    In PowerShell a backslash separates folders and quotes nothing, and a
    brace opens or closes a block of commands. A quote after a backtick opens
    no string, except where the backtick itself stands in single quotes; so
    the script is read with such quotes and without them.
    """
    text = script.replace("\\", "/").replace("{", ";").replace("}", ";")
    return list(dict.fromkeys((text, re.sub("`(.)", lambda found: "" if found[1] in "'\"" else found[0], text))))


def _cmd_scripts(script: str) -> list[str]:
    """``script`` for ``cmd.exe`` without its escape ``^``; a quote after one opens no string."""
    script = re.sub(r"\^\r?\n", " ", script)
    unescaped = re.sub(r'"[^"\n]*"?|\^.', lambda found: "" if found[0] == '^"' else found[0], script)
    # ``@`` before a command only turns its echo off.
    return list(dict.fromkeys(
        re.sub(r"(^|[&|(])\s*@+", r"\1", text.replace("^", "")) for text in (script, unescaped)))


def _split_readings(value: str) -> tuple[str, list[str]]:
    """The command as written, and its other readings for deny and ask."""
    if _POWERSHELL_READING not in value:
        return value, []
    base, *readings = value.split(_POWERSHELL_READING)
    return base, readings


def unread_powershell_targets(pattern: str, value: str) -> bool:
    """Whether a deny or ask rule ``pattern`` must ask about a PowerShell command it cannot read.

    True when the command could not be lowered yet may delete, move or copy
    (``powershell_words.may_run``), and the rule names one of those programs.
    A rule with no such program leaves the command alone, so an owner who
    wrote no delete rule is asked nothing new.
    """
    if not value.endswith(_POWERSHELL_READING + _POWERSHELL_UNKNOWN):
        return False
    words = _normalize_text(pattern).replace(":*", " ").split()
    return bool(words) and powershell_words.targets(words[0])


def _assignment_name(token: str) -> str | None:
    if _ASSIGNMENT_RE.fullmatch(token):
        return token.split("=", 1)[0]
    return None


def _effective_shell_command(value: str) -> str | None:
    """Remove transparent assignments and ``env`` wrapping for prefix rules."""
    if value.startswith(_COMPLEX_SHELL_PREFIX):
        return None
    try:
        tokens = shlex.split(value, posix=True)
    except ValueError:
        return None
    while tokens and _assignment_name(tokens[0]) is not None:
        tokens.pop(0)
    if not tokens or tokens[0] != "env":
        return shlex.join(tokens) if tokens else None

    tokens.pop(0)
    while tokens:
        token = tokens[0]
        if token == "--":
            tokens.pop(0)
            break
        if _assignment_name(token) is not None or token in _ENV_NO_ARG \
                or token.startswith("--unset=") \
                or token.startswith("--chdir=") \
                or token.startswith("--argv0="):
            tokens.pop(0)
            continue
        if token in _ENV_WITH_ARG:
            if len(tokens) < 2:
                return None
            del tokens[:2]
            continue
        if token == "-S" or token.startswith("--split-string="):
            return None
        if token.startswith("-"):
            return None
        break
    return shlex.join(tokens) if tokens else None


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


def parse_command(tool_name: str, args: dict, *, shell: str | None = None) -> Optional[str]:
    """把工具参数归约成一个可比字符串（per-pattern 匹配用）。
    - bash / exec / shell → normalized args["command"]
    - 路径工具 → realpath(args["path"] 或 file_path)
    - apply_patch → patch 文本里每个目标文件的 realpath
    - 其余工具 → canonical JSON，避免精确批准退化成整工具批准。

    ``shell`` 是外部 Agent 的命令实际运行的 shell（见 ``_canonical_shell``）。"""
    if not isinstance(args, dict):
        return None
    low = tool_name.lower()
    if is_command(tool_name, args, shell):
        cmd = args.get("command")
        return _canonical_shell(cmd, shell) if cmd is not None else None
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


# -- commands and allow rules ----------------------------------------------------

def _commands(args: dict, shell: str | None = None) -> list[command_text.Command] | None:
    """What a call's command text runs for certain, in every shell it may run in; ``None`` when that is not known."""
    text = str(args.get("command") or "")
    read = [command_text.commands(text, name) for name in ((shell,) if shell else _own_shells())]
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


def _reads(args: dict):
    """The test whether a command of the call only reads. Nothing counts as reading in a folder outside the working directory."""
    folder = args.get("workdir")
    inside = not folder or command_acts.stays_inside(str(folder))
    return lambda command: inside and command_acts.only_reads(command)


def command_only_reads(args: dict) -> bool:
    """Whether every command of a call's text only reads."""
    commands = _commands(args)
    return bool(commands) and all(map(_reads(args), commands))


def files_read(args: dict) -> Iterator[str]:
    """The files the reading commands of a call's text name."""
    return command_acts.files_read(_commands(args) or (), str(args.get("workdir") or ""))


def allowed_by(allow: Iterable[str], args: dict, shell: str | None = None) -> list[str]:
    """The allow rules under which a command call runs: every command of its text
    only reads or is covered by one. Empty when a command still asks."""
    patterns = {raw: parse_rule(raw).pattern for raw in allow}
    text = str(args.get("command") or "").strip()
    whole = next((raw for raw, pattern in patterns.items() if pattern in (None, "*") or _names(pattern, text)), None)
    if whole is not None:
        return [whole]
    used: dict[str, None] = {}
    commands = _commands(args, shell) if patterns else None
    reads = _reads(args)
    for command in commands or ():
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
        reads = _reads(args)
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


def _marks_in_comments(text: str) -> frozenset[int]:
    """Where a quote or a backslash stands in a comment of ``text`` and so quotes nothing.

    A ``#`` begins a comment only at the start of a word. An escaped blank or
    separator (``a\\;#``) and the end of a substitution (``$(b)#``) are part
    of a word; an escaped line break is nothing at all.
    """
    if "#" not in text:
        return frozenset()
    marks: set[int] = set()
    quote = ""
    in_comment = in_backticks = False
    word_starts = True
    parens: list[bool] = []  # For each open one, whether what it encloses is part of a word.
    i = 0
    while i < len(text):
        ch = text[i]
        if in_comment:
            if ch in "'\"\\":
                marks.add(i)
            elif ch == "\n" or (ch == "`" and in_backticks):
                in_comment = False
                word_starts = ch == "\n"
                in_backticks = in_backticks and ch != "`"
        elif ch == "\\" and quote != "'":
            word_starts = word_starts and text[i + 1:i + 2] == "\n"
            i += 1
        elif quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote, word_starts = ch, False
        elif ch == "#" and word_starts:
            in_comment = True
        elif ch == "(":
            parens.append(text[max(0, i - 1):i] in ("$", "<", ">"))
            word_starts = True
        elif ch == ")":
            word_starts = not (parens and parens.pop())
        elif ch == "`":
            in_backticks = word_starts = not in_backticks
        else:
            word_starts = ch in " \t\n;|&"
        i += 1
    return frozenset(marks)


def _quote_readings(text: str) -> list[frozenset[int]]:
    """The marks to pass over in each reading of ``text`` for a deny or ask rule.

    Another shell can see a comment elsewhere than :func:`_marks_in_comments`
    does: a lone carriage return ends a line in PowerShell and is part of a
    word in bash. The text is therefore also read so, and as if it had no
    comment, so that a misjudged ``#`` hides no command.
    """
    return list(dict.fromkeys(
        (_marks_in_comments(text), _marks_in_comments(text.replace("\r", "\n")), frozenset())))


def _extract_substitutions(text: str) -> list[str]:
    """Return inner strings of ``$(...)`` and `` `...` `` outside single quotes."""
    found: dict[str, None] = {}

    def visit(part: str) -> None:
        for marks in _quote_readings(part):
            for inner in _substitutions(part, marks):
                if inner not in found:
                    found[inner] = None
                    visit(inner)

    visit(text)
    return list(found)


def _substitutions(text: str, marks: frozenset[int]) -> list[str]:
    """The outermost substitutions of ``text``; the characters at ``marks`` quote nothing."""
    found: list[str] = []
    i = 0
    n = len(text)
    in_single = False
    in_double = False
    while i < n:
        ch = text[i]
        if i in marks and not in_single and not in_double:
            i += 1
            continue
        if ch == "\\" and not in_single and i + 1 < n:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single:
            if ch == "$" and i + 1 < n and text[i + 1] == "(":
                depth = 1
                j = i + 2
                s_q = False
                d_q = False
                while j < n and depth > 0:
                    c = text[j]
                    if c == "\\" and not s_q and j + 1 < n:
                        j += 2
                        continue
                    if c == "'" and not d_q:
                        s_q = not s_q
                    elif c == '"' and not s_q:
                        d_q = not d_q
                    elif not s_q and not d_q:
                        if c == "(":
                            depth += 1
                        elif c == ")":
                            depth -= 1
                    j += 1
                if depth == 0:
                    inner = text[i + 2:j - 1]
                    if inner.strip():
                        found.append(inner)
                    i = j
                    continue
            if ch == "`":
                j = i + 1
                while j < n:
                    if text[j] == "\\" and j + 1 < n:
                        j += 2
                        continue
                    if text[j] == "`":
                        break
                    j += 1
                if j < n:
                    inner = text[i + 1:j]
                    if inner.strip():
                        found.append(inner)
                    i = j + 1
                    continue
        i += 1
    return found


def _split_shell_statements(command: str) -> list[str]:
    """Quote-aware statement splitter for deny/ask matching across ``&& || ; | & \\n ( )``."""
    return list(dict.fromkeys(
        statement for marks in _quote_readings(command) for statement in _statements(command, marks)))


def _statements(command: str, marks: frozenset[int]) -> list[str]:
    """The statements of ``command``; the characters at ``marks`` quote nothing."""
    out: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(command)

    def _flush() -> None:
        segment = "".join(buf).strip()
        buf.clear()
        if segment:
            out.append(segment)

    while i < n:
        ch = command[i]
        if i in marks and not in_single and not in_double:
            buf.append(ch)
            i += 1
            continue
        if ch == "\\" and not in_single and i + 1 < n:
            buf.append(command[i:i + 2])
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if command[i:i + 2] in ("&&", "||", "|&"):
                _flush()
                i += 2
                continue
            if ch in (";", "|", "&", "\n", "\r", "(", ")"):
                _flush()
                i += 1
                continue
        buf.append(ch)
        i += 1
    _flush()
    return out


_WRAPPER_FLAGS_WITH_ARG: dict[str, set[str]] = {
    "env": _ENV_WITH_ARG,
    "exec": {"-a"},
    "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n"},
    "timeout": {"-k", "-s", "--signal", "--kill-after"},
    "sudo": {"-u", "-g", "-p", "-C", "-h", "-r", "-t", "-U"},
    "xargs": {"-I", "-i", "-n", "-P", "-L", "-l", "-d", "-E", "-s", "-a"},
}
_WRAPPER_COMMANDS = frozenset({
    "env", "command", "exec", "nohup", "time", "nice", "ionice",
    "timeout", "sudo", "xargs",
})
# Programs that run the command after them and that only Windows has.
_WINDOWS_WRAPPER_COMMANDS = frozenset({"start", "winpty", "call"})


def _names_windows_program(command: str) -> bool:
    """Whether ``command`` starts a program by its file name or folder, or starts another command."""
    word = command.split(" ", 1)[0]
    name = _program_name(word)
    return name != word or name.lower() in {"cmd", *_POWERSHELL_PROGRAMS, *_WINDOWS_WRAPPER_COMMANDS}


_START_SWITCHES_WITH_ARG = frozenset({"d", "node", "affinity"})
# Words of the shell language that stand before a command.
_SHELL_KEYWORDS = frozenset({"{", "!", "if", "then", "elif", "else", "while", "until", "do"})


def _without_start_switches(words: list[str]) -> list[str]:
    """``words`` after the empty title and the switches ``start`` reads before a program."""
    while words:
        switch = re.fullmatch(r"//?(\w+)", words[0])
        if switch:
            words = words[2 if switch[1].lower() in _START_SWITCHES_WITH_ARG else 1:]
        elif not words[0] or words[0].startswith("-") or re.match(r"//?d(?:[a-z]:|[.%])", words[0], re.IGNORECASE):
            words = words[1:]
        else:
            break
    return words


def _after_start_title(tokens: list[str]) -> list[str]:
    """The command of ``start "Title" program``, which reads like ``start program argument`` without its quotes."""
    if os.name != "nt" or not tokens or _program_name(tokens[0]).lower() != "start":
        return []
    return _without_start_switches(_without_start_switches(tokens[1:])[1:])


def _strip_single_wrapper(tokens: list[str]) -> list[str] | None:
    """Strip one leading wrapper or env-assignment layer, returning remaining tokens or None."""
    if not tokens:
        return None
    if _assignment_name(tokens[0]) is not None:
        rest = list(tokens)
        while rest and _assignment_name(rest[0]) is not None:
            rest.pop(0)
        return rest or None
    cmd_name = _program_name(tokens[0]).lower()
    rest = tokens[1:]
    if tokens[0] in _SHELL_KEYWORDS:
        return rest or None
    if os.name == "nt" and cmd_name in _WINDOWS_WRAPPER_COMMANDS:
        return _without_start_switches(rest) or None
    if cmd_name not in _WRAPPER_COMMANDS:
        return None
    with_arg = _WRAPPER_FLAGS_WITH_ARG.get(cmd_name, set())
    if cmd_name == "env":
        if rest and rest[0] == "-S":
            return rest[1:] or None
    while rest:
        tok = rest[0]
        if tok == "--":
            rest.pop(0)
            break
        if _assignment_name(tok) is not None:
            rest.pop(0)
            continue
        if tok.startswith("--") and "=" in tok:
            rest.pop(0)
            continue
        if tok in with_arg:
            del rest[:2]
            continue
        if tok.startswith("-") and len(tok) > 1:
            rest.pop(0)
            continue
        break
    if cmd_name == "timeout" and rest:
        # timeout <duration> <command...>
        rest = rest[1:]
    return rest or None


_SHELL_EVALUATORS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "fish"})
_POWERSHELL_PROGRAMS = frozenset({"powershell", "pwsh"})
# PowerShell's own parameters that take a value; a parameter may be abbreviated.
_POWERSHELL_VALUED = (
    "configurationname", "custompipename", "executionpolicy", "ep", "inputformat", "outputformat",
    "psconsolefile", "settingsfile", "version", "windowstyle", "workingdirectory", "wd",
)


def _windows_inline_scripts(cmd_name: str, rest: list[str]) -> list[str]:
    """The commands ``cmd /c`` or ``powershell -Command`` runs, with ``/`` between folders.

    Neither reads a backslash as quoting, as the POSIX reading of the result does.
    ``_POWERSHELL_UNKNOWN`` stands among them for a script that cannot be read
    and may delete, move or copy files.
    """
    script = ""
    if cmd_name == "cmd":
        scripts: list[str] = []
        for index, word in enumerate(rest):
            # Git Bash passes ``//c`` on as ``/c``. Switches may be joined
            # (``/d/c``), and ``/r`` is another name of ``/c``.
            found = re.fullmatch(r"(?://?\w(?::\w+)?)*?//?[ckr](.*)", word, re.IGNORECASE | re.DOTALL)
            if found:
                scripts = _cmd_scripts(" ".join([found[1], *rest[index + 1:]]))
                break
        texts: list[str] = []
        unread = False
        for script in filter(str.strip, scripts):
            lowered, unknown = powershell_words.cmd_readings(script)
            texts += [script.replace("\\", "/"), *(shlex.join(argv) for argv in lowered)]
            unread = unread or unknown
        return [*dict.fromkeys(texts), *([_POWERSHELL_UNKNOWN] if unread else [])]
    index = 0
    while index < len(rest):
        word = rest[index].lower()
        name = word.lstrip("-/")
        if name == word:
            script = " ".join(rest[index:])
            break
        index += 1
        if name and "command".startswith(name):
            script = " ".join(rest[index:])
            break
        if name == "ec" or (name and "encodedcommand".startswith(name)):
            try:
                script = base64.b64decode(" ".join(rest[index:index + 1])).decode("utf-16-le")
            except ValueError:
                pass
            break
        if name and "file".startswith(name):
            break
        if any(valued.startswith(name) for valued in _POWERSHELL_VALUED):
            index += 1
    if not script.strip():
        return []
    script_texts = _powershell_texts(script)
    readings = powershell_words.posix_readings(script)
    if readings is None:
        return [*script_texts, _POWERSHELL_UNKNOWN] if powershell_words.may_run(script) else script_texts
    return [*script_texts, *(shlex.join(argv) for argv in readings)]


def _extract_inline_shell_scripts(tokens: list[str]) -> list[str]:
    """Return inner command strings from ``eval`` or ``sh/bash -c`` invocations."""
    if not tokens:
        return []
    cmd_name = _program_name(tokens[0]).lower()
    if os.name == "nt" and (cmd_name == "cmd" or cmd_name in _POWERSHELL_PROGRAMS):
        return _windows_inline_scripts(cmd_name, tokens[1:])
    if cmd_name == "eval":
        rest = tokens[1:]
        if rest and rest[0] == "--":
            rest = rest[1:]
        script = " ".join(rest).strip()
        return [script] if script else []
    if cmd_name not in _SHELL_EVALUATORS:
        return []
    rest = tokens[1:]
    i = 0
    saw_c = False
    while i < len(rest):
        tok = rest[i]
        if tok == "--":
            i += 1
            break
        if tok in ("-o", "+o", "-O", "+O"):
            i += 2
            continue
        if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
            saw_c = True
            i += 1
            if i < len(rest) and rest[i] == "--":
                i += 1
            break
        if tok.startswith("-") or tok.startswith("+"):
            i += 1
            continue
        break
    if saw_c and i < len(rest) and rest[i].strip():
        return [rest[i]]
    return []


def _unwrap_segment_candidates(segment: str) -> tuple[list[str], list[str]]:
    """Emit (candidate command forms, nested inline shell scripts) for deny/ask."""
    candidates: list[str] = []
    nested_scripts: list[str] = []
    seen: set[str] = set()

    def _add(parts: list[str]) -> None:
        names = [os.path.basename(parts[0])]
        if os.name == "nt":
            names += [_program_name(parts[0]), _windows_program(parts[0])]
        for name in [parts[0], *filter(None, names)]:
            joined = " ".join([name, *parts[1:]]).strip()
            if joined and joined not in seen:
                seen.add(joined)
                candidates.append(joined)

    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        tokens = segment.split()
    if not tokens:
        return candidates, nested_scripts

    pending = [tokens]
    for _ in range(16):
        if not pending:
            break
        cur = pending.pop(0)
        _add(cur)
        nested_scripts.extend(_extract_inline_shell_scripts(cur))
        pending += filter(None, (_strip_single_wrapper(cur), _after_start_title(cur)))
    return candidates, nested_scripts


def _shell_deny_candidates(value: str) -> list[str]:
    """All normalized command segments extracted from ``value`` for deny/ask matching."""
    raw = value[len(_COMPLEX_SHELL_PREFIX):] if value.startswith(_COMPLEX_SHELL_PREFIX) else value
    queue = [raw, *_extract_substitutions(raw)]
    processed: set[str] = set()
    candidates: list[str] = []
    seen: set[str] = set()
    idx = 0
    while idx < len(queue) and len(processed) < 64:
        item = queue[idx]
        idx += 1
        if item in processed:
            continue
        processed.add(item)
        if item == _POWERSHELL_UNKNOWN:
            candidates.append(item)
            continue
        queue.append(without_heredocs(item)[0])
        for stmt in _split_shell_statements(item):
            seg_cands, nested = _unwrap_segment_candidates(stmt)
            for cand in seg_cands:
                if cand not in seen:
                    seen.add(cand)
                    candidates.append(cand)
            for script in nested:
                if script not in processed:
                    queue.append(script)
                    for sub in _extract_substitutions(script):
                        if sub not in processed:
                            queue.append(sub)
    return candidates


def nested_commands(command: str) -> list[str]:
    """Each command ``command`` runs, without the wrappers and shells around it."""
    normalized = _normalize_text(command).strip()
    texts = dict.fromkeys((normalized, *_powershell_texts(normalized)))
    return [found for text in texts for found in _shell_deny_candidates(text) if found != _POWERSHELL_UNKNOWN]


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


def _match_one(pattern: str, value: str, *, allow: bool) -> bool:
    if pattern[:7].lower() == "domain:":
        return _domain_matches(pattern, value)

    if pattern.endswith(":*"):
        prefix = pattern[:-2]
        if allow:
            return value == prefix or value.startswith(prefix + " ")
        attached = prefix.endswith(("/", "=", "~"))
        candidate = _effective_shell_command(value)
        if candidate is not None and (
            candidate == prefix
            or candidate.startswith(prefix + " ")
            or (attached and candidate.startswith(prefix))
        ):
            return True
        wanted = prefix.casefold()
        named = _windows_rule_command(prefix).casefold() if os.name == "nt" else wanted
        for seg in _shell_deny_candidates(value):
            low_seg = seg.casefold()
            for start in {wanted, named}:
                if (
                    low_seg == start
                    or low_seg.startswith(start + " ")
                    or (attached and low_seg.startswith(start))
                ):
                    return True
        # A value that is not a command (``app grandma's notes``, ``app notes & co``)
        # may not survive shell parsing or come back quoted; deny and ask also
        # read it as words. This only widens them: a parsed command that failed
        # starts with a marker no rule names.
        text = value.casefold()
        return text == wanted or text.startswith(wanted + " ") or (attached and text.startswith(wanted))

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
    if os.name == "nt" and re.match(r"[^\\/\s]+\.(?:exe|cmd|bat|com|ps1)\s", pattern, re.IGNORECASE):
        spellings.append(_windows_rule_command(pattern))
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
    if value.startswith(_COMPLEX_SHELL_PREFIX):
        raw_complex = value[len(_COMPLEX_SHELL_PREFIX):]
        deny_inputs = [*deny_inputs, raw_complex, *_shell_deny_candidates(value)]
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
    命令文本的 allow 规则由 ``allowed_by`` 逐条命令判断，不经过这里。"""
    pattern = _normalize_text(pattern)
    if allow and _names(pattern, value):
        return True
    value, readings = _split_readings(value)
    if not allow and readings:
        # Only a command has readings, so the rule names a program first.
        named = {pattern, _windows_rule_command(pattern)} if os.name == "nt" else {pattern}
        if any(
            pattern_matches(spelled, reading)
            for reading in readings if reading != _POWERSHELL_UNKNOWN for spelled in named
        ):
            return True
    if os.name == "nt":
        # The extended-length prefix names the same file; its ``?`` is not
        # a wildcard.
        pattern = _windows_identity(pattern, literal=True)
    parts = [p for p in value.split(_PATH_SEP) if p] if _PATH_SEP in value else [value]
    if allow:
        return all(_match_one(pattern, part, allow=True) for part in parts)
    return any(_match_one(pattern, part, allow=False) for part in parts)
