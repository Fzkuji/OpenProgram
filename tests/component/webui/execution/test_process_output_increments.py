"""The page of a running program asks for the output it does not have yet."""
from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.host.processes.store import ProcessStore
from openprogram.interfaces.server.routes.execution import processes

MIB = 1024 * 1024


@pytest.fixture
def program(tmp_path, monkeypatch):
    store = ProcessStore(tmp_path / "processes.db")
    record = store.create(session_id="session", execution_id=None, tool_call_id=None,
                          command="make", cwd="/work", backend_id="local")
    store.update(record["id"], status="running")
    monkeypatch.setattr(processes, "ProcessStore", lambda: store)
    monkeypatch.setattr(processes, "_authorize", lambda *args, **kwargs: None)
    app = FastAPI()
    processes.register(app)
    with TestClient(app) as client:
        yield store, record["id"], lambda query="": client.get(
            f"/api/process/{record['id']}?session_id=session{query}")


def test_a_refresh_transfers_the_new_output_and_not_the_kept_output(program):
    store, process_id, get = program
    line = b"0123456789abcde\n"
    store.append_output(process_id, line * (2 * MIB // len(line)))
    whole = get("&from=0")
    assert len(whole.content) > 2 * MIB
    store.append_output(process_id, line * 64)
    refresh = get(f"&from={whole.json()['next']}")
    assert len(refresh.content) < 4096
    assert "".join(part["text"] for part in refresh.json()["segments"]) == line.decode() * 64
    assert len(get(f"&from={refresh.json()['next']}").content) < 2048


def test_a_progress_line_is_part_of_the_answer_once(program):
    store, process_id, get = program
    store.append_output(process_id, b"start\n 10%")
    first = get("&from=0").json()
    store.append_output(process_id, b"\r 20%")
    second = get(f"&from={first['next']}").json()
    assert first["segments"] == [{"at": 0, "end": 6, "text": "start\n"}]
    assert (first["open"], second["segments"], second["open"]) == (" 10%", [], " 20%")
    assert (second["from"], second["next"], second["end"]) == (6, 6, 10)


def test_a_request_without_a_place_is_answered_with_the_whole_output(program):
    store, process_id, get = program
    store.append_output(process_id, b"start\n 10%")
    answer = get().json()
    assert set(answer) == {"process", "output"} and answer["output"] == "start\n 10%"
