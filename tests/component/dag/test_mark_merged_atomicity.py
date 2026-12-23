"""Marking branches as merged adds to what is marked."""
import threading
from pathlib import Path

from openprogram.state.store.session.session_store import SessionStore


def test_concurrent_mark_merged_preserves_both_heads(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "sessions"
    store = SessionStore(root)
    store.create_session("s1", "main")
    waiting = threading.Barrier(2)

    def mark(target: SessionStore, head: str) -> None:
        opened = target._open

        def open_then_wait(*args, **kwargs):
            pair = opened(*args, **kwargs)
            monkeypatch.setattr(target, "_open", opened)
            waiting.wait(timeout=30)        # both have opened it before either writes
            return pair

        monkeypatch.setattr(target, "_open", open_then_wait)
        target.mark_merged("s1", [head])

    threads = [threading.Thread(target=mark, args=(SessionStore(root), head)) for head in ("head-a", "head-b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()

    assert store.merged_heads("s1") == {"head-a", "head-b"}
    assert set(store.read_disk_meta("s1")["merged_heads"]) == {"head-a", "head-b"}


def test_mark_merged_preserves_order_and_is_idempotent(tmp_path: Path) -> None:
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main")

    store.mark_merged("s1", [" a ", "", "a", "b"])
    store.mark_merged("s1", ["b", "c"])

    assert store.read_disk_meta("s1")["merged_heads"] == ["a", "b", "c"]
