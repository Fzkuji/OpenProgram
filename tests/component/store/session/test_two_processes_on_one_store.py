"""Two processes on one store.

This process is one of them; the other is a spawned Python process with a
store of its own, told what to call over a pipe.
docs/reference/design/runtime/session/storage-consistency.html.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import threading
import time
import traceback
from pathlib import Path

import pytest

from openprogram.host._platform import changes
from openprogram.state.store.session import change_notices
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.session.session_store.index import ROWS_TOPIC
from tests.support.run_rows import write_run_rows

WATCHDOG = 60.0


def _add_one(store: SessionStore, session_id: str, name: str) -> None:
    def add(text: str | None) -> str:
        document = json.loads(text or "{}")
        return json.dumps({**document, name: document.get(name, 0) + 1})

    store.state_file_at(store._session_dir(session_id), "shared.json").change(add)


def _serve(root: str, pipe) -> None:
    import openprogram.state.paths as paths
    paths.get_state_dir = lambda: Path(root).parent
    store = SessionStore(Path(root))
    pipe.send(("ok", None))
    while True:
        try:
            method, args, kwargs = pipe.recv()
        except EOFError:
            os._exit(0)
        if method == "die before the row is written":
            store._note_written = lambda *_args: os._exit(9)
            continue
        try:
            if method == "add_many":
                session_id, name, count = args
                pipe.send(("ok", [_add_one(store, session_id, name) for _ in range(count)] and None))
                continue
            if method == "write_run_rows":
                pipe.send(("ok", write_run_rows(store, *args)))
                continue
            pipe.send(("ok", getattr(store, method)(*args, **kwargs)))
        except BaseException:  # noqa: BLE001 - reported to the test
            pipe.send(("error", traceback.format_exc()))


class OtherProcess:
    def __init__(self, root: Path) -> None:
        context = mp.get_context("spawn")
        self._pipe, theirs = context.Pipe()
        self.process = context.Process(target=_serve, args=(str(root), theirs), daemon=True)
        self.process.start()
        theirs.close()
        self._answer()

    def _answer(self):
        assert self._pipe.poll(WATCHDOG), "the other process does not answer"
        outcome, value = self._pipe.recv()
        assert outcome == "ok", value
        return value

    def __getattr__(self, method: str):
        def call(*args, **kwargs):
            self._pipe.send((method, args, kwargs))
            return self._answer()
        return call

    def dies_writing(self, method: str, *args) -> None:
        """It is killed after its write to the record and before the one to the catalog."""
        self._pipe.send(("die before the row is written", (), {}))
        self._pipe.send((method, args, {}))
        self.process.join(WATCHDOG)
        assert self.process.exitcode == 9

    def stop(self) -> None:
        self._pipe.close()
        self.process.join(5)
        if self.process.is_alive():
            self.process.kill()
            self.process.join(5)


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    return tmp_path / "projects"


@pytest.fixture
def ours(root):
    store = SessionStore(root)
    yield store
    store.close()


@pytest.fixture
def other(root, ours):
    ours.create_session("shared", "main", title="first title")
    process = OtherProcess(root)
    yield process
    process.stop()


def _rows(store) -> dict[str, dict]:
    return {row["id"]: row for row in store.list_sessions(limit=None, include_archived=True)}


def _soon(condition):
    """Without a restart. A list looks at the file at most once a second and reads it on a
    thread, so the condition has to ask for a list each time."""
    deadline = time.monotonic() + WATCHDOG
    while not (found := condition()) and time.monotonic() < deadline:
        time.sleep(0.05)
    return found


def test_another_process_s_conversations_and_titles_are_listed(root, ours, other):
    announced: list[str] = []
    stop = changes.subscribe(ROWS_TOPIC, lambda ids: announced.extend(ids))
    try:
        ours.list_sessions()
        other.create_session("theirs", "main", title="made there")
        assert _soon(lambda: _rows(ours).get("theirs", {}).get("title") == "made there")
        other.update_session("shared", title="second title")
        assert _soon(lambda: _rows(ours)["shared"]["title"] == "second title")
        assert _soon(lambda: {"theirs", "shared"} <= set(announced))
    finally:
        stop()


@pytest.mark.parametrize("write", [
    lambda store: store.update_session("shared", pinned=True),
    lambda store: store.append_message("shared", {"id": "m1", "role": "user", "content": "hi"}),
    lambda store: store.set_branch_name("shared", "main", "first"),
], ids=["a field", "a message", "a branch"])
def test_a_write_puts_no_old_title_back(root, ours, other, write):
    ours.get_session("shared")
    other.update_session("shared", title="second title")
    write(ours)
    assert _rows(ours)["shared"]["title"] == _rows(SessionStore(root))["shared"]["title"] == "second title"
    assert ours.get_session("shared")["title"] == "second title"


def test_what_another_process_writes_is_seen_by_the_next_read(root, ours, other):
    ours.append_message("shared", {"id": "m1", "role": "user", "content": "asked"})
    assert [row["id"] for row in ours.get_messages("shared")] == ["m1"]
    other.append_message("shared", {"id": "r1", "role": "assistant", "content": "a", "predecessor": "m1"})
    assert [row["id"] for row in ours.get_messages("shared")] == ["m1", "r1"]
    other.merge_node_metadata("shared", "r1", {"status": "running"})
    assert ours.get_node("shared", "r1").metadata["status"] == "running"
    other.update_node("shared", "r1", output="answered")
    assert ours.get_branch("shared")[-1]["content"] == "answered"
    other.delete_nodes("shared", ["r1"])
    assert [row["id"] for row in ours.get_messages("shared")] == ["m1"]


def test_the_change_of_another_process_is_told_once_and_a_row_of_a_run_is_not(root, ours, other, monkeypatch):
    ours.append_message("shared", {"id": "m1", "role": "user", "content": "asked"})
    told: list[str] = []
    monkeypatch.setattr(change_notices, "_foreign_change_observer", told.append)
    other.write_run_rows("shared", [("executions", {"execution_id": "e", "status": "running"})])
    ours.get_messages("shared")
    told.clear()
    other.merge_node_metadata("shared", "m1", {"k": 1})
    ours.get_messages("shared"), ours.get_messages("shared")
    assert told == ["shared"]


def test_the_change_of_another_process_is_told_after_a_write_here_that_changed_nothing(root, ours, other, monkeypatch):
    """Such a write leaves no stamp, and the clock may give the next one of another process the same or an earlier one."""
    ours.append_message("shared", {"id": "m1", "role": "user", "content": "asked"})
    told: list[str] = []
    monkeypatch.setattr(change_notices, "_foreign_change_observer", told.append)
    ours.get_messages("shared")
    with monkeypatch.context() as ahead:
        ahead.setattr("openprogram.state.store.record.record.now", lambda: time.time_ns() // 1_000_000 + 60_000)
        write_run_rows(ours, "shared", [])
    told.clear()
    other.merge_node_metadata("shared", "m1", {"k": 1})
    ours.get_messages("shared")
    assert told == ["shared"]


def test_two_processes_that_change_one_state_document_lose_neither_change(root, ours, other):
    folder = ours._session_dir("shared")
    failed = []

    def add_ours():
        try:
            for _ in range(60):
                _add_one(ours, "shared", "ours")
        except Exception as error:  # noqa: BLE001 - shown below
            failed.append(error)

    thread = threading.Thread(target=add_ours)
    thread.start()
    other.add_many("shared", "theirs", 60)
    thread.join(WATCHDOG)
    assert not failed and json.loads(ours.state_file_at(folder, "shared.json").read_text()) == {"ours": 60, "theirs": 60}


def test_opening_the_store_leaves_a_running_row_alone(root, ours):
    ours.create_session("shared", "main", title="first title")
    ours.create_session("beside", "main", title="beside")
    ours.update_session("shared", status="running")
    other = OtherProcess(root)
    try:
        other.update_session("beside", title="written there")
        assert _rows(ours)["shared"]["status"] == "running"
        # It runs nothing: the value may be left over from a process that died.
        assert {row["id"]: row["status"] for row in other.list_sessions()} == {"shared": "idle", "beside": "idle"}
        other.update_session("shared", title="renamed while it runs")
        assert _soon(lambda: _rows(ours)["shared"]["title"] == "renamed while it runs")
        assert _rows(ours)["shared"]["status"] == "running"
        ours.update_session("shared", status="idle")
        assert _rows(ours)["shared"]["status"] == "idle"
    finally:
        other.stop()


def test_a_conversation_of_a_killed_process_is_listed_after_the_next_sweep(root, ours, other):
    ours.reconcile_index()
    other.dies_writing("create_session", "lost", "main")
    assert ours.get_session("lost")["id"] == "lost" and "lost" not in _rows(ours)
    assert ours.reconcile_index() == {"lost"}
    assert "lost" in _rows(ours)


def test_a_message_of_a_killed_process_is_shown_after_the_next_sweep(root, ours, other):
    before = _rows(ours)["shared"]["updated_at"]
    ours.reconcile_index()
    other.dies_writing("append_message", "shared", {"id": "m1", "role": "user", "content": "hi"})
    assert ours.reconcile_index() == {"shared"}
    assert _rows(ours)["shared"]["updated_at"] > before


def test_a_conversation_deleted_elsewhere_leaves_the_list(root, ours, other):
    ours.list_sessions()
    other.delete_session("shared")
    assert _soon(lambda: "shared" not in _rows(ours))
    ours.create_session("after", "main", title="after")
    assert set(_rows(ours)) == set(_rows(SessionStore(root))) == {"after"}


@pytest.fixture
def announced():
    ids: list[str] = []
    stop = changes.subscribe(ROWS_TOPIC, lambda changed: ids.extend(changed))
    yield ids
    stop()


def test_a_change_of_another_process_is_announced(root, ours, other, announced):
    ours.append_message("shared", {"id": "m1", "role": "user", "content": "hi"})
    other.update_session("shared", title="second title")
    assert _soon(lambda: _rows(ours)["shared"]["title"] == "second title")
    assert _soon(lambda: "shared" in announced)
    announced.clear()
    other.delete_session("shared")
    assert _soon(lambda: _rows(ours) == {})
    assert _soon(lambda: "shared" in announced)


def test_the_clients_are_told(root, ours, other, monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.session import listing
    from openprogram.runtime.context import session_database

    frames: list[dict] = []
    monkeypatch.setattr(server, "_broadcast", lambda frame: frames.append(json.loads(frame)))
    monkeypatch.setattr(session_database, "default_db", lambda: ours)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda _sid: "Home")
    # A test that served a list before, in this process, left its subscription: every frame would come twice.
    monkeypatch.setattr(changes, "_callbacks", {})
    monkeypatch.setattr(listing, "_registry_followed", False)
    for _list in range(2):  # each list asks for it, and the first one subscribes
        listing._follow_registry()
    other.update_session("shared", title="second title")
    assert _soon(lambda: (ours.list_sessions(), frames)[1])
    assert [(frame["type"], frame["data"]["title"]) for frame in frames] == [("session_updated", "second title")]
    frames.clear()
    other.delete_session("shared")
    assert _soon(lambda: (ours.list_sessions(), frames)[1])
    assert frames == [{"type": "session_deleted", "session_id": "shared"}]


def test_the_sweep_waits_for_the_first_list_and_runs_once_a_minute(monkeypatch):
    from openprogram.runtime.jobs.runner import recovery
    from openprogram.state.store import session as session_package
    from openprogram.state.store.session.session_store import index

    swept: list[float] = []
    clock = [1000.0]
    store = type("Store", (), {"reconcile_index": lambda self: swept.append(clock[0])})()
    monkeypatch.setattr(session_package, "default_store", lambda: store)
    monkeypatch.setattr(recovery.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(index, "first_list_served", index.shared.threading.Event())
    served, unserved = recovery.RecoveryOperations(), recovery.RecoveryOperations()

    served._sweep_registry()
    assert swept == []
    index.first_list_served.set()
    for clock[0] in (1005.0, 1010.0, 1064.0, 1065.0):
        served._sweep_registry()
    assert swept == [1005.0, 1065.0]

    index.first_list_served.clear()
    swept.clear()
    for clock[0] in (2000.0, 2059.0, 2060.0):  # nobody opens the app
        unserved._sweep_registry()
    assert swept == [2060.0]
