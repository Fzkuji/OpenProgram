"""Read-only commit-message generation (``/commit-message``)."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any
import logging

from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.host._platform.language import tr

_log = logging.getLogger(__name__)


_MAX_STATUS_CHARS = 20_000
_MAX_CHANGE_CONTEXT_CHARS = 80_000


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
            from openprogram.state.worktree.store import CURRENT_BRANCH

            # The context names a branch only when it is not the selected one.
            active = get_manager().find_active_for_session(
                session_id, session_ctx.get("branch_id") or CURRENT_BRANCH)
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
    result = run_with_deadline(
        ["git", "-c", "core.fsmonitor=false", "-C", str(cwd), *args],
        stdin=subprocess.DEVNULL,
        encoding="utf-8", errors="replace",
        text=True,
        timeout=10,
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
            return {"text": tr("No Git changes to describe.", "没有需要描述的 Git 更改。")}

        diff = _git(cwd, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--")
        scope = "staged changes"
        if not diff.strip():
            diff = _git(cwd, "diff", "--no-ext-diff", "--no-textconv", "--")
            scope = "unstaged changes"
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        return {"text": tr(f"Commit message generation failed: {exc}", f"无法生成提交说明：{exc}")}

    from openprogram.models.providers.streaming.background_llm import build_background_llm

    llm = build_background_llm(call_kind="tool")
    if llm is None:
        return {"text": tr("Commit message generation unavailable: no model has been used yet.",
                           "无法生成提交说明：还没有使用过任何模型。")}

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
        return {"text": tr(f"Commit message generation failed: {type(exc).__name__}: {exc}",
                           f"无法生成提交说明：{type(exc).__name__}: {exc}")}
    return {"text": candidate or tr("Commit message generation returned an empty response.", "模型返回了空的提交说明。")}
