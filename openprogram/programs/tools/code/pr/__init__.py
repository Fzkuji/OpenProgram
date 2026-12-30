"""Built-in deferred PR/MR agent tools (GitHub & GitLab).

Six ``@function`` tools, all registered with ``Tier.DEFERRED`` so resident
prompt tokens stay unchanged, and importing this module keeps the backend
implementation (``backend.py``) and git/forge modules strictly lazy:

Read-only tools (``reads_only=True``, allowed in Plan mode and read-only
subagent envelopes):
  * ``pr_list``   — list open/closed pull or merge requests
  * ``pr_read``   — inspect PR/MR metadata, body, conversation, and review threads
  * ``pr_diff``   — inspect bounded, paginated file diffs (with optional path filter)
  * ``pr_checks`` — inspect CI checks / pipeline jobs and conclusions

Mutating external-side-effect tools (``requires_approval=True``,
``unsafe_in=["plan"]``, ``sends_on_behalf=True``):
  * ``pr_review``       — submit approve / request_changes / comment review
  * ``pr_reply_thread`` — reply to (and optionally resolve/reopen) a review thread
"""
from __future__ import annotations

from typing import Any, Literal

from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles

_READ_PROFILE = tool_profiles.ToolProfile(
    capability=lambda _args: "fs.read",
    reads_only=lambda _args: True,
    runs_beside_others=lambda _args: True,
)

for _ro_name in ("pr_list", "pr_read", "pr_diff", "pr_checks"):
    tool_profiles.register(_ro_name, _READ_PROFILE)

tool_profiles.register(
    "pr_review",
    tool_profiles.ToolProfile(
        capability=lambda _args: "network.send",
        reads_only=lambda _args: False,
        danger=lambda _args: "submits a review on a remote pull or merge request",
    ),
)

tool_profiles.register(
    "pr_reply_thread",
    tool_profiles.ToolProfile(
        capability=lambda _args: "network.send",
        reads_only=lambda _args: False,
        danger=lambda _args: "posts a reply or changes resolution state on a remote pull or merge request thread",
    ),
)


@function(
    name="pr_list",
    defer=True,
    accept_edits_safe=True,
    search_hint="pull request merge request list open closed github gitlab pr mr",
    description=(
        "List PRs/MRs.\n"
        "Lists GitHub pull requests or GitLab merge requests with CI check summaries and review decisions."
    ),
    toolset=["core"],
    path_params={},
    url_params=[],
)
def pr_list(
    which: Literal["all", "mine", "review", "closed"] = "all",
    query: str = "",
    repo: str = "",
    limit: int = 20,
    cursor: str = "",
) -> str:
    """List GitHub pull requests or GitLab merge requests.

    Args:
        which: Filter ('all', 'mine', 'review', 'closed').
        query: Optional title search text.
        repo: Optional local path, 'owner/repo' slug, or GitHub/GitLab URL.
        limit: Max results to display (1-50).
        cursor: Pagination cursor from a previous `pr_list` call.
    """
    from .backend import pr_list_impl

    return pr_list_impl(which=which, query=query, repo=repo, limit=limit, cursor=cursor)


@function(
    name="pr_read",
    defer=True,
    accept_edits_safe=True,
    search_hint="pull request merge request read details comments review threads github gitlab pr mr",
    description=(
        "Read a PR/MR.\n"
        "Returns metadata, head SHA, checks, bounded body, comments, and threads (`thread_id`). "
        "Defaults to current branch's open PR/MR when `number` is omitted."
    ),
    toolset=["core"],
    path_params={},
    url_params=[],
)
def pr_read(
    number: int | None = None,
    repo: str = "",
    include_comments: bool = True,
    include_threads: bool = True,
    max_threads: int = 30,
) -> str:
    """Read metadata, comments, and review threads of a pull or merge request.

    Args:
        number: PR/MR number (defaults to current branch's open PR/MR).
        repo: Optional local path, 'owner/repo' slug, or GitHub/GitLab/PR URL.
        include_comments: Include conversation comments and review summaries.
        include_threads: Include inline review threads with thread IDs.
        max_threads: Max review threads to include (1-100).
    """
    from .backend import pr_read_impl

    return pr_read_impl(
        number=number,
        repo=repo,
        include_comments=include_comments,
        include_threads=include_threads,
        max_threads=max_threads,
    )


@function(
    name="pr_diff",
    defer=True,
    accept_edits_safe=True,
    search_hint="pull request merge request diff patch changed files github gitlab pr mr",
    description=(
        "Read PR/MR diff.\n"
        "Paginated changed files and unified diffs; filter by `path` on large diffs. "
        "Defaults to current branch's open PR/MR when `number` is omitted."
    ),
    toolset=["core"],
    path_params={},
    url_params=[],
)
def pr_diff(
    number: int | None = None,
    repo: str = "",
    path: str = "",
    page: int = 1,
    max_chars: int = 24000,
) -> str:
    """Inspect changed files and bounded diffs of a pull or merge request.

    Args:
        number: PR/MR number (defaults to current branch's open PR/MR).
        repo: Optional local path, 'owner/repo' slug, or GitHub/GitLab/PR URL.
        path: Optional file path or substring filter.
        page: 1-based file page number.
        max_chars: Output character budget (1000-60000).
    """
    from .backend import pr_diff_impl

    return pr_diff_impl(
        number=number,
        repo=repo,
        path=path,
        page=page,
        max_chars=max_chars,
    )


@function(
    name="pr_checks",
    defer=True,
    accept_edits_safe=True,
    search_hint="pull request merge request ci checks status pipeline jobs github gitlab pr mr",
    description=(
        "PR/MR CI checks.\n"
        "Lists GitHub check runs/statuses or GitLab pipeline jobs, failures first."
    ),
    toolset=["core"],
    path_params={},
    url_params=[],
)
def pr_checks(
    number: int | None = None,
    repo: str = "",
    failed_only: bool = False,
) -> str:
    """Inspect CI checks and pipeline status of a pull or merge request.

    Args:
        number: PR/MR number (defaults to current branch's open PR/MR).
        repo: Optional local path, 'owner/repo' slug, or GitHub/GitLab/PR URL.
        failed_only: Show only failing and pending checks.
    """
    from .backend import pr_checks_impl

    return pr_checks_impl(number=number, repo=repo, failed_only=failed_only)


_PR_REVIEW_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "number": {"type": "integer", "description": "PR/MR number."},
        "verdict": {
            "type": "string",
            "enum": ["approve", "request_changes", "comment", "unapprove"],
            "description": "Review action ('unapprove' is GitLab only).",
        },
        "body": {"type": "string", "description": "Review summary text."},
        "head": {"type": "string", "description": "Optional head SHA from pr_read/pr_diff."},
        "comments": {
            "type": "array",
            "description": "Optional inline diff comments.",
            "items": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Repo-relative file path."},
                    "line": {"type": "integer", "description": "1-based diff line."},
                    "body": {"type": "string", "description": "Comment text."},
                    "side": {"type": "string", "enum": ["new", "old"], "description": "'new' or 'old' line."},
                },
                "required": ["path", "line", "body"],
                "additionalProperties": False,
            },
        },
        "repo": {"type": "string", "description": "Optional local path, slug, or GitHub/GitLab URL."},
    },
    "required": ["number"],
}


@function(
    name="pr_review",
    defer=True,
    accept_edits_safe=False,
    unsafe_in=["plan"],
    requires_approval=True,
    sends_on_behalf=True,
    search_hint="pull request merge request submit review approve request changes inline comment github gitlab",
    description=(
        "Review a PR/MR.\n"
        "Supports approve, request_changes, comment, or GitLab unapprove with optional inline comments. "
        "Mutating external action; requires approval."
    ),
    parameters=_PR_REVIEW_PARAMETERS,
    toolset=["core"],
    path_params={},
    url_params=[],
)
def pr_review(
    number: int,
    verdict: Literal["approve", "request_changes", "comment", "unapprove"] = "comment",
    body: str = "",
    head: str = "",
    comments: list[dict[str, Any]] | None = None,
    repo: str = "",
) -> str:
    """Submit a review on a GitHub pull request or GitLab merge request."""
    from .backend import pr_review_impl

    return pr_review_impl(
        number=number,
        verdict=verdict,
        body=body,
        head=head,
        comments=comments,
        repo=repo,
    )


@function(
    name="pr_reply_thread",
    defer=True,
    accept_edits_safe=False,
    unsafe_in=["plan"],
    requires_approval=True,
    sends_on_behalf=True,
    search_hint="pull request merge request reply review thread resolve comment discussion github gitlab",
    description=(
        "Reply to PR thread.\n"
        "Posts a reply and/or resolves/reopens `thread_id` (from `pr_read`). Mutating; requires approval."
    ),
    toolset=["core"],
    path_params={},
    url_params=[],
)
def pr_reply_thread(
    number: int,
    thread_id: str,
    body: str = "",
    resolve: bool | None = None,
    repo: str = "",
) -> str:
    """Reply to and/or resolve a review thread on a pull or merge request.

    Args:
        number: PR/MR number.
        thread_id: Review thread or discussion ID from `pr_read`.
        body: Reply text (optional if `resolve` is set).
        resolve: Optional boolean to resolve (true) or reopen (false) the thread.
        repo: Optional local path, 'owner/repo' slug, or GitHub/GitLab/PR URL.
    """
    from .backend import pr_reply_thread_impl

    return pr_reply_thread_impl(
        number=number,
        thread_id=thread_id,
        body=body,
        resolve=resolve,
        repo=repo,
    )


__all__ = [
    "pr_checks",
    "pr_diff",
    "pr_list",
    "pr_read",
    "pr_reply_thread",
    "pr_review",
]
