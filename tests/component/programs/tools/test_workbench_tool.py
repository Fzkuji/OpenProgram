"""Tests for the Agent `workbench` tool (JSON Canvas 1.0 `.canvas` boards)."""
from __future__ import annotations

import json

import pytest

from openprogram.programs.tools.interaction import workbench


def _allow_all_sandbox(monkeypatch):
    monkeypatch.setattr("openprogram.host.sandbox.validate_read_path", lambda path: None)
    monkeypatch.setattr("openprogram.host.sandbox.validate_write_path", lambda path: None)


def _call(action: str, **kwargs) -> dict:
    raw = workbench.execute(action=action, **kwargs)
    return json.loads(raw)


def test_tool_registered_in_interaction_and_spec_lists_actions():
    assert workbench.NAME == "workbench"
    enum = workbench.SPEC["parameters"]["properties"]["action"]["enum"]
    for expected in (
        "list_workbenches",
        "create",
        "read",
        "add_nodes",
        "update_nodes",
        "remove_nodes",
        "add_edges",
        "remove_edges",
        "auto_layout",
    ):
        assert expected in enum


def test_create_list_read_and_preserve_unknown_fields(tmp_path, monkeypatch):
    _allow_all_sandbox(monkeypatch)
    target = tmp_path / "workbenches" / "Plan"
    created = _call("create", path=str(target), nodes=[
        {"type": "text", "text": "Hello board", "customTag": "keep-me"},
        {"type": "folder", "file": "docs", "label": "Docs"},
    ])
    assert created["ok"] is True
    wb_path = created["path"]
    assert wb_path.endswith("Plan.canvas")

    # Refuse overwrite unless explicitly requested
    err = workbench._execute_result(action="create", path=wb_path)
    assert err.is_error is True

    # Inject an unknown top-level key and verify edits preserve it
    raw_doc = json.loads((tmp_path / "workbenches" / "Plan.canvas").read_text(encoding="utf-8"))
    raw_doc["x_obsidian_meta"] = {"version": 1}
    (tmp_path / "workbenches" / "Plan.canvas").write_text(json.dumps(raw_doc), encoding="utf-8")

    listed = _call("list_workbenches", root=str(tmp_path))
    assert [item["path"] for item in listed["items"]] == ["workbenches/Plan.canvas"]

    summary = _call("read", path=wb_path, detail="summary")
    assert summary["node_count"] == 2
    assert summary["edge_count"] == 0
    assert any(n["type"] == "file" and n["file"] == "docs/" for n in summary["nodes"])

    full = _call("read", path=wb_path, detail="full")
    assert full["document"]["x_obsidian_meta"] == {"version": 1}
    text_node = next(n for n in full["document"]["nodes"] if n["type"] == "text")
    assert text_node["customTag"] == "keep-me"


def test_nodes_edges_cascade_and_non_overlapping_auto_placement(tmp_path, monkeypatch):
    _allow_all_sandbox(monkeypatch)
    wb_path = str(tmp_path / "Board.canvas")
    _call("create", path=wb_path)

    added = _call("add_nodes", path=wb_path, nodes=[
        {"type": "text", "text": "First card"},
        {"type": "link", "url": "https://example.com"},
        {"type": "file", "file": "report.pdf"},
    ])
    n1, n2, n3 = added["added_ids"]
    doc = _call("read", path=wb_path, detail="full")["document"]
    rects = [(n["x"], n["y"], n["width"], n["height"]) for n in doc["nodes"]]
    # Ensure no two newly added cards overlap each other
    for i, (ax, ay, aw, ah) in enumerate(rects):
        for j, (bx, by, bw, bh) in enumerate(rects):
            if i >= j:
                continue
            overlap = ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah
            assert not overlap, f"nodes {i} and {j} overlap: {rects}"

    # Update node preserves id and unknown fields
    updated = _call("update_nodes", path=wb_path, nodes=[
        {"id": n1, "text": "Updated card", "color": "4"},
        {"id": "nonexistent", "text": "ignored"},
    ])
    assert updated["updated_ids"] == [n1]
    assert updated["missing_ids"] == ["nonexistent"]

    # Add edges, skipping duplicate, self-loop, and unknown endpoint
    edges = _call("add_edges", path=wb_path, edges=[
        {"fromNode": n1, "toNode": n2, "label": "next"},
        {"fromNode": n1, "toNode": n2},
        {"fromNode": n1, "toNode": n1},
        {"fromNode": n1, "toNode": "missing"},
        {"fromNode": n2, "toNode": n3},
    ])
    assert len(edges["added_ids"]) == 2
    assert len(edges["skipped"]) == 3
    e1, e2 = edges["added_ids"]

    # Remove one edge explicitly
    rem_e = _call("remove_edges", path=wb_path, ids=[e2])
    assert rem_e["removed_ids"] == [e2]

    # Remove node cascades remaining attached edge
    rem_n = _call("remove_nodes", path=wb_path, ids=[n1])
    assert rem_n["removed_ids"] == [n1]
    assert rem_n["removed_edges"] == 1
    after = _call("read", path=wb_path, detail="full")["document"]
    assert after["edges"] == []
    assert [n["id"] for n in after["nodes"]] == [n2, n3]


def test_auto_layout_wraps_groups_and_keeps_groups_first(tmp_path, monkeypatch):
    _allow_all_sandbox(monkeypatch)
    wb_path = str(tmp_path / "Grouped.canvas")
    _call("create", path=wb_path, nodes=[
        {"id": "g1", "type": "group", "label": "Group A", "x": 0, "y": 0, "width": 800, "height": 600},
        {"id": "c1", "type": "text", "text": "One", "x": 10, "y": 10, "width": 200, "height": 120},
        {"id": "c2", "type": "text", "text": "Two", "x": 20, "y": 20, "width": 200, "height": 120},
        {"id": "loose", "type": "text", "text": "Outside", "x": 950, "y": 900, "width": 200, "height": 100},
    ])
    laid = _call("auto_layout", path=wb_path, gap=24)
    assert laid["ok"] is True
    doc = _call("read", path=wb_path, detail="full")["document"]
    assert doc["nodes"][0]["id"] == "g1", "groups stay at the bottom z-order (front of array)"
    by_id = {n["id"]: n for n in doc["nodes"]}
    g1, c1, c2, loose = by_id["g1"], by_id["c1"], by_id["c2"], by_id["loose"]
    # Children stay contained in g1 and do not overlap
    for child in (c1, c2):
        assert child["x"] >= g1["x"]
        assert child["y"] >= g1["y"]
        assert child["x"] + child["width"] <= g1["x"] + g1["width"]
        assert child["y"] + child["height"] <= g1["y"] + g1["height"]
    assert not (
        c1["x"] < c2["x"] + c2["width"] and c2["x"] < c1["x"] + c1["width"]
        and c1["y"] < c2["y"] + c2["height"] and c2["y"] < c1["y"] + c1["height"]
    )
    assert loose["y"] >= g1["y"] + g1["height"]


def test_sandbox_violation_refuses_read_and_write(tmp_path, monkeypatch):
    from openprogram.runtime.permissions import refusal

    monkeypatch.setattr("openprogram.host.sandbox.validate_read_path", lambda path: "outside sandbox")
    monkeypatch.setattr("openprogram.host.sandbox.validate_write_path", lambda path: "outside sandbox")
    with pytest.raises(refusal.Refused):
        workbench.execute(action="list_workbenches", root=str(tmp_path))
    with pytest.raises(refusal.Refused):
        workbench.execute(action="create", path=str(tmp_path / "Denied.canvas"))


def test_session_and_terminal_nodes_add_read_and_validate(tmp_path, monkeypatch):
    _allow_all_sandbox(monkeypatch)
    wb_path = str(tmp_path / "Live.canvas")
    _call("create", path=wb_path)

    # Missing sessionId is rejected with a tool error
    bad = workbench._execute_result(action="add_nodes", path=wb_path, nodes=[
        {"type": "session", "title": "Broken"},
    ])
    assert bad.is_error is True
    assert "sessionId" in (bad.text or "")

    added = _call("add_nodes", path=wb_path, nodes=[
        {"type": "session", "sessionId": "local_abc123", "title": "Design review"},
        {"type": "terminal", "cwd": "/repo", "label": "Dev shell", "terminalId": "term_1"},
    ])
    assert len(added["added_ids"]) == 2

    summary = _call("read", path=wb_path, detail="summary")
    assert summary["node_count"] == 2
    assert summary["kinds"] == {"session": 1, "terminal": 1}
    sess = next(n for n in summary["nodes"] if n["type"] == "session")
    term = next(n for n in summary["nodes"] if n["type"] == "terminal")
    assert sess["sessionId"] == "local_abc123"
    assert sess["title"] == "Design review"
    assert (sess["width"], sess["height"]) == (460.0, 560.0)
    assert term["cwd"] == "/repo"
    assert term["label"] == "Dev shell"
    assert term["terminalId"] == "term_1"
    assert (term["width"], term["height"]) == (560.0, 360.0)


def test_read_actions_use_shared_locks_and_writes_reserve_exclusively(tmp_path):
    import asyncio
    from types import SimpleNamespace
    from openprogram.runtime.permissions import file_reservations, tool_profiles

    wb_path = str(tmp_path / "Shared.canvas")
    profile = tool_profiles.profile(workbench.NAME)
    assert profile is not None and profile.written_paths is not None
    assert profile.written_paths({"action": "read", "path": wb_path}) == []
    assert profile.written_paths({"action": "list_workbenches", "root": str(tmp_path)}) == []
    assert profile.written_paths({"action": "add_nodes", "path": wb_path}) == [wb_path]
    assert profile.written_paths({"action": "create", "path": str(tmp_path / "New")}) == [str(tmp_path / "New.canvas")]

    fake_tool = SimpleNamespace(name=workbench.NAME, _path_params={"path": "read", "root": "read"})
    read_files = file_reservations._files(fake_tool, {"action": "read", "path": wb_path})
    write_files = file_reservations._files(fake_tool, {"action": "add_nodes", "path": wb_path})
    assert len(read_files) == 1 and read_files[0].write is False
    assert len(write_files) == 1 and write_files[0].write is True
    assert not read_files[0].overlaps(read_files[0])
    assert read_files[0].overlaps(write_files[0])

    async def verify_parallel_reads() -> None:
        entered = asyncio.Event()
        both = asyncio.Event()
        count = 0

        async def reader(owner: str) -> None:
            nonlocal count
            async with file_reservations.reserve(owner, fake_tool, {"action": "read", "path": wb_path}, None):
                count += 1
                if count == 2:
                    both.set()
                else:
                    entered.set()
                    await asyncio.wait_for(both.wait(), timeout=2.0)

        await asyncio.gather(reader("r1"), reader("r2"))
        assert count == 2

    asyncio.run(verify_parallel_reads())
