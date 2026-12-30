"""What a command text runs: for certain (``commands``), and at most (``every_command``).

For certain, a text is taken apart only when all of it is in a small grammar: words, quoted
strings, ``$NAME``, the separators ``&& || ; | &`` and the line end, output
redirections. The grammar lists what is understood, never what is dangerous:
a text with anything else in it (a substitution, a here-document, a loop, a
script block, syntax nobody thought of) is not known, and then only a rule for
the exact whole text allows it. The text is read as the shell gets it, nothing
is normalized.

Design: docs/reference/design/runtime/security/permission-decision.html#commands
"""
from __future__ import annotations

import base64
import re
import shlex
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import NamedTuple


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
    #: Whether the command runs asynchronously in the background (POSIX ``&``).
    background: bool = False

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
        out.append(Command(
            shell, tuple(words), tuple(literal), start, text[begin:stop].strip(),
            tuple(writes), fed, background=(shell == "posix" and sign == "&"),
        ))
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


# -- what a text may run ---------------------------------------------------------
#
# The other direction, for deny and ask rules, the danger rating and the limit on
# deletes: it may find a command too many, never one too few. A command behind a
# wrapper, in a nested shell, in a substitution or in a here-document is found; a
# text that holds commands is read in each shell that may get it. What cannot be
# read stands in the result as such.

SHELLS = ("posix", "powershell", "cmd")


class Word(NamedTuple):
    """One word as its program gets it, without the quotes."""

    text: str
    #: The word without what the shell puts something else in place of: a variable, a substitution.
    fixed: str
    quoted: bool = False


@dataclass(frozen=True, eq=False)
class MayRun:
    """One command a text may run."""

    shell: str
    words: tuple[Word, ...]
    #: The command as written; empty for one found behind another.
    source: str = ""
    #: The commands before it in its pipeline, the nearest ones.
    fed: tuple[MayRun, ...] = ()
    #: The texts it reads as its input: here-documents, here-strings.
    given: list[str] = field(default_factory=list)
    #: The files its output is redirected to.
    writes: tuple[str, ...] = ()
    #: Why something here could not be read; such an entry has no words, nor has a redirection without a command.
    unread: str = ""

    @property
    def name(self) -> str:
        return program(self.words[0].fixed) if self.words else ""

    @property
    def line(self) -> str:
        return " ".join(word.text for word in self.words)

    @property
    def unknown(self) -> bool:
        """Whether the text does not say which program it starts."""
        if self.shell != "posix" and self.name in ("&", ".") and len(self.words) > 1:
            return not self.words[1].fixed and not self.words[1].text.startswith("{")
        return self.shell != "powershell" and bool(self.words and self.words[0].text) and not self.words[0].fixed


@lru_cache(maxsize=4096)
def program(word: str) -> str:
    """The name a program is known by: no folder, no suffix, lower case."""
    name = word.replace("\\", "/").rsplit("/", 1)[-1].strip("@\r").lower()
    return re.sub(r"(?<=.)\.(?:exe|cmd|bat|com|ps1)$", "", name)


#: What PowerShell reads as ``'``, ``"`` and ``-``.
_ASCII_PUNCTUATION = str.maketrans("\u2018\u2019\u201a\u201b\u201c\u201d\u201e\u2013\u2014\u2015", "''''\"\"\"---")
_ESCAPE = {"posix": "\\", "powershell": "`", "cmd": "^"}
_QUOTES = {"posix": "'\"", "powershell": "'\"", "cmd": '"'}
#: The characters of a word, and of a double-quoted string, that need no second look.
_PLAIN = {"posix": re.compile(r"[^ \t\n\\'\"`$;|&()<>]+"),
          "powershell": re.compile(r"[^ \t\v\f\r\n\u0085\u00a0`'\"$@;|&(){}<>,=]+"),
          "cmd": re.compile(r"[^ \t\v\f\r\n^\"%,;=()<>&|]+")}
#: Others that stand for themselves inside a word.
_LITERAL = {"posix": "$", "powershell": "$@", "cmd": "%,;="}
_PLAIN_IN_STRING = {"posix": re.compile(r'[^"\\$`]+'), "powershell": re.compile(r'[^"$`]+'), "cmd": re.compile(r'[^"%\n]+')}
_BLANKS = {"posix": re.compile(r"(?:[ \t]|\\\n)+"), "powershell": re.compile(r"(?:[ \t\v\f\u0085\u00a0,]|`\r?\n)+"),
           "cmd": re.compile(r"(?:[ \t\v\f\r]|\^\r?\n)+")}
_COMMENT = {"posix": re.compile(r"#[^\n]*"), "powershell": re.compile(r"#[^\r\n]*|<#[\s\S]*?(?:#>|\Z)"), "cmd": re.compile(_NEVER)}
_INTO_OR_FROM = {"posix": re.compile(r"\d*<<<|\d*<<-?|\d*(?:<>|>>|>\||>&|<&)|&>>?|\d*[<>](?!\()"),
                 "powershell": re.compile(r"[\d*]?>>?(?:&\d)?|<"),
                 "cmd": re.compile(r"\d?(?:>>?|<)(?:&\d)?")}
_SEPARATOR = {"posix": re.compile(r"&&|\|\||\|&|[;|&\n()]"), "powershell": re.compile(r"&&|\|\||[;|&\r\n)}]"),
              "cmd": re.compile(r"&&|\|\||[|&\n()]")}
_EXPANSION = {"posix": re.compile(r"\$(?:\w+|[?$!#@*-])"),
              "powershell": re.compile(r"\$(?:(?:\w+:)?\w+|[$?^]|\{[^{}]*\})"),
              "cmd": re.compile(r"%[^%\s]+%|%%?\w")}
_SINGLE, _DOUBLED = re.compile(r"[^']*"), re.compile(r"(?:[^']|'')*")
_BACKQUOTED = re.compile(r"`((?:[^`\\]|\\.)*)", re.DOTALL)
_LINE_END = re.compile(r"[ \t]*\r?\n")
_SPLAT = re.compile(r"@\w+")
_ANSI_STRING = re.compile(r"\$'((?:[^'\\]|\\.)*)", re.DOTALL)
_LEVELS = 40
_TOO_DEEP = "commands inside commands, too deep to be read"


class _Reader:
    """The commands of one text as one shell separates them."""

    def __init__(self, text: str, shell: str, level: int = 0) -> None:
        self.source, self.shell, self.level = text, shell, level
        self.text = text.translate(_ASCII_PUNCTUATION) if shell == "powershell" else text
        self.found: list[MayRun] = []
        self.awaited: list[tuple[Word, bool, list[str]]] = []  # The here-documents whose bodies follow the line.

    def commands(self, at: int = 0, close: str = "", fed: tuple[MayRun, ...] = ()) -> int:
        """Read from ``at`` to ``close``; return the position after it."""
        text, shell = self.text, self.shell
        words: list[Word] = []
        given: list[str] = []
        writes: list[str] = []
        feeding, first, begin = fed, at, len(self.found)
        groups: list[int] = []  # Where the commands of each open parenthesis begin.
        cases = 0
        target = ""

        def end(sign: str) -> None:
            nonlocal words, given, writes, feeding, begin, cases, target
            if writes and not words:
                self.found.append(MayRun(shell, (), writes=tuple(writes)))
            if words:
                self.found.append(MayRun(shell, tuple(words), self.source[first:at].strip(), feeding, given, tuple(writes)))
                starts = next((word.text for word in words if word.text not in _KEYWORDS), "")
                cases += (starts == "case") - (starts == "esac")
                if words[0].text in ("}", "done", "fi", "esac"):
                    begin = 0  # What the block prints comes from the commands before.
            if sign in ("|", "|&"):
                feeding = (*feeding, *self.found[max(begin, len(self.found) - 16):])[-16:]
            elif words or sign not in ("\n", "\r", "("):
                feeding = fed
            words, given, writes, target, begin = [], [], [], "", len(self.found)

        while at < len(text):
            if found := _BLANKS[shell].match(text, at) or _COMMENT[shell].match(text, at):
                at = found.end()
            elif found := _INTO_OR_FROM[shell].match(text, at):
                target, at = "" if shell != "posix" and "&" in found[0] else found[0], found.end()
            elif shell == "powershell" and not words and text[at] == "&" and text[at + 1:at + 2] != "&":
                words, first, at = [Word("&", "&")], at, at + 1
            elif shell == "cmd" and not words and text[at] in ",;=@":
                at += 1
            elif shell == "posix" and close == "}" and not words and text[at] == "}":
                end("}")
                return at + 1
            elif shell == "posix" and text.startswith("((", at):
                before = len(self.found)
                end("(")
                at = self.arithmetic(at + 1)
                begin = before
            elif (found := _SEPARATOR[shell].match(text, at)) and not (
                    shell == "cmd" and found[0] == "(" and words and words[0].text.lstrip("@").lower() not in _CMD_BLOCKS):
                sign = found[0]
                end(sign)
                at = found.end()
                if sign == "(":
                    groups.append(begin)
                elif sign == close and not groups and not cases:
                    return at
                elif sign == ")" and groups:
                    begin = groups.pop()
                elif sign == "\n":
                    at = self.bodies(at)
            else:
                if not words:
                    first = at
                word, at = self.word(at, not words, feeding)
                if target.lstrip("0123456789") == "<<<":
                    given.append(word.text)
                elif "<<" in target:
                    self.awaited.append((word, target.endswith("-"), given))
                elif not target:
                    words.append(word)
                elif ">" in target and word.text.lower() not in _NOWHERE.values() and not (
                        target.endswith("&") and re.fullmatch(r"\d*-?", word.text)):
                    writes.append(word.text)
                target = ""
        end("")
        return at

    def nested(self, at: int, close: str, fed: tuple[MayRun, ...] = ()) -> int:
        """Read the commands of a substitution or a block; past the last level they are read as part of what is around them."""
        if self.level >= _LEVELS:
            self.found.append(MayRun(self.shell, (), unread=_TOO_DEEP))
            return at
        self.level += 1
        at = self.commands(at, close, fed)
        self.level -= 1
        return at

    def arithmetic(self, at: int) -> int:
        """Read what is in ``((``; there ``<<`` shifts and begins no here-document."""
        awaited = len(self.awaited)
        at = self.nested(at, ")")
        if self.text.endswith("))", 0, at):
            del self.awaited[awaited:]
        return at

    def word(self, at: int, starts: bool, fed: tuple[MayRun, ...]) -> tuple[Word, int]:
        """The word at ``at`` and where it ends. ``starts`` says that it is the first of its command."""
        text, shell, first = self.text, self.shell, at
        found = _PLAIN[shell].match(text, at)
        if found and text[found.end():found.end() + 1] in ("", " ", "\n"):
            return Word(found[0], found[0]), found.end()
        value: list[str] = []
        fixed: list[str] = []
        quoted = False
        while at < len(text):
            char, part, after = text[at], "", at
            if found := _PLAIN[shell].match(text, at):
                part, after = found[0], found.end()
            elif char == _ESCAPE[shell]:
                part, after = text[at + 1:at + 2], at + 2
                if shell != "posix" and text.startswith("\r\n", at + 1):
                    part, after = "", at + 3
                part = "" if part == "\n" else part
            elif shell == "powershell" and value == ["@"] and char in "'\"" and _LINE_END.match(text, at + 1):
                stop = text.find(f"\n{char}@", at)
                stop = len(text) if stop < 0 else stop
                value, fixed, quoted, at = [text[at + 1:stop]], [text[at + 1:stop]], True, stop + 3
                continue
            elif char in _QUOTES[shell]:
                (part, known, _), at = self.string(at, char)
                value.append(part)
                fixed.append(known)
                quoted = True
                continue
            elif shell == "posix" and char == "$" and text[at + 1:at + 2] == '"':
                after = at + 1
            elif shell == "posix" and (found := _ANSI_STRING.match(text, at)):
                part, after, quoted = re.sub(r"\\(.)", r"\1", found[1], flags=re.DOTALL), found.end() + 1, True
            elif shell == "powershell" and at == first and (found := _SPLAT.match(text, at)):
                value.append(found[0])
                at = found.end()
                continue
            elif (after := self.expansion(at, fed)) > at:
                value.append(text[at:after])
                at = after
                continue
            elif shell == "powershell" and char == "=":
                if at > first and text[first] in "$[":
                    break  # ``$x=command``
                part, after = char, at + 1
            elif at == first or char in ("%" if starts and shell == "cmd" else _LITERAL[shell]):
                part, after = char, at + 1
            else:
                break
            value.append(part)
            fixed.append(part)
            at = after
            if shell == "powershell" and char == "=" and "".join(value) in ("=", "+="):
                break
        return Word("".join(value), "".join(fixed), quoted), at

    def string(self, at: int, quote: str) -> tuple[Word, int]:
        """The string whose quote stands at ``at``, and where it ends. Without a quote it is a whole here-document."""
        text, shell = self.text, self.shell
        at += 1
        if quote == "'":
            found = (_DOUBLED if shell == "powershell" else _SINGLE).match(text, at)
            part = found[0].replace("''", "'")  # Only PowerShell doubles one.
            return Word(part, part, True), found.end() + 1
        value: list[str] = []
        fixed: list[str] = []
        while at < len(text):
            char, after = text[at], at
            if found := _PLAIN_IN_STRING[shell].match(text, at):
                part, after = found[0], found.end()
            elif char == quote and not (shell == "powershell" and text.startswith(quote * 2, at)):
                at += 1
                break
            elif char == quote:
                part, after = char, at + 2
            elif shell == "cmd" and char == "\n":
                break
            elif char == _ESCAPE[shell]:
                part, after = text[at + 1:at + 2], at + 2
                if shell == "posix" and part not in ("\\", "$", "`", '"', "\n"):
                    part = "\\" + part
                part = "" if part == "\n" else part
            elif (after := self.expansion(at, quoted=True)) > at:
                value.append(text[at:after])
                at = after
                continue
            else:
                part, after = char, at + 1
            value.append(part)
            fixed.append(part)
            at = after
        return Word("".join(value), "".join(fixed), True), at

    def expansion(self, at: int, fed: tuple[MayRun, ...] = (), *, quoted: bool = False) -> int:
        """The position after the variable, the substitution or the block at ``at``; ``at`` itself when there is none."""
        text, shell = self.text, self.shell
        if found := _EXPANSION[shell].match(text, at):
            return found.end()
        if shell == "powershell":
            bracket = at + (text[at] in "$@")
            if text[bracket:bracket + 1] in ("(", "{") and (text[at] != "$" or text[bracket] == "("):
                return self.nested(bracket + 1, ")" if text[bracket] == "(" else "}", fed)
        elif shell == "posix":
            if text.startswith("$((", at):
                return self.arithmetic(at + 2)
            if text[at:at + 2] in ("$(", "<(", ">("):
                return self.nested(at + 2, ")")
            if found := _BACKQUOTED.match(text, at):
                inner = _Reader(re.sub(r'\\([`\\$"])' if quoted else r"\\([`\\$])", r"\1", found[1]), shell, self.level)
                inner.nested(0, "")
                self.found += inner.found
                return found.end() + 1
            if text.startswith("${", at):
                if text[at + 2:at + 3] in (" ", "\t", "\n", "|"):
                    return self.nested(at + 3, "}")
                return self.parameter(at + 2, quoted)
        return at

    def parameter(self, at: int, quoted: bool) -> int:
        """The position after ``${name...}``, whose text may hold substitutions of its own."""
        text = self.text
        self.level += 1
        while at < len(text) and text[at] != "}":
            if text[at] == '"' or (text[at] == "'" and not quoted):
                at = self.string(at, text[at])[1]
            elif text[at] in "$`<>" and self.level < _LEVELS:
                at = max(self.expansion(at, quoted=quoted), at + 1)
            else:
                at += 2 if text[at] == "\\" else 1
        self.level -= 1
        return at + 1

    def bodies(self, at: int) -> int:
        """Pass over the here-documents that begin at ``at``. One without its last line goes on to the end."""
        for mark, tabs, given in self.awaited:
            found = re.compile(("^\t*" if tabs else "^") + re.escape(mark.text) + "$", re.MULTILINE).search(self.text, at)
            given.append(self.text[at:found.start() if found else len(self.text)])
            if not mark.quoted:
                inner = _Reader(given[-1], self.shell, self.level)
                inner.string(-1, "")
                self.found += inner.found
            at = found.end() + 1 if found else len(self.text)
        self.awaited = []
        return at


#: Words of the shell languages with a command after them.
_KEYWORDS = frozenset("{ } ! if then elif else while until do coproc".split())
_CMD_BLOCKS = frozenset("if for else do in".split())
#: Programs that run the command after their switches, with the switches that take a value.
_WRAPPERS = {
    "env": "-u --unset -C --chdir --argv0", "exec": "-a", "nice": "-n --adjustment", "ionice": "-c -n",
    "timeout": "-k -s --signal --kill-after", "sudo": "-u -g -p -C -h -r -t -U", "doas": "-u", "gsudo": "-u",
    "xargs": "-I -i -n -P -L -l -d -E -s -a", "stdbuf": "-i -o -e", "wsl": "-d --distribution -u --user --cd",
    **dict.fromkeys("command builtin nohup setsid time call winpty busybox".split(), ""),
}
_OWN_SHELL = {**dict.fromkeys("sh bash zsh dash ksh fish".split(), "posix"), "powershell": "powershell", "pwsh": "powershell", "cmd": "cmd"}
#: Programs that run a quoted argument as a command line.
_RUN_AN_ARGUMENT = frozenset("""ssh su runas wsl watch parallel invoke-command icm schtasks wmic wt conhost forfiles docker podman kubectl
    trap tmux screen hyperfine concurrently psexec psexec64""".split())
#: Programs whose arguments are text or names, never a command.
_CARRY_TEXT = frozenset("""echo printf write-output write-host git gh man rg grep egrep fgrep findstr select-string sls which where whereis type
    cat ls dir get-command gcm npm pnpm yarn rem set-content add-content out-file""".split())
#: PowerShell's own parameters that take a value; a parameter may be abbreviated.
_POWERSHELL_VALUED = ("configurationname", "custompipename", "executionpolicy", "ep", "inputformat", "outputformat", "psconsolefile",
                      "settingsfile", "version", "windowstyle", "workingdirectory", "wd")
_ASSIGNED = re.compile(r"[A-Za-z_]\w*(?:\[[^\]]*\])?\+?=")
_JOINED_SWITCHES = re.compile(r"@?(cmd|rd|rmdir|del|erase)(?:\.exe)?([/,;=].*)", re.IGNORECASE | re.DOTALL)
_COMPARISONS = frozenset("== equ neq lss leq gtr geq".split())


#: In front of what PowerShell runs as a text or a script.
_CALLED = (Word("&", "&"),)


def carries_text(command: MayRun) -> bool:
    """Whether no argument of ``command`` can be a command. ``#`` begins the comment of another shell."""
    return command.name in _CARRY_TEXT or command.name.startswith("#")


def _behind(command: MayRun) -> tuple[list[MayRun], list[tuple[str, str]]]:
    """The commands ``command`` starts, and the texts it hands to a shell, each with that shell."""
    words, shell, name = command.words, command.shell, command.name
    first, rest = words[0], words[1:]

    def starts(*words: Word) -> list[MayRun]:
        return [replace(command, words=words, source="")] if words else []

    if shell == "posix":
        if not first.fixed and not first.quoted or _ASSIGNED.match(first.text):
            return starts(*rest), []  # An expansion may leave nothing.
        if braces := re.fullmatch(r"([^{}]*)\{([^{}]*,[^{}]*)\}([^{}]*)", first.fixed):
            made = [braces[1] + part + braces[3] for part in braces[2].split(",")]
            return starts(*(Word(part, part) for part in made if part), *rest), []
    elif shell == "powershell" and len(rest) > 1 and rest[0].text in ("=", "+=") and first.text[:1] in ("$", "["):
        return starts(*rest[1:]), []
    elif shell == "cmd" and first.text[:1] in ("'", "`", ",", ";", "=", "@"):  # ``for /f %i in ('command')``, ``call =command``
        bare = [Word(word.text.strip("'`,;=@"), word.fixed.strip("'`,;=@"), word.quoted) for word in words]
        return starts(*bare) if bare[0].text else starts(*bare[1:]), []
    if not first.quoted and (joined := _JOINED_SWITCHES.fullmatch(first.text)):
        return starts(Word(joined[1], joined[1]), Word(joined[2], joined[2]), *rest), []
    if name == "if" and shell == "cmd":
        return starts(*_after_condition(rest)), []
    if first.text in _KEYWORDS or name in ("&", ".") and shell == "powershell":
        return starts(*rest), []
    if name == "function":
        return starts(*rest[1:]), []
    if name in ("eval", "iex", "invoke-expression") and (name == "eval") == (shell == "posix"):
        script = " ".join(word.text for word in rest if word.text != "--")
        hidden = shell != "posix" and any(word.text != word.fixed for word in rest)
        return starts(*_CALLED, Word(script, "")) if hidden else [], [(script, shell), *_piped(command, shell)]
    if name in _OWN_SHELL:
        return _shell_script(command, _OWN_SHELL[name])
    found: list[MayRun] = []
    scripts: list[tuple[str, str]] = []
    if name in _WRAPPERS:
        if name == "env" and (at := next((at for at, word in enumerate(rest) if word.text in ("-S", "--split-string")), None)) is not None:
            scripts.append((" ".join(word.text for word in rest[at + 1:]), shell))
        found += starts(*_after_switches(name, rest))
    elif name == "start":
        found += starts(*_after_start(rest))
        if rest and rest[0].quoted:  # A title. Without its quotes it reads like a program.
            found += starts(*_after_start(rest[1:]))
    elif name == "find":
        begins = [at + 1 for at, word in enumerate(rest) if word.text in ("-exec", "-execdir", "-ok", "-okdir")]
        for at, after in zip(begins, [*begins[1:], len(rest)]):
            found += starts(*rest[at:after])
    if name in ("start-process", "saps") or (name == "start" and shell == "powershell"):
        scripts.append((_process_line(rest), "cmd"))
    if name in _RUN_AN_ARGUMENT:
        texts = [*(word.text for word in rest if word.quoted and " " in word.text), *command.given]
        scripts += [(text, other) for text in texts for other in SHELLS]
    if not carries_text(command):  # ``uv run cmd /c x``: a shell behind any other program.
        for at in {program(word.fixed): at for at, word in reversed([*enumerate(rest)]) if not word.quoted and program(word.fixed) in _OWN_SHELL}.values():
            found += starts(*rest[at:])
    return found, scripts


def _piped(command: MayRun, shell: str) -> list[tuple[str, str]]:
    """The texts a shell reads as its input."""
    texts = [*command.given]
    for item in command.fed:
        texts += item.given
        if item.words and item.words[0].quoted:
            texts.append(item.words[0].text)
        elif item.name in ("echo", "printf", "write-output"):
            texts.append(" ".join(word.text for word in item.words[1:]))
    return [(text, shell) for text in texts]


def _shell_script(command: MayRun, shell: str) -> tuple[list[MayRun], list[tuple[str, str]]]:
    """What ``bash -c``, ``cmd /c`` or ``powershell -Command`` runs, and what the shell reads from a pipe."""
    rest = command.words[1:]
    scripts = _piped(command, shell)
    texts = [word.text for word in rest]
    at = 0
    if shell == "cmd":
        for at, text in enumerate(texts):
            # Git Bash passes ``//c`` on as ``/c``. Switches may be joined, and ``/r`` is another name of ``/c``.
            if found := re.fullmatch(r"(?://?\w(?::\w+)?)*?//?[ckr](.*)", text, re.IGNORECASE | re.DOTALL):
                return [], [*scripts, (" ".join([found[1], *texts[at + 1:]]).strip(), shell)]
        return [], scripts
    if shell == "posix":
        while at < len(texts) and texts[at][:1] in ("-", "+") and texts[at] != "--":
            at += 1
            if re.fullmatch(r"-\w*c", texts[at - 1]):
                scripts += [(text, shell) for text in [text for text in texts[at:] if text != "--"][:1]]
                break
            at += texts[at - 1] in ("-o", "+o", "-O", "+O", "--rcfile", "--init-file")
        return [], scripts
    while at < len(texts):
        name = texts[at].lower().lstrip("-/")
        if name == texts[at].lower() or (name and "command".startswith(name)):
            taken = rest[at + (name != texts[at].lower()):]
            return [MayRun(shell, (*_CALLED, *taken))] if taken and not taken[0].fixed else [], [*scripts, (" ".join(word.text for word in taken), shell)]
        at += 1
        if name == "ec" or (name and "encodedcommand".startswith(name)):
            raw = "".join(texts[at:at + 1]).rstrip("=")
            try:
                script = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True).decode("utf-16-le")
            except ValueError:
                script = ""
            if script.strip():
                return [], [*scripts, (script, shell)]
            return [MayRun(shell, (), unread="encoded PowerShell command that cannot be read")], scripts
        if name and "file".startswith(name):
            break
        at += any(valued.startswith(name) for valued in _POWERSHELL_VALUED) if name else 0
    return [], scripts


def _after_switches(name: str, words: tuple[Word, ...]) -> tuple[Word, ...]:
    """What a wrapper runs: ``words`` after its own options and the assignments in front of the program."""
    valued = _WRAPPERS[name].split()
    at = 0
    while at < len(words) and (words[at].text.startswith("-") or _ASSIGNED.match(words[at].text)):
        at += 1 + (words[at].text in valued)
        if words[at - 1].text == "--":
            break
    return words[at + (name == "timeout"):]


def _after_start(words: tuple[Word, ...]) -> tuple[Word, ...]:
    """``words`` after the empty title and the switches ``start`` reads before a program."""
    at = 0
    while at < len(words) and re.match(r"$|-|//?(?:\w+$|d(?:[a-z]:|[.%]))", words[at].text, re.IGNORECASE):
        at += 1 + bool(re.fullmatch(r"//?(?:d|node|affinity)", words[at].text, re.IGNORECASE))
    return words[at:]


def _process_line(words: tuple[Word, ...]) -> str:
    """The command line ``Start-Process`` builds: ``Start-Process cmd -ArgumentList '/c rd x'`` runs ``cmd /c rd x``."""
    named = next((at + 1 for at, word in enumerate(words) if re.fullmatch(r"-f(?:i\w*)?:?", word.text, re.IGNORECASE)), None)
    given = [at for at, word in enumerate(words) if word.quoted or not word.text.startswith("-")]
    at = named if named in given else next(iter(given), None)
    return " ".join(words[item].text for item in ([at] if at is not None else []) + [item for item in given if item != at])


def _after_condition(words: tuple[Word, ...]) -> tuple[Word, ...]:
    """The command of ``if [/i] [not] CONDITION command`` in ``cmd``."""
    texts = [word.text.lower() for word in words]
    at = 0
    while texts[at:at + 1] and texts[at] in ("/i", "not"):
        at += 1
    test, following = (*texts[at:at + 2], "", "")[:2]
    if test in ("exist", "defined", "errorlevel", "cmdextversion") or following in _COMPARISONS:
        return words[at + 2 + (following in _COMPARISONS):]
    return words[at + 1 + (following.startswith("==") or test.endswith("==")):]


@lru_cache(maxsize=32)
def every_command(text: str, shells: tuple[str, ...]) -> tuple[MayRun, ...]:
    """Every command ``text`` may run in one of ``shells``, in the order of the text."""
    found: list[MayRun] = []
    held: dict[tuple[str, str], None] = {}  # The texts that variables hold.
    queue = [(text, shell) for shell in shells]
    seen = set(queue)
    left = 24 * len(text) + 20_000
    for number, (script, shell) in enumerate(queue, 1):
        left -= len(script)
        if left < 0:
            found.append(MayRun(shell, (), unread=_TOO_DEEP))
            break
        reader = _Reader(script, shell)
        reader.commands()
        pending = [(command, 0) for command in reversed(reader.found)]
        while pending:
            command, layer = pending.pop()
            found.append(command)
            if layer > _LEVELS:
                found.append(MayRun(shell, (), unread=_TOO_DEEP))
            elif command.words:
                inner, scripts = _behind(command)
                pending += [(item, layer + 1) for item in reversed(inner)]
                queue += [item for item in dict.fromkeys(scripts) if item not in seen and item[0].strip()]
                seen.update(scripts)
                word = command.words[0]
                if word.quoted and " " in word.text and (shell == "powershell" or _ASSIGNED.match(word.text)):
                    held[word.text if shell == "powershell" else word.text.partition("=")[2], shell] = None
        if number == len(queue) and held and any(command.unknown for command in found):
            queue += [item for item in held if item not in seen]
            seen.update(held)
            held.clear()
    return tuple(found)


__all__ = ["Command", "MayRun", "SHELLS", "Word", "carries_text", "commands", "every_command", "program"]
