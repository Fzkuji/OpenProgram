"""When helper processes nobody uses end: each at its owner's time, and sooner while memory is
short what can be made again without loss."""
from __future__ import annotations

import sys
import time
from types import SimpleNamespace

import pytest

from openprogram.host._platform import processes
from openprogram.host.lsp import client as lsp
from openprogram.models.gateway.claude_plan import plan
from openprogram.operations.worker import idle_reaper


@pytest.mark.parametrize("free, short", [(5_000, False), (1_000, True)])
def test_only_what_can_be_made_again_ends_sooner_while_memory_is_short(monkeypatch, free, short):
    monkeypatch.setattr(processes, "physical_memory", lambda: (16_000 * 1024 ** 2, free * 1024 ** 2))
    asked = {}

    async def end_servers():
        asked["MCP servers"] = None
        return ["jobs"]

    for name, owner, _sooner in idle_reaper.HELPERS:
        module = SimpleNamespace(end_idle=lambda at_most=None, name=name: asked.update({name: at_most}) or [1, 2])
        monkeypatch.setitem(sys.modules, owner, module)
    monkeypatch.setitem(sys.modules, "openprogram.extensions.mcp.registry", SimpleNamespace(end_idle=end_servers))

    def fails():
        raise RuntimeError("no database")

    monkeypatch.setattr(idle_reaper, "PASSES", {"fails": fails, "after it": lambda: 3})
    assert idle_reaper.look() == {
        "language servers": 2, "MCP servers": 1, "containers": 2, "Claude plan runs": 2, "after it": 3}
    sooner = 60.0 if short else None
    assert asked == {"language servers": sooner, "MCP servers": None, "containers": sooner,
                     "Claude plan runs": sooner}


def test_a_row_whose_owner_is_not_loaded_is_passed_over(monkeypatch):
    for _name, owner, _sooner in idle_reaper.HELPERS:
        monkeypatch.delitem(sys.modules, owner, raising=False)
    monkeypatch.setattr(idle_reaper, "PASSES", {})
    assert set(idle_reaper.look().values()) == {0}
    assert not any(owner in sys.modules for _name, owner, _sooner in idle_reaper.HELPERS)


def test_the_reaper_starts_once_and_stops():
    idle_reaper.start_idle_reaper()
    thread, _stop = idle_reaper._running
    idle_reaper.start_idle_reaper()
    assert idle_reaper._running[0] is thread and thread.is_alive()
    idle_reaper.stop_idle_reaper()
    assert not thread.is_alive() and idle_reaper._running is None


@pytest.fixture
def servers(monkeypatch):
    """Language servers by how long ago each was used; those stopped, in order."""
    stopped = []
    kept = {("python", name): SimpleNamespace(last_used_at=time.monotonic() - age,
                                              stop=lambda name=name: stopped.append(name))
            for name, age in (("g", 5), ("a", 1000), ("d", 100), ("c", 200), ("b", 300), ("e", 70), ("f", 10))}
    monkeypatch.setattr(lsp, "_servers", kept)
    return SimpleNamespace(kept=kept, stopped=stopped)


def test_four_language_servers_are_kept_and_none_past_its_time(servers):
    assert [name for _language, name in lsp.end_idle()] == ["a", "b", "c"] == servers.stopped
    # Four are left, so only their time ends them.
    assert lsp.end_idle() == []
    assert [name for _language, name in lsp.end_idle(60.0)] == ["d", "e"]
    assert {name for _language, name in servers.kept} == {"f", "g"}


def test_language_servers_in_use_are_not_ended_for_their_number(servers):
    for server in servers.kept.values():
        server.last_used_at = time.monotonic()
    assert lsp.end_idle() == lsp.end_idle(60.0) == [] and len(servers.kept) == 7


def test_waiting_plan_runs_go_to_the_shelf(monkeypatch):
    shelved = []
    monkeypatch.setattr(plan, "_idle", {})
    monkeypatch.setattr(plan, "shelve", lambda run: shelved.append(run.sid))

    def run(sid, age, *keys):
        waiting = plan.Run.__new__(plan.Run)
        waiting.sid, waiting.ended, waiting.idle_key = sid, False, ""
        for key in keys:
            waiting.keep_idle(key)
        waiting.idle_since -= age

    run("hour", 3600, "with its reply", "a")  # given up by its caller just as the reply ended
    run("minutes", 120, "b")
    run("now", 0, "c")
    assert plan.end_idle() == ["hour"] and plan.end_idle(60.0) == ["minutes"]
    run("same conversation", 0, "c")
    assert shelved == ["hour", "minutes", "now"]
    assert [waiting.sid for waiting in plan._idle.values()] == ["same conversation"]
