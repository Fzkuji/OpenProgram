"""The folder of a conversation as one Git bundle, and its place on the computer it arrives on.

The bundle has the commit the folder is at and one more with its uncommitted
and untracked files. Both are made in a repository of their own beside the
move, which borrows the objects of the folder's: nothing is written into the
person's repository, not even its index. A folder without Git, or with a
shortened history, goes as one commit with its files.

Git repositories inside the folder are left out, each has a history of its
own. Files Git ignores stay too, but for the ones the person names, which go
beside the bundle and are written only where no such file is.

On the other side the bundle becomes, in this order: the project itself when
it has no changes and only has to go forward; a worktree of its own beside a
project that has moved on; or a new folder. No file and no commit there is
overwritten in any of them: a project with a file in the way that no commit
has, such as one Git ignores there, does not go forward. The uncommitted
files are uncommitted again.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import stat
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

from openprogram.host._platform.disk_space import has_room
from openprogram.host._platform.filesystem import remove_tree
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS, keep_long_paths

_log = logging.getLogger(__name__)

#: No hook, no program and no address of a repository runs while its files are read or written.
_OPTIONS = (*LONG_PATH_OPTIONS, "-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false", "-c", "gc.auto=0",
            "-c", "protocol.allow=never", "-c", "protocol.file.allow=always", "-c", "commit.gpgSign=false",
            "-c", "advice.addEmbeddedRepo=false", "-c", "core.quotePath=false")
#: How the repository wants its files read, which its own configuration says.
_READ_AS = ("core.autocrlf", "core.eol", "core.filemode", "core.symlinks", "core.ignorecase", "core.precomposeunicode",
            "core.excludesfile", "core.safecrlf")
_IDENTITY = {"GIT_AUTHOR_NAME": "OpenProgram", "GIT_AUTHOR_EMAIL": "agent@openprogram.local",
             "GIT_COMMITTER_NAME": "OpenProgram", "GIT_COMMITTER_EMAIL": "agent@openprogram.local"}
_HEAD, _WORK = "refs/openprogram/head", "refs/openprogram/work"
_SECONDS = 1200.0
#: A larger package is not carried by the connection of a page; Git does that better.
MAX_BYTES = 4 * 1024 ** 3
#: So many commits of the other computer are named to leave out what it has.
MAX_KNOWN = 400
#: So many projects are looked into for the one a conversation belongs to.
_MAX_PROJECTS = 60
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
#: A folder with more files, or more of them that are in no commit, is no project somebody works in.
MAX_FILES = 200_000
#: What can go along of the files Git ignores: single small ones, such as ``.env``. A folder of them is built anew.
IGNORED_FILE, MAX_IGNORED, MAX_IGNORED_BYTES = "ignored.zip", 40, 1024 * 1024
BUNDLE = "project.bundle"
#: In the ``.git`` of a new folder until it is complete, with the move it belongs to.
_UNFINISHED = "openprogram-move"


class NotPlaced(Exception):
    """The files cannot go or cannot be placed; ``code`` for the clients, the message for people."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


def _remove(folder: Path) -> None:
    if folder.exists():
        remove_tree(folder)


def _git(folder: str | Path, *args: str, env: Optional[Mapping[str, str]] = None, timeout: float = 120.0) -> tuple[int, str, str]:
    env = {**os.environ, "GIT_LFS_SKIP_SMUDGE": "1", "GIT_NO_LAZY_FETCH": "1", **(env or {})}
    done = run_with_deadline(["git", *_OPTIONS, *args], cwd=str(folder), env=env, timeout=timeout,
                             text=True, encoding="utf-8", errors="surrogateescape")
    return done.returncode, done.stdout, done.stderr


def _ok(folder: str | Path, *args: str, **more: Any) -> str:
    code, out, err = _git(folder, *args, **more)
    if code:
        raise NotPlaced("git", (err.strip() or out.strip() or f"git {args[0]} failed").encode("utf-8", "replace").decode()[-600:])
    return out.strip()


def _asked(folder: str | Path, *args: str) -> str:
    code, out, _err = _git(folder, *args)
    return out.strip() if code == 0 else ""


def _open_address(url: str) -> str:
    """The address of a remote without the name and password somebody wrote into it."""
    parts = urlsplit(url)
    if parts.scheme in ("http", "https") and "@" in parts.netloc:
        return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))
    return url


def _top(folder: str | Path) -> str:
    return _asked(folder, "rev-parse", "--show-toplevel") if shutil.which("git") else ""


# --- the folder that is left ---------------------------------------------------------

def _plain_files(folder: str | Path) -> Iterator[tuple[str, Path]]:
    """The files of a folder without Git, and each repository inside it with a slash behind its name."""
    root = Path(folder)
    for at, folders, names in os.walk(root):
        below = Path(at)
        if below != root and (".git" in folders or ".git" in names):
            folders.clear()
            yield below.relative_to(root).as_posix() + "/", below
            continue
        folders[:] = sorted(name for name in folders if name not in (".git", ".openprogram"))
        for name in names:
            yield (below / name).relative_to(root).as_posix(), below / name


def _measure(files: Iterable[tuple[str, Path]]) -> dict[str, Any]:
    """How much these files are, whether that is too much, the repositories among them, and a stamp that is another one
    after a change of any of them."""
    size, count, nested, stamp = 0, 0, [], hashlib.sha256()
    for name, path in files:
        if name.endswith("/"):
            nested.append(name.rstrip("/"))
            continue
        try:
            facts = path.lstat()
        except OSError:
            continue        # removed, which the list of changes says
        count += 1
        size += facts.st_size if stat.S_ISREG(facts.st_mode) else 0
        stamp.update(f"{name}\0{facts.st_size}\0{facts.st_mtime_ns}\0".encode("utf-8", "surrogateescape"))
        if size > MAX_BYTES or count > MAX_FILES:
            return {"files": count, "bytes": size, "too_large": True, "nested": nested[:8], "stamp": ""}
    return {"files": count, "bytes": size, "too_large": False, "nested": nested[:8], "stamp": stamp.hexdigest()}


def _names(top: str | Path, *args: str) -> list[str]:
    code, out, _err = _git(top, *args, timeout=300.0)
    return [name for name in out.split("\0") if name] if code == 0 else []


def _ignored_files(top: str | Path, ignored: Iterable[str]) -> list[dict[str, Any]]:
    """The files a person may want to take along all the same. The project's own commands and plugin pins are in a
    folder that ignores itself."""
    top, found = Path(top), []
    own = top / ".openprogram"
    commands = sorted((own / "commands").rglob("*.md")) if (own / "commands").is_dir() else []
    for name in (*ignored, *(path.relative_to(top).as_posix() for path in (*commands, own / "plugins.json"))):
        path = top / name
        try:
            facts = path.lstat()
        except OSError:
            continue
        if stat.S_ISREG(facts.st_mode) and facts.st_size <= MAX_IGNORED_BYTES:
            found.append({"path": name, "size": facts.st_size})
            if len(found) == MAX_IGNORED:
                break
    return found

def describe(folder: str | Path) -> dict[str, Any]:
    """What a person and the other computer have to know of a folder before it goes. Changes nothing."""
    folder = Path(folder)
    if not folder.is_dir():
        return {"kind": "missing", "name": folder.name}
    if not shutil.which("git"):
        return {"kind": "no_git", "name": folder.name}
    top = _top(folder)
    head = _asked(top, "rev-parse", "-q", "--verify", "HEAD^{commit}") if top else ""
    facts: dict[str, Any] = {"kind": "git" if head else "plain", "name": Path(top).name if head else folder.name, "changed": 0,
                             "untracked": 0, "ignored": [], "inside": ""}
    if not head:
        return {**facts, **_measure(_plain_files(folder)), "ignored_files": _ignored_files(folder, ())}
    status = _git(top, "status", "--porcelain=v1", "-z", "--ignored=traditional", "--untracked-files=normal", timeout=300.0)[1]
    rows = [row for row in status.split("\0") if len(row) > 3 and row[2] == " "]
    ignored = [row[3:] for row in rows if row[:2] == "!!" and not row[3:].startswith(".openprogram")]
    branch = _asked(top, "symbolic-ref", "-q", "--short", "HEAD")
    open_files = dict.fromkeys((*_names(top, "ls-files", "-z", "-m", "-o", "--exclude-standard"),
                                *_names(top, "diff", "--cached", "--name-only", "-z")))
    measured = _measure((name, Path(top) / name) for name in open_files)
    remotes = {name: _open_address(_asked(top, "config", "--get", f"remote.{name}.url"))
               for name in _asked(top, "remote").splitlines()[:20]}
    facts.update(
        bytes=measured["bytes"], too_large=measured["too_large"], nested=measured["nested"],
        stamp=hashlib.sha256(f"{head}\0{status}\0{measured['stamp']}".encode("utf-8", "surrogateescape")).hexdigest(),
        ignored_files=_ignored_files(top, ignored), stashes=len(_asked(top, "stash", "list", "--format=%H").split()),
        head=head, branch=branch, inside=os.path.relpath(os.path.realpath(folder), os.path.realpath(top)).replace(os.sep, "/"),
        roots=_asked(top, "rev-list", "--max-parents=0", "HEAD").split()[:20],
        remotes={name: url for name, url in remotes.items() if url},
        untracked=sum(row[:2] == "??" for row in rows), changed=sum(row[:2] not in ("??", "!!") for row in rows),
        ignored=ignored[:8], ignored_count=len(ignored),
        shallow=_asked(top, "rev-parse", "--is-shallow-repository") == "true",
        submodules=(Path(top) / ".gitmodules").is_file(),
        lfs="filter=lfs" in _text(Path(top) / ".gitattributes"),
        busy=any(Path(_asked(top, "rev-parse", "--path-format=absolute", "--git-path", name) or "-").exists()
                 for name in ("MERGE_HEAD", "rebase-merge", "rebase-apply", "CHERRY_PICK_HEAD")),
    )
    return facts


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _own_repository(top: str, folder: Path, *, borrow: bool = True) -> dict[str, str]:
    """A repository at ``folder`` that reads the files of ``top`` as its own does; the environment to use it."""
    _remove(folder)
    known = bool(_top(top)) and borrow
    form = _asked(top, "rev-parse", "--show-object-format") if known else ""
    _ok(folder.parent, "init", "-q", "--bare", *([f"--object-format={form}"] if form else []), str(folder))
    (folder / "info").mkdir(exist_ok=True)
    exclude = ".openprogram/\n"
    if known:
        objects = _ok(top, "rev-parse", "--path-format=absolute", "--git-path", "objects")
        (folder / "objects" / "info").mkdir(exist_ok=True)
        (folder / "objects" / "info" / "alternates").write_text(objects + "\n", encoding="utf-8", newline="\n")
        exclude += _text(Path(_asked(top, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude") or "-"))
        for name in _READ_AS:
            value = _asked(top, "config", "--get", name)
            if value:
                _ok(folder, "config", name, value)
    (folder / "info" / "exclude").write_text(exclude, encoding="utf-8", newline="\n")
    return {"GIT_DIR": str(folder), "GIT_WORK_TREE": top, "GIT_INDEX_FILE": str(folder / "index")}


def _tree(top: str, env: Mapping[str, str], start: str, nested: Optional[Iterable[str]] = None) -> str:
    """The tree of the files as they are now. The own index is begun from the folder's, which knows what is unchanged.

    Repositories inside it are left out, or Git would note a commit nobody can fetch. A folder without Git goes
    whole: a ``.gitignore`` in it ignores nothing there.
    """
    if start:
        index = _asked(top, "rev-parse", "--path-format=absolute", "--git-path", "index")
        try:
            # With its time: Git reads a file again that was written in the same moment as the index.
            shutil.copy2(index, env["GIT_INDEX_FILE"])
            _ok(top, "update-index", "--no-split-index", env=env, timeout=_SECONDS)
        except (OSError, NotPlaced):
            Path(env["GIT_INDEX_FILE"]).unlink(missing_ok=True)
            _ok(top, "read-tree", start, env=env, timeout=_SECONDS)
    if nested is None:
        nested = [name.rstrip("/") for name, _path in _plain_files(top) if name.endswith("/")] if not start else [
            name.rstrip("/") for name in _names(top, "ls-files", "-z", "-o", "--exclude-standard") if name.endswith("/")]
    wanted = Path(env["GIT_DIR"]) / "wanted"
    wanted.write_bytes(b"\0".join([b".", *(f":(exclude,literal){name}".encode("utf-8", "surrogateescape")
                                           for name in (*([] if start else [".openprogram"]), *nested))]))
    _ok(top, "add", "-A", *([] if start else ["-f"]), f"--pathspec-from-file={wanted}", "--pathspec-file-nul",
        env=env, timeout=_SECONDS)
    return _ok(top, "write-tree", env=env, timeout=_SECONDS)


def pack(folder: str | Path, facts: Mapping[str, Any], known: Iterable[str], out: Path) -> dict[str, Any]:
    """Write ``project.bundle`` into ``out``. ``known`` are commits the other computer has: they are left out.

    Returns the commit of the folder, the one with its uncommitted files, and the bundle's name, "" when the other
    computer has both already.
    """
    folder = str(folder)
    whole = facts.get("kind") == "git" and not facts.get("shallow")
    top = _top(folder) if facts.get("kind") == "git" else folder
    own = out / "git"
    env = _own_repository(top, own, borrow=facts.get("kind") == "git")
    try:
        head = _ok(top, "rev-parse", "HEAD^{commit}") if whole else ""
        tree = _tree(top, env, head)
        if head and tree == _ok(top, "rev-parse", f"{head}^{{tree}}"):
            work = head
        else:
            work = _ok(top, "commit-tree", tree, *(["-p", head] if head else []), "-m",
                       "Uncommitted files" if head else "Files", env={**env, **_IDENTITY})
        head = head or work
        _ok(top, "update-ref", _HEAD, head, env=env)
        _ok(top, "update-ref", _WORK, work, env=env)
        has = [commit for commit in list(known)[:MAX_KNOWN] if _COMMIT.fullmatch(str(commit))
               and _git(top, "cat-file", "-e", f"{commit}^{{commit}}", env=env)[0] == 0]
        needed = _ok(top, "rev-list", "--count", _HEAD, _WORK, *(f"^{commit}" for commit in has), env=env, timeout=_SECONDS)
        bundle = out / BUNDLE
        if needed != "0":
            _ok(top, "bundle", "create", "-q", str(bundle), _HEAD, _WORK, *(f"^{commit}" for commit in has), env=env, timeout=_SECONDS)
            if bundle.stat().st_size > MAX_BYTES:
                bundle.unlink()
                raise NotPlaced("too_large", "The project is larger than 4 GB. Clone it on the other computer first; "
                                "then only the changes go along.")
        return {"head": head, "work": work, "tree": tree, "whole": whole, "bundle": bundle.name if needed != "0" else ""}
    finally:
        _remove(own)


def pack_ignored(folder: str | Path, names: Iterable[str], out: Path) -> str:
    """Write these files, which Git ignores, into ``out``; the name of the package, "" without any."""
    facts = describe(folder)
    top = _top(folder) if facts["kind"] == "git" else folder
    offered = {row["path"] for row in facts.get("ignored_files") or ()}
    chosen = [name for name in names if name in offered]
    if not chosen:
        return ""
    with zipfile.ZipFile(out / IGNORED_FILE, "w", zipfile.ZIP_DEFLATED) as packed:
        for name in chosen:
            packed.write(Path(top) / name, name)
    return IGNORED_FILE


def _place_ignored(top: str | Path, package: Path, *, again: bool = False) -> dict[str, list[str]]:
    """Write the files of ``package`` below ``top`` where none is; which were written, and which were there already.
    ``again``: one that is there with the same content was written by the try that ended."""
    from openprogram.host._platform.filesystem import publish_new_file
    from .items import Refused, _names_allowed

    written, there = [], []
    with zipfile.ZipFile(package) as packed:
        for entry in packed.infolist()[:MAX_IGNORED]:
            name = entry.filename
            try:
                if ".git" in PurePosixPath(name.lower()).parts or entry.file_size > MAX_IGNORED_BYTES:
                    raise Refused("bad_name")
                path = _names_allowed(Path(top), name)
                content = packed.read(entry)
                if again and path.is_file() and path.read_bytes() == content:
                    written.append(name)
                    continue
                if os.path.lexists(path):
                    raise FileExistsError(name)
                path.parent.mkdir(parents=True, exist_ok=True)
                part = package.with_name("ignored-part")    # whole, or not there, when the process ends
                part.write_bytes(content)
                if part.stat().st_dev != path.parent.stat().st_dev:
                    beside = path.with_name(f".{path.name}.openprogram-part")
                    shutil.move(part, beside)
                    part = beside
                try:
                    publish_new_file(part, path)
                finally:
                    part.unlink(missing_ok=True)
                written.append(name)
            except (Refused, OSError):
                there.append(name)
    return {"written": written, "kept": there}


# --- the computer it arrives on ------------------------------------------------------------

def _projects() -> list[Any]:
    from openprogram.state.store.project import project_store
    return [project for project in project_store._here_projects() if Path(project.path).is_dir()]


def _free_name(parent: Path, name: str) -> Path:
    for number in range(1, 1000):
        path = parent / (name if number == 1 else f"{name}-{number}")
        if not path.exists():
            return path
    return parent / name


def new_place(name: str) -> str:
    """Where a new project would go: beside the projects that are here, else below the home folder."""
    parents: dict[str, int] = {}
    home = Path.home()
    for project in _projects():
        parent = Path(project.path).resolve().parent
        if parent != parent.parent and not (parent / ".git").exists():
            parents[str(parent)] = parents.get(str(parent), 0) + 1
    parent = Path(max(parents, key=lambda path: parents[path])) if parents else home
    clean = re.sub(r"[^\w.-]+", "-", name).strip("-. ") or "project"
    return str(_free_name(parent, clean))


def places(facts: Mapping[str, Any], original: Optional[Mapping[str, str]] = None) -> dict[str, Any]:
    """Where the folder can go on this computer. Nothing is written.

    ``here`` is the project it belongs to, when there is one: the same first commit, or for a folder without Git the
    one it came from. ``known`` are commits the package can leave out.
    """
    answer: dict[str, Any] = {"here": None, "new": "", "known": []}
    if not shutil.which("git"):
        return {**answer, "refused": "no_git"}
    answer["new"] = new_place(str(facts.get("name") or "project"))
    roots = [root for root in facts.get("roots") or () if _COMMIT.fullmatch(str(root))]
    addresses = set((facts.get("remotes") or {}).values())
    if original and original.get("project_id"):
        found = _original(original)
        if found is not None:
            return {**answer, "here": found}
    if not roots:
        return answer

    def likely(project: Any) -> tuple[bool, bool]:
        return (project.id != (original or {}).get("project_id"), Path(project.path).name != facts.get("name"))
    for project in sorted(_projects(), key=likely)[:_MAX_PROJECTS]:
        top = _top(project.path)
        if not top or not all(_git(top, "cat-file", "-e", f"{root}^{{commit}}")[0] == 0 for root in roots):
            continue
        head = _asked(top, "rev-parse", "-q", "--verify", "HEAD^{commit}")
        same = bool(addresses & {_open_address(url) for url in _asked(top, "config", "--get-regexp", r"^remote\..*\.url$").split()})
        answer["here"] = {
            "project_id": project.id, "name": project.name, "path": project.path, "head": head, "same_remote": same,
            "branch": _asked(top, "symbolic-ref", "-q", "--short", "HEAD"),
            "changes": len(_asked(top, "status", "--porcelain").splitlines()),
        }
        tips = _asked(top, "for-each-ref", "--sort=-committerdate", f"--count={MAX_KNOWN - 1}", "--format=%(objectname)",
                      "refs/heads", "refs/remotes")
        answer["known"] = list(dict.fromkeys([head, *tips.split()]))
        break
    return answer


def _original(original: Mapping[str, str]) -> Optional[dict[str, Any]]:
    """The folder without Git that these files were taken from, when nobody changed it since."""
    from openprogram.state.store.project import project_store

    project = project_store.get_project(str(original["project_id"]))
    if project is None or not original.get("tree") or not Path(project.path).is_dir() or _asked(project.path, "rev-parse", "HEAD"):
        return None
    return {"project_id": project.id, "name": project.name, "path": project.path, "head": "", "branch": "", "changes": 0,
            "same_remote": True, "tree": original["tree"]}


def can_go_forward(folder: str | Path, facts: Mapping[str, Any], place: Mapping[str, Any]) -> bool:
    """Whether the other computer's project only has to be brought forward to be where this folder is."""
    head = str(place.get("head") or "")
    if place.get("tree"):
        return True
    if place.get("changes") or not head or facts.get("shallow") or facts.get("kind") != "git" or place.get("branch") != facts.get("branch"):
        return False
    return bool(_COMMIT.fullmatch(head)) and _git(folder, "merge-base", "--is-ancestor", head, str(facts["head"]))[0] == 0


def _fetch(top: str | Path, bundle: Optional[Path], packed: Mapping[str, Any], name: str, env: Optional[Mapping[str, str]] = None) -> tuple[str, str]:
    """Bring both commits into the repository under names of their own; the two names."""
    head, work = f"refs/openprogram/moves/{name}/head", f"refs/openprogram/moves/{name}/work"
    if bundle is not None:
        # Git leaves a name out of a bundle when its commit is one the package need not have: that commit is here.
        came = {line.partition(" ")[2] for line in _ok(top, "bundle", "list-heads", str(bundle), env=env).splitlines()}
        _ok(top, "fetch", "-q", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules", str(bundle),
            *(f"+{name}:{ref}" for name, ref in ((_HEAD, head), (_WORK, work)) if name in came), env=env, timeout=_SECONDS)
    for ref, commit in ((head, packed["head"]), (work, packed["work"])):
        if not _COMMIT.fullmatch(str(commit)):
            raise NotPlaced("git", "the package names no commit")
        _ok(top, "update-ref", ref, commit, env=env)
    return head, work


def _forget(top: str | Path, name: str) -> None:
    for part in ("head", "work"):
        _git(top, "update-ref", "-d", f"refs/openprogram/moves/{name}/{part}")


def _in_the_way(top: str | Path, before: str, after: Iterable[str], env: Optional[Mapping[str, str]] = None) -> str:
    """A file in the folder that going from the commit or tree ``before`` to those of ``after`` would replace although
    ``before`` does not have it, "" for none. Git asks nobody about such a file when it ignores it."""
    def names(tree: str) -> set[str]:
        return set(_ok(top, "ls-tree", "-r", "-z", "--name-only", tree, env=env, timeout=_SECONDS).split("\0")) - {""}

    root, known = Path(top), names(before)
    by_case = {name.casefold(): name for name in known}
    for name in sorted(set().union(*map(names, after)) - known):
        parts = PurePosixPath(name).parts
        for depth in range(1, len(parts) + 1):
            here, path = "/".join(parts[:depth]), root.joinpath(*parts[:depth])
            if not os.path.lexists(path):
                break
            if path.is_dir() and not path.is_symlink():
                if depth == len(parts):     # a file takes the place of the folder
                    for at, _folders, files in os.walk(path):
                        for file in files:
                            if (inside := (Path(at) / file).relative_to(root).as_posix()) not in known:
                                return inside
                continue
            # Another case of a name it has is the same file on most disks of macOS and Windows.
            same = by_case.get(here.casefold())
            if here not in known and not (same and os.path.lexists(root / same) and os.path.samestat(
                    path.lstat(), (root / same).lstat())):
                return here
            break
    return ""


def _refuse_to_replace(name: str, project: Any) -> None:
    if name:
        raise NotPlaced("in_the_way", f"{name} in {project.path} is in no commit there and would be replaced, so nothing "
                                      "was changed. Choose a worktree or a new folder.")


def _lay_out(top: str | Path, packed: Mapping[str, Any], work: str) -> None:
    """The uncommitted files, uncommitted: written beside the checkout's own, which has none."""
    if packed["work"] != packed["head"]:
        _ok(top, "read-tree", "-m", "-u", "HEAD", work, timeout=_SECONDS)
        _ok(top, "read-tree", "HEAD", timeout=_SECONDS)
        _git(top, "update-index", "-q", "--refresh", timeout=_SECONDS)


def _branch_name(top: str | Path, wanted: str) -> str:
    wanted = re.sub(r"[^\w./-]+", "-", wanted).strip("-./") or "moved"
    for number in range(1, 1000):
        name = wanted if number == 1 else f"{wanted}-{number}"
        if _git(top, "check-ref-format", "--branch", name)[0]:
            wanted, name = "moved", "moved"
        if _git(top, "rev-parse", "-q", "--verify", f"refs/heads/{name}")[0]:
            return name
    raise NotPlaced("git", "no name is free for the branch")


def place(choice: Mapping[str, Any], facts: Mapping[str, Any], packed: Mapping[str, Any], bundle: Optional[Path],
          *, name: str, session_id: str, computer: str, scratch: Path,
          note: Callable[..., None] = lambda **_facts: None) -> dict[str, Any]:
    """Put the files where ``choice`` says: ``how`` is ``forward``, ``worktree`` or ``new``. :func:`complete` does the rest.

    Returns the project's id, the folder and how it was done. When it fails nothing of it stays. ``note`` keeps what the
    next try needs when the process ends: ``worktree`` before one is made (:func:`forget_worktree`), and ``project``,
    the answer, as soon as it holds. ``scratch`` is a folder for the time of the work.
    """
    placed = _placed(choice, facts, packed, bundle, name=name, session_id=session_id, computer=computer, scratch=scratch, note=note)
    note(project=placed)
    return placed


def complete(placed: Mapping[str, Any], ignored: Optional[Path], session_id: str, *, again: bool = False) -> dict[str, Any]:
    """What a placed project gets besides its files. It can be done ``again`` when the process ended meanwhile."""
    folder = placed["folder"]
    top = Path(_top(folder) or folder)
    if placed["how"] == "new":
        (top / ".git" / _UNFINISHED).unlink(missing_ok=True)
    came = {"ignored": _place_ignored(top, ignored, again=again)} if ignored is not None else {}
    if placed["how"] == "worktree":
        from openprogram.host.project_commands import prepare_new
        from openprogram.runtime.execution.run_control import as_conversation

        as_conversation(session_id, lambda: prepare_new(folder))
    return {**placed, **came}


def forget_worktree(begun: Mapping[str, str]) -> None:
    """Remove the worktree of a try that ended before its files were in it. Nobody was told of it."""
    from openprogram.state.worktree.manager import get_manager

    path, top, branch = begun["path"], begun["top"], begun["branch"]
    if not Path(path).exists():
        return
    known = next((one for one in get_manager().list_worktrees() if one.worktree_path == path), None)
    if known is not None:
        get_manager().discard_worktree(known.id, force=True)
    else:
        _git(top, "worktree", "remove", "--force", path)
        _git(top, "branch", "-D", branch)
    _remove(Path(path))
    _git(top, "worktree", "prune")


def brought(folder: str, packed: Mapping[str, Any]) -> tuple[Path, set[str]]:
    """The top of a folder :func:`place` made, and the files in it that came along, below the top."""
    top = _top(folder)
    names = _names(top, "ls-tree", "-r", "-z", "--name-only", str(packed["work"])) if top else []
    return Path(top or folder), set(names)


def _placed(choice: Mapping[str, Any], facts: Mapping[str, Any], packed: Mapping[str, Any], bundle: Optional[Path],
            *, name: str, session_id: str, computer: str, scratch: Path, note: Callable[..., None]) -> dict[str, Any]:
    how = choice.get("how")
    if how == "new":
        return _new(str(choice.get("path") or ""), facts, packed, bundle, name)
    from openprogram.state.store.project import project_store

    project = project_store.get_project(str(choice.get("project_id") or ""))
    if project is None or not Path(project.path).is_dir():
        raise NotPlaced("project_gone", "The project is no longer on that computer.")
    if how == "forward" and choice.get("tree"):
        return _forward_plain(project, packed, bundle, name, str(choice["tree"]), scratch)
    top = _top(project.path)
    if not top:
        raise NotPlaced("project_gone", f"{project.path} has no Git repository any more.")
    try:
        head, work = _fetch(top, bundle, packed, name)
        if how == "forward" and _are_there(top, packed, scratch):
            # An earlier try ended after it had written them; the index may still hold them as staged.
            if _asked(top, "write-tree") == packed["tree"] != _asked(top, "rev-parse", "HEAD^{tree}"):
                _ok(top, "read-tree", "HEAD", timeout=_SECONDS)
                _git(top, "update-index", "-q", "--refresh", timeout=_SECONDS)
            folder = Path(project.path)
        elif how == "forward":
            if (_asked(top, "status", "--porcelain") or _asked(top, "symbolic-ref", "-q", "--short", "HEAD") != facts.get("branch")
                    or _git(top, "merge-base", "--is-ancestor", "HEAD", head)[0]):
                raise NotPlaced("changed", f"{project.name} was changed on that computer meanwhile. Choose again.")
            _refuse_to_replace(_in_the_way(top, "HEAD", (head, work)), project)
            _ok(top, "merge", "-q", "--ff-only", "--no-overwrite-ignore", head, timeout=_SECONDS)
            _lay_out(top, packed, work)
            folder = Path(project.path)
        else:
            folder = _worktree(top, project, facts, packed, head, work, session_id, computer, name, note)
        return {"project_id": project.id, "name": project.name, "folder": str(folder), "how": how,
                "branch": _asked(folder if folder.is_dir() else top, "symbolic-ref", "-q", "--short", "HEAD")}
    finally:
        _forget(top, name)


def _are_there(top: str, packed: Mapping[str, Any], scratch: Path) -> bool:
    """Whether the folder is at the commit that came, with the uncommitted files that came and no others."""
    if _asked(top, "rev-parse", "-q", "--verify", "HEAD^{commit}") != packed["head"] or not packed.get("tree"):
        return False
    own = scratch / "git-there"
    try:
        return _tree(top, _own_repository(top, own), str(packed["head"])) == packed["tree"]
    finally:
        _remove(own)


def _worktree(top: str, project: Any, facts: Mapping[str, Any], packed: Mapping[str, Any], head: str, work: str,
              session_id: str, computer: str, name: str, note: Callable[..., None]) -> Path:
    from openprogram.state.worktree.manager import WorktreeError, get_manager, worktrees_root

    branch = _branch_name(top, f"{facts.get('branch') or project.name}-from-{computer or 'another-computer'}")
    path = _free_name(worktrees_root(), f"move-{name}")
    note(worktree={"path": str(path), "top": str(top), "branch": branch})
    try:
        made = get_manager().create_worktree(top, branch_name=branch, base_ref=head, label=project.name, parent_session=session_id,
                                             destination=str(path))
    except WorktreeError as exc:
        raise NotPlaced("git", str(exc)) from exc
    try:
        _lay_out(made.worktree_path, packed, work)
    except BaseException:
        get_manager().discard_worktree(made.id, force=True)
        raise
    return Path(made.worktree_path)


def _forward_plain(project: Any, packed: Mapping[str, Any], bundle: Optional[Path], name: str, tree: str,
                   scratch: Path) -> dict[str, Any]:
    """Bring a folder without Git forward, when it still has the files that were taken from it."""
    own = scratch / f"git-{name}"
    env = _own_repository(project.path, own, borrow=False)
    try:
        _head, work = _fetch(project.path, bundle, packed, name, env)
        now = _tree(project.path, env, "")
        if now not in (tree, packed["tree"]):
            raise NotPlaced("changed", f"The files in {project.path} were changed meanwhile. Choose a new folder.")
        if now != packed["tree"]:   # else a try that ended has written them
            _refuse_to_replace(_in_the_way(project.path, tree, (work,), env), project)
            _ok(project.path, "read-tree", "-m", "-u", tree, work, env=env, timeout=_SECONDS)
    finally:
        _remove(own)
    return {"project_id": project.id, "name": project.name, "folder": project.path, "how": "forward", "branch": ""}


def _new(path: str, facts: Mapping[str, Any], packed: Mapping[str, Any], bundle: Optional[Path], name: str) -> dict[str, Any]:
    from openprogram.state.store.project import project_store

    folder = Path(path).expanduser()
    if not folder.is_absolute():
        raise NotPlaced("bad_folder", "The new folder needs a whole path.")
    if _text(folder / ".git" / _UNFINISHED) == name:
        _remove(folder)     # this move began it, and OpenProgram ended before it was complete
    if folder.exists() and (not folder.is_dir() or any(folder.iterdir())):
        raise NotPlaced("folder_taken", f"{folder} is already there and not empty. Choose another folder.")
    if bundle is None:
        raise NotPlaced("git", "the package has no files")
    if not has_room(folder.parent, 3 * bundle.stat().st_size + 50 * 1024 ** 2):
        raise NotPlaced("no_room", f"The disk of {folder} has no room for the project.")
    was_there = folder.is_dir()
    try:
        folder.mkdir(parents=True, exist_ok=True)
        form = ["--object-format=sha256"] if len(str(packed["head"])) == 64 else []
        _ok(folder, "init", "-q", *form)
        (folder / ".git" / _UNFINISHED).write_text(name, encoding="utf-8")
        head, work = _fetch(folder, bundle, packed, name)
        branch = _branch_name(folder, str(facts.get("branch") or "main"))
        _ok(folder, "checkout", "-q", "-b", branch, "--no-track", head, timeout=_SECONDS)
        _lay_out(folder, packed, work)
        _forget(folder, name)
        for remote, url in (facts.get("remotes") or {}).items():
            # An address that starts a program ("ext::") or reads another option is left out.
            if re.fullmatch(r"[\w.-]+", str(remote)) and "::" not in str(url) and not str(url).startswith("-"):
                _git(folder, "remote", "add", str(remote), str(url))
        keep_long_paths(str(folder), lambda *args: _git(folder, *args)[:2])
        inside = str(facts.get("inside") or ".")
        works_in = (folder / inside).resolve()
        if not works_in.is_dir() or not works_in.is_relative_to(folder.resolve()):
            works_in = folder
        # The mark stays until the caller has noted that the folder is complete.
        project = project_store.resolve_project(works_in, name=None)
    except BaseException:
        _remove(folder)
        if was_there:
            folder.mkdir()
        raise
    return {"project_id": project.id, "name": project.name, "folder": str(works_in), "how": "new", "branch": branch}


__all__ = ["BUNDLE", "IGNORED_FILE", "MAX_BYTES", "NotPlaced", "brought", "can_go_forward", "complete", "describe", "forget_worktree", "new_place", "pack",
           "pack_ignored", "place", "places"]
