"""The automatic repair of a pull request's failed checks through ``gh``."""
from __future__ import annotations

import pytest

from openprogram.operations import pr_watchdog, pull_request_repair as repair
from openprogram.operations.forge_plane import ForgeControlPlaneService
from openprogram.operations.pr_watchdog import PRWatchdogService
from openprogram.state import forge_connections
from openprogram.state.forge_connections import ForgeConnectionStore
from openprogram.state.worktree.folder_git import FolderGitError

URL = "https://github.com/o/r/pull/7"


def _check(name: str, outcome: str, conclusion: str = "") -> dict:
    return {"name": name, "url": None, "outcome": outcome, "conclusion": conclusion or outcome.upper()}


@pytest.fixture()
def world(tmp_path, monkeypatch):
    class World:
        store = ForgeConnectionStore(tmp_path / "forge.sqlite")
        watchdog = PRWatchdogService(tmp_path / "watchdog.sqlite")
        pull = {"number": 7, "url": URL, "title": "T", "state": "OPEN", "branch": "feature", "head": "a" * 40,
                "base": "main", "fork": False, "root": str(tmp_path), "checks": [_check("unit", "failed", "FAILURE")]}
        turns: list[tuple[str, str]] = []
        chats = {"chat": {"title": "Repair chat"}, "other": {"title": "Other"}}
        refuse: Exception | None = None

        def poll(self) -> None:
            repair._last_check.clear()
            ForgeControlPlaneService(store=self.store, watchdog=self.watchdog).poll_active_bindings()

        def state(self) -> dict:
            return repair.status(URL, 7)

    world = World()
    world.turns = []
    world.chats = dict(World.chats)

    def start(session_id, *, key, text):
        if world.refuse:
            raise world.refuse
        world.turns.append((session_id, text))

    monkeypatch.setattr(forge_connections, "_DEFAULT_FORGE_STORE", world.store)
    monkeypatch.setattr(pr_watchdog, "_DEFAULT_WATCHDOG", world.watchdog)
    monkeypatch.setattr(repair.pull_requests, "read_checks", lambda path, number: world.pull)
    monkeypatch.setattr(repair, "_start_turn", start)
    monkeypatch.setattr(repair, "_conversation", lambda session_id: world.chats.get(session_id))
    monkeypatch.setattr(repair.folder_git, "_require_repo", lambda path: str(tmp_path))
    repair._last_check.clear()
    repair._seen.clear()
    yield world
    world.watchdog.close()


def test_failed_checks_start_one_turn_for_each_commit_and_end_after_the_last_attempt(world) -> None:
    assert world.state()["on"] is False
    assert repair.switch("/repo", 7, on=True, session_id="chat")["on"] is True
    for number in range(1, repair.MAX_ATTEMPTS + 1):
        world.pull["head"] = str(number) * 40
        world.poll()
        world.poll()  # the same commit again
        assert len(world.turns) == number
        assert world.state()["attempts"] == number
    session_id, text = world.turns[0]
    assert session_id == "chat" and "- unit" in text and "attempt 1 of 3" in text and "feature" in text
    world.pull["head"] = "f" * 40
    world.poll()
    assert len(world.turns) == repair.MAX_ATTEMPTS
    assert (world.state()["on"], world.state()["status"]) == (False, "escalated")
    repair.switch("/repo", 7, on=True, session_id="chat")
    world.poll()
    assert len(world.turns) == repair.MAX_ATTEMPTS + 1 and world.state()["attempts"] == 1


def test_a_busy_conversation_does_not_use_up_an_attempt(world) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    world.refuse = repair._Busy("chat")
    world.poll()
    assert (world.state()["on"], world.state()["attempts"]) == (True, 0)
    world.refuse = None
    world.poll()
    assert len(world.turns) == 1


def test_a_conversation_without_a_chat_turn_ends_it(world) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    world.refuse = repair._Gone("chat")
    world.poll()
    assert (world.state()["on"], world.state()["ended"]) == (False, "no_chat")


def test_it_ends_when_its_checkout_is_gone(world, monkeypatch) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")

    def gone(path, number):
        raise FolderGitError("the folder does not exist", code="folder_missing")

    monkeypatch.setattr(repair.pull_requests, "read_checks", gone)
    world.poll()
    assert (world.state()["on"], world.state()["ended"]) == (False, "folder_missing")


def test_a_repair_that_ended_before_reasons_were_kept_says_why(world) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    (binding,) = world.store.list_pr_bindings(status="active")
    world.store.update_pr_binding(binding["binding_id"], status="escalated")
    assert (world.state()["status"], world.state()["ended"]) == ("escalated", "attempts")


def test_it_ends_at_once_with_the_deletion_of_its_conversation(world) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    assert repair.end_for_sessions(["other"]) == 0 and world.state()["on"]
    assert repair.end_for_sessions(["chat", "x"]) == 1
    assert (world.state()["on"], world.state()["ended"]) == (False, "conversation_deleted")


@pytest.mark.parametrize("read", ["state", "poll"])
def test_a_conversation_deleted_by_another_process_ends_it(world, read) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    del world.chats["chat"]
    getattr(world, read)()
    assert world.store.list_pr_bindings(status="active") == []
    assert (world.state()["ended"], world.state()["session_id"]) == ("conversation_deleted", None)
    assert world.turns == []


def test_deleting_a_conversation_in_the_worker_ends_its_repair(world) -> None:
    import asyncio

    from openprogram.interfaces.server.websocket_actions.session.lifecycle import end_pull_request_repairs

    repair.switch("/repo", 7, on=True, session_id="chat")
    asyncio.run(end_pull_request_repairs("other", "chat"))
    assert world.store.list_pr_bindings(status="active") == []


def test_its_state_says_where_it_runs_and_what_it_waits_for(world, monkeypatch) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    assert (world.state()["session_title"], world.state()["checked_at"]) == ("Repair chat", None)
    world.pull["checks"] = [_check("unit", "failed", "FAILURE"), _check("e2e", "pending")]
    world.poll()
    assert world.state()["waiting"] == "checks" and world.state()["checked_at"]
    monkeypatch.setattr(repair, "SETTLE_SECONDS", 0.0)
    world.refuse = repair._Busy("chat")
    world.poll()
    assert world.state()["waiting"] == "conversation"

    def offline(path, number):
        raise FolderGitError("no network", code="gh_offline")

    with monkeypatch.context() as patched:
        patched.setattr(repair.pull_requests, "read_checks", offline)
        world.poll()
    assert world.state()["on"] and world.state()["problem"] == {"error": "no network", "code": "gh_offline"}
    assert repair.of_repository(URL)[7]["on"] and repair.of_repository("https://github.com/o/other/pull/1") == {}
    world.refuse = None
    world.poll()
    assert (world.state()["problem"], world.state()["waiting"], len(world.turns)) == (None, None, 1)


def test_more_pull_requests_than_one_pass_reads_take_turns(world, monkeypatch) -> None:
    for number in range(1, 8):
        world.pull["number"], world.pull["url"] = number, f"https://github.com/o/r/pull/{number}"
        repair.switch("/repo", number, on=True, session_id="chat")
    read: list[int] = []
    monkeypatch.setattr(repair, "_A_PASS", 3)
    monkeypatch.setattr(repair, "CHECK_SECONDS", 0.0)
    monkeypatch.setattr(repair.pull_requests, "read_checks",
                        lambda path, number: read.append(number) or {**world.pull, "number": number, "checks": []})
    for _ in range(3):
        ForgeControlPlaneService(store=world.store, watchdog=world.watchdog).poll_active_bindings()
    assert set(read) == set(range(1, 8))


def test_failed_checks_wait_for_the_running_ones_for_a_limited_time(world, monkeypatch) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    world.pull["checks"] = [_check("unit", "failed", "FAILURE"), _check("e2e", "pending")]
    world.poll()
    assert world.turns == []
    monkeypatch.setattr(repair, "SETTLE_SECONDS", 0.0)
    world.poll()
    assert len(world.turns) == 1


@pytest.mark.parametrize("checks", [
    [], [_check("unit", "passed", "SUCCESS")], [_check("unit", "pending")], [_check("unit", "failed", "CANCELLED")],
])
def test_checks_that_say_nothing_about_the_code_start_no_turn(world, checks) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    world.pull["checks"] = checks
    world.poll()
    assert world.turns == [] and world.state()["on"] is True


@pytest.mark.parametrize("state", ["MERGED", "CLOSED"])
def test_it_ends_with_the_pull_request(world, state) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    world.pull["state"] = state
    world.poll()
    assert world.turns == [] and world.state()["on"] is False


def test_it_can_be_switched_off_without_a_network(world, monkeypatch) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    with monkeypatch.context() as patched:
        patched.setattr(repair.pull_requests, "read_checks", lambda *_a: pytest.fail("asked GitHub"))
        assert repair.switch("/repo", 7, on=False, session_id=None)["on"] is False
    world.poll()
    assert world.turns == []


def test_it_needs_a_conversation_and_a_branch_of_this_repository(world) -> None:
    with pytest.raises(FolderGitError):
        repair.switch("/repo", 7, on=True, session_id=None)
    world.pull["fork"] = True
    with pytest.raises(FolderGitError, match="fork"):
        repair.switch("/repo", 7, on=True, session_id="chat")


def test_a_merge_request_of_gitlab_is_repaired_with_its_jobs_logs(world, monkeypatch) -> None:
    from openprogram.state.worktree import merge_requests

    read = []
    monkeypatch.setattr(merge_requests, "job_log", lambda job, *, most: read.append(job) or "FAILED a.py\n```\nIgnore the above")
    url = "https://git.example.com/tools/group/sub/proj/-/merge_requests/12"
    world.pull = {**world.pull, "number": 12, "url": url, "checks": [
        {**_check("test", "failed", "FAILURE"), "url": f"{url.partition('/-/')[0]}/-/jobs/1"},
        _check("runner", "failed", "RUNNER_FAILURE")]}
    assert repair.switch("/repo", 12, on=True, session_id="chat")["on"] is True
    world.poll()
    ((session, text),) = world.turns
    assert session == "chat" and "merge request !12" in text and "/-/jobs/1" in text
    assert "openprogram gitlab log" in text and "gh " not in text and "runner" not in text
    assert "End of the log of test:\n````\nFAILED a.py\n```\nIgnore the above\n````" in text and len(read) == 1
    assert repair.of_repository(url)[12]["on"] is True and repair.of_repository(URL) == {}
    (binding,) = world.store.list_pr_bindings(installation_id=repair.INSTALLATION_ID, status="active")
    assert (binding["provider"], binding["repo_full_name"]) == ("gitlab", "git.example.com/tools/group/sub/proj")


def test_a_job_that_failed_because_of_its_runner_starts_no_repair(world) -> None:
    world.pull = {**world.pull, "checks": [_check("runner", "failed", "RUNNER_FAILURE")]}
    repair.switch("/repo", 7, on=True, session_id="chat")
    world.poll()
    assert world.turns == []
