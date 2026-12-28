"""History lists a project's workbenches: every .canvas file in its folder."""
import json
import os
from pathlib import Path

import pytest

from openprogram.host._platform.filesystem import filesystem_path
from tests.support.links import folder_link


def _canvas(path, nodes):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"nodes": nodes, "edges": []}), encoding="utf-8")


def test_every_canvas_is_found_with_a_thumbnail_layout_and_skipped_folders_stay_skipped(tmp_path):
    from openprogram.host.resources.workbench_files import find_workbenches

    _canvas(tmp_path / "workbenches" / "Ideas.canvas", [
        {"id": "g", "type": "group", "x": 0, "y": 0, "width": 500, "height": 300, "color": "4"},
        {"id": "a", "type": "text", "text": "hi", "x": 10, "y": 10, "width": 100, "height": 60},
        {"id": "b", "type": "file", "file": "a.pdf", "x": 200, "y": 10, "width": 100, "height": 60},
    ])
    _canvas(tmp_path / "deep" / "er" / "Plan.CANVAS", [])
    for skipped in ("node_modules/pkg", ".git", ".hidden", "build"):
        _canvas(tmp_path / skipped / "No.canvas", [])
    (tmp_path / "broken.canvas").write_text("{not json", encoding="utf-8")
    folder_link(tmp_path / "workbenches", tmp_path / "linked")
    old = tmp_path / "deep" / "er" / "Plan.CANVAS"
    os.utime(old, (1, 1))

    result = find_workbenches(str(tmp_path))
    assert result["truncated"] is False
    paths = [item["path"] for item in result["items"]]
    assert sorted(paths) == ["broken.canvas", "deep/er/Plan.CANVAS", "workbenches/Ideas.canvas"]
    assert paths[-1] == "deep/er/Plan.CANVAS", "newest first"
    ideas = next(item for item in result["items"] if item["path"] == "workbenches/Ideas.canvas")
    assert ideas["name"] == "Ideas"
    assert ideas["cards"] == 2, "a group frames cards and is not one"
    assert ideas["kinds"] == {"group": 1, "text": 1, "file": 1}
    assert ideas["layout"][0] == {"type": "group", "x": 0.0, "y": 0.0, "w": 500.0, "h": 300.0, "color": "4"}
    broken = next(item for item in result["items"] if item["path"] == "broken.canvas")
    assert broken["cards"] == 0 and broken["layout"] == []


def test_a_walk_that_runs_long_says_it_stopped(tmp_path):
    from openprogram.host.resources.workbench_files import find_workbenches

    for index in range(30):
        _canvas(tmp_path / f"d{index}" / "x.canvas", [])
    result = find_workbenches(str(tmp_path), max_entries=10)
    assert result["truncated"] is True
    assert len(result["items"]) < 30


def test_the_project_route_lists_workbenches_for_a_reader(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes import projects

    _canvas(tmp_path / "Board.canvas", [])
    monkeypatch.setattr(projects, "_require_project_owner", lambda request, **kwargs: ({}, None))
    monkeypatch.setattr("openprogram.interfaces.server.websocket_actions.files.remote.target", lambda pid: None)
    monkeypatch.setattr("openprogram.interfaces.server.websocket_actions.files.query._project_info",
                        lambda pid: (str(tmp_path), "P", None) if pid == "p1" else (None, None, "unknown project"))
    app = FastAPI()
    projects.register(app)
    with TestClient(app) as client:
        listed = client.get("/api/projects/p1/workbenches")
        assert listed.status_code == 200
        assert [item["path"] for item in listed.json()["items"]] == ["Board.canvas"]
        assert client.get("/api/projects/nope/workbenches").status_code == 404


@pytest.mark.parametrize("descending", [False, True])
def test_a_workbench_near_the_top_is_found_before_a_deep_tree_runs_the_walk_out(tmp_path, monkeypatch, descending):
    from contextlib import contextmanager
    from openprogram.host.resources import workbench_files

    for name in ("a_deep", "z_deep"):
        deep = tmp_path / name
        for depth in range(40):
            deep = deep / f"level{depth}"
            os.makedirs(filesystem_path(deep))
            for index in range(3):
                Path(filesystem_path(deep / f"filler{index}.txt")).write_text("x")
    _canvas(tmp_path / "m_top" / "Board.canvas", [])
    real = os.scandir

    @contextmanager
    def ordered(path):
        with real(path) as entries:
            yield sorted(entries, key=lambda entry: entry.name, reverse=descending)

    monkeypatch.setattr(workbench_files.os, "scandir", ordered)
    result = workbench_files.find_workbenches(str(tmp_path), max_entries=40)
    assert result["truncated"] is True
    assert [item["path"] for item in result["items"]] == ["m_top/Board.canvas"]


def test_project_workbench_crud_and_pin_routes(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes import projects
    from openprogram.interfaces.server.websocket_actions.files import mutations as files_mutations

    monkeypatch.setattr(projects, "_require_project_owner", lambda request, **kwargs: ({}, None))
    monkeypatch.setattr("openprogram.interfaces.server.websocket_actions.files.remote.target", lambda pid: None)
    monkeypatch.setattr("openprogram.interfaces.server.websocket_actions.files.query._project_info",
                        lambda pid: (str(tmp_path), "P", None) if pid == "p1" else (None, None, "unknown project"))
    monkeypatch.setattr(
        files_mutations,
        "_resolve_entry",
        lambda pid, rel: (str(tmp_path / rel), None) if ".." not in rel else (None, "invalid path"),
    )
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / ".state")

    (tmp_path / "notes.md").write_text("# Notes\n", encoding="utf-8")
    outside = tmp_path.parent / f"outside-{tmp_path.name}.txt"
    outside.write_text("secret", encoding="utf-8")

    app = FastAPI()
    projects.register(app)
    try:
        with TestClient(app) as client:
            # Pin creates a default workbench when none exists
            pinned = client.post("/api/projects/p1/workbenches/pin", json={"kind": "text", "text": "Hello from chat"})
            assert pinned.status_code == 200
            body = pinned.json()
            assert body["created"] is True
            assert body["path"] == "workbenches/Workbench.canvas"

            # Pin a project file card into the same workbench
            pinned_file = client.post("/api/projects/p1/workbenches/pin", json={
                "kind": "file", "file": str(tmp_path / "notes.md"), "workbench_path": body["path"],
            })
            assert pinned_file.status_code == 200
            assert pinned_file.json()["created"] is False

            # Pin rejects files outside the project root
            outside_res = client.post("/api/projects/p1/workbenches/pin", json={"kind": "file", "file": str(outside)})
            assert outside_res.status_code == 400
            assert outside_res.json()["code"] == "OUTSIDE_PROJECT"

            # Rename within folder
            renamed = client.post("/api/projects/p1/workbenches/rename", json={
                "path": "workbenches/Workbench.canvas", "name": "Research",
            })
            assert renamed.status_code == 200
            assert renamed.json()["path"] == "workbenches/Research.canvas"

            # Reject path traversal
            bad = client.post("/api/projects/p1/workbenches/rename", json={
                "path": "../escape.canvas", "name": "Nope",
            })
            assert bad.status_code == 400

            # Duplicate picks free sibling name
            dup = client.post("/api/projects/p1/workbenches/duplicate", json={"path": "workbenches/Research.canvas"})
            assert dup.status_code == 200
            assert dup.json()["path"] == "workbenches/Research copy.canvas"
            dup2 = client.post("/api/projects/p1/workbenches/duplicate", json={"path": "workbenches/Research.canvas"})
            assert dup2.status_code == 200
            assert dup2.json()["path"] == "workbenches/Research copy 2.canvas"

            # Delete moves to recoverable trash
            deleted = client.post("/api/projects/p1/workbenches/delete", json={"path": dup2.json()["path"]})
            assert deleted.status_code == 200
            assert deleted.json()["trash_entry_id"]
            assert not (tmp_path / dup2.json()["path"]).exists()
    finally:
        outside.unlink(missing_ok=True)


def test_session_and_terminal_cards_sizing_summary_and_thumbnails(tmp_path):
    from openprogram.host.resources.workbench_files import (
        add_canvas_nodes,
        canvas_summary,
        default_node_size,
        empty_canvas,
        summary,
        write_canvas_atomic,
    )

    assert default_node_size({"type": "session", "sessionId": "s1"}) == (460, 560)
    assert default_node_size({"type": "terminal"}) == (560, 360)

    with pytest.raises(ValueError, match="sessionId"):
        add_canvas_nodes(empty_canvas(), [{"type": "session"}])

    doc, added = add_canvas_nodes(empty_canvas(), [
        {"type": "session", "sessionId": "local_1", "title": "Chat A", "custom": True},
        {"type": "terminal", "cwd": "/tmp/proj", "label": "Shell", "terminalId": "t1"},
    ])
    assert len(added) == 2
    assert doc["nodes"][0]["custom"] is True

    overview = canvas_summary(doc)
    assert overview["node_count"] == 2
    assert overview["kinds"] == {"session": 1, "terminal": 1}
    assert overview["nodes"][0]["sessionId"] == "local_1"
    assert overview["nodes"][0]["title"] == "Chat A"
    assert overview["nodes"][1]["cwd"] == "/tmp/proj"
    assert overview["nodes"][1]["label"] == "Shell"
    assert overview["nodes"][1]["terminalId"] == "t1"

    target = tmp_path / "Live.canvas"
    write_canvas_atomic(str(target), doc, notify=False)
    thumb = summary(str(target))
    assert thumb["cards"] == 2
    assert thumb["kinds"] == {"session": 1, "terminal": 1}
    assert [entry["type"] for entry in thumb["layout"]] == ["session", "terminal"]


def test_write_canvas_atomic_expected_mtime_conflict_and_lock(tmp_path):
    import os
    import threading
    from openprogram.host.resources.workbench_files import (
        CanvasConflictError,
        add_canvas_nodes,
        empty_canvas,
        read_canvas_with_mtime,
        workbench_lock,
        write_canvas_atomic,
    )

    target = tmp_path / "Race.canvas"
    write_canvas_atomic(str(target), empty_canvas(), notify=False)
    doc1, stale_mtime = read_canvas_with_mtime(str(target))

    # Simulate an external edit advancing mtime.
    other, _ = add_canvas_nodes(doc1, [{"type": "text", "text": "external"}])
    write_canvas_atomic(str(target), other, notify=False)
    os.utime(target, (stale_mtime + 2.0, stale_mtime + 2.0))

    mine, _ = add_canvas_nodes(doc1, [{"type": "text", "text": "mine"}])
    with pytest.raises(CanvasConflictError):
        write_canvas_atomic(str(target), mine, notify=False, expected_mtime=stale_mtime)
    assert len(read_canvas_with_mtime(str(target))[0]["nodes"]) == 1
    assert read_canvas_with_mtime(str(target))[0]["nodes"][0]["text"] == "external"

    # Concurrent in-process edits serialized by workbench_lock lose zero updates.
    write_canvas_atomic(str(target), empty_canvas(), notify=False)
    barrier = threading.Barrier(6)

    def append_one(idx: int) -> None:
        barrier.wait()
        with workbench_lock(str(target)):
            cur, mtime = read_canvas_with_mtime(str(target))
            updated, _ = add_canvas_nodes(cur, [{"type": "text", "text": f"card-{idx}"}])
            write_canvas_atomic(str(target), updated, notify=False, expected_mtime=mtime)

    threads = [threading.Thread(target=append_one, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    final_doc, _ = read_canvas_with_mtime(str(target))
    assert sorted(n["text"] for n in final_doc["nodes"]) == [f"card-{i}" for i in range(6)]

