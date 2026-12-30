"""Path resolution helper for worktree-aware tools.

When an active agent worktree is bound to the current context (via
:func:`openprogram.state.worktree.context.set_worktree`), file tools should:

  * resolve a *relative* path against the worktree root,
  * surface a soft warning when an absolute path falls outside the
    worktree (D6 — warn-not-block: the LLM may legitimately need to
    read /etc/passwd or similar; we say so but don't refuse).

When no worktree is bound, behaviour is unchanged: relative paths
remain an error in the existing tools (caller has to pass absolute).

The single :func:`resolve_path` helper hands back ``(abs_path,
outside_warning)`` — ``outside_warning`` is a non-empty string when
the path is outside the worktree (used by tool wrappers to prepend
``[outside worktree]`` to their reply), or ``None`` when the path
is inside (or no worktree is bound). The string is human-readable,
LLM-friendly, and includes the worktree path for debugging.
"""
from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Optional

from openprogram.host._platform.filesystem import drive_path
from openprogram.state.worktree.context import current_worktree_path


_LOG = logging.getLogger(__name__)

# Lower-layer ports filled by upper layers (runtime session binding, skills loader)
# so openprogram.state never imports runtime or extensions upward.
_session_id_provider: Optional[Callable[[], Optional[str]]] = None
_allowed_root_providers: dict[str, Callable[[], Iterable[Path | str]]] = {}


def register_session_id_provider(provider: Optional[Callable[[], Optional[str]]]) -> None:
    """Register a callback returning the active conversation's session id."""
    global _session_id_provider
    _session_id_provider = provider


def register_allowed_root_provider(
    name: str, provider: Callable[[], Iterable[Path | str]],
) -> None:
    """Register a callback yielding expected read-only directories outside the worktree."""
    _allowed_root_providers[name] = provider


def resolve_path(file_path: str) -> tuple[str, Optional[str]]:
    """Return ``(absolute_path, outside_warning)``.

    A path spelled the way Git Bash prints it (``/c/Users/me``) is first read
    as the Windows path it names (``drive_path``). Then:

      * No worktree bound + relative path → returns the path as-is
        with no warning. The caller's existing absolute-path check
        will reject it. (Backwards-compatible: existing tools refuse
        relative paths when no worktree context exists.)
      * Worktree bound + relative path → resolve against worktree
        root, no warning.
      * Worktree bound + absolute path inside worktree → no rewrite,
        no warning.
      * Worktree bound + absolute path *outside* worktree → no
        rewrite, warning string returned.
    """
    file_path = drive_path(file_path)
    wt = current_worktree_path()
    if not wt:
        return file_path, None
    try:
        wt_real = os.path.realpath(wt)
    except Exception:
        wt_real = wt

    if not os.path.isabs(file_path):
        # Resolve relative to worktree root.
        resolved = os.path.normpath(os.path.join(wt_real, file_path))
        # If the LLM passed something like ``../foo`` that escapes the
        # worktree, flag as outside. We still return the resolved path
        # so the operation can proceed (warn-not-block).
        try:
            Path(resolved).resolve().relative_to(Path(wt_real).resolve())
            return resolved, None
        except ValueError:
            return resolved, (
                f"[outside worktree] resolved path {resolved!r} escapes "
                f"the active worktree {wt!r}; proceeding anyway."
            )
        except Exception:
            return resolved, None

    # Absolute path: check containment.
    try:
        Path(file_path).resolve().relative_to(Path(wt_real).resolve())
        return file_path, None
    except ValueError:
        if _is_expected_external_path(file_path):
            # Registered references, the current session's own files/, and installed
            # skill directories are expected non-worktree reads; stay quiet.
            return file_path, None
        msg = (
            f"[outside worktree] {file_path!r} is outside the active "
            f"worktree {wt!r}; proceeding anyway."
        )
        _LOG.warning(msg)
        return file_path, msg
    except Exception:
        return file_path, None


def _under_root(target: str, root: str) -> bool:
    return target == root or target.startswith(root.rstrip(os.sep) + os.sep)


def _is_expected_external_path(file_path: str) -> bool:
    target = os.path.realpath(file_path)
    return (
        _in_reference(target)
        or _in_session_files(target)
        or _in_installed_skills(target)
    )


def _in_reference(target: str) -> bool:
    try:
        from openprogram.state.directory_references import list_references

        for item in list_references():
            root = os.path.realpath(item.path)
            if _under_root(target, root):
                return True
    except Exception:
        return False
    return False


def _in_session_files(target: str) -> bool:
    """Whether ``target`` lies inside the current conversation's own ``files/`` directory."""
    provider = _session_id_provider
    if provider is None:
        return False
    try:
        from openprogram.state.paths import get_state_dir
        from openprogram.state.store.record.record import folder_name
        from openprogram.state.store.session.files.placement import conversations_of
        from openprogram.state.store.session.session_store.storage import is_session_id

        session_id = provider()
        if not session_id or not is_session_id(session_id):
            return False
        files_dir = conversations_of(get_state_dir() / "projects") / folder_name(session_id) / "files"
        root = os.path.realpath(str(files_dir))
        return _under_root(target, root)
    except Exception:
        _LOG.debug("could not resolve current session files directory", exc_info=True)
        return False


def _installed_skill_roots() -> list[Path]:
    roots: list[Path] = []
    try:
        from openprogram.state.paths import get_state_dir

        state_dir = get_state_dir()
        roots.append(state_dir / "skills")
        roots.append(state_dir / "cache" / "skills")
        roots.append(state_dir / "cache" / "openprogram-remotes")
    except Exception:
        _LOG.debug("could not resolve state skill directories", exc_info=True)
    for name, provider in list(_allowed_root_providers.items()):
        try:
            for item in provider():
                roots.append(Path(item))
        except Exception:
            _LOG.debug("allowed root provider %r failed", name, exc_info=True)
    try:
        xdg_cache = os.environ.get("XDG_CACHE_HOME")
        cache_base = Path(xdg_cache).expanduser() if xdg_cache else (Path.home() / ".cache")
        roots.append(cache_base / "openprogram" / "skills")
    except Exception:
        _LOG.debug("could not resolve XDG skill cache directory", exc_info=True)
    try:
        home = Path.home()
        codex_home = os.environ.get("CODEX_HOME")
        if codex_home and codex_home.strip():
            roots.append(Path(codex_home).expanduser() / "skills")
        for rel in (
            (".codex", "skills"),
            (".agents", "skills"),
            (".claude", "skills"),
            (".cursor", "skills"),
            (".gemini", "skills"),
        ):
            roots.append(home.joinpath(*rel))
    except Exception:
        _LOG.debug("could not resolve user home skill directories", exc_info=True)
    return roots


def _in_installed_skills(target: str) -> bool:
    """Whether ``target`` lies inside an installed skill directory."""
    for candidate in _installed_skill_roots():
        try:
            root = os.path.realpath(str(candidate))
        except Exception:
            continue
        if _under_root(target, root):
            return True
    return False


def default_root() -> str:
    """The folder a file tool searches when it is given no path: the
    bound worktree (or the folder the turn runs in), else the default
    workdir, else the process cwd."""
    wt = current_worktree_path()
    if wt:
        return wt
    try:
        from openprogram.state.paths import get_default_workdir
        return str(get_default_workdir())
    except Exception:
        return os.getcwd()


def resolve_root(path: Optional[str]) -> tuple[str, Optional[str]]:
    """``(directory, outside_warning)`` for a search tool's ``path``
    argument: omitted means :func:`default_root`; relative means relative
    to the bound worktree (left relative when none is bound, so the
    tool's own absolute-path check still answers)."""
    if not path:
        return default_root(), None
    return resolve_path(path)


__all__ = [
    "resolve_path",
    "resolve_root",
    "default_root",
    "register_session_id_provider",
    "register_allowed_root_provider",
]
