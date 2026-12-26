"""What shows a file or a folder is told when it changes on disk, by the key its answer named."""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.host import file_changes
from openprogram.host._platform import changes, file_events
from openprogram.host._platform.filesystem import resolved_path
from openprogram.interfaces.server.routes.files import documents, upload
from openprogram.interfaces.server.websocket_actions.files import mutations, query, shared
from openprogram.state.store.project import project_store
from tests.support.file_notices import Notices, tell


@pytest.fixture(autouse=True)
def forget():
    file_changes._forget_all()
    yield
    file_changes._forget_all()


def test_a_followed_file_changing_publishes_its_key_and_its_neighbours_do_not(tmp_path):
    report = tmp_path / "report.md"
    report.write_text("one", encoding="utf-8")
    key = file_changes.follow(report)
    assert key == file_changes.key_of(report)
    with changes.listen(file_changes.TOPIC) as listener:
        tell(tmp_path / "notes.md")
        assert listener.wait(0) == set()
        tell(tmp_path / "report.md")
        assert listener.wait(0) == {f"{file_changes.TOPIC}:{key}"}


def test_two_files_in_one_folder_are_told_apart(tmp_path):
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    for path in (first, second):
        path.write_text("x", encoding="utf-8")
    keys = file_changes.follow(first), file_changes.follow(second)
    assert file_changes.follow(first) == keys[0], "following again is the same key"
    with changes.listen(file_changes.TOPIC) as listener:
        tell(tmp_path / "b.txt")
        assert listener.wait(0) == {f"{file_changes.TOPIC}:{keys[1]}"}


def test_only_the_newest_files_stay_followed(tmp_path, monkeypatch):
    monkeypatch.setattr(file_changes, "LIMIT", 2)
    paths = [tmp_path / f"{n}.txt" for n in range(3)]
    for path in paths:
        path.write_text("x", encoding="utf-8")
        file_changes.follow(path)
    with changes.listen(file_changes.TOPIC) as listener:
        tell(tmp_path / "0.txt")
        assert listener.wait(0) == set(), "the oldest file is let go"
        tell(tmp_path / "2.txt")
        assert listener.wait(0) == {f"{file_changes.TOPIC}:{file_changes.key_of(paths[2])}"}


def test_following_another_file_of_a_folder_leaves_no_moment_unwatched(tmp_path, monkeypatch):
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    watched = lambda: [entry.names for entry in file_changes._folders.values()]  # noqa: E731
    file_changes.follow(first)
    seen = []
    close = changes.Watched.close
    monkeypatch.setattr(changes.Watched, "close", lambda self: seen.append((self.names, *watched())) or close(self))
    file_changes.follow(second)
    assert seen == [({"a.txt"}, {"a.txt", "b.txt"})]


def test_a_change_between_two_looks_outlives_following_another_file(tmp_path, monkeypatch):
    """Where the folder is looked at and not watched, the new registration looks back to the last look."""
    monkeypatch.setattr(file_events, "_WATCH_HOLDS_FOLDERS", True)
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    for path in (first, second):
        path.write_text("x", encoding="utf-8")
    file_changes.follow(first)
    [before] = file_changes._folders.values()
    before.since = 1.0
    file_changes.follow(second)
    [after] = file_changes._folders.values()
    assert after is not before and after.compared and after.since == 1.0


@pytest.fixture
def project(tmp_path, monkeypatch):
    """The folder of the project ``p1``, with the folder ``docs`` and ``docs/a.txt`` in it."""
    root = tmp_path / "project"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "a.txt").write_text("one", encoding="utf-8")
    monkeypatch.setattr(project_store, "get_project", lambda project_id: SimpleNamespace(
        id=project_id, path=str(root), is_default=True, name="p1"))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    return root


def _shown(path: str) -> str:
    """The key that the listing of a folder names."""
    return f"{file_changes.TOPIC}:{query._tree_query('p1', path, None, None, None, None)['watch']}"


def test_a_write_in_a_shown_folder_tells_the_key_its_listing_named(project):
    root, docs = _shown(""), _shown("docs")
    assert root != docs and _shown("docs") == docs
    file = f"{file_changes.TOPIC}:{mutations._read_file('p1', 'docs/a.txt')['watch']}"
    with changes.listen(file_changes.TOPIC) as listener:
        for path, told in (("docs/made.bin", {docs}), ("b.txt", {root}), ("node_modules", {root}),
                           ("docs/a.txt", {docs, file}), ("docs/below/c.txt", set())):
            tell(project / path)
            assert listener.wait(0) == told, path


def test_a_folder_that_is_looked_at_tells_what_was_made_changed_and_removed(project, monkeypatch):
    monkeypatch.setattr(file_events, "_WATCH_HOLDS_FOLDERS", True)
    root = _shown("")
    notices = Notices()
    notices.hub.set(file_events._watched, more=True)
    with changes.listen(file_changes.TOPIC) as listener:
        notices.after(5)
        listener.wait(0)
        for act in ((project / "node_modules").mkdir, lambda: (project / "b.txt").write_text("b", encoding="utf-8"),
                    (project / "b.txt").unlink):
            act()
            notices.after(5)
            assert listener.wait(0) == {root}
        notices.after(5)
        assert listener.wait(0) == set()


@pytest.mark.parametrize("looked_at", (False, True))
def test_a_shown_folder_that_goes_tells_its_own_key_and_that_of_the_file_open_in_it(project, monkeypatch, looked_at):
    monkeypatch.setattr(file_events, "_WATCH_HOLDS_FOLDERS", looked_at)
    docs, file = _shown("docs"), f"{file_changes.TOPIC}:{file_changes.follow(project / 'docs' / 'a.txt')}"
    notices = Notices()
    notices.hub.set(file_events._watched, more=True)
    with changes.listen(file_changes.TOPIC) as listener:
        notices.after(5)
        listener.wait(0)
        (project / "docs").rename(project / "away")
        notices.tell(*{entry.path for entry in file_events._watched})
        notices.after(5)
        assert listener.wait(0) == {docs, file}


def test_only_the_newest_folders_stay_followed(project, monkeypatch):
    monkeypatch.setattr(file_changes, "LIMIT", 1)
    _shown("docs")
    root = _shown("")
    with changes.listen(file_changes.TOPIC) as listener:
        tell(project / "docs" / "a.txt", project / "b.txt")
        assert listener.wait(0) == {root}


def test_a_file_written_all_the_time_does_not_hurry_the_listing_of_its_folder(project):
    docs, file = _shown("docs"), f"{file_changes.TOPIC}:{file_changes.follow(project / 'docs' / 'a.txt')}"
    notices = Notices()
    notices.hub.set(file_events._watched, more=False)
    with changes.listen(file_changes.TOPIC) as listener:
        notices.tell(Path(resolved_path(project / "docs")) / "a.txt")
        notices.after(1)
        assert listener.wait(0) == {file}
        notices.after(1.5)
        assert listener.wait(0) == {docs}


def test_what_the_window_writes_is_told_without_a_look_at_the_disk(project):
    """No file events run here, so every key comes from the action itself."""
    app = FastAPI()
    for routes in (documents, upload):
        routes.register(app)
    client = TestClient(app)
    at = {"project_id": "p1", "path": "docs/a.txt"}
    root, docs = _shown(""), _shown("docs")
    file = f"{file_changes.TOPIC}:{client.get('/api/documents/stat', params=at).json()['watch']}"

    def save(text: bytes) -> dict:
        now = hashlib.sha256((project / "docs" / "a.txt").read_bytes()).hexdigest()
        return client.put("/api/documents/content", params=at, content=text, headers={
            "x-baseline-revision": now, "idempotency-key": text.decode()}).json()

    def act(action: str, do, path: str, **to):
        return shared._durable_file_action("p1", f"project_file_{action}", action, {"path": path, **to},
                                           lambda: do("p1", path, *to.values()))

    with changes.listen(file_changes.TOPIC) as listener:
        assert save(b"two")["ok"] and save(b"three")["ok"]
        assert listener.wait(0) == {docs, file}
        versions = client.get("/api/documents/history", params=at).json()["entries"]
        restored = client.post("/api/documents/history/restore", json={
            **at, "version": versions[0]["version_id"], "side": "before", "idempotency_key": "back",
            "baseline_revision": hashlib.sha256(b"three").hexdigest()})
        assert restored.json()["ok"] and listener.wait(0) == {docs, file}
        assert client.post("/api/files/upload", params={**at, "path": "new/deep/b.txt"}, content=b"b").json()["ok"]
        assert root in listener.wait(0), "the folder that was made for it is listed there"
        assert act("rename", mutations._rename_entry, "docs/a.txt", new_path="b.txt")["ok"]
        assert {root, docs, file} <= listener.wait(0)
        assert act("delete", mutations._delete_entry, "b.txt")["ok"]
        assert root in listener.wait(0)
