"""How dangerous a command is in the words of PowerShell, cmd.exe and Git Bash.

``risk_tier`` holds the patterns for POSIX commands. This module reads the
same actions as Windows spells them: a delete of a whole tree
(``Remove-Item -Recurse``, ``rd /s``, ``robocopy /MIR``), formatting a drive, running a
downloaded script (``irm ... | iex``), starting a program as administrator,
and deleting registry keys. The text may be for any shell, so it is read
several times: as PowerShell and the POSIX shells pair quotes, as cmd.exe
does, and without its here-documents. What one reading finds counts. A name
counts only where a command can start, and quoted text only when a shell or
another program that runs text receives it, so a search pattern or a commit
message that names these commands is ordinary text. What ``-EncodedCommand``
holds is read too. The answer does not depend on the system OpenProgram runs
on: a command may run on another computer.
"""
from __future__ import annotations

import base64
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Literal, NamedTuple

from openprogram.runtime.permissions.heredocs import without_heredocs
from openprogram.runtime.permissions.powershell_words import ALIASES, ASCII_PUNCTUATION

Rating = tuple[Literal["high", "critical"], str]

_DELETE = frozenset(ALIASES["rm"])
# Of those, the ones cmd.exe has; it writes a switch as ``/s``, joined on or not.
_CMD_DELETE = frozenset({"rd", "rmdir", "del", "erase"})
_LIST = frozenset({"get-childitem", "gci", "dir", "ls"})
# Programs that name the items a delete after ``|`` receives.
_NAMES_ITEMS = _LIST | {"get-item", "gi", "resolve-path", "rvpa", "echo", "write-output"}
_DISK = frozenset({"format-volume", "clear-disk", "initialize-disk", "remove-partition", "diskpart"})
_DOWNLOAD = frozenset({"irm", "iwr", "invoke-restmethod", "invoke-webrequest", "start-bitstransfer", "curl", "wget"})
_RUN_TEXT = frozenset({"iex", "invoke-expression", "[scriptblock]::create"})
_POWERSHELL = frozenset({"powershell", "pwsh"})
_SHELLS = _POWERSHELL | {"cmd", "bash", "sh", "zsh", "dash", "ksh"}
_START = frozenset({"start-process", "saps", "start", "[diagnostics.process]::start", "[system.diagnostics.process]::start"})
# Programs whose arguments decide what they do.
_READS_ARGUMENTS = _SHELLS | {"wsl", "ssh", "reg", "format", "diskpart", "robocopy"}
# Names that cmd.exe does not know.
_NOT_IN_CMD = (_DELETE | _DISK | _RUN_TEXT) - _CMD_DELETE - {"rm", "diskpart"}
# Programs that run the text they are given as a command.
_RUNS_ARGUMENT = _SHELLS | _RUN_TEXT | _START | {
    "ssh", "eval", "su", "runas", "wsl", "watch", "parallel", "invoke-command", "icm", "schtasks", "wmic", "wt",
    "conhost", "forfiles",
}
# A program or a word of the shell language with a command somewhere after it.
_BEFORE_COMMAND = _POWERSHELL | _START | {
    "cmd", "call", "sudo", "doas", "gsudo", "env", "xargs", "parallel", "nohup", "setsid", "time", "timeout", "nice",
    "ionice", "watch", "command", "builtin", "exec", "ssh", "wsl", "%", "foreach-object", "foreach", "for",
    "get-command", "gcm", "forfiles", "docker", "podman", "kubectl", "winpty", "busybox", "psexec", "psexec64",
    "npx", "if", "then", "elif", "else", "while", "until",
    "do", "!",
}

_CONTINUED_LINE = re.compile(r"[`\\^]\r?\n")
_WORDS = r"""(?P<separator>\|\||[;&|\n])|(?P<bracket>[(){}`])|(?P<assign>=)|(?P<word>(?:\$\{[^{}\s]*\}|[^\s"'(){}`,=;&|<>])+)"""
_IN_COMMENT = re.compile(_WORDS)
_TOKEN = re.compile(
    r"""(?P<comment><\#|(?<![^\s;|&(){}=,])\#)|"(?P<double>[^"]*)"|'(?P<single>[^']*)'|""" + _WORDS)
_TOKEN_OR_HERE_STRING = re.compile(r"""(?P<here>@(['"])\r?(?=\n))|""" + _TOKEN.pattern)
# In cmd.exe ``'`` is an ordinary character, ``;`` a blank, and a string ends with its line.
_CMD_TOKEN = re.compile(
    r"""(?P<double>"[^"\n]*"?)|(?P<separator>\|\||[&|\n])|(?P<bracket>[()])|(?P<word>[^\s"(),=;&|<>]+)""")
# The switch after which a shell takes a command: ``/c``, ``/d/c``, ``-c``, ``-lc``, ``-Command``, ``-enc``.
_TAKES_COMMAND = re.compile(r"(?://?\w(?::\w+)?)*//?[ckr]|-[a-z]{0,3}c|-co\w*|-e(?:n\w*)?", re.IGNORECASE)
# The parameters of Start-Process that hold the program and its arguments.
_PROGRAM_PARAMETER = re.compile(r"-(?:f(?:i(?:l\w*)?)?|a(?:r\w*)?)(?::|$)", re.IGNORECASE)
_CMD_SWITCHES = re.compile(r"(?://?[a-z](?::[\w-]*)?)+", re.IGNORECASE)
_JOINED_SWITCHES = re.compile(r"(?:@?(?:rd|rmdir|del|erase))?(?://?[a-z])+", re.IGNORECASE)
_JOINED_DELETE = re.compile(r"@?(rd|rmdir|del|erase)(/.+)", re.IGNORECASE)
# The switches of a delete after a folder, read backwards: ``C:\/s/q``.
_SWITCHES_AT_END = re.compile(r"(?:[sqfpa]//?)+", re.IGNORECASE)
_DRIVE_TO_FORMAT = re.compile(r"[a-z]:[\\/]?(?://?[a-z]{1,2}(?::[\w-]*)?)*", re.IGNORECASE)
_RECURSE = re.compile(r"-(?:r|re|rec|recu|recur|recurs|recurse|(?=[a-z]*r)[rfivd]{2,6}|-recursive)", re.IGNORECASE)
_SELECTS_ITEMS = re.compile(r"-(?:fi|fil|filt\w*|i\w*|ex\w*)", re.IGNORECASE)
_ENCODED = re.compile(r"[-/](?:ec|e|en|enc|enco|encod|encode|encoded\w*)", re.IGNORECASE)
_AS_ADMINISTRATOR = re.compile(r"(?:-verb?:)?runas", re.IGNORECASE)
_STARTS_PROCESS = re.compile(r"\.shellexecute$|\.verb$|processstartinfo$", re.IGNORECASE)
_DOTNET_DELETE = re.compile(r"\[(?:system\.)?io\.directory\]::delete", re.IGNORECASE)
_DOTNET_DOWNLOAD = re.compile(r"net\.webclient|\.download(?:string|data|file)\b", re.IGNORECASE)

# Every rating needs one of these names in the text, so the rest, such as a
# large file written through a here-document, is not split into words.
_NAMED = re.compile(
    r"(?<![\w-])(?:" + "|".join(sorted(map(
        re.escape, _DELETE | _DISK | _DOWNLOAD | _POWERSHELL | {"format", "reg", "runas", "robocopy"})))
    + r")(?![\w-])|\]::delete|" + _DOTNET_DOWNLOAD.pattern, re.IGNORECASE)

#: ``/MIR`` and ``/PURGE`` delete what the target has and the source has not, ``/MOVE`` deletes the source.
_ROBOCOPY_DELETES = re.compile(r"[/-]{1,2}(?:mir|purge|(?P<source>move))", re.IGNORECASE)

_VARIABLE = re.compile(r"\$\{?(?:env:)?(\w+)\}?|%(\w+)%", re.IGNORECASE)
_FOLDERS = {
    "userprofile": "~", "home": "~", "homepath": "~",
    "homedrive": "c:", "systemdrive": "c:", "systemroot": "c:/windows", "windir": "c:/windows",
}
# What names everything in the folder before it, or that folder itself.
_EVERYTHING = frozenset({"", ".", "*", "**", "*.*", "**.*"})
_WHOLE = re.compile(r"~|[a-z]:(?:/windows|/program files(?: \(x86\))?|/users(?:/[^/]+)?)?")


@dataclass(slots=True)
class _Segment:
    """The words between two ``|``, without their quotes, and what is known of each."""

    words: list[str] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    #: Whether a command can start at the word: after a separator, a bracket or an assignment.
    starts: list[bool] = field(default_factory=list)
    quoted: list[bool] = field(default_factory=list)
    #: The positions of the words that can name the program that runs.
    commands: list[int] = field(default_factory=list)

    def runs(self, programs: frozenset[str]) -> bool:
        return any(self.names[at] in programs for at in self.commands)


def rate(command: str) -> Rating | None:
    """The tier and the reason of a dangerous ``command``, or ``None`` when nothing here applies."""
    command = _CONTINUED_LINE.sub(" ", command)
    # PowerShell reads typographic quotes and dashes as ASCII ones, and its
    # backtick (in cmd.exe the caret) only quotes the character after it.
    plain = re.sub("[`^]", "", command.translate(ASCII_PUNCTUATION))
    seen: set[tuple[str, bool]] = set()
    found = [rating for text in (command, plain) for rating in _ratings(text, depth=0, seen=seen)]
    return next((rating for rating in found if rating[0] == "critical"), found[0] if found else None)


def is_whole_tree(word: str) -> bool:
    """Whether ``word`` names a drive, a home folder or a folder of the system itself, not something in it."""
    path = re.sub(r"^//(?:[?.]/(?!unc/)|(?:[?.]/unc/)?[^/]+/(?=[a-z]\$))", "", word.replace("\\", "/").lower())
    path = re.sub(r"^([a-z])\$", r"\1:", path)
    path = _VARIABLE.sub(lambda found: _FOLDERS.get((found[1] or found[2]).lower(), found[0]), path)
    path = re.sub(r"^c:~", "~", re.sub(r"/+", "/", path))
    path = _without_parents(re.sub(r"^/(?:cygdrive/|mnt/)?([a-z])(?=/|$)", r"\1:", path))
    parts = path.split("/")
    while len(parts) > 1 and parts[-1] in _EVERYTHING:
        parts.pop()
    path = re.sub(r"^([a-z]:)\*{1,2}(?:\.\*)?$", r"\1", "/".join(parts))
    return bool(_WHOLE.fullmatch(path)) or (path == "" and word[:1] in ("/", "\\"))


def _without_parents(path: str) -> str:
    """``path`` with each ``..`` applied. Above a home folder is the drive that holds it."""
    parts = path.split("/")
    if ".." not in parts:
        return path
    names: list[str] = []
    for part in parts:
        if part != "..":
            names.append(part)
        elif len(names) > 1:
            names.pop()
        elif names == ["~"]:
            names = ["c:"]
        elif not names or not re.fullmatch(r"(?:[a-z]:)?", names[0]):
            return path  # A relative path: the folder above is not known here.
    return "/".join(names)


@lru_cache(maxsize=4096)
def _name(word: str) -> str:
    """The program or cmdlet ``word`` names: without its folder or module, and without ``.exe``."""
    if re.match(r"@?cmd(?:\.exe)?/", word, re.IGNORECASE):
        return "cmd"
    return word.replace("\\", "/").rsplit("/", 1)[-1].lstrip("@").lower().removesuffix(".exe").removesuffix(".com")


class _Token(NamedTuple):
    kind: str  # "word", "quoted", "separator", "bracket" or "assign".
    text: str
    start: int
    end: int


def _tokens(script: str) -> Iterator[_Token]:
    """The words and operators of ``script`` as PowerShell and the POSIX shells pair quotes.

    A quote in a comment opens no string, and a here-string of PowerShell ends
    only at a line that begins with ``'@``.
    """
    pattern = _TOKEN_OR_HERE_STRING
    at, comment_ends = 0, True
    while found := pattern.search(script, at):
        kind, start, at = found.lastgroup, found.start(), found.end()
        if kind == "here":
            end = script.find(f"\n{found[2]}@", at)
            if end < 0:
                pattern, at = _TOKEN, start
                continue
            at = end + 3
            yield _Token("quoted", script[found.end():end], start, at)
        elif kind == "comment":
            end = script.find("#>", at) if found["comment"] == "<#" and comment_ends else -1
            comment_ends = comment_ends and (found["comment"] == "#" or end >= 0)
            if end < 0:
                end = script.find("\n", at)
            at = len(script) if end < 0 else end
            yield _Token("word", "#", start, found.end())
            for part in _IN_COMMENT.finditer(script, found.end(), at):
                yield _Token(part.lastgroup or "", part[0], part.start(), part.end())
        elif kind in ("double", "single"):
            yield _Token("quoted", found[kind], start, at)
        else:
            yield _Token(kind or "", found[0], start, at)


def _cmd_tokens(script: str) -> Iterator[_Token]:
    """The words and operators of ``script`` as cmd.exe reads them."""
    for found in _CMD_TOKEN.finditer(script):
        if found.lastgroup == "double":
            yield _Token("quoted", found[0].strip('"'), found.start(), found.end())
        else:
            yield _Token(found.lastgroup or "", found[0], found.start(), found.end())


def _readings(script: str) -> Iterator[tuple[str, list[list[_Segment]]]]:
    """Each text ``script`` can stand for, with its pipelines."""
    outside, bodies = without_heredocs(script)
    texts = [script] if outside == script else [script, outside, *bodies]
    for text in dict.fromkeys(texts):
        yield text, _pipelines(_tokens(text))
        if any(mark in text for mark in "'#\n"):
            yield text, _pipelines(_cmd_tokens(text), _NOT_IN_CMD)
        # After an escaped separator or a substitution ``#`` is part of a word.
        no_comment = re.sub(r"(\\[\s;|&(){}=,]|`[\s;|&(){}=,]|[)}])#", r"\1x", text)
        if no_comment != text:
            yield no_comment, _pipelines(_tokens(no_comment))
        for escape in r"\`^":
            # The character before a quote escapes it, or ends a Windows path.
            unescaped = re.sub(rf"[{re.escape(escape)}]+[\"']", " ", text)
            if unescaped != text:
                yield unescaped, _pipelines(_tokens(unescaped))


def _pipelines(tokens: Iterator[_Token], not_commands: frozenset[str] = frozenset()) -> list[list[_Segment]]:
    """``tokens`` as pipelines of segments, each a list of words."""
    segment = _Segment()
    pipelines = [[segment]]
    pieces: list[str] = []  # The quoted and unquoted parts of the last word.
    starts = True
    end = value_at = -1  # Where the last word ends, and where the value of ``NAME=`` begins.
    for token in tokens:
        quoted = token.kind == "quoted"
        is_text = quoted or token.kind == "word"
        if is_text and token.start == end and not (quoted and len(pieces) == 1 and _JOINED_SWITCHES.fullmatch(pieces[0])):
            pieces.append(token.text)
            segment.quoted[-1] = segment.quoted[-1] or quoted
            end = token.end
            continue
        if len(pieces) > 1:
            segment.words[-1] = "".join(pieces)
        if is_text:
            is_value = token.start == value_at
            pieces = [token.text]
            segment.words.append(token.text)
            segment.starts.append(starts and not is_value)
            segment.quoted.append(quoted)
            starts, value_at, end = is_value, -1, token.end
        elif token.kind != "assign":
            starts, value_at, pieces = True, -1, []
            if token.kind == "separator":
                segment = _Segment()
                if token.text == "|":
                    pipelines[-1].append(segment)
                else:
                    pipelines.append([segment])
        elif segment.words and segment.starts[-1] and not segment.quoted[-1]:
            # ``$x = command`` runs what follows; ``NAME=value command`` runs what follows the value.
            segment.starts[-1] = False
            starts, value_at = True, -1 if segment.words[-1].startswith("$") else token.end
    if len(pieces) > 1:
        segment.words[-1] = "".join(pieces)
    for pipeline in pipelines:
        for segment in pipeline:
            segment.names = [_name(word) for word in segment.words]
            after = False  # Whether a program like ``sudo`` runs what comes next.
            for at, name in enumerate(segment.names):
                # A shell with ``/c`` or ``-Command`` is a command behind any launcher: ``uv run cmd /c rd``.
                shell = name in _SHELLS and not segment.quoted[at] and any(
                    map(_TAKES_COMMAND.fullmatch, segment.words[at + 1:at + 9]))
                if (segment.starts[at] or after or shell) and name not in not_commands:
                    segment.commands.append(at)
                    after = after or name in _BEFORE_COMMAND
                after = after or name in ("exec", "-exec", "-execdir")
    return pipelines


def _ratings(script: str, *, depth: int, seen: set[tuple[str, bool]], output_runs: bool = False) -> list[Rating]:
    """What ``script`` does; ``output_runs`` when what its commands print is run as PowerShell."""
    found: list[Rating] = []
    if (script, output_runs) in seen or not _NAMED.search(re.sub("[\"'`^]", "", script)):
        return found
    seen.add((script, output_runs))
    for reading, pipelines in _readings(script):
        segments = [segment for pipeline in pipelines for segment in pipeline]
        runs_text = output_runs or any(map(_runs_text, segments))
        if runs_text and (any(name in _DOWNLOAD for segment in segments for name in segment.names)
                          or _DOTNET_DOWNLOAD.search(reading)):
            found.append(("critical", "remote script run as PowerShell"))
        if any(_AS_ADMINISTRATOR.fullmatch(word) for segment in segments for word in segment.words) and any(
                segment.runs(_START) or any(map(_STARTS_PROCESS.search, segment.words)) for segment in segments):
            found.append(("high", "privilege escalation (run as administrator)"))
        for pipeline in pipelines:
            found += _pipeline_ratings(pipeline)
            if depth < 4:
                for text in _scripts(pipeline, runs_text):
                    # ``iex "$(irm ...)"`` runs what the command in the string prints.
                    found += _ratings(text, depth=depth + 1, seen=seen, output_runs=runs_text and "$(" in text)
    return found


def _runs_text(segment: _Segment) -> bool:
    """Whether ``segment`` runs a string as PowerShell. ``iex -S mix`` is the Elixir shell."""
    return any(segment.names[at] in _RUN_TEXT and segment.words[at + 1:at + 2] != ["-S"] for at in segment.commands)


def _scripts(pipeline: list[_Segment], runs_text: bool) -> list[str]:
    """The quoted text of ``pipeline`` that a shell or a similar program runs."""
    scripts: list[str] = []
    for segment in reversed(pipeline):
        scripts += _started(segment)
        runner = next((at for at in segment.commands if segment.names[at] in _RUNS_ARGUMENT), len(segment.words))
        scripts += [word for at, word in enumerate(segment.words)
                    if segment.quoted[at] and (runs_text or at > runner) and re.search(r"[\s;|&(]", word)]
        # A shell reads what is piped to it.
        runs_text = runs_text or segment.runs(_SHELLS)
    return scripts


def _started(segment: _Segment) -> list[str]:
    """The command line that ``Start-Process`` or ``start`` in ``segment`` builds.

    ``Start-Process cmd -ArgumentList '/c rd x'`` runs ``cmd /c rd x``.
    """
    start = next((at for at in segment.commands if segment.names[at] in _START), len(segment.words))
    program = next((at for at in range(start + 1, len(segment.words)) if segment.names[at] in _READS_ARGUMENTS), None)
    if program is None:
        return []
    arguments = [_PROGRAM_PARAMETER.sub("", word, count=1) for at, word in enumerate(segment.words)
                 if at > start and at != program]
    return [" ".join([segment.names[program], *filter(None, arguments)])]


def _pipeline_ratings(pipeline: list[_Segment]) -> list[Rating]:
    found: list[Rating] = []
    downloaded = listed = False
    items: list[str] | None = []  # What the segments in front name; None once one of them selects some of it.
    for segment in pipeline:
        words, names = segment.words, segment.names
        if downloaded and segment.runs(_SHELLS):
            found.append(("critical", "remote script pipe to shell"))
        rated: set[str] = set()
        for at in segment.commands:
            name, joined = names[at], _JOINED_DELETE.fullmatch(words[at])
            if joined:
                name = joined[1].lower()
            # The first command of a kind is rated with every word after it.
            kind = "cmd delete" if name in _CMD_DELETE else "delete" if name in _DELETE else name
            if kind in rated:
                continue
            rated.add(kind)
            if name in _DELETE:
                rest = words[at + 1:]
                found += _delete_ratings(name, [joined[2], *rest] if joined else rest, listed, items or [])
            elif name in _DISK or (name == "format" and any(map(_DRIVE_TO_FORMAT.fullmatch, words[at + 1:]))):
                found.append(("critical", "raw filesystem/block write"))
            elif name == "runas" and any(word.startswith("/") for word in words[at + 1:]):
                found.append(("high", "privilege escalation (run as administrator)"))
            elif name == "reg" and "".join(words[at + 1:at + 2]).lower() == "delete":
                found.append(("high", "registry delete"))
            elif name == "robocopy":
                found += _robocopy_ratings(words[at + 1:])
            elif name in _POWERSHELL:
                found += _encoded_ratings(words[at + 1:])
        if any(_DOTNET_DELETE.search(word) for at, word in enumerate(words) if not segment.quoted[at]):
            found.append(("high", "recursive remove"))
        downloaded = downloaded or not _DOWNLOAD.isdisjoint(names) or any(map(_DOTNET_DOWNLOAD.search, words))
        # ``Get-ChildItem -Recurse | Remove-Item`` deletes the tree item by item.
        listed = listed or (not _LIST.isdisjoint(names) and any(map(_recurses, words)))
        if items is not None and words and (names[0] in _NAMES_ITEMS or is_whole_tree(words[0])) \
                and not any(map(_SELECTS_ITEMS.fullmatch, words)):
            items += words
        else:
            items = None
    return found


def _recurses(word: str) -> bool:
    return bool(_RECURSE.fullmatch(word.split(":", 1)[0]))


def _delete_ratings(name: str, rest: list[str], listed: bool, items: list[str]) -> list[Rating]:
    recurses = listed or any(map(_recurses, rest))
    if not recurses and name in _CMD_DELETE:
        targets = []
        for word in rest:
            end = 0 if _CMD_SWITCHES.fullmatch(word) else len(word) - _switches_at_end(word)
            recurses = recurses or bool(re.search(r"/s(?![\w:-])", word[end:], re.IGNORECASE))
            targets.append(word[:end])
        rest = targets
    if not recurses:
        return []
    # PowerShell joins a parameter and its value with a colon: ``-Path:C:\``.
    if any(is_whole_tree(re.sub(r"^-[A-Za-z]+:", "", word)) for word in (*rest, *items) if word):
        return [("critical", "destructive drive/home recursive delete")]
    return [("high", "recursive remove")]


def _robocopy_ratings(rest: list[str]) -> list[Rating]:
    """``robocopy SOURCE TARGET [FILES] [SWITCHES]``, which deletes with three of its switches and lists only with ``/L``."""
    deletes = [found for word in rest if (found := _ROBOCOPY_DELETES.fullmatch(word))]
    if not deletes or any(re.fullmatch(r"[/-]{1,2}l", word, re.IGNORECASE) for word in rest):
        return []
    folders = [word for word in rest if not re.match(r"//?[a-z]+(?::|$)", word, re.IGNORECASE)][:2]
    emptied = {folder for found in deletes for folder in (folders[:1] if found["source"] else folders[1:])}
    if any(map(is_whole_tree, emptied)):
        return [("critical", "destructive drive/home recursive delete")]
    return [("high", "recursive remove")]


def _switches_at_end(word: str) -> int:
    """How many characters of ``word`` are switches joined to a Windows path, as in ``C:\\/s/q``."""
    found = _SWITCHES_AT_END.match(word[::-1])
    # ``build/s`` is a folder; ``build/s/q`` and ``C:\\build/s`` are not.
    return found.end() if found and (found[0].count("/") > 1 or re.search(r"[:\\]", word)) else 0


def _encoded_ratings(arguments: list[str]) -> list[Rating]:
    """What the script after ``-EncodedCommand`` does; one that cannot be read is high-risk."""
    for at, word in enumerate(arguments):
        if _ENCODED.fullmatch(word):
            text = "".join(arguments[at + 1:at + 2]).rstrip("=")
            try:
                script = base64.b64decode(text + "=" * (-len(text) % 4), validate=True).decode("utf-16-le")
            except ValueError:
                script = ""
            if not script.strip():
                return [("high", "encoded PowerShell command that cannot be read")]
            rating = rate(script)
            return [rating] if rating else []
    return []


__all__ = ["is_whole_tree", "rate"]
