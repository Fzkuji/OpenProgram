"""The pull requests of a folder's GitHub repository, read and changed with ``gh``.

* :func:`list_open` — the open pull requests, newest first, each with counts
  of its checks.
* :func:`read` — one pull request: its checks, the conversation, the review
  threads on its lines and how it can be merged.
* :func:`read_checks` — only what the automatic repair compares: state, head
  commit and checks.
* :func:`comment`, :func:`reply`, :func:`resolve` — write to the conversation,
  answer a review thread, resolve or reopen it.
* :func:`merge` — merge the commit the person has seen (``--match-head-commit``),
  at once or, with ``when_ready``, as soon as GitHub's requirements are met.

Every call asks GitHub and takes seconds. ``gh`` decides which repository the
folder belongs to. A review thread is addressed by an id that is valid on all
of GitHub, so an id is accepted only when this pull request has it.
"""
from __future__ import annotations

import json
import re
import subprocess
import threading
from typing import Any

from openprogram.state.worktree import folder_git
from openprogram.state.worktree.folder_git import FolderGitError

_READ_TIMEOUT = 30
_WRITE_TIMEOUT = 60
_MAX_LISTED = 50
_MAX_TEXT = 20_000
_MAX_DIFF_LINES = 12
_MERGE_METHODS = ("squash", "merge", "rebase")
_CAN_WRITE = {"ADMIN", "MAINTAIN", "WRITE"}
_PULL_URL = re.compile(r"^https?://([^/\s]+)/([^/\s]+)/([^/\s]+)/pull/\d+")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)

_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    mergeCommitAllowed squashMergeAllowed rebaseMergeAllowed autoMergeAllowed
    viewerDefaultMergeMethod viewerPermission
    pullRequest(number: $number) {
      reviewThreads(last: 100) {
        totalCount
        nodes {
          id isResolved isOutdated path line originalLine
          viewerCanReply viewerCanResolve viewerCanUnresolve
          comments(first: 100) { nodes { author { login } body createdAt url diffHunk } }
        }
      }
    }
  }
}
"""
_REPLY = """
mutation($thread: ID!, $body: String!) {
  addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $thread, body: $body}) { comment { url } }
}
"""
_RESOLVE = "mutation($thread: ID!) { %s(input: {threadId: $thread}) { thread { isResolved } } }"

# The ids of the review threads each pull request was last read with.
_threads_lock = threading.Lock()
_threads_read: dict[str, set[str]] = {}


def _gh(root: str, *args: str, stdin: str | None = None, timeout: float = _READ_TIMEOUT) -> str:
    gh = folder_git._which_gh()
    if not gh:
        raise FolderGitError("the GitHub CLI (gh) is not installed")
    try:
        proc = folder_git.run_with_deadline(
            [gh, *args], cwd=root, text=True, encoding="utf-8", errors="replace",
            timeout=timeout, env=folder_git._env(), input=stdin,
        )
    except subprocess.TimeoutExpired as exc:
        raise FolderGitError("GitHub did not answer in time") from exc
    except OSError as exc:
        raise FolderGitError(str(exc)) from exc
    if proc.returncode:
        raise FolderGitError((proc.stderr or proc.stdout or "").strip()[:2000] or f"gh {' '.join(args[:2])} failed")
    return proc.stdout


def _gh_json(root: str, *args: str, stdin: str | None = None, timeout: float = _READ_TIMEOUT) -> Any:
    out = _gh(root, *args, stdin=stdin, timeout=timeout)
    try:
        return json.loads(out)
    except ValueError as exc:
        raise FolderGitError("gh returned no valid JSON") from exc


def _graphql(root: str, host: str, query: str, variables: dict[str, Any], timeout: float = _READ_TIMEOUT) -> dict[str, Any]:
    # On stdin: a comment can be longer than a Windows command line.
    answer = _gh_json(root, "api", "graphql", "--hostname", host, "--input", "-",
                      stdin=json.dumps({"query": query, "variables": variables}), timeout=timeout)
    data = answer.get("data") if isinstance(answer, dict) else None
    return data if isinstance(data, dict) else {}


def _number(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise FolderGitError("a pull request number is required")
    return value


def _text(value: object) -> str:
    """What a person wrote, without the markers bots hide in HTML comments."""
    return _HTML_COMMENT.sub("", value if isinstance(value, str) else "").strip()[:_MAX_TEXT]


def _login(author: object) -> str:
    return str(author.get("login") or "") if isinstance(author, dict) else ""


def _written(text: object) -> str:
    body = text.strip() if isinstance(text, str) else ""
    if not body:
        raise FolderGitError("the comment is empty")
    return body


def repository_of(url: object) -> tuple[str, str, str]:
    """Host, owner and name of the repository a pull request's address names."""
    found = _PULL_URL.match(str(url or ""))
    if not found:
        raise FolderGitError("gh did not report the pull request's address")
    return found.group(1), found.group(2), found.group(3)


def list_open(path: object) -> list[dict[str, Any]]:
    """The repository's open pull requests, at most ``_MAX_LISTED``."""
    root = folder_git._require_repo(path)
    rows = _gh_json(root, "pr", "list", "--state", "open", "--limit", str(_MAX_LISTED), "--json",
                    "number,title,url,author,headRefName,baseRefName,isDraft,reviewDecision,updatedAt,statusCheckRollup")
    return [{
        "number": row.get("number"), "title": row.get("title") or "", "url": row.get("url"),
        "author": _login(row.get("author")), "branch": row.get("headRefName"), "base": row.get("baseRefName"),
        "is_draft": bool(row.get("isDraft")), "review_decision": row.get("reviewDecision") or None,
        "updated_at": row.get("updatedAt"), "checks": folder_git._checks_summary(row.get("statusCheckRollup")),
    } for row in rows if isinstance(row, dict)]


def read_checks(path: object, number: object) -> dict[str, Any]:
    """State, head commit and checks of one pull request."""
    root = folder_git._require_repo(path)
    data = _gh_json(root, "pr", "view", str(_number(number)), "--json",
                    "number,url,title,state,headRefName,headRefOid,baseRefName,isCrossRepository,statusCheckRollup")
    return {
        "number": data.get("number"), "url": data.get("url"), "title": data.get("title") or "",
        "state": str(data.get("state") or "").upper(), "branch": data.get("headRefName"),
        "head": data.get("headRefOid") or "", "base": data.get("baseRefName"),
        "fork": bool(data.get("isCrossRepository")), "root": root,
        "checks": folder_git.check_rows(data.get("statusCheckRollup")),
    }


def _thread(node: dict[str, Any]) -> dict[str, Any]:
    comments = [row for row in (node.get("comments") or {}).get("nodes") or () if isinstance(row, dict)]
    hunk = str(comments[0].get("diffHunk") or "") if comments else ""
    return {
        "id": node.get("id"), "path": node.get("path"), "line": node.get("line") or node.get("originalLine"),
        "resolved": bool(node.get("isResolved")), "outdated": bool(node.get("isOutdated")),
        "can_reply": bool(node.get("viewerCanReply")),
        "can_resolve": bool(node.get("viewerCanUnresolve" if node.get("isResolved") else "viewerCanResolve")),
        "diff": "\n".join(hunk.splitlines()[-_MAX_DIFF_LINES:])[:4000],
        "comments": [{"author": _login(row.get("author")), "body": _text(row.get("body")),
                      "at": row.get("createdAt"), "url": row.get("url")} for row in comments],
    }


def _conversation(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Comments and reviews in the order they were written. A review without
    a text of its own is kept when it approves or asks for changes."""
    rows = [{"author": _login(row.get("author")), "body": _text(row.get("body")), "at": row.get("createdAt"),
             "url": row.get("url"), "review": None}
            for row in data.get("comments") or () if isinstance(row, dict) and not row.get("isMinimized")]
    for row in data.get("reviews") or ():
        if not isinstance(row, dict):
            continue
        state, body = str(row.get("state") or "").upper(), _text(row.get("body"))
        if body or state in {"APPROVED", "CHANGES_REQUESTED"}:
            rows.append({"author": _login(row.get("author")), "body": body, "at": row.get("submittedAt"),
                         "url": None, "review": state})
    return sorted(rows, key=lambda row: str(row["at"] or ""))


def read(path: object, number: object) -> dict[str, Any]:
    """One pull request with everything its page shows."""
    root, num = folder_git._require_repo(path), _number(number)
    data = _gh_json(
        root, "pr", "view", str(num), "--json",
        "number,url,title,body,state,isDraft,author,headRefName,headRefOid,baseRefName,isCrossRepository,"
        "mergeable,mergeStateStatus,reviewDecision,additions,deletions,changedFiles,autoMergeRequest,"
        "comments,reviews,statusCheckRollup",
    )
    host, owner, name = repository_of(data.get("url"))
    repository = _graphql(root, host, _THREADS_QUERY, {"owner": owner, "name": name, "number": num}).get("repository") or {}
    found = (repository.get("pullRequest") or {}).get("reviewThreads") or {}
    threads = [_thread(node) for node in found.get("nodes") or () if isinstance(node, dict)]
    with _threads_lock:
        _threads_read[str(data["url"])] = {str(row["id"]) for row in threads}
    allowed = [method for method, field in (
        ("squash", "squashMergeAllowed"), ("merge", "mergeCommitAllowed"), ("rebase", "rebaseMergeAllowed"),
    ) if repository.get(field)]
    default = str(repository.get("viewerDefaultMergeMethod") or "").lower()
    return {
        "number": num, "url": data.get("url"), "title": data.get("title") or "", "body": _text(data.get("body")),
        "state": str(data.get("state") or "").upper(), "is_draft": bool(data.get("isDraft")),
        "author": _login(data.get("author")), "branch": data.get("headRefName"), "base": data.get("baseRefName"),
        "head": data.get("headRefOid") or "", "fork": bool(data.get("isCrossRepository")),
        "mergeable": data.get("mergeable"), "merge_state": data.get("mergeStateStatus"),
        "review_decision": data.get("reviewDecision") or None,
        "additions": data.get("additions"), "deletions": data.get("deletions"), "files": data.get("changedFiles"),
        "checks": folder_git.check_rows(data.get("statusCheckRollup")),
        "comments": _conversation(data), "threads": threads,
        "threads_left_out": max(0, int(found.get("totalCount") or 0) - len(threads)),
        "can_merge": str(repository.get("viewerPermission") or "").upper() in _CAN_WRITE,
        "merge_methods": allowed, "merge_method": default if default in allowed else (allowed or [None])[0],
        "auto_merge_allowed": bool(repository.get("autoMergeAllowed")),
        "auto_merge": bool(data.get("autoMergeRequest")),
    }


def comment(path: object, number: object, body: object) -> dict[str, Any]:
    """Write to the pull request's conversation."""
    root, num, text = folder_git._require_repo(path), _number(number), _written(body)
    out = _gh(root, "pr", "comment", str(num), "--body-file", "-", stdin=text, timeout=_WRITE_TIMEOUT)
    return {"url": out.strip() or None}


def _own_thread(root: str, number: int, thread: object) -> tuple[str, str]:
    """The host and id of a review thread of this pull request."""
    if not isinstance(thread, str) or not thread:
        raise FolderGitError("a review thread is required")
    data = _gh_json(root, "pr", "view", str(number), "--json", "url")
    url = str(data.get("url") or "")
    with _threads_lock:
        known = thread in _threads_read.get(url, ())
    if not known and all(row["id"] != thread for row in read(root, number)["threads"]):
        raise FolderGitError("this pull request has no such review thread")
    return repository_of(url)[0], thread


def reply(path: object, number: object, thread: object, body: object) -> dict[str, Any]:
    """Answer a review thread."""
    root, num, text = folder_git._require_repo(path), _number(number), _written(body)
    host, thread_id = _own_thread(root, num, thread)
    data = _graphql(root, host, _REPLY, {"thread": thread_id, "body": text}, timeout=_WRITE_TIMEOUT)
    written = (data.get("addPullRequestReviewThreadReply") or {}).get("comment") or {}
    return {"url": written.get("url")}


def resolve(path: object, number: object, thread: object, *, resolved: bool) -> dict[str, Any]:
    """Resolve a review thread, or reopen it."""
    root, num = folder_git._require_repo(path), _number(number)
    host, thread_id = _own_thread(root, num, thread)
    name = "resolveReviewThread" if resolved else "unresolveReviewThread"
    data = _graphql(root, host, _RESOLVE % name, {"thread": thread_id}, timeout=_WRITE_TIMEOUT)
    return {"resolved": bool(((data.get(name) or {}).get("thread") or {}).get("isResolved"))}


def merge(
    path: object, number: object, *, method: object, head: object, when_ready: bool = False, cancel: bool = False,
) -> dict[str, Any]:
    """Merge the pull request if its head is still ``head``.

    ``when_ready`` leaves the merge to GitHub as soon as the requirements of
    the base branch are met; ``cancel`` takes that back. The branch stays, or
    goes as the repository's own setting says.
    """
    root, num = folder_git._require_repo(path), _number(number)
    if cancel:
        _gh(root, "pr", "merge", str(num), "--disable-auto", timeout=_WRITE_TIMEOUT)
    else:
        if method not in _MERGE_METHODS:
            raise FolderGitError("choose how to merge: squash, merge or rebase")
        if not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40,64}", head):
            raise FolderGitError("the commit to merge is required")
        _gh(root, "pr", "merge", str(num), f"--{method}", "--match-head-commit", head,
            *(["--auto"] if when_ready else []), timeout=_WRITE_TIMEOUT)
    now = read_checks(root, num)
    folder_git._invalidate_pr_cache(root, str(now["branch"]))
    return {"state": now["state"]}


__all__ = ["comment", "list_open", "merge", "read", "read_checks", "reply", "repository_of", "resolve"]
