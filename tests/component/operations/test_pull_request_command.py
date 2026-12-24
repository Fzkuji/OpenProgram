"""``/pull-requests`` in the terminal interface and the chat channels."""
from __future__ import annotations

import pytest

from openprogram.operations import pull_request_command as command, pull_request_repair
from openprogram.state.worktree import pull_requests
from openprogram.state.worktree.folder_git import FolderGitError

OFF = pull_request_repair._state(None)
ROW = {"number": 7, "title": "Add b", "url": "https://github.com/o/r/pull/7", "author": "ann", "branch": "feature",
       "base": "main", "state": "OPEN", "is_draft": True, "review_decision": "APPROVED", "updated_at": None,
       "checks": {"total": 3, "passed": 1, "pending": 0, "failed_count": 2, "failed": []}}


@pytest.fixture()
def calls(monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(command, "_folder", lambda session_id, cwd="": ("/repo" if session_id else None, ""))
    monkeypatch.setattr(pull_requests, "list_open", lambda path, **options: seen.append(("list", options)) or {
        "repository": "o/r", "total": 60, "after": "p2", "pulls": [ROW]})
    monkeypatch.setattr(pull_requests, "read", lambda path, number: seen.append(("read", number)) or {
        **ROW, "state": "OPEN", "additions": 1, "deletions": 2, "files": 1,
        "checks": [{"name": "unit", "url": "https://ci/1", "outcome": "failed"}],
        "threads": [{"path": "a.py", "line": 4, "resolved": False, "comments": [{"body": "why\nthis?"}]}]})
    monkeypatch.setattr(pull_requests, "set_draft", lambda path, number, *, draft: seen.append(("draft", number, draft)))
    monkeypatch.setattr(pull_requests, "set_open", lambda path, number, *, to_open: seen.append(("open", number, to_open)))
    monkeypatch.setattr(pull_request_repair, "status", lambda url, number: OFF)
    monkeypatch.setattr(pull_request_repair, "of_repository", lambda url: {7: {**OFF, "on": True}})
    monkeypatch.setattr(pull_request_repair, "switch", lambda path, number, *, on, session_id: seen.append(
        ("repair", number, on, session_id)) or {**OFF, "on": on, "session_title": "Chat"})
    return seen


def test_it_lists_with_the_filter_and_words(calls) -> None:
    said = command.run("mine fix login", session_id="s1")
    assert calls == [("list", {"which": "mine", "words": "fix login"})]
    assert "60 open pull requests in o/r, the 1 last changed:" in said
    assert "#7  Add b  (ann, feature; 2 failing, 1 passed, draft, approved, repair on)" in said


def test_closed_ones_are_listed_closed_and_reopened(calls, monkeypatch) -> None:
    monkeypatch.setitem(ROW, "state", "MERGED")
    said = command.run("closed", session_id="s1")
    assert "60 closed pull requests in o/r" in said and "; merged, 2 failing" in said
    assert "reopen" in command.run("7 close", session_id="s1")
    assert command.run("7 reopen", session_id="s1") == "#7 is open again."
    assert calls[1:] == [("open", 7, False), ("open", 7, True)]


def test_one_pull_request_shows_its_failed_checks_and_review_comments(calls) -> None:
    said = command.run("#7", session_id="s1")
    assert "failing: unit  https://ci/1" in said and "a.py:4  why this?" in said
    assert "Automatic repair: off." in said and "gh pr merge 7" in said


def test_the_switches_name_the_pull_request_and_the_conversation(calls) -> None:
    assert command.run("7 repair on", session_id="s1") == 'Automatic repair: on in "Chat", 0 of 3 attempts.'
    command.run("7 repair off", session_id="s1")
    assert command.run("7 ready", session_id="s1") == "#7 is ready for review."
    command.run("7 draft", session_id="s1")
    assert calls == [("repair", 7, True, "s1"), ("repair", 7, False, "s1"), ("draft", 7, False), ("draft", 7, True)]
    assert command.run("7 merge", session_id="s1") == command.USAGE


@pytest.mark.parametrize("code, says", [
    ("gh_missing", "cli.github.com"), ("gh_signed_out", "gh auth login"), ("gh_offline", "network"),
    ("pull_not_found", "no pull request #7"), (None, "refused"),
])
def test_a_refusal_says_the_next_step(calls, monkeypatch, code, says) -> None:
    def refuse(path, number):
        raise FolderGitError("refused", code=code)

    monkeypatch.setattr(pull_requests, "read", refuse)
    assert says in command.run("7", session_id="s1")


@pytest.mark.parametrize("args", ["", "7", "7 close", "7 repair on"])
def test_only_the_owner_uses_the_sign_in_at_github(calls, args) -> None:
    """An API key needs ``files:write`` for the actions of the window, and only ``chat:write`` to send a command."""
    said = command.pull_requests_command({"session_id": "s1", "scoped": True}, args)["text"]
    assert said.startswith("Only the owner") and calls == []


def test_a_conversation_without_a_folder_says_so(calls) -> None:
    assert "no project folder" in command.run("", session_id="")


def test_a_folder_on_another_machine_is_asked_there(calls, monkeypatch) -> None:
    import contextlib

    from openprogram.host.machines import git_folders

    entered = []
    monkeypatch.setattr(command, "_folder", lambda session_id, cwd="": ("/home/me/app", "ubuntu"))
    monkeypatch.setattr(git_folders, "where_folder_is", lambda machine: entered.append(machine) or contextlib.nullcontext())
    command.run("7", session_id="s1")
    assert entered == ["ubuntu"]


def test_the_folder_is_the_conversations_or_the_terminals(monkeypatch) -> None:
    from types import SimpleNamespace

    from openprogram.host import runtime_facts
    from openprogram.state.store.project import current, project_store

    project = SimpleNamespace(path="/home/me/app", machine_id="ubuntu")
    monkeypatch.setattr(current, "current_project", lambda session_id=None: project)
    monkeypatch.setattr(project_store, "folder_is_here", lambda found: False)
    assert command._folder("s1") == ("/home/me/app", "ubuntu")
    monkeypatch.setattr(project_store, "folder_is_here", lambda found: True)
    monkeypatch.setattr(runtime_facts, "session_workdir", lambda session_id: "/work/app")
    assert command._folder("s1", "/shell") == ("/work/app", "")
    assert command._folder("", "/shell") == ("/shell", "") and command._folder("") == (None, "")


def test_every_host_has_the_command() -> None:
    from openprogram.runtime.commands import registry

    spec = registry.get("pull-requests")
    assert spec is not None and spec.source == "builtin" and callable(spec.builtin_handler)
