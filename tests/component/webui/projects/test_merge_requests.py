"""Merge requests of a GitLab server in the pull request window, with the server's answers recorded."""
from __future__ import annotations

import copy
import ssl
import subprocess

import pytest

from openprogram.operations import git_hosting, pull_request_command
from openprogram.state.facts import host as host_facts
from openprogram.state.worktree import folder_git, git_hosts, gitlab_api, merge_requests, pull_requests
from openprogram.state.worktree.folder_git import FolderGitError

from .gitlab_answers import ADDRESS, ANN, BOB, HEAD, JOBS, MERGE_REQUEST, PROJECT, WEB, Server

REMOTE = "git@git.example.com:group/sub/proj.git"


def _git(folder, *args: str) -> str:
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=a", "-c", "user.email=a@b", *args], check=True,
                          capture_output=True, text=True).stdout


@pytest.fixture()
def server(monkeypatch, tmp_path):
    """The recorded server, asked for every request."""
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr("openprogram.state.user.config.get_config_path", lambda: tmp_path / "state" / "config.json")
    monkeypatch.setattr("openprogram.state.secrets.vault.get_state_dir", lambda: tmp_path / "state")
    from openprogram.state.secrets.vault import reset_secret_vault

    reset_secret_vault()
    (tmp_path / "state").mkdir()
    found = Server()
    monkeypatch.setattr(host_facts, "git_host_request", found)
    monkeypatch.setattr(gitlab_api, "which_glab", lambda: None)
    monkeypatch.setattr(git_hosts, "glab_config", dict)
    monkeypatch.setattr(merge_requests.time, "sleep", lambda seconds: None)
    gitlab_api.forget_answers()
    yield found
    gitlab_api.forget_answers()
    reset_secret_vault()


@pytest.fixture()
def folder(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-b", "main")
    (root / "a.txt").write_text("one\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "first")
    _git(root, "remote", "add", "origin", REMOTE)
    _git(root, "switch", "-c", "feature")
    return str(root)


@pytest.fixture()
def signed_in(server):
    git_hosts.add_server(ADDRESS)
    git_hosting.sign_in(ADDRESS, "glpat-good")
    server.asked.clear()
    return server


def test_a_merge_request_is_read_in_the_form_of_a_pull_request(signed_in, folder) -> None:
    pull = pull_requests.read(folder, 12)
    assert (pull["number"], pull["title"], pull["is_draft"], pull["state"]) == (12, "Add a thing", True, "OPEN")
    assert (pull["body"], pull["body_source"]) == ("text", "text<!-- bot marker -->")
    assert pull["host"] == {"kind": "gitlab", "name": "GitLab", "host": "git.example.com", "address": ADDRESS, "url": WEB}
    assert [(row["name"], row["outcome"], row["conclusion"], row["required"]) for row in pull["checks"]] == [
        ("test", "failed", "FAILURE", True), ("lint", "passed", "NEUTRAL", False),
        ("build", "passed", "SUCCESS", True), ("deploy", "passed", "SKIPPED", False)]
    assert (pull["blocker"], pull["merge_state"], pull["approvals_left"], pull["review_decision"]) == (
        "ci_must_pass", "BLOCKED", 1, "REVIEW_REQUIRED")
    assert (pull["additions"], pull["deletions"], pull["files"]) == (1, 1, 2)
    assert (pull["merge_methods"], pull["merge_method"], pull["merge_style"]) == (["merge", "squash"], "squash", "ff")
    assert pull["own"] and pull["can_edit"] and pull["can_close"] and pull["can_update_branch"] and pull["can_merge"]
    on_line, general = pull["threads"]
    assert (on_line["path"], on_line["line"], on_line["resolved"], on_line["can_resolve"]) == ("a.txt", 2, False, True)
    assert on_line["diff"] == " one\n-two\n+TWO"
    assert [note["body"] for note in on_line["comments"]] == ["why?", "because"]
    assert (general["path"], general["resolved"]) == ("", True)
    assert [(row["author"], row["body"], row["review"]) for row in pull["comments"]] == [
        ("bob", "looks nice", None), ("bob", "", "APPROVED")]


def test_the_list_has_pipelines_and_marks_the_folders_own_branch(signed_in, folder) -> None:
    page = pull_requests.list_open(folder)
    (row,) = page["pulls"]
    assert (row["number"], row["branch"], row["in_origin"], row["checks"]["pending"]) == (12, "feature", True, 1)
    assert (page["repository"], page["after"], page["total"]) == ("group/sub/proj", None, None)
    pull_requests.list_open(folder, which="mine", words="a  thing")
    asked = [row["query"] for row in signed_in.asked if row["path"] == "projects/7/merge_requests"][-1]
    assert (asked["author_id"], asked["search"], asked["in"], asked["state"]) == ("1", "a thing", "title", "opened")


def test_closed_and_merged_ones_are_one_list_without_the_open_ones(signed_in, folder) -> None:
    rows = [{**MERGE_REQUEST, "iid": number, "state": state} for number, state in ((1, "opened"), (2, "merged"), (3, "closed"))]
    signed_in.routes["GET", "projects/7/merge_requests"] = rows
    assert [(row["number"], row["state"]) for row in pull_requests.list_open(folder, which="closed")["pulls"]] == [
        (2, "MERGED"), (3, "CLOSED")]


def test_a_list_without_graphql_only_lacks_the_pipelines(signed_in, folder) -> None:
    signed_in.routes["POST", "graphql"] = {"errors": [{"message": "Field 'approvedBy' doesn't exist"}]}
    (row,) = pull_requests.list_open(folder)["pulls"]
    assert (row["title"], row["checks"]) == ("Add a thing", None)
    assert pull_requests.read(folder, 12)["additions"] is None


def test_the_branchs_own_merge_request_with_its_checks(signed_in, folder) -> None:
    found = folder_git.open_pull_request(folder, "feature")
    assert (found["number"], found["state"], found["isDraft"], found["checks"]["failed_count"]) == (12, "OPEN", True, 1)
    status = folder_git.folder_status(folder, include_branches=True)
    assert (status["host"]["kind"], status["gh_available"]) == ("gitlab", True)


def test_a_fork_sends_its_merge_requests_to_the_project_it_was_forked_from(signed_in, folder) -> None:
    own = {**PROJECT, "id": 8, "forked_from_project": {"id": 7}}
    signed_in.routes["GET", "projects/group%2Fsub%2Fproj"] = own
    signed_in.routes["GET", "projects/7"] = PROJECT
    signed_in.routes["POST", "projects/8/merge_requests"] = {"iid": 13, "web_url": f"{WEB}/-/merge_requests/13"}
    gitlab_api.forget_answers()
    place = git_hosts.of_folder(folder)
    made = merge_requests.open_from_branch(place, folder, "feature", base="main", title="T", body="B", draft=True)
    assert made == {"url": f"{WEB}/-/merge_requests/13", "number": 13, "existing": False}
    _method, _path, sent = signed_in.wrote()[-1]
    assert (sent["title"], sent["target_project_id"], sent["source_branch"]) == ("Draft: T", 7, "feature")
    signed_in.routes["GET", "projects/group%2Fsub%2Fproj"] = {**own, "mr_default_target_self": True}
    gitlab_api.forget_answers()
    assert merge_requests._target(place)["id"] == 8


def test_a_fork_fetches_a_merge_request_from_the_project_it_goes_to(signed_in, folder, monkeypatch) -> None:
    from openprogram.state.worktree import pull_request_reference

    ran = []
    monkeypatch.setattr(pull_request_reference, "_run_git", lambda *args, cwd: ran.append(args) or (0, "", ""))
    pull_request_reference.fetch_pr_branch(12, source_repo=folder, local_branch="review")
    assert (ran[-1], pull_requests.read(folder, 12)["upstream"]) == (("fetch", "origin", "merge-requests/12/head:review"), None)
    above = {**PROJECT, "id": 3, "ssh_url_to_repo": "git@git.example.com:group/above.git", "http_url_to_repo": f"{ADDRESS}/group/above.git"}
    signed_in.routes["GET", "projects/group%2Fsub%2Fproj"] = {**PROJECT, "forked_from_project": {"id": 3}}
    signed_in.routes["GET", "projects/3"] = above
    gitlab_api.forget_answers()
    pull_request_reference.fetch_pr_branch(12, source_repo=folder, local_branch="review")
    assert ran[-1][1] == above["ssh_url_to_repo"]
    _git(folder, "remote", "set-url", "origin", f"{WEB}.git")
    pull_request_reference.fetch_pr_branch(12, source_repo=folder, local_branch="review")
    assert ran[-1][1] == above["http_url_to_repo"]
    # Git would run a program for such an address.
    signed_in.routes["GET", "projects/3"] = {**above, "http_url_to_repo": "ext::sh -c id"}
    gitlab_api.forget_answers()
    assert merge_requests.upstream(git_hosts.of_folder(folder), folder) is None
    _git(folder, "remote", "set-url", "origin", "git@bitbucket.org:t/r.git")
    with pytest.raises(pull_request_reference.PrRefError, match="Bitbucket are not supported"):
        pull_request_reference.fetch_pr_branch(12, source_repo=folder, local_branch="review")


def test_the_pipeline_of_the_commit_before_says_nothing_about_a_new_one(signed_in, folder) -> None:
    one = "projects/7/merge_requests/12"
    old = {**MERGE_REQUEST["head_pipeline"], "sha": "c" * 40}
    signed_in.routes["GET", one] = {**MERGE_REQUEST, "head_pipeline": old}
    assert pull_requests.read_checks(folder, 12)["checks"] == []
    # A pipeline of the merged result has the commit of the merge.
    signed_in.routes["GET", one] = {**MERGE_REQUEST, "head_pipeline": {**old, "ref": "refs/merge-requests/12/merge"}}
    assert pull_requests.read_checks(folder, 12)["checks"][0]["outcome"] == "failed"


def test_creating_one_that_is_there_already_names_it(signed_in, folder) -> None:
    signed_in.routes["POST", "projects/7/merge_requests"] = (409, {"message": ["Another open merge request already exists: !12"]})
    made = merge_requests.open_from_branch(git_hosts.of_folder(folder), folder, "feature", base="main")
    assert (made["number"], made["existing"]) == (12, True)


def test_a_review_goes_out_verdict_first_and_says_how_far_it_came(signed_in, folder) -> None:
    signed_in.routes.update({("POST", "projects/7/merge_requests/12/approve"): {}, ("POST", "projects/7/merge_requests/12/notes"): {"id": 50}})
    taken = []

    def discussion(sent):
        taken.append(sent["position"])
        return {} if len(taken) < 3 else (403, {"message": "403 Forbidden"})

    signed_in.routes["POST", "projects/7/merge_requests/12/discussions"] = discussion
    lines = [{"path": "a.txt", "line": 2, "side": "new", "body": "x"}, {"path": "a.txt", "line": 3, "side": "new", "body": "y"}]
    assert pull_requests.review(folder, 12, verdict="approve", head=HEAD, body="fine", lines=lines) == {"review": "APPROVED", "sent": 2}
    assert [path for _method, path, _body in signed_in.wrote()] == ["approve", "discussions", "discussions", "notes"]
    assert (taken[0]["new_line"], taken[0].get("old_line")) == (2, None)
    # A line that did not change has a number on both sides.
    assert (taken[1]["old_line"], taken[1]["new_line"]) == (3, 3)
    found = pull_requests.review(folder, 12, verdict="request_changes", head=HEAD, body="no", lines=lines)
    assert (found["sent"], found["problem"]["code"]) == (0, "gl_forbidden")
    with pytest.raises(FolderGitError, match="not in the changes"):
        pull_requests.review(folder, 12, verdict="comment", head=HEAD, lines=[{**lines[0], "line": 99}])


def test_an_approval_is_not_given_twice_and_can_be_taken_back(signed_in, folder) -> None:
    signed_in.routes["GET", "projects/7/merge_requests/12/approvals"] = {"approved_by": [{"user": ANN}]}
    assert pull_requests.read(folder, 12)["approved_by_you"] is True
    assert pull_requests.review(folder, 12, verdict="approve", head=HEAD)["review"] == "APPROVED"
    assert signed_in.wrote() == []
    signed_in.routes["POST", "projects/7/merge_requests/12/unapprove"] = {}
    assert pull_requests.review(folder, 12, verdict="unapprove", head=HEAD)["review"] == "UNAPPROVED"


def test_the_draft_prefix_is_kept_through_an_edit_and_taken_off_when_ready(signed_in, folder) -> None:
    signed_in.routes["PUT", "projects/7/merge_requests/12"] = MERGE_REQUEST
    before = {"title": "Add a thing", "body": "text<!-- bot marker -->"}
    assert pull_requests.edit(folder, 12, title="Add two", body=before["body"], before=before) == {"changed": ["title"]}
    assert signed_in.wrote()[-1][2] == {"title": "Draft: Add two"}
    pull_requests.set_draft(folder, 12, draft=False)
    assert signed_in.wrote()[-1][2] == {"title": "Add a thing"}
    with pytest.raises(FolderGitError) as moved:
        pull_requests.edit(folder, 12, title="x", body="", before={"title": "other", "body": ""})
    assert moved.value.code == "text_moved"


@pytest.mark.parametrize("status,when_ready,code", [
    (405, False, "rules_unmet"), (405, True, "auto_merge_off"), (409, False, "head_moved"), (422, False, "conflicts"),
    (401, False, "gl_forbidden")])
def test_a_refused_merge_says_why(signed_in, folder, status, when_ready, code) -> None:
    signed_in.routes["PUT", "projects/7/merge_requests/12/merge"] = (status, {"message": "no"})
    with pytest.raises(FolderGitError) as refused:
        pull_requests.merge(folder, 12, method="squash", head=HEAD, when_ready=when_ready)
    assert (refused.value.code, refused.value.host["host"]) == (code, "git.example.com")
    sent = signed_in.wrote()[-1][2]
    assert (sent["sha"], sent["squash"], sent.get("auto_merge")) == (HEAD, True, True if when_ready else None)


def test_a_merge_train_is_entered_and_left(signed_in, folder) -> None:
    signed_in.routes["GET", "projects/group%2Fsub%2Fproj"] = {**PROJECT, "merge_trains_enabled": True}
    gitlab_api.forget_answers()
    signed_in.routes["POST", "projects/7/merge_trains/merge_requests/12"] = []
    pull_requests.merge(folder, 12, method="squash", head=HEAD, queue=True)
    assert signed_in.wrote()[-1][1].endswith("merge_trains/merge_requests/12")
    signed_in.routes["GET", "projects/7/merge_trains/merge_requests/12"] = {"status": "fresh"}
    signed_in.routes["GET", "projects/7/merge_trains/main"] = [{"merge_request": {"iid": 3}}, {"merge_request": {"iid": 12}}]
    assert pull_requests.read(folder, 12)["queue"] == {"position": 2, "state": "FRESH"}
    signed_in.routes["POST", "projects/7/merge_requests/12/cancel_merge_when_pipeline_succeeds"] = {}
    pull_requests.merge(folder, 12, method="squash", head=HEAD, cancel=True, queue=True)
    assert signed_in.wrote()[-1][1] == "cancel_merge_when_pipeline_succeeds"


def test_a_rebase_is_waited_for_and_its_conflict_is_told(signed_in, folder) -> None:
    signed_in.routes["PUT", "projects/7/merge_requests/12/rebase"] = {"rebase_in_progress": True}
    states = iter([MERGE_REQUEST, {**MERGE_REQUEST, "rebase_in_progress": True}, MERGE_REQUEST])
    signed_in.routes["GET", "projects/7/merge_requests/12"] = lambda _sent: next(states)
    assert pull_requests.update_branch(folder, 12, head=HEAD) == {"updated": True}
    failed = iter([MERGE_REQUEST, {**MERGE_REQUEST, "merge_error": "Rebase failed: conflicts"}])
    signed_in.routes["GET", "projects/7/merge_requests/12"] = lambda _sent: next(failed)
    with pytest.raises(FolderGitError) as refused:
        pull_requests.update_branch(folder, 12, head=HEAD)
    assert refused.value.code == "conflicts"


def test_without_a_sign_in_the_person_is_asked_for_one(server, folder) -> None:
    git_hosts.add_server(ADDRESS)
    with pytest.raises(FolderGitError) as refused:
        pull_requests.list_open(folder)
    assert (refused.value.code, refused.value.host["address"]) == ("gl_signed_out", ADDRESS)
    with pytest.raises(FolderGitError) as refused:
        pull_requests.comment(folder, 12, "hello")
    assert refused.value.code == "gl_signed_out"


def test_an_expired_token_and_one_that_may_only_read_are_told_apart(signed_in, folder) -> None:
    signed_in.routes["POST", "projects/7/merge_requests/12/notes"] = (403, {"error": "insufficient_scope", "error_description": "more"})
    with pytest.raises(FolderGitError) as refused:
        pull_requests.comment(folder, 12, "hello")
    assert refused.value.code == "gl_scope"
    signed_in.token = "another"
    gitlab_api.forget_answers()
    with pytest.raises(FolderGitError) as refused:
        pull_requests.list_open(folder)
    assert (refused.value.code, refused.value.host["sign_in"]) == ("gl_token_refused", "token")


@pytest.mark.parametrize("error,code", [(ConnectionError("no route"), "gl_offline"),
                                        (ssl.SSLCertVerificationError("self-signed certificate"), "gl_untrusted")])
def test_no_answer_and_an_unknown_certificate(signed_in, folder, monkeypatch, error, code) -> None:
    def refuse(*_args, **_options):
        raise error

    monkeypatch.setattr(host_facts, "git_host_request", refuse)
    with pytest.raises(FolderGitError) as refused:
        pull_requests.read(folder, 12)
    assert refused.value.code == code


def test_an_address_that_sends_requests_elsewhere_is_named(signed_in, folder, monkeypatch) -> None:
    monkeypatch.setattr(host_facts, "git_host_request", lambda *args, **options: (302, {"location": "https://sso.example.com"}, b""))
    for ask in (lambda: git_hosting.add("https://old.example.com"), lambda: pull_requests.list_open(folder)):
        with pytest.raises(FolderGitError, match="sends requests on to https://sso.example.com") as refused:
            ask()
        assert refused.value.code == "gl_no_server"
    assert all("old.example.com" not in row["address"] for row in git_hosting.overview()["servers"])


def test_a_page_that_is_not_the_api_is_no_gitlab_server(server) -> None:
    server.token = ""
    server.routes["GET", "version"] = (200, b"<html>")
    with pytest.raises(FolderGitError) as refused:
        git_hosting.add(ADDRESS)
    assert refused.value.code == "gl_no_server"
    assert [row.address for row in git_hosts.servers()] == [git_hosts.GITLAB_COM]


def test_glab_is_asked_with_the_body_on_its_standard_input(server, folder, monkeypatch) -> None:
    git_hosts.add_server(ADDRESS)
    monkeypatch.setattr(gitlab_api, "which_glab", lambda: "glab")
    monkeypatch.setattr(git_hosts, "glab_config", lambda: {"git.example.com": {}})
    run, calls = folder_git._run, []

    def glab(argv, timeout, cwd=None, data=None):
        if argv[0] != "glab":
            return run(argv, timeout, cwd, data)
        calls.append((argv, data))
        said = 'HTTP/2.0 200 OK\nContent-Type: application/json\nX-Next-Page: \r\n\r\n{"id": 1, "username": "ann"}'
        return subprocess.CompletedProcess(argv, 0, said, "")

    monkeypatch.setattr(folder_git, "_run", glab)
    place = git_hosts.of_folder(folder)
    assert gitlab_api.me(place)["username"] == "ann"
    gitlab_api.call(place, "POST", "projects/7/notes", body={"body": "x"})
    assert calls[0][0][:5] == ["glab", "api", "user", "--hostname", "git.example.com"]
    assert (calls[1][0][-2:], calls[1][1]) == (["--input", "-"], '{"body": "x"}')


def test_services_that_are_not_supported_say_so_with_the_branchs_page(folder) -> None:
    for remote, page in (("git@bitbucket.org:team/repo.git", "https://bitbucket.org/team/repo/branch/feature"),
                         ("https://dev.azure.com/org/proj/_git/repo", "https://dev.azure.com/org/proj/_git/repo?version=GBfeature")):
        _git(folder, "remote", "set-url", "origin", remote)
        with pytest.raises(FolderGitError) as refused:
            pull_requests.list_open(folder)
        assert (refused.value.code, refused.value.host["url"]) == ("host_unsupported", page)


def test_an_unknown_server_is_asked_about(folder, monkeypatch) -> None:
    _git(folder, "remote", "set-url", "origin", "git@code.example.com:team/repo.git")
    monkeypatch.setattr(git_hosts, "glab_config", dict)
    monkeypatch.setattr(folder_git, "_which_gh", lambda: "gh")
    run = folder_git._run
    refused_by_gh = "none of the git remotes configured for this repository point to a known GitHub host."
    monkeypatch.setattr(folder_git, "_run", lambda argv, *args, **options: (
        subprocess.CompletedProcess(argv, 1, "", refused_by_gh) if argv[0] == "gh" else run(argv, *args, **options)))
    with pytest.raises(FolderGitError) as refused:
        pull_requests.list_open(folder)
    assert (refused.value.code, refused.value.host["host"]) == ("host_unknown", "code.example.com")
    monkeypatch.setattr(folder_git, "_which_gh", lambda: None)
    with pytest.raises(FolderGitError) as refused:
        pull_requests.list_open(folder)
    assert refused.value.code == "host_unknown", "that gh is missing says nothing about another service"


def test_nothing_is_pushed_without_a_sign_in_for_the_merge_request(server, folder, monkeypatch) -> None:
    git_hosts.add_server(ADDRESS)
    monkeypatch.setattr(folder_git, "_git", lambda *args, **options: pytest.fail(f"ran git {args}") if "push" in args else (0, "1", ""))
    with pytest.raises(FolderGitError) as refused:
        folder_git.create_pull_request(folder, base="main", title="T")
    assert refused.value.code == "gl_signed_out"


def test_a_scheduled_task_uses_the_sign_in_for_exactly_its_address(signed_in, monkeypatch) -> None:
    from openprogram.runtime.scheduler.event_sources import repository

    monkeypatch.setattr(host_facts, "git_host_request", lambda method, url, *rest, **options: signed_in(
        method, url.replace("https://code.example.com", ADDRESS), *rest, **options))
    git_hosts.add_server("https://code.example.com")
    git_hosting.sign_in("https://code.example.com", "glpat-good")
    assert repository._token({"repository": "https://code.example.com/group/proj"}) == "glpat-good"
    for other in ("http://code.example.com", "https://code.example.com:8443", "https://other.example.com",
                  ADDRESS.removesuffix("/gitlab")):
        assert repository._token({"repository": f"{other}/group/proj"}) == "", other


def test_a_scheduled_task_reads_a_server_in_a_folder_of_its_host(signed_in, monkeypatch) -> None:
    from openprogram.runtime.scheduler import event_sources
    from openprogram.runtime.scheduler.event_sources import repository

    signed_in.routes["GET", "projects/group%2Fsub%2Fproj/merge_requests"] = [{**MERGE_REQUEST, "created_at": "2026-01-03T00:00:00Z"}]
    event = event_sources.normalized({"kind": "repository", "repository": WEB, "events": ["pull_request"]})
    (item,) = repository.newest(event, 0).items
    assert item.title == "New pull request: !12 Draft: Add a thing"
    assert signed_in.asked[-1]["query"]["scope"] == "all"

    def untrusted(*_args, **_options):
        raise ssl.SSLCertVerificationError("self-signed certificate")

    monkeypatch.setattr(host_facts, "git_host_request", untrusted)
    with pytest.raises(event_sources.SourceError, match="Git hosting"):
        repository.newest(event, 0)
    with pytest.raises(event_sources.EventError, match="Bitbucket are not supported"):
        event_sources.normalized({"kind": "repository", "repository": "https://bitbucket.org/t/r", "events": ["issue"]})


def test_a_verified_worktree_opens_a_merge_request(signed_in, folder, monkeypatch) -> None:
    from types import SimpleNamespace

    from openprogram.state.worktree import manager
    from openprogram.state.worktree.types import WorktreeStatus

    wt = SimpleNamespace(id="w", status=WorktreeStatus.ACTIVE, worktree_path=folder, branch_name="feature", base_ref="main")
    monkeypatch.setattr(manager, "load_worktree", lambda worktree_id: wt)
    signed_in.routes["POST", "projects/7/merge_requests"] = {"web_url": WEB + "/-/merge_requests/13", "iid": 13}
    made = manager.WorktreeManager.prepare_and_open_pr(SimpleNamespace(), "w", title="Add it", body="why", push=False)
    assert (made["opened"], made["pr_url"]) == (True, WEB + "/-/merge_requests/13")
    sent = [row["body"] for row in signed_in.asked if (row["method"], row["path"]) == ("POST", "projects/7/merge_requests")][-1]
    assert (sent["source_branch"], sent["target_branch"], sent["title"], sent["description"]) == ("feature", "main", "Add it", "why")
    git_hosting.sign_out(ADDRESS)
    with pytest.raises(manager.WorktreeError, match="the merge request was not created"):
        manager.WorktreeManager.prepare_and_open_pr(SimpleNamespace(), "w", title="Add it", push=False)


def test_the_text_command_uses_gitlabs_words(signed_in, folder, monkeypatch) -> None:
    monkeypatch.setattr(pull_request_command, "_folder", lambda session_id, cwd="": (folder, ""))
    said = pull_request_command.run("")
    assert "merge requests in group/sub/proj" in said and "!12  Add a thing" in said
    one = pull_request_command.run("!12")
    assert one.startswith("!12 Add a thing (draft)") and "gh pr" not in one
    gitlab_api.forget_token(git_hosts.server_at(ADDRESS))
    assert f"openprogram gitlab sign-in {ADDRESS}" in pull_request_command.run("")


def test_a_comment_is_written_from_the_text_command_with_its_lines(signed_in, folder, monkeypatch) -> None:
    monkeypatch.setattr(pull_request_command, "_folder", lambda session_id, cwd="": (folder, ""))
    signed_in.routes["POST", "projects/7/merge_requests/12/notes"] = {"id": 5}
    said = pull_request_command.run("!12 comment first  line\n\nsecond line")
    assert signed_in.wrote() == [("POST", "notes", {"body": "first  line\n\nsecond line"})]
    assert said == f"The comment is on !12. {WEB}/-/merge_requests/12#note_5"
    assert pull_request_command.run("12 comment").startswith("Usage:")


def test_the_log_of_a_job_is_read_without_its_control_characters(signed_in) -> None:
    signed_in.routes["GET", "projects/group%2Fsub%2Fproj/jobs/1/trace"] = (
        b"section_start:1:script\r\x1b[0Krunning\n\x1b[31;1mFAILED a.py\x1b[0m\n")
    assert merge_requests.job_log(JOBS[0]["web_url"]).splitlines() == ["running", "FAILED a.py"]


def test_the_token_and_the_certificate_go_with_the_server(signed_in, monkeypatch) -> None:
    (row,) = [row for row in git_hosting.overview()["servers"] if row["address"] == ADDRESS]
    assert (row["account"]["user"], row["account"]["can_write"], row["own"]) == ("ann", True, True)
    assert "glpat-good" not in str(git_hosting.overview())
    with pytest.raises(FolderGitError) as refused:
        git_hosting.sign_in(ADDRESS, "glpat-wrong")
    assert refused.value.code == "gl_token_refused"
    assert gitlab_api.stored_token(git_hosts.server_at(ADDRESS)) == "glpat-good"
    with pytest.raises(FolderGitError) as refused:
        git_hosting.add(ADDRESS, certificate="nothing")
    assert refused.value.code == "certificate"
    assert git_hosting.remove(ADDRESS) is True
    assert gitlab_api.stored_token(git_hosts.server_at(ADDRESS)) == ""
    assert [row["address"] for row in git_hosting.overview()["servers"]] == [git_hosts.GITLAB_COM]


def test_a_job_that_failed_because_of_its_runner_is_not_the_codes_fault(signed_in, folder) -> None:
    jobs = copy.deepcopy(JOBS)
    jobs[0]["failure_reason"] = "runner_system_failure"
    signed_in.routes["GET", "projects/7/pipelines/99/jobs"] = jobs
    assert pull_requests.read_checks(folder, 12)["checks"][0]["conclusion"] == "RUNNER_FAILURE"
    # What failed is no job, such as a status another program gave the commit.
    signed_in.routes["GET", "projects/7/pipelines/99/jobs"] = jobs[2:]
    assert pull_requests.read_checks(folder, 12)["checks"][-1]["name"] == "Pipeline #99"


def test_who_reviewed_is_known_by_the_reviewers_state(signed_in, folder) -> None:
    signed_in.routes["GET", "projects/7/merge_requests/12/reviewers"] = [{"user": BOB, "state": "requested_changes"}]
    assert pull_requests.read(folder, 12)["review_decision"] == "CHANGES_REQUESTED"


def test_a_push_without_a_sign_in_uses_the_token_and_keeps_it_out_of_the_command(signed_in, folder, monkeypatch) -> None:
    _git(folder, "remote", "set-url", "origin", f"{WEB}.git")
    git, calls = folder_git.run_with_deadline, []

    def run(argv, **options):
        if "push" not in argv:
            return git(argv, **options)
        calls.append((argv, options.get("env") or {}))
        first = len(calls) == 1
        said = "fatal: could not read Username for 'https://git.example.com': terminal prompts disabled" if first else ""
        return subprocess.CompletedProcess(argv, 128 if first else 0, "", said)

    monkeypatch.setattr(folder_git, "run_with_deadline", run)
    merge_requests.push(git_hosts.of_folder(folder), folder)
    argv, env = calls[1]
    assert "glpat-good" not in " ".join(argv) and env["OPENPROGRAM_GITLAB_TOKEN"] == "glpat-good"
    assert any(part.startswith("credential.https://git.example.com.helper=") for part in argv)
    calls.clear()
    _git(folder, "remote", "set-url", "origin", REMOTE)
    with pytest.raises(FolderGitError) as refused:
        merge_requests.push(git_hosts.of_folder(folder), folder)
    assert (refused.value.code, refused.value.host["sign_in"], len(calls)) == ("git_signed_out", "token", 1)


def test_the_window_gets_the_answers_and_only_the_owner_the_servers(signed_in, folder, monkeypatch) -> None:
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from starlette.testclient import TestClient

    from openprogram.interfaces.server.routes.settings import git_hosting as routes

    refused = None
    monkeypatch.setattr(routes, "require_owner_route", lambda request, scope: ({}, refused))
    app = FastAPI()
    routes.register(app)
    client = TestClient(app)
    row = client.get("/api/git-hosting").json()["servers"][1]
    assert (row["address"], row["account"]["user"], "/-/user_settings/personal_access_tokens?" in row["token_page"]) == (ADDRESS, "ann", True)
    wrong = client.post("/api/git-hosting/sign-in", json={"address": ADDRESS, "token": "glpat-no"})
    assert (wrong.status_code, wrong.json()["code"], wrong.json()["host"]["address"]) == (400, "gl_token_refused", ADDRESS)
    assert client.post("/api/git-hosting/check", json={"address": ADDRESS}).json()["check"]["user"] == "ann"
    assert client.post("/api/git-hosting/other", json={}).status_code == 404
    assert len(client.post("/api/git-hosting/remove", json={"address": ADDRESS}).json()["servers"]) == 1
    refused = JSONResponse({"error": "forbidden"}, status_code=403)
    assert client.get("/api/git-hosting").status_code == 403


def test_the_command_signs_in_from_standard_input_and_never_prints_the_token(server, monkeypatch, capsys) -> None:
    import io

    from openprogram.interfaces.cli.commands.maintenance.gitlab import cmd_gitlab
    from openprogram.interfaces.cli.parser import build_parser

    server.routes["GET", "version"] = {"version": "17.0"}
    server.token = "glpat-good"

    def run(*words: str, given: str = "") -> tuple[int, str]:
        monkeypatch.setattr("sys.stdin", io.StringIO(given))
        code = cmd_gitlab(build_parser().parse_args(["gitlab", *words]))
        captured = capsys.readouterr()
        return code, captured.out + captured.err

    code, said = run("sign-in", ADDRESS, "--stdin", given="glpat-good\n")
    assert (code, "Signed in as ann" in said, "glpat-good" in said) == (0, True, False)
    assert "token of ann, expires 2027-01-01" in run("list")[1]
    code, said = run("sign-in", ADDRESS, "--stdin", given="glpat-bad")
    assert code == 1 and "Make a new token" in said
    assert "Removed the token" in run("sign-out", ADDRESS)[1]
    assert "public projects only" in run()[1]
