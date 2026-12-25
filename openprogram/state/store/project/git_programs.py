"""Reading a folder with Git without running the programs its configuration names.

``.git/config`` can name programs that Git starts while it only reads: a file
system monitor (``core.fsmonitor``), filters (``filter.<name>.clean``) and
external diffs. A cloned repository has no such lines, but a folder that was
unpacked or copied can, and OpenProgram reads the state of a folder as soon as
it is opened. Until the person has agreed to every file of a folder
(``folder_trust``), those reads leave the programs out. What the person or
the agent starts in the folder runs with the configuration as it is, and so
do the reads that decide whether a worktree may be removed.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Iterable, Mapping

from openprogram.state.store.project import folder_trust

#: What a configuration that names a program, or takes one in from another file, has to hold.
_NAMES_ONE = re.compile(r"fsmonitor|\[\s*(?:filter|include|includeif)\b", re.I)
#: The mode of a repository inside another one, as the index holds it.
_INNER_MODE = b"\0\0\xe0\0"
#: Repositories inside repositories that are looked at; deeper ones count as naming a program.
_MAX_DEPTH = 4
#: Commands that compare files with what Git has of them, and one that only lists files.
_COMPARES = ("status", "diff", "diff-files", "diff-index")
_READS = (*_COMPARES, "ls-files")
#: Options before the command that have a value of their own.
_WITH_VALUE = ("-C", "-c", "--git-dir", "--work-tree", "--namespace")


def _configuration(top: Path) -> str:
    """The text of the configuration files of the checkout at ``top``."""
    git = top / ".git"
    if git.is_file():
        main = folder_trust.main_place(top)
        folders = [main / ".git"] if main != top else [_linked(git)]
    else:
        folders = [git]
    text = ""
    for folder in folders:
        for name in ("config", "config.worktree"):
            try:
                text += (folder / name).read_text(encoding="utf-8", errors="replace") + "\n"
            except OSError:
                continue
    return text


def _linked(link: Path) -> Path:
    try:
        named = link.read_text(encoding="utf-8", errors="replace").strip().removeprefix("gitdir:").strip()
    except OSError:
        return link
    return link.parent / named


#: Of each index: its time and size, and the repositories it names.
_inner_ones: dict[str, tuple[tuple[int, int], tuple[Path, ...]]] = {}


def _inner(top: Path) -> tuple[Path, ...]:
    """The repositories in the checkout at ``top`` that Git reads together with it (submodules)."""
    from openprogram.host._platform.process_ownership import run_with_deadline

    git = top / ".git"
    index = (_linked(git) if git.is_file() else git) / "index"
    try:
        info = index.stat()
        seen = info.st_mtime_ns, info.st_size
        known = _inner_ones.get(str(index))
        if known is not None and known[0] == seen:
            return known[1]
        data = index.read_bytes()
    except OSError:
        return ()
    found: tuple[Path, ...] = ()
    # An index in two files names the other one in a part called ``link``.
    if _INNER_MODE in data or b"link" in data:
        listed = run_with_deadline(["git", "-C", str(top), "-c", "core.fsmonitor=false", "ls-files", "--stage", "-z"],
                                   text=True, encoding="utf-8", errors="surrogateescape", timeout=10)
        found = tuple(top / line.partition("\t")[2] for line in listed.stdout.split("\0") if line.startswith("160000 "))
        found = tuple(place for place in found if (place / ".git").exists())
    if len(_inner_ones) > 200:
        _inner_ones.clear()
    _inner_ones[str(index)] = seen, found
    return found


def _names_one(top: Path, depth: int = 0) -> bool:
    return depth > _MAX_DEPTH or bool(_NAMES_ONE.search(_configuration(top))) or \
        any(_names_one(place, depth + 1) for place in _inner(top))


def _filters(folder: str) -> list[str]:
    """The names of the filters the folder's configuration and the files it takes in describe."""
    from openprogram.host._platform.process_ownership import run_with_deadline

    try:
        found = run_with_deadline(["git", "-C", folder, "config", "--local", "--includes", "-z", "--name-only",
                                   "--get-regexp", r"^filter\..*\.(clean|smudge|process)$"],
                                  text=True, encoding="utf-8", errors="surrogateescape", timeout=10)
    except Exception:  # noqa: BLE001 - without an answer Git has nothing to read either
        return []
    return sorted({name[len("filter."):].rpartition(".")[0] for name in found.stdout.split("\0") if name})


def _command_at(given: list[str]) -> int:
    """Where the command stands among the arguments; past the last of them when there is none."""
    at = 0
    while at < len(given) and given[at].startswith("-"):
        at += 2 if given[at] in _WITH_VALUE else 1
    return at


def reading(folder: str | os.PathLike, arguments: Iterable[str]) -> tuple[list[str], dict[str, str]]:
    """The arguments of a Git command for ``folder``, and what its environment needs beside the usual. Only a
    command that reads the files of the folder is changed."""
    given = list(arguments)
    at = _command_at(given)
    if at >= len(given) or given[at] not in _READS:
        return given, {}
    top = folder_trust.checkout_of(folder)
    if top is None or folder_trust.uses_every_file(top):
        return given, {}
    try:
        inner = any(_names_one(place, 1) for place in _inner(top))
    except (OSError, subprocess.SubprocessError):
        inner = True
    if not inner and not _NAMES_ONE.search(_configuration(top)):
        return given, {}
    settings = [("core.fsmonitor", "false")]
    for name in _filters(str(top)):
        settings += [(f"filter.{name}.{part}", "") for part in ("clean", "smudge", "process")]
        settings.append((f"filter.{name}.required", "false"))
    if given[at] in _COMPARES:
        # The configuration of a repository inside this one is its own, which these settings do not reach.
        options = ["--ignore-submodules=dirty"] if inner else []
        if given[at] != "status":
            options += ["--no-ext-diff", "--no-textconv"]
        given[at + 1:at + 1] = options
    return given, configured(settings, os.environ)


def configured(settings: Iterable[tuple[str, str]], environment: Mapping[str, str]) -> dict[str, str]:
    """The variables that give Git ``settings``, after those ``environment`` has already. A name with ``=`` in
    it cannot be given with ``-c``."""
    try:
        count = max(0, int(environment.get("GIT_CONFIG_COUNT") or 0))
    except ValueError:
        count = 0
    found: dict[str, str] = {}
    for name, value in settings:
        found[f"GIT_CONFIG_KEY_{count}"], found[f"GIT_CONFIG_VALUE_{count}"] = name, value
        count += 1
    return {**found, "GIT_CONFIG_COUNT": str(count)}


__all__ = ["configured", "reading"]
