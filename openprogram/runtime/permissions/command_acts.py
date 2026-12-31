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
from itertools import takewhile
from typing import NamedTuple

from openprogram.host._platform.filesystem import drive_path
from openprogram.runtime.permissions.command_text import SHELLS, Command, MayRun, carries_text, every_command, program

#: Programs with no option that writes a file or starts a program: what opens files, and what does not.
_OPEN = frozenset("ls dir cat type head tail wc grep stat cut du cmp".split())
_TELL = frozenset("cd pwd echo basename dirname realpath true which whoami df".split())
#: The same of the POSIX shells, whose names mean other programs on Windows.
_POSIX_OPEN = frozenset("jq nl rev fold column comm paste join strings od hexdump readlink cksum md5 md5sum shasum sha1sum sha256sum".split())
_POSIX_TELL = frozenset("tr seq false expr uname id uptime".split())
#: The same of PowerShell, whose names mean other programs elsewhere.
_POWERSHELL_OPEN = frozenset("get-childitem gci get-content gc get-item select-string".split())
_POWERSHELL_TELL = frozenset("get-location write-output write-host".split())
_GIT_READS = frozenset("status diff log show rev-parse ls-files ls-tree rev-list grep blame describe shortlog merge-base".split())
#: Of the commands that also change something, the forms that only list.
_GIT_LISTS = re.compile(r"branch(?: (?:-a|-r|-v{1,2}|--all|--list|--show-current))*|remote(?: -v)?|(?:stash|worktree) list|tag(?: -l)?|remote get-url \S+")
#: Programs that do have such options, with those a reading call may use.
_OPTIONS = {
    "git": re.compile(
        r"-(?:\d+|[bnpswMCU]\d*|[eEFhHiIlnqrvw]+|u(?:no|all|normal)?|[GLS].*|-|-(?:oneline|stat|shortstat|numstat|name-only|name-status"
        r"|cached|staged|graph|all|short|porcelain(?:=v[12])?|branch|check|patch|no-patch|no-color|no-pager|no-ext-diff"
        r"|decorate|abbrev-ref|show-toplevel|is-inside-work-tree|git-dir|verify|others|exclude-standard|count"
        r"|follow|first-parent|no-merges|(?:format|pretty|since|until|author|grep|max-count|diff-filter|unified)=.*))",
        re.DOTALL),
    "rg": re.compile(
        r"-(?:[nilcwvFSuUopqsxLH0-9]*(?:[gteABCm].*)?|-|-(?:files|hidden|no-ignore|json|count|line-number|ignore-case"
        r"|files-with-matches|multiline|(?:glob|type|max-count|context)=.*))", re.DOTALL),
    "find": re.compile(
        r"-(?:\d+\w?|[HLPEXsx]+|i?(?:name|path|regex|wholename)|regextype|type|(?:min|max)?depth|size|[acm](?:time|min)|newer\w*|empty"
        r"|not|and|or|[ao]|print0?|printf|ls|prune|x?dev|mount|follow|perm|user|group|true|false|quit)"),
    # Without ``-v`` and ``-eq``, for which a shell runs what stands in ``a[$(...)]``.
    "test": re.compile(r"-[defhnrswxzL]"),
    "sort": re.compile(r"-(?:[bdfghiMnRrsuVzc]*(?:[kt].*)?|-(?:reverse|unique|numeric-sort|human-numeric-sort|version-sort|(?:key|field-separator)=.*))"),
    "uniq": re.compile(r"-(?:[cdui]*|[fsw]\d+)"),
    "tree": re.compile(r"-(?:[adfilpughsDCIPnNrtUvcFJXxL]*|-(?:dirsfirst|noreport|gitignore|prune))"),
    "file": re.compile(r"-(?:[bhikLNnpr0]*|-(?:brief|mime(?:-type|-encoding)?))"),
    "diff": re.compile(r"-(?:[aBbdiNpqrsTtuwy]*|[UC]\d*|-(?:brief|recursive|unified(?:=\d+)?|color(?:=\w+)?|side-by-side|ignore-[\w-]+))"),
    "date": re.compile(r"-(?:[uj]|I\w*|-(?:utc|iso-8601(?:=\w+)?))"),
    "sed": re.compile(r"-(?:[nErsuz]*e?|-(?:quiet|silent|regexp-extended|null-data|expression=.*))", re.DOTALL),
    "awk": re.compile(r"-(?:[Fv].*|-)?", re.DOTALL),
    "xargs": re.compile(r"-(?:[0rt]+|[nLPI].*|-(?:null|no-run-if-empty|max-(?:args|procs|lines)=\d+))"),
}
#: Those of them that are read in every shell; the others are other programs outside the POSIX shells.
_EVERYWHERE = ("git", "rg")


def _sed_text(end: str) -> str:
    """A regular expression of ``sed`` up to ``end``. Where versions of ``sed`` disagree on where it ends, nothing matches."""
    return rf"(?:(?!{end})[^\\\n\[]|\\[^\n]|\[\^?\]?(?:\[:\w+:\]|(?!{end})[^\[\]\\\n]|\\(?!{end})[^\[\]\n])*\])*"


_SED_ADDRESS = rf"(?:\d+(?:~\d+)?|\$|/{_sed_text('/')}/I?)"
#: One step of a ``sed`` script that prints, edits the text in memory or stops: no ``w``, ``r`` or ``e``.
_SED_STEP = re.compile(
    rf"[\s;{{}}]*+(?:{_SED_ADDRESS}(?:,(?:{_SED_ADDRESS}|[+~]\d+))?)?!?[ \t]*+"
    rf"(?:[pdPDgGhHxnNz=F]|[qQlL]\d*|s(?P<end>[^\w\s\\;{{}}\[\]]){_sed_text('(?P=end)')}(?P=end)"
    r"(?:(?!(?P=end))[^\\\n]|\\[^\n])*(?P=end)[gpiIM\d]*)?[ \t]*(?=[;{}\n]|\Z)")
#: What writes a file, starts a program or reads a file no word names in ``awk``: ``print > "x"``, a pipe,
#: ``system()``, ``getline``, a call by a computed name.
_AWK_ACTS = re.compile(r"system|getline|[@|]|/inet|print.*>", re.DOTALL)
#: Naming a share of another computer signs in there.
_NETWORK_PATH = re.compile(r"(?:^|=|^-\w|^-\w+:|::)[\\/]{2}[^\\/\s]")
#: What stands in front of a file in one word: an option, a revision.
_BEFORE_A_FILE = re.compile(r"--?[\w-]+[=:]|[^/\\:]{2,}:")
_SUFFIX = r"\.(?:py|rb|sh|[cm]?[jt]s)"
_SCRIPT = rf"(?:'[^'-][^']*{_SUFFIX}'|[^\s'-][^\s']*{_SUFFIX})"
#: Kept by name, since the same work comes with other arguments each time: a script too, whose
#: code stays the same. Programs whose arguments decide what code runs (``npm install``,
#: ``make``, ``git fetch``, ``python -c``) are not here.
_BY_NAME = re.compile(
    r"(?:mkdir|touch|(?:uv run )?(?:pytest|mypy|ruff (?:check|format))|git (?:add|commit)|(?:npm|pnpm|yarn) test"
    r"|(?:npm|pnpm|yarn) run \w[\w:.-]*|(?:npx )?(?:tsc|eslint|prettier|vitest|jest)"
    r"|(?:uv run )?(?:python[\d.]*|py) -m (?:pytest|unittest|mypy)"
    r"|cargo (?:build|test|check|clippy|fmt)|go (?:build|test|vet)"
    r"|gh (?:pr|issue|run|release|repo) (?:view|list|diff|checks|status)"
    rf"|(?:(?:uv run )?python[\d.]*|node|tsx|ruby|bash|sh|zsh) {_SCRIPT}|{_SCRIPT})(?= |$)")


def only_reads(command: Command) -> bool:
    """Whether a command writes nothing, starts nothing and reaches no other computer."""
    words = command.argv[1:]
    if command.start or command.writes or command.background or any(map(_NETWORK_PATH.search, words)):
        return False
    if any(not exact and re.search(r"(?<!\$)\{", word if "," in word else word.replace("{}", ""))
           for word, exact in zip(words, command.literal[1:])):
        return False  # Braces make other words of this one.
    if command.name == "cd":
        return len(words) == 1 and command.literal[1] and not words[0].startswith("-")
    if command.name in _OPTIONS:
        return (command.shell == "posix" or command.name in _EVERYWHERE) and _options_accepted(command)
    return command.name in _OPEN or command.name in _TELL \
        or (command.shell == "posix" and command.name in _POSIX_OPEN | _POSIX_TELL) \
        or (command.shell == "powershell" and command.name in _POWERSHELL_OPEN | _POWERSHELL_TELL)


def _opens_files(command: Command | MayRun) -> bool:
    return command.name in _OPEN or command.name in _OPTIONS or command.name in _POSIX_OPEN or (
        command.shell == "powershell" and command.name in _POWERSHELL_OPEN)


def _options_accepted(command: Command) -> bool:
    words, exact = command.argv[1:], command.literal[1:]
    if command.name == "git":
        at = 0
        while words[at:at + 1] in (("-C",), ("--no-pager",)):
            at += 2 if words[at] == "-C" else 1
        if not all(exact[:at + 1]) or words[:at].count("-C") > 1:
            return False
        words, exact = words[at:], exact[at:]
        if all(exact) and _GIT_LISTS.fullmatch(" ".join(words)):
            return True
        if not words or words[0] not in _GIT_READS:
            return False
        words, exact = words[1:], exact[1:]
    elif command.name == "sed":
        if not _sed_only_prints(words, exact):
            return False
    elif command.name in ("awk", "xargs"):
        # What follows the options is the program: a text of ``awk``, or a command with its own words.
        at = _after_options(command.name, words)
        words, rest, known = words[:at], words[at:], exact[at:]
        if command.name == "awk" and not (rest and known[0] and not _AWK_ACTS.search(rest[0].replace("||", ""))):
            return False
        # The words ``xargs`` adds may be options, so only programs whose every option is harmless.
        if command.name == "xargs" and rest and not (known[0] and rest[0] in (_OPEN | _POSIX_OPEN | _TELL) - {"cd"}):
            return False
        exact = exact[:at]
    elif command.name == "uniq" and not (all(exact) and sum(not word.startswith("-") for word in words) < 2):
        return False  # The second file is the one it writes; a wildcard may name two.
    elif command.name == "date" and any(word[:1] not in "+-" for word in words):
        return False  # It sets the clock.
    accepted = _OPTIONS[command.name]
    return all(
        (not word.startswith("-") or accepted.fullmatch(word))
        # A variable or a wildcard may turn into an option.
        and (known or not re.search(r"^[*?\[]|\$", word))
        for word, known in zip(words, exact))


def _after_options(name: str, words: tuple[str, ...]) -> int:
    """The index of the first word of ``awk`` or ``xargs`` that is neither an option nor the value of one."""
    at = 0
    while at < len(words) and words[at].startswith("-") and words[at] != "-":
        if words[at] == "--":
            return at + 1
        at += 2 if words[at] in (("-F", "-v") if name == "awk" else ("-n", "-L", "-P", "-I")) else 1
    return min(at, len(words))


def _sed_only_prints(words: tuple[str, ...], exact: tuple[bool, ...]) -> bool:
    """Whether every script of a ``sed`` call is known and only prints."""
    scripts, operands, rest = [], [], iter(zip(words, exact))
    for word, known in rest:
        if word.startswith("--expression="):
            scripts.append((word.partition("=")[2], known))
        elif re.fullmatch(r"-[a-zA-Z]*e", word):
            scripts.append(next(rest, ("", False)))
        elif not word.startswith("-"):
            operands.append((word, known))
    for script, known in scripts or operands[:1] or [("", False)]:
        at = 0
        while known and at < len(script):
            step = _SED_STEP.match(script, at)
            known = step is not None and step.end() > at
            at = step.end() if step else at
        if not known:
            return False
    return True


def git_folder(command: Command) -> str | None:
    """The folder ``git -C`` enters for this command alone."""
    words = command.argv[command.start + 1:]
    return words[words.index("-C") + 1] if command.name == "git" and "-C" in words[:-1] and not command.start else None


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


def files_written(commands: Iterable[MayRun], folder: str = "") -> Iterator[str]:
    """The files the commands of a text change: what output is redirected to, and what a program such as
    ``cp``, ``rm`` or ``tee`` is given. Each name is looked up in the folder the last ``cd`` leads to."""
    for command, folders in _with_folders(commands, folder):
        yield from (os.path.join(folders[-1], word) for word in _changed(command))


def _with_folders(commands: Iterable[MayRun], folder: str) -> Iterator[tuple[MayRun, list[str]]]:
    """Each command with the folders it may run in: ``folder`` and the last ones ``cd`` leads to."""
    folders = [os.path.normpath(os.path.join(_working_directory(), drive_path(folder)))]
    for command in commands:
        if command.name == "cd" and len(command.words) > 1:
            entered = os.path.normpath(os.path.join(folders[-1], drive_path(os.path.expanduser(command.words[-1].text))))
            folders = [*(folder for folder in folders if folder != entered), entered][-4:]
        yield command, folders


def files_named(commands: Iterable[MayRun], folder: str = "") -> Iterator[tuple[str, str]]:
    """The files the commands of a text may touch, each after ``"read"`` (a word of a reading program) or
    ``"write"`` (see :func:`files_written`). A name is looked up in every folder of :func:`_with_folders`."""
    commands = tuple(commands)
    # The words before ``xargs`` may name what its program opens.
    named = any(command.name == "xargs" for command in commands)
    for command, folders in _with_folders(commands, folder):
        words = command.words[1:]
        yield from (("write", os.path.join(base, word)) for word in _changed(command) for base in folders)
        for word, _, quoted in words if named or _opens_files(command) else ():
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


def _changed(command: MayRun) -> list[str]:
    """The files and folders a command writes, moves or deletes, by its redirections and by what its program is known to do."""
    named = (drive_path(os.path.expanduser(os.path.expandvars(word))) for word in (*command.writes, *_operands_changed(command)))
    return [word for word in named if not _DEVICE.fullmatch(word)]


def _operands_changed(command: MayRun) -> list[str]:
    if not command.words:
        return []
    name, words = command.name, [word.text for word in command.words[1:]]
    if (moved := posix_words(command)) is not None and (command.shell != "posix" or moved[0] == name):
        name, words = moved[0], moved[1:]
    named = [word for word in words if word and not word.startswith("-")]
    if name in _CHANGES_ALL:
        return named
    if name in _CHANGES_LAST:
        into = [word.partition("=")[2] or next_word for word, next_word in zip(words, [*words[1:], ""])
                if word == "-t" or word.startswith("--target-directory")]
        return into or named[1:][-1:]
    if name == "sed" and any(re.match(r"-[nErsuz]*i|--in-place", word) for word in words):
        return named if any(re.fullmatch(r"-\w*[ef]|--(?:expression|file)=.*", word) for word in words) else named[1:]
    if name == "dd":
        return [word[3:] for word in words if word.startswith("of=")]
    if name == "find" and "-delete" in words:
        return list(takewhile(lambda word: not re.match(r"-|[(!]$", word), words))
    if name in ("curl", "wget"):
        option = ("-o", "--output") if name == "curl" else ("-O", "--output-document")
        return [after for word, after in zip(words, words[1:]) if word in option and after != "-"]
    return []


def name_kept(command: Command) -> str | None:
    """The words by which a yes to ``command`` is kept, or ``None`` when it is kept as written."""
    if command.start or command.writes or command.fed:
        return None
    # The program is kept with its folder; its name alone says what it is.
    found = _BY_NAME.match(shlex.join([program(command.argv[0]), *command.argv[1:5]]))
    count = len(shlex.split(found[0])) if found else 0
    return shlex.join(command.argv[:count]) if count and all(command.literal[:count]) else None

# -- what a command deletes or endangers ------------------------------------------

#: PowerShell's and ``cmd``'s names for the programs a rule names as the POSIX shells do.
_ALIASES = {name: program for program, names in {
    "rm": "rm remove-item ri del erase rd rmdir", "mv": "mv move-item mi move", "cp": "cp copy-item cpi copy",
}.items() for name in names.split()}
_DELETES = frozenset(name for name, program in _ALIASES.items() if program == "rm") | {"unlink", "shred"}
#: Programs that change every file they are given, and those that write to the last one.
_CHANGES_ALL = frozenset("rm mv unlink shred tee touch mkdir truncate chmod chown".split())
_CHANGES_LAST = frozenset("cp ln install rsync".split())
#: Written to without changing a file.
_DEVICE = re.compile(r"/dev/(?:null|tty|std(?:in|out|err)|fd/\d+)")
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
_WHOLE = re.compile(
    r"~|[a-z]:(?:/windows|/program files(?: \(x86\))?|/users(?:/[^/]+)?)?|/(?:users|home)(?:/[^/]+)?"
    r"|/(?:root|etc|usr|bin|sbin|lib|var|opt|boot|dev|system|library|applications|private(?:/etc|/var)?)")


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


def from_subcommand(name: str, words: list[str]) -> list[str]:
    """``words`` without the options in front of the word that says what the program does: ``git -C a push``."""
    at = 0
    while name in _SUBCOMMANDS and at < len(words) and words[at].startswith("-"):
        at += 1 + (words[at] in _SUBCOMMANDS[name])
    return words[at:]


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
        words = from_subcommand(name, words)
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


def is_rated(text: str, risk: str) -> bool:
    """Whether a command text is what a rule ``risk:...`` names: of the tier ``high`` or ``critical``
    or above, or an act of the table by its reason (``forced git push``)."""
    tiers = {"high": ("high", "critical"), "critical": ("critical",)}.get(risk, ())
    return any(act.tier in tiers or act.reason == risk for act in _acts(text))


def deletes(text: str) -> bool:
    """Whether a command text deletes something."""
    return any(act.deletes for act in _acts(text))


__all__ = ["deletes", "files_named", "files_written", "from_subcommand", "git_folder", "is_rated", "is_whole_tree", "may_be", "name_kept", "only_reads", "posix_words", "rate", "stays_inside"]
