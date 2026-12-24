"""Every change of a conversation's row reaches the clients, by one sender that reads the catalog's change log."""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import pytest

from openprogram.interfaces.server import server
from openprogram.interfaces.server.server_runtime import waiting
from openprogram.interfaces.server.websocket_actions.session import batch, lifecycle, listing
from openprogram.runtime.context import session_database
from openprogram.state.store.catalog.catalog import Catalog
from openprogram.state.store.record.database import StoreError
from openprogram.state.store.session.session_store import SessionStore


class Asker:
    async def send_text(self, _text: str) -> None:
        """The answer of the command; the rows come from the sender."""


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A store, and ``told()``: what the sender sends for what was done since the last call."""
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(waiting, "_waiting", frozenset())
    store = SessionStore(tmp_path / "projects")
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    frames: list[dict] = []
    monkeypatch.setattr(server, "_broadcast", lambda frame, **_: frames.append(json.loads(frame)))
    sender = listing.ListSender()
    sender.tell()

    def told() -> list[tuple]:
        frames.clear()
        sender.tell()
        return [("gone", frame["session_id"]) if frame["type"] == "session_deleted" else
                (frame["data"]["id"], frame["data"]["status"], (frame["data"]["last"] or {}).get("text"))
                for frame in frames if frame["type"] in ("session_updated", "session_deleted")]

    store.told, store.frames = told, frames
    yield store
    sender.close()
    store.close()


def _say(store, session_id: str, role: str, text: str, after: str | None, **fields) -> str:
    id = uuid.uuid4().hex
    store.append_message(session_id, {"id": id, "role": role, "content": text, "timestamp": time.time(),
                                      "predecessor": after, **fields})
    return id


def test_the_steps_of_a_turn_are_told_once_with_its_end(world):
    world.create_session("chat", "main", title="Trip")
    last = _say(world, "chat", "user", "go", None)
    assert world.told() == [("chat", "idle", "go")]
    world.update_session("chat", status="running")
    assert world.told() == [("chat", "running", "go")]
    for step in range(5):
        last = _say(world, "chat", "assistant", f"step {step}", last)
        assert world.told() == []
    world.update_session("chat", title="A trip")
    assert world.told() == [("chat", "running", "step 4")]
    world.update_session("chat", status="done", unread=True)
    assert world.told() == [("chat", "done", "step 4")]
    assert world.frames[0]["data"] == listing.build_sessions_page(local_only=True)["rows"][0]


def test_a_turn_that_starts_while_its_reply_is_open_is_told(world):
    """The catalog says "running" from the open reply on, so its log does not name the start of the turn."""
    world.create_session("chat", "main", title="Trip")
    _say(world, "chat", "assistant", "", _say(world, "chat", "user", "go", None), status="running")
    assert [status for _id, status, _last in world.told()] == ["idle"]
    world.update_session("chat", status="running")
    assert [status for _id, status, _last in world.told()] == ["running"]


def test_a_private_conversation_is_told_only_when_it_is_deleted(world):
    world.create_session("secret", "main", title="Private", private=True)
    assert world.told() == []
    world.update_session("secret", status="running")
    world.update_session("secret", status="done")
    assert world.told() == []
    world.delete_session("secret")
    assert world.told() == [("gone", "secret")]


def test_a_change_that_was_refused_brings_the_row_back(world, monkeypatch):
    world.create_session("chat", "main", title="Trip")
    world.told()

    def refuse(self, *_args, **_fields):
        raise OSError("no room")

    with monkeypatch.context() as full:
        full.setattr(SessionStore, "update_session", refuse)
        asyncio.run(lifecycle.handle_update_session_flags(Asker(), {"session_id": "chat", "archived": True}))
        assert [id for id, *_ in world.told()] == ["chat"] and world.frames[0]["data"]["archived"] is False
        asyncio.run(lifecycle.handle_rename_session(Asker(), {"session_id": "chat", "title": "Other"}))
        assert [id for id, *_ in world.told()] == ["chat"] and world.frames[0]["data"]["title"] == "Trip"
        asyncio.run(batch.batch_update_sessions(["chat"], fields={"pinned": True}))
        assert [id for id, *_ in world.told()] == ["chat"] and world.frames[0]["data"]["pinned"] is False


def test_a_row_the_catalog_took_late_is_told(world, monkeypatch):
    world.create_session("chat", "main", title="Trip")
    world.told()

    def busy(self, _record):
        raise StoreError("busy")

    with monkeypatch.context() as locked:
        locked.setattr(Catalog, "update", busy)
        world.update_session("chat", title="Renamed")
    assert world.told() == []
    world.catalog.compare()
    assert [id for id, *_ in world.told()] == ["chat"] and world.frames[0]["data"]["title"] == "Renamed"


def test_a_deletion_is_told_also_of_one_that_no_list_had(world):
    """The SDK deletes and waits for this frame; it never asks for a list."""
    world.create_session("chat", "main", title="Trip")
    world.create_session("empty", "main")
    world.told()
    for session_id in ("chat", "empty", "never-stored"):
        world.delete_session(session_id)
        assert world.told() == [("gone", session_id)]


def test_a_look_that_failed_is_told_by_the_next_one(world, monkeypatch):
    world.create_session("chat", "main", title="Trip")

    def closed(_frame, **_):
        raise RuntimeError("no loop")

    with monkeypatch.context() as broken:
        broken.setattr(server, "_broadcast", closed)
        with pytest.raises(RuntimeError):
            world.told()
    assert [id for id, *_ in world.told()] == ["chat"]


def test_more_changes_than_a_page_has_go_out_as_the_first_page(world, monkeypatch):
    monkeypatch.setattr(listing, "_PAGE_ROWS", 2)
    for n in range(3):
        world.create_session(f"chat-{n}", "main", title=f"Trip {n}")
    assert world.told() == [] and [frame["type"] for frame in world.frames] == ["sessions_list"]


def test_the_thread_tells_after_a_signal(world):
    sender = listing.ListSender()
    sender.start()
    try:
        deadline = time.monotonic() + 10
        while sender._stamp is None and time.monotonic() < deadline:
            time.sleep(0.01)
        world.create_session("chat", "main", title="Trip")
        while not world.frames and time.monotonic() < deadline:
            time.sleep(0.01)
        assert [frame["data"]["title"] for frame in world.frames] == ["Trip"]
    finally:
        sender.close()
