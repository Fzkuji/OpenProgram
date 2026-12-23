"""A window showing a file is told when the file changes on disk, by its key."""
from __future__ import annotations

import pytest

from openprogram.host._platform import changes, file_events
from openprogram.interfaces.server.routes.files import document_changes
from tests.support.file_notices import tell


@pytest.fixture(autouse=True)
def forget():
    document_changes._forget_all()
    yield
    document_changes._forget_all()


def test_a_followed_file_changing_publishes_its_key_and_its_neighbours_do_not(tmp_path):
    report = tmp_path / "report.md"
    report.write_text("one", encoding="utf-8")
    key = document_changes.follow(report)
    assert key == document_changes.key_of(report)
    with changes.listen(document_changes.TOPIC) as listener:
        tell(tmp_path / "notes.md")
        assert listener.wait(0) == set()
        tell(tmp_path / "report.md")
        assert listener.wait(0) == {f"{document_changes.TOPIC}:{key}"}


def test_two_files_in_one_folder_are_told_apart(tmp_path):
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    for path in (first, second):
        path.write_text("x", encoding="utf-8")
    keys = document_changes.follow(first), document_changes.follow(second)
    assert document_changes.follow(first) == keys[0], "following again is the same key"
    with changes.listen(document_changes.TOPIC) as listener:
        tell(tmp_path / "b.txt")
        assert listener.wait(0) == {f"{document_changes.TOPIC}:{keys[1]}"}


def test_only_the_newest_files_stay_followed(tmp_path, monkeypatch):
    monkeypatch.setattr(document_changes, "LIMIT", 2)
    paths = [tmp_path / f"{n}.txt" for n in range(3)]
    for path in paths:
        path.write_text("x", encoding="utf-8")
        document_changes.follow(path)
    with changes.listen(document_changes.TOPIC) as listener:
        tell(tmp_path / "0.txt")
        assert listener.wait(0) == set(), "the oldest file is let go"
        tell(tmp_path / "2.txt")
        assert listener.wait(0) == {f"{document_changes.TOPIC}:{document_changes.key_of(paths[2])}"}


def test_following_another_file_of_a_folder_leaves_no_moment_unwatched(tmp_path, monkeypatch):
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    watched = lambda: [entry.names for entry in document_changes._folders.values()]  # noqa: E731
    document_changes.follow(first)
    seen = []
    close = changes.Watched.close
    monkeypatch.setattr(changes.Watched, "close", lambda self: seen.append((self.names, *watched())) or close(self))
    document_changes.follow(second)
    assert seen == [({"a.txt"}, {"a.txt", "b.txt"})]


def test_a_change_between_two_looks_outlives_following_another_file(tmp_path, monkeypatch):
    """Where the folder is looked at and not watched, the new registration looks back to the last look."""
    monkeypatch.setattr(file_events, "_WATCH_HOLDS_FOLDERS", True)
    first, second = tmp_path / "a.txt", tmp_path / "b.txt"
    for path in (first, second):
        path.write_text("x", encoding="utf-8")
    document_changes.follow(first)
    [before] = document_changes._folders.values()
    before.since = 1.0
    document_changes.follow(second)
    [after] = document_changes._folders.values()
    assert after is not before and after.compared and after.since == 1.0
