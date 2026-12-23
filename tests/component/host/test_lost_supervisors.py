"""A running command stays listed and stoppable whatever its supervisor's
identity reads as, and one whose record is gone does not run on."""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

import openprogram.host.processes as processes
from openprogram.host import sandbox
from openprogram.host._platform import changes, process_exits
from openprogram.host._platform.processes import process_alive
from openprogram.host.processes import channel, record_changes
from openprogram.host.processes import store as store_module
from openprogram.host.processes.store import RETENTION_SECONDS, ProcessStore
from openprogram.host.processes.unlisted import unlisted_commands
from openprogram.operations.diagnostics import checks
from tests.support.waiting import wait_until

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX shell commands")


@pytest.fixture
def store(monkeypatch, tmp_path):
    monkeypatch.setattr(processes, "current_owner", lambda: ("conversation", None, None))
    monkeypatch.setattr(sandbox, "resolve_policy", lambda *a, **k: None)
    store = ProcessStore(tmp_path / "processes.db")
    started = []
    create = store.create
    monkeypatch.setattr(store, "create", lambda **kw: started.append(create(**kw)) or started[-1])
    yield store
    for record in filter(None, (store.get(r["id"]) for r in started)):
        if record["status"] in {"starting", "running", "stopping"}:
            processes.control(store, record["id"], "stop")


@pytest.fixture
def following(monkeypatch):
    monkeypatch.setattr(process_exits, "_watches", set())
    monkeypatch.setattr(process_exits, "_queued", [])
    process_exits.start()
    yield
    process_exits.stop()


def _reconcile(store):
    """What the worker does when a supervisor's end is announced."""
    with changes.listen(record_changes.SUPERVISORS_TOPIC) as listener:
        record_changes.follow_supervisors(store)
        ended = [key.split(":", 1)[1] for key in listener.wait(1)]
    assert process_exits.watched() or ended
    return ended, record_changes.follow_supervisors(store, ended)


def test_a_command_outlasts_another_zone_language_and_an_unreadable_identity(store, following, monkeypatch):
    record = processes.start("echo ready; sleep 100", store=store)
    try:
        monkeypatch.setenv("TZ", "Asia/Kathmandu")
        monkeypatch.setenv("LC_ALL", "zh_CN.UTF-8")
        time.tzset()
        assert _reconcile(store) == ([], 0)
        with monkeypatch.context() as unreadable:
            unreadable.setattr(store_module, "process_identity", lambda pid: None)
            assert not record_changes.supervisor_gone(store, record["id"], record["supervisor_pid"])
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()
    assert store.get(record["id"])["status"] == "running"
    assert processes.control(store, record["id"], "stop")["status"] == "stopped"


def test_a_record_an_earlier_version_lost_is_running_again(store):
    record = processes.start("sleep 100", store=store)
    # What the version before recorded, read in another language, and then
    # took for the end of the supervisor.
    store.update(record["id"], supervisor_start=None, supervisor_identity="not a date", status="unknown",
                 lost_at=time.time() - 2 * RETENTION_SECONDS)
    assert store.prune() == 0, "its supervisor answers"
    found = store.get(record["id"])
    assert (found["status"], found["lost_at"]) == ("running", None)
    assert (found["supervisor_start"], found["supervisor_identity"]) == (record["supervisor_start"], None)

    store.update(record["id"], supervisor_start=None, supervisor_identity="not a date", status="unknown", lost_at=time.time())
    record_changes.follow_supervisors(store)
    assert store.get(record["id"])["status"] == "running"
    assert processes.control(store, record["id"], "stop")["status"] == "stopped"


def test_a_lost_record_whose_supervisor_ended_is_dropped(store):
    record = processes.start("sleep 100", store=store)
    os.kill(record["supervisor_pid"], signal.SIGKILL)
    assert wait_until(lambda: not process_alive(record["supervisor_pid"]), timeout=10)
    try:
        assert record_changes.supervisor_gone(store, record["id"], record["supervisor_pid"])
        assert store.prune(time.time() + RETENTION_SECONDS + 60) == 1
        assert store.get(record["id"]) is None
    finally:
        os.killpg(record["pid"], signal.SIGKILL)


def test_the_doorbell_tells_its_supervisor_from_a_stranger(store):
    record = processes.start("sleep 100", store=store)
    assert channel.answers(record) is True
    assert channel.answers({**record, "notify_token": "0" * 32}) is False
    assert channel.answers({**record, "notify_port": None}) is None
    processes.control(store, record["id"], "stop")
    assert wait_until(lambda: channel.answers(record) is False, timeout=10)


def test_an_earlier_supervisor_that_keeps_the_connection_open_answers(monkeypatch):
    import socket

    monkeypatch.setattr(channel, "_ANSWER_SECONDS", 0.2)
    with socket.create_server(("127.0.0.1", 0)) as server:
        held = []
        threading.Thread(target=lambda: held.append(server.accept()), daemon=True).start()
        assert channel.answers({"notify_port": server.getsockname()[1], "notify_token": "t"}) is True
    held[0][0].close()


def test_a_deleted_record_stops_its_command_and_its_supervisor(store, tmp_path, monkeypatch):
    errors = tmp_path / "supervisor.err"
    popen = subprocess.Popen

    def launch(*args, **kwargs):
        with errors.open("wb") as stream:
            return popen(*args, **{**kwargs, "stderr": stream})

    monkeypatch.setattr(processes.subprocess, "Popen", launch)
    record = processes.start("sleep 100", store=store)
    with store.connect() as db:
        db.execute("DELETE FROM processes WHERE id=?", (record["id"],))
    channel.poke(record)
    assert wait_until(lambda: not process_alive(record["pid"]), timeout=10)
    assert wait_until(lambda: not process_alive(record["supervisor_pid"]), timeout=10)
    assert errors.read_bytes() == b""


def test_output_without_a_record_stops_the_command_without_a_ring(store):
    record = processes.start("while :; do echo more; sleep 0.2; done", store=store)
    with store.connect() as db:
        db.execute("DELETE FROM processes WHERE id=?", (record["id"],))
    assert wait_until(lambda: not process_alive(record["pid"]), timeout=10)


def test_doctor_names_a_command_no_record_lists(store, monkeypatch):
    listed = processes.start("sleep 100", store=store)
    unlisted = processes.start("true hunter2 && sleep 101", store=store)
    # The record is left out of what the doctor reads, not deleted: a supervisor that
    # finds it gone while it still starts ends its command.
    read = SimpleNamespace(path=store.path, get=lambda key: None if key == unlisted["id"] else store.get(key),
                           list=lambda: [record for record in store.list() if record["id"] != unlisted["id"]])
    # The shell inside the group's leader starts a moment after the record says running.
    assert wait_until(lambda: any("sleep 101" in item.command for item in unlisted_commands(read)))
    (found,) = unlisted_commands(read)
    assert (found.supervisor_pid, found.leader_pid) == (unlisted["supervisor_pid"], unlisted["pid"])
    monkeypatch.setattr(processes, "ProcessStore", lambda: read)
    ok, label, detail = checks._check_background_commands()
    assert not ok and label == "background commands"
    assert f"kill -TERM -- -{unlisted['pid']}" in detail
    # Its name only: arguments can hold credentials, and this report leaves the computer.
    assert ": sleep (kill" in detail and "hunter2" not in detail and "101" not in detail.split("(")[0]
    processes.control(store, unlisted["id"], "stop")
    assert unlisted_commands(read) == [] and process_alive(listed["supervisor_pid"])
