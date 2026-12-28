"""Recorded tasks: who shows one, what a deleted conversation takes with it, and the list with its deletion."""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.cli.commands.maintenance.storage import cmd_storage
from openprogram.interfaces.server.routes.settings import storage as routes
from openprogram.operations.storage import recordings as listing
from openprogram.operations.storage import report
from openprogram.programs.applications.workflow_recording import session
from openprogram.runtime.context.session_database import default_db
from openprogram.state.store import recordings
from openprogram.state.store.record import close_all, fork, open_record, purge

ONE, TWO = "0123456789ab", "ba9876543210"


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    state = home / ".openprogram"
    state.mkdir(parents=True)
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_DATA_DIR", raising=False)
    monkeypatch.setattr(report, "_unwritten", None)
    # The process-wide store belongs to the state directory of whichever test asked first.
    monkeypatch.setattr("openprogram.state.store.session.session_store.shared._default_store", None)
    yield state
    close_all()


def _recorded(state: Path, id: str, *, age: float = 3600, ended: bool = True, purpose: str = "routine") -> Path:
    folder = state / "recordings" / id
    (folder / "images").mkdir(parents=True)
    (folder / "images" / "0001.jpg").write_bytes(b"x" * 5000)
    events = [{"t": 100, "type": "page"}, {"t": 900, "type": "click", "image": "images/0001.jpg"},
              {"t": 1500, "type": "landed"}, {"t": 2000, "type": "say", "text": "each month"}]
    (folder / "events.jsonl").write_text("".join(json.dumps(event) + "\n" for event in events) + '{"t": 21', encoding="utf-8")
    started = time.time() - age
    (folder / "session.json").write_text(json.dumps({
        "id": id, "purpose": purpose, "source": "browser", "started_at": started, "max_seconds": 600,
        **({"ended_at": started + 3, "duration_ms": 3000, "steps": 2, "images": 1} if ended
           else {"ended_at": None, "duration_ms": None, "steps": 0, "images": 0}),
    }), encoding="utf-8")
    return folder


def _say(db, conversation: str, id: str, message: str = "m") -> None:
    db.create_session(conversation, "main", title=f"About {conversation}")
    db.append_message(conversation, {"id": message, "role": "user", "content": (
        f'Write it down\n\n<{recordings.TAG} id="{id}" path="C:\\x" purpose="routine">\nsteps\n</{recordings.TAG}>')})


def test_a_recording_goes_with_the_last_conversation_that_shows_it(state) -> None:
    kept, other = _recorded(state, ONE), _recorded(state, TWO)
    db = default_db()
    _say(db, "first", ONE)
    _say(db, "second", ONE)
    assert db.catalog.showing_recording(ONE) == ["first", "second"], "known as soon as the message is written"

    db.delete_session("first")
    assert kept.exists() and db.catalog.showing_recording(ONE) == ["second"]
    db.delete_session("second")
    assert not kept.exists() and other.exists(), "one that nobody sent is not theirs"


def test_a_fork_shows_it_too_and_a_purged_message_does_not(state) -> None:
    folder = _recorded(state, ONE)
    db = default_db()
    _say(db, "first", ONE)
    record = open_record("first", root=db.conversations_path)
    copy = fork(record, "m", "copy")
    db.catalog.update(copy)
    db.delete_session("first")
    assert folder.exists() and db.catalog.showing_recording(ONE) == ["copy"]

    purge(copy, ["m"])
    db.catalog.update(copy)
    assert db.catalog.showing_recording(ONE) == []
    db.catalog.compare()
    db.delete_session("copy")
    assert folder.exists(), "its message was purged, so the conversation did not show it; the list has it"


def test_a_message_from_before_the_notes_is_found_by_its_text(state) -> None:
    old, shared = _recorded(state, ONE), _recorded(state, TWO)
    db = default_db()
    for conversation, id, message in (("first", ONE, "m"), ("second", TWO, "m"), ("third", TWO, "m")):
        _say(db, conversation, id, message)
        record = open_record(conversation, root=db.conversations_path)
        if conversation != "third":     # its record says nothing of it, as one of version 1.15.15
            record.write(lambda w: w.sql("DELETE FROM item WHERE space=?", (recordings.SPACE,)))
        db.get_search_index().update(record)
    db.catalog.note(lambda w: w.sql("DELETE FROM document WHERE conversation<>'third'"))
    assert db.catalog.showing_recording(ONE) == []
    listed = {row["id"]: row["shown"] for row in listing.listed()["rows"]}
    assert listed == {ONE: 1, TWO: 2} and listing.listed(unused=True)["rows"] == []

    db.delete_session("third")
    assert shared.exists(), "the older conversation shows it"
    db.delete_session("first")
    db.delete_session("second")
    assert not old.exists() and not shared.exists()


def test_the_list_says_what_waits_and_what_an_ended_program_left(state) -> None:
    _recorded(state, ONE, age=7200)
    _recorded(state, TWO, age=5, ended=False)
    (state / "recordings" / "calls.jsonl").write_text("{}", encoding="utf-8")     # recorded model requests
    db = default_db()
    _say(db, "first", ONE)

    found = listing.listed()
    [newest, sent] = found["rows"]
    assert (newest["id"], newest["steps"], newest["images"], newest["duration_ms"]) == (TWO, 2, 1, 2000), "read from its lines"
    assert newest["recording"] is True and listing.listed(live=lambda _id: False)["rows"][0]["recording"] is False
    assert sent["shown"] == 1 and sent["conversations"] == [{"id": "first", "title": "About first"}]
    assert found["bytes"] > 10_000
    assert [row["id"] for row in listing.listed(unused=True)["rows"]] == [TWO]


def test_one_is_deleted_over_http_but_not_while_it_goes_on(state, monkeypatch) -> None:
    monkeypatch.setattr(routes, "require_owner", lambda _request: None)
    app = FastAPI()
    routes.register(app)
    client = TestClient(app)
    left = _recorded(state, ONE, age=5, ended=False)
    live = session.start("routine", source="browser")
    monkeypatch.setattr(routes, "_recorder", lambda: session)
    try:
        rows = {row["id"]: row for row in client.get("/api/storage/recordings").json()["rows"]}
        assert rows[live.id]["recording"] is True and rows[ONE]["recording"] is False
        assert client.post(f"/api/storage/recordings/{live.id}/delete").json()["code"] == "recording"
        done = client.post(f"/api/storage/recordings/{ONE}/delete").json()
        assert done["freed"] > 5000 and done["left"] is False and not left.exists()
        assert client.post(f"/api/storage/recordings/{ONE}/delete").status_code == 404
        assert client.post("/api/storage/recordings/..%2f..%2fagents/delete").status_code == 404
    finally:
        live.discard()
    monkeypatch.setattr(routes, "_recorder", lambda: None)
    assert client.get("/api/storage/recordings?unused=true").json() == {"rows": [], "bytes": 0, "usable": False}


def _cli(**values) -> int:
    return cmd_storage(argparse.Namespace(**{
        "storage_verb": "recordings", "recordings_action": None, "unused": False, "json": False, "yes": False, **values}))


def test_the_command_lists_and_deletes(state, capsys) -> None:
    folder = _recorded(state, ONE)
    _recorded(state, TWO, age=5, ended=False)
    _say(default_db(), "first", ONE)
    assert _cli() == 0
    out = capsys.readouterr().out
    assert ONE in out and "About first" in out and "recording now" in out
    assert _cli(recordings_action="delete", id=ONE) == 2 and folder.exists(), "nobody was there to be asked"
    assert _cli(recordings_action="delete", id=TWO, yes=True) == 1
    assert _cli(recordings_action="delete", id=ONE, yes=True) == 0 and not folder.exists()
    assert _cli(recordings_action="delete", id=ONE, yes=True) == 1


def test_deleting_a_session_skips_search_when_no_recordings_exist_on_disk(state, monkeypatch) -> None:
    (state / "recordings").mkdir(parents=True)
    (state / "recordings" / "calls.jsonl").write_text("{}", encoding="utf-8")
    db = default_db()
    db.create_session("plain", "main", title="Plain chat")
    db.append_message("plain", {"id": "m", "role": "user", "content": "hello world"})
    db.get_search_index().update(open_record("plain", root=db.conversations_path))

    monkeypatch.setattr(db.get_search_index(), "find", lambda *_, **__: pytest.fail("search index should not be queried"))
    db.delete_session("plain")
    assert db.get_session("plain") is None


def test_deleting_a_session_with_recordings_on_disk_never_scans_vocab(state, monkeypatch) -> None:
    folder = _recorded(state, ONE)
    db = default_db()
    db.create_session("unrelated", "main", title="Unrelated")
    db.append_message("unrelated", {"id": "u", "role": "user", "content": "recorded demonstration id without tag"})
    db.get_search_index().update(open_record("unrelated", root=db.conversations_path))

    _say(db, "legacy", ONE)
    legacy = open_record("legacy", root=db.conversations_path)
    legacy.write(lambda w: w.sql("DELETE FROM item WHERE space=?", (recordings.SPACE,)))
    db.get_search_index().update(legacy)

    search = db.get_search_index()
    asked: list[str] = []
    ask = search._ask
    monkeypatch.setattr(search, "_ask", lambda statement, *rest: (asked.append(statement), ask(statement, *rest))[1])

    db.delete_session("unrelated")
    assert folder.exists()
    assert not [s for s in asked if "_words" in s], asked

    asked.clear()
    db.delete_session("legacy")
    assert not folder.exists()
    assert not [s for s in asked if "_words" in s], asked
