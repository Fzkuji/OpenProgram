"""The pull request window's reads and writes, with ``gh`` replaced."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from openprogram.state.worktree import folder_git, pull_requests
from openprogram.state.worktree.github_problems import problem_of, refusal_text

URL = "https://github.com/o/r/pull/7"
HEAD = "a" * 40
VIEW = {
    "number": 7, "url": URL, "title": "T", "body": "text<!-- bot marker -->", "state": "OPEN", "isDraft": False,
    "author": {"login": "ann"}, "headRefName": "feature", "headRefOid": HEAD, "baseRefName": "main",
    "isCrossRepository": False, "mergeable": "MERGEABLE", "mergeStateStatus": "CLEAN", "reviewDecision": "",
    "additions": 3, "deletions": 1, "changedFiles": 1, "autoMergeRequest": None,
    "comments": [{"author": {"login": "bob"}, "body": "second", "createdAt": "2026-01-02T00:00:00Z", "url": "u"}],
    "reviews": [
        {"author": {"login": "cat"}, "body": "", "state": "APPROVED", "submittedAt": "2026-01-01T00:00:00Z"},
        {"author": {"login": "cat"}, "body": "", "state": "COMMENTED", "submittedAt": "2026-01-03T00:00:00Z"},
    ],
    "statusCheckRollup": [
        {"name": "lint", "status": "COMPLETED", "conclusion": "FAILURE", "detailsUrl": "d"},
        {"context": "ci", "state": "SUCCESS", "targetUrl": None},
    ],
}
THREADS = {"data": {"repository": {
    "mergeCommitAllowed": False, "squashMergeAllowed": True, "rebaseMergeAllowed": True, "autoMergeAllowed": True,
    "viewerDefaultMergeMethod": "REBASE", "viewerPermission": "WRITE", "isArchived": False,
    "pullRequest": {
        "viewerDidAuthor": False, "viewerCanUpdate": True, "viewerCanUpdateBranch": True,
        "viewerCanClose": True, "viewerCanReopen": False,
        "isMergeQueueEnabled": True, "isInMergeQueue": True, "mergeQueueEntry": {"position": 2, "state": "QUEUED"},
        "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": [
            {"name": "lint", "isRequired": True}, {"context": "ci", "isRequired": False}]}}}}]},
        "reviewThreads": {"totalCount": 3, "pageInfo": {"hasPreviousPage": True, "startCursor": "c1"}, "nodes": [{
        "id": "T1", "isResolved": False, "isOutdated": False, "path": "a.py", "line": 4, "originalLine": 4,
        "viewerCanReply": True, "viewerCanResolve": True, "viewerCanUnresolve": False,
        "comments": {"totalCount": 3, "nodes": [
            {"author": None, "body": "why?", "createdAt": None, "url": "c", "diffHunk": "@@\n+x"}]},
    }]}},
}}}
FILES = [
    {"filename": "b.py", "previous_filename": "a.py", "status": "renamed", "additions": 1, "deletions": 1,
     "patch": "@@ -1 +1 @@\n-x\n+y"},
    {"filename": "logo.png", "status": "added", "additions": 0, "deletions": 0},
]
ROW = {"number": 7, "title": "T", "url": URL, "isDraft": False, "reviewDecision": None, "updatedAt": "x",
       "headRefName": "feature", "baseRefName": "main", "author": {"login": "ann"},
       "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": VIEW["statusCheckRollup"]}}}}]}}


def _earlier_threads() -> dict:
    """The page before THREADS: two older threads, and none before them."""
    page = json.loads(json.dumps(THREADS))
    found = page["data"]["repository"]["pullRequest"]["reviewThreads"]
    found["pageInfo"] = {"hasPreviousPage": False, "startCursor": None}
    found["nodes"] = [{**found["nodes"][0], "id": "T-1"}, {**found["nodes"][0], "id": "T0"}]
    return page


@pytest.fixture()
def gh(monkeypatch):
    """Records what ``gh`` is asked, and answers from the fixtures above."""
    calls: list[tuple[tuple[str, ...], str | None]] = []

    def answer(root, *args, stdin=None, timeout=0):
        calls.append((args, stdin))
        if args[:2] == ("pr", "view"):
            return json.dumps({**VIEW, "id": "PR_7"})
        if args[:2] == ("repo", "view"):
            return json.dumps({"url": "https://github.com/o/r"})
        if args[:2] == ("api", "--hostname"):
            return json.dumps(FILES)
        if args[:2] == ("api", "graphql"):
            sent = json.loads(stdin)
            query = sent["query"]
            if "found:" in query:
                found = {"total": 60, "pageInfo": {"hasNextPage": sent["variables"]["after"] is None, "endCursor": "p2"},
                         "nodes": [ROW, {}]}
                return json.dumps({"data": {"found": found} if "search(" in query else {"repository": {"found": found}}})
            if "addPullRequestReview(" in query:
                return json.dumps({"data": {"addPullRequestReview": {"pullRequestReview": {"state": "APPROVED"}}}})
            if "updatePullRequest(" in query or "updatePullRequestBranch" in query or "dequeuePullRequest" in query:
                return json.dumps({"data": {}})
            if sent["variables"].get("before"):
                return json.dumps(_earlier_threads())
            if "resolveReviewThread" in query:
                return json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}})
            if "addPullRequestReviewThreadReply" in query:
                return json.dumps({"data": {"addPullRequestReviewThreadReply": {"comment": {"url": "r"}}}})
            return json.dumps(THREADS)
        return "https://github.com/o/r/pull/7#c\n"

    monkeypatch.setattr(pull_requests, "_gh", answer)
    monkeypatch.setattr(folder_git, "_require_repo", lambda path: "/repo")
    pull_requests._threads_read.clear()
    pull_requests._repositories.clear()
    return calls


def _sent(call: tuple[tuple[str, ...], str | None]) -> dict:
    """The query and variables of one ``gh api graphql``."""
    return json.loads(call[1] or "{}")


def test_the_list_has_each_pull_requests_branch_and_checks_and_goes_on(gh) -> None:
    page = pull_requests.list_open("/repo")
    (row,) = page["pulls"]
    assert (row["number"], row["branch"], row["author"]) == (7, "feature", "ann")
    assert (row["checks"]["passed"], row["checks"]["failed_count"]) == (1, 1)
    assert (page["repository"], page["total"], page["after"]) == ("o/r", 60, "p2")
    assert _sent(gh[-1])["variables"] == {"owner": "o", "name": "r", "first": 50, "after": None}
    assert pull_requests.list_open("/repo", after="p2")["after"] is None
    assert _sent(gh[-1])["variables"]["after"] == "p2"


def test_checks_past_the_first_hundred_are_counted_and_known_as_required(gh, monkeypatch) -> None:
    """GitHub gives a hundred checks at a time; the failing one is number 201."""
    names = [f"build ({n})" for n in range(200)] + ["last"]
    view = [{"__typename": "CheckRun", "name": name, "status": "COMPLETED",
             "conclusion": "FAILURE" if name == "last" else "SUCCESS", "detailsUrl": "d"} for name in names]

    def page(start):
        return {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {
            "pageInfo": {"hasNextPage": start + 100 < len(view), "endCursor": f"at {start + 100}"},
            "nodes": [{**row, "isRequired": row["name"] == "last"} for row in view[start:start + 100]]}}}}]}
    answered = pull_requests._gh
    more = []

    def answer(root, *args, stdin=None, timeout=0):
        query = json.loads(stdin)["query"] if stdin else ""
        if "MoreChecks" not in query:
            return answered(root, *args, stdin=stdin, timeout=timeout)
        more.append(query)
        start = next(start for start in (100, 200) if f'"at {start}"' in query)
        return json.dumps({"data": {"repository": {"p7": {"commits": page(start)}}}})
    monkeypatch.setattr(pull_requests, "_gh", answer)
    monkeypatch.setitem(ROW, "commits", page(0))
    monkeypatch.setitem(THREADS["data"]["repository"]["pullRequest"], "commits", page(0))
    monkeypatch.setitem(VIEW, "statusCheckRollup", view)
    (row,) = pull_requests.list_open("/repo")["pulls"]
    assert (row["checks"]["total"], row["checks"]["passed"], row["checks"]["failed_count"]) == (201, 200, 1)
    assert row["checks"]["failed"] == [{"name": "last", "url": "d"}] and len(more) == 2
    checks = pull_requests.read("/repo", 7)["checks"]
    assert [check["name"] for check in checks if check["required"]] == ["last"]


@pytest.mark.parametrize("origin, head, cross, own", [
    ("o", "o", False, True), ("o", "stranger", True, False),
    # A checkout of the person's own fork: its pull request comes from there, not from the repository asked.
    ("Me", "me", True, True), ("me", "o", False, False),
    (None, "o", False, True), (None, "stranger", True, False), ("o", None, True, False),
])
def test_a_branch_of_another_fork_is_not_the_folders(gh, monkeypatch, origin, head, cross, own) -> None:
    monkeypatch.setattr(folder_git, "_push_owner", lambda root: origin)
    monkeypatch.setitem(ROW, "isCrossRepository", cross)
    monkeypatch.setitem(ROW, "headRepositoryOwner", {"login": head} if head else None)
    assert pull_requests.list_open("/repo")["pulls"][0]["in_origin"] is own
    assert "headRepositoryOwner" in _sent(gh[-1])["query"]


@pytest.mark.parametrize("which, words, terms", [
    ("mine", "", "repo:o/r is:pr is:open author:@me sort:updated-desc"),
    ("review", "", "repo:o/r is:pr is:open review-requested:@me sort:updated-desc"),
    ("all", "fix login", 'repo:o/r is:pr is:open in:title "fix login" sort:updated-desc'),
    ("closed", "", "repo:o/r is:pr is:closed sort:updated-desc"),
    ("mine", '" repo:x/y', 'repo:o/r is:pr is:open author:@me in:title "repo:x/y" sort:updated-desc'),
])
def test_the_filter_stays_in_this_repository(gh, which, words, terms) -> None:
    pull_requests.list_open("/repo", which=which, words=words)
    assert _sent(gh[-1])["variables"]["q"] == terms


def test_another_filter_is_refused(gh) -> None:
    with pytest.raises(folder_git.FolderGitError):
        pull_requests.list_open("/repo", which="author:bob")
    assert gh == []


def test_one_pull_request_is_read_with_threads_and_merge_methods(gh) -> None:
    pull = pull_requests.read("/repo", 7, threads=1)
    assert pull["body"] == "text"
    assert [(row["author"], row["review"]) for row in pull["comments"]] == [("cat", "APPROVED"), ("bob", None)]
    assert (pull["merge_methods"], pull["merge_method"]) == (["squash", "rebase"], "rebase")
    assert pull["can_merge"] and pull["auto_merge_allowed"] and not pull["auto_merge"]
    (thread,) = pull["threads"]
    assert (thread["id"], thread["line"], thread["can_resolve"], thread["diff"]) == ("T1", 4, True, "@@\n+x")
    assert (pull["threads_left_out"], thread["comments_left_out"]) == (2, 2)
    assert {row["name"]: (row["outcome"], row["required"]) for row in pull["checks"]} == {
        "lint": ("failed", True), "ci": ("passed", False)}
    assert (pull["merge_queue"], pull["queue"]) == (True, {"position": 2, "state": "QUEUED"})
    assert pull["can_update_branch"] and pull["can_edit"] and not pull["own"] and not pull["archived"]


def test_earlier_review_threads_are_read_when_asked_for(gh) -> None:
    pull = pull_requests.read("/repo", 7, threads=101)
    assert [row["id"] for row in pull["threads"]] == ["T-1", "T0", "T1"]
    assert pull["threads_left_out"] == 0
    assert _sent(gh[-1])["variables"]["before"] == "c1"


def test_a_review_names_the_commit_the_person_saw(gh) -> None:
    assert pull_requests.review("/repo", 7, verdict="approve", head=HEAD) == {"review": "APPROVED"}
    assert _sent(gh[-1])["variables"] == {"pull": "PR_7", "commit": HEAD, "event": "APPROVE", "body": None, "threads": []}
    gh.clear()
    for verdict, head, body in (("dismiss", HEAD, "x"), ("request_changes", HEAD, " "), ("approve", "main", "")):
        with pytest.raises(folder_git.FolderGitError):
            pull_requests.review("/repo", 7, verdict=verdict, head=head, body=body)
    assert not any("mutation" in (stdin or "") for _args, stdin in gh)


def test_a_review_takes_comments_on_lines_with_it(gh) -> None:
    lines = [{"path": "a.py", "line": 4, "side": "new", "body": " rename "}, {"path": "a.py", "line": 2, "side": "old", "body": "why?"}]
    pull_requests.review("/repo", 7, verdict="comment", head=HEAD, lines=lines)
    sent = _sent(gh[-1])["variables"]
    assert (sent["event"], sent["body"]) == ("COMMENT", None)
    assert sent["threads"] == [{"path": "a.py", "line": 4, "side": "RIGHT", "body": "rename"},
                               {"path": "a.py", "line": 2, "side": "LEFT", "body": "why?"}]
    gh.clear()
    for verdict, given in (("comment", []), ("request_changes", lines), ("comment", [{**lines[0], "line": "4"}]),
                           ("comment", [{**lines[0], "body": " "}]), ("comment", lines * 51)):
        with pytest.raises(folder_git.FolderGitError):
            pull_requests.review("/repo", 7, verdict=verdict, head=HEAD, lines=given)
    assert gh == []


def test_the_changed_files_come_a_page_at_a_time_with_the_commit_they_are_of(gh, monkeypatch) -> None:
    monkeypatch.setitem(VIEW, "changedFiles", 5)
    monkeypatch.setattr(pull_requests, "_FILES_PAGE", 2)
    page = pull_requests.changes("/repo", 7, page=2)
    assert gh[-1][0] == ("api", "--hostname", "github.com", "repos/o/r/pulls/7/files?per_page=2&page=2")
    assert (page["head"], page["total"], page["next"]) == (HEAD, 5, 3)
    renamed, picture = page["files"]
    assert (renamed["path"], renamed["old_path"], renamed["op"], renamed["added"]) == ("b.py", "a.py", "rename", 1)
    assert renamed["diff"].startswith("@@") and (picture["op"], picture["diff"]) == ("add", None)
    assert pull_requests.changes("/repo", 7, page=3)["next"] is None


def test_title_and_text_are_changed_only_from_what_the_person_saw(gh) -> None:
    before = {"title": "T", "body": VIEW["body"]}
    assert pull_requests.read("/repo", 7)["body_source"] == VIEW["body"], "with the marker a bot looks for"
    assert pull_requests.edit("/repo", 7, title=" New\ntitle ", body=VIEW["body"], before=before) == {"changed": ["title"]}
    assert _sent(gh[-1])["variables"] == {"input": {"pullRequestId": "PR_7", "title": "New title"}}
    gh.clear()
    assert pull_requests.edit("/repo", 7, title="T", body=VIEW["body"], before=before) == {"changed": []}
    with pytest.raises(folder_git.FolderGitError) as refused:
        pull_requests.edit("/repo", 7, title="T", body="mine", before={**before, "body": "older"})
    assert refused.value.code == "text_moved"
    with pytest.raises(folder_git.FolderGitError):
        pull_requests.edit("/repo", 7, title=" ", body="x", before=before)
    assert not any("mutation" in (stdin or "") for _args, stdin in gh)


def test_a_pull_request_is_closed_and_reopened(gh) -> None:
    assert pull_requests.read("/repo", 7)["can_close"] is True
    gh.clear()
    assert pull_requests.set_open("/repo", 7, to_open=False) == {"state": "OPEN"}, "the state GitHub gives afterwards"
    assert gh[0][0] == ("pr", "close", "7")
    gh.clear()
    pull_requests.set_open("/repo", 7, to_open=True)
    assert gh[0][0] == ("pr", "reopen", "7")
    gh.clear()
    with pytest.raises(folder_git.FolderGitError):
        pull_requests.set_open("/repo", 7, to_open=None)
    assert gh == []


def test_a_draft_is_marked_ready_and_turned_back(gh) -> None:
    assert pull_requests.set_draft("/repo", 7, draft=False) == {"is_draft": False}
    assert gh[0][0] == ("pr", "ready", "7")
    gh.clear()
    pull_requests.set_draft("/repo", 7, draft=True)
    assert gh[0][0] == ("pr", "ready", "7", "--undo")


def test_the_branch_is_updated_only_from_the_commit_the_person_saw(gh) -> None:
    pull_requests.update_branch("/repo", 7, head=HEAD)
    assert _sent(gh[-1])["variables"] == {"pull": "PR_7", "commit": HEAD}
    with pytest.raises(folder_git.FolderGitError):
        pull_requests.update_branch("/repo", 7, head="")


def test_a_merge_queue_chooses_the_method_and_is_left_again(gh) -> None:
    pull_requests.merge("/repo", 7, method=None, head=HEAD, queue=True)
    assert gh[0][0] == ("pr", "merge", "7", "--match-head-commit", HEAD)
    gh.clear()
    pull_requests.merge("/repo", 7, method=None, head=None, cancel=True, queue=True)
    assert any("dequeuePullRequest" in (stdin or "") for _args, stdin in gh)


# What gh 2.106 and git wrote on this computer, or what their sources hold.
@pytest.mark.parametrize("said, code, reason", [
    ("To get started with GitHub CLI, please run:  gh auth login", 4, "gh_signed_out"),
    ("HTTP 401: Bad credentials (https://api.github.com/graphql)\nTry authenticating with:  gh auth login", 1, "gh_signed_out"),
    ('Post "https://api.github.com/graphql": proxyconnect tcp: dial tcp 127.0.0.1:9: connectex: refused', 1, "gh_offline"),
    ("error connecting to api.github.com\ncheck your internet connection", 1, "gh_offline"),
    ("fatal: unable to access 'https://github.com/o/r/': Could not resolve host: github.com", 128, "gh_offline"),
    ("GraphQL: Could not resolve to a PullRequest with the number of 999999. (repository.pullRequest)", 1, "pull_not_found"),
    ('no pull requests found for branch "x"', 1, "pull_not_found"),
    ("no git remotes found", 1, "gh_no_repository"),
    ("GraphQL: API rate limit exceeded for user ID 1.", 1, "gh_rate_limited"),
    ("HTTP 403: Resource protected by organization SAML enforcement.", 1, "gh_sso"),
    ("GraphQL: Resource not accessible by personal access token", 1, "gh_forbidden"),
    ("remote: Permission to o/r.git denied to me.\nfatal: unable to access: The requested URL returned error: 403", 128, "gh_forbidden"),
    ("X Pull request o/r#7 is not mergeable: the base branch policy prohibits the merge.", 1, "rules_unmet"),
    ("X Pull request o/r#7 is not mergeable: the merge commit cannot be cleanly created.", 1, "conflicts"),
    ("GraphQL: Head branch was modified. Review and try the merge again. (mergePullRequest)", 1, "head_moved"),
    (" ! [rejected] HEAD -> x (non-fast-forward)", 1, "push_rejected"),
    ("remote: error: GH006: Protected branch update failed", 1, "push_protected"),
    ("fatal: could not read Username for 'https://github.com': terminal prompts disabled", 128, "git_signed_out"),
    ("something else", 1, None),
])
def test_a_refusal_names_its_reason(said, code, reason) -> None:
    assert problem_of(said, code) == reason


def test_a_refusal_leaves_out_the_hints_of_gh() -> None:
    assert refusal_text("no such thing\nhint: do that\n    more\n  - and this\nmore of it") == "no such thing\nmore of it"


def test_only_a_thread_of_this_pull_request_is_answered_or_resolved(gh) -> None:
    assert pull_requests.reply("/repo", 7, "T1", " ok ") == {"url": "r"}
    assert json.loads(gh[-1][1])["variables"] == {"thread": "T1", "body": "ok"}
    assert pull_requests.resolve("/repo", 7, "T1", resolved=True) == {"resolved": True}
    written = len(gh)
    with pytest.raises(folder_git.FolderGitError, match="no such review thread"):
        pull_requests.reply("/repo", 7, "elsewhere", "ok")
    assert not any("mutation" in (stdin or "") for _args, stdin in gh[written:])


def test_a_comment_goes_through_stdin_and_is_not_empty(gh) -> None:
    pull_requests.comment("/repo", 7, "long text")
    assert gh[-1] == (("pr", "comment", "7", "--body-file", "-"), "long text")
    with pytest.raises(folder_git.FolderGitError):
        pull_requests.comment("/repo", 7, "  ")


def test_the_merge_names_the_commit_the_person_saw(gh) -> None:
    pull_requests.merge("/repo", 7, method="squash", head=HEAD)
    assert gh[0][0] == ("pr", "merge", "7", "--squash", "--match-head-commit", HEAD)
    gh.clear()
    pull_requests.merge("/repo", 7, method="rebase", head=HEAD, when_ready=True)
    assert gh[0][0][-1] == "--auto"
    gh.clear()
    pull_requests.merge("/repo", 7, method=None, head=None, cancel=True)
    assert gh[0][0] == ("pr", "merge", "7", "--disable-auto")
    for method, head in (("--admin", HEAD), ("squash", ""), ("squash", "--admin")):
        with pytest.raises(folder_git.FolderGitError):
            pull_requests.merge("/repo", 7, method=method, head=head)


@pytest.mark.parametrize("number", [None, 0, -1, True, "7", "https://github.com/x/y/pull/1"])
def test_a_pull_request_is_named_by_its_number(gh, number) -> None:
    with pytest.raises(folder_git.FolderGitError):
        pull_requests.read("/repo", number)
    assert gh == []


def test_every_reply_echoes_its_request(gh, monkeypatch) -> None:
    from openprogram.interfaces.server.websocket_actions import pull_requests as actions

    sent: list[dict] = []

    async def send_text(raw: str) -> None:
        sent.append(json.loads(raw))

    async def ask(cmd: dict) -> dict:
        await actions.ACTIONS[cmd["action"]](SimpleNamespace(send_text=send_text), cmd)
        return sent.pop()

    listed = asyncio.run(ask({"action": "git_pull_requests", "path": "/repo", "request_id": "1"}))
    assert listed["type"] == "git_pull_requests"
    assert (listed["data"]["ok"], listed["data"]["request_id"], len(listed["data"]["pulls"])) == (True, "1", 1)
    assert listed["data"]["pulls"][0]["repair"] is None and listed["data"]["after"] == "p2"
    refused = asyncio.run(ask({
        "action": "git_pull_request_merge", "path": "/repo", "number": 7, "request_id": "2", "method": "x"}))
    assert refused["data"]["ok"] is False and refused["data"]["error"]
