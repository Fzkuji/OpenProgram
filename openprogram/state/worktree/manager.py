"""WorktreeManager — the process-wide owner of git worktree lifecycle.

Implements ``docs/design/runtime/agent-worktree.md`` Part 4 step 2:

  * :meth:`create_worktree` — ``git worktree add`` + persist
  * :meth:`merge_worktree` — ``git merge`` (ff-only / squash / no-ff)
  * :meth:`discard_worktree` — ``git worktree remove --force`` + branch -D
  * :meth:`restore_worktree` — the folder again, when it is gone
  * ``results.put_away`` — what Git ignores in it goes to the trash first
  * :meth:`get_worktree` / :meth:`list_worktrees`

Safety: every create call validates that the prospective
``worktree_path`` is NOT under ``~/.openprogram/projects/`` (D4) and
the ``source_repo`` IS a real git repo (D14). Merge failures keep
the worktree alive (Part 5 #3); the entity transitions ``committing``
→ ``active`` with an ``error`` stamp.
"""
from __future__ import annotations

import os
import re
import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.host._platform.language import Both, chinese_of
from openprogram.host._platform.lean_imports import on_use
from openprogram.host._platform.process_ownership import run_with_deadline
from openprogram.state import paths as state_paths
from openprogram.state.facts import host as host_facts
from openprogram.state.worktree.include_sync import sync_include_files
from openprogram.state.files.git_long_paths import LONG_PATH_OPTIONS, keep_long_paths
from openprogram.state.worktree.pull_request_reference import PrRefError, fetch_pr_branch, parse_pr_ref
from openprogram.state.worktree.store import (
    CURRENT_BRANCH,
    _worktrees_lock,
    find_active_for_session,
    list_worktrees as _store_list,
    load_worktree,
    save_worktree,
)
from openprogram.state.worktree.types import (
    Worktree,
    WorktreeStatus,
    can_transition,
    is_terminal,
    mint_worktree_id,
)

results = on_use("openprogram.state.worktree.results")


def _broadcast_worktree_status(wt: Worktree) -> None:
    """Push a ``worktree_status`` envelope through the WS server.

    Mirrors :func:`openprogram.runtime.jobs.runner._broadcast`
    — best-effort. The full row is included inline so the right-rail
    panel can patch its local cache without a second round-trip.

    步 4：走总线（ws.frame 事件），不再 import webui；帧 type/data 字段不变。
    """
    from openprogram.state.event_sink import emit_ws_frame
    emit_ws_frame({
        "type": "worktree_status",
        "data": {
            "worktree_id": wt.id,
            "status": wt.status.value,
            "parent_session": wt.parent_session,
            "parent_job": wt.parent_job,
            "branch_name": wt.branch_name,
            "source_repo": wt.source_repo,
            "merge_sha": wt.merge_sha,
            "error": wt.error,
            "worktree": wt.to_dict(),
        },
    })


# Subprocess timeout cap. Git operations on user repos should be fast;
# 60s is a generous ceiling that still avoids deadlock if a hook hangs.
_GIT_TIMEOUT_SECS = 60.0
#: ``_run_git``'s return code for a command it ended at that cap.
_TIMED_OUT = -1

#: Where the last commits of a discarded worktree stay reachable, by the worktree's id, and for how long.
DISCARDED_REFS = "refs/openprogram/discarded/"
DISCARDED_KEPT_SECONDS = 30 * 86400.0

logger = logging.getLogger(__name__)

# ``(worktree) -> id of the unfinished helper Job working in it, or None``,
# registered by the Jobs engine (``runtime/jobs/execution_hooks.py``): the
# state layer does not read Jobs itself.
_owner_check: Optional[Callable[["Worktree"], Optional[str]]] = None


def set_owner_check(check: Optional[Callable[["Worktree"], Optional[str]]]) -> None:
    """Install who answers whether a worktree's helper is still working."""
    global _owner_check
    _owner_check = check


class WorktreeError(Exception):
    """Wrapper for git failures so callers can distinguish them from
    Python-side errors. The string is suitable for surfacing to the
    LLM (it includes git's stderr); its Chinese, for a person, comes with
    it (``Both``) and keeps the code in front."""


def _unknown(worktree_id: str) -> WorktreeError:
    return WorktreeError(Both(f"unknown worktree {worktree_id!r}", f"没有 worktree {worktree_id!r}"))


def _run_git(*args: str, cwd: str) -> tuple[int, str, str]:
    """Run ``git`` with the given args. Returns ``(returncode, stdout,
    stderr)``. Never raises on normal exits (non-zero is OK and
    surfaced via the return tuple)."""
    try:
        proc = run_with_deadline(
            ["git", *LONG_PATH_OPTIONS, *args],
            cwd=cwd,
            text=True,
            encoding="utf-8",
            errors="replace",  # a file's name need not be UTF-8 on Linux
            timeout=_GIT_TIMEOUT_SECS,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError as e:
        if not os.path.isdir(cwd):
            raise WorktreeError(Both(f"folder_missing: {cwd} does not exist", f"folder_missing: 文件夹 {cwd} 不存在")) from e
        raise WorktreeError(Both(f"git binary not found: {e}", f"找不到 git 程序：{e}")) from e
    except subprocess.TimeoutExpired:
        return _TIMED_OUT, "", f"git {' '.join(args)} timed out after {_GIT_TIMEOUT_SECS}s"


def _stop_commands_in(path: str) -> None:
    """The project commands that run in ``path`` end before Git removes it."""
    try:
        host_facts.leave_folder(path)
    except Exception:  # noqa: BLE001 - git says itself what it cannot remove
        logger.warning("commands in %s not stopped", path, exc_info=True)


def _forget_snapshots(path: str) -> None:
    """The project snapshots of a worktree go with its folder. While a turn that works in it runs they stay, and the
    daily pass over the snapshots removes them."""
    from openprogram.state.store.snapshot import project_snapshots

    if os.path.lexists(path):
        return
    try:
        project_snapshots.delete(project_snapshots.open_store(path).name)
    except KeyError:
        pass    # none were taken in it
    except (project_snapshots.NoSnapshot, OSError):
        logger.info("the snapshots of %s are removed later", path, exc_info=True)


def _is_git_repo(path: str) -> bool:
    """True iff ``path`` is the working tree (or .git dir) of a real
    git repo. Empty paths / nonexistent paths short-circuit False."""
    if not path:
        return False
    p = Path(path).expanduser()
    if not p.exists():
        return False
    rc, _, _ = _run_git("rev-parse", "--git-dir", cwd=str(p))
    return rc == 0


def _checkout_top(folder: str) -> str:
    """The top of the checkout ``folder`` is in; ``folder`` itself when it is that, or a repository without files."""
    rc, out, _ = _run_git("rev-parse", "--show-toplevel", "--show-prefix", cwd=folder)
    top, _, prefix = out.partition("\n")
    return os.path.normpath(top) if rc == 0 and top and prefix.strip() else folder


def has_commit(repository: str) -> bool:
    """Whether the repository has a commit a worktree can start from; a new one has none."""
    try:
        return _run_git("rev-parse", "--verify", "--quiet", "HEAD^{commit}", cwd=repository)[0] == 0
    except WorktreeError:
        return False


def _identity(folder: str) -> tuple[str, ...]:
    """Options that let Git commit where no name and address are set for it;
    nothing where the person's own are."""
    if _run_git("var", "GIT_COMMITTER_IDENT", cwd=folder)[0] == 0:
        return ()
    return ("-c", "user.name=OpenProgram", "-c", "user.email=agent@openprogram.local")


def _fill(source_repo: str, path: str, branch: str):
    """What a new checkout gets beside its tracked files: the untracked ones ``.worktreeinclude`` names
    (.env, certs), and what ``.worktreeinit`` does. The outcome of both, as the record keeps it."""
    keep_long_paths(path, lambda *args: _run_git(*args, cwd=path)[:2])
    included = sync_include_files(source_repo, path)
    script = Path(source_repo) / ".worktreeinit"
    if not (script.is_symlink() or script.exists()):
        return included, None, None
    from openprogram.state.worktree.init_script import run_init_script

    ran = run_init_script(source_repo, path, branch_name=branch)
    return included, ran.status, ran.error


def _in_use(wt: Worktree) -> bool:
    """Whether the turns of a conversation run in it: it is not a helper's, and the conversation still exists."""
    if not wt.parent_session or wt.parent_job or wt.ephemeral:
        return False
    try:
        from openprogram.state.store.current import current_store
        return current_store().get_session(wt.parent_session) is not None
    except Exception:  # noqa: BLE001 - nothing is removed on a guess
        logger.debug("conversation of worktree %s not read", wt.id, exc_info=True)
        return True


def _slugify(name: str, default: str) -> str:
    """Sanitize a label for use in a git ref or directory name."""
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", (name or "").strip()).strip("-")
    return (cleaned[:32] or default).lower()


def _own_storage() -> tuple[Path, ...]:
    """The directories OpenProgram keeps conversations and projects in, today's
    and the one of converted conversations. Worktrees MUST NOT be created inside.
    """
    state = state_paths.get_state_dir()
    return tuple(state / name for name in ("conversations", "projects", "conversations-before"))


def _is_inside_sessions_dir(path: Path) -> bool:
    try:
        path = path.resolve()
    except Exception:
        path = path.absolute()
    return any(path.is_relative_to(root.resolve()) for root in _own_storage())


def worktrees_root() -> Path:
    return state_paths.get_state_dir() / "worktrees"


class WorktreeManager:
    """Process-wide singleton. Use :func:`get_manager`.

    Thread-safe via ``self._lock``. State transitions go through
    :meth:`_transition`, which validates against
    :func:`worktree.types.can_transition` and persists the row.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._restoring = threading.Lock()
        #: The worktrees this process merges now.
        self._merging: set[str] = set()

    # Public API

    def find_for_pr(self, pr_number: int) -> Optional[Worktree]:
        """Non-terminal worktree already opened from this PR, if any."""
        for wt in self.list_worktrees():
            if wt.pr_number == pr_number and not is_terminal(wt.status):
                return wt
        return None

    def create_worktree(
        self,
        source_repo: str,
        *,
        branch_name: Optional[str] = None,
        base_ref: str = "HEAD",
        label: Optional[str] = None,
        parent_session: Optional[str] = None,
        parent_job: Optional[str] = None,
        pr: Optional[str] = None,
        destination: Optional[str] = None,
        parent_branch: Optional[str] = None,
        ephemeral: bool = False,
    ) -> Worktree:
        """Create a new worktree on ``source_repo``.

        ``pr`` (optional): a PR number / ``#number`` / ``!number`` / PR URL.
        When set, the PR's head branch is fetched into a local branch
        first (same-repo PR: direct fetch; fork PR: GitHub's
        ``pull/<n>/head`` synthetic ref) and the worktree is checked
        out there — ``branch_name`` / ``base_ref`` are ignored in this
        mode (the fetched branch fills both roles). Requires the
        ``gh`` CLI, authenticated.

        Raises :class:`WorktreeError` on:

          * source_repo is not a git repo (``not_a_git_repo``)
          * source_repo is inside OpenProgram's own storage
            (``worktree_in_sessions_dir``)
          * a worktree with the same branch_name already exists
            (``worktree_exists``)
          * a non-terminal worktree already exists for this PR
            (``pr_worktree_exists``)
          * ``gh`` is missing/unauthenticated, or the PR lookup/fetch
            fails (``pr_ref_error``)
          * the underlying ``git worktree add`` fails (passes stderr)

        Caller (tool wrapper) is responsible for higher-level checks
        like "session already has an active worktree" — the manager
        only enforces the per-repo / filesystem invariants.
        """
        source_repo = os.path.abspath(os.path.expanduser(source_repo))
        if not _is_git_repo(source_repo):
            raise WorktreeError(
                Both(f"not_a_git_repo: {source_repo!r} is not a git repo",
                     f"not_a_git_repo: {source_repo!r} 不是 git 仓库")
            )
        # A project can be a folder of its repository; ``.worktreeinclude`` and the merge are the repository's.
        source_repo = _checkout_top(source_repo)
        if _is_inside_sessions_dir(Path(source_repo)):
            raise WorktreeError(
                Both("worktree_in_sessions_dir: source_repo must not be under "
                     f"{state_paths.get_state_dir()}/conversations or /projects; they belong to "
                     "OpenProgram's own storage.",
                     f"worktree_in_sessions_dir: 仓库不能位于 {state_paths.get_state_dir()} 的 conversations 或 projects 中，"
                     "它们是 OpenProgram 自己的存储位置。")
            )

        pr_number: Optional[int] = None
        if pr is not None and str(pr).strip():
            try:
                pr_number = parse_pr_ref(str(pr))
            except PrRefError as e:
                raise WorktreeError(Both(f"pr_ref_error: {e}", f"pr_ref_error: {chinese_of(e) or e}")) from e
            existing = self.find_for_pr(pr_number)
            if existing is not None:
                raise WorktreeError(
                    Both(f"pr_worktree_exists: PR #{pr_number} already has worktree "
                         f"{existing.id} at {existing.worktree_path} "
                         f"(status={existing.status.value}).",
                         f"pr_worktree_exists: PR #{pr_number} 已有 worktree {existing.id}，位于 {existing.worktree_path}"
                         f"（status={existing.status.value}）。")
                )

        # Reject ref names that could be misparsed as git CLI options.
        # ``git worktree add -b <branch> [<commit-ish>]`` and the later
        # ``merge`` / ``branch -D`` calls all pass these names directly
        # to git as positional args; a leading ``-`` would let an
        # attacker-controlled label inject options (``--upload-pack=...``
        # etc.). The other rejections — empty / whitespace / NUL — are
        # the same constraints git itself applies but with a clearer
        # error message before we shell out.
        def _validate_ref(name: str, kind: str) -> None:
            if not name or "\x00" in name or name.startswith("-"):
                raise WorktreeError(
                    Both(f"invalid_{kind}: {name!r} is not a valid git ref name "
                         f"(must not be empty, start with '-', or contain NUL).",
                         f"invalid_{kind}: {name!r} 不是有效的 git 引用名（不能为空，不能以 - 开头，不能包含 NUL）。")
                )

        wt_id = mint_worktree_id()
        if pr_number is not None:
            slug = _slugify(label or f"pr-{pr_number}", default=wt_id.replace("wt_", ""))
            branch = f"op/wt/pr-{pr_number}-{wt_id[3:9]}"
        else:
            slug = _slugify(label or "wt", default=wt_id.replace("wt_", ""))
            branch = (branch_name or "").strip() or f"op/wt/{slug}-{wt_id[3:9]}"
        _validate_ref(branch, "branch_name")

        fetch_ref: str | None = None
        if pr_number is not None:
            # Fetch the PR head into a throwaway local ref first, then
            # point ``git worktree add`` at it below via base_ref —
            # this reuses the exact same add/persist/broadcast path as
            # every other worktree instead of forking a second one.
            fetch_ref = f"op/wt/_pr-{pr_number}-{wt_id[3:9]}"
            try:
                fetch_pr_branch(
                    pr_number, source_repo=source_repo, local_branch=fetch_ref,
                )
            except PrRefError as e:
                raise WorktreeError(Both(f"pr_ref_error: {e}", f"pr_ref_error: {chinese_of(e) or e}")) from e
            base_ref = fetch_ref
        worktree_added = False
        branch_created = False
        path: Path | None = None
        try:
            _validate_ref(base_ref, "base_ref")
            # Final worktree path lives outside both source_repo and
            # the chat store so neither can accidentally pick up its files.
            path = Path(destination) if destination else worktrees_root() / f"{wt_id}-{slug}"
            if _is_inside_sessions_dir(path):
                raise WorktreeError(
                    Both("worktree_in_sessions_dir: worktree path would land in "
                         "OpenProgram's own storage",
                         "worktree_in_sessions_dir: worktree 的路径会位于 OpenProgram 自己的存储位置")
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists():
                raise WorktreeError(
                    Both(f"worktree_exists: path {path} already exists; "
                         "pass a different label or remove the directory first.",
                         f"worktree_exists: 路径 {path} 已存在，请使用其他名称，或先删除这个文件夹。")
                )

            # Reject duplicate branch refs on the source_repo — git would
            # also reject, but we surface a clean error string.
            rc, _, _ = _run_git(
                "rev-parse", "--verify", f"refs/heads/{branch}",
                cwd=source_repo,
            )
            if rc == 0:
                raise WorktreeError(
                    Both(f"worktree_exists: branch {branch!r} already exists in "
                         f"{source_repo}; pass a unique branch_name.",
                         f"worktree_exists: {source_repo} 中已有分支 {branch!r}，请使用其他分支名。")
                )

            rc, out, err = _run_git(
                "worktree", "add", str(path), "-b", branch, base_ref,
                cwd=source_repo,
            )
            if rc != 0:
                raise WorktreeError(
                    Both(f"git worktree add failed (rc={rc}): {err.strip() or out.strip()}",
                         f"git worktree add 失败（rc={rc}）：{err.strip() or out.strip()}")
                )
            worktree_added = True
            branch_created = True
            if fetch_ref is not None:
                # fetch_ref (the temp fetch ref) is now redundant — `branch`
                # was created pointing at the same commit via `-b`.
                _run_git("branch", "-D", fetch_ref, cwd=source_repo)
                fetch_ref = None

            # Every create_worktree caller (the worktree_create tool,
            # job/plan-mode fan-out) routes through here.
            include_result, init_status, init_error = _fill(source_repo, str(path), branch)
            rc_base, base_out, _ = _run_git("rev-parse", "HEAD", cwd=str(path))
            base_sha = base_out.strip() if rc_base == 0 and base_out.strip() else None

            wt = Worktree(
                id=wt_id,
                source_repo=source_repo,
                worktree_path=str(path),
                branch_name=branch,
                base_ref=base_ref,
                status=WorktreeStatus.ACTIVE,
                parent_session=parent_session,
                parent_job=parent_job,
                parent_branch=parent_branch,
                base_sha=base_sha,
                ephemeral=ephemeral,
                pr_number=pr_number,
                include_synced=include_result.copied,
                include_failed=[f"{p}: {reason}" for p, reason in include_result.failed],
                init_script_status=init_status,
                init_script_error=init_error,
            )
            save_worktree(wt)
        except BaseException:
            if worktree_added and path is not None:
                _run_git("worktree", "remove", "--force", str(path), cwd=source_repo)
                _run_git("worktree", "prune", cwd=source_repo)
            if branch_created:
                _run_git("branch", "-D", branch, cwd=source_repo)
            if fetch_ref is not None:
                _run_git("branch", "-D", fetch_ref, cwd=source_repo)
            raise
        # First-time appearance — `_transition` is only called on
        # subsequent state changes, so we have to push the initial
        # row explicitly. Right-rail panel relies on this to surface
        # newly-created worktrees without polling.
        _broadcast_worktree_status(wt)
        from openprogram.state.event_sink import emit_safe
        emit_safe(
            "worktree.created",
            "system",
            {
                "worktree_id": wt.id,
                "path": wt.worktree_path,
                "branch": wt.branch_name,
                "base_ref": wt.base_ref,
                "source_repo": wt.source_repo,
                "session_id": wt.parent_session,
            },
            metadata={"session": wt.parent_session} if wt.parent_session else None,
        )
        return wt

    def get_worktree(self, worktree_id: str) -> Optional[Worktree]:
        return load_worktree(worktree_id)

    def list_worktrees(
        self,
        *,
        status_filter: Optional[set[WorktreeStatus]] = None,
        parent_session: Optional[str] = None,
        parent_job: Optional[str] = None,
    ) -> list[Worktree]:
        return _store_list(
            status_filter=status_filter,
            parent_session=parent_session,
            parent_job=parent_job,
        )

    def find_active_for_session(
        self, session_id: str, branch_id: Any = CURRENT_BRANCH,
    ) -> Optional[Worktree]:
        """The worktree the session's branch runs in (the current turn's
        branch, else the selected one, when ``branch_id`` is omitted).
        ``None`` finds only a worktree for the whole conversation."""
        return find_active_for_session(session_id, branch_id)

    def summarize(self, wt: Worktree) -> dict:
        """What the worktree holds against the commit it started from:
        commits made in it, the files that differ (committed or not,
        untracked included) and whether anything is uncommitted. Empty
        for a worktree whose directory is gone."""
        empty = {"commits": 0, "files": [], "dirty": False, "exists": False}
        path = wt.worktree_path
        if not path or not os.path.isdir(path):
            return empty
        from openprogram.state.worktree.folder_git import _FIELDS_BEFORE_NAME

        base = wt.base_sha or wt.base_ref or "HEAD"
        # An agent may be running git here: a read must not take the index lock.
        rc_s, out_s, _ = _run_git(
            "--no-optional-locks", "status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all", cwd=path)
        head, tracked, untracked = None, [], []
        entries = iter(out_s.split("\0") if rc_s == 0 else ())
        for entry in entries:
            if entry.startswith("# branch.oid "):
                head = entry.removeprefix("# branch.oid ")
            elif (kind := entry[:1]) in _FIELDS_BEFORE_NAME:
                (untracked if kind == "?" else tracked).append(entry.split(" ", _FIELDS_BEFORE_NAME[kind])[-1])
                if kind == "2":
                    next(entries, None)    # the name it had before
        # A status that timed out may have missed work.
        dirty = bool(tracked or untracked) or rc_s == _TIMED_OUT
        commits = 0
        # Without a commit of its own, what is not committed is all there is.
        if head is None or head != wt.base_sha:
            rc_c, out_c, _ = _run_git("rev-list", "--count", f"{base}..HEAD", cwd=path)
            commits = int(out_c.strip()) if rc_c == 0 and out_c.strip().isdigit() else 0
            rc_d, out_d, _ = _run_git("--no-optional-locks", "diff", "--name-only", "-z", base, cwd=path)
            tracked = [name for name in out_d.split("\0") if name] if rc_d == 0 else []
        return {
            "commits": commits,
            "files": sorted({*tracked, *untracked}),
            "dirty": dirty,
            "exists": True,
        }

    def holds_work(self, wt: Worktree) -> bool:
        """Whether removing the worktree and its branch would lose something:
        a commit of its own, on its branch or checked out in it, a change that
        is not committed, or a result Git ignores. True as well when git does
        not say, and for the commits of a worktree whose directory is gone."""
        base = wt.base_sha or wt.base_ref or "HEAD"
        try:
            if os.path.isdir(wt.worktree_path or ""):
                rc, out, _ = _run_git(
                    "--no-optional-locks", "status", "--porcelain", "--untracked-files=normal", cwd=wt.worktree_path)
                if rc != 0 or out.strip():
                    return True
                rc, out, _ = _run_git("rev-list", "--count", f"{base}..HEAD", cwd=wt.worktree_path)
                if rc != 0 or (out.strip() or "0") != "0" or results.of(wt):
                    return True
            branch = f"refs/heads/{wt.branch_name}"
            rc, out, _ = _run_git("rev-list", "--count", f"{base}..{branch}", "--", cwd=wt.source_repo)
            if rc != 0:
                return _run_git("rev-parse", "--verify", "--quiet", branch, cwd=wt.source_repo)[0] == 0
            return (out.strip() or "0") != "0"
        except (WorktreeError, OSError):
            return True

    def discard_if_unchanged(self, worktree_id: str) -> Optional[Worktree]:
        """Remove an ephemeral worktree that ended with nothing in it
        (Claude Code's rule for an isolated sub-agent). A worktree with
        any commit or file change stays for the user to merge or
        discard. Returns the discarded row, else ``None``."""
        wt = load_worktree(worktree_id)
        if wt is None or not wt.ephemeral or wt.status != WorktreeStatus.ACTIVE:
            return None
        if self.holds_work(wt):
            return None
        # Called once its helper ended (the Job's end, or the caller's wait).
        return self.discard_worktree(worktree_id, force=False, delete_branch=True,
                                     owner_done=True)

    def running_owner(self, wt: Worktree) -> Optional[str]:
        """The id of the helper Job this worktree belongs to while it has
        not ended, else None: the folder is still being written to. The
        Jobs engine answers (``set_owner_check``); without it nobody holds."""
        if not wt.parent_job or _owner_check is None:
            return None
        try:
            return _owner_check(wt)
        except Exception:  # noqa: BLE001 - an unreadable Job holds nothing
            logger.debug("owner of worktree %s not read", wt.id, exc_info=True)
            return None

    def _refuse_while_owner_runs(self, wt: Worktree, action: str) -> None:
        running = self.running_owner(wt)
        if running is not None:
            raise WorktreeError(
                Both(f"owner_running: the helper {running} still works in worktree {wt.id}; "
                     f"{action} it once that helper has finished, or stop the helper first.",
                     f"owner_running: 子 Agent {running} 仍在 worktree {wt.id} 中工作，请等它结束，或先停止它。")
            )

    def merge_worktree(
        self,
        worktree_id: str,
        *,
        strategy: str = "ff-only",
        delete_branch: bool = False,
        commit_pending: bool = False,
        message: Optional[str] = None,
        owner_done: bool = False,
    ) -> Worktree:
        """Merge the worktree's branch back into ``source_repo`` HEAD.

        Refused while the helper Job it belongs to (``parent_job``) has not
        ended (``owner_running``): it may still be writing. ``owner_done``:
        the caller knows that Job has ended.

        ``commit_pending``: the person asked to merge what the worktree
        holds, so uncommitted and untracked changes are committed first
        (``message``, else a generic one). Without it a dirty worktree is
        refused, as before; the agent commits through bash itself.

        ``strategy="auto"``: fast-forward when possible, else a merge
        commit — what the Merge button does, so a source repository that
        moved on since the worktree started still merges.

        Strategies:

          * ``ff-only`` (default) — fails when not fast-forward.
          * ``squash`` — one commit of what the branch changed, with a
            generic message (the agent can amend with bash later). What the
            person has staged stays staged and is not in it.
          * ``no-ff`` — always create a merge commit.

        On failure the worktree status returns to ``active`` with an
        ``error`` field populated. On success it moves to ``merged``,
        the worktree directory is removed, and (optionally) the branch
        is deleted. What Git ignores in it, such as the results of an
        experiment, is not merged: it goes to the trash and is named in
        ``results`` (``results.put_away``).
        """
        wt = load_worktree(worktree_id)
        if wt is None:
            raise _unknown(worktree_id)
        if wt.status != WorktreeStatus.ACTIVE:
            raise WorktreeError(
                Both(f"worktree {worktree_id} is in status {wt.status.value}; "
                     "merge only allowed from active.",
                     f"worktree {worktree_id} 的状态是 {wt.status.value}，只有 active 状态可以合并。")
            )
        if not owner_done:
            self._refuse_while_owner_runs(wt, "merge")
        # Refuse if there are uncommitted / untracked changes — agent
        # has to commit explicitly first (D7). ``git status --porcelain``
        # is empty when clean.
        rc, out, _ = _run_git("status", "--porcelain", cwd=wt.worktree_path)
        if rc == 0 and out.strip() and commit_pending:
            _run_git("add", "-A", cwd=wt.worktree_path)
            rc_c, out_c, err_c = _run_git(
                *_identity(wt.worktree_path), "commit", "-m", (message or "").strip()
                or f"Work from worktree {wt.id} ({wt.branch_name})",
                cwd=wt.worktree_path,
            )
            if rc_c != 0:
                raise WorktreeError(
                    Both(f"commit_failed: {err_c.strip() or out_c.strip()}",
                         f"commit_failed: 提交失败：{err_c.strip() or out_c.strip()}")
                )
            rc, out, _ = _run_git("status", "--porcelain", cwd=wt.worktree_path)
        if rc == 0 and out.strip():
            raise WorktreeError(
                Both("worktree_dirty: uncommitted or untracked changes in "
                     f"{wt.worktree_path}; commit or stash first.\n"
                     f"--- git status --porcelain ---\n{out.rstrip()}",
                     f"worktree_dirty: {wt.worktree_path} 中有未提交或未跟踪的更改，请先提交或储藏。\n"
                     f"--- git status --porcelain ---\n{out.rstrip()}")
            )

        # The agent may have switched to another branch in its worktree: merging the
        # worktree's own branch would then report a merge and leave the work out.
        rc, out, _ = _run_git("rev-list", "--count", f"{wt.branch_name}..HEAD", "--", cwd=wt.worktree_path)
        if rc == 0 and (out.strip() or "0") != "0":
            _, head, _ = _run_git("rev-parse", "--abbrev-ref", "HEAD", cwd=wt.worktree_path)
            raise WorktreeError(
                Both(f"other_branch: the worktree has {head.strip() or 'another commit'} checked out, whose commits are "
                     f"not on its branch {wt.branch_name}. Bring them to that branch, then merge.",
                     f"other_branch: worktree 当前检出的是 {head.strip() or '另一个提交'}，它的提交不在 worktree 的分支 {wt.branch_name} 上。"
                     "请先把这些提交移到该分支，再合并。")
            )

        # A merge the person has begun in the checkout is theirs to finish: Git
        # would refuse this one, and taking a failed merge back would end it.
        rc, _, _ = _run_git("rev-parse", "--verify", "--quiet", "MERGE_HEAD", cwd=wt.source_repo)
        if rc == 0:
            raise WorktreeError(
                Both(f"merge_in_progress: a merge is not finished in {wt.source_repo}. Commit or abort it, then merge again.",
                     f"merge_in_progress: {wt.source_repo} 中有未完成的合并。请提交或中止它，然后重新合并。")
            )

        # Move to committing — gates concurrent merge attempts.
        self._transition(wt, WorktreeStatus.COMMITTING)
        self._merging.add(wt.id)

        try:
            if strategy == "auto":
                rc_ff, _, _ = _run_git(
                    "merge-base", "--is-ancestor", "HEAD", wt.branch_name,
                    cwd=wt.source_repo,
                )
                strategy = "ff-only" if rc_ff == 0 else "no-ff"
            if strategy == "ff-only":
                rc, out, err = _run_git("merge", "--ff-only", wt.branch_name, cwd=wt.source_repo)
            elif strategy == "squash":
                rc, out, err = self._squash(wt)
            elif strategy == "no-ff":
                rc, out, err = _run_git(
                    *_identity(wt.source_repo), "merge", "--no-ff", wt.branch_name, "-m",
                    f"merge worktree {wt.id} ({wt.branch_name})", cwd=wt.source_repo)
            else:
                raise WorktreeError(
                    Both(f"unknown merge strategy {strategy!r}; "
                         "expected ff-only / squash / no-ff.",
                         f"没有合并方式 {strategy!r}，可用：ff-only、squash、no-ff。")
                )
            if rc != 0:
                # Surface a typed error so the tool wrapper can map to
                # the design's error codes.
                msg = err.strip() or out.strip() or f"git merge failed rc={rc}"
                code = "merge_conflict" if "conflict" in msg.lower() else (
                    "not_fast_forward" if "not possible" in msg.lower()
                    or "non-fast-forward" in msg.lower() else "merge_failed"
                )
                if code == "merge_conflict" or strategy == "no-ff":
                    # Leave the source repository as it was: the
                    # conflict is resolved in the worktree, never by
                    # stranding the user's checkout mid-merge. A hook that
                    # refuses the merge commit leaves one begun as well.
                    _run_git("merge", "--abort", cwd=wt.source_repo)
                # Move back to active so the caller can retry / discard.
                wt.error = f"{code}: {msg}"
                self._transition(wt, WorktreeStatus.ACTIVE)
                why = {"merge_conflict": "更改与检出目录冲突，worktree 保持不变", "not_fast_forward": "检出目录已有新的提交，无法快进合并"}
                raise WorktreeError(Both(wt.error, f"{code}: {why.get(code, '合并失败')}：{msg}"))

            # Capture the merge sha + diff size for audit.
            rc_head, head_out, _ = _run_git(
                "rev-parse", "HEAD", cwd=wt.source_repo,
            )
            merge_sha = head_out.strip() if rc_head == 0 else None
            # Files changed: count unique paths between base_ref and HEAD.
            rc_diff, diff_out, _ = _run_git(
                "diff", "--name-only", f"{wt.base_sha or wt.base_ref}..HEAD",
                cwd=wt.source_repo,
            )
            files_changed = (
                len([ln for ln in diff_out.splitlines() if ln.strip()])
                if rc_diff == 0 else 0
            )

            # Remove the worktree directory itself; safe to do here
            # since we already verified clean above.
            _stop_commands_in(wt.worktree_path)
            if results.put_away(wt):
                rc_rm, _, err_rm = _run_git(
                    "worktree", "remove", wt.worktree_path,
                    cwd=wt.source_repo,
                )
                if rc_rm != 0:
                    # Force-remove rather than leaving a half-state.
                    _run_git(
                        "worktree", "remove", "--force", wt.worktree_path,
                        cwd=wt.source_repo,
                    )
                _forget_snapshots(wt.worktree_path)

            if delete_branch:
                _run_git(
                    "branch", "-D", wt.branch_name, cwd=wt.source_repo,
                )

            wt.merge_sha = merge_sha
            wt.files_changed = files_changed
            wt.error = None
            self._transition(wt, WorktreeStatus.MERGED)
            from openprogram.state.event_sink import emit_safe
            emit_safe(
                "worktree.removed",
                "system",
                {
                    "worktree_id": wt.id,
                    "path": wt.worktree_path,
                    "branch": wt.branch_name,
                    "source_repo": wt.source_repo,
                    "reason": "merged",
                    "session_id": wt.parent_session,
                },
                metadata={"session": wt.parent_session} if wt.parent_session else None,
            )
            return wt
        except WorktreeError:
            raise
        except Exception as e:  # noqa: BLE001
            wt.error = f"unexpected_failure: {type(e).__name__}: {e}"
            self._transition(wt, WorktreeStatus.ACTIVE)
            raise WorktreeError(Both(wt.error, f"unexpected_failure: 合并时出现意外错误：{type(e).__name__}: {e}")) from e
        finally:
            self._merging.discard(wt.id)

    def _squash(self, wt: Worktree) -> tuple[int, str, str]:
        """Commit what the branch changed onto ``source_repo`` HEAD as one commit, and nothing the person has staged.

        A failure leaves the checkout as it was."""
        repo, branch = wt.source_repo, wt.branch_name
        if _run_git("merge-base", "--is-ancestor", branch, "HEAD", cwd=repo)[0] == 0:
            return 0, "", ""    # the checkout has it all
        own, message = _identity(repo), f"squash-merge worktree {wt.id} ({branch})"
        if _run_git("merge-base", "--is-ancestor", "HEAD", branch, cwd=repo)[0] == 0:
            # Committing the index would take what is staged in it, so the commit is made of the branch's files.
            signs = _run_git("config", "--type=bool", "commit.gpgsign", cwd=repo)[1].strip() == "true"
            rc, commit, err = _run_git(
                *own, "commit-tree", *(("-S",) if signs else ()), "-p", "HEAD", "-m", message, f"{branch}^{{tree}}", cwd=repo)
            return _run_git("merge", "--ff-only", commit.strip(), cwd=repo) if rc == 0 else (rc, "", err)
        # The checkout moved on: Git refuses this while anything is staged, so the index holds only the merge.
        rc, out, err = _run_git(*own, "merge", "--squash", branch, cwd=repo)
        begun = rc == 1    # 2 is a merge that Git refused to begin
        if rc == 0:
            rc, out, err = _run_git(*own, "commit", "-m", message, cwd=repo)
            begun = rc != 0
        if begun:
            _run_git("reset", "--merge", cwd=repo)
        return rc, out, err

    def restore_worktree(self, wt: Worktree) -> None:
        """Make the folder of an active worktree again when it is gone: from its branch, whose commits are all
        there, or from the commit it started at when the branch is gone too."""
        path, repo = wt.worktree_path, wt.source_repo
        with self._restoring:
            if os.path.isdir(path):
                return
            try:
                # Git still counts the branch as checked out in the folder that is gone. ``prune`` would also
                # forget the person's other worktrees whose disk is not connected now.
                _run_git("worktree", "remove", "--force", path, cwd=repo)
                kept = _run_git("rev-parse", "--verify", "--quiet", f"refs/heads/{wt.branch_name}", cwd=repo)[0] == 0
                where = (wt.branch_name,) if kept else ("-b", wt.branch_name, wt.base_sha or wt.base_ref)
                rc, out, err = _run_git("worktree", "add", path, *where, cwd=repo)
                why = Both.of(err.strip() or out.strip()) if rc else None
            except WorktreeError as exc:
                why = Both.of(exc)
            if why is not None:
                raise WorktreeError(
                    Both(f"The worktree folder {path} is gone and could not be made again: {why}. "
                         "Keep it as a git branch to work in the project folder instead.",
                         f"worktree 的文件夹 {path} 已不存在，也无法重新创建：{chinese_of(why) or why}。"
                         "要改为在项目文件夹中工作，请把它保留为 git 分支。"))
            _fill(repo, path, wt.branch_name)
        _broadcast_worktree_status(wt)

    def reopen_interrupted_merge(self, worktree_id: str) -> Optional[Worktree]:
        """Make a worktree active again whose merge ended with the process that
        ran it, so that it can be merged again; any other row is returned as it is."""
        wt = load_worktree(worktree_id)
        if wt is None or wt.status != WorktreeStatus.COMMITTING or wt.id in self._merging:
            return wt
        return self._transition(wt, WorktreeStatus.ACTIVE)

    def _only_here(self, wt: Worktree, *, delete_branch: bool) -> Optional[list[tuple[str, list[str]]]]:
        """The commits that would be lost with the worktree, newest first, each with its parents: those checked
        out in it or on its branch that no other branch, tag or remote holds. ``None`` when Git does not say."""
        inside = os.path.isdir(wt.worktree_path or "")
        rc, out, _ = _run_git(
            "rev-list", "--parents", "--ignore-missing",
            *(("HEAD",) if inside else ()), *((f"refs/heads/{wt.branch_name}",) if delete_branch else ()),
            "--not", *((f"--exclude={wt.branch_name}",) if delete_branch else ()), "--branches", "--tags", "--remotes",
            *((wt.base_sha,) if wt.base_sha else ()),
            cwd=wt.worktree_path if inside else wt.source_repo)
        if rc != 0:
            return None
        rows = [line.split() for line in out.splitlines() if line]
        return [(commit, parents) for commit, *parents in rows]

    def discard_worktree(
        self,
        worktree_id: str,
        *,
        force: bool = False,
        delete_branch: bool = True,
        owner_done: bool = False,
        keep_results: bool | None = None,
    ) -> Worktree:
        """Tear down the worktree without merging.

        ``force=False`` (default) refuses to discard a dirty worktree
        and one with commits that are merged nowhere; the caller has to
        set ``force=True`` to drop them. Such commits then stay reachable
        for 30 days (``DISCARDED_REFS``) and the record names the last.
        ``keep_results`` moves what Git ignores in it to the trash, like
        :meth:`merge_worktree`. It is on unless ``force`` is, and whoever
        discards for a person turns it on with ``force`` too.
        Refused, forced or not, while the helper Job it belongs to has not
        ended; ``owner_done``: the caller knows it has (its end, a spawn
        that failed to start).
        """
        wt = load_worktree(worktree_id)
        if wt is None:
            raise _unknown(worktree_id)
        if is_terminal(wt.status):
            # Idempotent — already discarded / merged / kept. Just
            # return the current row.
            return wt
        if not owner_done:
            self._refuse_while_owner_runs(wt, "discard")

        if not force and os.path.isdir(wt.worktree_path):
            rc, out, _ = _run_git(
                "status", "--porcelain", cwd=wt.worktree_path,
            )
            if rc == 0 and out.strip():
                raise WorktreeError(
                    Both("worktree_dirty: uncommitted changes in "
                         f"{wt.worktree_path}; pass force=True to drop them.",
                         f"worktree_dirty: {wt.worktree_path} 中有未提交的更改；要丢弃它们，请强制丢弃这个 worktree。")
                )
        lost = self._only_here(wt, delete_branch=delete_branch)
        if not force and (lost is None or lost):
            en, zh = (("commits Git could not count", "Git 未能统计的提交") if lost is None
                      else (f"{len(lost)} commit{'s' * (len(lost) > 1)}", f"{len(lost)} 个提交"))
            raise WorktreeError(
                Both(f"unmerged_commits: worktree {wt.id} has {en} merged nowhere. Merge or keep "
                     "the worktree, or pass force=True to drop them.",
                     f"unmerged_commits: worktree {wt.id} 中有 {zh}没有合并到任何地方。请合并或保留这个 worktree；"
                     "要丢弃这些提交，请强制丢弃。")
            )
        if lost is None:
            delete_branch = False    # what it holds is not known, so its branch stays
        elif lost:
            parents = {parent for _, before in lost for parent in before}
            for commit in [commit for commit, _ in lost if commit not in parents]:
                rc, _, err = _run_git("update-ref", f"{DISCARDED_REFS}{wt.id}/{commit[:12]}", commit, cwd=wt.source_repo)
                if rc == 0:
                    wt.discarded_commits.append(commit)
                else:
                    delete_branch = False
                    logger.warning("commit %s of worktree %s is not kept: %s", commit, wt.id, err.strip())

        _stop_commands_in(wt.worktree_path)
        if not (not force if keep_results is None else keep_results) or results.put_away(wt):
            # Run remove. force=True maps to --force on git side too.
            rm_args: tuple[str, ...] = ("worktree", "remove", wt.worktree_path)
            if force:
                rm_args = ("worktree", "remove", "--force", wt.worktree_path)
            rc, _, err = _run_git(*rm_args, cwd=wt.source_repo)
            if rc != 0:
                # If the worktree directory was already gone (user nuked
                # it manually) git's ``prune`` cleans up — re-run.
                _run_git("worktree", "prune", cwd=wt.source_repo)
            _forget_snapshots(wt.worktree_path)

        if delete_branch:
            _run_git(
                "branch", "-D", wt.branch_name, cwd=wt.source_repo,
            )

        wt.error = None
        self._transition(wt, WorktreeStatus.DISCARDED)
        from openprogram.state.event_sink import emit_safe
        emit_safe(
            "worktree.removed",
            "system",
            {
                "worktree_id": wt.id,
                "path": wt.worktree_path,
                "branch": wt.branch_name,
                "source_repo": wt.source_repo,
                "reason": "discarded",
                "session_id": wt.parent_session,
            },
            metadata={"session": wt.parent_session} if wt.parent_session else None,
        )
        return wt

    def keep_worktree(self, worktree_id: str) -> Worktree:
        """User decides to detach the worktree from OpenProgram but
        keep the directory + branch. The status flips to ``kept`` —
        we no longer set ContextVar to it, but the on-disk worktree
        is intact for the user to ``cd`` into.
        """
        wt = load_worktree(worktree_id)
        if wt is None:
            raise _unknown(worktree_id)
        if is_terminal(wt.status):
            return wt
        self._transition(wt, WorktreeStatus.KEPT)
        return wt

    def gc_abandoned_worktrees(
        self,
        *,
        max_age_seconds: float = 86400.0,
        now: float | None = None,
    ) -> list[str]:
        """Discard stale unowned non-terminal worktrees older than ``max_age_seconds``, and let go of the
        commits of those discarded 30 days ago.

        One that a conversation works in stays as long as the conversation exists.
        One that holds work (:meth:`holds_work`) stays until a person or an
        agent merges, keeps or discards it, however long that takes."""
        cutoff_s = max(0.0, float(max_age_seconds))
        current_ts = time.time() if now is None else float(now)
        reclaimed: list[str] = []
        for wt in _store_list():
            if is_terminal(wt.status):
                if wt.discarded_commits and current_ts - float(wt.completed_at or 0.0) >= DISCARDED_KEPT_SECONDS:
                    self._forget_commits(wt)
                continue
            if _in_use(wt):
                continue
            if _owner_check is not None:
                try:
                    if _owner_check(wt) is not None:
                        continue
                except Exception:
                    logger.debug("owner check failed for worktree %s", wt.id, exc_info=True)
                    continue
            last_ts = float(wt.created_at or 0.0)
            wt_path = Path(wt.worktree_path) if wt.worktree_path else None
            if wt_path is not None and wt_path.exists():
                try:
                    last_ts = max(last_ts, float(wt_path.stat().st_mtime))
                except OSError:
                    pass
            if last_ts > 0 and (current_ts - last_ts) >= cutoff_s and not self.holds_work(wt):
                try:
                    self.discard_worktree(wt.id, delete_branch=True)
                    reclaimed.append(wt.id)
                except Exception:
                    logger.debug("failed reclaiming abandoned worktree %s", wt.id, exc_info=True)
        return reclaimed

    def _forget_commits(self, wt: Worktree) -> None:
        if os.path.isdir(wt.source_repo):
            for commit in wt.discarded_commits:
                _run_git("update-ref", "-d", f"{DISCARDED_REFS}{wt.id}/{commit[:12]}", cwd=wt.source_repo)
        wt.discarded_commits = []
        save_worktree(wt)

    def prepare_and_open_pr(
        self,
        worktree_id: str,
        *,
        title: str,
        body: str = "",
        base_branch: str | None = None,
        draft: bool = False,
        commit_message: str | None = None,
        allow_dirty: bool = True,
        preflight_gate: Callable[[Worktree], dict[str, Any] | bool] | None = None,
        summary_builder: Callable[[Worktree], str] | None = None,
        push: bool = True,
        gh_runner: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Run optional pre-PR gates, commit/push cleanly, and open a GitHub PR via ``gh``,
        or a merge request where ``origin`` is on a GitLab server."""
        wt = load_worktree(worktree_id)
        if wt is None:
            raise _unknown(worktree_id)
        if wt.status != WorktreeStatus.ACTIVE:
            raise WorktreeError(
                Both(f"worktree {worktree_id!r} must be active to open PR (got {wt.status.value})",
                     f"worktree {worktree_id!r} 必须处于 active 状态才能创建 PR（当前是 {wt.status.value}）")
            )
        wt_dir = Path(wt.worktree_path)
        if not wt_dir.is_dir():
            raise WorktreeError(Both(f"worktree directory missing: {wt.worktree_path!r}",
                                     f"worktree 的文件夹不存在：{wt.worktree_path!r}"))

        if preflight_gate is not None:
            gate_res = preflight_gate(wt)
            if isinstance(gate_res, bool):
                gate_dict: dict[str, Any] = {"passed": gate_res}
            elif isinstance(gate_res, dict):
                gate_dict = dict(gate_res)
            else:
                gate_dict = {"passed": bool(getattr(gate_res, "passed", False))}
            if not bool(gate_dict.get("passed", False)):
                return {
                    "opened": False,
                    "blocked_by_gate": True,
                    "worktree_id": wt.id,
                    "branch": wt.branch_name,
                    "gate": gate_dict,
                }
        else:
            gate_dict = {"passed": True}

        pr_body = str(body or "").strip()
        if summary_builder is not None:
            try:
                extra = str(summary_builder(wt) or "").strip()
            except Exception:
                logger.debug("summary_builder failed for %s", wt.id, exc_info=True)
                extra = ""
            if extra:
                pr_body = f"{pr_body}\n\n{extra}".strip() if pr_body else extra

        rc, st_out, st_err = _run_git("status", "--porcelain", cwd=wt.worktree_path)
        if rc != 0:
            raise WorktreeError(Both(f"git status failed: {st_err or st_out}", f"git status 失败：{st_err or st_out}"))
        if st_out.strip():
            if commit_message:
                add_rc, _, add_err = _run_git("add", "--all", cwd=wt.worktree_path)
                if add_rc != 0:
                    raise WorktreeError(Both(f"git add failed: {add_err}", f"git add 失败：{add_err}"))
                cm_rc, _, cm_err = _run_git(
                    *_identity(wt.worktree_path), "commit", "-m", str(commit_message), cwd=wt.worktree_path,
                )
                if cm_rc != 0:
                    raise WorktreeError(Both(f"git commit failed: {cm_err}", f"git commit 失败：{cm_err}"))
            elif not allow_dirty:
                raise WorktreeError(Both("worktree has uncommitted changes and commit_message was not provided",
                                         "worktree 中有未提交的更改，但没有提供提交说明"))

        if push:
            push_rc, _, push_err = _run_git("push", "-u", "origin", "--", wt.branch_name, cwd=wt.worktree_path)
            if push_rc != 0:
                raise WorktreeError(Both(f"git push failed: {push_err}", f"git push 失败：{push_err}"))

        opened = {"opened": True, "blocked_by_gate": False, "worktree_id": wt.id, "branch": wt.branch_name,
                  "base_branch": base_branch or wt.base_ref, "gate": gate_dict, "body": pr_body}
        from openprogram.state.worktree import folder_git, git_hosts

        place = git_hosts.of_folder(wt.worktree_path)
        if gh_runner is None and place.kind == git_hosts.GITLAB:
            from openprogram.state.worktree import merge_requests

            try:
                made = merge_requests.open_from_branch(
                    place, wt.worktree_path, wt.branch_name, base=base_branch, title=title, body=pr_body, draft=draft)
            except folder_git.FolderGitError as exc:
                raise WorktreeError(Both(f"the merge request was not created: {exc}",
                                         f"没有创建合并请求：{chinese_of(exc) or exc}")) from exc
            return {**opened, "pr_url": made["url"]}

        cmd = ["gh", "pr", "create", "--title", str(title), "--body", pr_body, "--head", wt.branch_name]
        if base_branch:
            cmd += ["--base", str(base_branch)]
        if draft:
            cmd.append("--draft")
        run_gh = gh_runner or subprocess.run
        from openprogram.host._platform.process_ownership import no_window_creation_flags
        try:
            proc = run_gh(
                cmd,
                cwd=wt.worktree_path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
                creationflags=no_window_creation_flags(),
            )
        except FileNotFoundError as exc:
            raise WorktreeError(Both(f"gh CLI not found: {exc}", f"找不到 gh 命令：{exc}")) from exc
        if getattr(proc, "returncode", 1) != 0:
            why = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "")).strip()
            raise WorktreeError(Both(f"gh pr create failed: {why}", f"gh pr create 失败：{why}"))
        pr_url = (getattr(proc, "stdout", "") or "").strip().splitlines()[-1].strip() if getattr(proc, "stdout", "").strip() else ""
        return {**opened, "pr_url": pr_url}

    # Internals

    def _transition(
        self,
        wt: Worktree,
        new_status: WorktreeStatus,
    ) -> Worktree:
        """Validate + apply a state change via CAS under cross-process lock, then persist."""
        with self._lock, _worktrees_lock():
            live = load_worktree(wt.id)
            current_status = live.status if live is not None else wt.status
            changed = current_status != new_status
            if changed:
                if not can_transition(current_status, new_status):
                    raise WorktreeError(
                        Both(f"illegal worktree transition {current_status.value} → "
                             f"{new_status.value} (worktree {wt.id})",
                             f"worktree {wt.id} 不能从 {current_status.value} 状态变为 {new_status.value}")
                    )
                wt.status = new_status
                if is_terminal(new_status) and wt.completed_at is None:
                    wt.completed_at = time.time()
            else:
                wt.status = current_status
            save_worktree(wt)
        # Broadcast outside the lock — the WS server has its own
        # synchronisation, and we don't want a slow socket fan-out
        # holding the manager-wide lock. Also broadcast on no-op
        # saves (e.g. error-stamp without status flip) so any panel
        # reading the row gets the updated `error` field.
        _broadcast_worktree_status(wt)
        return wt


# Module-level singleton

_manager_lock = threading.Lock()
_manager: Optional[WorktreeManager] = None


def get_manager() -> WorktreeManager:
    """Process-wide WorktreeManager."""
    global _manager
    with _manager_lock:
        if _manager is None:
            _manager = WorktreeManager()
        return _manager


def _reset_manager_for_tests() -> None:
    """Test helper — drop the singleton so each test sees a fresh manager."""
    global _manager
    with _manager_lock:
        _manager = None


__all__ = [
    "WorktreeError",
    "WorktreeManager",
    "get_manager",
    "worktrees_root",
    "_reset_manager_for_tests",
]
