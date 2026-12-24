"""What a command text runs, for certain.

A text is taken apart only when all of it is in a small grammar: words, quoted
strings, ``$NAME``, the separators ``&& || ; | &`` and the line end, output
redirections. The grammar lists what is understood, never what is dangerous:
a text with anything else in it (a substitution, a here-document, a loop, a
script block, syntax nobody thought of) is not known, and then only a rule for
the exact whole text allows it. The text is read as the shell gets it, nothing
is normalized.

Design: docs/reference/design/runtime/security/permission-decision.html#commands
"""
from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Command:
    """One command of a text."""

    shell: str  # "posix", "powershell" or "cmd"
    #: Its words, assignments in front of the program included.
    argv: tuple[str, ...]
    #: For each word, whether it is exactly what the program gets: no variable, no wildcard.
    literal: tuple[bool, ...]
    #: The index of the program; the words before it are assignments.
    start: int
    source: str
    #: The files its output is redirected to.
    writes: tuple[str, ...] = ()
    #: Whether it reads what the command before it prints.
    fed: bool = False
    #: The text of the pipeline it is part of.
    pipeline: str = ""

    @property
    def name(self) -> str:
        """The program; PowerShell and ``cmd`` know it in either case."""
        name = self.argv[self.start]
        return name if self.shell == "posix" else name.lower()

    @property
    def text(self) -> str:
        """What an exact rule holds: the words when each is literal, else the command as written."""
        return shlex.join(self.argv) if all(self.literal) and not self.writes else self.source


def _pieces(var: str, bare: str, single: str, double: str) -> re.Pattern[str]:
    return re.compile(f"(?P<var>{var})|(?P<bare>{bare})|(?P<single>{single})|(?P<double>{double})")


_NEVER = r"(?!)"
_VARIABLE = r"\$\w+|\$\{\w+\}"
#: What a word is made of, and what ends a command.
_GRAMMAR = {
    "posix": (_pieces(_VARIABLE,
                      # A ``#`` inside a word begins no comment.
                      r"(?:[\w@%+=:,./^\[\]*?~!{}-]|\\[^\n]|(?<=[\w./-])#)+",
                      r"'[^']*'",
                      r'"(?:[^"$`\\]|\\[\s\S]|\$(?![({\[])|\$\{\w+\})*"'),
              re.compile(r"&&|\|\||\|(?!&)|;(?!;)|&(?!>)|\n")),
    # A typographic quote ends a string in PowerShell too; a doubled one stands for itself.
    "powershell": (_pieces(_VARIABLE, r"[\w+=:./\\*?~-]+",
                           "'[^'\u2018\u2019\u201a\u201b]*'(?!')",
                           '"(?:[^"$`\u201c\u201d\u201e]|\\$(?![({]))*"(?!")'),
                   re.compile(r"&&|\|\||\||;|\r?\n")),
    "cmd": (_pieces(_NEVER, r"(?:[\w+:./\\*?~'-]|(?<=\w)=)+", _NEVER, r'"[^"%!^\n]*"(?!")'),
            re.compile(r"&&|\|\||\||&|\n")),
}
_REDIRECT = re.compile(r"(?:[0-9]?>&[0-9])(?=[\s;|&]|$)|(?:[12&]?>>?)[ \t]*(?![>&|(])")
#: Where output is dropped.
_NOWHERE = {"posix": "/dev/null", "powershell": "$null", "cmd": "nul"}
_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\+?=")
#: Words of the shell languages in front of which or after which a command stands.
_RESERVED = frozenset("""! { } [[ case coproc do done elif else esac fi for function if in select then time until while
    foreach switch filter trap try data param begin process end return throw exit using class rem""".split())


def commands(text: str, shell: str) -> list[Command] | None:
    """The commands ``text`` runs in ``shell``, or ``None`` when any of it is outside the grammar."""
    piece, end = _GRAMMAR[shell]
    out: list[Command] = []
    words: list[str] = []
    literal: list[bool] = []
    writes: list[str] = []
    start = begin = at = 0  # ``start`` counts the assignments, ``begin`` is where the command's source begins.
    target = fed = False  # Whether the next word is a redirection's file, and whether the command follows a pipe.

    def close(stop: int, sign: str) -> bool:
        nonlocal words, literal, writes, start, fed
        if not words:
            return sign in ("", "\n", "\r\n") and not writes and not fed
        if start == len(words) or not literal[start] or words[start].lower() in _RESERVED \
                or (shell != "powershell" and "=" in words[start]):
            return False
        out.append(Command(shell, tuple(words), tuple(literal), start, text[begin:stop].strip(), tuple(writes), fed))
        words, literal, writes, start, fed = [], [], [], 0, sign == "|"
        return True

    while at < len(text):
        if text[at] in " \t":
            at += 1
        elif found := end.match(text, at):
            if target or not close(at, found[0]):
                return None
            at = begin = found.end()
        elif found := _REDIRECT.match(text, at):
            if target:
                return None
            target, at = "&" not in found[0][1:], found.end()
        else:
            first = at
            value, exact, at = _word(text, at, piece, shell)
            if at == first:
                return None
            if target:
                if text[first:at].lower() != _NOWHERE[shell]:
                    writes.append(value)
                target = False
                continue
            if shell == "posix" and start == len(words) and _ASSIGNMENT.match(text, first):
                start += 1
            words.append(value)
            literal.append(exact)
    if target or not close(len(text), ""):
        return None
    return _with_pipelines(out)


def _word(text: str, at: int, piece: re.Pattern[str], shell: str) -> tuple[str, bool, int]:
    """The word at ``at``: its value, whether that is exact, and where it ends (``at`` when none is understood)."""
    first, value, exact = at, [], True
    while found := piece.match(text, at):
        kind, part = found.lastgroup, found[0]
        if shell == "powershell" and at > first and text[first] in "'\"":
            return "", False, first  # What follows a string there is an argument of its own.
        if kind == "bare":
            if re.search(r"[*?\[~{]", re.sub(r"\\.", "", part) if shell == "posix" else part):
                exact = False
            if shell == "posix":
                part = re.sub(r"\\(.)", r"\1", part)
        elif kind == "var":
            exact = False
        else:
            part = part[1:-1]
            if kind == "double" and shell != "cmd" and "$" in re.sub(r"\\.", "", part):
                exact = False
            if kind == "double" and shell == "posix":
                part = re.sub(r'\\([\\"$`])', r"\1", part.replace("\\\n", ""))
            if shell != "posix" and re.search(r"^-|[,@%=]", part):
                exact = False  # Without the quotes, which ``text`` leaves out, it means something else.
        value.append(part)
        at = found.end()
    return "".join(value), exact, at


def _with_pipelines(found: list[Command]) -> list[Command]:
    done: list[Command] = []
    run: list[Command] = []
    for item in [*found, None]:
        if run and (item is None or not item.fed):
            whole = " | ".join(part.source for part in run)
            done += [replace(part, pipeline=whole) for part in run]
            run = []
        if item is not None:
            run.append(item)
    return done


__all__ = ["Command", "commands"]
