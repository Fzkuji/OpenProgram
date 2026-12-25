"""The merge requests of a folder's GitLab project, in the form of :mod:`.pull_requests`.

Every function there that names a folder calls the one of the same name here
when the folder's ``origin`` is on a GitLab server, so that one window, one
panel and one repair serve both. A merge request has the fields of a pull
request; what GitHub has no counterpart for is beside them:

* ``host`` — the server (:meth:`.git_hosts.GitHost.view`), by which the clients
  choose the words: merge request, ``!12``, pipeline, rebase;
* ``blocker`` — GitLab's own name of what the merge waits for
  (``detailed_merge_status``), and ``approvals_left``;
* ``pipeline`` — the newest pipeline; its jobs are the ``checks``;
* ``merge_style`` — the project's merge method: ``merge``, ``rebase_merge`` or ``ff``;
* ``approved_by_you``, for taking an approval back;
* ``upstream`` — where Git fetches the merge request from, when ``origin`` is a fork.

A merge request of a fork goes to the project it was forked from, as on the
website, unless the fork's settings say otherwise. The merge request itself is
read with REST, which every server has; GraphQL adds the pipelines of a list
and the counts of changed lines, and where it does not answer those are missing.
"""
from __future__ import annotations

import contextvars
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Mapping, Optional, TypeVar
from urllib.parse import quote

from openprogram.state.worktree import folder_git, git_hosts, gitlab_api, pull_requests
from openprogram.state.worktree.folder_git import FolderGitError
from openprogram.state.worktree.git_hosts import GitHost
from openprogram.state.worktree.github_problems import problem_of, refusal_text
from openprogram.state.worktree.gitlab_api import GitLabRefusal

T = TypeVar("T")
_PAGE = 50
#: Pages of the closed and merged ones that are looked through for one page of the list.
_MOST_LOOKED = 10
_DISCUSSION_PAGES = 20
#: The access level of a developer: from it on somebody else's merge request can be changed.
_DEVELOPER = 30
#: How long a rebase on the server is waited for.
_REBASE_SECONDS = 40.0

#: The addresses the server may name for Git to fetch from: Git runs a program for some others, such as ``ext::``.
_FETCHED = re.compile(r"(?:(?:https?|ssh)://|[\w.-]+@)\w[\w./:@~+%-]*")
_DRAFT = re.compile(r"^\s*(?:(?:\[draft\]|\(draft\)|draft:)\s*)+", re.I)
_STATES = {"opened": "OPEN", "locked": "OPEN", "closed": "CLOSED", "merged": "MERGED"}
_RUNNING = frozenset({"created", "waiting_for_resource", "waiting_for_callback", "preparing", "pending", "running",
                      "scheduled", "canceling"})
#: Reasons of a failed job that no change of the code corrects.
_NOT_THE_CODE = frozenset({
    "runner_system_failure", "stuck_or_timeout_failure", "api_failure", "scheduler_failure", "data_integrity_failure",
    "runner_unsupported", "stale_schedule", "archived_failure", "unmet_prerequisites", "ci_quota_exceeded",
    "no_matching_runner", "trace_size_exceeded", "builds_disabled", "environment_creation_failure",
    "deployment_rejected", "protected_environment_failure", "ip_restriction_failure", "user_blocked",
    "failed_outdated_deployment_job", "project_deleted", "token_limit_exceeded",
})
#: ``detailed_merge_status`` → GitHub's ``mergeable`` and ``mergeStateStatus``; any other is a rule not met yet.
_MERGE_STATES = {
    "mergeable": ("MERGEABLE", "CLEAN"), "conflict": ("CONFLICTING", "DIRTY"), "broken_status": ("CONFLICTING", "DIRTY"),
    "need_rebase": ("MERGEABLE", "BEHIND"),
    **{name: ("UNKNOWN", "UNKNOWN") for name in ("checking", "unchecked", "preparing", "approvals_syncing")},
}
#: What GitLab waits for by itself, before it merges.
_AUTO = frozenset({"ci_still_running", "ci_must_pass", "not_approved", "discussions_not_resolved", "requested_changes",
                   "status_checks_must_pass", "external_status_checks", "merge_request_blocked", "blocked_status",
                   "merge_time", "need_rebase"})
_ROWS = """
query($path: ID!, $iids: [String!]) {
  project(fullPath: $path) {
    mergeRequests(iids: $iids, first: 50) { nodes { iid approvedBy { nodes { username } } headPipeline { status path } } }
  }
}
"""
_CHANGED_LINES = """
query($path: ID!, $iid: String!) {
  project(fullPath: $path) { mergeRequest(iid: $iid) { diffStatsSummary { additions deletions fileCount } } }
}
"""
_REQUEST_CHANGES = """
mutation($path: ID!, $iid: String!) { mergeRequestRequestChanges(input: {projectPath: $path, iid: $iid}) { errors } }
"""


# -- the project -----------------------------------------------------------------------


def _target(place: GitHost) -> dict[str, Any]:
    """The project the merge requests of this checkout go to."""
    own = gitlab_api.project(place)
    parent = own.get("forked_from_project")
    if isinstance(parent, dict) and parent.get("id") and not own.get("mr_default_target_self"):
        try:
            above = gitlab_api.project(place, parent["id"])
        except GitLabRefusal as exc:
            if not exc.status:
                raise
            return own  # the account may not see it
        if above.get("merge_requests_access_level") != "disabled":
            return above
    return own


def _access(project: Mapping[str, Any]) -> int:
    """The access level of the account in ``project``."""
    given = project.get("permissions") or {}
    return max((int((given.get(name) or {}).get("access_level") or 0) for name in ("project_access", "group_access")), default=0)


def upstream(place: GitHost, root: str) -> str | None:
    """The address Git fetches from the project the merge requests go to, or None where that is ``origin``."""
    own, project = gitlab_api.project(place), _target(place)
    if project.get("id") == own.get("id"):
        return None
    code, origin, _err = folder_git._read(root, "remote", "get-url", "origin")
    ssh = code == 0 and (found := git_hosts.parse_remote(origin)) is not None and found.scheme == "ssh"
    address = str(project.get("ssh_url_to_repo" if ssh else "http_url_to_repo") or "")
    return address if _FETCHED.fullmatch(address) else None


def _path(project: Mapping[str, Any], number: int | None = None, rest: str = "") -> str:
    found = f"{gitlab_api.project_path(project['id'])}/merge_requests"
    return found + (f"/{number}" if number else "") + (f"/{rest}" if rest else "")


def _missing(exc: GitLabRefusal) -> GitLabRefusal:
    if exc.status == 404 and exc.code != "gl_no_repository" and exc.host and exc.host.get("sign_in"):
        exc.code = "pull_not_found"
    return exc


def _one(place: GitHost, project: Mapping[str, Any], number: int, **query: Any) -> dict[str, Any]:
    try:
        found = gitlab_api.call(place, "GET", _path(project, number), query=query)
    except GitLabRefusal as exc:
        raise _missing(exc)
    return found if isinstance(found, dict) else {}


def _change(place: GitHost, method: str, path: str, body: Any = None, *, codes: Mapping[int, str] | None = None) -> Any:
    """A write; ``codes`` names what a status means for it, before the general meaning."""
    try:
        return gitlab_api.call(place, method, path, body={} if body is None else body)
    except GitLabRefusal as exc:
        if exc.status in (codes or {}) and exc.code not in {"gl_scope", "gl_signed_out"}:
            exc.code = (codes or {})[exc.status]
        raise _missing(exc)


def _or(other: T, read: Callable[[], T]) -> T:
    """``read()``, or ``other`` where the server refuses this one question: a
    feature it does not have, or one the account may not look at."""
    try:
        return read()
    except GitLabRefusal as exc:
        if not exc.status or exc.code in {"gl_token_refused", "gl_rate_limited", "gl_offline"}:
            raise
        return other


def _together(*reads: Callable[[], Any]) -> list[Any]:
    """The results of requests that do not wait for each other."""
    if folder_git.machine_name():
        return [read() for read in reads]  # one connection to the machine
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="gitlab") as pool:
        return [found.result() for found in [pool.submit(contextvars.copy_context().run, read) for read in reads]]


# -- the parts of a merge request ------------------------------------------------------


def shown_title(title: object) -> str:
    """The title without the prefix by which GitLab knows a draft."""
    text = str(title or "")
    return _DRAFT.sub("", text) or text


def _titled(title: str, draft: bool) -> str:
    return f"Draft: {shown_title(title)}" if draft else shown_title(title)


def _state(row: Mapping[str, Any]) -> str:
    return _STATES.get(str(row.get("state")), "OPEN")


def _is_draft(row: Mapping[str, Any]) -> bool:
    return bool(row.get("draft") or row.get("work_in_progress"))


def _username(person: object) -> str:
    return str(person.get("username") or "") if isinstance(person, dict) else ""


def _outcome(status: str, *, optional: bool, reason: str = "") -> tuple[str, str]:
    """``outcome`` and ``conclusion`` of a job, in the words of :func:`.folder_git.check_rows`."""
    if status == "failed":
        if optional:
            return "passed", "NEUTRAL"
        if reason == "job_execution_timeout":
            return "failed", "TIMED_OUT"
        return "failed", "RUNNER_FAILURE" if reason in _NOT_THE_CODE else "FAILURE"
    if status == "canceled":
        return ("passed", "NEUTRAL") if optional else ("failed", "CANCELLED")
    if status == "success":
        return "passed", "SUCCESS"
    if status == "skipped" or (status == "manual" and optional):
        return "passed", "SKIPPED"
    return "pending", "ACTION_REQUIRED" if status == "manual" else ""


def _pipeline(row: Mapping[str, Any]) -> dict[str, Any] | None:
    found = row.get("head_pipeline") or row.get("pipeline")
    if not isinstance(found, dict) or not found.get("id"):
        return None
    # Until the pipeline of a new commit is made, GitLab may still name the one of the commit before. One that
    # runs on the merged result has the commit of the merge, and its ref says so.
    merged = str(found.get("ref") or "").endswith(("/merge", "/train"))
    return None if not merged and found.get("sha") and row.get("sha") and found["sha"] != row["sha"] else found


def _checks(place: GitHost, row: Mapping[str, Any], required: bool = False) -> list[dict[str, Any]]:
    """The jobs of the newest pipeline, one row each. What the jobs do not say, such as
    a status another program gave the commit, is the row of the pipeline itself."""
    pipeline = _pipeline(row)
    if pipeline is None:
        return []
    base = (f"{gitlab_api.project_path(pipeline.get('project_id') or row.get('source_project_id'))}"
            f"/pipelines/{pipeline['id']}")
    jobs = _or([], lambda: gitlab_api.pages(place, f"{base}/jobs"))
    jobs += _or([], lambda: gitlab_api.pages(place, f"{base}/bridges", most=2))
    rows = []
    for job in jobs:
        optional = bool(job.get("allow_failure"))
        outcome, conclusion = _outcome(str(job.get("status") or ""), optional=optional, reason=str(job.get("failure_reason") or ""))
        below = job.get("downstream_pipeline") or {}
        rows.append({"name": str(job.get("name") or "job"), "url": below.get("web_url") or job.get("web_url") or None,
                     "conclusion": conclusion, "outcome": outcome, "required": required and not optional})
    whole, conclusion = _outcome(str(pipeline.get("status") or ""), optional=False)
    if whole != "passed" and all(found["outcome"] != whole for found in rows) or not rows:
        rows.append({"name": f"Pipeline #{pipeline['id']}", "url": pipeline.get("web_url") or None,
                     "conclusion": conclusion, "outcome": whole, "required": required})
    return rows


def _diff_lines(diff: str) -> list[tuple[Optional[int], Optional[int], str]]:
    """The lines of a diff with their numbers before and after the change."""
    old = new = 0
    found: list[tuple[Optional[int], Optional[int], str]] = []
    for line in diff.splitlines():
        start = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line)
        if start:
            old, new = int(start.group(1)), int(start.group(2))
        elif line.startswith("+"):
            found.append((None, new, line))
            new += 1
        elif line.startswith("-"):
            found.append((old, None, line))
            old += 1
        elif not line.startswith("\\"):
            found.append((old, new, line))
            old, new = old + 1, new + 1
    return found


def _version(place: GitHost, project: Mapping[str, Any], number: int, head: str) -> dict[str, Any]:
    """The state of the merge request at the commit ``head``, with its diffs."""
    versions = gitlab_api.pages(place, _path(project, number, "versions"), most=5)
    found = next((row for row in versions if row.get("head_commit_sha") == head), None)
    if found is None:
        raise FolderGitError("the merge request never had this commit", code="head_moved", host=place.view())
    return gitlab_api.call(place, "GET", _path(project, number, f"versions/{found['id']}")) or {}


def _position(version: Mapping[str, Any], path: str, side: str, line: int) -> dict[str, Any]:
    """Where a comment on a line goes. GitLab wants both numbers of a line that did not change."""
    file = next((row for row in version.get("diffs") or () if path in {row.get("new_path"), row.get("old_path")}), None)
    at = next((found for found in _diff_lines(str((file or {}).get("diff") or ""))
               if (found[0] if side == "old" else found[1]) == line), None)
    if file is None or at is None:
        raise FolderGitError(f"{path}:{line} is not in the changes of this commit")
    return {"position_type": "text", "base_sha": version.get("base_commit_sha"), "start_sha": version.get("start_commit_sha"),
            "head_sha": version.get("head_commit_sha"), "old_path": file.get("old_path"), "new_path": file.get("new_path"),
            **({"old_line": at[0]} if at[0] is not None else {}), **({"new_line": at[1]} if at[1] is not None else {})}


def _hunk(version: Mapping[str, Any], position: Mapping[str, Any]) -> str:
    file = next((row for row in version.get("diffs") or () if row.get("new_path") == position.get("new_path")), None)
    lines = _diff_lines(str((file or {}).get("diff") or ""))
    wanted = (position.get("old_line"), position.get("new_line"))
    end = next((index for index, (old, new, _text) in enumerate(lines)
                if (new == wanted[1] if wanted[1] is not None else old == wanted[0])), None)
    if end is None:
        return ""
    return "\n".join(text for _old, _new, text in lines[max(0, end + 1 - pull_requests._MAX_DIFF_LINES):end + 1])[:4000]


def _note(note: Mapping[str, Any], url: str, review: str | None = None) -> dict[str, Any]:
    return {"author": _username(note.get("author")), "body": "" if review else pull_requests._text(note.get("body")),
            "at": note.get("created_at"), "url": f"{url}#note_{note.get('id')}", "review": review}


def _discussions(place: GitHost, project: Mapping[str, Any], row: Mapping[str, Any], *,
                 can_resolve: bool, can_write: bool) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The conversation, and the threads that can be resolved: those on lines and the general ones."""
    number, url = int(row["iid"]), str(row.get("web_url") or "")
    found = gitlab_api.pages(place, _path(project, number, "discussions"), most=_DISCUSSION_PAGES)
    comments: list[dict[str, Any]] = []
    threads: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for discussion in found:
        notes = [note for note in discussion.get("notes") or () if isinstance(note, dict)]
        if not notes:
            continue
        first = notes[0]
        if first.get("system"):
            said = str(first.get("body") or "").strip().lower()
            review = ("APPROVED" if said.startswith("approved this merge request")
                      else "CHANGES_REQUESTED" if said.startswith("requested changes") else None)
            if review:
                comments.append(_note(first, url, review))
            continue
        if not any(note.get("resolvable") for note in notes):
            comments += [_note(note, url) for note in notes if not note.get("system")]
            continue
        position = first.get("position") if isinstance(first.get("position"), dict) else {}
        resolvable = [note for note in notes if note.get("resolvable")]
        threads.append((position, {
            "id": str(discussion.get("id")), "path": position.get("new_path") or position.get("old_path") or "",
            "line": position.get("new_line") or position.get("old_line"),
            "resolved": all(note.get("resolved") for note in resolvable),
            "outdated": bool(position) and position.get("head_sha") != (row.get("diff_refs") or {}).get("head_sha"),
            "can_reply": can_write, "can_resolve": can_resolve, "diff": "",
            "comments": [_note(note, url) for note in notes if not note.get("system")], "comments_left_out": 0,
        }))
    if any(position and not thread["outdated"] for position, thread in threads):
        # GitLab gives a thread's place, not the lines around it.
        version: dict[str, Any] = _or_nothing(lambda: _version(place, project, number, str(row.get("sha") or "")))
        for position, thread in threads:
            if version and position and not thread["outdated"]:
                thread["diff"] = _hunk(version, position)
    return sorted(comments, key=lambda note: str(note["at"] or "")), [thread for _position_, thread in threads]


def _or_nothing(read: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    try:
        return read()
    except FolderGitError:
        return {}


# -- reading ---------------------------------------------------------------------------


def of_branch(place: GitHost, root: str, branch: str) -> dict[str, Any] | None:
    """The branch's merge request in the form of :func:`.folder_git.open_pull_request`, an open one first."""
    project = _target(place)
    rows, _next, _total = gitlab_api.page_of(place, _path(project), 1, 20, source_branch=branch, state="all",
                                             order_by="updated_at", sort="desc")
    own = gitlab_api.project(place).get("id")
    rows = sorted((row for row in rows if row.get("source_project_id") == own), key=lambda row: _state(row) != "OPEN")
    if not rows:
        return None
    found = rows[0]
    checks = _checks(place, _one(place, project, int(found["iid"]))) if _state(found) == "OPEN" else []
    return {"number": found.get("iid"), "url": found.get("web_url"), "state": _state(found),
            "title": shown_title(found.get("title")), "isDraft": _is_draft(found), "checks": folder_git.summary_of_rows(checks)}


def _decision(detail: str, approved_by: object, asked_for_changes: bool = False, left: int = 0) -> str | None:
    if asked_for_changes or detail == "requested_changes":
        return "CHANGES_REQUESTED"
    if left > 0 or detail == "not_approved":
        return "REVIEW_REQUIRED"
    return "APPROVED" if approved_by else None


def _row(place: GitHost, row: Mapping[str, Any], own: object, more: Mapping[str, Any]) -> dict[str, Any]:
    pipeline = more.get("headPipeline") or {}
    status = str(pipeline.get("status") or "").lower()
    checks = None
    if status:
        outcome, _conclusion = _outcome(status, optional=False)
        address = place.server.address if place.server else ""
        checks = folder_git.summary_of_rows([{"name": "Pipeline", "url": f"{address}{pipeline.get('path') or ''}", "outcome": outcome}])
    return {
        "number": row.get("iid"), "title": shown_title(row.get("title")), "url": row.get("web_url"),
        "author": _username(row.get("author")), "branch": row.get("source_branch"), "base": row.get("target_branch"),
        "in_origin": row.get("source_project_id") == own, "state": _state(row), "is_draft": _is_draft(row),
        "review_decision": _decision(str(row.get("detailed_merge_status") or ""), (more.get("approvedBy") or {}).get("nodes")),
        "updated_at": row.get("updated_at"), "checks": checks,
    }


def list_open(place: GitHost, root: str, *, which: object = "all", words: object = "", after: object = None) -> dict[str, Any]:
    if which not in pull_requests._WHICH:
        raise FolderGitError("choose which merge requests: all, mine, review or closed")
    project = _target(place)
    path = _path(project)
    asked: dict[str, Any] = {"order_by": "updated_at", "sort": "desc"}
    if which in {"mine", "review"}:
        mine = gitlab_api.me(place).get("id")
        if not mine:
            raise gitlab_api.signed_out(place)
        asked["author_id" if which == "mine" else "reviewer_id"] = mine
    title = " ".join(words.split())[:200] if isinstance(words, str) else ""
    if title:
        asked.update(search=title, **{"in": "title"})
    page: int | None = int(after) if isinstance(after, str) and after.isdigit() and int(after) else 1
    rows: list[dict[str, Any]] = []
    if which == "closed":
        # GitLab asks for the closed or for the merged ones; this list has both, in their order.
        _open, _next, still_open = gitlab_api.page_of(place, path, 1, 1, state="opened", **asked)
        total = -1
        for _look in range(_MOST_LOOKED):
            found, page, total = gitlab_api.page_of(place, path, page or 1, _PAGE, state="all", **asked)
            rows += [row for row in found if _state(row) != "OPEN"]
            if len(rows) >= _PAGE // 2 or page is None:
                break
        total = total - still_open if total >= 0 and still_open >= 0 else -1
    else:
        rows, page, total = gitlab_api.page_of(place, path, page or 1, _PAGE, state="opened", **asked)
    more: dict[str, dict[str, Any]] = {}
    for start in range(0, len(rows), _PAGE):
        found = gitlab_api.graphql(place, _ROWS, {
            "path": project.get("path_with_namespace"), "iids": [str(row.get("iid")) for row in rows[start:start + _PAGE]]})
        nodes = (((found.get("project") or {}).get("mergeRequests") or {}).get("nodes")) or ()
        more.update({str(node.get("iid")): node for node in nodes if isinstance(node, dict)})
    own = gitlab_api.project(place).get("id")
    return {
        "repository": str(project.get("path_with_namespace") or place.project), "host": place.view(),
        "total": total if total >= 0 else None, "after": str(page) if page else None,
        "pulls": [_row(place, row, own, more.get(str(row.get("iid")), {})) for row in rows],
    }


def read_checks(place: GitHost, root: str, number: int) -> dict[str, Any]:
    row = _one(place, _target(place), number)
    return {
        "number": row.get("iid"), "url": row.get("web_url"), "title": shown_title(row.get("title")), "state": _state(row),
        "branch": row.get("source_branch"), "head": row.get("sha") or "", "base": row.get("target_branch"),
        "fork": row.get("source_project_id") != gitlab_api.project(place).get("id"), "root": root,
        "checks": _checks(place, row) if _state(row) == "OPEN" else [], "host": place.view(),
    }


def _train(place: GitHost, project: Mapping[str, Any], number: int, base: str) -> dict[str, Any] | None:
    """Its place in the merge train of ``base``, or None outside of it."""
    path = f"{gitlab_api.project_path(project['id'])}/merge_trains"
    car = _or(None, lambda: gitlab_api.call(place, "GET", f"{path}/merge_requests/{number}"))
    if not isinstance(car, dict) or car.get("status") not in {"idle", "stale", "fresh"}:
        return None
    cars = _or([], lambda: gitlab_api.pages(place, f"{path}/{quote(base, safe='')}", most=1, scope="active", sort="asc"))
    at = next((index for index, row in enumerate(cars, 1) if (row.get("merge_request") or {}).get("iid") == number), None)
    return {"position": at, "state": str(car["status"]).upper()}


def _merge_ways(project: Mapping[str, Any]) -> tuple[list[str], str]:
    """The ways to merge the project allows, and the one it begins with."""
    squash = str(project.get("squash_option") or "default_off")
    if squash == "always":
        return ["squash"], "squash"
    if squash == "never":
        return ["merge"], "merge"
    return ["merge", "squash"], "squash" if squash == "default_on" else "merge"


def read(place: GitHost, root: str, number: int, *, threads: object = 100) -> dict[str, Any]:
    wanted = threads if isinstance(threads, int) and not isinstance(threads, bool) and threads > 0 else 100
    project, own = _target(place), gitlab_api.project(place)
    row = _one(place, project, number, include_diverged_commits_count=True, include_rebase_in_progress=True)
    mine = gitlab_api.me(place)
    author = bool(mine) and (row.get("author") or {}).get("id") == mine.get("id")
    access, archived, state = _access(project), bool(project.get("archived")), _state(row)
    may_change = bool(mine) and not archived and (author or access >= _DEVELOPER)
    must_pass = bool(project.get("only_allow_merge_if_pipeline_succeeds"))
    (comments, found), checks, approvals, reviewers, lines = _together(
        lambda: _discussions(place, project, row, can_resolve=may_change, can_write=bool(mine) and not archived),
        lambda: _checks(place, row, must_pass),
        lambda: _or({}, lambda: gitlab_api.call(place, "GET", _path(project, number, "approvals"))) or {},
        lambda: _or([], lambda: gitlab_api.pages(place, _path(project, number, "reviewers"), most=1)),
        lambda: gitlab_api.graphql(place, _CHANGED_LINES, {"path": project.get("path_with_namespace"), "iid": str(number)}),
    )
    counted = ((lines.get("project") or {}).get("mergeRequest") or {}).get("diffStatsSummary") or {}
    detail = str(row.get("detailed_merge_status") or "")
    if not detail:  # before GitLab 15.6
        detail = {"can_be_merged": "mergeable", "cannot_be_merged": "conflict"}.get(str(row.get("merge_status")), "checking")
    if row.get("has_conflicts"):
        detail = "conflict"
    mergeable, merge_state = _MERGE_STATES.get(detail, ("MERGEABLE", "BLOCKED"))
    left = int(approvals.get("approvals_left") or 0)
    approved_by = [_username(entry.get("user")) for entry in approvals.get("approved_by") or () if isinstance(entry, dict)]
    pipeline = _pipeline(row)
    running = pipeline is not None and str(pipeline.get("status")) in _RUNNING
    trains = bool(project.get("merge_trains_enabled"))
    auto = bool(row.get("merge_when_pipeline_succeeds"))
    queue = _train(place, project, number, str(row.get("target_branch"))) if trains and state == "OPEN" else None
    methods, method = _merge_ways(project)
    source_access = access if row.get("source_project_id") == project.get("id") else (
        _access(own) if row.get("source_project_id") == own.get("id") else 0)
    behind = int(row.get("diverged_commits_count") or 0) > 0 or detail == "need_rebase"
    return {
        "number": number, "url": row.get("web_url"), "title": shown_title(row.get("title")),
        "body": pull_requests._text(row.get("description")), "state": state, "is_draft": _is_draft(row),
        "author": _username(row.get("author")), "branch": row.get("source_branch"), "base": row.get("target_branch"),
        "head": row.get("sha") or "", "fork": row.get("source_project_id") != own.get("id"),
        "upstream": upstream(place, root),
        "mergeable": mergeable, "merge_state": merge_state, "blocker": detail, "approvals_left": left,
        "review_decision": _decision(detail, approved_by, any(entry.get("state") == "requested_changes" for entry in reviewers), left),
        "additions": counted.get("additions"), "deletions": counted.get("deletions"),
        "files": counted.get("fileCount") if counted.get("fileCount") is not None else _count(row.get("changes_count")),
        "checks": checks, "pipeline": {"status": str(pipeline.get("status") or ""), "url": pipeline.get("web_url")} if pipeline else None,
        "comments": comments, "threads": found[-wanted:], "threads_left_out": max(0, len(found) - wanted),
        "threads_limit": pull_requests._MAX_THREADS,
        "own": author, "can_edit": may_change, "can_close": may_change and state == "OPEN",
        "can_reopen": may_change and state == "CLOSED", "can_comment": bool(mine) and not archived,
        "body_source": str(row.get("description") or "") if may_change else None,
        "can_update_branch": state == "OPEN" and behind and not archived and source_access >= _DEVELOPER
        and not row.get("rebase_in_progress"),
        "archived": archived, "can_merge": bool((row.get("user") or {}).get("can_merge")),
        "signed_in": bool(mine), "approved_by_you": bool(mine) and _username(mine) in approved_by,
        "merge_methods": methods, "merge_method": "squash" if row.get("squash") and "squash" in methods else method,
        "merge_style": str(project.get("merge_method") or "merge"),
        "auto_merge_allowed": running or detail in _AUTO, "auto_merge": auto and queue is None,
        "merge_queue": trains, "queue": queue, "host": place.view(),
    }


def _count(value: object) -> int:
    found = re.match(r"\d+", str(value or ""))
    return int(found.group()) if found else 0


def changes(place: GitHost, root: str, number: int, *, page: object = 1) -> dict[str, Any]:
    at = page if isinstance(page, int) and not isinstance(page, bool) and page > 0 else 1
    project = _target(place)
    row = _one(place, project, number)
    following: int | None
    try:
        rows, following, _total = gitlab_api.page_of(place, _path(project, number, "diffs"), at, _PAGE)
    except GitLabRefusal as exc:
        if exc.status != 404:
            raise
        # Before GitLab 15.7 all files come at once.
        every = (gitlab_api.call(place, "GET", _path(project, number, "changes")) or {}).get("changes") or []
        rows, following = every[(at - 1) * _PAGE:at * _PAGE], at + 1 if len(every) > at * _PAGE else None
    files = []
    for file in rows:
        diff = str(file.get("diff") or "").removesuffix("\n")
        signs = [line[:1] for line in diff.splitlines()]
        files.append({
            "path": str(file.get("new_path") or ""),
            "old_path": file.get("old_path") if file.get("renamed_file") else None,
            "op": "add" if file.get("new_file") else "delete" if file.get("deleted_file")
            else "rename" if file.get("renamed_file") else "modify",
            "added": signs.count("+"), "removed": signs.count("-"),
            "diff": diff if diff and len(diff) <= pull_requests._MAX_PATCH else None,
        })
    return {"head": row.get("sha") or "", "total": _count(row.get("changes_count")), "next": following, "files": files}


# -- writing ---------------------------------------------------------------------------


def push(place: GitHost, root: str) -> None:
    """Push the checked out branch to ``origin``. Where Git has no sign-in for an
    https remote, the token entered in OpenProgram is used for this one push.
    Nothing is pushed while the server could not be asked for the merge request."""
    if place.server is None or not gitlab_api.sign_in_for(place.server).kind:
        raise gitlab_api.signed_out(place)
    _target(place)
    code, _out, err = folder_git._git(root, "push", "-u", "origin", "HEAD", timeout=folder_git._NETWORK_TIMEOUT)
    if code and problem_of(err) == "git_signed_out" and not folder_git.machine_name():
        code, err = _push_with_token(place, root, err)
    if not code:
        return
    said = refusal_text(err) or "git push failed"
    reason = problem_of(err)
    if re.search(r"not allowed to (?:force )?push code to (?:a )?protected", err, re.I):
        reason = "push_protected"
    elif re.search(r"You are not allowed to|don't have (?:sufficient )?permission", err, re.I):
        reason = "gl_forbidden"
    elif re.search(r"project you were looking for could not be found", err, re.I):
        reason = "gl_no_repository"
    reason = {"gh_offline": "gl_offline", "gh_forbidden": "gl_forbidden"}.get(reason or "", reason)
    kind = gitlab_api.sign_in_for(place.server).kind if place.server else ""
    raise gitlab_api.refusal(place, reason, said, sign_in=kind)


def _push_with_token(place: GitHost, root: str, before: str) -> tuple[int, str]:
    assert place.server is not None
    token = gitlab_api.stored_token(place.server)
    code, address, _err = folder_git._read(root, "remote", "get-url", "--push", "origin")
    if not token or code or not address.strip().lower().startswith("https://"):
        return 1, before
    # The helper answers for this server alone, and the token is in the environment, not in the command.
    helper = '!f() { echo username=oauth2; echo "password=$OPENPROGRAM_GITLAB_TOKEN"; }; f'
    try:
        proc = folder_git.run_with_deadline(
            ["git", *folder_git.LONG_PATH_OPTIONS, "-C", root, "-c", "credential.helper=",
             "-c", f"credential.https://{place.server.host}.helper={helper}", "push", "-u", "origin", "HEAD"],
            text=True, encoding="utf-8", errors="replace", timeout=folder_git._NETWORK_TIMEOUT,
            env={**folder_git._env(), "OPENPROGRAM_GITLAB_TOKEN": token})
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)
    return proc.returncode, proc.stderr.strip()


def open_from_branch(place: GitHost, root: str, branch: str, *, base: str | None, title: object = None, body: object = None,
                     draft: bool = False) -> dict[str, Any]:
    """Create the merge request of a branch that is pushed. Without ``title`` its commits give title and text,
    and without ``base`` it goes to the project's default branch."""
    own, project = gitlab_api.project(place), _target(place)
    base = base or str(project.get("default_branch") or "main")
    if title is None:
        offered = pull_requests.offered(root, base, branch)
        title, body = offered.title or branch, offered.text
    asked = {
        "source_branch": branch, "target_branch": base, "title": _titled(" ".join(str(title).split()), draft or bool(_DRAFT.match(str(title)))),
        "description": str(body or ""), "target_project_id": project["id"],
        **({"remove_source_branch": True} if project.get("remove_source_branch_after_merge") else {}),
    }
    try:
        made = _change(place, "POST", _path(own), asked)
    except GitLabRefusal as exc:
        if exc.status != 409:
            raise
        found = of_branch(place, root, branch)
        if not found:
            raise
        return {"url": found["url"], "number": found["number"], "existing": True}
    return {"url": made.get("web_url"), "number": made.get("iid"), "existing": False}


def comment(place: GitHost, root: str, number: int, body: str) -> dict[str, Any]:
    project = _target(place)
    made = _change(place, "POST", _path(project, number, "notes"), {"body": body}) or {}
    return {"url": f"{project.get('web_url')}/-/merge_requests/{number}#note_{made['id']}" if made.get("id") else None}


def _thread_path(project: Mapping[str, Any], number: int, thread: object) -> str:
    if not isinstance(thread, str) or not re.fullmatch(r"[0-9a-f]{6,64}", thread):
        raise FolderGitError("a review thread is required")
    return _path(project, number, f"discussions/{thread}")


def reply(place: GitHost, root: str, number: int, thread: object, body: str) -> dict[str, Any]:
    project = _target(place)
    made = _change(place, "POST", f"{_thread_path(project, number, thread)}/notes", {"body": body}) or {}
    return {"url": f"{project.get('web_url')}/-/merge_requests/{number}#note_{made['id']}" if made.get("id") else None}


def resolve(place: GitHost, root: str, number: int, thread: object, *, resolved: bool) -> dict[str, Any]:
    _change(place, "PUT", _thread_path(_target(place), number, thread), {"resolved": resolved})
    return {"resolved": resolved}


def review(place: GitHost, root: str, number: int, *, verdict: str, head: str, body: str,
           threads: list[dict[str, Any]]) -> dict[str, Any]:
    """The verdict first, so that a refused one sends nothing; then the comments on
    lines, then the text. GitLab takes them one by one: ``sent`` is how many comments on
    lines it has, and ``problem`` what refused the next."""
    project = _target(place)
    places = []
    if threads:
        version = _version(place, project, number, head)
        places = [_position(version, row["path"], "old" if row["side"] == "LEFT" else "new", row["line"]) for row in threads]
    if verdict == "approve":
        state = _or({}, lambda: gitlab_api.call(place, "GET", _path(project, number, "approvals"))) or {}
        mine = _username(gitlab_api.me(place))
        approved = state.get("user_has_approved") or mine in [_username(row.get("user")) for row in state.get("approved_by") or ()]
        if not approved:  # a second approval is refused
            _change(place, "POST", _path(project, number, "approve"), {"sha": head},
                    codes={401: "gl_may_not_approve", 403: "gl_may_not_approve", 409: "head_moved"})
    elif verdict == "request_changes":
        _request_changes(place, project, number, head)
    sent = 0
    try:
        for row, position in zip(threads, places):
            _change(place, "POST", _path(project, number, "discussions"), {"body": row["body"], "position": position})
            sent += 1
        if body:
            _change(place, "POST", _path(project, number, "notes"), {"body": body})
    except FolderGitError as exc:
        if not sent and verdict == "comment":
            raise
        return {"review": "", "sent": sent, "problem": exc.as_dict()}
    return {"review": {"approve": "APPROVED", "request_changes": "CHANGES_REQUESTED"}.get(verdict, "COMMENTED"), "sent": sent}


def _request_changes(place: GitHost, project: Mapping[str, Any], number: int, head: str) -> None:
    if _one(place, project, number).get("sha") != head:
        raise FolderGitError("the merge request has a new commit", code="head_moved", host=place.view())
    answer = gitlab_api.call(place, "POST", "graphql", body={"query": _REQUEST_CHANGES, "variables": {
        "path": project.get("path_with_namespace"), "iid": str(number)}}) or {}
    errors = answer.get("errors") or ((answer.get("data") or {}).get("mergeRequestRequestChanges") or {}).get("errors")
    if errors:
        said = "; ".join(str(row.get("message") if isinstance(row, dict) else row) for row in errors)
        raise gitlab_api.refusal(place, "gl_no_change_requests", said)


def unapprove(place: GitHost, root: str, number: int) -> dict[str, Any]:
    """Take the account's own approval back."""
    _change(place, "POST", _path(_target(place), number, "unapprove"), codes={401: "gl_forbidden", 404: "gl_forbidden"})
    return {"review": "UNAPPROVED"}


def edit(place: GitHost, root: str, number: int, *, title: str, body: str, before: Mapping[str, Any]) -> dict[str, Any]:
    project = _target(place)
    now = _one(place, project, number)
    shown = (shown_title(now.get("title")), str(now.get("description") or ""))
    if shown != (before.get("title"), before.get("body")):
        raise FolderGitError("the title or the text was changed on GitLab meanwhile", code="text_moved", host=place.view())
    changed = {name: value for name, value, old in (("title", " ".join(title.split()), shown[0]), ("body", body, shown[1]))
               if value != old}
    if changed:
        draft = _is_draft(now) or bool(_DRAFT.match(changed.get("title", "")))
        _change(place, "PUT", _path(project, number), {
            **({"title": _titled(changed["title"], draft)} if "title" in changed else {}),
            **({"description": changed["body"]} if "body" in changed else {})})
        folder_git._invalidate_pr_cache(root, str(now.get("source_branch")))
    return {"changed": sorted(changed)}


def set_open(place: GitHost, root: str, number: int, *, to_open: bool) -> dict[str, Any]:
    now = _change(place, "PUT", _path(_target(place), number), {"state_event": "reopen" if to_open else "close"},
                  codes={409: "pull_exists"}) or {}
    folder_git._invalidate_pr_cache(root, str(now.get("source_branch")))
    return {"state": _state(now)}


def set_draft(place: GitHost, root: str, number: int, *, draft: bool) -> dict[str, Any]:
    project = _target(place)
    now = _one(place, project, number)
    if _is_draft(now) != draft:
        _change(place, "PUT", _path(project, number), {"title": _titled(str(now.get("title") or ""), draft)})
        folder_git._invalidate_pr_cache(root, str(now.get("source_branch")))
    return {"is_draft": draft}


def update_branch(place: GitHost, root: str, number: int, *, head: str) -> dict[str, Any]:
    """Rebase the branch on the server, when its head is still ``head``. GitLab does it
    in the background and says afterwards when there was a conflict."""
    project = _target(place)
    if _one(place, project, number).get("sha") != head:
        raise FolderGitError("the merge request has a new commit", code="head_moved", host=place.view())
    _change(place, "PUT", _path(project, number, "rebase"), codes={403: "gl_forbidden", 409: "gl_rebasing"})
    until = time.monotonic() + _REBASE_SECONDS
    while time.monotonic() < until:
        time.sleep(1.0)
        now = _one(place, project, number, include_rebase_in_progress=True)
        if now.get("rebase_in_progress"):
            continue
        if now.get("merge_error"):
            raise gitlab_api.refusal(place, "conflicts", str(now["merge_error"]))
        return {"updated": True}
    return {"updated": False}  # it goes on there; the page shows it when it is read again


def merge(place: GitHost, root: str, number: int, *, method: object, head: object, when_ready: bool = False,
          cancel: bool = False, queue: bool = False) -> dict[str, Any]:
    project = _target(place)
    may_not = {401: "gl_forbidden", 409: "head_moved"}
    if cancel:
        # Also takes it out of a merge train.
        _change(place, "POST", _path(project, number, "cancel_merge_when_pipeline_succeeds"), codes={401: "gl_forbidden"})
    else:
        if not queue and method not in {"merge", "squash"}:
            raise FolderGitError("choose how to merge: merge or squash")
        asked: dict[str, Any] = {"sha": pull_requests._head(head)}
        if method in {"merge", "squash"}:
            asked["squash"] = method == "squash"
        # The second name of each is the one since GitLab 17.11; a server passes over the one it does not know.
        if queue:
            running = str((_pipeline(_one(place, project, number)) or {}).get("status")) in _RUNNING
            _change(place, "POST", f"{gitlab_api.project_path(project['id'])}/merge_trains/merge_requests/{number}",
                    {**asked, "when_pipeline_succeeds": running or when_ready, "auto_merge": running or when_ready},
                    codes={**may_not, 400: "rules_unmet"})
        else:
            ready = {"merge_when_pipeline_succeeds": True, "auto_merge": True} if when_ready else {}
            _change(place, "PUT", _path(project, number, "merge"), {**asked, **ready},
                    codes={**may_not, 405: "auto_merge_off" if when_ready else "rules_unmet", 406: "conflicts", 422: "conflicts"})
    now = _one(place, project, number)
    folder_git._invalidate_pr_cache(root, str(now.get("source_branch")))
    return {"state": _state(now)}


_JOB = re.compile(r"/-/jobs/(\d+)")


def job_log(url: str, *, most: int = 60_000) -> str:
    """The end of the log of the CI job at the address ``url``, read with the sign-in for its server."""
    found = _JOB.search(url)
    place = git_hosts.host_of(url[:found.start()]) if found else git_hosts.NOWHERE
    if not found or place.kind != git_hosts.GITLAB:
        raise FolderGitError("the address of a job is required, such as https://gitlab.com/group/project/-/jobs/123")
    answer = gitlab_api.answer_of(place, "GET", f"{gitlab_api.project_path(place.project)}/jobs/{found.group(1)}/trace")
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]|section_(?:start|end):\d+:[^\r\n]*\r?", "", answer.body.decode("utf-8", "replace"))
    text = "\n".join(line.rsplit("\r", 1)[-1] for line in text.replace("\r\n", "\n").split("\n"))
    return text if len(text) <= most else f"[the first {len(text) - most} characters are left out]\n{text[-most:]}"


__all__ = [
    "changes", "comment", "edit", "job_log", "list_open", "merge", "of_branch", "open_from_branch", "push", "read",
    "read_checks", "reply", "resolve", "review", "set_draft", "set_open", "shown_title", "unapprove", "update_branch", "upstream",
]
