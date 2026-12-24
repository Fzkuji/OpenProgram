"""Updates of the knowledge collections in the process that reads the documents."""
from __future__ import annotations

import os
import time

import pytest

from openprogram.operations import knowledge_updates as updates
from openprogram.state.knowledge import collections as store
from openprogram.state.knowledge.index import PAGE_RETRY_SECONDS, PAGE_SECONDS, KnowledgeIndex
from openprogram.state.knowledge.search import search
from openprogram.state.knowledge.update_lock import is_updating, update_lock


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(root))
    monkeypatch.setattr(updates, "_failed", {})
    return root


@pytest.fixture
def docs(tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.md").write_text("The warehouse is in Leipzig.", encoding="utf-8")
    return folder


def _until(condition, seconds=60.0):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "it did not happen in time"
        time.sleep(0.05)


def _view(item):
    return updates.view(store.get(item.id))


def test_a_collection_is_read_in_its_own_process_and_can_be_searched(docs):
    item = store.create("K")
    assert _view(item)["status"] == "empty"
    store.add_sources(item.id, [str(docs)])
    assert _view(item)["status"] == "interrupted"
    updates.update_soon([item.id])
    assert _view(item)["running"] is not None and _view(item)["status"] == "updating"
    _until(lambda: updates.running(item.id) is None)
    view = _view(item)
    assert (view["status"], view["documents"], view["sources"][0]["title"]) == ("ready", 1, "docs")
    assert [hit.title for hit in search([store.get(item.id)], "Leipzig")] == ["a.md"]


def test_a_cancelled_update_ends_and_does_not_begin_by_itself_again(docs, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_WORKER_PROCESS_PID", str(os.getpid()))
    item = store.create("K")
    store.add_sources(item.id, [str(docs)])
    # Held here, so the update waits and is still there when it is cancelled.
    with update_lock(store.folder_of(item.id), lambda: None):
        assert is_updating(store.folder_of(item.id))
        updates.update_soon([item.id])
        _until(lambda: (updates.running(item.id) or {}).get("phase") == "waiting")
        assert updates.cancel(item.id) is True
        _until(lambda: updates.running(item.id) is None)
    assert _view(item)["error"] is None and _view(item)["status"] == "interrupted"
    assert updates.cancel(item.id) is False
    assert updates.update_if_due([store.get(item.id)]) == []
    # Noted in the index, so that a restarted Worker leaves it alone too; the person's next update forgets it.
    index = KnowledgeIndex.at(store.folder_of(item.id))
    assert index.summary()["stopped"] is True
    index.begin()
    assert index.summary()["stopped"] is False


def test_a_collection_of_web_pages_alone_is_looked_at_once_a_day(monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_WORKER_PROCESS_PID", str(os.getpid()))
    begun = []
    monkeypatch.setattr(updates, "update_soon", lambda ids: begun.append(list(ids)))
    item, (page,) = store.add_sources(store.create("K").id, ["https://example.com/a"])
    index = KnowledgeIndex.at(store.folder_of(item.id))
    index.begin()
    index.found(page.id, "ready")
    index.ended({})
    at = time.time()
    monkeypatch.setattr(updates.time, "time", lambda: at + PAGE_RETRY_SECONDS + 1)
    assert updates.update_if_due([item]) == []
    monkeypatch.setattr(updates.time, "time", lambda: at + PAGE_SECONDS + 1)
    assert updates.update_if_due([item]) == [item.id]
    monkeypatch.setattr(updates.time, "time", lambda: at + PAGE_RETRY_SECONDS + 1)
    index.found(page.id, "failed", "the server does not answer in time")
    monkeypatch.setattr(updates.time, "time", lambda: at + 2 * PAGE_RETRY_SECONDS + 2)
    assert updates.update_if_due([item]) == [item.id] and len(begun) == 2


def test_a_search_updates_only_what_was_not_looked_at_for_a_while(docs, monkeypatch):
    begun = []
    monkeypatch.setattr(updates, "update_soon", lambda ids: begun.append(list(ids)))
    item = store.create("K")
    assert updates.update_and_wait(store.add_sources(item.id, [str(docs)])[0].id) == {"read": 1, "failed": 0, "gone": 0}
    item = store.get(item.id)
    later = time.time() + updates.DUE_SECONDS + 1
    now = time.time
    monkeypatch.setattr(updates.time, "time", lambda: later)
    assert updates.update_if_due([item]) == []      # a command: it ends before an update would
    monkeypatch.setenv("OPENPROGRAM_WORKER_PROCESS_PID", str(os.getpid()))
    assert updates.update_if_due([item]) == [item.id] and begun == [[item.id]]
    monkeypatch.setattr(updates.time, "time", now)
    assert updates.update_if_due([item]) == []
    from openprogram.state.settings import set_setting
    set_setting(updates.SETTING, False)
    monkeypatch.setattr(updates.time, "time", lambda: later)
    assert updates.update_if_due([item]) == []


def test_a_collection_removed_while_it_waits_is_no_failure(docs):
    item = store.create("K")
    store.add_sources(item.id, [str(docs)])
    store.remove(item.id)
    updates.update_soon([item.id])
    _until(lambda: updates.running(item.id) is None)
    assert updates._failed == {}
