"""What the server adds for a private conversation: its fields, its refusals and its end."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.interfaces.server.server_runtime import private_chats
from openprogram.state.store.record import close_all
from openprogram.state.store.session.session_store import SessionStore


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "state" / "projects")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    yield store
    store.close()
    close_all()


@pytest.mark.parametrize("asked", [None, False, "true", 1])
def test_only_true_makes_a_private_conversation(asked):
    assert private_chats.session_fields(asked) == {}


def test_what_an_agent_started_from_it_is_found(store):
    store.create_session("local_p", "main", **private_chats.session_fields(True))
    store.create_session("local_c", "main", title="child", private=True, private_of="local_p")
    store.create_session("local_o", "main", title="other")
    assert private_chats.started_from("local_p") == ["local_c"]
    assert private_chats.is_private("local_p") and not private_chats.is_private("local_o")


def test_a_worker_that_starts_ends_those_before_it(store, monkeypatch):
    store.create_session("local_p", "main", **private_chats.session_fields(True))
    monkeypatch.setattr(private_chats, "_started_at", 0.0)
    assert private_chats._left_over(True) == []
    monkeypatch.setattr(private_chats, "_started_at", float("inf"))
    assert private_chats._left_over(True) == ["local_p"]
    assert private_chats._left_over(False) == [], "not idle for a day yet"


def test_memory_is_off_in_its_turns(store):
    from openprogram.runtime.conversation import memory_execution

    store.create_session("local_p", "main", **private_chats.session_fields(True))
    req = SimpleNamespace(session_id="local_p", agent_id="main", profile_snapshot={"id": "main"})
    with memory_execution.execution(req):
        assert req.memory_policy_override == {"mode": "off"}
        assert req.memory_policy_snapshot["mode"] == "off"


def test_it_cannot_be_exported(store, as_owner):
    from fastapi import FastAPI

    from openprogram.interfaces.server.routes.files import export

    store.create_session("local_p", "main", **private_chats.session_fields(True))
    app = FastAPI()
    export.register(app)
    assert as_owner(app).get("/api/sessions/local_p/export").status_code == 404


def test_a_session_still_open_elsewhere_is_tried_again(store, monkeypatch):
    replies = iter([False, True])
    tried = []
    monkeypatch.setattr(private_chats, "_RETRY_SECONDS", 0)
    monkeypatch.setattr(private_chats, "_remove_session", lambda *row: tried.append(row) or next(replies))
    private_chats._write_waiting([("claude", "s1")])
    private_chats._remove_waiting()
    assert tried == [("claude", "s1")] * 2
    assert private_chats._read_waiting() == []
