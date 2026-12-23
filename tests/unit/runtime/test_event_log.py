"""What the event log keeps of an event."""
from __future__ import annotations

import json

from openprogram.runtime.events import event_log
from openprogram.runtime.events.bus import make_event


def test_text_that_is_not_valid_unicode_is_kept(tmp_path, monkeypatch):
    log = tmp_path / "events.jsonl"
    monkeypatch.setattr(event_log, "_event_log_path", lambda _event: log)
    text = "a file named \udcff, 文件"

    event_log._write_event_sync(make_event("tool.after", "tool", {"result_text": text}))

    assert json.loads(log.read_text(encoding="utf-8"))["payload"]["result_text"] == text


def test_frames_are_counted_by_their_type_and_not_written(tmp_path, monkeypatch):
    log = tmp_path / "events.jsonl"
    monkeypatch.setattr(event_log, "_event_log_path", lambda _event: log)
    monkeypatch.setattr(event_log, "_frames", {})
    for n in range(1000):
        event_log.log_event(make_event("ws.frame", "system", {"frame": {"type": "a" if n % 4 else "b", "data": "x"}}))
    assert not log.exists()
    event_log.flush_event_log()
    event_log.flush_event_log()
    [line] = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert line["type"] == "ws.frame.counts" and line["payload"]["counts"] == {"a": 750, "b": 250}


def test_the_counts_of_a_process_that_sends_on_are_written_in_between(tmp_path, monkeypatch):
    log = tmp_path / "events.jsonl"
    monkeypatch.setattr(event_log, "_event_log_path", lambda _event: log)
    monkeypatch.setattr(event_log, "_frames", {})
    monkeypatch.setattr(event_log, "FRAME_COUNT_SECONDS", 0.0)
    event_log.log_event(make_event("ws.frame", "system", {"frame": {"type": "a"}}))
    assert json.loads(log.read_text(encoding="utf-8"))["payload"]["counts"] == {"a": 1}


def test_a_conversation_without_a_folder_is_not_searched_for(tmp_path, monkeypatch):
    """Its lock is held meanwhile, and the first message waited until every project was read."""
    from openprogram.state.store.session.files import placement
    from openprogram.state.store.session.session_store import SessionStore, shared

    store = SessionStore(tmp_path / "projects")
    store.create_session("there", "main")
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(shared, "_default_store", store)
    searches = []
    monkeypatch.setattr(placement, "iter_session_dirs", lambda root: searches.append(root) or iter(()))
    for sid in ("not-yet", "there"):
        event_log.log_event(make_event("turn.start", "user", {}, {"session": sid}))
    event_log.flush_event_log()
    assert searches == []
    shared_log = (tmp_path / "logs" / "events.jsonl").read_text(encoding="utf-8")
    assert "not-yet" in shared_log and '"there"' not in shared_log
    assert '"there"' in (store._session_dir("there") / "events.jsonl").read_text(encoding="utf-8")
    store.close()


def test_an_event_of_a_deleted_conversation_is_not_written(tmp_path, monkeypatch):
    """The shared log would keep its text."""
    from openprogram.state.store.session.session_store import SessionStore, shared

    store = SessionStore(tmp_path / "projects")
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr(shared, "_default_store", store)
    store.create_session("ended", "main")
    store.delete_session("ended")
    event_log._write_event_sync(make_event("tool.after", "tool", {"result_text": "said"}, {"session": "ended"}))
    assert not list(tmp_path.rglob("events.jsonl"))
    store.close()
