"""Listing what a task can refer to parses a topic file once while it stays the same."""
from __future__ import annotations

import os
from pathlib import Path

import pytest


@pytest.fixture
def topics(tmp_path, monkeypatch):
    import openprogram.state.paths as paths
    from openprogram.state.memory import store
    from openprogram.state.memory.markdown import file_reads

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    # Files written by the test count as settled at once.
    monkeypatch.setattr(file_reads, "_SETTLED_NS", 0)
    file_reads._kept.clear()
    return store.ensure() / "topics"


def _write(path: Path, memory_id: str, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"# {path.stem.title()}\n\n{text}[^e1] ^{memory_id}\n\n"
        "[^e1]: Time: `2026-08-14`; Sources: [chat](/s/d1#m1)\n",
        encoding="utf-8",
    )


@pytest.fixture
def opened(monkeypatch):
    """The Topic files whose content was read."""
    seen: list[str] = []
    read_bytes, open_file = Path.read_bytes, Path.open

    def note(path: Path) -> None:
        if path.suffix == ".md" and "topics" in path.parts:
            seen.append(path.name)

    def noted_bytes(self):
        note(self)
        return read_bytes(self)

    def noted_open(self, *args, **kwargs):
        note(self)
        return open_file(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", noted_bytes)
    monkeypatch.setattr(Path, "open", noted_open)
    return seen


def test_a_second_list_reads_no_file_and_a_change_reads_only_its_file(topics, opened):
    from openprogram.state.memory import references
    from openprogram.state.memory.markdown import file_reads

    for number in range(300):
        _write(topics / f"g{number % 7}" / f"f{number}.md", f"mem-{number}", f"Fact {number}.")
    first = references.list_refs(limit=500)
    assert len(first) == 300 and len(set(opened)) == 300
    opened.clear()
    assert references.list_refs(limit=500) == first
    ref = {"workspace_id": first[0]["workspace_id"], "memory_id": "mem-8"}
    assert references.resolve([ref])[0]["content"] == "Fact 8."
    assert opened == []

    _write(topics / "g1" / "f8.md", "mem-8", "Edited.")
    (topics / "g2" / "f9.md").rename(topics / "g2" / "renamed.md")
    (topics / "g3" / "f10.md").unlink()
    # A copy of one of our IDs in a file that has none of ours.
    (topics / "a.md").write_text("Copied. ^mem-11\n", encoding="utf-8")
    after = references.list_refs(limit=500)
    assert {name for name in opened if name.endswith(".md")} == {"f8.md", "renamed.md", "a.md"}
    file_reads._kept.clear()
    assert references.list_refs(limit=500) == after
    rows = {row["memory_id"]: row for row in after}
    assert rows["mem-8"]["content"] == "Edited."
    assert rows["mem-9"]["topic_path"] == "g2/renamed.md"
    assert "mem-10" not in rows and rows["mem-11"]["content"] == "Fact 11."


def test_a_file_changed_a_moment_ago_is_read_again(topics, monkeypatch):
    """Two writes within one step of the file system's clock can leave the
    same size and time, so such a file is not kept."""
    from openprogram.state.memory.markdown import file_reads

    monkeypatch.setattr(file_reads, "_SETTLED_NS", 60_000_000_000)
    path = topics / "note.md"
    path.write_text("one", encoding="utf-8")
    assert file_reads.read_kept(path, "text", Path.read_text) == "one"
    before = path.stat()
    path.write_text("two", encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert file_reads.read_kept(path, "text", Path.read_text) == "two"


def test_the_topic_list_reads_each_title_once(topics, opened):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.routes.settings import memory

    _write(topics / "people" / "ada.md", "mem-a", "Fact.")
    app = FastAPI()
    memory.register(app)
    client = TestClient(app)
    first = client.get("/api/memory/topics").json()
    assert [(page["path"], page["title"]) for page in first] == [("people/ada.md", "Ada")]
    opened.clear()
    assert client.get("/api/memory/topics").json() == first
    assert opened == []
    _write(topics / "people" / "ada.md", "mem-a", "A longer fact.")
    (topics / "people" / "ada.md").write_text("# Ada Lovelace\n", encoding="utf-8")
    assert [page["title"] for page in client.get("/api/memory/topics").json()] == ["Ada Lovelace"]
