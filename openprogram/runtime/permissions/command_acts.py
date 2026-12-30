"""What programs do: which only read, which a yes covers by name, and which delete or endanger.

A program that is not listed as reading asks. That list names what is accepted,
because programs take shortened options (``git log --outpu=x`` writes ``x``) and
no list of refused ones is complete. The table of dangerous programs is the one
place for the danger rating and for the limit on deletes.
"""
from __future__ import annotations

import glob
import os
import re
import shlex
from collections.abc import Iterable, Iterator
from dataclasses import replace
from functools import lru_cache
from typing import NamedTuple

from openprogram.host._platform.filesystem import drive_path
from openprogram.runtime.permissions.command_text import SHELLS, Command, MayRun, carries_text, every_command, program

#: Programs with no option that writes a file or starts a program: what opens files, and what does not.
_OPEN = frozenset("ls dir cat type head tail wc grep stat cut du cmp".split())
_TELL = frozenset("cd pwd echo basename dirname realpath true which whoami df".split())
#: The same of PowerShell, whose names mean other programs elsewhere.
_POWERSHELL_OPEN = frozenset("get-childitem gci get-content gc get-item select-string".split())
_POWERSHELL_TELL = frozenset("get-location write-output write-host".split())
_GIT_READS = frozenset("status diff log show rev-parse ls-files blame describe shortlog merge-base".split())
#: Programs that do have such options, with those a reading call may use.
_OPTIONS = {
    "git": re.compile(
        r"-(?:\d+|[bnpswMCU]\d*|u(?:no|all|normal)?|[GLS].*|-|-(?:oneline|stat|shortstat|numstat|name-only|name-status"
        r"|cached|staged|graph|all|short|porcelain(?:=v[12])?|branch|check|patch|no-patch|no-color|no-pager|no-ext-diff"
        r"|decorate|abbrev-ref|show-toplevel|is-inside-work-tree|git-dir|verify|others|exclude-standard"
        r"|follow|first-parent|no-merges|(?:format|pretty|since|until|author|grep|max-count|diff-filter|unified)=.*))",
        re.DOTALL),
    "rg": re.compile(
        r"-(?:[nilcwvFSuUopqsxLH0-9]*(?:[gteABCm].*)?|-|-(?:files|hidden|no-ignore|json|count|line-number|ignore-case"
        r"|files-with-matches|multiline|(?:glob|type|max-count|context)=.*))", re.DOTALL),
}
#: Naming a share of another computer signs in there.
_NETWORK_PATH = re.compile(r"(?:^|=|^-\w|^-\w+:|::)[\\/]{2}[^\\/\s]")
#: What stands in front of a file in one word: an option, a revision.
_BEFORE_A_FILE = re.compile(r"--?[\w-]+[=:]|[^/\\:]{2,}:")
#: Kept by name, since the same work comes with other arguments each time. Programs whose
#: arguments decide what code runs (``npm install``, ``make``, ``git fetch``) are not here.
_BY_NAME = re.compile(
    r"(?:mkdir|touch|pytest|git (?:add|commit)|(?:npm|pnpm|yarn) test|npm run \w[\w:.-]*|(?:python3?|py) -m (?:pytest|unittest)"
    r"|cargo (?:build|test|check)|go (?:build|test|vet))(?= |$)")


def only_reads(command: Command) -> bool:
    """Whether a command writes nothing, starts nothing and reaches no other computer."""
    words = command.argv[1:]
    if command.start or command.writes or command.background or any(map(_NETWORK_PATH.search, words)):
        return False
    if any(not exact and re.search(r"(?<!\$)\{", word) for word, exact in zip(words, command.literal[1:])):
        return False  # Braces make other words of this one.
    if command.name == "cd":
        return len(words) == 1 and command.literal[1] and not words[0].startswith("-")
    if _opens_files(command) or command.name in _TELL or (command.shell == "powershell" and command.name in _POWERSHELL_TELL):
        return command.name not in _OPTIONS or _options_accepted(command)
    return False


def _opens_files(command: Command | MayRun) -> bool:
    return command.name in _OPEN or command.name in _OPTIONS or (
        command.shell == "powershell" and command.name in _POWERSHELL_OPEN)


def _options_accepted(command: Command) -> bool:
    words, exact = command.argv[1:], command.literal[1:]
    if command.name == "git":
        if not words or words[0] not in _GIT_READS:
            return False
        words, exact = words[1:], exact[1:]
    accepted = _OPTIONS[command.name]
    return all(
        (not word.startswith("-") or accepted.fullmatch(word))
        # A variable or a wildcard may turn into an option.
        and (known or not re.search(r"^[*?\[]|\$", word))
        for word, known in zip(words, exact))


def stays_inside(folders: Iterable[str]) -> bool:
    """Whether ``folders``, entered one after the other, lie in the conversation's working directory and
    in no repository below it. Another repository, also one kept among the files of this one, names in
    its own configuration programs that ``git status`` starts."""
    from openprogram.runtime.permissions.policy import _files_are_remote
    base = folder = os.path.realpath(_working_directory())
    for entered in folders:
        at = folder = os.path.realpath(os.path.join(folder, drive_path(entered)))
        while at != base:
            if at == os.path.dirname(at) or _files_are_remote() or os.path.lexists(os.path.join(at, ".git")) \
                    or os.path.isfile(os.path.join(at, "HEAD")):
                return False
            at = os.path.dirname(at)
    return True


def _working_directory() -> str:
    from openprogram.state.worktree.context import current_worktree_path
    return current_worktree_path() or os.getcwd()


def files_named(commands: Iterable[MayRun], folder: str = "") -> Iterator[tuple[str, str]]:
    """The files the commands of a text may touch, each after ``"read"`` (a word of a reading program) or
    ``"write"`` (what output is redirected to). A name is looked up in ``folder`` and in the last ones ``cd`` leads to."""
    folders = [os.path.normpath(os.path.join(_working_directory(), drive_path(folder)))]
    for command in commands:
        words = command.words[1:]
        if command.name == "cd" and words:
            entered = os.path.normpath(os.path.join(folders[-1], drive_path(words[-1].text)))
            folders = [*(folder for folder in folders if folder != entered), entered][-4:]
        for word in command.writes:
            word = drive_path(os.path.expanduser(word))
            yield from (("write", os.path.join(base, word)) for base in folders)
        for word, _, quoted in words if _opens_files(command) else ():
            before = _BEFORE_A_FILE.match(word)
            if before and not word.startswith(("//", "\\\\"), before.end()):
                word = word[before.end():]
            elif word.startswith("-"):
                continue
            word = drive_path(os.path.expanduser(word))
            for base in folders:
                for name in () if quoted or not re.search(r"[*?\[]", word) else glob.glob(word, root_dir=base):
                    yield "read", os.path.join(base, name)
                yield "read", os.path.join(base, word)


def name_kept(command: Command) -> str | None:
    """The words by which a yes to ``command`` is kept, or ``None`` when it is kept as written."""
    found = _BY_NAME.match(shlex.join(command.argv[:3]))
    if command.start or command.writes or command.fed or not found:
        return None
    return found[0] if all(command.literal[:len(found[0].split())]) else None

# -- what a command deletes or endangers ------------------------------------------

#: PowerShell's and ``cmd``'s names for the programs a rule names as the POSIX shells do.
_ALIASES = {name: program for program, names in {
    "rm": "rm remove-item ri del erase rd rmdir", "mv": "mv move-item mi move", "cp": "cp copy-item cpi copy",
}.items() for name in names.split()}
_DELETES = frozenset(name for name, program in _ALIASES.items() if program == "rm") | {"unlink", "shred"}
_CMD_DELETES = frozenset("rd rmdir del erase".split())
#: The parameters of these cmdlets in the order PowerShell completes a prefix: switches, operands, others with a value.
_SWITCHES = ("recurse", "force", "confirm", "whatif", "passthru")
_OPERANDS = ("path", "literalpath", "destination")
_VALUED = ("filter", "include", "exclude", "credential", "stream")
_CMD_SWITCHES = re.compile(r"(?://?[a-z](?::[\w-]*)?)+", re.IGNORECASE)
#: The switches of a delete after a folder, read backwards: ``C:\/s/q``.
_SWITCHES_AT_END = re.compile(r"(?:[sqfpa]//?)+", re.IGNORECASE)

_LISTS = frozenset("get-childitem gci dir ls".split())
#: Programs that name the items a delete after ``|`` receives.
_NAMES_ITEMS = _LISTS | frozenset("get-item gi resolve-path rvpa echo write-output".split())
_RECURSES = re.compile(r"-r\w*|--recursive|/s", re.IGNORECASE)
_SELECTS_ITEMS = re.compile(r"-(?:fi|i|ex)\w*", re.IGNORECASE)
_DOWNLOADS = frozenset("irm iwr invoke-restmethod invoke-webrequest start-bitstransfer curl wget".split())
_DOTNET_DOWNLOAD = re.compile(r"net\.webclient|\.download(?:string|data|file)\b", re.IGNORECASE)
_RUN_TEXT = frozenset("iex invoke-expression [scriptblock]::create".split())
_SHELL_NAMES = "sh bash zsh dash ksh fish powershell pwsh cmd"
#: These run what they read only when they are given no script.
_INTERPRETERS = frozenset("python node ruby perl php".split())
_AS_ADMINISTRATOR = re.compile(r"""\.shellexecute\(.*\brunas\b|\bverb\s*=\s*['"]?runas\b""", re.IGNORECASE)
#: Names that mean nothing, or another program, outside PowerShell.
_POWERSHELL_ONLY = _RUN_TEXT | (_DOWNLOADS - {"curl", "wget"}) | frozenset(
    "ri format-volume clear-disk initialize-disk remove-partition start-process saps".split())


class Act(NamedTuple):
    """What makes a command dangerous. Without a tier it only deletes."""

    tier: str  # "critical", "high" or "".
    reason: str
    deletes: bool = False


_WHOLE_TREE = Act("critical", "destructive drive/home recursive delete", True)
_DISK = Act("critical", "raw filesystem/block write", True)
_DOWNLOADED = Act("critical", "remote script pipe to shell")
_TREE = Act("", "recursive remove", True)
_ADMINISTRATOR = Act("high", "privilege escalation (run as administrator)")
_WORK = Act("high", "discards uncommitted work")
_WORKSPACE_CLEANUP = Act("", "discards workspace changes")
_DATA = Act("high", "destroys data outside the files", True)
_PUBLISHES = Act("high", "publishes a package")
_STOPS = Act("high", "shuts down or restarts the computer")
_ONE_BY_ONE = Act("", "deletes files", True)
_ALL_FILES = r"(?:\./?|:/|\*)(?: |$)"
#: The programs, what their arguments begin with, and what they then do. The high tier holds
#: privileged, irreversible external, or system-wide destructive acts; recoverable workspace
#: cleanup commands stay unescalated while preserving ``deletes=True`` for identity limits.
_ACTS: dict[str, list[tuple[re.Pattern[str], Act]]] = {}
for _names, _arguments, _act in (
    ("format-volume clear-disk initialize-disk remove-partition diskpart mkfs wipefs blkdiscard", "", _DISK),
    ("format", r"(?i)(?:.* )?[a-z]:[\\/]?(?://?[a-z]{1,2}(?::[\w-]*)?)*(?: |$)", _DISK),
    ("dd", r"(?:.* )?if=", _DISK),
    ("diskutil", r"(?i)erase", _DISK),
    ("chmod", r"-R 777 /", Act("critical", "recursive world-writable root chmod")),
    (f"{_SHELL_NAMES} eval source .", r".*(?:[$<]\(|`)\s*(?:curl|wget)\b", _DOWNLOADED),
    ("sudo doas gsudo", "", Act("high", "privilege escalation (sudo)")),
    ("runas", r"/", _ADMINISTRATOR),
    ("start-process saps start", r"(?i)(?:.* )?-verb?[: ]runas\b", _ADMINISTRATOR),
    ("reg", r"(?i)delete\b", Act("high", "registry delete", True)),
    ("[system.io.directory]::delete [io.directory]::delete", "", _TREE),
    ("find", r"(?:.* )?-delete\b", _TREE),
    ("git", r"push\b.* (?:--force(?:-with-lease)?(?=[ =]|$)|-\w*f|\+\S)", Act("high", "forced git push")),
    ("git", r"push\b.* (?:--mirror|--prune|--delete|-d|:\S+)(?: |$)", Act("high", "deletes remote branches", True)),
    ("git", r"reset\b.* --hard\b", _WORK),
    ("git", r"stash (?:clear|drop)\b", _WORKSPACE_CLEANUP),
    ("git", rf"(?:checkout|switch)\b.* (?:-f|--force|--discard-changes)(?: |$)|checkout (?:.* )?{_ALL_FILES}", _WORKSPACE_CLEANUP),
    ("git", rf"restore (?!(?:.* )?(?:--staged|-S)(?: |$))(?:.* )?{_ALL_FILES}", _WORKSPACE_CLEANUP),
    ("git", r"clean\b(?!.* (?:-\w*n|--dry-run)).* (?:-\w*f|--force)", _WORKSPACE_CLEANUP._replace(deletes=True)),
    ("git", r"rm\b|branch\b.* (?:-\w*[dD]|--delete)", _ONE_BY_ONE),
    ("terraform tofu", r"(?!plan )(?:.* )?-?destroy(?: |$)", _DATA),
    ("kubectl", r"(?:.* )?delete(?: |$)", _DATA),
    ("docker podman", r"(?:system prune|volume (?:rm|prune))\b", _DATA),
    ("php artisan", r"(?:.* )?migrate:(?:fresh|reset|refresh)\b", _DATA),
    ("rails rake", r"(?:.* )?db:(?:drop|reset)\b", _DATA),
    ("prisma", r"migrate reset\b", _DATA),
    ("vssadmin", r"(?i)delete\b", _DATA),
    ("gh glab", r"(?:repo|release|issue|label|secret|variable|gist) delete\b|api\b.* (?:-X|--method)[ =]?(?i:delete)\b", _DATA),
    ("dropdb", "", _DATA),
    ("redis-cli", r"(?i)(?:.* )?flush(?:all|db)\b", _DATA),
    ("npm pnpm yarn cargo", r"publish\b(?!.* --dry-run)", _PUBLISHES),
    ("twine", r"upload\b", _PUBLISHES),
    ("gem", r"push\b", _PUBLISHES),
    ("shutdown", r"(?!(?:.* )?[-/][ac](?: |$))", _STOPS),
    ("reboot poweroff halt stop-computer restart-computer", "", _STOPS),
    ("psql mysql mariadb sqlite3 sqlcmd", r"(?is).*\b(?:drop\s+(?:database|schema|table)|truncate\s+table)\b", _DATA),
):
    for _name in _names.split():
        _ACTS.setdefault(_name, []).append((re.compile(_arguments), _act))
_NAMED = _DELETES | _INTERPRETERS | frozenset([*_ACTS, "robocopy"])
#: Programs with options in front of the word that says what they do, and those of them that take a value.
_SUBCOMMANDS = {
    "git": ("-C", "-c", "--git-dir", "--work-tree", "--namespace"), "docker": ("--context", "-c", "-H", "--host"), "podman": (),
}

_VARIABLE = re.compile(r"\$\{?(?:env:)?(\w+)\}?|%(\w+)%", re.IGNORECASE)
_FOLDERS = {
    "userprofile": "~", "home": "~", "homepath": "~",
    "homedrive": "c:", "systemdrive": "c:", "systemroot": "c:/windows", "windir": "c:/windows",
}
# What names everything in the folder before it, or that folder itself.
_EVERYTHING = frozenset({"", ".", "*", "**", "*.*", "**.*"})
_WHOLE = re.compile(r"~|[a-z]:(?:/windows|/program files(?: \(x86\))?|/users(?:/[^/]+)?)?")


def is_whole_tree(word: str) -> bool:
    """Whether ``word`` names a drive, a home folder or a folder of the system itself, not something in it."""
    path = re.sub(r"^//(?:[?.]/(?!unc/)|(?:[?.]/unc/)?[^/]+/(?=[a-z]\$))", "", word.strip().replace("\\", "/").lower())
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


def posix_words(command: MayRun) -> list[str] | None:
    """A delete, move or copy as ``rm``, ``mv`` and ``cp`` spell it, ``None`` for any other command:
    ``Remove-Item -Recurse -Force x`` and ``rd /s /q x`` are ``rm -rf x``."""
    program = _ALIASES.get(command.name)
    if program is None:
        return None
    cmdlet = command.shell != "posix" or command.name != program
    flags: set[str] = set()
    operands: list[str] = []
    rest = iter([part for word in command.words[1:]
                 for part in ([word.text] if word.quoted or command.shell != "cmd" else re.split("[,;=]", word.text))])
    for word in rest:
        if command.name in _CMD_DELETES and command.shell != "posix":
            word, letters = _without_switches(word)
            flags |= {"r"} if "s" in letters else set()
            flags |= {"f"} if letters & {"q", "f"} else set()
            if letters and not word:
                continue
        low = word.lower()
        if re.fullmatch(r"-f|-(?=\w*r)[rfivd]+|--recursive|--force", low):
            flags |= {"r", "f"} & set(low[2] if low.startswith("--") else low)
            continue
        parameter, _, value = low[1:].partition(":") if cmdlet and low.startswith("-") else ("", "", "")
        named = next((name for name in (*_SWITCHES, *_OPERANDS, *_VALUED) if parameter and name.startswith(parameter)), "")
        if named in ("recurse", "force"):
            flags.add(named[0])
        elif named in _OPERANDS:
            operands.append(word.partition(":")[2] or next(rest, ""))
        elif named in _VALUED and not value:
            next(rest, None)
        elif not named:
            operands.append(word)
    letters = "".join(letter for letter in "rf" if letter in flags)
    return [program, *([f"-{letters}"] if letters else []), *operands]


def may_be(program: str, command: MayRun) -> bool:
    """Whether ``command`` may be the delete, move or copy ``program``, though its text does not say so."""
    wanted = _ALIASES.get(program)
    if wanted is None or command.shell == "posix" and not command.unread:
        return False
    return bool(command.unread) or command.unknown or (
        _ALIASES.get(command.name) == wanted and any(word.text != word.fixed for word in command.words))


def _without_switches(word: str) -> tuple[str, set[str]]:
    """``word`` without the switches of ``cmd`` it holds, and their letters. ``build/s`` is a folder;
    ``build/s/q`` and ``C:\\build/s`` are not."""
    end = 0
    if not _CMD_SWITCHES.fullmatch(word):
        found = _SWITCHES_AT_END.match(word[::-1])
        end = len(word) - found.end() if found and (found[0].count("/") > 1 or re.search(r"[:\\]", word)) else len(word)
    return word[:end], set(re.sub(r":[\w-]*|/", "", word[end:]).lower())


def _named_items(fed: tuple[MayRun, ...]) -> list[str]:
    """The items a pipeline hands on, as its programs name them; none when one of them selects some of the items."""
    items: list[str] = []
    for command in fed:
        texts = [word.text for word in command.words]
        if not texts:
            continue
        if any(map(_SELECTS_ITEMS.fullmatch, texts)) or not (
                command.name in _NAMES_ITEMS or command.words[0].quoted or is_whole_tree(texts[0])):
            return []
        items += texts
    return items


@lru_cache(maxsize=4096)
def _table_name(name: str) -> str:
    """``python3.11`` as ``python``, ``mkfs.ext4`` as ``mkfs``."""
    return name if name in _NAMED else re.sub(r"[\d.]+$|(?<=^mkfs)\..*", "", name)


def _starts(command: MayRun) -> Iterator[MayRun]:
    """``command``, and its words from each one that names a program of the table: a program nobody described may start its arguments."""
    yield command
    if carries_text(command):
        return
    seen = {_table_name(command.name)}
    for at, word in enumerate(command.words[1:], 1):
        name = _table_name(program(word.fixed))
        if name in _NAMED and name not in seen and not word.quoted:
            seen.add(name)
            yield replace(command, words=command.words[at:])


def _acts_of(command: MayRun) -> Iterator[Act]:
    """What one command does, by the table."""
    if command.unread:
        yield Act("high", command.unread)
    name = _table_name(command.name)
    if not command.words or (name in _POWERSHELL_ONLY and command.shell != "powershell"):
        return
    words = [word.text for word in command.words[1:]]
    if name in _DELETES:
        yield _ONE_BY_ONE
        lowered = posix_words(command) or [name]
        # ``Get-ChildItem -Recurse | Remove-Item`` deletes the tree item by item.
        listed = any(item.name in _LISTS and any(_RECURSES.fullmatch(word.text) for word in item.words) for item in command.fed)
        if listed or lowered[1:2] in (["-r"], ["-rf"]):
            yield _WHOLE_TREE if any(is_whole_tree(word) for word in (*lowered[1:], *_named_items(command.fed)) if word) else _TREE
    elif name == "robocopy":
        yield from _mirrors(words)
    elif name == ":" and any(item.name == ":" for item in command.fed):
        yield Act("critical", "fork bomb pattern")
    runs_input = name in _SHELL_NAMES.split() or name in _RUN_TEXT or (
        name in _INTERPRETERS and all(word.startswith("-") and not re.match("-[cemr]", word) for word in words))
    if runs_input and any(item.name in _DOWNLOADS for item in command.fed):
        yield _DOWNLOADED
    if command.shell == "powershell" and not carries_text(command) and _AS_ADMINISTRATOR.search(command.line):
        yield _ADMINISTRATOR
    if name in _SUBCOMMANDS:
        while words and words[0].startswith("-"):
            del words[:1 + (words[0] in _SUBCOMMANDS[name])]
    elif name in ("psql", "mysql", "mariadb", "sqlite3", "sqlcmd"):
        words += [*command.given, *(item.line for item in command.fed)]
    line = " ".join(words)
    yield from (act for arguments, act in _ACTS.get(name, ()) if arguments.match(line))


def _mirrors(words: list[str]) -> Iterator[Act]:
    """``robocopy SOURCE TARGET [FILES] [SWITCHES]``: ``/MIR`` and ``/PURGE`` delete what the target has and the
    source has not, ``/MOVE`` deletes the source, ``/L`` only lists."""
    switches = {word.lower().lstrip("/-") for word in words if word.startswith(("/", "-"))}
    folders = [word for word in words if not re.match(r"//?[a-z]+(?::|$)", word, re.IGNORECASE)][:2]
    emptied = [*(folders[:1] if "move" in switches else ()), *(folders[1:] if switches & {"mir", "purge"} else ())]
    if emptied and "l" not in switches:
        yield _WHOLE_TREE if any(map(is_whole_tree, emptied)) else _TREE


@lru_cache(maxsize=32)
def _acts(text: str) -> tuple[Act, ...]:
    """What a command text does, in whichever shell gets it: it may run on another computer."""
    commands = every_command(text, SHELLS)
    found = dict.fromkeys(act for command in commands for start in _starts(command) for act in _acts_of(start))
    in_powershell = [command for command in commands if command.shell == "powershell" and command.words]
    # ``$s = irm https://x; iex $s`` runs what the first command got.
    if any(command.name in _RUN_TEXT and (command.fed or any(word.text != word.fixed for word in command.words)) for command in in_powershell) \
            and any(command.name in _DOWNLOADS or _DOTNET_DOWNLOAD.search(command.line) for command in in_powershell):
        found[_DOWNLOADED] = None
    return tuple(found)


def rate(text: str) -> tuple[str, tuple[str, ...]] | None:
    """The tier of a dangerous command text and the reasons for it, or ``None``."""
    for tier in ("critical", "high"):
        if reasons := tuple(dict.fromkeys(act.reason for act in _acts(text) if act.tier == tier)):
            return tier, reasons
    return None


def deletes(text: str) -> bool:
    """Whether a command text deletes something."""
    return any(act.deletes for act in _acts(text))


__all__ = ["deletes", "files_named", "is_whole_tree", "may_be", "name_kept", "only_reads", "posix_words", "rate", "stays_inside"]
