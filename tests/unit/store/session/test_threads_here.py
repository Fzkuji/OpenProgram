"""Which conversation here an agent's session runs in, asked for every batch of an import."""
from __future__ import annotations

from openprogram.runtime.harnesses.handoff import write_record
from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import.followed import Followed


def _runs(store, session_id, provider, thread):
    if store.get_session(session_id) is None:
        store.create_session(session_id, "main", title=session_id)
    write_record(store, session_id, provider, "main", {"thread_id": thread, "seen": None, "at": 1})


def _threads(store, agent):
    store.list_sessions(limit=100)      # as every list, it takes up what was written since
    return {source_id: entry["session_id"] for source_id, entry in Followed(store).all(agent).items() if entry.get("engine")}


def test_every_session_an_engine_made_is_known_with_its_conversation(tmp_path) -> None:
    store = SessionStore(tmp_path / "sessions")
    for n in range(20):
        _runs(store, f"s{n}", "hermes-harness", f"thread-{n}")
    assert _threads(store, "hermes") == {f"thread-{n}": f"s{n}" for n in range(20)}
    _runs(store, "new", "hermes-harness", "thread-new")
    _runs(store, "s4", "cursor-harness", "chat-4")
    # A new session for a conversation: the one before stays known, so that it is not brought in either.
    _runs(store, "s3", "hermes-harness", "thread-moved")
    store.delete_session("s5")
    found = _threads(store, "hermes")
    assert (found["thread-new"], found["thread-moved"], found["thread-3"]) == ("new", "s3", "s3")
    assert _threads(store, "cursor") == {"chat-4": "s4"}
    assert Followed(store).entry("hermes", "thread-5")["deleted"] is True
    store.close()


def test_what_another_process_records_is_seen(tmp_path) -> None:
    store = SessionStore(tmp_path / "sessions")
    _runs(store, "s", "hermes-harness", "thread")
    assert _threads(store, "hermes") == {"thread": "s"}
    other = SessionStore(tmp_path / "sessions")
    _runs(other, "s", "hermes-harness", "thread-of-the-child")
    other.close()
    assert _threads(store, "hermes")["thread-of-the-child"] == "s"
    store.close()
