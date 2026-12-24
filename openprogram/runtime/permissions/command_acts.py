"""What programs do: which only read, and which a yes covers by name.

A program that is not listed asks. The lists name what is accepted, because
programs take shortened options (``git log --outpu=x`` writes ``x``) and no
list of refused ones is complete.
"""
from __future__ import annotations

import glob
import os
import re
import shlex
from collections.abc import Iterable, Iterator

from openprogram.host._platform.filesystem import drive_path
from openprogram.runtime.permissions.command_text import Command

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
    if command.start or command.writes or any(map(_NETWORK_PATH.search, words)):
        return False
    if any(not exact and re.search(r"(?<!\$)\{", word) for word, exact in zip(words, command.literal[1:])):
        return False  # Braces make other words of this one.
    if command.name == "cd":
        return len(words) == 1 and command.literal[1] and not words[0].startswith("-") and stays_inside(words[0])
    if _opens_files(command) or command.name in _TELL or (command.shell == "powershell" and command.name in _POWERSHELL_TELL):
        return command.name not in _OPTIONS or _options_accepted(command)
    return False


def _opens_files(command: Command) -> bool:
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


def stays_inside(folder: str) -> bool:
    """Whether ``folder`` lies in the conversation's working directory. A repository elsewhere
    names in its own configuration programs that ``git status`` starts."""
    base = os.path.realpath(_working_directory())
    found = os.path.realpath(os.path.join(base, drive_path(folder)))
    return found == base or found.startswith(base + os.sep)


def _working_directory() -> str:
    from openprogram.state.worktree.context import current_worktree_path
    return current_worktree_path() or os.getcwd()


def files_read(commands: Iterable[Command], folder: str = "") -> Iterator[str]:
    """The files the reading commands of a text name, found from ``folder`` and what ``cd`` changes it to."""
    base = os.path.join(_working_directory(), drive_path(folder))
    for command in commands:
        words = command.argv[command.start + 1:]
        if command.name == "cd" and words:
            base = os.path.join(base, drive_path(words[-1]))
        if not _opens_files(command):
            continue
        for word, exact in zip(words, command.literal[command.start + 1:]):
            before = _BEFORE_A_FILE.match(word)
            if before and not word.startswith(("//", "\\\\"), before.end()):
                word = word[before.end():]
            elif word.startswith("-"):
                continue
            word = drive_path(os.path.expanduser(word))
            for name in () if exact else glob.glob(word, root_dir=base):
                yield os.path.join(base, name)
            yield os.path.join(base, word)


def name_kept(command: Command) -> str | None:
    """The words by which a yes to ``command`` is kept, or ``None`` when it is kept as written."""
    found = _BY_NAME.match(shlex.join(command.argv[:3]))
    if command.start or command.writes or command.fed or not found:
        return None
    return found[0] if all(command.literal[:len(found[0].split())]) else None


__all__ = ["files_read", "name_kept", "only_reads", "stays_inside"]
