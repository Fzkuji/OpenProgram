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
        refuse: Exception | None = None

        def poll(self) -> None:
            repair._last_check.clear()
            ForgeControlPlaneService(store=self.store, watchdog=self.watchdog).poll_active_bindings()

        def state(self) -> dict:
            return repair.status(URL, 7)

    world = World()
    world.turns = []

    def start(session_id, *, key, text):
        if world.refuse:
            raise world.refuse
        world.turns.append((session_id, text))

    monkeypatch.setattr(forge_connections, "_DEFAULT_FORGE_STORE", world.store)
    monkeypatch.setattr(pr_watchdog, "_DEFAULT_WATCHDOG", world.watchdog)
    monkeypatch.setattr(repair.pull_requests, "read_checks", lambda path, number: world.pull)
    monkeypatch.setattr(repair, "_start_turn", start)
    repair._last_check.clear()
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


def test_a_deleted_conversation_ends_it(world) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    world.refuse = repair._Gone("chat")
    world.poll()
    assert world.state()["on"] is False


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


def test_it_can_be_switched_off(world) -> None:
    repair.switch("/repo", 7, on=True, session_id="chat")
    assert repair.switch("/repo", 7, on=False, session_id=None)["on"] is False
    world.poll()
    assert world.turns == []


def test_it_needs_a_conversation_and_a_branch_of_this_repository(world) -> None:
    with pytest.raises(FolderGitError):
        repair.switch("/repo", 7, on=True, session_id=None)
    world.pull["fork"] = True
    with pytest.raises(FolderGitError, match="fork"):
        repair.switch("/repo", 7, on=True, session_id="chat")
