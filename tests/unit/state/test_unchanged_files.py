"""A file is read again only after it changed."""
import os

import pytest

from openprogram.state.files.unchanged import Unchanged


@pytest.fixture
def reads():
    return []


@pytest.fixture
def text(reads):
    def read(path):
        reads.append(path.name)
        return path.read_text(encoding="utf-8")
    return Unchanged(read, limit=2)


def test_an_unchanged_file_is_read_once(tmp_path, text, reads):
    path = tmp_path / "a"
    path.write_text("one", encoding="utf-8")
    assert [text(path), text(path)] == ["one", "one"]
    assert reads == ["a"]


def test_a_changed_or_replaced_file_is_read_again(tmp_path, text, reads):
    path = tmp_path / "a"
    path.write_text("one", encoding="utf-8")
    assert text(path) == "one"
    path.write_text("other", encoding="utf-8")
    assert text(path) == "other"
    # Same size and time, another file.
    stamp = path.stat().st_mtime_ns
    (tmp_path / "new").write_text("OTHER", encoding="utf-8")
    os.utime(tmp_path / "new", ns=(stamp, stamp))
    os.replace(tmp_path / "new", path)
    assert text(path) == "OTHER"


def test_a_missing_file_raises_and_nothing_is_remembered(tmp_path, text):
    path = tmp_path / "a"
    with pytest.raises(OSError):
        text(path)
    path.write_text("now", encoding="utf-8")
    assert text(path) == "now"


def test_the_memory_is_bounded(tmp_path, text):
    for name in "abcde":
        (tmp_path / name).write_text(name, encoding="utf-8")
        assert text(tmp_path / name) == name
    assert len(text._known) <= 2
