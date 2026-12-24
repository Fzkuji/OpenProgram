"""A file opened from the Explorer outside every project: shown, named in a message, and nothing beside it."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.state import opened_files
from openprogram.state.store.project import project_store


@pytest.fixture
def loose(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    root.mkdir()
    monkeypatch.setenv("OPENPROGRAM_PROJECT_ROOT", str(root))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    folder = tmp_path / "loose files"
    folder.mkdir()
    (folder / "notes 1.md").write_text("hello", encoding="utf-8")
    (folder / "private.txt").write_text("not opened", encoding="utf-8")
    return folder


def _client() -> TestClient:
    from openprogram.interfaces.server.routes.files import file_search

    app = FastAPI()
    file_search.register(app)
    return TestClient(app)


def test_only_the_opened_file_becomes_readable(loose) -> None:
    client, path = _client(), str(loose / "notes 1.md")
    assert client.get("/api/file-read", params={"path": path}).status_code == 403
    before = [project.id for project in project_store.list_projects()]
    assert client.post("/api/files/opened", json={"path": path}).json() == {"path": str((loose / "notes 1.md").resolve())}
    assert [project.id for project in project_store.list_projects()] == before, "its folder is no project"
    assert client.get("/api/file-read", params={"path": path}).json()["content"] == "hello"
    assert client.get("/api/file-raw", params={"path": path}).content == b"hello"
    resolved = client.get("/api/file-resolve", params={"path": path})
    assert resolved.json() == {"path": str((loose / "notes 1.md").resolve()), "size": 5}
    beside = {"path": str(loose / "private.txt")}
    assert client.get("/api/file-read", params=beside).status_code == 403
    assert client.get("/api/file-resolve", params=beside).status_code == 400


def test_what_is_no_file_is_refused_and_a_folder_in_its_place_opens_nothing(loose) -> None:
    client = _client()
    for path in (str(loose), str(loose / "gone.md"), "notes 1.md", "", None):
        assert client.post("/api/files/opened", json={"path": path}).status_code == 404, path
    target = loose / "turns.txt"
    target.write_text("x", encoding="utf-8")
    assert opened_files.remember(str(target)) == target.resolve()
    target.rename(loose / "moved.txt")
    target.mkdir()
    (target / "inner.txt").write_text("x", encoding="utf-8")
    assert opened_files.readable() == []
    assert client.get("/api/file-read", params={"path": str(target / "inner.txt")}).status_code == 403


def test_the_newest_are_kept_once(loose, monkeypatch) -> None:
    monkeypatch.setattr(opened_files, "MAX_FILES", 2)
    names = ["a.txt", "b.txt", "a.txt", "c.txt"]
    for name in names:
        (loose / name).write_text("x", encoding="utf-8")
        opened_files.remember(str(loose / name))
    assert [path.name for path in opened_files.readable()] == ["c.txt", "a.txt"]


def test_an_api_key_and_a_page_bound_to_one_conversation_may_not_open_a_file(loose, monkeypatch) -> None:
    from openprogram.interfaces.server.routes.execution import lifecycle
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    path = str(loose / "notes 1.md")
    for actor, bound in (({"speaker_kind": sorted(SCOPED_SPEAKER_KINDS)[0]}, None), ({}, "s-1")):
        monkeypatch.setattr(lifecycle, "_actor_and_session", lambda _request, answer=(actor, bound): answer)
        assert _client().post("/api/files/opened", json={"path": path}).status_code == 403
    assert opened_files.readable() == []
