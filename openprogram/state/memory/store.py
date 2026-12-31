"""Where memory lives on disk.

The personal memory is the home project's workspace,
``<state>/projects/default/memory``; a project's own memory is
``<state>/projects/<project-id>/memory`` (see :mod:`.project_layer`).
Inside a workspace, ``topics/`` holds the memory and ``MEMORY.md`` at
the root is the entry point; its core section is rendered from
``topics/core.md``. Footnotes cite chat messages, which the session
store keeps, so a workspace holds no copy of any conversation.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from openprogram.host._platform.language import Both

from ._io import atomic_write, run_git
from .store_migrations import (
    _MEMORY_DIR_MODE,
    _MEMORY_FILE_MODE,
    _SUPERSEDED,
    _migrate_permissions_once,
    _owner_only_marker,
    _permissions_migrated,
    _set_aside_superseded,
    cite_chats_directly,
    restrict_workspace_permissions,
)

logger = logging.getLogger(__name__)


def root() -> Path:
    """The memory workspace, created on first use."""
    from openprogram.state.paths import _restrict_to_owner, get_state_dir
    from openprogram.state.store.project.layout import personal_memory_dir

    state = get_state_dir()
    from .policy import selected_root
    from .project_layer import active_root
    path = active_root() or selected_root() or personal_memory_dir()
    path.mkdir(parents=True, exist_ok=True)
    # ``get_state_dir`` protects the profile root when it creates it, but
    # this is the call that brings it into being on a fresh install — the
    # mkdir above makes both levels — so the mode is set here too rather
    # than left to whichever call happened to come first.
    _restrict_to_owner(state, 0o700)
    _restrict_to_owner(path, 0o700)
    return path


def topics_dir() -> Path:
    return root() / "topics"


def timeline_dir() -> Path:
    return root() / "timeline"


def guide() -> Path:
    """``MEMORY.md``: the map, then the core rendered from
    ``topics/core.md``."""
    return root() / "MEMORY.md"


def core() -> Path:
    """The old root ``core.md``, read only until the next write moves its
    content into ``MEMORY.md``."""
    return root() / "core.md"


def state_dir() -> Path:
    """Bookkeeping that is about memory but is not memory.

    Inside the runtime directory, which the workspace revision ignores.
    A file that changed on every poll would otherwise look like a
    concurrent write to anything holding a revision.
    """
    from .workspace_layout import ensure_runtime_dir

    return ensure_runtime_dir(root())


_WORKSPACE_ID = re.compile(r"w-[0-9a-f]{8}")


def workspace_id() -> str:
    """Stable identity for markers written by this memory workspace."""
    path = state_dir() / "workspace-id"
    try:
        current = path.read_text(encoding="utf-8").strip()
    except OSError:
        current = ""
    if _WORKSPACE_ID.fullmatch(current):
        return current

    from .management.transaction import workspace_write_lock

    with workspace_write_lock(root()):
        try:
            current = path.read_text(encoding="utf-8").strip()
        except OSError:
            current = ""
        if not _WORKSPACE_ID.fullmatch(current):
            current = f"w-{uuid.uuid4().hex[:8]}"
            atomic_write(path, current + "\n", mode=0o600, fsync_dir=True)
    return current


_git_initialized: set[Path] = set()


def ensure(*, initialize_empty: bool = True) -> Path:
    """Prepare a workspace, optionally deferring its first setup for automatic recall."""
    from .workspace_layout import runtime_dir

    base = root()
    if not initialize_empty and base not in _git_initialized:
        # Only a completely empty directory can skip setup. Even a hidden
        # transaction backup or an old-format file requires normal recovery.
        # Do not cache this observation: a writer may initialize it at any time.
        with os.scandir(base) as entries:
            if next(entries, None) is None:
                return base
    # An initialized workspace already owns its layout. In particular, do not
    # recreate ``topics/`` while a transaction has temporarily moved it into
    # its backup before installing the staged replacement.
    marker = base / ".git" / "openprogram-memory-ready"
    install_backup = base / f"{runtime_dir(base).name}-block-backup"
    has_layout = (base / "topics").is_dir()
    if (base in _git_initialized or marker.is_file()) and (
        has_layout or install_backup.is_dir()
    ):
        if install_backup.is_dir():
            from .management.block_views import recover_stranded_install_backup
            from .management.transaction import workspace_write_lock
            with workspace_write_lock(base):
                if install_backup.is_dir():
                    recover_stranded_install_backup(base)
        _ensure_git_history(base)
        _migrate_permissions_once(base)
        cite_chats_directly(base)
        return base
    _set_aside_superseded(base)
    (base / "topics").mkdir(parents=True, exist_ok=True)
    _ensure_git_history(base)
    _migrate_permissions_once(base)
    cite_chats_directly(base)
    # Nothing seeds the always-on block. It is rendered from
    # ``topics/core.md``, so an empty workspace has no block, and a
    # placeholder written here would look like a master to the render and
    # let it replace a hand-written ``core.md`` that was never moved.
    return base


def _ensure_git_history(base: Path) -> None:
    """Create a private Git repository and snapshot pre-existing memory."""
    from .management.transaction import TransactionError, workspace_write_lock
    from .runtime.state import RuntimeStateStore
    from .workspace_layout import RUNTIME_DIR_NAMES

    if shutil.which("git") is None:
        raise TransactionError(
            "GIT_UNAVAILABLE",
            Both("Git is required for Memory history but was not found", "记忆的历史需要 Git，但没有找到 Git"),
            details={"memory_committed": False, "git_committed": False},
        )
    if base in _git_initialized:
        return
    marker = base / ".git" / "openprogram-memory-ready"
    if marker.is_file():
        _git_initialized.add(base)
        return
    try:
        with workspace_write_lock(base):
            if base in _git_initialized or marker.is_file():
                _git_initialized.add(base)
                return
            if not (base / ".git").exists():
                run_git(base, "init", "-q", check=True)
            marker = base / ".git" / "openprogram-memory-ready"
            for key, value in (
                ("user.name", "OpenProgram Memory"),
                ("user.email", "memory@openprogram.local"),
            ):
                configured = run_git(base, "config", "--local", "--get", key)
                if configured.returncode != 0:
                    run_git(base, "config", "--local", key, value, check=True)
            exclude = base / ".git" / "info" / "exclude"
            current_excludes = (
                exclude.read_text(encoding="utf-8")
                if exclude.is_file()
                else ""
            )
            additions = [
                f"/{name}*"
                for name in RUNTIME_DIR_NAMES
                if f"/{name}*" not in current_excludes.splitlines()
            ]
            if additions:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                exclude.write_text(
                    current_excludes.rstrip("\n")
                    + ("\n" if current_excludes else "")
                    + "\n".join(additions)
                    + "\n",
                    encoding="utf-8",
                )
            head = run_git(base, "rev-parse", "--verify", "HEAD")
            commit = RuntimeStateStore(base).git_commit(
                "memory: initialize history"
            )
            if commit is None:
                if head.returncode != 0:
                    run_git(
                        base,
                        "commit",
                        "-q",
                        "--allow-empty",
                        "-m",
                        "memory: initialize history",
                        check=True,
                    )
            marker.write_text("ready\n", encoding="utf-8")
            _git_initialized.add(base)
    except (OSError, subprocess.SubprocessError) as exc:
        raise TransactionError(
            "GIT_UNAVAILABLE",
            Both(f"Memory Git history could not be initialized: {exc}", f"无法初始化记忆的 Git 历史：{exc}"),
            details={"memory_committed": False, "git_committed": False},
        ) from exc


__all__ = [
    "_MEMORY_DIR_MODE",
    "_MEMORY_FILE_MODE",
    "_SUPERSEDED",
    "_ensure_git_history",
    "_migrate_permissions_once",
    "_owner_only_marker",
    "_permissions_migrated",
    "_set_aside_superseded",
    "cite_chats_directly",
    "core",
    "ensure",
    "guide",
    "restrict_workspace_permissions",
    "root",
    "state_dir",
    "timeline_dir",
    "topics_dir",
    "workspace_id",
]
