"""A command's supervisor opens the shared database once, not once per
operation: the close of its last connection writes the log back."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys

import pytest

import openprogram.host.processes as processes
from openprogram.host import sandbox
from openprogram.host.processes.store import ProcessStore

COUNTED_SUPERVISOR = """
import sys
opened = []
sys.addaudithook(lambda event, args: opened.append(1) if event == "sqlite3.connect" else None)
from openprogram.host.processes import supervisor
supervisor.main()
sys.stderr.write(str(len(opened)))
"""


def _create(store):
    return store.create(session_id="conversation", execution_id=None, tool_call_id=None,
                        command="make", cwd="/work", backend_id="local")


@pytest.fixture
def opened(monkeypatch):
    """The connections this process makes from here on."""
    connections = []
    connect = sqlite3.connect

    def counted(*args, **options):
        connections.append(connect(*args, **options))
        return connections[-1]

    monkeypatch.setattr(sqlite3, "connect", counted)
    return connections


def _is_open(connection) -> bool:
    try:
        connection.execute("SELECT 1")
        return True
    except sqlite3.ProgrammingError:
        return False


def test_a_supervisor_opens_the_database_once(tmp_path):
    store = ProcessStore(tmp_path / "processes.db")
    record = _create(store)
    program = "for n in range(5): print(n, flush=True); __import__('time').sleep(0.06)"
    launch = {"args": [sys.executable, "-c", program], "cwd": str(tmp_path)}
    ran = subprocess.run([sys.executable, "-c", COUNTED_SUPERVISOR, str(store.path), record["id"]],
                         input=json.dumps(launch).encode(), capture_output=True, timeout=60)
    assert store.get(record["id"])["status"] == "exited", ran.stderr.decode()
    assert store.output(record["id"]).split() == list("01234")
    # A supervisor on Windows opens it for each operation (``ProcessStore``).
    assert os.name == "nt" or ran.stderr.decode() == "1"


@pytest.mark.skipif(os.name != "posix", reason="POSIX shell commands")
def test_a_command_call_opens_the_database_once_in_the_worker(tmp_path, monkeypatch, opened):
    from openprogram.programs.tools.files.bash import session

    monkeypatch.setattr(processes, "current_owner", lambda: ("conversation", None, None))
    monkeypatch.setattr(sandbox, "resolve_policy", lambda *a, **k: None)
    store = ProcessStore(tmp_path / "processes.db")
    monkeypatch.setattr(session, "ProcessStore", lambda: store)
    del opened[:]
    reply = session.run("echo hi", cwd=str(tmp_path), run_command="echo hi", tty=False, yield_ms=20_000)
    assert reply.output == "hi\n"
    assert len(opened) == 1 and not _is_open(opened[0])


def test_a_held_connection_is_closed_with_the_last_hold(tmp_path, opened):
    store = ProcessStore(tmp_path / "processes.db")
    record = _create(store)
    del opened[:]
    with store.held(), store.held():
        store.update(record["id"], status="running")
        store.append_output(record["id"], b"text\n")
    assert len(opened) == 1 and not _is_open(opened[0])
    assert store.output(record["id"]) == "text\n"


def test_a_held_connection_follows_a_database_made_again(tmp_path, opened):
    """What is written into a deleted file is seen by nobody: a supervisor
    has to find its record gone there and stop its command."""
    store = ProcessStore(tmp_path / "processes.db", keep_open=True)
    try:
        record = _create(store)
        for path in tmp_path.glob("processes.db*"):
            path.rename(tmp_path / f"old-{path.name}")
        ProcessStore(tmp_path / "processes.db")
        assert store.get(record["id"]) is None
    finally:
        store.release()


def test_a_failed_operation_leaves_no_transaction_behind(tmp_path, opened):
    with ProcessStore(tmp_path / "processes.db").held() as store:
        record = _create(store)
        with pytest.raises(sqlite3.Error):
            with store.connect() as db:
                db.execute("UPDATE processes SET session_id='other'")
                db.execute("INSERT INTO no_such_table VALUES(1)")
        assert not _is_open(opened[-1])
        assert store.get(record["id"])["session_id"] == "conversation"


def test_a_removed_record_leaves_no_bytes_of_its_command_and_output(tmp_path):
    store = ProcessStore(tmp_path / "processes.db")
    kept, removed = _create(store), store.create(
        session_id="private", execution_id=None, tool_call_id=None, command="echo unmistakable-word", cwd="/work",
        backend_id="local")
    store.update(removed["id"], status="exited", exit_code=0)
    assert b"unmistakable-word" in _bytes_of(store.path)
    store.remove(removed["id"])
    assert b"unmistakable-word" not in _bytes_of(store.path)
    assert store.get(kept["id"])["command"] == "make"


def _bytes_of(path) -> bytes:
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    db.close()
    return path.read_bytes()
