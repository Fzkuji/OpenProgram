"""Tests for ergonomic Memory tools (`memory_update` shorthand, layer routing,
`memory_search(layer=...)`, concise `memory_get()` overview, citation telemetry,
and resident tool promotion).
"""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.programs import DEFERRED_DEFAULT_TOOLS, RESIDENT_TOOLS
from openprogram.programs.tools.knowledge.memory import memory as mem_tool
from openprogram.runtime.execution import run_control as execution_run_control
from openprogram.state.memory import store


@pytest.fixture
def dual_memory(tmp_path: Path, monkeypatch, chats):
    """Set up isolated personal + project memory roots with a live chat turn."""
    import openprogram.state.paths as paths
    from openprogram.state.store.project import project_store

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    personal_root = store.ensure()
    project_root = (tmp_path / "projects" / "proj-x" / "memory").resolve()
    project_root.mkdir(parents=True)

    proj_obj = SimpleNamespace(id="proj-x", name="Project X", path=str(tmp_path / "repo-x"), is_default=False)
    monkeypatch.setattr(
        project_store, "project_for_session",
        lambda sid: proj_obj if sid == "sess-1" else None,
    )
    monkeypatch.setattr(project_store, "list_projects", lambda: [proj_obj])
    monkeypatch.setattr(project_store, "get_project", lambda pid: proj_obj if pid == "proj-x" else None)

    chats.say("sess-1", "msg-1", "Please remember my preferences and project notes.")
    monkeypatch.setattr(mem_tool, "_turn", lambda: ("sess-1", "msg-1"))
    monkeypatch.setattr(mem_tool, "authority_from_message", lambda _sid, _tid: {
        "speaker_kind": "owner",
        "speaker_id": "local-owner",
        "speaker_display": "Owner",
        "principal_id": "owner:local",
        "authority_tier": "owner",
        "interaction": "chat",
    })
    token = execution_run_control.set_current_session_id("sess-1")
    try:
        yield personal_root, project_root
    finally:
        execution_run_control.reset_current_session_id(token)


def test_core_memory_tools_are_resident_not_deferred():
    for name in ("memory_search", "memory_get", "memory_update", "search_sessions", "list_sessions"):
        assert name in RESIDENT_TOOLS
        assert name not in DEFERRED_DEFAULT_TOOLS


def test_memory_update_shorthand_remember_kind_and_forget(dual_memory):
    personal_root, _project_root = dual_memory

    saved = mem_tool.memory_update(
        remember="User prefers concise bullet points for status summaries.",
        kind="preference",
    )
    assert "Saved" in saved or "topics/preferences.md" in saved
    prefs = (personal_root / "topics" / "preferences.md").read_text(encoding="utf-8")
    assert "User prefers concise bullet points" in prefs
    assert "Time: `undated`" in prefs
    assert "/s/sess-1#msg-1" in prefs

    # Extract allocated block ID from the response and delete via `forget_id` shorthand.
    import re
    payload = json.loads(saved)
    assert payload["ok"] is True
    match = re.search(r"\s\^([A-Za-z0-9_-]+)", prefs)
    assert match is not None
    block_id = match.group(1)

    deleted = mem_tool.memory_update(forget_id=block_id, layer="personal")
    assert json.loads(deleted)["ok"] is True
    assert not (personal_root / "topics" / "preferences.md").exists()


def test_memory_update_content_alias_and_topic_path_normalization(dual_memory):
    personal_root, _project_root = dual_memory

    out = mem_tool.memory_update(
        content="Deployments run on Fridays only after CI passes.",
        topic_path="work/deploy",
        headings=["Release Policy"],
        layer="personal",
    )
    assert "error" not in out.lower()
    target = personal_root / "topics" / "work" / "deploy.md"
    assert target.is_file()
    text = target.read_text(encoding="utf-8")
    assert "## Release Policy" in text or "# Release Policy" in text
    assert "Deployments run on Fridays" in text


def test_memory_update_respects_explicit_personal_layer_when_project_is_empty(dual_memory):
    """Regression guard for the empty-project silent routing trap."""
    personal_root, project_root = dual_memory

    # Session belongs to proj-x whose memory dir is currently empty (no topics yet),
    # with project_writes enabled by default.
    out = mem_tool.memory_update(
        remember="User lives in Tokyo.",
        kind="profile",
        layer="personal",
    )
    assert json.loads(out)["ok"] is True
    assert (personal_root / "topics" / "profile.md").is_file()
    assert "User lives in Tokyo." in (personal_root / "topics" / "profile.md").read_text(encoding="utf-8")
    # Project memory must remain untouched!
    assert not (project_root / "topics" / "profile.md").exists()

    # Now explicitly writing to scope="project" creates project memory on first write.
    out2 = mem_tool.memory_update(
        remember="Project X uses Rust 1.85.",
        topic_path="topics/stack.md",
        scope="project",
    )
    assert json.loads(out2)["ok"] is True
    assert (project_root / "topics" / "stack.md").is_file()
    assert "Project X uses Rust 1.85." in (project_root / "topics" / "stack.md").read_text(encoding="utf-8")


def test_memory_search_layer_filter_isolates_project_and_personal(dual_memory):
    personal_root, project_root = dual_memory

    assert json.loads(mem_tool.memory_update(
        remember="Personal coffee preference is espresso roast.",
        topic_path="topics/coffee.md",
        layer="personal",
    ))["ok"] is True
    assert json.loads(mem_tool.memory_update(
        remember="Project coffee machine uses espresso beans.",
        topic_path="topics/office.md",
        layer="project",
    ))["ok"] is True

    both = mem_tool.memory_search("espresso")
    assert "Personal coffee preference" in both
    assert "Project coffee machine" in both

    only_project = mem_tool.memory_search("espresso", layer="project")
    assert "Project coffee machine" in only_project
    assert "Personal coffee preference" not in only_project

    only_personal = mem_tool.memory_search("espresso", layer="personal")
    assert "Personal coffee preference" in only_personal
    assert "Project coffee machine" not in only_personal


def test_memory_get_overview_caps_large_topic_lists(dual_memory):
    personal_root, _project_root = dual_memory
    topics = personal_root / "topics"
    for i in range(40):
        folder = "alpha" if i < 20 else "beta"
        p = topics / folder / f"note_{i:02d}.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(
            f"# Note {i}\n\nFact {i}.[^e-a1b2c3d4{i:02d}] ^blk{i:04d}\n\n"
            f"[^e-a1b2c3d4{i:02d}]: Time: `2026-01-01`; Sources: [chat](/s/sess-1#msg-1)\n",
            encoding="utf-8",
        )

    overview = mem_tool.memory_get()
    assert "40 topic file(s) total (showing first 30)" in overview
    assert "10 more topic file(s) omitted" in overview
    assert "folders:" in overview


def test_memory_get_records_explicit_read_citations(dual_memory, monkeypatch):
    personal_root, _project_root = dual_memory
    p = personal_root / "topics" / "billing.md"
    p.write_text(
        "# Billing\n\n"
        "Billing uses Postgres 17 in Frankfurt.[^e-1111222233] ^bill0001\n\n"
        "[^e-1111222233]: Time: `2026-03-01`; Sources: [billing](/s/sess-1#msg-1)\n",
        encoding="utf-8",
    )

    recorded: list[tuple[Path, list[str], dict[str, str] | None]] = []
    from openprogram.state.memory.runtime import recall_usage

    def fake_record(root, ids, *, topic_by_block=None):
        recorded.append((Path(root), list(ids), dict(topic_by_block or {})))

    monkeypatch.setattr(recall_usage, "record_citations", fake_record)

    out = mem_tool.memory_get(path="topics/billing.md#^bill0001")
    assert "Postgres 17" in out
    assert len(recorded) == 1
    root_arg, ids_arg, topic_map = recorded[0]
    assert root_arg.resolve() == personal_root.resolve()
    assert ids_arg == ["bill0001"]
    assert topic_map == {"bill0001": "topics/billing.md"}
