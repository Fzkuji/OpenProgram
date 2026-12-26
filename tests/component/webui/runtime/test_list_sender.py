"""Every change of a conversation's row reaches the clients, by one sender that reads the catalog's change log."""
from __future__ import annotations

import asyncio
import json
import threading
import time
import uuid

import pytest

from openprogram.interfaces.server import server
from openprogram.interfaces.server.remote_machines import links
from openprogram.interfaces.server.server_runtime import waiting
from openprogram.interfaces.server.websocket_actions.session import batch, deletion, lifecycle, listing
from openprogram.runtime.context import session_database
from openprogram.state.store.catalog.catalog import Catalog
from openprogram.state.store.record.database import StoreError
from openprogram.state.store.session.session_store import SessionStore


class Asker:
    async def send_text(self, text: str) -> None:
        """The answer of the command; the rows come from the sender."""
        self.answer = json.loads(text)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A store, and ``told()``: what the sender sends for what was done since the last call."""
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(waiting, "_waiting", frozenset())
    store = SessionStore(tmp_path / "projects")
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    frames: list[dict] = []
    others: list[dict] = []     # the counts, and that there are other projects

    def broadcast(text: str, **_) -> None:
        frame = json.loads(text)
        (others if frame["type"] in ("session_counts", "projects_changed") else frames).append(frame)

    monkeypatch.setattr(server, "_broadcast", broadcast)
    monkeypatch.setattr(listing, "after_deletion", lambda _ids: None)
    sender = listing.ListSender()
    sender.tell()

    def told() -> list[tuple]:
        frames.clear()
        others.clear()
        sender.tell()
        return [("gone", frame["session_id"]) if frame["type"] == "session_deleted" else
                (frame["data"]["id"], frame["data"]["status"], (frame["data"]["last"] or {}).get("text"))
                for frame in frames if frame["type"] in ("session_updated", "session_deleted")]

    store.told, store.frames, store.others = told, frames, others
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


@pytest.mark.parametrize("way", ["one", "several", "the store", "another process"])
def test_everything_of_a_deleted_conversation_goes_whoever_deleted_it(world, monkeypatch, way):
    from openprogram.host import machines, web_preview
    from openprogram.operations import pull_request_repair
    from openprogram.programs.applications.browser import tabs
    from openprogram.runtime.agent_registry import session_aliases

    monkeypatch.setattr(listing, "after_deletion", deletion.after_deletion)
    monkeypatch.setattr(server, "_stop_session_work", lambda sid, **_: [])
    closed, gone = [], {}
    runtime = type("Runtime", (), {"close": lambda self: closed.append("chat")})()
    monkeypatch.setattr(server, "_sessions", {"chat": {"runtime": runtime}, "kept": {}})

    def busy(_ids):
        raise OSError("busy")

    def note(name):
        return lambda *ids, **named: gone.setdefault(name, []).extend([*ids, *named.values()])

    monkeypatch.setattr(deletion, "_end_shared_links", busy)       # stops none of the others
    monkeypatch.setattr(pull_request_repair, "end_for_sessions", lambda ids: note("repairs")(*ids))
    monkeypatch.setattr(tabs, "close_conversation_tabs_soon", note("tabs"))
    monkeypatch.setattr(web_preview, "stop_conversation", note("previews"))
    monkeypatch.setattr(machines, "remove_instances", note("instances"))
    for id in ("chat", "kept"):
        world.create_session(id, "main", title=id)
        session_aliases.attach(channel="wechat", account_id="a", peer_kind="direct", peer_id=id, agent_id="main", session_id=id)
    world.told()
    if way == "one":
        asyncio.run(lifecycle.delete_session_now("chat"))
    elif way == "several":
        asyncio.run(deletion.delete_sessions(["chat", "never-stored"]))
    elif way == "the store":
        world.delete_session("chat")
    else:
        other = SessionStore(world.root_path)
        other.delete_session("chat")
        other.close()
    assert ("gone", "chat") in world.told()
    for thread in threading.enumerate():
        if thread.name == "after-deletion":
            thread.join(10)
    assert gone == dict.fromkeys(("repairs", "tabs", "previews", "instances"), ["chat"])
    assert closed == ["chat"] and list(server._sessions) == ["kept"]
    assert [row["session_id"] for row in session_aliases.list_all()] == ["kept"]


def test_one_that_is_not_there_now_but_was_not_deleted_keeps_what_belongs_to_it(world, monkeypatch):
    """The row of a conversation goes too while its folder is not found, and comes back with it."""
    from openprogram.host import machines
    from openprogram.runtime.agent_registry import session_aliases

    removed: list[str] = []
    monkeypatch.setattr(machines, "remove_instances", lambda *, conversation: removed.append(conversation))
    world.create_session("chat", "main", title="chat")
    session_aliases.attach(channel="wechat", account_id="a", peer_kind="direct", peer_id="p", agent_id="main", session_id="chat")
    world.catalog.forget("chat")
    deletion.after_deletion(world.catalog.changes(0).gone)
    assert removed == [] and [row["session_id"] for row in session_aliases.list_all()] == ["chat"]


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


@pytest.fixture
def studio(monkeypatch):
    """A linked computer with two conversations; what one of its frames says is applied with the returned function."""
    for name in ("_sessions", "_projects", "_owner", "_seen_owner", "_route"):
        monkeypatch.setattr(links, name, {})
    monkeypatch.setattr(links, "_ambiguous_ids", set())
    links._store("studio", "projects", [{"id": "home", "is_default": True}])
    links._store("studio", "sessions", [_there("a"), _there("b")])
    return lambda type, data=None, **fields: links._take_frame("studio", {"type": type, "data": data, **fields})


def _there(id: str, **fields) -> dict:
    return {"id": id, "title": id, "project": "Home", "project_id": None, "status": "idle", "last": None, **fields}


def test_a_linked_computer_is_told_in_whole_rows_whatever_its_frames_say(world, studio):
    assert sorted(world.told()) == [("a", "idle", None), ("b", "idle", None)]
    assert min(world.frames, key=lambda frame: frame["data"]["id"]) == {
        "type": "session_updated", "machine_id": "studio",
        "data": _there("a", project_id="@studio/home", machine_id="studio")}
    assert studio("session_updated", {"id": "a", "status": "running"})
    assert world.told() == [("a", "running", None)] and world.frames[0]["data"]["title"] == "a"
    assert studio("sessions_batch_updated", {"ids": ["a", "b"], "patch": {"archived": True}})
    assert sorted(id for id, *_ in world.told()) == ["a", "b"]
    assert all(frame["data"]["archived"] and frame["data"]["title"] for frame in world.frames)
    assert studio("session_updated", _there("c")) and world.told() == [("c", "idle", None)]
    # It says a row again when it refused a change that a window here shows, and that window needs it.
    assert studio("session_updated", _there("c")) and world.told() == [("c", "idle", None)]
    # A part of a row that is not held here is asked for.
    assert not studio("session_updated", {"id": "new", "status": "running"}) and world.told() == []
    # Its next whole list is told as the difference to the copy.
    links._store("studio", "sessions", [_there("b", archived=True), _there("c", title="Renamed"), _there("d")])
    assert sorted(world.told()) == [("c", "idle", None), ("d", "idle", None), ("gone", "a")]
    assert studio("session_deleted", session_id="b") and world.told() == [("gone", "b")]
    assert studio("sessions_batch_deleted", {"session_ids": ["c", "d"]})
    assert sorted(world.told()) == [("gone", "c"), ("gone", "d")]
    # One that has no row because it is private is told once: another computer may tell the deletion back.
    links.claim("private", "studio")
    assert studio("session_deleted", session_id="private") and world.told() == [("gone", "private")]
    assert studio("session_deleted", session_id="private") and world.told() == []


def test_a_conversation_here_comes_before_one_of_the_same_id_there(world, studio):
    world.create_session("a", "main", title="Here")
    world.told()
    assert studio("session_updated", {"id": "a", "status": "running"})
    assert world.told() == [("a", "idle", None)] and "machine_id" not in world.frames[0]
    world.delete_session("a")
    assert world.told() == [("a", "running", None)] and world.frames[0]["machine_id"] == "studio"


def test_what_is_out_of_reach_leaves_the_list_and_is_not_told_as_deleted(world, studio):
    """A deletion would take the drafts and the open tabs of these conversations with it."""
    world.told()
    links._store("lab", "sessions", [_there("a")])      # two computers have one of this id
    assert world.told() == [] and [row["id"] for row in world.frames[0]["data"]] == ["b"]
    links._forget("studio")
    assert world.told() == [] and [frame["data"] for frame in world.frames] == [[]]


def test_the_counts_are_those_of_the_whole_list_after_every_kind_of_change(world, studio, tmp_path):
    from openprogram.interfaces.server.websocket_actions.project import _projects_snapshot
    from openprogram.state.store.project import project_store

    def counted(*, projects_differ: bool = False) -> dict:
        """What the sender says about the counts, which the lists of conversations and of projects say too."""
        world.told()
        assert [frame["type"] for frame in world.others] == ["projects_changed"] * projects_differ + ["session_counts"]
        counts = world.others[-1]["data"]
        page = listing.build_sessions_page()
        assert page["counts"] == counts
        active = [row for row in page["rows"] if not row.get("archived")]
        assert (counts["active"], counts["archived"]) == (len(active), len(page["rows"]) - len(active))
        of = [row["project_id"] if row["project_id"] in counts["projects"] else "default" for row in active]
        assert counts["projects"] == {id: of.count(id) for id in counts["projects"]}
        projects = _projects_snapshot(None)["projects"]
        assert {p["id"]: p["unarchived_session_count"] for p in projects} == counts["projects"]
        return counts["projects"]

    assert counted() == {"default": 0, "@studio/home": 2}
    # Its projects can come after the rows that name them, and one can come without a conversation.
    assert studio("session_updated", _there("b", project_id="late")) and world.told()
    links._store("studio", "projects", [{"id": "home", "is_default": True}, {"id": "late"}, {"id": "empty"}])
    assert counted() == {"default": 0, "@studio/home": 1, "@studio/late": 1, "@studio/empty": 0}
    work = tmp_path / "work"
    work.mkdir()
    for id in ("one", "two"):
        world.create_session(id, "main", title=id, project_path=str(work))
    project = project_store.project_for_session("one").id
    assert counted(projects_differ=True)[project] == 2
    world.update_session("one", archived=True)
    assert counted()[project] == 1
    world.assign_project("two", "default")
    assert (counts := counted())[project] == 0 and counts["default"] == 1
    # The one here counts for the conversation of the same id there; its deletion brings that one back.
    world.create_session("a", "main", title="Here")
    assert (counts := counted())["@studio/home"] == 0 and counts["default"] == 2
    world.delete_session("a")
    assert counted()["@studio/home"] == 1
    assert studio("session_updated", {"id": "b", "archived": True}) and counted()["@studio/late"] == 0
    # What no list shows is not counted, and no step of a turn says the counts again.
    world.create_session("untitled", "main")
    world.create_session("secret", "main", title="Private", private=True)
    world.update_session("two", status="running")
    world.told()
    assert world.others == []


def test_a_catalog_that_cannot_be_read_is_an_error_and_no_empty_projects(world, monkeypatch):
    from openprogram.interfaces.server.websocket_actions.project import _projects_snapshot

    def closed(self):
        raise StoreError("busy")

    monkeypatch.setattr(Catalog, "shown_by_project", closed)
    snapshot = _projects_snapshot(None)
    assert (snapshot["status"], snapshot["projects"]) == ("error", None)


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


def test_the_first_page_says_what_changed_since_the_last_one(world):
    def ask(since: str) -> dict:
        asker = Asker()
        asyncio.run(listing.handle_list_sessions(asker, {"include_archived": False, "limit": 1, "since": since}))
        assert [row["id"] for row in asker.answer["data"]] == ["top"]
        return asker.answer

    for id in ("old", "archived", "deleted", "top"):
        world.create_session(id, "main", title=id)
    world.create_session("secret", "main", title="Private", private=True)
    world.update_session("top", pinned=True)
    first = ask("")
    assert "changed" not in first and "removed" not in first
    assert (ask(first["stamp"])["changed"], ask(first["stamp"])["removed"]) == ([], [])

    world.update_session("archived", archived=True)
    world.update_session("secret", title="Still private")
    world.update_session("top", title="Top")
    world.delete_session("deleted")
    after = ask(first["stamp"])
    assert [(row["id"], row["archived"]) for row in after["changed"]] == [("archived", True)]
    assert after["removed"] == ["deleted"]
    assert "removed" not in ask("1:2"), "of another list, or too old"
