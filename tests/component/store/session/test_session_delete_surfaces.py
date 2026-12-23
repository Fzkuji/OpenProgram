"""Deleting a session from the CLI and over REST, over a temp store.

While a Worker runs, its session index lives in memory: a delete done in
the CLI's own process came back into the list the next time the Worker
saved that index. The CLI hands the delete to the Worker instead.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from openprogram.state.store.session.session_store import SessionStore

NOW = time.time()


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SessionStore:
    """A temp store standing in for the process-wide ``default_db()``."""
    s = SessionStore(tmp_path / "sessions")
    s.create_session("alpha", "main", title="Alpha", updated_at=NOW - 60)
    s.create_session("beta", "main", title="Beta", updated_at=NOW)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: s)
    return s


@pytest.fixture()
def worker_running(monkeypatch: pytest.MonkeyPatch):
    """A Worker answers; returns the requests the CLI sent it."""
    from openprogram.interfaces.cli.commands.conversations import sessions

    calls: list[tuple] = []
    replies: list[tuple[int, dict]] = []
    verified = object()
    monkeypatch.setattr("openprogram.host.security.backend_endpoint.resolve_backend_endpoint", lambda: verified)

    def request(endpoint, method, path, body, *, timeout):
        assert endpoint is verified
        calls.append((method, path, body))
        return replies.pop(0) if replies else (200, {"deleted": True, "session_id": body["session_id"]})

    monkeypatch.setattr(sessions, "_worker_http", request)
    return calls, replies


# CLI


def test_cli_delete_goes_through_a_running_worker(store, worker_running, capsys) -> None:
    from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_delete
    calls, _ = worker_running

    assert _cmd_session_delete("beta", yes=True, as_json=True) == 0

    assert calls == [("POST", "/api/sessions/delete", {"session_id": "beta"})]
    assert json.loads(capsys.readouterr().out) == {"deleted": True, "session_id": "beta"}
    # This process deleted nothing: the Worker's store does it.
    assert {r["id"] for r in store.list_sessions()} == {"alpha", "beta"}


def test_cli_delete_reports_a_session_the_worker_does_not_know(store, worker_running, capsys) -> None:
    from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_delete
    _, replies = worker_running
    replies.append((404, {"error": "unknown session"}))

    assert _cmd_session_delete("nope", yes=True, as_json=True) != 0
    assert "not found" in capsys.readouterr().out


def test_cli_delete_reports_a_worker_refusal(store, worker_running, capsys) -> None:
    from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_delete
    _, replies = worker_running
    replies.append((500, {"error": "disk full"}))

    assert _cmd_session_delete("beta", yes=True, as_json=True) != 0
    assert "disk full" in capsys.readouterr().out


def test_cli_delete_without_a_worker_deletes_here(store, capsys) -> None:
    from openprogram.interfaces.cli.commands.conversations.sessions import _cmd_session_delete

    assert _cmd_session_delete("beta", yes=True) == 0

    assert "Deleted session beta" in capsys.readouterr().out
    assert [r["id"] for r in store.list_sessions()] == ["alpha"]


# REST


@pytest.fixture()
def client(store, monkeypatch: pytest.MonkeyPatch, as_owner):
    from fastapi import FastAPI

    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.routes import chat as chat_routes
    import openprogram.interfaces.server.websocket_actions.session.lifecycle as lifecycle

    broadcasts: list[dict] = []
    monkeypatch.setattr(_s, "_sessions", {}, raising=False)
    monkeypatch.setattr(_s, "_broadcast", lambda msg: broadcasts.append(json.loads(msg)), raising=False)
    monkeypatch.setattr(_s, "_stop_session_work", lambda sid, *, reason: [])
    monkeypatch.setattr(lifecycle, "_close_browser_tabs", lambda sid: None)
    monkeypatch.setattr(lifecycle, "_remove_conversation_instances", lambda *sids: None)

    app = FastAPI()
    chat_routes.register(app)
    c = as_owner(app)
    c.broadcasts = broadcasts
    return c


def test_delete_endpoint_removes_the_session_from_the_list(client, store) -> None:
    r = client.post("/api/sessions/delete", json={"session_id": "beta"})

    assert r.status_code == 200
    assert r.json() == {"deleted": True, "session_id": "beta"}
    assert [x["id"] for x in store.list_sessions(include_archived=True)] == ["alpha"]
    assert client.broadcasts == [{"type": "session_deleted", "session_id": "beta"}]


def test_delete_endpoint_rejects_a_missing_or_unknown_session(client, store) -> None:
    assert client.post("/api/sessions/delete", json={}).status_code == 400
    assert client.post("/api/sessions/delete", json={"session_id": "nope"}).status_code == 404
    assert {x["id"] for x in store.list_sessions()} == {"alpha", "beta"}

