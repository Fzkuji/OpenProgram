"""The search index and the conversation facts are brought up to date by the Utility host.

The Worker sends ids; the child reads each conversation once, writes its search rows and
``checkpoint/facts.json`` and no conversation. Tests with the ``host`` fixture start the
real child on a state folder of their own.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from openprogram.host._platform.processes import process_alive
from openprogram.operations.utility_host import index_refresh, service
from openprogram.operations.utility_host.service import JobFailed, UtilityHost
from openprogram.state.store.session.files.session_log import SessionLog
from openprogram.state.store.session.reading import index_refresh as reading
from openprogram.state.store.session.reading.search_index import SessionSearchIndex
from openprogram.state.store.session.session_store import SessionStore, facts, shared
from openprogram.state.store.snapshot.checkpoint import CheckpointStore, manifest


def _until(condition, seconds=20.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def _say(store: SessionStore, sid: str, name: str, text: str, at: float = 1.0, before=None) -> None:
    if store.listed_session(sid) is None:
        store.create_session(sid, "main")
    store.append_message(sid, {"id": name, "role": "user", "content": text, "timestamp": at, "predecessor": before})


def _ids(hits) -> list[str]:
    return [hit["id"] for hit in hits]


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr(shared, "_default_store", store)
    yield store
    reading.set_search_refresher(None)
    facts.set_facts_refresher(None)
    store.get_search_index().close()
    store.close()


@pytest.fixture
def folds(monkeypatch) -> list[str]:
    """The conversations this process read whole."""
    read: list[str] = []
    list_history = SessionLog.list_history
    monkeypatch.setattr(SessionLog, "list_history", lambda log: read.append(log.path.name) or list_history(log))
    return read


@pytest.fixture
def host(monkeypatch):
    monkeypatch.setenv(service.SWITCH, "on")
    host = UtilityHost()
    monkeypatch.setattr(service, "bulk", host)
    yield host
    pid = host._child.process.pid if host._child is not None else None
    host.stop()
    assert pid is None or _until(lambda: not process_alive(pid), 2), "the child outlived its host"


@pytest.fixture
def refresher(store, monkeypatch):
    """Makes the Worker's side: by default with the real host, else with ``call``."""
    monkeypatch.setattr(reading, "QUERY_WAIT_SECONDS", 20.0)  # The child's start is not the subject.
    made: list[index_refresh.IndexRefresh] = []

    def make(call=index_refresh._call, running=()):
        one = index_refresh.IndexRefresh(lambda: store, lambda: set(running), call)
        made.append(one)
        reading.set_search_refresher(one.search)
        facts.set_facts_refresher(one.facts)
        return one

    yield make
    for one in made:
        one.stop()
        if one._thread is not None:
            one._thread.join(10)
            assert not one._thread.is_alive()


def _here(store, sent=None):
    """The job without a process: on a second store that only reads."""
    reader = SessionStore(store.root_path, read_only=True)

    def call(args):
        if sent is not None:
            sent.append((list(args["changed"]), list(args["deleted"])))
        reader.get_search_index().open_file()
        return reading.refresh(reader, args["changed"], args["deleted"], seconds=args["seconds"])

    call.index = reader.get_search_index()
    return call


# One read


def test_one_refresh_reads_a_conversation_once_and_leaves_valid_rows_and_facts(store, folds):
    _say(store, "s", "m1", "zircon plan")
    _say(store, "other", "o1", "nothing to read here")
    reader = SessionStore(store.root_path, read_only=True)
    folds.clear()
    assert reading.refresh(reader, ["s"]) == {"left": [], "unread": {}}
    assert folds == ["s"] and not reader._sessions

    fresh = SessionStore(store.root_path, read_only=True)
    assert _ids(fresh.search_messages("zircon", refresh=False)) == ["m1"]
    assert fresh.facts_for(["s"], wait=0)["s"]["preview"] == "zircon plan"
    assert fresh.unindexed_count() == 1
    assert reading.refresh(reader, ["s"]) == {"left": [], "unread": {}} and folds == ["s"]

    # Facts that are gone are written again without touching the rows, and the other way round.
    (store._session_dir("s") / "checkpoint" / "facts.json").unlink()
    reading.refresh(reader, ["s"])
    assert folds == ["s", "s"] and fresh.facts_for(["s"], wait=0)["s"]
    reader.get_search_index().delete_sessions(["s"])
    reading.refresh(reader, ["s"])
    assert folds == ["s", "s", "s"] and _ids(fresh.search_messages("zircon", refresh=False)) == ["m1"]


def test_a_call_ends_after_its_time_and_names_what_is_left(store):
    for i in range(4):
        _say(store, f"s{i}", f"m{i}", "zircon")
    reader = SessionStore(store.root_path, read_only=True)
    order = ["s2", "s0", "s1", "s3"]
    answer = reading.refresh(reader, order, seconds=0.0)
    assert answer == {"left": order[1:], "unread": {}}
    # One that holds already takes no turn.
    assert reading.refresh(reader, order, seconds=0.0)["left"] == ["s1", "s3"]


def test_a_conversation_that_cannot_be_read_is_reported_and_the_others_are_indexed(store, tmp_path):
    for sid in ("stopped", "blamed", "good"):
        _say(store, sid, f"{sid}1", "zircon")
    path = CheckpointStore(store._session_dir("stopped"))._rewind_intent_path("key")
    path.parent.mkdir(parents=True, exist_ok=True)
    manifest.save(path, {
        "version": 1, "transaction_id": "rewind_test", "idempotency_key": "key", "turn_ids": [],
        "expected_head_id": "stopped1", "target_head_id": None, "target_msg_id": "stopped1", "status": "prepared",
        "actions": [], "conflicts": [], "unavailable": [], "error": None})
    reader = SessionStore(store.root_path, read_only=True)
    asked = []

    def starting(path):
        asked.append(path and path.parent.name)
        return path is None or path.parent.name != "blamed"

    answer = reading.refresh(reader, ["stopped", "blamed", "good"], starting=starting)
    assert answer == {"left": [], "unread": {"stopped": "unfinished_rewind", "blamed": "skipped"}}
    assert asked == ["stopped", "blamed", "good", None]
    assert _ids(reader.search_messages("zircon", refresh=False)) == ["good1"]
    assert reader.unindexed_count() == 2
    path.unlink()  # As the owner's next open leaves it.
    assert reading.refresh(reader, ["stopped"]) == {"left": [], "unread": {}}
    assert reader.unindexed_count() == 1


def test_a_damaged_index_is_made_again(store):
    _say(store, "s", "m1", "zircon")
    reader = SessionStore(store.root_path, read_only=True)
    reading.refresh(reader, ["s"])
    index = reader.get_search_index()
    index.close()
    data = bytearray(index.db_path.read_bytes())
    data[4096:] = b"\xff" * (len(data) - 4096)  # The header stays, so it opens.
    index.db_path.write_bytes(data)
    assert reader.search_messages("zircon", refresh=False) == [] and reader.unindexed_count() == 1
    for _ in range(2):  # The first call may be the one that finds the damage.
        try:
            reading.refresh(reader, ["s"])
        except Exception:  # noqa: BLE001 - the Worker sends it again
            continue
    assert _ids(reader.search_messages("zircon", refresh=False)) == ["m1"] and reader.unindexed_count() == 0


# The child


def test_a_search_and_facts_come_from_the_child(store, host, refresher, folds, monkeypatch):
    monkeypatch.setattr(facts, "MAX_WAIT_SECONDS", 20.0)
    monkeypatch.setattr(SessionSearchIndex, "_reindex_one", lambda *a, **k: pytest.fail("indexed in the Worker"))
    refresher()
    _say(store, "s", "m1", "zircon plan")
    folds.clear()
    assert _ids(store.search_messages("zircon")) == ["m1"]
    assert host._child is not None
    _say(store, "s", "m2", "more zircon", 2.0, "m1")
    assert _ids(store.search_messages("zircon")) == ["m2", "m1"]
    known = store.facts_for(["s", "gone"], wait=20.0)
    assert known["s"]["preview"] == "more zircon" and known["gone"] is None
    assert folds == []


def test_any_conversation_write_in_the_child_raises(store):
    _say(store, "s", "m1", "zircon")
    before = (store._session_dir("s") / "main.jsonl").read_bytes()
    program = """
import sys
from openprogram.state.store.session.files.session_log import ConversationWriteForbidden, SessionLog
from openprogram.state.store.session.reading import index_refresh
from openprogram.state.store.session.session_store import ReadOnlyStoreError, SessionStore
root = sys.argv[1]
print(index_refresh.refresh_in_child(root, ["s"], [], 2.0))
row = {"id": "x", "role": "user", "content": "x"}
for write, refusal in (
    (lambda: index_refresh._child_store.append_message("s", row), ReadOnlyStoreError),
    (lambda: SessionStore(root).append_message("s", {**row, "predecessor": "m1"}), ConversationWriteForbidden),
    (lambda: SessionLog(index_refresh._child_store._session_dir("s")).write_meta({"title": "x"}),
     ConversationWriteForbidden),
):
    try:
        write()
    except refusal:
        continue
    sys.exit("a write went through")
"""
    done = subprocess.run([sys.executable, "-c", program, str(store.root_path)], capture_output=True, text=True,
                          cwd=Path(__file__).resolve().parents[3], timeout=60)
    assert done.returncode == 0, done.stderr
    assert done.stdout.startswith("{'left': [], 'unread': {}}")
    assert (store._session_dir("s") / "main.jsonl").read_bytes() == before


@pytest.mark.parametrize("why", ["off", "postgres"])
def test_without_the_child_the_worker_gives_the_same_answers(store, host, refresher, monkeypatch, why):
    from openprogram.state import relational

    refresher()
    _say(store, "s", "m1", "zircon plan")
    _say(store, "t", "t1", "zircon in another", 2.0)
    with_child = store.search_sessions("zircon")
    store.get_search_index().close()
    host.stop()     # First: Windows deletes no file the child has open.
    (store.root_path / "search_index.sqlite").unlink()
    monkeypatch.setattr(service, "bulk", UtilityHost())
    if why == "off":
        monkeypatch.setenv(service.SWITCH, "off")
    else:
        # Only where the job runs: the test has no server, so the index stays a file.
        call = index_refresh._call

        def on_postgres(args):
            with monkeypatch.context() as patch:
                patch.setattr(relational, "configured_relational_dialect", lambda: "postgres")
                patch.setattr(reading, "refresh_here", lambda **args: args)
                assert call(args) == args  # not sent to the child
            return reading.refresh_here(**args)

        refresher(on_postgres)
    try:
        _say(store, "u", "u1", "a third zircon", 3.0)
        here = store.search_sessions("zircon")
        assert service.bulk._child is None
        assert _ids(here) == ["u1", "t1", "m1"] and here[1:] == with_child
    finally:
        service.bulk.stop()


# What the Worker sends


def test_a_deleted_conversation_is_never_found(store, refresher, monkeypatch):
    sent = []
    refresher(_here(store, sent))
    _say(store, "s", "m1", "zircon")
    _say(store, "t", "t1", "zircon", 2.0)
    assert _ids(store.search_messages("zircon")) == ["t1", "m1"]
    with monkeypatch.context() as patch:
        patch.setattr(store._search_changed, "set", lambda: None)  # The sender does not hear of it yet.
        store.delete_session("s")
    # The index still has its rows; the registry decides.
    assert "s" in store.get_search_index().fingerprints()
    assert _ids(store.search_messages("zircon", refresh=False)) == ["t1"]
    store._search_changed.set()
    assert _until(lambda: "s" not in store.get_search_index().fingerprints(), 10)
    assert (["s"] in [deleted for _changed, deleted in sent]) and _ids(store.search_messages("zircon")) == ["t1"]


def test_a_search_answers_without_the_index_file_and_recovers(store, refresher, monkeypatch):
    held = threading.Event()
    held.set()
    here = _here(store)
    refresher(lambda args: held.wait(20) and here(args))
    for i in range(3):
        _say(store, f"s{i}", f"m{i}", "zircon", float(i))
    assert len(store.search_messages("zircon")) == 3
    held.clear()
    if os.name == "nt":  # Windows deletes no file that is open.
        here.index.close()
    reader_index = store.root_path / "search_index.sqlite"
    for suffix in ("", "-wal", "-shm"):
        Path(f"{reader_index}{suffix}").unlink(missing_ok=True)
    monkeypatch.setattr(reading, "QUERY_WAIT_SECONDS", 0.05)
    began = time.monotonic()
    assert store.search_messages("zircon") == [] and store.unindexed_count() == 3
    assert store.unindexed_count(session_ids={"s1"}) == 1
    assert time.monotonic() - began < 5  # It did not wait for the index.
    held.set()
    assert _until(lambda: store.unindexed_count() == 0)
    assert len(store.search_messages("zircon")) == 3


def test_a_conversation_being_answered_is_sent_now_and_then_and_once_when_its_turn_ends(
        store, refresher, monkeypatch):
    monkeypatch.setattr(index_refresh, "WATCH_SECONDS", 0.05)
    sent, running = [], {"s"}
    one = refresher(_here(store, sent), running)
    one._running = lambda: running
    _say(store, "s", "m1", "zircon")
    assert _ids(store.search_messages("zircon")) == ["m1"]  # Never sent before: at once.
    assert [ids for ids, _ in sent] == [["s"]]
    store.append_message("s", {"id": "m2", "role": "assistant", "content": "zircon reply", "timestamp": 2.0,
                               "predecessor": "m1"})
    assert _ids(store.search_messages("zircon")) == ["m1"]
    time.sleep(0.3)
    assert [ids for ids, _ in sent] == [["s"]]
    running.clear()
    assert _until(lambda: len(sent) == 2)
    assert _ids(store.search_messages("zircon")) == ["m2", "m1"]
    time.sleep(0.3)
    assert [ids for ids, _ in sent] == [["s"], ["s"]]


def test_every_way_messages_are_written_reaches_the_index(store, refresher):
    """Web turns and imports write nodes, a scheduled run writes in its own process and a
    deletion can be undone: none of them waits for the next look at every conversation."""
    from openprogram.state.store.session.nodes import Call
    from openprogram.state.store.session.session_node_writer import SessionNodeWriter

    refresher(_here(store))
    _say(store, "s", "m1", "zircon")
    assert _ids(store.search_messages("zircon")) == ["m1"]

    SessionNodeWriter(store, "s").append_many(
        [Call(id=f"m{i}", role="user", output="zircon", created_at=float(i), predecessor=f"m{i - 1}") for i in (2, 3)])
    assert _ids(store.search_messages("zircon")) == ["m3", "m2", "m1"]

    deleted = store.delete_nodes("s", ["m3"])
    assert _ids(store.search_messages("zircon")) == ["m2", "m1"]
    store.restore_deleted_nodes("s", deleted["op_id"])
    assert _ids(store.search_messages("zircon")) == ["m3", "m2", "m1"]

    store._flush_index()
    other = SessionStore(store.root_path)  # As another process has it.
    _say(other, "s", "m4", "zircon", 4.0, "m3")
    other.close()
    # A list, which a search asks for too, notices the registry row within a second.
    assert _until(lambda: _ids(store.search_messages("zircon")) == ["m4", "m3", "m2", "m1"], 10)


def test_a_turn_on_a_branch_that_is_not_selected_is_a_running_one():
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server import server

    with TestClient(server.create_app(), base_url="http://127.0.0.1:18100"):
        server._running_tasks["here"] = {}
        server._branch_running_tasks[("there", "branch_b")] = {}
        try:
            assert index_refresh._installed._running() == {"here", "there"}
        finally:
            server._running_tasks.pop("here")
            server._branch_running_tasks.pop(("there", "branch_b"))
    assert index_refresh._installed is None and reading._refresher is None and facts._refresher is None


def test_text_streamed_into_a_running_turn_is_found_within_the_interval(store, refresher, monkeypatch):
    monkeypatch.setattr(index_refresh, "WATCH_SECONDS", 0.05)
    monkeypatch.setattr(index_refresh, "RUNNING_SECONDS", 0.4)
    refresher(_here(store), {"s"})
    _say(store, "s", "m1", "hello")
    store.append_message("s", {"id": "m2", "role": "assistant", "content": "", "timestamp": 2.0, "predecessor": "m1"})
    assert _ids(store.search_messages("hello")) == ["m1"]
    assert _until(lambda: not store._search_dirty)
    store.update_stream_progress("s", "m2", output="a zircon so far", change={"output_tail": "a zircon so far"})
    assert not store._search_dirty  # A quiet write is no signal; the files tell.
    assert _until(lambda: _ids(store.search_messages("zircon", refresh=False)) == ["m2"], 10)


def test_after_the_first_page_every_conversation_is_looked_at(store, refresher):
    _say(store, "s", "m1", "zircon")
    _say(store, "t", "t1", "zircon", 2.0)
    store.get_search_index().prepare()
    store._drain_search_queues()  # As a new Worker starts: nothing is known to have changed.
    sent = []
    one = refresher(_here(store, sent))

    async def run():
        stop = asyncio.Event()
        task = asyncio.create_task(one.run(stop))
        assert await asyncio.to_thread(_until, lambda: store.unindexed_count() == 0)
        stop.set()
        await task

    asyncio.run(run())
    assert sorted(sent[0][0]) == ["s", "t"] and len(sent) == 1
    assert all(store.facts_for(["s", "t"], wait=0).values())


def test_a_query_waits_only_a_moment_and_a_failed_call_is_repeated(store, refresher, monkeypatch):
    monkeypatch.setattr(reading, "QUERY_WAIT_SECONDS", 0.1)
    monkeypatch.setattr(index_refresh, "RETRY_SECONDS", 0.3)
    release, tried, here = threading.Event(), [], _here(store)

    def call(args):
        tried.append(args["changed"])
        if len(tried) == 1:
            release.wait(20)
            raise JobFailed("index.refresh", "crashed")
        return here(args)

    refresher(call)
    _say(store, "s", "m1", "zircon")
    began = time.monotonic()
    assert store.search_messages("zircon") == []
    assert time.monotonic() - began < 5
    release.set()
    assert _until(lambda: _ids(store.search_messages("zircon", refresh=False)) == ["m1"])
    assert tried == [["s"], ["s"]]


def test_an_unread_conversation_is_reported_once_and_tried_again_later(store, refresher, monkeypatch, caplog):
    monkeypatch.setattr(index_refresh, "UNREAD_SECONDS", 0.3)
    answers = [{"left": [], "unread": {"s": "unfinished_rewind"}}] * 2
    here, tried = _here(store), []

    def call(args):
        tried.append(args["changed"])
        return answers.pop() if answers else here(args)

    refresher(call)
    _say(store, "s", "m1", "zircon")
    assert _until(lambda: store.search_messages("zircon"))
    assert tried == [["s"]] * 3
    assert [r.getMessage() for r in caplog.records if "unfinished_rewind" in r.getMessage()] == [
        "conversation s is not in the search index: unfinished_rewind"]


def test_another_store_is_served_in_this_process(store, refresher, tmp_path):
    refresher(lambda args: pytest.fail("sent the wrong store's conversations"))
    other = SessionStore(tmp_path / "elsewhere")
    _say(other, "s", "m1", "zircon")
    assert _ids(other.search_messages("zircon")) == ["m1"] and other.facts_for(["s"])["s"]["preview"] == "zircon"
    other.get_search_index().close()
    other.close()


# The command line


@pytest.mark.parametrize("worker_runs", [True, False])
def test_the_command_line_indexes_only_without_a_worker(store, monkeypatch, capsys, worker_runs):
    from openprogram.interfaces.cli.commands.conversations import sessions

    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: object() if worker_runs else None)
    _say(store, "s", "m1", "zircon")
    assert sessions._cmd_session_search("zircon", as_json=True) == 0
    answer = json.loads(capsys.readouterr().out)
    if worker_runs:
        assert answer["message_matches"] == [] and answer["index_pending"] == 1
        assert sessions._cmd_session_search("zircon") == 0
        assert "still being indexed: 1 conversation(s)" in capsys.readouterr().out
    else:
        assert _ids(answer["message_matches"]) == ["m1"] and "index_pending" not in answer
