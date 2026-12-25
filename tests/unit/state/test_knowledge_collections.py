"""The knowledge collections, their sources, and who uses them.

Design: docs/reference/design/context/knowledge-collections.html.
"""
from __future__ import annotations

import json
import os
import time

import pytest

from openprogram.state.knowledge import collections as store
from openprogram.state.knowledge.collections import KnowledgeError
from openprogram.state.knowledge.scope import chosen_collections, default_collections


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(root))
    return root


def _refused(code, call, *args, **kwargs):
    with pytest.raises(KnowledgeError) as refused:
        call(*args, **kwargs)
    assert refused.value.code == code


def test_nothing_is_written_before_the_first_collection(state):
    assert store.any_collections() is False
    assert store.list_collections() == [] and store.removed() == [] and store.unreadable() == []
    assert list(state.iterdir()) == []


def test_a_name_is_used_once_whatever_its_case(state):
    first = store.create("  Hand   book ", description="Rules\nof the house")
    assert (first.name, first.description, first.everywhere) == ("Hand book", "Rules of the house", True)
    _refused("name_taken", store.create, "HAND BOOK")
    _refused("name_missing", store.create, "  ")
    _refused("name_long", store.create, "x" * 81)
    assert store.update(first.id, name="hand book").name == "hand book"
    assert store.find("HAND BOOK").id == first.id == store.find(first.id).id
    _refused("not_found", store.find, "other")
    _refused("not_found", store.get, "../../etc")


def test_sources_are_added_once_and_all_or_none(tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.md").write_text("a", encoding="utf-8")
    item = store.create("K")
    item, added = store.add_sources(item.id, ["docs", "docs/a.md", "https://example.com/a#part"], base=str(tmp_path))
    assert [(one.kind, one.target) for one in item.sources] == [
        ("folder", str(folder)), ("file", str(folder / "a.md")), ("page", "https://example.com/a")]
    again, same = store.add_sources(item.id, [str(folder), "https://example.com/a#other"])
    assert len(again.sources) == 3 and [one.id for one in same] == [added[0].id, added[2].id]
    _refused("no_such_path", store.add_sources, item.id, [str(folder), str(tmp_path / "gone")])
    _refused("relative", store.add_sources, item.id, ["docs"])
    _refused("address", store.add_sources, item.id, ["https://me:secret@example.com/"])
    _refused("target_missing", store.add_sources, item.id, [])
    assert len(store.get(item.id).sources) == 3


def test_folders_that_hold_everything_or_openprograms_own_data_are_refused(state, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    item = store.create("K")
    _refused("too_wide", store.add_sources, item.id, [str(home)])
    _refused("own_data", store.add_sources, item.id, [str(state)])
    _refused("own_data", store.add_sources, item.id, [str(state / "knowledge")])
    _refused("own_data", store.add_sources, item.id, [str(tmp_path)])


def test_a_note_is_kept_in_the_collection_and_goes_with_its_source():
    item = store.create("K")
    item, note = store.add_note(item.id, "# The lift\n\nIt is broken.")
    path = store.note_path(item.id, note.id)
    assert note.title == "The lift" and path.read_text(encoding="utf-8") == "# The lift\n\nIt is broken.\n"
    item, changed = store.change_note(item.id, note.id, "It works.", title="Lift")
    assert (changed.id, changed.title, path.read_text(encoding="utf-8")) == (note.id, "Lift", "It works.\n")
    read = store.read_note(item.id, note.id)
    store.change_note(item.id, note.id, "It works again.", version=read["version"])
    _refused("note_changed", store.change_note, item.id, note.id, "Another text", version=read["version"])
    # The same text sent twice is no conflict; a changed title alone is one.
    store.change_note(item.id, note.id, "It works again.", version=read["version"])
    read = store.read_note(item.id, note.id)
    store.change_note(item.id, note.id, "It works again.", title="Lifts", version=read["version"])
    _refused("note_changed", store.change_note, item.id, note.id, "Mine", version=read["version"])
    assert (store.read_note(item.id, note.id)["title"], path.read_text(encoding="utf-8")) == ("Lifts", "It works again.\n")
    _refused("note_empty", store.add_note, item.id, " \n")
    _refused("note_empty", store.change_note, item.id, note.id, "")
    assert store.is_kept(item.id, changed)
    store.remove_source(item.id, note.id)
    assert not path.exists() and store.get(item.id).sources == ()
    _refused("source_not_found", store.remove_source, item.id, note.id)


def test_a_file_sent_from_a_browser_is_kept_under_a_safe_name_and_replaced_by_a_newer_one():
    item = store.create("K")

    def sent(text):
        path = store.root() / f".upload-{text}"
        path.write_text(text, encoding="utf-8")
        return path

    item, first = store.add_kept_file(item.id, "..\\..\\a:b/plan?.txt", sent("one"))
    assert first.target.endswith("plan_.txt") and str(store.folder_of(item.id)) in first.target
    item, second = store.add_kept_file(item.id, "plan?.txt", sent("two"))
    assert second.id == first.id and len(item.sources) == 1
    with open(second.target, encoding="utf-8") as stream:
        assert stream.read() == "two"
    _refused("target_missing", store.add_kept_file, item.id, "../", sent("three"))
    store.remove_source(item.id, first.id)
    assert not (store.folder_of(item.id) / "files" / first.id).exists()


def test_taking_out_a_file_leaves_the_file(tmp_path):
    path = tmp_path / "a.txt"
    path.write_text("a", encoding="utf-8")
    item = store.create("K")
    item, (source,) = store.add_sources(item.id, [str(path)])
    assert not store.is_kept(item.id, source)
    store.remove_source(item.id, source.id)
    assert path.exists()


def test_a_removed_collection_comes_back_with_everything_and_a_free_name():
    item = store.create("K")
    store.add_note(item.id, "text")
    store.remove(item.id)
    assert store.list_collections() == [] and [one.name for one in store.removed()] == ["K"]
    _refused("not_found", store.get, item.id)
    store.create("K")
    back = store.restore(item.id)
    assert (back.name, len(back.sources)) == ("K (2)", 1)
    _refused("not_found", store.restore, "K (2)")
    store.remove(back.id)
    store.delete_removed(back.id)
    assert not store.folder_of(back.id).exists()


def test_a_removed_collection_is_deleted_after_thirty_days(monkeypatch):
    old, new = store.create("Old"), store.create("New")
    store.remove(old.id)
    later = time.time() + 31 * 86_400
    _handle, upload = store.new_upload()
    os.close(_handle)
    monkeypatch.setattr(store.time, "time", lambda: later)
    assert store.removed() == [] and store.folder_of(old.id).exists()
    store.remove(new.id)
    assert [one.name for one in store.removed()] == ["New"]
    assert not store.folder_of(old.id).exists() and not upload.exists()


def test_a_damaged_record_is_named_and_hides_no_other():
    good, bad = store.create("Good"), store.create("Bad")
    (store.folder_of(bad.id) / "collection.json").write_text("{", encoding="utf-8")
    assert [one.name for one in store.list_collections()] == ["Good"]
    assert store.unreadable() == [str(store.folder_of(bad.id))]
    assert store.get(good.id).name == "Good"


def test_who_uses_a_collection():
    everybody = store.create("A")
    project = store.create("B", everywhere=False, projects=["p1"])
    agent = store.create("C", everywhere=False)
    store.set_member(agent.id, "agents", "helper", True)
    names = lambda *of: [one.name for one in default_collections(*of)]  # noqa: E731
    assert names() == ["A"] and names("p1") == ["A", "B"] and names("p1", "helper") == ["A", "B", "C"]
    store.set_member(project.id, "projects", "p1", False)
    assert names("p1") == ["A"]
    assert [one.name for one in chosen_collections([agent.id, "gone", everybody.id])] == ["A", "C"]
    _refused("invalid", store.set_member, agent.id, "sources", "x", True)


def test_the_record_holds_no_more_than_the_design_says():
    item = store.create("K", description="d")
    data = json.loads((store.folder_of(item.id) / "collection.json").read_text(encoding="utf-8"))
    assert set(data) == {"name", "description", "everywhere", "projects", "agents", "sources", "created_at", "updated_at",
                         "removed_at"}


def test_the_viewer_may_show_what_a_collection_holds(tmp_path):
    from openprogram.state.attachments import readable_roots

    path = tmp_path / "a.txt"
    path.write_text("a", encoding="utf-8")
    item = store.create("K")
    store.add_sources(item.id, [str(path)])
    assert path in readable_roots()
    store.remove(item.id)
    assert path not in readable_roots()
