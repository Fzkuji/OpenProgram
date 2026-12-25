"""The pull requests of a folder's GitHub repository, read and changed with ``gh``.

A folder whose ``origin`` is on a GitLab server is answered by the functions of
the same names in :mod:`.merge_requests`, in the same form; the arguments are
checked here for both. Bitbucket and Azure DevOps are refused with the address
of the branch's page (:func:`.git_hosts.unsupported`).

* :func:`list_open` — a page of the open pull requests, last changed first,
  each with counts of its checks: all of them, the signed-in person's own, or
  those that wait for their review; or of the closed and merged ones.
* :func:`read` — one pull request: its checks, the conversation, the review
  threads on its lines and how it can be merged.
* :func:`changes` — a page of its changed files with their diffs.
* :func:`read_checks` — only what the automatic repair compares: state, head
  commit and checks.
* :func:`prepare` — what a new pull request of the folder's branch would
  start with: base branches, title, text and the commits it takes in.
* :func:`comment`, :func:`reply`, :func:`resolve`, :func:`review` — write to
  the conversation, answer a review thread, resolve or reopen it, approve the
  commit the person has seen, ask for changes or comment on its lines.
* :func:`edit`, :func:`set_draft`, :func:`set_open` — change title and text;
  mark ready or turn back into a draft; close or reopen.
* :func:`update_branch` — take the base branch's new commits in.
* :func:`merge` — merge the commit the person has seen (``--match-head-commit``),
  at once, with ``when_ready`` as soon as GitHub's requirements are met, or
  through the merge queue of the base branch.

Every call asks GitHub and takes seconds. ``gh`` decides which repository the
folder belongs to. A review thread is addressed by an id that is valid on all
of GitHub, so an id is accepted only when this pull request has it. A refusal
carries a code of :mod:`.github_problems`.
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, NamedTuple

from openprogram.state.worktree import folder_git, git_hosts
from openprogram.state.worktree.folder_git import FolderGitError

_READ_TIMEOUT = 30
_WRITE_TIMEOUT = 60
_PAGE = 50
#: Review threads in one request, and the most that are read of a pull request.
_THREAD_PAGE = 100
_MAX_THREADS = 1000
_MAX_BASES = 200
_MAX_COMMITS = 100
_REPOSITORY_TTL_S = 60.0
_MAX_TEXT = 65_536  # as long as GitHub lets a text be
_MAX_DIFF_LINES = 12
#: Changed files in one request, and the longest diff that is shown of one.
_FILES_PAGE = 50
_MAX_PATCH = 400_000
_MAX_LINE_COMMENTS = 100
#: Checks come a hundred at a time, which is all GitHub gives in one answer.
_MAX_CHECK_PAGES = 20
_MERGE_METHODS = ("squash", "merge", "rebase")
_CAN_WRITE = {"ADMIN", "MAINTAIN", "WRITE"}
_PULL_URL = re.compile(r"^https?://([^/\s]+)/([^/\s]+)/([^/\s]+)/pull/\d+")
_HTML_COMMENT = re.compile(r"<!--.*?-->", re.S)

#: Which pull requests the list shows, as a search term of GitHub.
_WHICH = {"all": "is:open", "mine": "is:open author:@me", "review": "is:open review-requested:@me", "closed": "is:closed"}
_VERDICTS = {"approve": "APPROVE", "request_changes": "REQUEST_CHANGES", "comment": "COMMENT"}
_FILE_STATUS = {"added": "add", "removed": "delete", "renamed": "rename"}
_TEMPLATES = ("pull_request_template.md", "PULL_REQUEST_TEMPLATE.md")

_ROW = """
fragment row on PullRequest {
  number title url state isDraft reviewDecision updatedAt headRefName baseRefName author { login }
  isCrossRepository headRepositoryOwner { login }
  commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) { pageInfo { hasNextPage endCursor } nodes {
    __typename
    ... on CheckRun { name status conclusion detailsUrl }
    ... on StatusContext { context state targetUrl }
  } } } } } }
}
"""
_MORE_CHECKS = """
query MoreChecks($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { %s } }
"""
_CHECKS_OF_ONE = """
p%(number)d: pullRequest(number: %(number)d) {
  commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100, after: %(after)s) {
    pageInfo { hasNextPage endCursor } nodes {
      __typename
      ... on CheckRun { name status conclusion detailsUrl isRequired(pullRequestNumber: %(number)d) }
      ... on StatusContext { context state targetUrl isRequired(pullRequestNumber: %(number)d) }
  } } } } } }
}
"""
# Read from the repository itself: a search finds a new pull request only
# after GitHub has indexed it.
_LIST_QUERY = """
query($owner: String!, $name: String!, $first: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    found: pullRequests(states: OPEN, first: $first, after: $after, orderBy: {field: UPDATED_AT, direction: DESC}) {
      total: totalCount pageInfo { hasNextPage endCursor } nodes { ...row }
    }
  }
}
""" + _ROW
_SEARCH_QUERY = """
query($q: String!, $first: Int!, $after: String) {
  found: search(query: $q, type: ISSUE, first: $first, after: $after) {
    total: issueCount pageInfo { hasNextPage endCursor } nodes { ...row }
  }
}
""" + _ROW
_PULL_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $first: Int!, $before: String) {
  repository(owner: $owner, name: $name) {
    mergeCommitAllowed squashMergeAllowed rebaseMergeAllowed autoMergeAllowed
    viewerDefaultMergeMethod viewerPermission isArchived
    pullRequest(number: $number) {
      viewerDidAuthor viewerCanUpdate viewerCanUpdateBranch viewerCanClose viewerCanReopen
      isMergeQueueEnabled isInMergeQueue mergeQueueEntry { position state }
      commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) { pageInfo { hasNextPage endCursor } nodes {
        ... on CheckRun { name isRequired(pullRequestNumber: $number) }
        ... on StatusContext { context isRequired(pullRequestNumber: $number) }
      } } } } } }
      reviewThreads(last: $first, before: $before) {
        totalCount pageInfo { hasPreviousPage startCursor }
        nodes {
          id isResolved isOutdated path line originalLine
          viewerCanReply viewerCanResolve viewerCanUnresolve
          comments(first: 100) { totalCount nodes { author { login } body createdAt url diffHunk } }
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
_REVIEW = """
mutation($pull: ID!, $commit: GitObjectID!, $event: PullRequestReviewEvent!, $body: String,
         $threads: [DraftPullRequestReviewThread]) {
  addPullRequestReview(input: {pullRequestId: $pull, commitOID: $commit, event: $event, body: $body, threads: $threads}) {
    pullRequestReview { state }
  }
}
"""
_EDIT = "mutation($input: UpdatePullRequestInput!) { updatePullRequest(input: $input) { pullRequest { number } } }"
_UPDATE_BRANCH = """
mutation($pull: ID!, $commit: GitObjectID!) {
  updatePullRequestBranch(input: {pullRequestId: $pull, expectedHeadOid: $commit}) { pullRequest { number } }
}
"""
_LEAVE_QUEUE = "mutation($pull: ID!) { dequeuePullRequest(input: {id: $pull}) { mergeQueueEntry { id } } }"
_RESOLVE = "mutation($thread: ID!) { %s(input: {threadId: $thread}) { thread { isResolved } } }"

# The ids of the review threads each pull request was last read with.
_threads_lock = threading.Lock()
_threads_read: dict[str, set[str]] = {}
# The repository ``gh`` chose for a checkout, with the time it is asked again.
_repositories: dict[str, tuple[float, tuple[str, str, str]]] = {}


def _gh(root: str, *args: str, stdin: str | None = None, timeout: float = _READ_TIMEOUT) -> str:
    gh = folder_git._which_gh()
    if not gh:
        raise git_hosts.explained(git_hosts.of_folder(root), folder_git.gh_missing())
    try:
        proc = folder_git._run([gh, *args], timeout, cwd=root, data=stdin)
    except subprocess.TimeoutExpired as exc:
        raise FolderGitError("GitHub did not answer in time", code="gh_offline") from exc
    except OSError as exc:
        raise FolderGitError(str(exc)) from exc
    if proc.returncode:
        raise git_hosts.explained(git_hosts.of_folder(root), folder_git.gh_refusal(proc, f"gh {' '.join(args[:2])}"))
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


def _gitlab(root: str) -> git_hosts.GitHost | None:
    """The GitLab server the checkout's ``origin`` is on, or None: then ``gh`` is asked."""
    place = git_hosts.of_folder(root)
    if not git_hosts.is_supported(place):
        raise git_hosts.unsupported(place, folder_git.checked_out(root))
    return place if place.kind == git_hosts.GITLAB else None


def _merge_requests() -> Any:
    # Imported where a folder is on GitLab; it uses this module's checks of arguments.
    from openprogram.state.worktree import merge_requests

    return merge_requests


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


def _head(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40,64}", value):
        raise FolderGitError("the commit the person has seen is required")
    return value


def _repository(root: str) -> tuple[str, str, str]:
    """Host, owner and name of the repository ``gh`` uses for the checkout:
    the one its ``origin`` was forked from, or the one chosen with
    ``gh repo set-default``."""
    place_key = folder_git._place_key(root)
    with _threads_lock:
        kept = _repositories.get(place_key)
    if kept and time.monotonic() < kept[0]:
        return kept[1]
    url = str(_gh_json(root, "repo", "view", "--json", "url").get("url") or "")
    found = re.match(r"^https?://([^/\s]+)/([^/\s]+)/([^/\s]+?)/?$", url)
    if not found:
        raise FolderGitError("gh did not report the repository's address")
    place = (found.group(1), found.group(2), found.group(3))
    with _threads_lock:
        _repositories[place_key] = (time.monotonic() + _REPOSITORY_TTL_S, place)
    return place


def _rollup(node: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    """The checks of the newest commit in an answer of the GraphQL queries, and where the next of them start."""
    commits = (node.get("commits") or {}).get("nodes") or [{}]
    rollup = ((commits[0] or {}).get("commit") or {}).get("statusCheckRollup") or {}
    contexts = rollup.get("contexts") or {}
    info = contexts.get("pageInfo") or {}
    return ([row for row in contexts.get("nodes") or () if isinstance(row, dict)],
            info.get("endCursor") if info.get("hasNextPage") else None)


def _checks(root: str, place: tuple[str, str, str], pulls: dict[int, dict[str, Any]]) -> dict[int, list[dict[str, Any]]]:
    """All checks of these pull requests by number. One request asks for the next hundred of each that has more."""
    host, owner, name = place
    found: dict[int, list[dict[str, Any]]] = {number: [] for number in pulls}
    for _page in range(_MAX_CHECK_PAGES):
        more = {}
        for number, node in pulls.items():
            rows, after = _rollup(node)
            found[number] += rows
            if after:
                more[number] = after
        if not more:
            break
        query = _MORE_CHECKS % "".join(
            _CHECKS_OF_ONE % {"number": number, "after": json.dumps(after)} for number, after in more.items())
        answer = _graphql(root, host, query, {"owner": owner, "name": name}).get("repository") or {}
        pulls = {number: answer.get(f"p{number}") or {} for number in more}
    return found


def list_open(path: object, *, which: object = "all", words: object = "", after: object = None) -> dict[str, Any]:
    """A page of the repository's open pull requests, last changed first.

    ``which`` is ``all``, ``mine``, ``review`` (the person's review is
    requested) or ``closed`` (also the merged ones), ``words`` have to be in the title. ``after`` is the ``after``
    of the page before; it is None on the last one.
    """
    root = folder_git._require_repo(path)
    if which not in _WHICH:
        raise FolderGitError("choose which pull requests: all, mine, review or closed")
    if gitlab := _gitlab(root):
        return _merge_requests().list_open(gitlab, root, which=which, words=words, after=after)
    host, owner, name = _repository(root)
    # Quoted, so that they are words and never a term that names another repository.
    title = " ".join(re.sub(r"[\"\\]", " ", words).split())[:200] if isinstance(words, str) else ""
    page = {"first": _PAGE, "after": after if isinstance(after, str) and after else None}
    if which == "all" and not title:
        answer = _graphql(root, host, _LIST_QUERY, {"owner": owner, "name": name, **page})
        found = (answer.get("repository") or {}).get("found") or {}
    else:
        terms = [f"repo:{owner}/{name}", "is:pr", _WHICH[str(which)],
                 f'in:title "{title}"' if title else "", "sort:updated-desc"]
        found = _graphql(root, host, _SEARCH_QUERY, {"q": " ".join(filter(None, terms)), **page}).get("found") or {}
    info = found.get("pageInfo") or {}
    rows = [row for row in found.get("nodes") or () if isinstance(row, dict) and row.get("number")]
    checks = _checks(root, (host, owner, name), {row["number"]: row for row in rows})
    origin = (folder_git._push_owner(root) or "").casefold()
    return {
        "repository": f"{owner}/{name}", "total": int(found.get("total") or 0),
        "after": info.get("endCursor") if info.get("hasNextPage") else None,
        "pulls": [{
            "number": row.get("number"), "title": row.get("title") or "", "url": row.get("url"),
            "author": _login(row.get("author")), "branch": row.get("headRefName"), "base": row.get("baseRefName"),
            # A branch of another fork is not the folder's, whatever its name.
            "in_origin": _login(row.get("headRepositoryOwner")).casefold() == origin if origin else not row.get("isCrossRepository"),
            "state": str(row.get("state") or "OPEN").upper(),
            "is_draft": bool(row.get("isDraft")), "review_decision": row.get("reviewDecision") or None,
            "updated_at": row.get("updatedAt"), "checks": folder_git._checks_summary(checks[row["number"]]),
        } for row in rows],
    }


def read_checks(path: object, number: object) -> dict[str, Any]:
    """State, head commit and checks of one pull request."""
    root = folder_git._require_repo(path)
    if gitlab := _gitlab(root):
        return _merge_requests().read_checks(gitlab, root, _number(number))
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
        "comments_left_out": max(0, int((node.get("comments") or {}).get("totalCount") or 0) - len(comments)),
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


def _threads(
    root: str, place: tuple[str, str, str], number: int, wanted: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], int]:
    """The repository's answer for the pull request, the newest review
    threads, at least ``wanted`` when it has so many, and how many it has."""
    host, owner, name = place
    nodes: list[dict[str, Any]] = []
    first: dict[str, Any] = {}
    before: str | None = None
    while True:
        answer = _graphql(root, host, _PULL_QUERY, {
            "owner": owner, "name": name, "number": number, "first": _THREAD_PAGE, "before": before,
        }).get("repository") or {}
        found = (answer.get("pullRequest") or {}).get("reviewThreads") or {}
        first = first or answer
        nodes = [node for node in found.get("nodes") or () if isinstance(node, dict)] + nodes
        info = found.get("pageInfo") or {}
        before = info.get("startCursor") if info.get("hasPreviousPage") else None
        if not before or len(nodes) >= min(wanted, _MAX_THREADS):
            return first, [_thread(node) for node in nodes], int(found.get("totalCount") or 0)


def read(path: object, number: object, *, threads: object = _THREAD_PAGE) -> dict[str, Any]:
    """One pull request with everything its page shows; ``threads`` is how
    many of its review threads, the newest ones."""
    root, num = folder_git._require_repo(path), _number(number)
    if gitlab := _gitlab(root):
        return _merge_requests().read(gitlab, root, num, threads=threads)
    wanted = threads if isinstance(threads, int) and not isinstance(threads, bool) and threads > 0 else _THREAD_PAGE
    data = _gh_json(
        root, "pr", "view", str(num), "--json",
        "number,url,title,body,state,isDraft,author,headRefName,headRefOid,baseRefName,isCrossRepository,"
        "mergeable,mergeStateStatus,reviewDecision,additions,deletions,changedFiles,autoMergeRequest,"
        "comments,reviews,statusCheckRollup",
    )
    place = repository_of(data.get("url"))
    repository, found, total = _threads(root, place, num, wanted)
    pull = repository.get("pullRequest") or {}
    with _threads_lock:
        _threads_read[str(data["url"])] = {str(row["id"]) for row in found}
    allowed = [method for method, field in (
        ("squash", "squashMergeAllowed"), ("merge", "mergeCommitAllowed"), ("rebase", "rebaseMergeAllowed"),
    ) if repository.get(field)]
    default = str(repository.get("viewerDefaultMergeMethod") or "").lower()
    entry = pull.get("mergeQueueEntry") or {}
    required = {str(row.get("name") or row.get("context")) for row in _checks(root, place, {num: pull})[num]
                if row.get("isRequired")}
    checks = [{**row, "required": row["name"] in required}
              for row in folder_git.check_rows(data.get("statusCheckRollup"))]
    return {
        "number": num, "url": data.get("url"), "title": data.get("title") or "", "body": _text(data.get("body")),
        "state": str(data.get("state") or "").upper(), "is_draft": bool(data.get("isDraft")),
        "author": _login(data.get("author")), "branch": data.get("headRefName"), "base": data.get("baseRefName"),
        "head": data.get("headRefOid") or "", "fork": bool(data.get("isCrossRepository")),
        "mergeable": data.get("mergeable"), "merge_state": data.get("mergeStateStatus"),
        "review_decision": data.get("reviewDecision") or None,
        "additions": data.get("additions"), "deletions": data.get("deletions"), "files": data.get("changedFiles"),
        "checks": checks, "comments": _conversation(data), "threads": found,
        "threads_left_out": max(0, total - len(found)), "threads_limit": _MAX_THREADS,
        "own": bool(pull.get("viewerDidAuthor")), "can_edit": bool(pull.get("viewerCanUpdate")),
        "can_close": bool(pull.get("viewerCanClose")), "can_reopen": bool(pull.get("viewerCanReopen")),
        # As it is on GitHub, for editing it: with the markers bots hide in it.
        "body_source": (data.get("body") or "") if pull.get("viewerCanUpdate") else None,
        "can_update_branch": bool(pull.get("viewerCanUpdateBranch")), "archived": bool(repository.get("isArchived")),
        "can_merge": str(repository.get("viewerPermission") or "").upper() in _CAN_WRITE,
        "merge_methods": allowed, "merge_method": default if default in allowed else (allowed or [None])[0],
        "auto_merge_allowed": bool(repository.get("autoMergeAllowed")),
        "auto_merge": bool(data.get("autoMergeRequest")),
        "merge_queue": bool(pull.get("isMergeQueueEnabled")),
        "queue": {"position": entry.get("position"), "state": str(entry.get("state") or "")}
        if pull.get("isInMergeQueue") else None,
    }


def changes(path: object, number: object, *, page: object = 1) -> dict[str, Any]:
    """A page of the files the pull request changes, each with its diff against
    the base branch. ``head`` is the commit they were read at. A ``diff`` of
    None is a file GitHub gives none for: a binary or a very large one, or one
    that was only renamed."""
    root, num = folder_git._require_repo(path), _number(number)
    if gitlab := _gitlab(root):
        return _merge_requests().changes(gitlab, root, num, page=page)
    at = page if isinstance(page, int) and not isinstance(page, bool) and page > 0 else 1
    data = _gh_json(root, "pr", "view", str(num), "--json", "url,headRefOid,changedFiles")
    host, owner, name = repository_of(data.get("url"))
    rows = _gh_json(root, "api", "--hostname", host,
                    f"repos/{owner}/{name}/pulls/{num}/files?per_page={_FILES_PAGE}&page={at}")
    found = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    total = int(data.get("changedFiles") or 0)
    return {
        "head": data.get("headRefOid") or "", "total": total,
        "next": at + 1 if len(found) == _FILES_PAGE and at * _FILES_PAGE < total else None,
        "files": [{
            "path": str(row.get("filename") or ""), "old_path": row.get("previous_filename") or None,
            "op": _FILE_STATUS.get(str(row.get("status")), "modify"),
            "added": int(row.get("additions") or 0), "removed": int(row.get("deletions") or 0),
            "diff": patch if isinstance(patch := row.get("patch"), str) and len(patch) <= _MAX_PATCH else None,
        } for row in found],
    }


def _template(root: str, *, gitlab: bool = False) -> str:
    """The repository's template of a pull request or, for GitLab, of a merge request; or nothing."""
    names = ([f".gitlab/merge_request_templates/{name}.md" for name in ("Default", "default")] if gitlab
             else [f"{folder}/{name}" for folder in (".github", ".", "docs") for name in _TEMPLATES])
    if folder_git.machine_name():
        files = " ".join(shlex.quote(name) for name in names)
        script = f'for f in {files}; do [ -f "$f" ] && exec cat -- "$f"; done; :'
        try:
            return folder_git._run(["sh", "-c", script], _READ_TIMEOUT, cwd=root).stdout.strip()[:_MAX_TEXT]
        except subprocess.TimeoutExpired:
            return ""
    for name in names:
        try:
            return Path(root, name).read_text(encoding="utf-8", errors="replace").strip()[:_MAX_TEXT]
        except OSError:
            continue
    return ""


def _bases(root: str, default: str | None, branch: str | None) -> list[str]:
    """The branches of ``origin`` a pull request can go to, the default one first."""
    code, out, _err = folder_git._read(
        root, "for-each-ref", "--sort=-committerdate", f"--count={_MAX_BASES}",
        "--format=%(refname:lstrip=3)", "refs/remotes/origin")
    names = [name for name in out.splitlines() if name not in {"HEAD", "", branch}] if code == 0 else []
    return ([default] if default and default != branch else []) + [name for name in names if name != default]


class Offered(NamedTuple):
    """What the commits of a branch give a new pull request."""

    title: str
    text: str
    commits: int


def offered(root: str, base: str | None, branch: object) -> Offered:
    """One commit gives the title and text; of several, the branch's name is the
    title and their subjects are the text. Counted is what ``base`` has not."""
    commits: list[tuple[str, str]] = []
    if base:
        code, out, _err = folder_git._read(
            root, "log", "--reverse", f"--max-count={_MAX_COMMITS}", "--no-merges", "-z", "--format=%s%x1f%b",
            f"origin/{base}..HEAD", "--")
        if code:
            code, out, _err = folder_git._read(
                root, "log", "--reverse", f"--max-count={_MAX_COMMITS}", "--no-merges", "-z", "--format=%s%x1f%b",
                f"{base}..HEAD", "--")
        if not code:
            pairs = (row.partition("\x1f") for row in out.split("\0") if row.strip())
            commits = [(subject.strip(), body.strip()) for subject, _sep, body in pairs]
    if len(commits) == 1:
        return Offered(*commits[0], 1)
    title = re.sub(r"[-_]+", " ", str(branch or "").rsplit("/", 1)[-1]).strip().capitalize() if commits else ""
    return Offered(title, "\n".join(f"- {subject}" for subject, _body in commits), len(commits))


def prepare(path: object, *, base: object = None) -> dict[str, Any]:
    """What a new pull request of the folder's branch would start with.

    The commits give title and text (:func:`offered`); the repository's
    template, when it has one, is the text instead. ``commits`` counts what
    ``base`` has not. ``existing`` is the open pull request the branch already
    has, and ``problem`` why GitHub or GitLab could not be asked for it.
    """
    root = folder_git._require_repo(path)
    gitlab = _gitlab(root)
    status = folder_git.folder_status(root)
    if status.get("error"):
        raise FolderGitError(status["error"])
    branch, default = status.get("branch"), status.get("default_branch")
    bases = _bases(root, default, branch) if status.get("has_remote") else []
    chosen = base if isinstance(base, str) and base in bases else (bases or [None])[0]
    title, text, commits = offered(root, chosen, branch)
    existing, problem = None, None
    if branch and status.get("has_remote"):
        try:
            found = folder_git._open_pr(root, branch)
            if found and str(found.get("state") or "").upper() == "OPEN":
                existing = {"number": found.get("number"), "url": found.get("url")}
        except FolderGitError as exc:
            problem = exc.as_dict()
    changes = status.get("changes") or {}
    return {
        "branch": branch, "has_remote": bool(status.get("has_remote")), "base": chosen, "bases": bases,
        "title": title, "body": _template(root, gitlab=gitlab is not None) or text, "commits": commits,
        "commits_more": commits >= _MAX_COMMITS, "host": status.get("host"),
        "uncommitted": int(changes.get("files") or 0) + int(changes.get("outside") or 0),
        "existing": existing, "problem": problem,
    }


def create(
    path: object, *, title: object, body: object = "", base: object = None, draft: bool = False,
) -> dict[str, Any]:
    """Push the folder's branch and open its pull request with this title and text."""
    root = folder_git._require_repo(path)
    if _gitlab(root):
        return folder_git.create_pull_request(root, base=base, title=title if title is not None else "", body=body, draft=draft)
    _host, owner, _name = _repository(root)
    return folder_git.create_pull_request(
        root, base=base, title=title if title is not None else "", body=body, draft=draft, repository_owner=owner)


def comment(path: object, number: object, body: object) -> dict[str, Any]:
    """Write to the pull request's conversation."""
    root, num, text = folder_git._require_repo(path), _number(number), _written(body)
    if gitlab := _gitlab(root):
        return _merge_requests().comment(gitlab, root, num, text)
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
    if not known and all(row["id"] != thread for row in read(root, number, threads=_MAX_THREADS)["threads"]):
        raise FolderGitError("this pull request has no such review thread")
    return repository_of(url)[0], thread


def _identity(root: str, number: int) -> tuple[str, str]:
    """The host and the GraphQL id of the pull request."""
    data = _gh_json(root, "pr", "view", str(number), "--json", "id,url")
    return repository_of(data.get("url"))[0], str(data.get("id") or "")


def _line_comments(lines: object) -> list[dict[str, Any]]:
    """The comments of a review on lines of the diff, as GitHub takes them. ``side``
    is ``old`` for a removed line, whose number is the one before the change."""
    rows = lines if isinstance(lines, list) else []
    if len(rows) > _MAX_LINE_COMMENTS:
        raise FolderGitError(f"a review can have {_MAX_LINE_COMMENTS} comments on lines")
    found = []
    for row in rows:
        file, line = (row.get("path"), row.get("line")) if isinstance(row, dict) else (None, None)
        if not isinstance(file, str) or not file or not isinstance(line, int) or isinstance(line, bool) or line <= 0:
            raise FolderGitError("a comment on a line needs the file and the line")
        found.append({"path": file, "line": line, "side": "LEFT" if row.get("side") == "old" else "RIGHT",
                      "body": _written(row.get("body"))})
    return found


def review(
    path: object, number: object, *, verdict: object, head: object, body: object = "", lines: object = None,
) -> dict[str, Any]:
    """Approve the commit ``head``, ask for changes to it, or only comment, with
    ``lines``, comments on lines of its diff. GitHub wants a text for a request
    of changes, and for a comment without ``lines``. On GitLab ``unapprove``
    takes the own approval back; GitHub has no such step."""
    if verdict == "unapprove" and (gitlab := _gitlab(root := folder_git._require_repo(path))):
        return _merge_requests().unapprove(gitlab, root, _number(number))
    if verdict not in _VERDICTS:
        raise FolderGitError("choose a verdict: approve, request_changes or comment")
    text = body.strip() if isinstance(body, str) else ""
    threads = _line_comments(lines)
    if not text and (verdict == "request_changes" or (verdict == "comment" and not threads)):
        raise FolderGitError("the review needs a text")
    root, num, commit = folder_git._require_repo(path), _number(number), _head(head)
    if gitlab := _gitlab(root):
        return _merge_requests().review(gitlab, root, num, verdict=str(verdict), head=commit, body=text, threads=threads)
    host, pull = _identity(root, num)
    data = _graphql(root, host, _REVIEW, {
        "pull": pull, "commit": commit, "event": _VERDICTS[str(verdict)], "body": text or None, "threads": threads,
    }, timeout=_WRITE_TIMEOUT)
    written = (data.get("addPullRequestReview") or {}).get("pullRequestReview") or {}
    return {"review": str(written.get("state") or "")}


def edit(path: object, number: object, *, title: object, body: object, before: object) -> dict[str, Any]:
    """Change title and text. ``before`` is the title and the text the person
    started from: when somebody else has changed them since, nothing is written."""
    root, num = folder_git._require_repo(path), _number(number)
    if not isinstance(title, str) or not title.strip():
        raise FolderGitError("the pull request needs a title")
    if not isinstance(body, str) or not isinstance(before, dict):
        raise FolderGitError("the text and what it was before are required")
    if gitlab := _gitlab(root):
        return _merge_requests().edit(gitlab, root, num, title=title, body=body, before=before)
    now = _gh_json(root, "pr", "view", str(num), "--json", "id,url,title,body,headRefName")
    if (now.get("title") or "", now.get("body") or "") != (before.get("title"), before.get("body")):
        raise FolderGitError("the title or the text was changed on GitHub meanwhile", code="text_moved")
    changed = {name: value for name, value, old in (
        ("title", " ".join(title.split()), now.get("title") or ""), ("body", body, now.get("body") or ""),
    ) if value != old}
    if changed:
        _graphql(root, repository_of(now.get("url"))[0], _EDIT,
                 {"input": {"pullRequestId": str(now.get("id") or ""), **changed}}, timeout=_WRITE_TIMEOUT)
        folder_git._invalidate_pr_cache(root, str(now.get("headRefName")))
    return {"changed": sorted(changed)}


def set_open(path: object, number: object, *, to_open: object) -> dict[str, Any]:
    """Close the pull request without merging it, or reopen it. Its branch stays."""
    if not isinstance(to_open, bool):
        raise FolderGitError("say whether to close or to reopen it")
    root, num = folder_git._require_repo(path), _number(number)
    if gitlab := _gitlab(root):
        return _merge_requests().set_open(gitlab, root, num, to_open=to_open)
    _gh(root, "pr", "reopen" if to_open else "close", str(num), timeout=_WRITE_TIMEOUT)
    now = read_checks(root, num)
    folder_git._invalidate_pr_cache(root, str(now["branch"]))
    return {"state": now["state"]}


def set_draft(path: object, number: object, *, draft: bool) -> dict[str, Any]:
    """Mark a draft ready for review, or turn the pull request back into one."""
    root, num = folder_git._require_repo(path), _number(number)
    if gitlab := _gitlab(root):
        return _merge_requests().set_draft(gitlab, root, num, draft=draft)
    _gh(root, "pr", "ready", str(num), *(["--undo"] if draft else []), timeout=_WRITE_TIMEOUT)
    folder_git._invalidate_pr_cache(root, str(read_checks(root, num)["branch"]))
    return {"is_draft": draft}


def update_branch(path: object, number: object, *, head: object) -> dict[str, Any]:
    """Merge the base branch into the pull request's branch on GitHub, or
    rebase it on GitLab, when its head is still ``head``. The checkout here is
    not touched."""
    root, num, commit = folder_git._require_repo(path), _number(number), _head(head)
    if gitlab := _gitlab(root):
        return _merge_requests().update_branch(gitlab, root, num, head=commit)
    host, pull = _identity(root, num)
    _graphql(root, host, _UPDATE_BRANCH, {"pull": pull, "commit": commit}, timeout=_WRITE_TIMEOUT)
    return {"updated": True}


def reply(path: object, number: object, thread: object, body: object) -> dict[str, Any]:
    """Answer a review thread."""
    root, num, text = folder_git._require_repo(path), _number(number), _written(body)
    if gitlab := _gitlab(root):
        return _merge_requests().reply(gitlab, root, num, thread, text)
    host, thread_id = _own_thread(root, num, thread)
    data = _graphql(root, host, _REPLY, {"thread": thread_id, "body": text}, timeout=_WRITE_TIMEOUT)
    written = (data.get("addPullRequestReviewThreadReply") or {}).get("comment") or {}
    return {"url": written.get("url")}


def resolve(path: object, number: object, thread: object, *, resolved: bool) -> dict[str, Any]:
    """Resolve a review thread, or reopen it."""
    root, num = folder_git._require_repo(path), _number(number)
    if gitlab := _gitlab(root):
        return _merge_requests().resolve(gitlab, root, num, thread, resolved=resolved)
    host, thread_id = _own_thread(root, num, thread)
    name = "resolveReviewThread" if resolved else "unresolveReviewThread"
    data = _graphql(root, host, _RESOLVE % name, {"thread": thread_id}, timeout=_WRITE_TIMEOUT)
    return {"resolved": bool(((data.get(name) or {}).get("thread") or {}).get("isResolved"))}


def merge(
    path: object, number: object, *, method: object, head: object, when_ready: bool = False, cancel: bool = False,
    queue: bool = False,
) -> dict[str, Any]:
    """Merge the pull request if its head is still ``head``.

    ``when_ready`` leaves the merge to GitHub as soon as the requirements of
    the base branch are met. ``queue`` is for a base branch with a merge
    queue, which chooses the method: the pull request enters the queue, or
    does so once its checks have passed. ``cancel`` takes either back. The
    branch stays, or goes as the repository's own setting says.
    """
    root, num = folder_git._require_repo(path), _number(number)
    if gitlab := _gitlab(root):
        return _merge_requests().merge(gitlab, root, num, method=method, head=head, when_ready=when_ready,
                                       cancel=cancel, queue=queue)
    if cancel and queue:
        host, pull = _identity(root, num)
        _graphql(root, host, _LEAVE_QUEUE, {"pull": pull}, timeout=_WRITE_TIMEOUT)
    elif cancel:
        _gh(root, "pr", "merge", str(num), "--disable-auto", timeout=_WRITE_TIMEOUT)
    else:
        if not queue and method not in _MERGE_METHODS:
            raise FolderGitError("choose how to merge: squash, merge or rebase")
        _gh(root, "pr", "merge", str(num), *([] if queue else [f"--{method}"]), "--match-head-commit", _head(head),
            *(["--auto"] if when_ready and not queue else []), timeout=_WRITE_TIMEOUT)
    now = read_checks(root, num)
    folder_git._invalidate_pr_cache(root, str(now["branch"]))
    return {"state": now["state"]}


__all__ = [
    "changes", "comment", "create", "edit", "list_open", "merge", "offered", "prepare", "read", "read_checks", "reply",
    "repository_of", "resolve", "review", "set_draft", "set_open", "update_branch",
]
