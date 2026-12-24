"""Previews of web projects among the processes of a conversation: started at once, and stopped with it."""
from __future__ import annotations

from contextvars import copy_context
from dataclasses import replace
import socket
import sys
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


@pytest.fixture
def real_servers(conversation, monkeypatch):
    """The conversation, whose servers are real processes and are stopped at the end."""
    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: False)
    yield conversation
    web_preview.stop(conversation)


def _static_site(tmp_path):
    (tmp_path / "site").mkdir()
    (tmp_path / "site/index.html").write_text("<h1>x</h1>", encoding="utf-8")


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


def test_a_preview_is_listed_once_answers_and_stops(tmp_path, real_servers):
    _static_site(tmp_path)
    [found] = web_preview.detect(tmp_path / "site")
    started = web_preview.start(found, report_exit=False)
    ready = web_preview.wait(started["id"], 30)
    assert ready["status"] == "ready" and ready["url"].startswith("http://127.0.0.1:")
    assert web_preview.start(found)["id"] == started["id"]
    assert [row["id"] for row in web_preview.listed(real_servers)] == [started["id"]]
    assert ready["url"] in web_preview.note_for_model(real_servers)
    assert web_preview.stop(real_servers) == ["static pages"]
    assert web_preview.listed(real_servers) == [] and web_preview.note_for_model(real_servers) == ""


def test_a_server_that_ends_is_shown_as_failed(tmp_path, real_servers):
    command = web_preview._line([sys.executable, "-c", "print('no module'); raise SystemExit(3)"])
    started = web_preview.start(web_preview.Found("bad", command, str(tmp_path)), report_exit=False)
    ended = web_preview.wait(started["id"], 30)
    assert (ended["status"], ended["exit_code"]) == ("failed", 3)
    assert "no module" in web_preview.output(started["id"])
    assert web_preview.listed(real_servers)[0]["status"] == "failed"


#: A server that serves on 8000 or the port in its arguments, and on no taken one, as Django's does.
TAKES_ONE_PORT = '''import socket, sys, time
port = int(sys.argv[2]) if len(sys.argv) > 2 else {port}
held = socket.socket()
if sys.platform == "win32":
    held.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
held.bind(("127.0.0.1", port))
held.listen()
print(f"Starting development server at http://127.0.0.1:{{port}}/", flush=True)
time.sleep(60)
'''


def test_a_server_that_reads_no_PORT_is_told_a_free_one_when_its_own_is_taken(tmp_path, real_servers, monkeypatch):
    from openprogram.host._platform.command_shell import resolve_shell

    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: resolve_shell().is_powershell)
    monkeypatch.setattr(web_preview, "_python", lambda *_folders: sys.executable)
    with socket.create_server(("127.0.0.1", 0)) as taken:
        port = taken.getsockname()[1]
        (tmp_path / "manage.py").write_text(TAKES_ONE_PORT.format(port=port), encoding="utf-8")
        [found] = web_preview.detect(tmp_path)
        assert found.name == "django"
        started = web_preview.start(replace(found, port=port), report_exit=False)
        ready = web_preview.wait(started["id"], 30)
    assert ready["status"] == "ready", web_preview.output(started["id"])
    assert web_preview._port(ready["url"]) != port
    assert web_preview.start(replace(found, port=port))["id"] == started["id"], "the same server on its other port"


def test_what_is_missing_is_installed_first_in_the_same_process(tmp_path, real_servers, monkeypatch):
    from openprogram.host._platform.command_shell import resolve_shell

    monkeypatch.setattr(web_preview, "_shell_is_powershell", lambda: resolve_shell().is_powershell)
    _static_site(tmp_path)
    [site] = web_preview.detect(tmp_path / "site")
    quoted = "print('installed')"
    found = replace(site, install=web_preview._line([sys.executable, "-c", quoted]))
    started = web_preview.start(found, report_exit=False, install=True)
    assert started["installs"] is True
    ready = web_preview.wait(started["id"], 30)
    assert ready["status"] == "ready" and "installed" in web_preview.output(started["id"])
    assert web_preview.start(site)["id"] == started["id"], "the same server, however it was started"
    from openprogram.host.processes import ProcessStore
    from openprogram.host.processes.store import public_record
    record = public_record(ProcessStore().get(started["id"]))
    assert record["page"] == ready["url"] and record["background"], "listed with what the conversation runs"
    web_preview.stop(real_servers)
    failing = replace(site, install=web_preview._line([sys.executable, "-c", "raise SystemExit(7)"]))
    ended = web_preview.wait(web_preview.start(failing, report_exit=False, install=True)["id"], 30)
    assert (ended["status"], ended["exit_code"]) == ("failed", 7), "without its packages the server is not started"
