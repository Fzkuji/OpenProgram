"""Project entity memory — the second half of the entity layer.

The entity (实体) tier of OpenProgram memory has two kinds of
stores (see ``docs/design/memory/overview.md`` §2):

  * **Session log** (``state/store/session``) — one append-only log per
    conversation.
  * **Project-Git** (this module) — one repo per *project*, where a
    project is a long-lived working unit bound to a filesystem
    directory. Agent file edits in that directory get committed here.

A project is a folder on one machine (``machine_id``, ``local`` for this
computer; see :mod:`openprogram.host.machines`). Its conversations run on
that machine, in that folder. A folder on a machine whose shell keeps
files there (an SSH host) is never looked at on this computer's disk:
:func:`folder_is_here` tells the two apart, and every local check (folder
identity, relocation, worktrees, git) applies only where it is true.

Every session belongs to exactly one project. Two cases:

  * **Bound project** — the user worked in a real directory (their
    code / docs repo). That directory IS the project git repo; we
    reuse its ``.git`` if it has one, else ``git init`` it.
  * **home project** (id ``default``) — the catch-all for ad-hoc
    chats that never named a directory. It has no git repo; its folder
    ``<state>/projects/default/`` holds those chats and the personal
    memory, so there is never a session with no project home.

A bound project's git repo is created on first use. Every
project's chats, memory and settings live in ``<state>/projects/<id>/``
(see :mod:`.layout`).

Registry: ``<state>/projects/<id>/project.json`` holds the metadata of one
project (name, path, status; see :mod:`.registry`). Which project a
conversation belongs to is a field of the conversation; the catalog answers
which conversations a project has (:func:`conversation_ids`).

Cross-platform: all git calls go through ``git -C <path> ...`` via
subprocess (no cwd dependence).
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional
from openprogram.host._platform.filesystem import replace_file
from openprogram.host._platform.process_ownership import ProcessTreeOwner, run_with_deadline
from openprogram.host._platform.language import tr
from openprogram.state.facts import host as host_facts
from openprogram.state.store.project import layout as project_layout
from openprogram.state.store.project import command_settings, folder_trust, registry, same_project
from openprogram.state.store.project.registry import ProjectStoreError
from openprogram.host._platform.atomic_file import atomic_write_text
from openprogram.state.store.session.files.session_lock import registry_file_lock
from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS, keep_long_paths
from openprogram.state.files.text_encoding import read_text
from openprogram.state.files.unchanged import Unchanged


DEFAULT_PROJECT_ID = "default"
#: The machine id of this computer (``openprogram.host.machines.LOCAL_ID``).
LOCAL_MACHINE_ID = "local"
#: Maximum allowed size of a stored project logo image.
MAX_LOGO_BYTES = 8 * 1024 * 1024


_log = logging.getLogger(__name__)


# paths


def projects_dir() -> Path:
    """``<state>/projects/``, with one folder for each project."""
    from openprogram.state.paths import get_state_dir
    d = Path(get_state_dir()) / "projects"
    d.mkdir(parents=True, exist_ok=True)
    return d


# Project record


@dataclass
class Project:
    """A long-lived working unit. See module docstring.

    ``path`` is the absolute path to the git repo backing this project:
    the default project's home-dir repo, or the user's real working
    directory.
    """
    id: str
    name: str
    path: str
    is_default: bool = False
    status: str = "active"          # active | paused | done
    created_at: float = field(default_factory=time.time)
    icon: str = ""
    logo_file: str = ""
    logo_version: str = ""
    hidden: bool = False
    custom_name: bool = False
    description: str = ""
    source_folders: list[str] = field(default_factory=list)
    directory_identity: str = ""
    native_bookmark: str = ""
    volume_id: str = ""
    location_revision: int = 0
    location_state: str = "available"
    machine_id: str = LOCAL_MACHINE_ID
    # What ``same_as`` is made of (see :mod:`.same_project`): the repository the
    # folder is in, as last read, and the person's own choice.
    git_origin: str = ""
    git_worktree: bool = False
    same_as_choice: str = ""

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Project":
        return cls(
            id=d["id"],
            name=d.get("name", d["id"]),
            path=d.get("path", ""),
            is_default=bool(d.get("is_default", False)),
            status=d.get("status", "active"),
            hidden=bool(d.get("hidden", False)),
            created_at=float(d.get("created_at", time.time())),
            icon=d.get("icon", ""),
            logo_file=d.get("logo_file", "") if d.get("logo_file", "") in project_layout.LOGO_MIME_BY_NAME else "",
            logo_version=str(d.get("logo_version", "") or ""),
            custom_name=bool(d.get("custom_name", False)),
            description=d.get("description", ""),
            source_folders=list(d.get("source_folders", []) or []),
            directory_identity=d.get("directory_identity", ""),
            native_bookmark=d.get("native_bookmark", ""),
            volume_id=d.get("volume_id", ""),
            location_revision=int(d.get("location_revision") or 0),
            location_state=d.get("location_state", "available") or "available",
            machine_id=str(d.get("machine_id") or "").strip() or LOCAL_MACHINE_ID,
            git_origin=d.get("git_origin", "") or "",
            git_worktree=bool(d.get("git_worktree", False)),
            same_as_choice=d.get("same_as_choice", "") or "",
        )


def folder_is_here(project) -> bool:
    """The project's folder is on this computer's disk.

    True for the home project, a project on this computer, and a project on
    a machine whose shell reaches this computer's folders (a Docker machine
    mounts them). False for a folder on a machine that keeps its own files
    (an SSH host), and for a machine no longer configured: its folder is
    never looked for here.
    """
    if project is None or getattr(project, "is_default", False):
        return True
    machine_id = str(getattr(project, "machine_id", "") or "") or LOCAL_MACHINE_ID
    if machine_id == LOCAL_MACHINE_ID:
        return True
    machine = host_facts.machine(machine_id)
    return machine is not None and not machine.remote_files


# ProjectGit: the git wrapper for a project's working directory


class ProjectGit:
    """Wraps the git repo backing a project's working directory.

    Lazy: construction is cheap, disk work happens in
    :meth:`ensure_init`. A project repo is often a *pre-existing user repo* we must NOT
    clobber. So :meth:`ensure_init` only ``git init``s when there is no
    ``.git`` yet, and never rewrites the user's git identity — instead
    agent commits carry an explicit author/committer so they're
    distinguishable from the user's own commits.
    """

    AGENT_NAME = "OpenProgram Agent"
    AGENT_EMAIL = "agent@openprogram.local"

    def __init__(self, repo_path: str | Path):
        self.path = Path(repo_path).expanduser()
        self._lock = threading.Lock()
        self._initialized: Optional[bool] = None

    # -- lifecycle --

    def is_git_repo(self) -> bool:
        return (self.path / ".git").exists()

    def exists(self) -> bool:
        if self._initialized is True:
            return True
        ok = self.is_git_repo()
        if ok:
            self._initialized = True
        return ok

    def ensure_init(self, *, allow_init: bool = True) -> bool:
        """Make sure the directory is a git repo.

        Returns True if the repo is ready (already was, or we just
        created it), False if it isn't a repo and ``allow_init`` is
        False.

        ``allow_init=False`` is for the "bind to a user directory but
        don't touch it unless it's already version-controlled" mode —
        not used yet, kept for the UI flow that asks before init'ing a
        user's folder.
        """
        if self._initialized:
            return True
        with self._lock:
            if self._initialized:
                return True
            self.path.mkdir(parents=True, exist_ok=True)
            if not self.is_git_repo():
                if not allow_init:
                    return False
                self._run("init", "--quiet", "--initial-branch=main")
                # Only stamp a local identity if the repo has none —
                # never override a user's existing global/local config.
                if not self._has_user_identity():
                    self._run("config", "user.email", self.AGENT_EMAIL)
                    self._run("config", "user.name", self.AGENT_NAME)
                # Seed a HEAD so `git log` works before the first real
                # commit. Empty so we don't add files to a user dir.
                self._run("commit", "--allow-empty", "-m",
                          "openprogram: project init", "--quiet")
            # Make OpenProgram's own footprint invisible to the user's
            # git. A project-bound session lives at
            # ``<project>/.openprogram/sessions/<id>/`` — i.e. INSIDE the
            # user's working tree — so without this it shows up as an
            # untracked dir in ``git status`` and, worse, gets swept into
            # commits by ``git add -A``. A ``.gitignore`` that ignores
            # the whole ``.openprogram/`` subtree keeps it out of the
            # user's repo entirely. Idempotent + applied to pre-existing
            # repos too (not only freshly-init'd ones).
            self._ensure_self_ignored()
            self._initialized = True
            return True

    def _ensure_self_ignored(self) -> None:
        """Hide OpenProgram's footprint from the user's git. Delegates to
        the standalone :func:`ensure_footprint_ignored` so the same logic
        runs whether or not we ever git-init this folder."""
        ensure_footprint_ignored(self.path)

    def _has_user_identity(self) -> bool:
        name = self._run("config", "user.name", check=False).strip()
        email = self._run("config", "user.email", check=False).strip()
        return bool(name and email)

    # Directories whose presence in a NON-git folder makes auto-init
    # dangerous: ``git add -A`` would sweep gigabytes of deps/build
    # output into the very first commit. If any is present we refuse to
    # auto-init and let the user decide (they can git init + add a
    # .gitignore themselves).
    _AUTOINIT_BLOCKERS = (
        "node_modules", ".venv", "venv", "env", "__pycache__",
        "target", "build", "dist", ".next", ".gradle", "vendor",
    )

    def autoinit_blocker(self) -> Optional[str]:
        """The first heavy dir (node_modules/.venv/…) present that would
        block auto-init, or None if nothing blocks. Lets the caller name
        the offender in a warning without re-running init."""
        for blocker in self._AUTOINIT_BLOCKERS:
            if (self.path / blocker).exists():
                return blocker
        return None

    def auto_init_for_agent(self) -> str:
        """Initialise a NON-git user folder so agent edits can be
        committed — safely. Returns one of:

          * ``"ready"``        — repo now exists (we just created it, with
                                 a baseline commit of the user's existing
                                 files so the agent's later commits are
                                 clean diffs, not bulk "add everything").
          * ``"already"``      — was already a git repo, nothing to do.
          * ``"blocked:<dir>"``— a heavy dir (node_modules/.venv/…) is
                                 present; refused, caller should warn.

        Rule A is now "auto-init ON": binding a real folder + the agent
        editing it will turn the folder into a git repo. The two safety
        rails: (1) skip if a dep/build dir would bloat the first commit;
        (2) commit the user's PRE-EXISTING files as a baseline FIRST, so
        every subsequent agent commit is an honest diff attributable to
        the agent — never a giant "agent added your whole project".
        """
        if self.is_git_repo():
            return "already"
        with self._lock:
            if self.is_git_repo():
                return "already"
            self.path.mkdir(parents=True, exist_ok=True)
            for blocker in self._AUTOINIT_BLOCKERS:
                if (self.path / blocker).exists():
                    return f"blocked:{blocker}"
            self._run("init", "--quiet", "--initial-branch=main")
            if not self._has_user_identity():
                self._run("config", "user.email", self.AGENT_EMAIL)
                self._run("config", "user.name", self.AGENT_NAME)
            # Make sure our own footprint is ignored BEFORE the baseline
            # add, so .openprogram/ never enters the user's history.
            ensure_footprint_ignored(self.path)
            # Baseline commit of whatever the user already had. Authored
            # as the user (it's their pre-existing code), not the agent.
            self._run("add", "-A")
            staged = self._run("diff", "--cached", "--name-only").strip()
            if staged:
                self._run("commit", "-m",
                          "openprogram: baseline (pre-existing files)",
                          "--quiet")
            else:
                # Empty folder — seed a HEAD so later commits have a parent.
                self._run("commit", "--allow-empty", "-m",
                          "openprogram: project init", "--quiet")
            self._initialized = True
            return "ready"

    # -- agent commits (Strategy A: don't pollute a dirty user tree) --

    # Sentinel return: the tree had pre-existing user changes, so we
    # refused to commit (vs. ``None`` = nothing to commit at all).
    SKIPPED_DIRTY = "skipped-dirty-tree"

    def commit_agent_changes(
        self, message: str, *, baseline: Optional[set[str]] = None
    ) -> Optional[str]:
        """Commit the agent's file edits — but only if the working tree
        had no *user* changes we'd be sweeping up.

        Strategy A from the design doc (§2.4): we can't perfectly tell
        which lines the agent vs. the user wrote, so we use a coarse but
        safe rule — **if the tree was already dirty before the agent's
        turn, refuse to commit** rather than fold the user's
        half-finished work into an agent commit. The caller captures the
        pre-turn dirty set via :meth:`dirty_paths` and passes it as
        ``baseline``; any path already dirty then is treated as the
        user's and blocks the commit.

        Returns:
          * a commit sha          — committed the agent's changes
          * ``None``              — nothing to commit (clean tree)
          * :attr:`SKIPPED_DIRTY` — refused: pre-existing user changes

        If ``baseline`` is omitted we fall back to "is the tree dirty at
        all right now?" — i.e. treat ANY dirt as the user's. That's the
        conservative default for callers that didn't snapshot a baseline.

        The commit carries the agent identity via ``-c`` overrides so
        it's attributable even in the user's own repo with their global
        identity configured.
        """
        if not self.exists():
            return None
        with self._lock:
            current = self._dirty_paths_locked()
            if not current:
                return None  # nothing changed at all
            # Decide whether the tree carries the user's uncommitted work.
            #   * no baseline  → conservative: ANY dirt is treated as the
            #     user's, so refuse.
            #   * baseline set → the user's work is any baseline path
            #     that's STILL dirty. If none remain dirty, every change
            #     present is the agent's and is safe to commit.
            if baseline is None:
                return self.SKIPPED_DIRTY
            if current & set(baseline):
                return self.SKIPPED_DIRTY
            self._run("add", "-A")
            staged = self._run("diff", "--cached", "--name-only").strip()
            if not staged:
                return None
            self._run(
                "-c", f"user.name={self.AGENT_NAME}",
                "-c", f"user.email={self.AGENT_EMAIL}",
                "commit", "-m", message, "--quiet",
            )
            return self._run("rev-parse", "HEAD").strip()

    def dirty_paths(self) -> set[str]:
        """The set of paths git reports as changed (porcelain). Caller
        snapshots this BEFORE the agent's turn and passes it back to
        :meth:`commit_agent_changes` as the ``baseline``."""
        if not self.exists():
            return set()
        with self._lock:
            return self._dirty_paths_locked()

    def _dirty_paths_locked(self) -> set[str]:
        out = self._run("status", "--porcelain")
        paths: set[str] = set()
        for line in out.splitlines():
            # porcelain v1: "XY <path>" (XY = 2 status cols, then space)
            if len(line) > 3:
                paths.add(line[3:].strip().strip('"'))
        return paths

    def log(self, limit: int = 100) -> list[dict]:
        """Recent commits, newest first: ``[{sha, short_sha, ts, msg}]``."""
        if not self.exists():
            return []
        out = self._run(
            "log", f"--max-count={limit}",
            "--pretty=format:%H\t%h\t%at\t%s", check=False,
        )
        commits: list[dict] = []
        for line in out.splitlines():
            parts = line.split("\t", 3)
            if len(parts) != 4:
                continue
            try:
                ts = float(parts[2])
            except ValueError:
                ts = 0.0
            commits.append({
                "sha": parts[0], "short_sha": parts[1],
                "timestamp": ts, "message": parts[3],
            })
        return commits

    # -- git plumbing --

    def _run(self, *args: str, check: bool = True, timeout: float = 30.0) -> str:
        from openprogram.state.store.project import git_programs

        words, more = git_programs.reading(self.path, args)
        cmd = ["git", "-C", str(self.path), *words]
        try:
            cp = run_with_deadline(
                cmd, text=True, timeout=timeout,
                encoding="utf-8", errors="replace", **({"env": {**os.environ, **more}} if more else {}),
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ProjectStoreError(f"git {' '.join(args)} failed: {e}") from e
        if check and cp.returncode != 0:
            raise ProjectStoreError(
                f"git {' '.join(args)} → exit {cp.returncode}: "
                f"{(cp.stderr or '').strip()}"
            )
        return cp.stdout


_worktree_lock = threading.Lock()


def _new_project_id() -> str:
    """Opaque id for a newly registered project. Existing path-derived
    ids stay on disk; this is never used to rewrite them."""
    return str(uuid.uuid4())


def ensure_footprint_ignored(project_path: str | Path) -> None:
    """Write ``<project>/.openprogram/.gitignore`` = ``*`` so the user's
    git ignores OpenProgram's entire footprint (the sessions we
    store at ``<project>/.openprogram/sessions/<id>/`` live INSIDE the
    user's working tree).

    Crucially this is **independent of git-init** (rule A): we never
    create the user's ``.git``, but we DO need the ``.gitignore`` in
    place if the folder is — or later becomes — a git repo, otherwise
    ``.openprogram/`` shows up as untracked and gets swept into commits.
    Called when a session is relocated into a project dir, and again
    from ``ProjectGit.ensure_init``. Best-effort; never raises.
    """
    try:
        op_dir = Path(project_path).expanduser() / ".openprogram"
        op_dir.mkdir(parents=True, exist_ok=True)
        gi = op_dir / ".gitignore"
        if op_dir.is_symlink() or gi.is_symlink():
            return
        current = gi.read_text(encoding="utf-8") if gi.exists() else ""
        if current != "*\n":
            gi.write_text("*\n", encoding="utf-8")
    except OSError:
        pass


def list_projects() -> list[Project]:
    return [Project.from_dict(d) for d in registry.rows().values()]


def get_project(project_id: str) -> Optional[Project]:
    d = registry.row(project_id)
    return Project.from_dict(d) if d else None


def same_as_by_project() -> dict[str, str]:
    """``{project id: same_as}`` of every registered project, from the records alone."""
    return same_project.same_as_of(list_projects())


def refresh_repositories() -> None:
    """Read again which Git repository each project's folder is in.

    Runs behind a listing: an origin can be added or changed at any time. The
    projects are held only to write what changed.
    """
    found = {}
    for project in _here_projects():
        now = same_project.read_repository(project.path)
        if now is not None and now != (project.git_origin, project.git_worktree):
            found[project.id] = (project.path, now)
    if not found:
        return
    with registry.changing():
        for project_id, (path, now) in found.items():
            row = registry.row(project_id)
            if row is not None and row.get("path") == path:
                registry.save({**row, "git_origin": now.origin, "git_worktree": now.worktree})


def _upsert(project: Project, *, capture_identity: bool = False, replace_identity: bool = False) -> Project:
    """Write a project record. Identity is captured only when asked.

    Metadata edits and ordinary registry maintenance must not restamp
    folder identity onto a replacement folder at the same path.
    """
    with registry.changing():
        if capture_identity and not project.is_default and project.path and folder_is_here(project):
            from .identity import capture_directory_identity, read_marker
            marker = read_marker(project.path)
            if marker and not replace_identity and any(
                    row.get("id") != project.id and row.get("directory_identity") == marker
                    for row in registry.rows().values()):
                raise ProjectStoreError(tr("destination identity belongs to another project", "目标文件夹的标识属于另一个项目"))
            try:
                captured = capture_directory_identity(project.path, replace=replace_identity)
            except (OSError, ValueError, TimeoutError) as exc:
                raise ProjectStoreError(tr(f"cannot save project identity: {exc}", f"无法保存项目标识：{exc}")) from exc
            ensure_footprint_ignored(project.path)
            project.directory_identity = captured["directory_identity"]
            project.native_bookmark = captured["native_bookmark"]
            project.volume_id = captured["volume_id"]
            repository = same_project.read_repository(project.path)
            if repository is not None:
                project.git_origin, project.git_worktree = repository
        registry.save(project.to_dict())
    return project


def upgrade_project_identity(project_id: str, *, expected_path: str | None = None) -> Optional[Project]:
    """Upgrade an existing local project's directory identity in place inside the registry transaction."""
    with registry.changing():
        row = registry.row(project_id)
        if row is None:
            return None
        project = Project.from_dict(row)
        if expected_path is not None and project.path != expected_path:
            return project
        if project.is_default or not project.path or not folder_is_here(project):
            return project
        from .identity import capture_directory_identity, read_marker
        marker = read_marker(project.path)
        if marker and any(
                other.get("id") != project.id and other.get("directory_identity") == marker
                for other in registry.rows().values()):
            raise ProjectStoreError(tr("destination identity belongs to another project", "目标文件夹的标识属于另一个项目"))
        try:
            captured = capture_directory_identity(project.path, replace=False)
        except (OSError, ValueError, TimeoutError) as exc:
            raise ProjectStoreError(tr(f"cannot save project identity: {exc}", f"无法保存项目标识：{exc}")) from exc
        ensure_footprint_ignored(project.path)
        project.directory_identity = captured["directory_identity"]
        project.native_bookmark = captured["native_bookmark"]
        project.volume_id = captured["volume_id"]
        registry.save(project.to_dict())
        return project


def set_location_state(project_id: str, state: str) -> Optional[Project]:
    with registry.changing():
        row = registry.row(project_id)
        if row is None:
            return None
        row = {**row, "location_state": state}
        registry.save(row)
        return Project.from_dict(row)


def update_project(project_id: str, patch: dict) -> Project:
    """Validate and atomically edit display metadata; preserve main path/bindings.

    ``same_as_choice`` is the person's answer to which projects of other
    computers this one is: ``separate`` for none, another project's
    ``same_as`` (or one ``chosen:<uuid>`` given to both when that one has
    none), and an empty text to follow the rules again.
    """
    if not isinstance(project_id, str) or not project_id:
        raise ValueError(tr("project_id is required", "需要 project_id"))
    if not isinstance(patch, dict) or not patch or set(patch) - {
            "name", "icon", "description", "source_folders", "same_as_choice"}:
        raise ValueError(tr("unsupported project fields", "不支持的项目字段"))
    values = dict(patch)
    for key, limit in (("name", 200), ("icon", 32), ("description", 2000)):
        if key in values:
            value = values[key]
            if not isinstance(value, str) or len(value) > limit or (key == "name" and not value.strip()):
                raise ValueError(tr(f"invalid project {key}", f"项目的 {key} 无效"))
            values[key] = value.strip()
    if "source_folders" in values:
        folders = values["source_folders"]
        if not isinstance(folders, list) or len(folders) > 32:
            raise ValueError(tr("source_folders must be a list of at most 32 directories",
                                "source_folders 必须是最多 32 个文件夹的列表"))
        values["source_folders"] = _normalized_folders(get_project(project_id), folders)
    if "same_as_choice" in values:
        values["same_as_choice"] = same_project.checked_choice(values["same_as_choice"])
    with registry.changing():
        row = registry.row(project_id)
        if row is None:
            raise ValueError(tr("unknown project", "没有这个项目"))
        project = Project.from_dict(row)
        for key, value in values.items():
            setattr(project, key, value)
        if "name" in values:
            project.custom_name = True
        chosen = values.get("same_as_choice", "")
        if chosen not in ("", same_project.SEPARATE):
            # One computer has one project of a value: the last choice of it holds.
            for other in registry.rows().values():
                if other["id"] != project_id and other.get("same_as_choice") == chosen:
                    registry.save({**other, "same_as_choice": ""})
        canonical_project_path = (
            str(Path(project.path).expanduser().resolve())
            if project.path and folder_is_here(project)
            else project.path
        )
        project.source_folders = [
            p for p in project.source_folders
            if p != project.path and p != canonical_project_path
        ]
        registry.save(project.to_dict())
        return project


def rename_project(project_id: str, name: str) -> Project:
    """Validate and atomically rename a project, marking ``custom_name``."""
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
        raise ValueError(tr("invalid project name", "项目的 name 无效"))
    return update_project(project_id, {"name": name.strip()})


def set_project_logo(project_id: str, data: bytes, mime: str) -> Project:
    """Persist an image file as ``project_id``'s logo and name it in ``project.json``."""
    if not isinstance(project_id, str) or not project_id:
        raise ValueError(tr("project_id is required", "需要 project_id"))
    filename = project_layout.LOGO_FILENAMES.get(mime)
    if not filename:
        raise ValueError(tr(f"unsupported project logo media type: {mime!r}", f"不支持的项目图标类型：{mime!r}"))
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ValueError(tr("logo data is empty", "图标数据为空"))
    raw = bytes(data)
    if len(raw) > MAX_LOGO_BYTES:
        raise ValueError(tr(f"logo exceeds maximum size of {MAX_LOGO_BYTES} bytes", f"图标超过大小上限 {MAX_LOGO_BYTES} 字节"))

    version = hashlib.sha256(raw).hexdigest()[:12]
    folder = projects_dir() / project_id
    with registry.changing():
        row = registry.row(project_id)
        if row is None:
            raise ValueError(tr("unknown project", "没有这个项目"))
        folder.mkdir(parents=True, exist_ok=True)
        target = folder / filename
        fd, temporary = tempfile.mkstemp(prefix=".logo.", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(raw)
                output.flush()
                os.fsync(output.fileno())
            replace_file(temporary, target)
        finally:
            Path(temporary).unlink(missing_ok=True)
        for old_name in project_layout.LOGO_MIME_BY_NAME:
            if old_name != filename:
                (folder / old_name).unlink(missing_ok=True)
        project = Project.from_dict(row)
        project.logo_file = filename
        project.logo_version = version
        registry.save(project.to_dict())
        return project


def clear_project_logo(project_id: str) -> Project:
    """Remove any stored logo image for ``project_id`` and clear its metadata."""
    if not isinstance(project_id, str) or not project_id:
        raise ValueError(tr("project_id is required", "需要 project_id"))
    folder = projects_dir() / project_id
    with registry.changing():
        row = registry.row(project_id)
        if row is None:
            raise ValueError(tr("unknown project", "没有这个项目"))
        for old_name in project_layout.LOGO_MIME_BY_NAME:
            (folder / old_name).unlink(missing_ok=True)
        project = Project.from_dict(row)
        project.logo_file = ""
        project.logo_version = ""
        registry.save(project.to_dict())
        return project


def read_project_logo(project_id: str) -> Optional[tuple[bytes, str, str]]:
    """Return ``(bytes, mime, version)`` for ``project_id``'s logo, or ``None``."""
    project = get_project(project_id)
    if project is None or project.logo_file not in project_layout.LOGO_MIME_BY_NAME:
        return None
    target = projects_dir() / project.id / project.logo_file
    try:
        raw = target.read_bytes()
    except OSError:
        return None
    if not raw:
        return None
    mime = project_layout.LOGO_MIME_BY_NAME[project.logo_file]
    version = project.logo_version or hashlib.sha256(raw).hexdigest()[:12]
    return raw, mime, version


def _normalized_folders(project: Optional[Project], folders: list) -> list[str]:
    """Absolute folders on the project's machine, each checked there, without repeats."""
    remote = project is not None and not folder_is_here(project)
    machine = host_facts.project_machine(project) if remote else None
    normalized: list[str] = []
    for value in folders:
        if not isinstance(value, str) or not (value.startswith("/") or Path(value).expanduser().is_absolute()):
            raise ValueError(tr("source folder paths must be absolute", "源文件夹必须是绝对路径"))
        if machine is not None:
            try:
                found = host_facts.remote_folder(machine, value)
            except ConnectionError as exc:
                raise ValueError(str(exc)) from None
            if found is None:
                raise ValueError(tr(f"source folder is not a directory on {machine.name}: {value}",
                                    f"{machine.name} 上没有这个源文件夹：{value}"))
            path = found
        else:
            resolved = Path(value).expanduser().resolve()
            if not resolved.is_dir():
                raise ValueError(tr(f"source folder is not a directory: {value}", f"源文件夹不是文件夹：{value}"))
            path = str(resolved)
        if path not in normalized:
            normalized.append(path)
    return normalized


# ── project-level settings ──────────────────────────────────────────────
# 项目级配置（权限规则、以后的项目级工具/模型偏好等）。
# 每个项目 (含主目录项目) 的配置落在 <state>/projects/<id>/settings.json;
# 旧版写在 <project>/.openprogram/settings.json 的仍可读 (_written_by_former_version).

#: 0.9.0, released on 13 September 2026, is the first version that writes a
#: project's settings in the state directory.
_SETTINGS_LEFT_PROJECT_FOLDERS = datetime(2026, 9, 14, tzinfo=timezone.utc).timestamp()
_settings_left_out: set[Path] = set()


def _in_git_index(file: Path) -> bool:
    """Whether the repository ``file`` lies in tracks it. OSError when Git
    cannot say."""
    if not any((folder / ".git").exists() for folder in file.parents):
        return False
    code, _ = _git_answer(file.parent, "-c", "core.fsmonitor=false", "ls-files", "--error-unmatch", "--", file.name)
    if code not in (0, 1):
        raise OSError(f"git ls-files ended with {code}")
    return code == 0


_settings_in_index = Unchanged(_in_git_index)


def _written_by_former_version(project: Project, settings: Path) -> bool:
    """Whether OpenProgram wrote this file in the project's folder. A
    repository can carry one too, whose rules would allow commands nobody
    here allowed: that one is newer on this disk, or its project is, or Git
    tracks it, which OpenProgram's own ``.openprogram/.gitignore`` prevents.
    The log names each such file once."""
    try:
        written = settings.stat().st_mtime
    except OSError:
        return False
    try:
        if (max(written, project.created_at) < _SETTINGS_LEFT_PROJECT_FOLDERS
                and not _settings_in_index(settings)):
            return True
    except (OSError, subprocess.TimeoutExpired):
        _log.debug("cannot tell whether OpenProgram wrote %s", settings, exc_info=True)
    if settings not in _settings_left_out:
        _settings_left_out.add(settings)
        _log.warning("%s came with the project's folder and is not read; "
                     "set permission rules in the project's settings", settings)
    return False


def _settings_path_for(project: Project) -> Path:
    if project.is_default:
        return projects_dir() / project.id / "settings.json"
    owned = projects_dir() / project.id / "settings.json"
    if owned.exists():
        return owned
    if project.path and folder_is_here(project):
        legacy = Path(project.path).expanduser() / ".openprogram" / "settings.json"
        if _written_by_former_version(project, legacy):
            return legacy
    return owned


_project_settings_lock = threading.Lock()
_project_settings_cache: dict[str, tuple[tuple[int, int, int, int], dict]] = {}


def clear_project_settings_cache() -> None:
    """Drop cached per-project settings (used in tests)."""
    with _project_settings_lock:
        _project_settings_cache.clear()


def load_project_settings(project_id: str) -> dict:
    """读项目级配置 dict。项目不存在 / 无配置 → {}。"""
    proj = get_project(project_id)
    if proj is None:
        return {}
    p = _settings_path_for(proj)
    cache_key = str(p)
    try:
        st = p.stat()
    except FileNotFoundError:
        with _project_settings_lock:
            _project_settings_cache.pop(cache_key, None)
        return {}
    except OSError as e:
        _log.warning("project settings unreadable at %s: %s", p, e)
        return {}
    sig = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_dev)
    with _project_settings_lock:
        hit = _project_settings_cache.get(cache_key)
        if hit is not None and hit[0] == sig:
            return copy.deepcopy(hit[1])
    try:
        data = json.loads(read_text(p))
        if isinstance(data, dict):
            with _project_settings_lock:
                _project_settings_cache[cache_key] = (sig, copy.deepcopy(data))
            return copy.deepcopy(data)
    except (OSError, ValueError) as e:
        _log.warning("project settings unreadable at %s: %s", p, e)
    return {}


def save_project_settings(project_id: str, settings: dict) -> None:
    """写项目级配置 dict（整体覆盖）。项目不存在则忽略。"""
    proj = get_project(project_id)
    if proj is None:
        return
    p = projects_dir() / proj.id / "settings.json"
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(settings, indent=2, ensure_ascii=False)
        with registry_file_lock(p.parent, "project-settings"):
            atomic_write_text(p, payload)
        with _project_settings_lock:
            _project_settings_cache.pop(str(p), None)
    except (OSError, TypeError, ValueError) as e:
        _log.warning("project settings NOT saved for %s at %s: %s",
                     project_id, p, e)


def get_default_project() -> Project:
    """The home project: the catch-all for chats with no bound directory.

    Named after the home folder (``alex`` for ``/Users/alex``) unless
    the user renamed it, and listed first. Its folder
    under ``<state>/projects/default/`` holds those chats and the personal
    memory every project reads. ``path`` stays the home folder, the
    working scope of such a chat.

    It still gets **no git repo of its own** — the ``is_default`` flag
    short-circuits every project-git path (``project_commit`` no-ops on
    it), so setting ``path`` to the real home directory never ``git
    init``s the user's home. An ad-hoc conversation's entity memory is
    the session repo at ``<state>/sessions/<id>/``; a real project repo
    appears only when a session binds an actual working directory (see
    :func:`resolve_project`).
    """
    home = Path.home()
    existing = get_project(DEFAULT_PROJECT_ID)
    if existing is not None and existing.path:
        return existing
    with registry.changing():
        row = registry.row(DEFAULT_PROJECT_ID)
        if row is not None:
            current = Project.from_dict(row)
            if not current.path:
                current.path = str(home)
                registry.save(current.to_dict())
            return current
        proj = Project(
            id=DEFAULT_PROJECT_ID,
            name=home.name,
            path=str(home),     # display/scope only — is_default guards git
            is_default=True,
        )
        registry.save(proj.to_dict())
        return proj


def _here_projects() -> list[Project]:
    """Registered projects whose folder is on this computer's disk, the home project left out."""
    return [project for project in list_projects()
            if not project.is_default and project.path and folder_is_here(project)]


def resolve_project(path: str | Path | None = None, *, name: str | None = None,
                    machine_id: str | None = None) -> Project:
    """Resolve (and register) the project for a folder on a machine (this computer by default).

    New registrations use opaque UUIDs. Existing path-derived ids are
    never recomputed. Portable folder markers reconnect moved projects.
    A copy opened while the original is present receives a new identity.
    A folder on this computer is one project, whatever machine runs it:
    opening it for another machine is refused.
    """
    if path is None:
        return get_default_project()
    machine_id = (machine_id or "").strip() or LOCAL_MACHINE_ID
    if machine_id != LOCAL_MACHINE_ID:
        machine = host_facts.machine(machine_id)
        if machine is None:
            raise ProjectStoreError(tr(f"unknown machine {machine_id!r}", f"没有机器 {machine_id!r}"))
        refusal = host_facts.environment_refusal(machine)
        if refusal:
            raise ProjectStoreError(refusal)
        if machine.remote_files:
            folder_trust.begin()
            return _resolve_remote_project(machine, str(path), name)
        machine_id = machine.id

    p = Path(path).expanduser()
    resolved_p = p.resolve()
    if machine_id == LOCAL_MACHINE_ID and resolved_p == Path.home().expanduser().resolve():
        return get_default_project()
    try:
        reattach_enclosing_project(resolved_p)
    except Exception:  # noqa: BLE001 - reattaching is a courtesy, opening must not fail
        _log.debug("enclosing project lookup failed for %s", p, exc_info=True)
    # Before the first new project, so that the projects there are count as used.
    folder_trust.begin()
    # Inside the lock, so that two processes do not make two projects of one folder.
    with registry.changing():
        existing = next((project for project in _here_projects()
                         if Path(project.path).expanduser().resolve() == resolved_p), None)
        if existing is not None:
            if _machine_now(existing.machine_id) != machine_id:
                where = _machine_label(existing.machine_id)
                raise ProjectStoreError(tr(f"this folder is already the project “{existing.name}”, which runs on {where}",
                                           f"这个文件夹已经是项目“{existing.name}”，该项目在{where}上运行"))
            from .identity import is_portable, captured_identity_matches
            if resolved_p.is_dir() and is_portable(existing) and not captured_identity_matches(existing, resolved_p):
                raise ProjectStoreError(tr("project location has changed; locate the original folder or confirm a replacement",
                                           "项目的位置已改变；请找到原来的文件夹，或确认用新文件夹替换"))
            # A removed project made again comes back under the name it is made with.
            return _reopened(existing.id, name) if existing.hidden else existing

        from .identity import read_marker, captured_identity_matches
        marker = read_marker(resolved_p)
        owners = [project for project in list_projects()
                  if marker and not project.is_default and project.directory_identity == marker]
        if len(owners) > 1:
            raise ProjectStoreError(tr("project identity belongs to multiple registrations; locate the intended project",
                                       "项目标识对应多个已登记的项目；请找到要打开的项目"))
        if not (owners and not captured_identity_matches(owners[0], owners[0].path)):
            pid = _new_project_id()
            while get_project(pid) is not None:
                pid = _new_project_id()
            proj = Project(
                id=pid,
                name=name or resolved_p.name or pid,
                path=str(resolved_p),
                is_default=False,
                location_state="available",
                machine_id=machine_id,
            )
            # What the folder brings stays off until the person has agreed to it.
            folder_trust.opened(resolved_p)
            return _upsert(proj, capture_identity=True, replace_identity=bool(owners))
    owner = owners[0]
    moved = relocate_project(owner.id, resolved_p, expected_path=owner.path,
                             expected_revision=owner.location_revision, require_identity=True)
    return _reopened(moved.id, name) if moved.hidden else moved


def working_directory_project(cwd: str | os.PathLike) -> str | None:
    """The project id a new conversation started in ``cwd`` is bound to.

    The home folder is the default project's own directory, so a run started
    there needs no binding (``None``). Any other directory is registered as
    a project, which is what makes it the tools' working directory.

    Registering writes the folder's identity marker
    (``<cwd>/.openprogram/project.json``). A folder that cannot take it (a
    read-only checkout, a marker of a project registered elsewhere) does
    not stop the run: the conversation runs unbound, in the default
    project's directory, and a warning on stderr says so.
    """
    folder = Path(cwd).expanduser().resolve()
    if folder == Path.home().expanduser().resolve():
        return None
    try:
        return resolve_project(folder).id
    except (ProjectStoreError, OSError, ValueError) as exc:
        _log.warning("working directory %s not bound: %s", folder, exc, exc_info=True)
        print(f"[warning] {folder} could not be opened as the conversation's project "  # noqa: T201 - the CLI or ACP run's notice on its terminal
              f"({exc}); the run works in the default project's directory instead.",
              file=sys.stderr)
        return None


def _machine_now(machine_id: str) -> str:
    """The id a project's machine has now: its entry may have become part of another one."""
    machine = None if machine_id == LOCAL_MACHINE_ID else host_facts.machine(machine_id)
    return machine.id if machine is not None else machine_id


def _machine_label(machine_id: str) -> str:
    if machine_id == LOCAL_MACHINE_ID:
        return tr("this computer", "这台电脑")
    machine = host_facts.machine(machine_id)
    name = machine.name if machine else machine_id
    return tr(f"machine “{name}”", f"机器“{name}”")


def _resolve_remote_project(machine, path: str, name: str | None) -> Project:
    """The project for a folder on a machine that keeps its own files.

    The folder is checked and made absolute on the machine itself; nothing
    on this computer's disk is looked at. One folder on one machine is one
    project: opening it again returns that project.
    """
    try:
        folder = host_facts.remote_folder(machine, path)
    except ConnectionError as exc:
        raise ProjectStoreError(str(exc)) from None
    if folder is None:
        raise ProjectStoreError(tr(f"not a folder on {machine.name}: {path}", f"{machine.name} 上没有这个文件夹：{path}"))
    with registry.changing():
        existing = next((project for project in list_projects()
                         if not project.is_default and project.path == folder
                         and _machine_now(project.machine_id) == machine.id), None)
        if existing is not None:
            return _reopened(existing.id, name) if existing.hidden else existing
        pid = _new_project_id()
        while get_project(pid) is not None:
            pid = _new_project_id()
        base = folder.rstrip("/").rsplit("/", 1)[-1] or folder
        return _upsert(Project(id=pid, name=name or base, path=folder, machine_id=machine.id,
                               location_state="available"))


def _reopened(project_id: str, name: str | None) -> Project:
    """Show a removed project again, under ``name`` when one is given."""
    with registry.changing():
        row = registry.row(project_id)
        if row is None:
            raise ValueError(tr("unknown project", "没有这个项目"))
        row = {**row, "hidden": False, **({"name": name.strip()[:200]} if name and name.strip() else {})}
        registry.save(row)
        return Project.from_dict(row)


def _fold_into(stale: Project, owner: Project) -> Project:
    """Drop a registration whose folder is gone in favour of the project
    that already owns the folder the user located.

    This happens when a folder was moved and then opened again, which
    registers it a second time. Only a registration without conversations
    folds: conversations stay bound to the project they started in.
    """
    if stale.is_default or owner.is_default:
        raise ProjectStoreError(tr("destination belongs to another project", "目标文件夹属于另一个项目"))
    if stale.path and Path(stale.path).expanduser().is_dir():
        raise ProjectStoreError(tr(f"this folder is already the project “{owner.name}”", f"这个文件夹已经是项目“{owner.name}”"))
    if conversation_ids(stale.id):
        raise ProjectStoreError(
            tr(f"this folder is already the project “{owner.name}”; "
               "the missing project keeps its conversations until its own folder is found",
               f"这个文件夹已经是项目“{owner.name}”；找到缺失项目自己的文件夹之前，它的对话会保留"))
    with registry.changing():
        registry.remove(stale.id)
    return owner


def relocate_project(
    project_id: str,
    new_path: str | Path,
    *,
    expected_path: str | None = None,
    expected_revision: int | None = None,
    require_identity: bool = False,
    replace_identity: bool = False,
    follow_siblings: bool = True,
) -> Project:
    """Point an existing project at a new directory, keeping its id. Its conversations name the project, not the folder."""
    from .identity import captured_identity_matches

    p = Path(new_path).expanduser()
    current = get_project(project_id)
    if current is not None and not folder_is_here(current):
        raise ProjectStoreError(tr("a project on another machine keeps its folder; open the new folder as a project",
                                   "其他机器上的项目不能更换文件夹；请把新文件夹作为项目打开"))
    if not p.is_dir():
        raise ProjectStoreError(tr(f"not a directory: {new_path}", f"不是文件夹：{new_path}"))
    with registry.changing():
        proj = get_project(project_id)
        if proj is None:
            raise ProjectStoreError(tr(f"unknown project: {project_id}", f"没有项目 {project_id}"))
        if expected_path is not None and proj.path != expected_path:
            raise ProjectStoreError(tr("project changed during location update", "更新位置时项目发生了变化"))
        if expected_revision is not None and int(proj.location_revision) != int(expected_revision):
            raise ProjectStoreError(tr("project changed during location update", "更新位置时项目发生了变化"))
        owner = next((other for other in _here_projects()
                      if other.id != project_id
                      and Path(other.path).expanduser().resolve() == p.resolve()), None)
        if owner is not None:
            return _fold_into(proj, owner)
        if proj.is_default:
            raise ProjectStoreError(tr("the default project cannot be relocated", "默认项目不能更换位置"))
        from .identity import read_marker
        marker = read_marker(p)
        if marker and any(other.id != project_id and other.directory_identity == marker
                          for other in list_projects()):
            raise ProjectStoreError(tr("destination identity belongs to another project", "目标文件夹的标识属于另一个项目"))
        matches = captured_identity_matches(proj, p)
        if require_identity and not matches:
            raise ProjectStoreError(tr("directory identity does not match", "文件夹的标识不匹配"))
        old_path = proj.path
        resolved_p = p.resolve()
        remapped = []
        old_root = Path(old_path).expanduser().resolve() if old_path else None
        for folder in list(proj.source_folders or []):
            try:
                if old_root is None:
                    raise ValueError("no old root")
                rel = Path(folder).expanduser().resolve().relative_to(old_root)
                candidate = resolved_p / rel
                remapped.append(str(candidate) if candidate.is_dir() else folder)
            except (ValueError, OSError):
                remapped.append(folder)
        proj.source_folders = remapped
        proj.path = str(resolved_p)
        proj.location_revision = int(proj.location_revision or 0) + 1
        proj.location_state = "available"
        capture = replace_identity or matches or not require_identity
        moved = _upsert(proj, capture_identity=capture)
    if old_path:
        folder_trust.moved(old_path, resolved_p)
        command_settings.moved(old_path, resolved_p)
    if follow_siblings and old_path:
        follow_sibling_moves(old_path, str(p.resolve()), moved_id=project_id)
    return moved


def _missing(project: Project) -> bool:
    from .identity import captured_identity_matches, is_portable

    return (not project.is_default and bool(project.path) and folder_is_here(project)
            and is_portable(project) and not captured_identity_matches(project, project.path))


def follow_sibling_moves(old_path: str, new_path: str, *, moved_id: str = "") -> list[str]:
    """Reattach other missing projects that moved the same way.

    Folders usually move together: a whole ``Projects`` directory renamed,
    or several repositories dragged into a new parent. When one project
    is found at its new place, every missing project under the same old
    parent is tried under the matching new parent, outermost names
    included, and taken only where its own marker is found.
    """
    old, new = Path(old_path).expanduser().resolve(), Path(new_path).expanduser().resolve()
    pairs = []
    a, b = old.parent, new.parent
    while a != b:
        pairs.append((a, b))
        if a.name != b.name or a == a.parent or b == b.parent:
            break
        a, b = a.parent, b.parent
    if not pairs:
        return []
    from .identity import read_marker

    followed = []
    for project in list_projects():
        if project.id == moved_id or not _missing(project):
            continue
        recorded = Path(project.path).expanduser().resolve()
        for before, after in pairs:
            try:
                candidate = after / recorded.relative_to(before)
            except ValueError:
                continue
            if not candidate.is_dir() or read_marker(candidate) != project.directory_identity:
                continue
            try:
                relocate_project(project.id, candidate, expected_path=project.path,
                                 require_identity=True, follow_siblings=False)
                followed.append(project.id)
            except ProjectStoreError as exc:
                _log.info("sibling move not followed for %s: %s", project.id, exc)
            break
    return followed


def reattach_enclosing_project(path: str | Path) -> str | None:
    """A folder opened inside a moved project brings that project back.

    The nearest ancestor carrying a marker decides. When the marker's
    project is missing from its recorded place, it moves here; the folder
    that was opened is resolved as usual afterwards.
    """
    from .identity import read_marker

    folder = Path(path).expanduser().resolve()
    home = Path.home().expanduser().resolve()
    for ancestor in folder.parents:
        if ancestor == home or ancestor == ancestor.parent:
            return None
        marker = read_marker(ancestor)
        if not marker:
            continue
        owner = next((project for project in list_projects()
                      if not project.is_default and project.directory_identity == marker), None)
        if owner is None or not _missing(owner):
            return None
        try:
            relocate_project(owner.id, ancestor, expected_path=owner.path, require_identity=True)
        except ProjectStoreError as exc:
            _log.info("enclosing project not reattached for %s: %s", owner.id, exc)
            return None
        return owner.id
    return None


def _conversations() -> Path:
    from openprogram.state.store.current import current_store
    return Path(current_store().conversations_path)


def _named_by(session_id: str) -> Optional[str]:
    """The project a conversation names, read from its record alone, or from its row while it has none."""
    from openprogram.state.store.record.database import Deleted, StoreError
    from openprogram.state.store.record.reading import item
    from openprogram.state.store.record.record import folder_name, visit
    if not session_id:
        return None
    root = _conversations()
    try:
        found = visit(root / folder_name(session_id), lambda db: item(db, "field", "project"))
    except (FileNotFoundError, Deleted):
        catalog = _catalog()
        row = None if catalog is None else catalog.conversation(session_id)
        found = None if row is None else row.project
    except (OSError, StoreError, ValueError):
        return None
    return found if isinstance(found, str) and found else None


def project_for_session(session_id: str) -> Optional[Project]:
    """The project this conversation belongs to, or None: it names none, or one that is not there any more."""
    project_id = _named_by(session_id)
    return get_project(project_id) if project_id else None


def _catalog():
    """The list of the conversations, or None before the first one."""
    from openprogram.state.store.catalog import open_catalog
    from openprogram.state.store.record.old_form import any_left
    root = _conversations()
    if not root.is_dir() and not any_left(root):
        return None
    catalog = open_catalog(root)
    if catalog.compared is None:
        catalog.compare()       # the file was just made
    return catalog


def conversations_by_project(projects: Optional[Iterable[Project]] = None) -> dict[str, list[str]]:
    """The ids of the conversations of every project, newest activity first, the archived ones too.

    One that names no project, or one that is gone, is a conversation of the
    home project. ``projects`` is what :func:`list_projects` just gave, so
    that the file of each project is looked at once.
    """
    owned: dict[str, list[str]] = {
        project_id: [] for project_id in (registry.rows() if projects is None else (each.id for each in projects))}
    catalog = _catalog()
    for id, project_id in (catalog.owners() if catalog is not None else {}).items():
        owned.setdefault(project_id if project_id in owned else DEFAULT_PROJECT_ID, []).append(id)
    return owned


def conversation_ids(project_id: str) -> list[str]:
    """The ids of the conversations of one project (:func:`conversations_by_project`)."""
    if project_id == DEFAULT_PROJECT_ID:
        return conversations_by_project().get(project_id, [])
    catalog = _catalog()
    return [] if catalog is None else [
        found.id for found in catalog.conversations(project=project_id, archived=None, limit=None)]


__all__ = [
    "Project",
    "ProjectGit",
    "ProjectStoreError",
    "DEFAULT_PROJECT_ID",
    "LOCAL_MACHINE_ID",
    "folder_is_here",
    "projects_dir",
    "list_projects",
    "get_project",
    "get_default_project",
    "same_as_by_project",
    "refresh_repositories",
    "resolve_project",
    "conversation_ids",
    "conversations_by_project",
    "relocate_project",
    "follow_sibling_moves",
    "reattach_enclosing_project",
    "set_location_state",
    "project_for_session",
    "load_project_settings",
    "save_project_settings",
    "ensure_footprint_ignored",
]


def set_project_hidden(project_id: str, hidden: bool) -> Project:
    """Remove/restore a navigation entry; keep paths and session ownership."""
    with registry.changing():
        row = registry.row(project_id)
        if row is None:
            raise ValueError(tr("unknown project", "没有这个项目"))
        if hidden and row.get("is_default"):
            raise ValueError(tr("the default project cannot be removed", "默认项目不能移除"))
        row = {**row, "hidden": hidden}
        registry.save(row)
        return Project.from_dict(row)


def create_project_worktree(project_id: str, path: str, branch: str, *, progress=None,
                            cancel: threading.Event | None = None) -> Project:
    """Create a persistent worktree from HEAD without changing the source checkout.

    ``progress(stage, percent)`` hears the stages (branch, checkout with git's
    percentage, open); setting ``cancel`` during the checkout stops it and
    removes the half-made worktree and its branch (WorktreeStopped).
    """
    project = get_project(project_id)
    if not project:
        raise ValueError(tr("unknown project", "没有这个项目"))
    if not folder_is_here(project):
        raise ValueError(tr("worktrees are made from folders on this computer", "只能从这台电脑上的文件夹创建 worktree"))
    if not isinstance(path, str) or not Path(path).expanduser().is_absolute():
        raise ValueError(tr("an absolute destination path is required", "需要目标的绝对路径"))
    if not isinstance(branch, str) or not branch.strip() or branch.startswith("-"):
        raise ValueError("a new branch name is required")
    branch = branch.strip()
    target = Path(path).expanduser().resolve()
    source = Path(project.path).resolve()
    if target == source or source in target.parents:
        raise ValueError("choose a destination outside the source project")
    if not target.parent.is_dir():
        raise ValueError("destination parent directory does not exist")

    def git(*args):
        result = run_with_deadline(["git", *LONG_PATH_OPTIONS, "-C", str(source), *args], text=True, encoding="utf-8", errors="replace", timeout=120)
        if result.returncode:
            raise ValueError(result.stderr.strip() or "git command failed")
        return result.stdout.strip()

    checkout = Path(git("rev-parse", "--show-toplevel")).resolve()
    if target == checkout or checkout in target.parents:
        raise ValueError("choose a destination outside the source Git checkout")
    git("check-ref-format", "--branch", branch)
    # Serialize worktree creates. An ACK retry recognizes this exact
    # branch/path pair, so it cannot produce a second worktree.
    with _worktree_lock:
        if target.exists():
            records = git("worktree", "list", "--porcelain").split("\n\n")
            if not any(_is_worktree(record, target, branch) for record in records):
                raise ValueError("destination already exists")
        else:
            _report(progress, "branch")
            git("worktree", "add", "--no-checkout", "-b", branch, "--", str(target), "HEAD")
            try:
                _checkout_files(target, progress, cancel)
            except BaseException:
                # A stopped or failed checkout leaves neither the folder nor the branch.
                run_with_deadline(["git", *LONG_PATH_OPTIONS, "-C", str(source), "worktree", "remove", "--force", "--",
                                   str(target)], timeout=120)
                run_with_deadline(["git", "-C", str(source), "branch", "-D", branch], timeout=60)
                raise
            keep_long_paths(str(target), lambda *args: _git_answer(target, *args))
        _report(progress, "open")
        return resolve_project(target, machine_id=project.machine_id)


def _is_worktree(record: str, target: Path, branch: str) -> bool:
    """Whether a ``git worktree list --porcelain`` record is ``target`` on ``branch``.

    Git writes forward slashes on Windows, so the folders are compared as paths.
    """
    fields = dict(line.partition(" ")[::2] for line in record.splitlines())
    return ("worktree" in fields and Path(fields["worktree"]) == target
            and fields.get("branch") == f"refs/heads/{branch}")


def _git_answer(folder: Path, *args: str) -> tuple[int, str]:
    result = run_with_deadline(["git", *LONG_PATH_OPTIONS, "-C", str(folder), *args], text=True, encoding="utf-8", errors="replace", timeout=120)
    return result.returncode, result.stdout


class WorktreeStopped(Exception):
    """The user stopped a worktree while its files were being checked out."""


def _report(progress, stage: str, percent: int | None = None) -> None:
    if progress is not None:
        try:
            progress(stage, percent)
        except Exception:
            _log.debug("worktree progress callback failed", exc_info=True)


def _checkout_files(target: Path, progress, cancel) -> None:
    """Fill a --no-checkout worktree, reporting git's percentage and stopping on ``cancel``."""
    _report(progress, "checkout", 0)
    tree = ProcessTreeOwner()  # On Windows git.exe is a launcher whose child writes the files.
    proc = tree.popen(["git", *LONG_PATH_OPTIONS, "-C", str(target), "checkout", "-f", "--progress"],
                      stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    stderr: list[bytes] = []
    reader = threading.Thread(target=_read_progress, args=(proc, progress, stderr), daemon=True)
    reader.start()
    while proc.poll() is None:
        if cancel is not None and cancel.wait(0.1):
            if not tree.terminate():
                proc.kill()
            proc.wait()
            raise WorktreeStopped("stopped")
        if cancel is None:
            time.sleep(0.1)
    tree.release()
    reader.join(timeout=2)
    tail = b"".join(stderr)[-2000:]
    if proc.returncode:
        raise ValueError(tail.decode("utf-8", "replace").strip() or "git checkout failed")
    _report(progress, "checkout", 100)


_CHECKOUT_PERCENT = re.compile(rb"Updating files:\s+(\d+)%")


def _read_progress(proc, progress, sink: list[bytes]) -> None:
    pattern = _CHECKOUT_PERCENT
    buffer = b""
    while True:
        chunk = proc.stderr.read1(4096) if hasattr(proc.stderr, "read1") else proc.stderr.read(4096)
        if not chunk:
            break
        sink.append(chunk)
        buffer = (buffer + chunk)[-256:]
        found = pattern.findall(buffer)
        if found:
            _report(progress, "checkout", int(found[-1]))
