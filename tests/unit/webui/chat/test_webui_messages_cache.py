"""The chat server's ``_sessions`` rows follow SessionDB, which holds the messages."""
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


def test_get_or_create_conversation_hydrates_from_db(server) -> None:
    """A fresh worker process / restart sees pre-existing SessionDB
    conversations through the in-memory _sessions dict. The
    hydration must happen at conv creation time so existing webui
    code that reads conv["messages"] keeps working without changes."""
    srv, db = server
    db.create_session("c1", "main", title="from-db")
    db.append_message("c1", {"id": "m1", "role": "user",
                              "content": "hi", "timestamp": 1.0,
                              "predecessor": None})
    db.append_message("c1", {"id": "m2", "role": "assistant",
                              "content": "hello", "timestamp": 2.0,
                              "predecessor": "m1"})
    db.set_head("c1", "m2")

    conv = srv._get_or_create_session("c1")
    assert [m["id"] for m in conv["messages"]] == ["m1", "m2"]
    assert conv["head_id"] == "m2"


def test_append_msg_dual_writes_memory_and_db(server) -> None:
    """``_append_msg`` is the unified write path for non-dispatcher
    webui writes. Each call must:
      - mutate conv["messages"] (so existing readers see it immediately)
      - write to SessionDB.messages (so dispatcher/TUI/channels read fresh)
      - bump SessionDB.sessions.head_id (so get_branch follows the new leaf)
    """
    srv, db = server
    conv = srv._get_or_create_session("c1", agent_id="main")

    msg = {"id": "m1", "role": "user", "content": "hello",
           "timestamp": 1.0}
    srv._append_msg(conv, msg)

    # In-memory mirror
    assert [m["id"] for m in conv["messages"]] == ["m1"]
    assert conv["head_id"] == "m1"

    # SessionDB
    db_msgs = db.get_messages("c1")
    assert [m["id"] for m in db_msgs] == ["m1"]
    sess = db.get_session("c1")
    assert sess["head_id"] == "m1"


def test_append_msg_strict_raises_and_restores_mirror(server, monkeypatch) -> None:
    """A user message that starts a turn must reach the store: strict mode
    raises the store failure and puts the mirror back, while the default
    mode keeps logging and moving on."""
    srv, db = server
    conv = srv._get_or_create_session("c1", agent_id="main")
    srv._append_msg(conv, {"id": "m1", "role": "user", "content": "x",
                            "timestamp": 1.0})

    def _fail(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(db, "set_head", _fail)
    with pytest.raises(OSError, match="disk full"):
        srv._append_msg(conv, {"id": "m2", "role": "user", "content": "y",
                                "timestamp": 2.0}, strict=True)
    assert [m["id"] for m in conv["messages"]] == ["m1"]
    assert conv["head_id"] == "m1"

    srv._append_msg(conv, {"id": "m3", "role": "user", "content": "z",
                            "timestamp": 3.0})
    assert conv["head_id"] == "m3"


@pytest.mark.parametrize("last_used", [False, True], ids=["fresh", "last_used_model"])
def test_set_active_head_syncs_db_and_memory(server, last_used) -> None:
    """_set_active_head is the unified branch-switch primitive used by
    retry / edit / sibling-checkout. It must update SessionDB and the
    in-memory conv["head_id"].

    With a last used model recorded (any install that has sent a message),
    the new conversation still pins no model (it follows its Agent); the
    switch must succeed there too."""
    srv, db = server
    if last_used:
        from openprogram.models.providers.catalog.last_used import record_last_used_model
        record_last_used_model("openai-codex", "gpt-5")
    conv = srv._get_or_create_session("c1", agent_id="main")
    srv._append_msg(conv, {"id": "m1", "role": "user", "content": "x",
                            "timestamp": 1.0})
    srv._append_msg(conv, {"id": "m2", "role": "assistant", "content": "y",
                            "timestamp": 2.0})

    assert srv._set_active_head("c1", "m1") is True    # rewind to m1

    if last_used:
        assert db.get_session("c1").get("model_override") is None
        assert db.get_session("c1")["agent_id"] == "main"
    # SessionDB
    assert db.get_session("c1")["head_id"] == "m1"
    # In-memory mirror
    assert conv["head_id"] == "m1"
    assert [m["id"] for m in conv["messages"]] == ["m1"]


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
    srv._append_msg(conv, {"id": "m1", "role": "user", "content": "x",
                            "timestamp": 1.0})
    srv._set_active_head("c1", None)
    assert db.get_session("c1")["head_id"] is None
    assert conv["head_id"] is None


def test_agent_method_result_persists_via_append_msg(server) -> None:
    """The webui "run" action ends by calling _append_msg with the
    Agent method's return value as an assistant message. After
    task #17 that single _append_msg writes through to SessionDB,
    so a fresh worker can hydrate the run result without depending
    on _save_conversation having flushed."""
    srv, db = server
    conv = srv._get_or_create_session("c1", agent_id="main")
    # Simulate run action: the assistant result. fn-form no longer
    # writes a user-side anchor row — the Agent method's code node
    # (predecessor=ROOT) is the canonical record, so the only _append_msg
    # here is the assistant result.
    srv._append_msg(conv, {
        "id": "a1", "role": "assistant",
        "function": "create",          # tagged with function name
        "content": "Created the function successfully.",
        "timestamp": 2.0,
    })

    # The run action also stuffs function_trees on the conv dict.
    # function_trees stay in memory only — they're a separate concept
    # from chat messages and should NOT land in SessionDB.messages.
    conv["function_trees"] = [{"name": "create", "status": "success",
                                  "output": "ok"}]

    # New worker process (simulated) sees the messages via SessionDB
    fresh_msgs = db.get_branch("c1")
    fresh_ids = [m["id"] for m in fresh_msgs]
    assert fresh_ids == ["a1"]
    a_row = next(m for m in fresh_msgs if m["id"] == "a1")
    assert a_row["role"] == "assistant"
    assert a_row.get("function") == "create"

    by_role = {m["role"] for m in fresh_msgs}
    assert by_role == {"assistant"}
