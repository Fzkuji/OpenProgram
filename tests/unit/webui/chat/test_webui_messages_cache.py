"""The record of a conversation holds its messages and its head; ``_sessions``
holds the settings, the runtime and the usage of an open one."""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.runtime.context.session_database import SessionDB


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Fresh SessionDB + isolated webui module state.

    We import server fresh per test so its module-level
    ``_sessions`` starts clean, and point SessionDB.default_db at a
    store of its own.
    """
    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db",
                        lambda: db)
    # A last used model recorded by another test would pin every new
    # conversation here; each test starts from its own config.
    (tmp_path / "state").mkdir()
    from openprogram.state import paths
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")

    # Reset webui module state. We don't reimport — we just clear the
    # in-process structures so each test sees a clean slate.
    from openprogram.interfaces.server import server as srv
    srv._sessions.clear()
    return srv, db


def test_an_open_conversation_holds_no_message_and_no_head(server) -> None:
    """What moved the head, and when the conversation was opened, makes no
    difference: everybody asks the record."""
    srv, db = server
    db.create_session("c1", "main", title="from-db")
    db.append_message("c1", {"id": "m1", "role": "user", "content": "hi", "predecessor": None})
    db.append_message("c1", {"id": "m2", "role": "assistant", "content": "hello", "predecessor": "m1"})

    conv = srv._get_or_create_session("c1")
    assert srv._selected_head("c1") == "m2"
    # Another turn, which this conversation in memory hears nothing of.
    db.append_message("c1", {"id": "m3", "role": "user", "content": "more", "predecessor": "m2"})
    assert srv._selected_head("c1") == "m3"
    msg = {"id": "m4", "role": "user", "content": "next"}
    srv.append_user_message(conv, msg)
    assert msg["predecessor"] == "m3" and srv._selected_head("c1") == "m4"
    assert srv._set_active_head("c1", "m2") and srv._selected_head("c1") == "m2"
    srv._save_session("c1")
    assert srv._selected_head("c1") == "m2"
    assert not {"messages", "head_id"} & conv.keys()


def test_the_first_message_creates_the_conversation(server) -> None:
    srv, db = server
    conv = srv._get_or_create_session("c1", agent_id="main")
    conv["thinking_effort"] = "high"
    srv._save_session("c1")
    assert db.get_session("c1") is None     # a chat nobody typed in

    srv.append_user_message(conv, {"id": "m1", "role": "user", "content": "hello", "source": "web"})

    assert [(m["id"], m["content"]) for m in db.get_branch("c1")] == [("m1", "hello")]
    assert db.message_exists("c1", "ROOT")
    row = db.get_session("c1")
    assert (row["head_id"], row["thinking_effort"]) == ("m1", "high")


def test_a_message_that_cannot_be_stored_is_refused(server, monkeypatch) -> None:
    srv, db = server
    conv = srv._get_or_create_session("c1", agent_id="main")
    srv.append_user_message(conv, {"id": "m1", "role": "user", "content": "x"})

    def _fail(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(db, "set_head", _fail)
    with pytest.raises(OSError, match="disk full"):
        srv.append_user_message(conv, {"id": "m2", "role": "user", "content": "y"})


@pytest.mark.parametrize("last_used", [False, True], ids=["fresh", "last_used_model"])
def test_set_active_head_moves_the_stored_head(server, last_used) -> None:
    """_set_active_head is the unified branch-switch primitive.

    With a last used model recorded (any install that has sent a message),
    the new conversation still pins no model (it follows its Agent); the
    switch must succeed there too."""
    srv, db = server
    if last_used:
        from openprogram.models.providers.catalog.last_used import record_last_used_model
        record_last_used_model("openai-codex", "gpt-5")
    conv = srv._get_or_create_session("c1", agent_id="main")
    srv.append_user_message(conv, {"id": "m1", "role": "user", "content": "x"})
    db.append_message("c1", {"id": "m2", "role": "assistant", "content": "y", "predecessor": "m1"})

    assert srv._set_active_head("c1", "m1") is True    # rewind to m1

    if last_used:
        assert db.get_session("c1").get("model_override") is None
        assert db.get_session("c1")["agent_id"] == "main"
    assert db.get_session("c1")["head_id"] == "m1"
    assert [m["id"] for m in db.get_branch("c1")] == ["m1"]


def test_set_active_head_on_a_record_without_agent(server) -> None:
    """A session whose first record came from a settings write (a draft's
    model pick) has no stored ``agent_id``; switching its head still works."""
    srv, db = server
    db.update_session("c2", provider_override="openai-codex", model_override="gpt-5")
    db.append_message("c2", {"id": "m1", "role": "user", "content": "x",
                              "timestamp": 1.0, "predecessor": None})
    db.append_message("c2", {"id": "m2", "role": "assistant", "content": "y",
                              "timestamp": 2.0, "predecessor": "m1"})
    db.set_head("c2", "m2")
    assert db.read_disk_meta("c2").get("agent_id") is None

    assert srv._set_active_head("c2", "m1") is True
    assert db.get_session("c2")["head_id"] == "m1"


def test_set_active_head_to_none_clears(server) -> None:
    srv, db = server
    conv = srv._get_or_create_session("c1", agent_id="main")
    srv.append_user_message(conv, {"id": "m1", "role": "user", "content": "x"})
    srv._set_active_head("c1", None)
    assert db.get_session("c1")["head_id"] is None
