"""Resolve a PR reference (``123`` / ``#123`` / ``!123`` / the address of a
pull or merge request) into a local branch, ready for ``worktree_create``.

A GitLab server has every merge request under ``merge-requests/<n>/head``, so
plain git fetches it, with git's own sign-in. For GitHub there are two fetch
paths, chosen by ``gh pr view --json isCrossRepository``:

  * same-repo PR — the head branch already exists on ``origin``; a
    plain ``git fetch origin <branch>:<local_branch>`` gets it.
  * fork PR — the head branch lives on the contributor's fork, which
    this repo has no remote for. ``git fetch origin pull/<n>/head:<local_branch>``
    works against GitHub's synthetic per-PR ref without needing the
    fork as a remote (the same trick ``gh pr checkout`` uses).

GitHub requires the ``gh`` CLI, authenticated (``gh auth login``) — used only
to look up the PR's metadata (``headRefName`` / cross-repo flag), not
to do the fetch itself.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from typing import Optional

from openprogram.host._platform.process_ownership import run_with_deadline

_GIT_TIMEOUT_SECS = 60.0

# https://github.com/<owner>/<repo>/pull/<number>[...]
_PR_URL_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/[^/\s]+/[^/\s]+/pull/(\d+)(?:[/?#].*)?$"
)
# https://<GitLab server>[/<folder>]/<group>/<project>/-/merge_requests/<number>[...]
_MR_URL_RE = re.compile(r"^https?://[^/\s]+/\S+?/-/merge_requests/(\d+)(?:[/?#].*)?$")


class PrRefError(Exception):
    """Raised for bad PR input, missing/unauthenticated ``gh``, or a
    failed ``gh``/``git`` call. Message is written to be shown to the
    LLM/user as-is."""


def parse_pr_ref(ref: str) -> int:
    """Parse ``123`` / ``#123`` / ``!123`` / the address of a pull or merge request into its number.

    Raises :class:`PrRefError` with a clear message on anything else.
    """
    text = (ref or "").strip()
    if not text:
        raise PrRefError("empty PR reference")
    m = _PR_URL_RE.match(text) or _MR_URL_RE.match(text)
    if m:
        return int(m.group(1))
    if text.startswith(("#", "!")):
        text = text[1:]
    if text.isdigit():
        return int(text)
    raise PrRefError(
        f"invalid_pr_ref: {ref!r} is not a PR number, '#number', '!number', or a "
        "PR URL (https://github.com/<owner>/<repo>/pull/<number>, "
        "https://gitlab.com/<group>/<project>/-/merge_requests/<number>)"
    )


@dataclass
class PrInfo:
    number: int
    head_ref_name: str
    is_cross_repository: bool
    head_owner: Optional[str]  # set when cross-repository (fork owner login)


def _require_gh() -> str:
    gh = shutil.which("gh")
    if not gh:
        raise PrRefError(
            "gh_not_found: the GitHub CLI (`gh`) is required to resolve a "
            "PR reference into a branch. Install it and run `gh auth login`."
        )
    return gh


def fetch_pr_info(pr_number: int, *, cwd: str) -> PrInfo:
    """``gh pr view <n> --json ...`` — raises :class:`PrRefError` if
    ``gh`` is missing, unauthenticated, or the call fails (e.g. PR not
    found)."""
    gh = _require_gh()
    try:
        proc = run_with_deadline(
            [gh, "pr", "view", str(pr_number),
             "--json", "headRefName,headRepositoryOwner,isCrossRepository"],
            cwd=cwd, text=True, encoding="utf-8", errors="replace", timeout=_GIT_TIMEOUT_SECS,
        )
    except subprocess.TimeoutExpired as e:
        raise PrRefError(f"gh pr view timed out after {_GIT_TIMEOUT_SECS}s") from e
    if proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        if "auth" in stderr.lower() or "gh auth login" in stderr.lower():
            raise PrRefError(
                "gh_not_authenticated: `gh` is not logged in; run "
                f"`gh auth login`. ({stderr})"
            )
        raise PrRefError(f"gh pr view failed (rc={proc.returncode}): {stderr or proc.stdout.strip()}")
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        raise PrRefError(f"gh pr view returned unparsable JSON: {e}") from e
    owner = (data.get("headRepositoryOwner") or {}).get("login")
    return PrInfo(
        number=pr_number,
        head_ref_name=data["headRefName"],
        is_cross_repository=bool(data.get("isCrossRepository")),
        head_owner=owner,
    )


def _run_git(*args: str, cwd: str) -> tuple[int, str, str]:
    proc = run_with_deadline(
        ["git", *args], cwd=cwd, text=True, encoding="utf-8", errors="replace",
        timeout=_GIT_TIMEOUT_SECS,
    )
    return proc.returncode, proc.stdout, proc.stderr


def _merge_request_remote(place, source_repo: str, remote: str) -> str:
    """Where GitLab has the merge request: the project a fork came from, else ``remote``."""
    from openprogram.state.worktree import folder_git, merge_requests

    try:
        return merge_requests.upstream(place, source_repo) or remote
    except folder_git.FolderGitError:
        return remote  # not signed in: git may be, and most projects are no forks


def fetch_pr_branch(
    pr_number: int, *, source_repo: str, local_branch: str, remote: str = "origin",
) -> PrInfo:
    """Resolve the PR, fetch its head commit into ``local_branch`` on
    ``source_repo``, and return the :class:`PrInfo`.

    Same-repo PR: ``git fetch <remote> <headRefName>:<local_branch>``.
    Fork PR: ``git fetch <remote> pull/<n>/head:<local_branch>`` — the
    GitHub-provided synthetic ref, avoiding the need to register the
    fork as a remote (mirrors ``gh pr checkout``).
    GitLab: ``git fetch <remote> merge-requests/<n>/head:<local_branch>``,
    from the project a fork came from when ``<remote>`` is that fork.

    Raises :class:`PrRefError` on any failure. Does not create the
    worktree itself — callers pass ``local_branch`` as
    ``WorktreeManager.create_worktree``'s ``base_ref``.
    """
    from openprogram.state.worktree import git_hosts

    place = git_hosts.of_folder(source_repo)
    if not git_hosts.is_supported(place):
        raise PrRefError(f"{git_hosts.unsupported(place)}; fetch its branch with git instead")
    if place.kind == git_hosts.GITLAB:
        refspec = f"merge-requests/{pr_number}/head:{local_branch}"
        rc, out, err = _run_git("fetch", _merge_request_remote(place, source_repo, remote), refspec, cwd=source_repo)
        if rc != 0:
            raise PrRefError(f"git fetch failed for merge request !{pr_number}: {err.strip() or out.strip()}")
        return PrInfo(number=pr_number, head_ref_name=local_branch, is_cross_repository=False, head_owner=None)
    info = fetch_pr_info(pr_number, cwd=source_repo)
    if info.is_cross_repository:
        refspec = f"pull/{pr_number}/head:{local_branch}"
    else:
        refspec = f"{info.head_ref_name}:{local_branch}"
    rc, out, err = _run_git("fetch", remote, refspec, cwd=source_repo)
    if rc != 0:
        raise PrRefError(
            f"git fetch failed for PR #{pr_number} "
            f"({'fork' if info.is_cross_repository else 'same-repo'}, "
            f"refspec={refspec!r}): {err.strip() or out.strip()}"
        )
    return info


__all__ = [
    "PrRefError",
    "PrInfo",
    "parse_pr_ref",
    "fetch_pr_info",
    "fetch_pr_branch",
]
