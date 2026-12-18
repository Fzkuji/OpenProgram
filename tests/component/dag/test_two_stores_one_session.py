import time
from pathlib import Path

import pytest

from openprogram.state.store.session.files import session_log
from openprogram.state.store.session.files.session_log import SessionLog, encode_record


@pytest.fixture(autouse=True)
def _writer_role():
    """Tests choose the log they write; the role goes back as it was."""
    was = session_log.is_main_writer()
    yield
    (session_log.claim_main_writer if was else session_log.release_main_writer)()


def test_our_write_does_not_hide_an_earlier_foreign_write(tmp_path: Path) -> None:
    """Two stores in one process index the same session; neither may hide the other's node.

    The reply placeholder and the context snapshot of one turn are written
    through different stores. Stamping the snapshot's write as "synced"
    made its store skip the placeholder forever, and the resume after an
    approval failed with "continuation assistant placeholder is missing".
    """
    first, second = SessionLog(tmp_path / "s1"), SessionLog(tmp_path / "s1")
    first.write_history(0, "user", "u1", {"id": "u1"})
    first.mark_synced(first.stat_fingerprint())
    second.mark_synced(second.stat_fingerprint())

    first.write_history(1, "llm", "reply", {"id": "reply"})
    second.write_history(2, "call", "snapshot", {"id": "snapshot"})

    assert second.stale()


def test_our_own_write_keeps_the_index_synced(tmp_path: Path) -> None:
    session = SessionLog(tmp_path / "s1")
    session.write_history(0, "user", "u1", {"id": "u1"})
    session.mark_synced(session.stat_fingerprint())
    session.write_history(1, "llm", "reply", {"id": "reply"})
    session.write_meta({"head_id": "reply"})

    assert not session.stale()


def test_a_foreign_write_in_the_same_moment_as_ours_is_still_seen(tmp_path: Path, monkeypatch) -> None:
    """Another process writes after our record and before we note ours as known."""
    ours = SessionLog(tmp_path / "s1")
    ours.write_history(0, "user", "u1", {"id": "u1"})
    ours.mark_synced(ours.stat_fingerprint())
    append = ours._append

    def overtaken(*args, **kwargs):
        append(*args, **kwargs)
        ours.agent_directory.mkdir(exist_ok=True)
        (ours.agent_directory / "1-other.jsonl").write_bytes(
            encode_record(time.time_ns(), "node.put", {"payload": {"id": "theirs", "seq": 2}}))

    monkeypatch.setattr(ours, "_append", overtaken)
    ours.write_history(1, "llm", "reply", {"id": "reply", "seq": 1})

    assert ours.stale()
    assert [node["id"] for node in ours.list_history()] == ["u1", "reply", "theirs"]


def test_our_own_first_write_to_either_log_keeps_the_index_synced(tmp_path: Path) -> None:
    session = SessionLog(tmp_path / "s1")
    session.mark_synced(session.stat_fingerprint())
    for writer in (session_log.release_main_writer, session_log.claim_main_writer):
        writer()
        for index in range(2):
            session.write_history(index, "user", f"{writer.__name__}-{index}", {"id": f"{writer.__name__}-{index}"})
            assert not session.stale()
