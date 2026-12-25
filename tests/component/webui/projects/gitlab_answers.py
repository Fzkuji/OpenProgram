"""A GitLab server's answers for the merge request tests, in the form of GitLab's API v4."""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import parse_qsl, urlsplit

ADDRESS = "https://git.example.com/gitlab"
WEB = f"{ADDRESS}/group/sub/proj"
HEAD = "a" * 40
BASE = "b" * 40
ANN = {"id": 1, "username": "ann"}
BOB = {"id": 2, "username": "bob"}
DIFF = "@@ -1,3 +1,3 @@\n one\n-two\n+TWO\n three\n"

PROJECT: dict[str, Any] = {
    "id": 7, "path_with_namespace": "group/sub/proj", "web_url": WEB, "default_branch": "main", "merge_method": "ff",
    "squash_option": "default_on", "only_allow_merge_if_pipeline_succeeds": True, "archived": False,
    "permissions": {"project_access": None, "group_access": {"access_level": 40}}, "merge_requests_access_level": "enabled",
}
PIPELINE = {"id": 99, "project_id": 7, "sha": HEAD, "status": "failed", "web_url": f"{WEB}/-/pipelines/99"}
MERGE_REQUEST: dict[str, Any] = {
    "id": 1000, "iid": 12, "project_id": 7, "source_project_id": 7, "target_project_id": 7, "title": "Draft: Add a thing",
    "description": "text<!-- bot marker -->", "state": "opened", "draft": True, "web_url": f"{WEB}/-/merge_requests/12",
    "author": ANN, "source_branch": "feature", "target_branch": "main", "sha": HEAD, "changes_count": "2",
    "updated_at": "2026-01-03T00:00:00Z", "detailed_merge_status": "ci_must_pass", "has_conflicts": False,
    "diff_refs": {"base_sha": BASE, "start_sha": BASE, "head_sha": HEAD}, "head_pipeline": PIPELINE,
    "merge_when_pipeline_succeeds": False, "diverged_commits_count": 3, "user": {"can_merge": True}, "squash": False,
}
JOBS = [
    {"id": 1, "name": "test", "stage": "test", "status": "failed", "allow_failure": False,
     "failure_reason": "script_failure", "web_url": f"{WEB}/-/jobs/1"},
    {"id": 2, "name": "lint", "stage": "test", "status": "failed", "allow_failure": True, "web_url": f"{WEB}/-/jobs/2"},
    {"id": 3, "name": "build", "stage": "build", "status": "success", "allow_failure": False, "web_url": f"{WEB}/-/jobs/3"},
    {"id": 4, "name": "deploy", "stage": "deploy", "status": "manual", "allow_failure": True, "web_url": f"{WEB}/-/jobs/4"},
]


def _note(number: int, body: str, author: dict[str, Any] = BOB, **more: Any) -> dict[str, Any]:
    return {"id": number, "body": body, "author": author, "created_at": f"2026-01-0{number}T00:00:00Z", "system": False,
            "resolvable": False, **more}


POSITION = {"new_path": "a.txt", "old_path": "a.txt", "new_line": 2, "old_line": None, "head_sha": HEAD}
DISCUSSIONS = [
    {"id": "d" * 40, "individual_note": False, "notes": [
        _note(1, "why?", resolvable=True, resolved=False, position=POSITION),
        _note(2, "because", ANN, resolvable=True, resolved=False)]},
    {"id": "e" * 40, "individual_note": True, "notes": [_note(3, "looks nice")]},
    {"id": "f" * 40, "individual_note": True, "notes": [_note(4, "approved this merge request", system=True)]},
    {"id": "9" * 40, "individual_note": True, "notes": [_note(5, "added 1 commit", system=True)]},
    {"id": "8" * 40, "individual_note": False, "notes": [_note(6, "whole", resolvable=True, resolved=True)]},
]
VERSION = {"id": 5, "head_commit_sha": HEAD, "base_commit_sha": BASE, "start_commit_sha": BASE}
DIFFS = [{"old_path": "a.txt", "new_path": "a.txt", "diff": DIFF, "new_file": False, "renamed_file": False, "deleted_file": False},
         {"old_path": "logo.png", "new_path": "logo.png", "diff": "", "new_file": True, "renamed_file": False, "deleted_file": False}]


class Server:
    """Answers what is asked from ``routes``; ``asked`` has each request."""

    def __init__(self, token: str = "glpat-good") -> None:
        self.token = token
        self.asked: list[dict[str, Any]] = []
        project, one = "projects/group%2Fsub%2Fproj", "projects/7/merge_requests/12"
        self.routes: dict[tuple[str, str], Any] = {
            ("GET", "user"): ANN,
            ("GET", "personal_access_tokens/self"): {"scopes": ["api"], "expires_at": "2027-01-01"},
            ("GET", project): PROJECT,
            ("GET", "projects/7/merge_requests"): [MERGE_REQUEST],
            ("GET", one): MERGE_REQUEST,
            ("GET", f"{one}/discussions"): DISCUSSIONS,
            ("GET", f"{one}/versions"): [VERSION],
            ("GET", f"{one}/versions/5"): {**VERSION, "diffs": DIFFS},
            ("GET", f"{one}/diffs"): DIFFS,
            ("GET", f"{one}/approvals"): {"approvals_left": 1, "approved_by": [{"user": BOB}]},
            ("GET", f"{one}/reviewers"): [{"user": BOB, "state": "reviewed"}],
            ("GET", "projects/7/pipelines/99/jobs"): JOBS,
            ("GET", "projects/7/pipelines/99/bridges"): [],
            ("POST", "graphql"): self.graphql,
        }

    def graphql(self, sent: dict[str, Any]) -> Any:
        if "diffStatsSummary" in sent["query"]:
            return {"data": {"project": {"mergeRequest": {"diffStatsSummary": {"additions": 1, "deletions": 1, "fileCount": 2}}}}}
        if "mergeRequestRequestChanges" in sent["query"]:
            return {"data": {"mergeRequestRequestChanges": {"errors": []}}}
        return {"data": {"project": {"mergeRequests": {"nodes": [{
            "iid": "12", "approvedBy": {"nodes": [{"username": "bob"}]},
            "headPipeline": {"status": "RUNNING", "path": "/gitlab/group/sub/proj/-/pipelines/99"}}]}}}}

    def __call__(self, method: str, url: str, headers: dict[str, str], body: bytes | None, *,
                 certificate: str | None, timeout: float) -> tuple[int, dict[str, str], bytes]:
        parts = urlsplit(url)
        assert url.startswith(f"{ADDRESS}/api/"), url
        path = parts.path.split("/api/")[1].removeprefix("v4/")
        sent = json.loads(body) if body else None
        self.asked.append({"method": method, "path": path, "query": dict(parse_qsl(parts.query)), "body": sent,
                           "certificate": certificate})
        given = headers.get("Authorization", "")
        if given and given != f"Bearer {self.token}":
            return 401, {}, b'{"error":"invalid_token","error_description":"Token was revoked. You have to re-authorize from the user."}'
        if not given:
            return 404, {}, b'{"message":"404 Project Not Found"}'
        found = self.routes.get((method, path), (404, {"message": "404 Not found"}))
        if callable(found):
            found = found(sent)
        status, data = found if isinstance(found, tuple) else (200, found)
        return status, {"content-type": "application/json"}, data if isinstance(data, bytes) else json.dumps(data).encode()

    def wrote(self) -> list[tuple[str, str, Any]]:
        """What was changed: method, path and body, without the questions GraphQL is asked."""
        return [(row["method"], row["path"].removeprefix("projects/7/merge_requests/12/"), row["body"]) for row in self.asked
                if row["method"] != "GET" and not (row["path"] == "graphql" and "mutation" not in row["body"]["query"])]
