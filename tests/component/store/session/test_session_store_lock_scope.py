"""Work on one conversation does not wait for another one."""
from __future__ import annotations

import threading

import pytest

from openprogram.state.store.session.session_store import SessionStore


def test_invalid_unhashable_session_id_is_still_rejected(tmp_path):
    store = SessionStore(tmp_path)
    assert store.get_session([]) is None  # type: ignore[arg-type]


@pytest.mark.parametrize("held", ["write", "delete"])
def test_a_conversation_held_by_a_slow_write_holds_no_other(tmp_path, monkeypatch, held):
    store = SessionStore(tmp_path / "sessions")
    store.create_session("slow", "main")
    store.create_session("fast", "main")
    assert len(store.list_sessions()) == 2      # the first list compares the catalog with every conversation
    entered, release = threading.Event(), threading.Event()

    def wait(*_args):
        entered.set()
        assert release.wait(30)

    def write():
        if held == "write":
            with store._opened_for_write("slow"):
                wait()
        else:
            store.delete_session("slow")

    if held == "delete":
        from openprogram.state.store.session.session_store import sessions
        real = sessions.removal.delete
        monkeypatch.setattr(sessions.removal, "delete", lambda record: (wait(), real(record)))
    slow = threading.Thread(target=write)
    slow.start()
    assert entered.wait(30)
    done = threading.Event()

    def work():
        store.append_message("fast", {"id": "m", "role": "user", "content": "x"})
        if store.get_session("fast") and [row["id"] for row in store.list_sessions()]:
            done.set()

    fast = threading.Thread(target=work)
    fast.start()
    try:
        assert done.wait(30), "another conversation waited"
        # And nobody who only reads waits for the writer either.
        assert store.get_session("slow")["id"] == "slow"
    finally:
        release.set()
        slow.join(30), fast.join(30)
    assert not slow.is_alive()
