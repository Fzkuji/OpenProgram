"""Read-only commit-message generation (``/commit-message``).

The candidate ends with the co-author trailer of ``state.co_author``.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any
import logging
from openprogram.state.co_author import co_author_trailer

_log = logging.getLogger(__name__)


_MAX_STATUS_CHARS = 20_000
_MAX_CHANGE_CONTEXT_CHARS = 80_000


# A trailer line: "Token: value" / "Token-Name: value". Git's own rule, minus
# the "---" separator handling we do not need here.
_TRAILER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*:\s|^[A-Za-z-]+ #")


def apply_trailers(message: str, *, co_author: str | None) -> str:
    """Append ``co_author`` to ``message`` as a git trailer. Idempotent.

    A blank line is inserted before the trailer when the message does not
    already end in a trailer block; when it does (e.g. ``Signed-off-by:``)
    the new trailer joins that block directly.
    """
    body = message.rstrip()
    if not co_author:
        return body
    lines = body.splitlines()
    if any(line.strip() == co_author for line in lines):
        return body
    if not lines:
        return co_author
    separator = "\n" if _TRAILER_RE.match(lines[-1]) else "\n\n"
    return body + separator + co_author


def _truncate(text: str, limit: int, label: str) -> str:
    marker = f"\n[{label} truncated]"
    if len(text) <= limit:
        return text
    return text[: limit - len(marker)] + marker


def _working_directory(session_ctx: dict[str, Any]) -> Path:
    session_id = str((session_ctx or {}).get("session_id") or "").strip()
    if session_id:
        try:
            from openprogram.state.worktree.manager import get_manager

            active = get_manager().find_active_for_session(session_id)
            if active is not None:
                return Path(active.worktree_path)
        except Exception:
            # Fall back to the project directory or cwd.
            _log.debug("active worktree lookup failed for session %s", session_id, exc_info=True)
        try:
            from openprogram.state.store.project import project_for_session
            from openprogram.state.store.project.project_store import folder_is_here

            project = project_for_session(session_id)
            if project is not None and project.path and folder_is_here(project):
                path = Path(project.path).expanduser()
                if path.is_dir():
                    return path
        except Exception:
            # Fall back to the explicit cwd.
            _log.debug("project lookup failed for session %s", session_id, exc_info=True)

    explicit = str((session_ctx or {}).get("cwd") or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    return Path.cwd()


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.fsmonitor=false", "-C", str(cwd), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
        env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
    )
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout).strip() or "git command failed")
    return result.stdout


def commit_message_builtin_handler(
    session_ctx: dict[str, Any], raw_args: str,
) -> dict[str, str]:
    """Generate one candidate without exposing mutation tools to the model."""
    del raw_args
    cwd = _working_directory(session_ctx)
    try:
        status = _git(cwd, "status", "--short", "--untracked-files=all")
        if not status.strip():
            return {"text": "No Git changes to describe."}

        diff = _git(cwd, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--")
        scope = "staged changes"
        if not diff.strip():
            diff = _git(cwd, "diff", "--no-ext-diff", "--no-textconv", "--")
            scope = "unstaged changes"
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return {"text": f"Commit message generation failed: {exc}"}

    from openprogram.models.providers.streaming.background_llm import build_background_llm

    llm = build_background_llm(call_kind="tool")
    if llm is None:
        return {"text": "Commit message generation unavailable: no model has been used yet."}

    status = _truncate(status, _MAX_STATUS_CHARS, "status")
    system = (
        "Generate one Git commit message from the supplied repository status and diff. "
        "Do not modify files, the Git index, commits, branches, remotes, or configuration. "
        "Return only an imperative subject of at most 72 characters, followed by a body "
        "only when needed. Do not use code fences or commentary."
    )
    user = f"Scope: {scope}\n\nStatus:\n{status}\nDiff:\n{diff or '[no textual diff]'}"
    user = _truncate(user, _MAX_CHANGE_CONTEXT_CHARS, "change context")
    try:
        candidate = str(llm(system, user) or "").strip()
    except Exception as exc:  # noqa: BLE001 - return a command result, do not crash the host
        return {"text": f"Commit message generation failed: {type(exc).__name__}: {exc}"}
    if not candidate:
        return {"text": "Commit message generation returned an empty response."}
    return {"text": apply_trailers(candidate, co_author=co_author_trailer())}
