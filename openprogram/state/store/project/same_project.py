"""``same_as``: the text two computers compare to know they have one project.

Each computer computes it for its own projects; phone and web compare the
texts and never guess. The first of these that applies is a project's value:

1. the person's own choice (:data:`SEPARATE`, or the value of another project)
2. ``home`` for the home project
3. ``git:host/owner/name`` from the Git ``origin``, ``#subfolder`` below it
4. ``folder:<id>`` from ``.openprogram/project.json``, which two folders share
   only when one is a copy or both are kept in sync
5. nothing: the project is a row of its own

A name never counts. Within one computer at most one project has a value.

:func:`read_repository` reads the origin from the files of the repository,
without a Git process, when a project is registered and in the check behind a
listing. A listing takes the result from the registry (:func:`same_as_of`).
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import unicodedata
from pathlib import Path
from typing import Iterable, NamedTuple, Optional
from urllib.parse import quote, unquote, urlsplit

#: The choice "Show separately": the project has no value.
SEPARATE = "separate"
HOME = "home"
#: The longest value. The mesh compares fingerprints of at most this length.
MAX_LENGTH = 128

_GIT, _FOLDER = "git:", "folder:"
_VALUE = re.compile(r"home|(?:git|folder|chosen):[A-Za-z0-9_.~%/#-]+")
_MARKER = "marker:"
_CONFIG_LIMIT = 1024 * 1024


class Repository(NamedTuple):
    """What a project's folder says of the Git repository it is in."""

    #: ``git:host/owner/name#subfolder``; empty without an origin that counts.
    origin: str = ""
    #: The folder is in a linked worktree, not in the main checkout.
    worktree: bool = False


# The address


_URL_SCHEMES = {"ssh", "git", "git+ssh", "ssh+git", "http", "https", "ftp", "ftps"}
_SSH_SCHEMES = {"ssh", "git+ssh", "ssh+git"}
#: Second names under which the hosting services document their own repositories.
_HOST_ALIASES = {
    "www.github.com": "github.com",
    "ssh.github.com": "github.com",
    "altssh.gitlab.com": "gitlab.com",
    "altssh.bitbucket.org": "bitbucket.org",
}
_SCP_ADDRESS = re.compile(r"(?:(?P<user>[^@/]*)@)?(?P<host>\[[^\]]+\]|[^:/@\\]+):(?P<path>.+)")


def _names_this_computer(host: str) -> bool:
    return (host in {"localhost", "::1", "0.0.0.0", "::"} or host.endswith(".localhost")
            or re.fullmatch(r"127(?:\.\d+){3}", host) is not None)


def origin_key(address: str) -> str:
    """``host/owner/name`` of a Git address, equal for its SSH and HTTPS forms.

    Empty for an address that names a repository on one computer only: a local
    path, ``localhost``, or a path below the home folder of a personal account.
    User, password, port and query are not part of it. Upper and lower case
    are one, as on every hosting service.
    """
    address = address.strip()
    user: Optional[str] = None
    if "://" in address:
        try:
            parts = urlsplit(address)
            host, user, path = parts.hostname or "", parts.username, unquote(parts.path)
            _ = parts.port  # ValueError when it is no number: the host is then the user of an unescaped password.
        except ValueError:
            return ""
        scheme = parts.scheme.lower()
        if scheme not in _URL_SCHEMES or "@" in parts.query + parts.fragment:
            return ""  # "@" behind the path: what came before it is login data with an unescaped "?" or "#"
        in_account = scheme in _SSH_SCHEMES and path.startswith("/~")
    else:
        found = _SCP_ADDRESS.fullmatch(address)
        # "C:/work" is a drive, and "helper::address" starts a program.
        if found is None or len(found["host"]) < 2 or found["path"].startswith(":"):
            return ""
        user, host, path = found["user"], found["host"].strip("[]"), found["path"]
        host = re.sub(r"^([^:]+):\d+$", r"\1", host).lower()
        in_account = not path.startswith("/")
    if in_account and user != "git":
        return ""
    path = unicodedata.normalize("NFC", path).strip("/").lower()
    path = path.removesuffix(".git").rstrip("/")
    pieces = [piece for piece in path.split("/") if piece]
    # An "@" in the path is the rest of a password with an unescaped slash.
    if not host or _names_this_computer(host) or not pieces or "@" in path or {".", ".."} & set(pieces):
        return ""
    host = _HOST_ALIASES.get(host, host)
    return "/".join(quote(piece, safe="") for piece in (host, *pieces))


# The repository's files


def _read_text(path: Path) -> str:
    """A regular file's text; a pipe or device in its place is never opened."""
    if not stat.S_ISREG(path.stat().st_mode):
        raise FileNotFoundError(path)
    with path.open(encoding="utf-8", errors="replace") as stream:
        return stream.read(_CONFIG_LIMIT)


_SECTION = re.compile(r"\s*\[\s*([A-Za-z0-9.-]+)\s*(?:\"((?:[^\"\\]|\\.)*)\"\s*)?\]")
_NAME = re.compile(r"\s*([A-Za-z][A-Za-z0-9-]*)\s*=[ \t]*")


def _config_value(text: str, at: int) -> tuple[str, int]:
    """The value at ``at`` as ``git config`` reads it, and where it ends."""
    value, kept, quoted = "", 0, False
    while at < len(text) and text[at] != "\n":
        char = text[at]
        at += 1
        if char == "\\" and at < len(text):
            char = text[at]
            at += 1
            if char != "\n":
                value += {"n": "\n", "t": "\t", "b": "\b"}.get(char, char)
                kept = len(value)
        elif char == '"':
            quoted = not quoted
            kept = len(value)
        elif char in "#;" and not quoted:
            end = text.find("\n", at)
            at = len(text) if end < 0 else end
        else:
            value += char
            if quoted or not char.isspace():
                kept = len(value)
    return value[:kept], at


def _origin_address(config: str) -> str:
    """The first ``remote.origin.url``, the one Git fetches from."""
    addresses: list[str] = []
    in_origin, at = False, 0
    while at < len(config):
        section = _SECTION.match(config, at)
        if section is not None:
            in_origin = section[1].lower() == "remote" and section[2] == "origin"
            at = section.end()
            continue
        name = _NAME.match(config, at)
        if name is None:
            end = config.find("\n", at)
            at = len(config) if end < 0 else end + 1
            continue
        value, at = _config_value(config, name.end())
        if in_origin and name[1].lower() == "url":
            # An empty value clears the ones before it.
            addresses = [*addresses, value] if value else []
    return addresses[0] if addresses else ""


def _linked(entry: Path) -> tuple[Path, bool]:
    """The folder of the config a ``.git`` file leads to, and whether it is a worktree's."""
    line = _read_text(entry).strip()
    if not line.startswith("gitdir:"):
        raise FileNotFoundError(entry)
    admin = entry.parent / line.removeprefix("gitdir:").strip()
    try:
        return admin / _read_text(admin / "commondir").strip(), True
    except FileNotFoundError:
        return admin, False  # a submodule: its own repository


def read_repository(folder: str | Path) -> Optional[Repository]:
    """The repository ``folder`` is in, read from its files.

    ``None`` when that cannot be told now (a drive that is away, a folder that
    may not be read): the caller keeps what it knew. A repository at the home
    folder or above it does not count, since it holds settings and not the
    projects below it.
    """
    folder = Path(folder).expanduser()
    # A registered folder's links are resolved, so both forms of the home folder count.
    outside = {place for home in (Path.home(), Path.home().resolve()) for place in (home, *home.parents)}
    try:
        if not folder.is_dir():
            return None
        for root in (folder, *folder.parents):
            if root in outside:
                break
            entry = root / ".git"
            try:
                kind = entry.stat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                continue
            linked = not stat.S_ISDIR(kind)
            try:
                common, worktree = _linked(entry) if linked else (entry, False)
                config = _read_text(common / "config")
            except FileNotFoundError:
                if linked:
                    return None  # the main checkout is away
                continue  # an empty .git is no repository, for Git neither
            return _repository(config, folder, root, worktree)
    except OSError:
        return None
    return Repository()


def _repository(config: str, folder: Path, root: Path, worktree: bool) -> Repository:
    key = origin_key(_origin_address(config))
    if not key:
        return Repository(worktree=worktree)
    subfolder = unicodedata.normalize("NFC", folder.relative_to(root).as_posix())
    if subfolder != ".":
        key += "#" + quote(subfolder)
    return Repository(_bounded(_GIT + key), worktree)


def _bounded(value: str) -> str:
    if len(value) <= MAX_LENGTH:
        return value
    return _GIT + "sha256-" + hashlib.sha256(value.encode()).hexdigest()


# The value


def checked_choice(choice: object) -> str:
    """The person's choice as it is stored; ``""`` leaves it to the rules."""
    if choice in ("", SEPARATE):
        return str(choice)
    if not isinstance(choice, str) or len(choice) > MAX_LENGTH or _VALUE.fullmatch(choice) is None:
        raise ValueError("invalid project same_as_choice")
    return choice


def _of_folder(project) -> str:
    identity = getattr(project, "directory_identity", "") or ""
    return _FOLDER + identity.removeprefix(_MARKER) if identity.startswith(_MARKER) else ""


def same_as_of(projects: Iterable) -> dict[str, str]:
    """``{project id: same_as}`` for all projects of one computer, in the order they were registered.

    Reads only the records. A value goes to one project: a shown one before a
    removed one, the main checkout before its worktrees, then the first
    registered.
    """
    ranked = sorted(projects, key=lambda p: (bool(getattr(p, "hidden", False)), bool(getattr(p, "git_worktree", False))))
    values = {project.id: "" for project in ranked}
    taken = {""}

    def give(project, value: str) -> None:
        if not values[project.id] and value not in taken:
            values[project.id] = value
            taken.add(value)

    by_rule = []
    for project in ranked:
        choice = getattr(project, "same_as_choice", "") or ""
        if not choice:
            by_rule.append(project)
        elif choice != SEPARATE:
            give(project, choice)
    for rule in (lambda p: HOME if p.is_default else "",
                 lambda p: getattr(p, "git_origin", "") or "",
                 _of_folder):
        for project in by_rule:
            give(project, rule(project))
    return values


__all__ = [
    "HOME",
    "MAX_LENGTH",
    "Repository",
    "SEPARATE",
    "checked_choice",
    "origin_key",
    "read_repository",
    "same_as_of",
]
