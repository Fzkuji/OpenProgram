"""A known local server starts at its first use and stops when idle; a long call
outlives the turn's wait. The connection lives on the Worker's loop, and each
call here comes from a loop of its own, as a chat turn's does."""
from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
import sys
import threading
import time

import pytest

from openprogram.extensions.mcp import background, registry
from openprogram.host.processes import ProcessStore, control

SERVER = Path(__file__).parent / "_mcp_task_server.py"
_CEILING = 60
HALF_AN_HOUR = 1801.0


class _Worker:
    def __init__(self, state, loop):
        self.state, self.loop = state, loop

    def run(self, coroutine):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(_CEILING)

    def restart(self):
        self.run(registry.shutdown_mcp_servers())
        self.run(registry.load_mcp_servers())

    def configure(self, **entry):
        (self.state / "mcp_servers.json").write_text(json.dumps({"servers": {"jobs": {
            "type": "local", "command": [sys.executable, str(SERVER)], "timeout_seconds": 30, **entry}}}))

    @staticmethod
    def call(tool, arguments, on_update=None):
        from openprogram.programs._host.runtime import _registry
        return asyncio.run(_registry[f"jobs__{tool}"].execute("call", arguments, None, on_update))

    @staticmethod
    def status():
        (status,) = registry.server_status()
        return status


@pytest.fixture
def worker(tmp_path, monkeypatch):
    from openprogram.host._platform import asyncio as platform_asyncio

    state = tmp_path / ".openprogram"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(registry, "_clients", {})
    monkeypatch.setattr(registry, "_registered_tool_names", {})
    monkeypatch.setattr(registry, "_loaded", False)
    monkeypatch.setattr(background, "_current", None)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(platform_asyncio, "_worker_loop", loop)
    running = _Worker(state, loop)
    running.configure()
    try:
        yield running
    finally:
        with contextlib.suppress(Exception):
            running.run(registry.shutdown_mcp_servers())
        loop.call_soon_threadsafe(loop.stop)
        thread.join(10)


@pytest.fixture
def in_a_chat(monkeypatch):
    monkeypatch.setattr(background, "_in_a_chat", lambda: True)
    monkeypatch.setattr("openprogram.host.processes.current_owner", lambda: ("conversation", None, None))
    monkeypatch.setattr(background, "TASK_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(background, "CALL_WAIT_SECONDS", 0.2)


def _ended(worker, record_id):
    store = ProcessStore(worker.state / "processes.db")
    deadline = time.monotonic() + _CEILING
    while (record := store.get(record_id))["status"] == "running":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    return record, store.output(record_id)


def test_a_call_from_a_turn_s_own_loop_is_answered(worker):
    worker.run(registry.load_mcp_servers())
    assert worker.status()["ready"]
    result = worker.call("plain", {})
    assert not result.is_error and result.content[0].text.isdigit()


def test_a_known_server_starts_at_its_first_call(worker):
    worker.run(registry.load_mcp_servers())
    worker.restart()
    status = worker.status()
    assert status["standby"] and not status["ready"] and status["error"] is None
    assert status["registered_tool_names"] == ["jobs__long", "jobs__plain"]
    assert not worker.call("plain", {}).is_error
    assert worker.status()["ready"] and not worker.status()["standby"]


def test_a_changed_command_and_keep_running_start_with_the_worker(worker):
    worker.run(registry.load_mcp_servers())
    worker.configure(env={"SOME": "value"})
    worker.restart()
    assert worker.status()["ready"]
    worker.configure(env={"SOME": "value"}, keep_running=True)
    worker.restart()
    assert worker.status()["ready"] and worker.status()["keep_running"]
    registry.get_client("jobs").last_used_at -= HALF_AN_HOUR
    assert asyncio.run(registry.end_idle()) == []


def test_an_idle_time_of_its_own_goes_before_the_general_one(worker):
    worker.configure(idle_minutes=0.5)
    worker.run(registry.load_mcp_servers())
    worker.call("plain", {})
    assert asyncio.run(registry.end_idle()) == [], "used less than half a minute ago"
    registry.get_client("jobs").last_used_at -= 31.0
    assert asyncio.run(registry.end_idle()) == ["jobs"]


def test_an_idle_server_stops_and_the_next_call_starts_it_again(worker):
    worker.run(registry.load_mcp_servers())
    first = worker.call("plain", {}).content[0].text
    assert asyncio.run(registry.end_idle()) == []
    registry.get_client("jobs").last_used_at -= HALF_AN_HOUR
    # From another thread's loop, as the idle reaper does.
    assert asyncio.run(registry.end_idle()) == ["jobs"]
    assert worker.status()["standby"] and worker.status()["tool_count"] == 2
    assert worker.call("plain", {}).content[0].text != first


def test_a_task_shows_its_progress_and_answers_the_turn_that_waits(worker):
    worker.run(registry.load_mcp_servers())
    said = []
    result = worker.call("long", {"steps": 2}, lambda update: said.append(update.details["progress"]["text"]))
    assert result.content[0].text == "long done"
    assert said and said[0].startswith("step ")


def test_a_long_task_goes_on_in_the_background_and_hands_over_its_result(worker, in_a_chat):
    from openprogram.runtime.conversation.process_notices import _notice

    worker.run(registry.load_mcp_servers())
    moved = worker.call("long", {"steps": 4})
    record_id = moved.details["background_session"]
    assert record_id in moved.content[0].text
    registry.get_client("jobs").last_used_at -= HALF_AN_HOUR
    assert asyncio.run(registry.end_idle()) == [], "a followed task keeps its server"
    record, output = _ended(worker, record_id)
    assert (record["status"], record["exit_code"], output) == ("exited", 0, "long done\n")
    store = ProcessStore(worker.state / "processes.db")
    assert [item["id"] for item in store.unreported_exits()] == [record_id]
    notice = _notice(record, store)
    assert "server: jobs" in notice and "tool: long" in notice and "long done" in notice


def test_a_background_call_can_be_stopped(worker, in_a_chat):
    worker.run(registry.load_mcp_servers())
    record_id = worker.call("plain", {"seconds": 60}).details["background_session"]
    store = ProcessStore(worker.state / "processes.db")
    assert control(store, record_id, "stop")["status"] == "stopped"
    assert store.unreported_exits() == []
    assert not worker.call("plain", {}).is_error


def test_a_call_left_by_a_former_process_is_told_as_ended(worker, in_a_chat):
    store = ProcessStore(worker.state / "processes.db")
    record = store.create(session_id="conversation", execution_id=None, tool_call_id=None,
                          command="jobs__plain {}", cwd=None, backend_id="mcp")
    store.update(record["id"], status="running", background=True, kind="mcp",
                 mcp={"server": "jobs", "tool": "plain", "task_id": None})
    worker.run(registry.load_mcp_servers())
    ended, output = _ended(worker, record["id"])
    assert ended["exit_code"] == 1 and "is not known" in output


def test_a_call_whose_conversation_was_deleted_does_not_keep_the_others_waiting(worker, in_a_chat, monkeypatch):
    store = ProcessStore(worker.state / "processes.db")
    record = store.create(session_id="conversation", execution_id=None, tool_call_id=None,
                          command="jobs__plain {}", cwd=None, backend_id="mcp")
    record = store.update(record["id"], status="running", background=True, kind="mcp",
                          mcp={"server": "jobs", "tool": "plain", "task_id": None})
    monkeypatch.setattr(background, "_left_behind", lambda: [{**record, "id": "removed meanwhile"}, record])
    worker.run(background.resume(lambda _server: None))
    assert _ended(worker, record["id"])[0]["exit_code"] == 1
