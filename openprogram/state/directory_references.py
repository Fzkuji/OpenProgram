"""Directory references: folders and repositories registered under a name.

A reference gives a folder outside the conversation's working directory a
short name every conversation can use: ``@docs`` or ``@docs/api/auth.md`` in
a message, a line in the system context that lists each name with its path,
and the agent's file and search tools reading it by absolute path. Design:
``docs/reference/design/runtime/session/directory-references.html``.

The registry is the ``references`` object of ``config.json``, one entry per
name, so it is per profile and survives restarts:

    "references": {
      "docs":   {"path": "/Users/me/product-docs", "description": "..."},
      "shared": {"path": "/Users/me/shared", "writable": true},
      "effect": {"repository": "https://github.com/Effect-TS/effect", "branch": "main"}
    }

A local entry names an existing folder. A repository entry is cloned once
into ``<state dir>/references/<host>/<path>[@<branch>]`` and updated only by
``refresh``. A reference is read-only unless the user marks a local one
writable; a cloned repository is always read-only, because ``refresh``
resets it.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

from openprogram.host._platform.language import tr
from openprogram.host._platform.filesystem import discard_folder, move_folder
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.host._platform.terminal import is_terminal
from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS, keep_long_paths
from openprogram.state.user import config as user_config

CONFIG_KEY = "references"
# A name is one path segment: what follows ``@`` up to the first ``/``.
_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
# Remote forms a repository reference accepts; anything else is a local path.
_SCP_REMOTE = re.compile(r"^[A-Za-z0-9._-]+@([A-Za-z0-9.-]+):(?!/)(.+)$")
_URL_SCHEMES = ("https://", "ssh://", "git://")
_BRANCH = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,200}$")
_GIT_TIMEOUT_SECONDS = 600


class ReferenceError(ValueError):
    """A reference that cannot be added, found or refreshed; the message says why."""


@dataclass(frozen=True)
class Reference:
    name: str
    path: str  # the absolute folder the name stands for
    writable: bool = False
    description: str = ""
    repository: str = ""  # set for a cloned repository
    branch: str = ""

    def to_view(self) -> dict:
        return {"name": self.name, "path": self.path, "writable": self.writable,
                "description": self.description, "repository": self.repository,
                "branch": self.branch}


# ── reading ────────────────────────────────────────────────────────────────

def list_references() -> list[Reference]:
    """Every registered reference, by name. Cheap: the config is parsed only
    when its bytes changed, so a turn may call this each time.

    A script's run has none: the folders are the profile owner's."""
    from openprogram.state.standalone import is_standalone_run
    if is_standalone_run():
        return []
    entries = user_config.read_config_value(CONFIG_KEY)
    if not isinstance(entries, dict):
        return []
    found = [_from_entry(name, entry) for name, entry in entries.items()]
    return sorted((item for item in found if item is not None), key=lambda item: item.name)


def get_reference(name: str) -> Reference | None:
    return next((item for item in list_references() if item.name == name), None)


def _from_entry(name, entry) -> Reference | None:
    if not isinstance(name, str) or not _NAME.match(name) or not isinstance(entry, dict):
        return None
    description = str(entry.get("description") or "")
    repository = entry.get("repository")
    if isinstance(repository, str) and repository:
        branch = str(entry.get("branch") or "")
        try:
            path = str(clone_path(repository, branch))
        except ReferenceError:
            return None
        return Reference(name, path, False, description, repository, branch)
    path = entry.get("path")
    if not isinstance(path, str) or not os.path.isabs(path):
        return None
    return Reference(name, os.path.normpath(path), entry.get("writable") is True, description)


# ── changing ───────────────────────────────────────────────────────────────

def is_remote(target: str) -> bool:
    """Whether ``target`` names a remote repository rather than a local folder."""
    return target.startswith(_URL_SCHEMES) or bool(_SCP_REMOTE.match(target))


def add_reference(name: str, target: str, *, writable: bool = False, description: str = "",
                  branch: str = "", base: str | None = None) -> Reference:
    """Register ``target`` under ``name`` and return it.

    ``target`` is a folder (absolute, ``~``, or relative to ``base``) or a
    remote repository URL, which is cloned before the name is saved. An
    existing name is replaced.
    """
    name = (name or "").strip()
    target = (target or "").strip()
    description = " ".join((description or "").split())
    if not _NAME.match(name):
        raise ReferenceError(tr(f"invalid reference name {name!r}: use letters, digits, '.', '_' or '-', "
                                "starting with a letter or digit",
                                f"引用名称 {name!r} 无效：只能使用字母、数字、“.”、“_”和“-”，并以字母或数字开头"))
    if not target:
        raise ReferenceError(tr("a reference needs a folder path or a repository URL", "引用需要文件夹路径或仓库地址"))
    if is_remote(target):
        if writable:
            raise ReferenceError(tr("a cloned repository is read-only: refresh resets it", "克隆的仓库是只读的：刷新会重置它"))
        if branch and not _BRANCH.match(branch):
            raise ReferenceError(tr(f"invalid branch name {branch!r}", f"分支名称 {branch!r} 无效"))
        destination = clone_path(target, branch)
        if not _is_cloned(destination):
            _clone(target, branch, destination)
        entry: dict = {"repository": target, **({"branch": branch} if branch else {})}
    else:
        if branch:
            raise ReferenceError(tr("--branch applies to a repository URL, not a folder",
                                    "--branch 只用于仓库地址，不用于文件夹"))
        expanded = os.path.expanduser(target)
        if not os.path.isabs(expanded):
            if base is None:
                raise ReferenceError(tr(f"give an absolute folder path, not {target!r}",
                                        f"请给出文件夹的绝对路径，而不是 {target!r}"))
            expanded = os.path.join(base, expanded)
        folder = os.path.normpath(os.path.abspath(expanded))
        if not os.path.isdir(folder):
            raise ReferenceError(tr(f"not a folder: {folder}", f"不是文件夹：{folder}"))
        entry = {"path": folder, **({"writable": True} if writable else {})}
    if description:
        entry["description"] = description

    def save(config: dict) -> None:
        references = config.get(CONFIG_KEY)
        if not isinstance(references, dict):
            references = {}
        references[name] = entry
        config[CONFIG_KEY] = dict(sorted(references.items()))

    user_config.update_config(save)
    found = get_reference(name)
    assert found is not None
    return found


def remove_reference(name: str) -> Reference:
    """Unregister ``name``; a clone no other reference uses is deleted too.

    Raises when a program still has a file of the clone open. The clone is
    then complete, and adding the repository again uses it.
    """
    found = get_reference(name)
    if found is None:
        raise ReferenceError(tr(f"no reference named {name!r}", f"没有名为 {name!r} 的引用"))

    def drop(config: dict) -> None:
        references = config.get(CONFIG_KEY)
        if isinstance(references, dict):
            references.pop(name, None)

    user_config.update_config(drop)
    if found.repository and not any(item.path == found.path for item in list_references()):
        cache = references_cache_root()
        clone = Path(found.path)
        if clone.is_dir() and clone.resolve().is_relative_to(cache.resolve()):
            _delete_clone(clone, tr(f"@{name} is removed, but its clone", f"@{name} 已移除，但它的克隆"))
    return found


def refresh_reference(name: str) -> Reference:
    """Bring a cloned repository up to its remote branch (clone it again if it went missing)."""
    found = get_reference(name)
    if found is None:
        raise ReferenceError(tr(f"no reference named {name!r}", f"没有名为 {name!r} 的引用"))
    if not found.repository:
        raise ReferenceError(tr(f"{name} is a local folder; only a cloned repository is refreshed",
                                f"{name} 是本地文件夹；只有克隆的仓库可以刷新"))
    destination = Path(found.path)
    if not _is_cloned(destination):
        _clone(found.repository, found.branch, destination)
        return found
    _git(["fetch", "--depth", "1", "origin", found.branch or "HEAD"], cwd=destination)
    _git(["reset", "--hard", "FETCH_HEAD"], cwd=destination)
    return found


# ── repositories ───────────────────────────────────────────────────────────

def references_cache_root() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir() / "references"


def clone_path(repository: str, branch: str = "") -> Path:
    """Where ``repository`` (at ``branch``) is cloned: one folder per remote and branch."""
    host, segments = _remote_parts(repository)
    base = references_cache_root().joinpath(host, *segments)
    return base.with_name(f"{base.name}@{quote(branch, safe='')}") if branch else base


def _remote_parts(repository: str) -> tuple[str, list[str]]:
    scp = _SCP_REMOTE.match(repository)
    if scp:
        host, path = scp.group(1), scp.group(2)
    elif repository.startswith(_URL_SCHEMES):
        parts = urlsplit(repository)
        host, path = parts.hostname or "", parts.path
    else:
        raise ReferenceError(tr(f"not a repository URL: {repository!r}", f"不是仓库地址：{repository!r}"))
    segments = [segment for segment in path.strip("/").split("/") if segment]
    if segments and segments[-1].endswith(".git"):
        segments[-1] = segments[-1][:-4]
    safe = re.compile(r"^[A-Za-z0-9._~-]+$")
    if (not host or not safe.match(host) or not segments
            or any(segment in {".", ".."} or not safe.match(segment) for segment in segments)):
        raise ReferenceError(tr(f"cannot place repository {repository!r}: unusual host or path",
                                f"无法为仓库 {repository!r} 确定存放位置：主机或路径不符合规则"))
    return host.lower(), segments


def _is_cloned(destination: Path) -> bool:
    return (destination / ".git" / "HEAD").is_file()


def _delete_clone(clone: Path, what: str) -> None:
    """Delete a clone whole, or leave it whole and raise."""
    try:
        discard_folder(clone, references_cache_root() / ".removed")
    except OSError as exc:
        raise ReferenceError(tr(f"{what} {clone} could not be deleted: {exc.strerror or exc}",
                                f"{what} {clone} 无法删除：{exc.strerror or exc}")) from exc


def _clone(repository: str, branch: str, destination: Path) -> None:
    """Clone ``repository`` into ``destination``.

    git writes ``.git/HEAD`` before it fetches anything, so the clone is made
    beside its place and moved there when it is complete. What an ended
    process leaves is then never taken for a clone.
    """
    destination.parent.mkdir(parents=True, exist_ok=True)
    # No repository or branch gives a folder a name with "+" in it.
    unfinished = destination.with_name(f"{destination.name}+unfinished")
    for left in (unfinished, destination):
        if left.exists():
            _delete_clone(left, tr("the unfinished clone", "未完成的克隆"))
    command = ["clone", "--depth", "1", "--single-branch"]
    if branch:
        command += ["--branch", branch]
    try:
        _git([*command, "--", repository, str(unfinished)], cwd=destination.parent)
        move_folder(unfinished, destination)
    except BaseException as exc:
        # Git leaves the clone when only its checkout failed, and when it was ended.
        if unfinished.exists():
            _delete_clone(unfinished, tr("the unfinished clone", "未完成的克隆"))
        if isinstance(exc, OSError):
            raise ReferenceError(tr(f"the clone could not be moved to {destination}: {exc.strerror or exc}",
                                    f"无法把克隆移动到 {destination}：{exc.strerror or exc}")) from exc
        raise

    def answer(*arguments: str) -> tuple[int, str]:
        result = _run_git(list(arguments), cwd=destination)
        return result.returncode, result.stdout

    keep_long_paths(str(destination), answer)


def _git(arguments: list[str], *, cwd: Path) -> None:
    result = _run_git(arguments, cwd=cwd)
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip().splitlines()
        raise ReferenceError(tr(f"git {arguments[0]} failed: {detail[-1] if detail else result.returncode}",
                                f"git {arguments[0]} 失败：{detail[-1] if detail else result.returncode}"))


def _run_git(arguments: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
    git = shutil.which("git")
    if git is None:
        raise ReferenceError(tr("git is not installed", "没有安装 git"))
    environment = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    # A clone fetches over the network only: no local or ext transports.
    command = [git, *LONG_PATH_OPTIONS, "-c", "protocol.file.allow=never", "-c", "protocol.ext.allow=never",
               *arguments]
    try:
        return run_with_deadline(command, cwd=cwd, env=environment, text=True, encoding="utf-8", errors="replace",
                                 timeout=_GIT_TIMEOUT_SECONDS, terminal=is_terminal(sys.stdin))
    except subprocess.TimeoutExpired as exc:
        raise ReferenceError(tr(f"git {arguments[0]} took longer than {_GIT_TIMEOUT_SECONDS} seconds",
                                f"git {arguments[0]} 超过 {_GIT_TIMEOUT_SECONDS} 秒没有完成")) from exc


# ── using ──────────────────────────────────────────────────────────────────

def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def resolve_mention(mention: str) -> tuple[Reference, Path] | None:
    """``(reference, absolute path)`` for ``name`` or ``name/sub/path``, or ``None``.

    ``None`` when the first segment names no reference, or when the rest
    leaves the reference's folder (``..``, or a symlink pointing out of it).
    The path need not exist.
    """
    text = (mention or "").replace("\\", "/")
    if "\0" in text:
        return None
    name, _, rest = text.partition("/")
    found = get_reference(name)
    if found is None:
        return None
    root = os.path.realpath(found.path)
    target = os.path.realpath(os.path.join(root, rest)) if rest else root
    if not _inside(target, root):
        return None
    return found, Path(target)


def writable_roots() -> tuple[str, ...]:
    """The folders of references the user marked writable."""
    return tuple(item.path for item in list_references() if item.writable)


def read_only_refusal(path: str, working_dirs=()) -> str | None:
    """Why writing ``path`` is refused, or ``None``.

    A write is refused when the closest folder holding ``path``, among the
    working directories and every reference, is a read-only reference. A
    working directory inside a read-only reference stays writable.
    """
    references = list_references()
    if not references or not path:
        return None
    target = os.path.realpath(os.path.expanduser(path))
    holders: list[tuple[int, Reference | None]] = []
    for item in references:
        root = os.path.realpath(item.path)
        if _inside(target, root):
            holders.append((len(root), item))
    if not any(item is not None and not item.writable for _, item in holders):
        return None
    for directory in working_dirs or ():
        try:
            root = os.path.realpath(os.path.expanduser(str(directory)))
        except (OSError, ValueError):
            continue
        if _inside(target, root):
            holders.append((len(root), None))
    _, closest = max(holders, key=lambda holder: (holder[0], holder[1] is None))
    if closest is None or closest.writable:
        return None
    return f"{target} is in the read-only reference @{closest.name}"


def prompt_line() -> str | None:
    """The system context's line naming every reference, or ``None`` with none.

    Built only from the registry, sorted by name, so it stays byte-identical
    from turn to turn until a reference is added or removed.
    """
    references = list_references()
    if not references:
        return None

    def describe(item: Reference) -> str:
        access = "writable" if item.writable else "read-only"
        about = f"; {item.description}" if item.description else ""
        return f"@{item.name} = {item.path} ({access}{about})"

    return ("References (`@name` or `@name/sub/path` in a message means that folder; read it with "
            "absolute paths): " + "; ".join(describe(item) for item in references))
