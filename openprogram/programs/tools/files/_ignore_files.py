"""The ignore files a directory walk follows, read as ripgrep reads them.

``.gitignore`` and ``.git/info/exclude`` count inside a Git repository,
``.ignore`` and ``.rgignore`` anywhere, each for its own folder and those below
it, so the folders above the walked one are read too. The last matching line
of the nearest file decides; ``.rgignore`` goes before ``.ignore``, and that
before Git's files. The machine-wide file ``core.excludesFile`` names is not read.
"""
from __future__ import annotations

import os
import re
from typing import NamedTuple

# In the order that decides between them; ``info/exclude`` comes after these.
_IGNORE_FILES = (".rgignore", ".ignore", ".gitignore")
_ANYWHERE = 2  # The first two count outside a repository as well.


class _Rule(NamedTuple):
    names: re.Pattern[str]
    ignores: bool  # False for a line that starts with ``!``.
    only_directories: bool
    whole_path: bool  # Matched against the path from the file's folder, not the name alone.


class _IgnoreFile(NamedTuple):
    folder: str
    rules: tuple[_Rule, ...]  # The deciding one first.


class _Level(NamedTuple):
    """What applies in one folder: per kind of file, the nearest one first."""
    in_repository: bool
    files: tuple[tuple[_IgnoreFile, ...], ...]


def _pattern(text: str) -> re.Pattern[str] | None:
    """A line's pattern as a regular expression, or ``None`` when it is malformed."""
    out: list[str] = []
    at = 0
    while at < len(text):
        char = text[at]
        starts_part = at == 0 or text[at - 1] == "/"
        if starts_part and text.startswith("**/", at):
            out.append("(?:.*/)?")
            at += 3
        elif starts_part and text[at:] == "**":
            out.append(".+")
            break
        elif char == "*":
            out.append("[^/]*")
            at += len(text) - at - len(text[at:].lstrip("*"))
        elif char == "?":
            out.append("[^/]")
            at += 1
        elif char == "[":
            first = at + 2 if text[at + 1:at + 2] in ("!", "^") else at + 1
            close = text.find("]", first + 1)  # A ``]`` in first place is a member.
            if close == -1:
                return None
            members = re.sub(r"\\(.)|([^\w\s-])", lambda m: re.escape(m[1] or m[2]), text[first:close])
            out.append(f"(?!/)[{'^' if first == at + 2 else ''}{members}]")
            at = close + 1
        else:
            if char == "\\":
                at += 1
                if at == len(text):
                    return None
            out.append(re.escape(text[at]))
            at += 1
    try:
        return re.compile("".join(out), re.DOTALL)
    except re.error:
        return None


def _rules(text: str) -> tuple[_Rule, ...]:
    rules: list[_Rule] = []
    for line in text.split("\n"):
        line = re.sub(r"(?<!\\) +\Z", "", line.removesuffix("\r"))
        if not line or line.startswith("#"):
            continue
        ignores = not line.startswith("!")
        if not ignores:
            line = line[1:]
        only_directories = line.endswith("/")
        line = line.removesuffix("/")
        whole_path = "/" in line
        names = _pattern(line.removeprefix("/")) if line else None
        if names is not None:
            rules.append(_Rule(names, ignores, only_directories, whole_path))
    return tuple(reversed(rules))


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8-sig", errors="replace", newline="") as file:
            return file.read()
    except OSError:
        return ""


def _git_folder(folder: str) -> str:
    """The folder with ``info/exclude``. A linked worktree's ``.git`` is a file that leads to it."""
    git = os.path.join(folder, ".git")
    if not os.path.isfile(git):
        return git
    private = os.path.normpath(os.path.join(folder, _read(git).removeprefix("gitdir:").strip()))
    return os.path.normpath(os.path.join(private, _read(os.path.join(private, "commondir")).strip()))


class IgnoreFiles:
    """Which entries of a walk under ``root`` the ignore files leave out. Folders come parents first."""

    def __init__(self, root: str) -> None:
        self._root = os.path.normpath(os.path.abspath(root))
        above: list[str] = []
        folder = self._root
        while (parent := os.path.dirname(folder)) != folder:
            above.append(folder := parent)
        level = _Level(False, ((), (), (), ()))
        for folder in reversed(above):
            level = self._enter(level, folder)
        self._levels = {os.path.dirname(self._root): level}

    @staticmethod
    def _enter(level: _Level, folder: str, names: set[str] | None = None) -> _Level:
        """The level of ``folder``, whose entries are ``names`` when the caller has them listed."""
        def has(name: str) -> bool:
            return name in names if names is not None else os.path.lexists(os.path.join(folder, name))

        in_repository, files = level
        paths = [os.path.join(folder, name) if has(name) else "" for name in _IGNORE_FILES]
        if has(".git"):  # The files of a repository around this one do not count here.
            in_repository, files = True, (*files[:_ANYWHERE], (), ())
            paths.append(os.path.join(_git_folder(folder), "info", "exclude"))
        elif not in_repository:
            del paths[_ANYWHERE:]
        for kind, path in enumerate(paths):
            if path and os.path.isfile(path) and (rules := _rules(_read(path))):
                files = (*files[:kind], (_IgnoreFile(folder, rules), *files[kind]), *files[kind + 1:])
        return _Level(in_repository, files)

    def keep(self, folder: str, directories: list[str], files: list[str]) -> tuple[list[str], list[str]]:
        """``directories`` and ``files`` of ``folder`` without the ignored ones."""
        folder = os.path.normpath(os.path.abspath(folder))
        level = self._enter(self._levels[os.path.dirname(folder)], folder, {*directories, *files})
        self._levels[folder] = level
        deciding = [
            (rule, prefix)
            for kind in level.files for file in kind
            for prefix in [folder[len(file.folder):].replace(os.sep, "/").strip("/")]
            for rule in file.rules
        ]
        if not deciding:
            return directories, files

        def ignored(name: str, is_directory: bool) -> bool:
            for rule, prefix in deciding:
                if rule.only_directories and not is_directory:
                    continue
                if rule.names.fullmatch(f"{prefix}/{name}" if rule.whole_path and prefix else name):
                    return rule.ignores
            return False

        return ([name for name in directories if not ignored(name, True)],
                [name for name in files if not ignored(name, False)])
