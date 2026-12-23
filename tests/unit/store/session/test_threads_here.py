"""Which conversation here an agent's session belongs to, asked for every batch of an import."""
from __future__ import annotations

from openprogram.state.store import SessionStore
from openprogram.state.store.session.external_import import codex_sync


def _runs(store, session_id, provider, thread):
    store.create_session(session_id, "main", title=session_id)
    store.update_session_dict(session_id, codex_sync.THREADS_FIELD, lambda _now: {provider: {"main": {"thread_id": thread}}})


def test_only_conversations_whose_log_moved_are_read_again(tmp_path, monkeypatch) -> None:
    store = SessionStore(tmp_path / "sessions")
    for n in range(20):
        _runs(store, f"s{n}", "hermes-harness", f"thread-{n}")
    read, meta = [], codex_sync._session_meta
    monkeypatch.setattr(codex_sync, "_session_meta", lambda store, sid: read.append(sid) or meta(store, sid))

    assert codex_sync.threads_here(store, "hermes-harness") == {f"thread-{n}": f"s{n}" for n in range(20)}
    assert len(read) == 20
    read.clear()
    _runs(store, "new", "hermes-harness", "thread-new")
    _runs(store, "s3", "hermes-harness", "thread-moved")
    _runs(store, "s4", "cursor-harness", "chat-4")
    store.delete_session("s5")
    found = codex_sync.threads_here(store, "hermes-harness")
    assert (found["thread-new"], found["thread-moved"]) == ("new", "s3")
    assert not {"thread-3", "thread-4", "thread-5"} & found.keys()
    assert codex_sync.threads_here(store, "cursor-harness") == {"chat-4": "s4"}
    assert sorted(read) == ["new", "s3", "s4"]
    store.close()


def test_what_another_process_records_is_seen(tmp_path, monkeypatch) -> None:
    """A process that is not the Worker writes a log of its own beside the conversation's."""
    from openprogram.state.store.session.files import session_log

    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr(session_log, "is_main_writer", lambda: True)
    _runs(store, "s", "hermes-harness", "thread")
    assert codex_sync.threads_here(store, "hermes-harness") == {"thread": "s"}
    monkeypatch.setattr(session_log, "is_main_writer", lambda: False)
    other = SessionStore(tmp_path / "sessions")
    _runs(other, "s", "hermes-harness", "thread-of-the-child")
    other.close()
    assert codex_sync.threads_here(store, "hermes-harness") == {"thread-of-the-child": "s"}
    store.close()
