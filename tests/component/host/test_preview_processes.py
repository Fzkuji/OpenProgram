"""Previews of web projects among the processes of a conversation: started at once, and stopped with it."""
from __future__ import annotations

from contextvars import copy_context
import threading
import time

import pytest

from openprogram.host import runtime_facts, web_preview
import openprogram.host.processes as processes
from openprogram.runtime.execution.run_control import reset_current_session_id, set_current_session_id


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    import openprogram.state.paths as paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    (tmp_path / "state").mkdir()
    token = set_current_session_id("preview-session")
    yield "preview-session"
    reset_current_session_id(token)


def _records_of_processes(monkeypatch, started):
    """Commands are noted in ``started`` instead of run, and stay live."""
    def start(command, cwd, *, store, env):
        time.sleep(0.2)  # As long as a supervisor takes to answer.
        session_id, execution_id, call = processes.current_owner()
        record = store.create(session_id=session_id, execution_id=execution_id, tool_call_id=call, command=command,
                              cwd=cwd, backend_id="local", tty=False, sandboxed=False)
        started.append((command, env.get("PORT")))
        return store.update(record["id"], status="running")

    monkeypatch.setattr(processes, "start", start)


def test_two_starts_at_once_run_one_server(tmp_path, conversation, monkeypatch):
    started, rows = [], []
    _records_of_processes(monkeypatch, started)
    found = web_preview.Found("dev", "serve it", str(tmp_path))

    def press():
        rows.append(web_preview.start(found, report_exit=False)["id"])

    presses = [threading.Thread(target=copy_context().run, args=(press,)) for _ in range(3)]
    for thread in presses:
        thread.start()
    for thread in presses:
        thread.join(30)
    assert len(started) == 1 and len(rows) == 3 and len(set(rows)) == 1
    # A port another preview is about to serve on is taken as well.
    port = web_preview._free_port()
    web_preview.start(web_preview.Found("a", "a", str(tmp_path), port=port))
    web_preview.start(web_preview.Found("b", "b", str(tmp_path), port=port))
    assert started[1] == ("a", None) and started[2][0] == "b" and started[2][1] not in (None, str(port))


def test_a_conversation_that_goes_takes_the_previews_of_its_sub_agents_with_it(tmp_path, conversation, monkeypatch):
    started, stopped = [], []
    _records_of_processes(monkeypatch, started)
    mine = web_preview.start(web_preview.Found("mine", "a", str(tmp_path)))["id"]
    ids = {}
    for session in ("sub-agent", "somebody-else"):
        token = set_current_session_id(session)
        try:
            ids[session] = web_preview.start(web_preview.Found(session, session, str(tmp_path)))["id"]
        finally:
            reset_current_session_id(token)
    store = processes.ProcessStore()
    with store.connect() as db:
        db.execute("UPDATE processes SET execution_id='called' WHERE id=?", (ids["sub-agent"],))
    monkeypatch.setattr(runtime_facts, "conversation_execution_ids", lambda session: ["called"])
    monkeypatch.setattr(processes, "control", lambda _store, name, kind, **_options: stopped.append((name, kind)))
    assert {row["id"] for row in web_preview.listed(conversation)} == {mine, ids["sub-agent"]}
    web_preview.stop_conversation(conversation)
    for thread in threading.enumerate():
        if thread.name == "stop-previews":
            thread.join(30)
    assert sorted(stopped) == sorted([(mine, "stop"), (ids["sub-agent"], "stop")])
