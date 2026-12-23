"""The pull request window's reads and writes, with ``gh`` replaced."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from openprogram.state.worktree import folder_git, pull_requests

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
    "viewerDefaultMergeMethod": "REBASE", "viewerPermission": "WRITE",
    "pullRequest": {"reviewThreads": {"totalCount": 3, "nodes": [{
        "id": "T1", "isResolved": False, "isOutdated": False, "path": "a.py", "line": 4, "originalLine": 4,
        "viewerCanReply": True, "viewerCanResolve": True, "viewerCanUnresolve": False,
        "comments": {"nodes": [{"author": None, "body": "why?", "createdAt": None, "url": "c", "diffHunk": "@@\n+x"}]},
    }]}},
}}}


@pytest.fixture()
def gh(monkeypatch):
    """Records what ``gh`` is asked, and answers from the fixtures above."""
    calls: list[tuple[tuple[str, ...], str | None]] = []

    def answer(root, *args, stdin=None, timeout=0):
        calls.append((args, stdin))
        if args[:2] == ("pr", "view"):
            return json.dumps(VIEW)
        if args[:2] == ("pr", "list"):
            return json.dumps([{**VIEW, "updatedAt": "x"}])
        if args[:2] == ("api", "graphql"):
            query = json.loads(stdin)["query"]
            if "resolveReviewThread" in query:
                return json.dumps({"data": {"resolveReviewThread": {"thread": {"isResolved": True}}}})
            if "addPullRequestReviewThreadReply" in query:
                return json.dumps({"data": {"addPullRequestReviewThreadReply": {"comment": {"url": "r"}}}})
            return json.dumps(THREADS)
        return "https://github.com/o/r/pull/7#c\n"

    monkeypatch.setattr(pull_requests, "_gh", answer)
    monkeypatch.setattr(folder_git, "_require_repo", lambda path: "/repo")
    pull_requests._threads_read.clear()
    return calls


def test_the_list_has_each_pull_requests_branch_and_checks(gh) -> None:
    (row,) = pull_requests.list_open("/repo")
    assert (row["number"], row["branch"], row["author"]) == (7, "feature", "ann")
    assert (row["checks"]["passed"], row["checks"]["failed_count"]) == (1, 1)


def test_one_pull_request_is_read_with_threads_and_merge_methods(gh) -> None:
    pull = pull_requests.read("/repo", 7)
    assert pull["body"] == "text"
    assert [(row["author"], row["review"]) for row in pull["comments"]] == [("cat", "APPROVED"), ("bob", None)]
    assert (pull["merge_methods"], pull["merge_method"]) == (["squash", "rebase"], "rebase")
    assert pull["can_merge"] and pull["auto_merge_allowed"] and not pull["auto_merge"]
    (thread,) = pull["threads"]
    assert (thread["id"], thread["line"], thread["can_resolve"], thread["diff"]) == ("T1", 4, True, "@@\n+x")
    assert pull["threads_left_out"] == 2
    assert {row["name"]: row["outcome"] for row in pull["checks"]} == {"lint": "failed", "ci": "passed"}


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
    refused = asyncio.run(ask({
        "action": "git_pull_request_merge", "path": "/repo", "number": 7, "request_id": "2", "method": "x"}))
    assert refused["data"]["ok"] is False and refused["data"]["error"]
