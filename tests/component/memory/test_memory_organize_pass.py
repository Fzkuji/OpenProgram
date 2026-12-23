"""Organizing is its own pass over what changed since the last one.

A write never organizes. The organize pass takes the Topic files changed
since the commit it last reached, plus the files linked to or from them,
and makes no model call when nothing changed. Its counters and progress
are saved however it ends, so a failure waits for the next trigger.
Every memory run is recorded with when, on what model and at what cost,
and its usage events carry the stage as their label.
"""
from __future__ import annotations

import json
import subprocess
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "memory"
    (root / "topics").mkdir(parents=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "user.email", "t@example.invalid")
    return root


def _commit(root: Path, files: dict[str, str], message: str = "c") -> str:
    for path, text in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", message)
    return _git(root, "rev-parse", "HEAD")


def _calls(monkeypatch, fail_on: int | None = None) -> list[dict]:
    """Replace the organize run; record what each run was given."""
    from openprogram.state.memory import organizing

    calls: list[dict] = []

    def organize(root, *, agent, touched, config):
        calls.append({"touched": sorted(touched), "max_turns": config.max_turns})
        if fail_on is not None and len(calls) == fail_on:
            raise RuntimeError("provider down")
        return [{"tool": "commit", "status": "ok", "topic_paths": sorted(touched)}]

    monkeypatch.setattr(organizing, "organize_topics", organize)
    return calls


# -- scope --------------------------------------------------------------------


def test_scope_is_the_changed_files_and_their_links(repo):
    from openprogram.state.memory.organizing import organize_scope

    first = _commit(repo, {
        "topics/a.md": "# A\n\nSee [b](b.md#^x1). ^a1\n",
        "topics/b.md": "# B\n\nB. ^x1\n",
        "topics/c.md": "# C\n\nSee [a](a.md#^a1). ^c1\n",
        "topics/d.md": "# D\n\nUnrelated. ^d1\n",
        "topics/sub/e.md": "# E\n\nUp [b](../b.md#^x1). ^e1\n",
    })
    assert organize_scope(repo, first) == []
    _commit(repo, {"topics/a.md": "# A\n\nSee [b](b.md#^x1). More. ^a1\n"})
    # a changed; it links to b and c links to it. d is untouched.
    assert organize_scope(repo, first) == ["topics/a.md", "topics/b.md", "topics/c.md"]
    # A file a failed pass left is in scope again.
    assert "topics/d.md" in organize_scope(repo, first, ["topics/d.md"])


def test_first_scope_reads_only_recent_commits(repo, monkeypatch):
    from openprogram.state.memory import organizing

    monkeypatch.setattr(organizing, "FIRST_RUN_COMMITS", 2)
    _commit(repo, {"topics/old.md": "old"})
    _commit(repo, {"topics/mid.md": "mid"})
    _commit(repo, {"topics/new.md": "new"})
    assert organizing.organize_scope(repo, None) == ["topics/mid.md", "topics/new.md"]
    # A commit that no longer exists is read as no pass recorded.
    assert organizing.organize_scope(repo, "0" * 40) == ["topics/mid.md", "topics/new.md"]


def test_steps_scale_with_files_and_large_scopes_split():
    from openprogram.state.memory.organizing import chunks, max_turns_for

    assert max_turns_for(1) == 11
    assert max_turns_for(8) == 32
    assert max_turns_for(40) == 60
    assert [len(part) for part in chunks([str(i) for i in range(19)])] == [8, 8, 3]


# -- the pass -----------------------------------------------------------------


def test_nothing_changed_makes_no_model_call(repo, monkeypatch):
    from openprogram.state.memory.organizing import organize_changed
    from openprogram.state.memory.runtime.state import RuntimeStateStore

    calls = _calls(monkeypatch)
    head = _commit(repo, {"topics/a.md": "a"})
    store = RuntimeStateStore(repo)
    state = store.load()
    state.last_organized_commit = head
    state.local_batches = 7
    store.save(state)

    report = organize_changed(repo, agent=object(), force=True)
    assert calls == []
    assert report["topics"] == 0
    assert store.load().local_batches == 0


def test_a_pass_organizes_in_chunks_and_records_the_commit(repo, monkeypatch):
    from openprogram.state.memory.organizing import organize_changed
    from openprogram.state.memory.runtime.state import RuntimeStateStore

    calls = _calls(monkeypatch)
    _commit(repo, {f"topics/t{i:02}.md": str(i) for i in range(10)})
    report = organize_changed(repo, agent=object(), force=True)
    assert [len(call["touched"]) for call in calls] == [8, 2]
    assert [call["max_turns"] for call in calls] == [32, 14]
    assert report["status"] == "ok" and report["runs"] == 2
    state = RuntimeStateStore(repo).load()
    assert state.last_organized_commit == _git(repo, "rev-parse", "HEAD")
    assert state.organize_pending == []
    # The next pass finds nothing new.
    calls.clear()
    organize_changed(repo, agent=object(), force=True)
    assert calls == []


def test_a_failed_pass_saves_its_state_and_keeps_what_it_did_not_finish(repo, monkeypatch):
    from openprogram.state.memory.organizing import organize_changed
    from openprogram.state.memory.runtime.state import RuntimeStateStore

    calls = _calls(monkeypatch, fail_on=2)
    _commit(repo, {f"topics/t{i:02}.md": str(i) for i in range(10)})
    store = RuntimeStateStore(repo)
    state = store.load()
    state.local_batches, state.write_commits_since_global = 5, 3
    store.save(state)

    report = organize_changed(repo, agent=object(), force=True)
    assert report["status"] == "failed" and report["runs"] == 1
    state = store.load()
    # Counters reset: the failure waits for the next trigger, not the next write.
    assert (state.local_batches, state.write_commits_since_global) == (0, 0)
    assert state.organize_pending == ["topics/t08.md", "topics/t09.md"]
    assert state.last_organized_commit == _git(repo, "rev-parse", "HEAD")

    calls.clear()
    monkeypatch.setattr(
        "openprogram.state.memory.organizing.organize_topics",
        lambda root, *, agent, touched, config: calls.append(sorted(touched)) or [],
    )
    organize_changed(repo, agent=object(), force=True)
    assert calls == [["topics/t08.md", "topics/t09.md"]]
    assert store.load().organize_pending == []


def test_an_unforced_pass_waits_for_the_thresholds(repo, monkeypatch):
    from openprogram.state.memory.organizing import organize_changed
    from openprogram.state.memory.runtime.state import RuntimeStateStore

    calls = _calls(monkeypatch)
    _commit(repo, {"topics/a.md": "a"})
    store = RuntimeStateStore(repo)
    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    state = store.load()
    state.last_global_at = (now - timedelta(hours=1)).isoformat()
    state.local_batches, state.write_commits_since_global = 1, 1
    store.save(state)
    assert organize_changed(repo, agent=object(), now=now)["status"] == "not_due"
    assert calls == []

    state.local_batches = 20
    store.save(state)
    organize_changed(repo, agent=object(), now=now)
    assert calls and calls[0]["touched"] == ["topics/a.md"]


def test_the_nightly_pass_makes_no_model_call_when_no_topic_changed(repo, monkeypatch):
    from openprogram.state.memory import store, writing
    from openprogram.state.memory.runtime.state import RuntimeStateStore

    # A file past the split size used to get a pass of its own every night.
    head = _commit(repo, {"topics/big.md": "x" * 20_000})
    states = RuntimeStateStore(repo)
    state = states.load()
    state.last_organized_commit = head
    states.save(state)
    monkeypatch.setattr(store, "ensure", lambda: repo)
    monkeypatch.setattr("openprogram.state.memory.is_enabled", lambda: True)

    def no_agent(*_a, **_k):
        raise AssertionError("no model run is due")

    monkeypatch.setattr(writing, "_agent", no_agent)
    report = writing.reorganize()
    assert report == {"status": "unchanged", "topics": 1, "organized": 0, "changed_files": []}

    # A Topic changed since: the pass runs again.
    _commit(repo, {"topics/big.md": "y" * 20_000})
    with pytest.raises(AssertionError, match="no model run is due"):
        writing.reorganize()


# -- writing ------------------------------------------------------------------


def _batch():
    from openprogram.state.memory.runtime.state import ChatTurn

    return [ChatTurn(
        session_id="s", message_id="m1", ordinal=0, role="user",
        content="x" * 50, timestamp="2026-11-01T00:00:00+00:00",
    )]


def test_a_write_counts_itself_even_when_its_commit_fails(repo, monkeypatch):
    from openprogram.state.memory.runtime.online import OnlineMemoryRuntime

    runtime = OnlineMemoryRuntime(repo, token_counter=len)
    accepted = []

    def fail_history(message):
        assert [turn.message_id for turn in accepted] == ["m1"]
        raise RuntimeError("history unavailable")

    monkeypatch.setattr(runtime.store, "git_commit", fail_history)
    with pytest.raises(RuntimeError, match="history unavailable"):
        runtime.process(_batch(), lambda space, batch: [], mark=accepted.extend, force=True)
    state = runtime.store.load()
    assert (state.local_batches, state.local_tokens) == (1, 50)


def test_a_failed_source_mark_leaves_the_write_uncounted(repo):
    from openprogram.state.memory.runtime.online import OnlineMemoryRuntime

    runtime = OnlineMemoryRuntime(repo, token_counter=len)

    def mark(batch):
        raise RuntimeError("store down")

    with pytest.raises(RuntimeError, match="store down"):
        runtime.process(_batch(), lambda space, batch: [], mark=mark, force=True)
    state = runtime.store.load()
    assert (state.local_batches, state.local_tokens, state.write_commits_since_global) == (0, 0, 0)


def test_an_unhandled_batch_is_not_counted(repo):
    from openprogram.state.memory.runtime.online import OnlineMemoryRuntime

    runtime = OnlineMemoryRuntime(repo, token_counter=len)
    assert not runtime.process(_batch(), lambda space, batch: None, force=True)
    assert runtime.store.load().local_batches == 0


def test_organize_pass_lists_paragraphs_of_its_own_files(tmp_path, monkeypatch):
    """The structure an organize run reads shows its files' block IDs even
    when the workspace is too large to list every paragraph."""
    from openprogram.state.memory.management import api, workspace as ws

    (tmp_path / "topics").mkdir()
    for index in range(30):
        (tmp_path / f"topics/f{index:02}.md").write_text(
            f"# F{index}\n\n" + "".join(
                f"Line {index} {n} about things.[^e1] ^b{index:02}x{n:03}\n\n" for n in range(20)
            ) + "[^e1]: Time: `2026-01-01`; Sources: [x](/s/s#m)\n",
            encoding="utf-8",
        )
    seen = {}
    monkeypatch.setattr(api, "_run_agent", lambda *a, **kw: seen.update(kw) or [])
    api.organize_topics(tmp_path, agent=object(), touched={"topics/f07.md"})
    assert seen["stage"] == "organize"
    assert "topics/f07.md" in seen["focus"]

    monkeypatch.setattr(ws, "PREVIEW_BUDGET", 2_000)
    files = [
        (f"topics/f{i:02}.md", "", (tmp_path / f"topics/f{i:02}.md").read_text())
        for i in range(30)
    ]
    assert "topics/f07.md" in ws._previewed(files, seen["focus"])


# -- run history and usage labels --------------------------------------------


def _result(**overrides):
    from openprogram.state.memory.writer_agent import AgentResult

    values = dict(
        text="done", structured_output=None, num_turns=4, input_tokens=1200,
        output_tokens=80, cache_creation_input_tokens=0, cache_read_input_tokens=0,
        anthropic_equivalent_cost_usd=None, duration_ms=1, duration_api_ms=1,
        stop_reason="max_turns", session_id="memory-writer",
    )
    values.update(overrides)
    return AgentResult(**values)


def test_history_entries_say_when_on_what_and_at_what_cost(tmp_path):
    from openprogram.state.memory.management.agent import _record_trajectory
    from openprogram.state.memory.workspace_layout import runtime_dir

    _record_trajectory(
        tmp_path, "organize", "S" * 9000, "P" * 9000, _result(),
        model="anthropic/claude-x",
    )
    _record_trajectory(
        tmp_path, "write", "s", "p", error=RuntimeError("boom"), model="m/x",
    )
    lines = (runtime_dir(tmp_path) / "agent-history.jsonl").read_text().splitlines()
    ok, failed = (json.loads(line) for line in lines)
    assert ok["ts"] > 0 and ok["model"] == "anthropic/claude-x"
    assert (ok["input_tokens"], ok["output_tokens"], ok["steps"]) == (1200, 80, 4)
    assert ok["stop_reason"] == "max_turns"
    assert len(ok["prompt"]) == 4000 and len(ok["system_prompt"]) == 4000
    assert failed["stop_reason"] == "error" and failed["model"] == "m/x"


def test_history_rotates_past_its_size(tmp_path, monkeypatch):
    from openprogram.state.memory.management import agent
    from openprogram.state.memory.workspace_layout import runtime_dir

    monkeypatch.setattr(agent, "HISTORY_ROTATE_BYTES", 100)
    path = runtime_dir(tmp_path) / "agent-history.jsonl"
    path.parent.mkdir(parents=True)
    path.with_name("agent-history.jsonl.1").write_text("older\n")
    path.write_text("x" * 200 + "\n")
    agent._record_trajectory(tmp_path, "write", "s", "p", _result())
    assert path.with_name("agent-history.jsonl.1").read_text().startswith("xxx")
    assert len(path.read_text().splitlines()) == 1


def test_usage_events_carry_the_stage_as_their_label(tmp_path, monkeypatch):
    from openprogram.models import lower_layers
    from openprogram.models.usage.context import current_usage_context
    from openprogram.state.facts import model as model_facts
    from openprogram.state.memory.management import agent
    from openprogram.state.memory.management.config import MemoryConfig

    monkeypatch.setitem(model_facts._providers, "usage_scope", lower_layers._usage_scope)
    monkeypatch.setattr(agent, "management_tools", lambda workspace, audit: [])
    labels = []

    class Writer:
        model = SimpleNamespace(provider="anthropic", id="claude-x")

        def run(self, **_kwargs):
            context = current_usage_context()
            labels.append((context.call_kind, context.call_label))
            return _result()

    for stage in ("write", "organize", "organize-repair"):
        agent._turn(
            Writer(), SimpleNamespace(stage_dir=tmp_path), [], prompt="p",
            system_prompt="s", config=MemoryConfig(), history_dir=tmp_path,
            stage=stage, usage_logger=None,
        )
    assert labels == [
        ("memory", "write"), ("memory", "organize"), ("memory", "organize-repair"),
    ]
    assert agent.model_name(Writer()) == "anthropic/claude-x"


# -- the trigger --------------------------------------------------------------


def test_the_watcher_organizes_only_memories_that_are_due(repo, monkeypatch):
    import openprogram.state.memory as memory
    from openprogram.state.memory import organizing, project_layer, scheduler, store
    from openprogram.state.memory import session_watcher
    from openprogram.state.memory.runtime.state import RuntimeStateStore

    monkeypatch.setattr(memory, "is_enabled", lambda: True)
    monkeypatch.setattr(store, "ensure", lambda: repo)
    monkeypatch.setattr(scheduler, "_agent_spaces", lambda: iter(()))
    monkeypatch.setattr(project_layer, "project_roots", lambda: [])
    ran = []
    monkeypatch.setattr(
        organizing, "organize_changed",
        lambda root, *, model=None: ran.append(root) or {"status": "ok"},
    )
    # Nothing written since: one state read, no pass.
    assert scheduler.organize_due_spaces() == {"personal": {"status": "not_due"}}
    assert ran == []

    state = RuntimeStateStore(repo).load()
    state.local_batches = 20
    RuntimeStateStore(repo).save(state)
    session_watcher.organize_after_scan()
    assert ran == [repo]

    def broken():
        raise RuntimeError("boom")

    monkeypatch.setattr(scheduler, "organize_due_spaces", broken)
    session_watcher.organize_after_scan()  # never raises
