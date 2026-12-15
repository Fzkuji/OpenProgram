"""Workbenches and files a person adds to a conversation's Resources by hand."""
import pytest


def test_a_pinned_file_stays_listed_until_removed(tmp_path, monkeypatch):
    from openprogram.host.resources.pinned import PinnedResourceStore

    signalled = []
    monkeypatch.setattr("openprogram.host.resources.conversation_changes.changed", lambda *s, **k: signalled.append(s))
    store = PinnedResourceStore(tmp_path / "resources.db")
    row = store.add("session-a", "workbench", "./workbenches/Ideas.canvas", "project-1")
    assert row["target"] == "workbenches/Ideas.canvas"
    assert row["title"] == "Ideas.canvas"
    assert store.add("session-a", "workbench", "workbenches/Ideas.canvas", "project-1")["id"] == row["id"]
    store.add("session-a", "file", "docs/a.pdf", "project-1", "Paper")
    # A new store on the same file is a restart: the rows are still there.
    again = PinnedResourceStore(tmp_path / "resources.db")
    assert [(r["kind"], r["title"]) for r in again.list("session-a")] == [("workbench", "Ideas.canvas"), ("file", "Paper")]
    assert again.list("session-b") == []
    assert again.remove("session-b", row["id"]) is False, "another conversation cannot remove it"
    assert again.remove("session-a", row["id"]) is True
    assert [r["kind"] for r in again.list("session-a")] == ["file"]
    assert signalled and all(s == ("session-a",) for s in signalled)


@pytest.mark.parametrize("kind,target", [
    ("workbench", "notes.md"),
    ("file", "/etc/passwd"),
    ("file", "../secret.txt"),
    ("file", "a/../../b"),
    ("file", "C:/Windows/win.ini"),
    ("file", ""),
    ("web", "https://example.com"),
    ("file", 42),
])
def test_only_a_project_relative_file_can_be_pinned(tmp_path, kind, target):
    from openprogram.host.resources.pinned import InvalidPinnedResource, PinnedResourceStore

    with pytest.raises(InvalidPinnedResource):
        PinnedResourceStore(tmp_path / "resources.db").add("s", kind, target, "project-1")


def _app(tmp_path, monkeypatch, project="project-1"):
    from fastapi import FastAPI
    from openprogram.interfaces.server.routes.execution import processes

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: None)
    monkeypatch.setattr(
        "openprogram.runtime.execution.conversation_scope.conversation_execution_scope",
        lambda *args, **kwargs: ((), {}),
    )
    monkeypatch.setattr("openprogram.runtime.execution.projections.public.project_id_for_session", lambda sid: project)
    monkeypatch.setattr(processes, "_browser_pages", lambda: None)
    monkeypatch.setattr("openprogram.programs._host.ui.bindings.list_bindings", lambda sid: [])
    authorized = []
    monkeypatch.setattr(processes, "_authorize", lambda request, sid, record=None, stop=False: authorized.append((sid, stop)))
    app = FastAPI()
    processes.register(app)
    return app, authorized


def test_the_resources_route_adds_lists_and_removes_pinned_rows(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    app, authorized = _app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        added = client.post("/api/session/s1/resources/pinned", json={
            "kind": "workbench", "target": "workbenches/Board.canvas", "project_id": "project-1"})
        assert added.status_code == 200
        assert added.json()["source"] == "pinned"
        listed = client.get("/api/session/s1/resources").json()["items"]
        assert [(r["source"], r["kind"], r["target"], r["status"]) for r in listed] == [
            ("pinned", "workbench", "workbenches/Board.canvas", "open")]
        assert client.get("/api/session/s2/resources").json()["items"] == []
        assert client.delete(f"/api/session/s2/resources/pinned/{added.json()['id']}").status_code == 404
        assert client.delete(f"/api/session/s1/resources/pinned/{added.json()['id']}").status_code == 200
        assert client.get("/api/session/s1/resources").json()["items"] == []
    assert ("s1", True) in authorized, "changing the list needs the same right as stopping its work"


def test_a_file_from_another_project_or_of_the_wrong_shape_is_refused(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    app, _ = _app(tmp_path, monkeypatch)
    with TestClient(app) as client:
        other = client.post("/api/session/s1/resources/pinned", json={
            "kind": "file", "target": "a.txt", "project_id": "project-2"})
        assert other.status_code == 400
        bad = client.post("/api/session/s1/resources/pinned", json={
            "kind": "file", "target": "../a.txt", "project_id": "project-1"})
        assert bad.status_code == 400 and bad.json()["field"] == "target"
        assert client.get("/api/session/s1/resources").json()["items"] == []
