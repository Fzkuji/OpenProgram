"""The memory writer's tools reach its staged workspace and nothing else.

There is no shell: Read, Write, Edit, Move, Delete, Grep and Glob each take
a workspace path and refuse one that resolves outside it, so a writer that
gets lost cannot wander the machine.
"""
from __future__ import annotations

import asyncio

import pytest


@pytest.fixture
def managed(tmp_path):
    from openprogram.state.memory.management.tools import management_tools
    from openprogram.state.memory.management.workspace import MemoryWorkspace

    workspace = MemoryWorkspace(tmp_path / "memory")
    audit = []
    try:
        yield workspace, audit, {
            definition.name: definition.handler
            for definition in management_tools(workspace, audit)
        }
    finally:
        workspace.close()


def _call(handler, **arguments):
    return asyncio.run(handler(arguments))


def _text(result) -> str:
    return result["content"][0]["text"]


def test_the_writer_gets_file_tools_and_no_shell(managed):
    from openprogram.state.memory.management.tools import TOOLS

    _, _, handlers = managed
    names = {"ApplyRecords", "Read", "Write", "Edit", "Move", "Delete", "Grep", "Glob"}
    assert set(handlers) == names
    assert {entry["function"]["name"] for entry in TOOLS} == names


def test_nested_agent_receives_managed_file_replacements(managed):
    workspace, _, handlers = managed
    path = workspace.stage_dir / "topics" / "facts.md"
    written = _call(handlers["Write"], file_path=str(path), content="alpha\n")
    assert not written["is_error"]
    edited = _call(
        handlers["Edit"], file_path=str(path), old_string="alpha",
        new_string="beta",
    )
    assert not edited["is_error"]
    read = _call(handlers["Read"], file_path=str(path))
    assert not read["is_error"] and "beta" in _text(read)


def test_every_tool_refuses_a_path_outside_the_workspace(managed, tmp_path):
    _workspace, _, handlers = managed
    outside = tmp_path / "outside.txt"
    outside.write_text("secret\n", encoding="utf-8")
    calls = [
        ("Read", {"file_path": str(outside)}),
        ("Write", {"file_path": str(outside), "content": "x"}),
        ("Edit", {"file_path": str(outside), "old_string": "secret", "new_string": "x"}),
        ("Delete", {"file_path": str(outside)}),
        ("Grep", {"pattern": "secret", "path": str(tmp_path)}),
        ("Read", {"file_path": "../../outside.txt"}),
    ]
    for name, arguments in calls:
        result = _call(handlers[name], **arguments)
        assert result["is_error"], (name, result)
        assert "outside the managed memory workspace" in _text(result)
    assert outside.read_text(encoding="utf-8") == "secret\n"
    assert _text(_call(handlers["Glob"], pattern=str(tmp_path / "*"))) == "(no matches)"


def test_write_and_edit_reach_only_topics_and_the_map(managed):
    workspace, _, handlers = managed
    assert not _call(handlers["Write"], file_path="MEMORY.md", content="# Memory\n")["is_error"]
    for target in ("timeline/2026.md", "notes.txt", "topics/data.json", ".scriptorium/state.json"):
        result = _call(handlers["Write"], file_path=target, content="x")
        assert result["is_error"], target
        assert "is not a file memory writes" in _text(result)
        assert not (workspace.stage_dir / target).exists()
    result = _call(handlers["Edit"], file_path="timeline/2026.md", old_string="a", new_string="b")
    assert result["is_error"] and "is not a file memory writes" in _text(result)


def test_glob_lists_a_folder_like_ls(managed):
    workspace, _, handlers = managed
    topics = workspace.stage_dir / "topics"
    (topics / "people").mkdir()
    (topics / "people" / "dave.md").write_text("# Dave\n", encoding="utf-8")
    (topics / "travel.md").write_text("# Travel\n", encoding="utf-8")
    for pattern in ("topics", "topics/", "topics/*"):
        assert _text(_call(handlers["Glob"], pattern=pattern)).splitlines() == [
            "topics/people/", "topics/travel.md",
        ]


def test_delete_removes_a_topic_and_its_emptied_folder(managed):
    workspace, _, handlers = managed
    topics = workspace.stage_dir / "topics"
    (topics / "trips" / "japan").mkdir(parents=True)
    (topics / "trips" / "japan" / "plan.md").write_text("# Plan\n", encoding="utf-8")
    result = _call(handlers["Delete"], file_path="topics/trips/japan/plan.md")
    assert not result["is_error"], result
    assert _text(result) == "Deleted topics/trips/japan/plan.md"
    assert not (topics / "trips").exists() and topics.is_dir()


def test_delete_refuses_what_is_not_a_topic_or_not_ours(managed):
    workspace, _, handlers = managed
    topics = workspace.stage_dir / "topics"
    (topics / "full").mkdir()
    (topics / "full" / "note.md").write_text("# Note\n", encoding="utf-8")
    (topics / "ext.md").write_text("# Ext\n", encoding="utf-8")
    workspace.outside = {"ext.md"}
    (workspace.stage_dir / "MEMORY.md").write_text("# Map\n", encoding="utf-8")
    refused = {
        "MEMORY.md": "not under topics/",
        "topics": "not under topics/",
        "topics/full": "still holds files",
        "topics/ext.md": "written outside OpenProgram",
        "topics/none.md": "does not exist",
    }
    for path, reason in refused.items():
        result = _call(handlers["Delete"], file_path=path)
        assert result["is_error"] and reason in _text(result), (path, result)
    assert (topics / "ext.md").is_file() and (workspace.stage_dir / "MEMORY.md").is_file()
