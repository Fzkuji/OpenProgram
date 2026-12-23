"""Single-session deletion over the Worker action, using an isolated real store."""
import asyncio
import json

import pytest

from openprogram.interfaces.server import rbac, server
from openprogram.interfaces.server.server_runtime.websocket_dispatch import _run_command
from openprogram.interfaces.server.websocket_actions.session import lifecycle
from openprogram.interfaces.server.ws_errors import OperationError
from openprogram.runtime.agent_registry import session_aliases
from openprogram.runtime.context import session_database
from openprogram.state.store.session.session_store import SessionStore


class Socket:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))


COMMAND = {"action": "delete_session", "session_id": "alpha", "request_id": "request-a"}
BROADCAST = {"type": "session_deleted", "session_id": "alpha"}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    store.create_session("alpha", "main", title="Alpha")
    store.create_session("beta", "main", title="Beta")
    broadcasts, stopped = [], []
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    monkeypatch.setattr(server, "_sessions", {})
    monkeypatch.setattr(server, "_broadcast", lambda text: broadcasts.append(json.loads(text)))
    monkeypatch.setattr(server, "_stop_session_work", lambda sid, **kw: stopped.append(sid))
    monkeypatch.setattr(lifecycle, "_close_browser_tabs", lambda sid: None)
    monkeypatch.setattr(lifecycle, "_remove_conversation_instances", lambda sid: None)
    monkeypatch.setattr(session_aliases, "detach_session", lambda sid: None)
    return store, broadcasts, stopped


def _receipt(status):
    return {"type": "session_delete_result", "data": {**COMMAND, "status": status}}


def test_committed_delete_confirms_only_to_the_sender(isolated):
    store, broadcasts, stopped = isolated
    ws = Socket()
    asyncio.run(lifecycle.handle_delete_session(ws, COMMAND))
    assert {r["id"] for r in store.list_sessions()} == {"beta"}
    assert stopped == ["alpha"]
    assert broadcasts == [BROADCAST]
    assert ws.sent == [_receipt("deleted")]


def test_store_failure_reports_the_request_without_sending_a_list(isolated, monkeypatch):
    store, broadcasts, stopped = isolated

    def refuse(_sid):
        raise OSError("private storage error")

    async def unexpected_list(*_):
        pytest.fail("a replacement list is not a receipt")

    monkeypatch.setattr(store, "delete_session", refuse)
    monkeypatch.setattr(lifecycle, "handle_list_sessions", unexpected_list)
    ws = Socket()
    asyncio.run(lifecycle.handle_delete_session(ws, COMMAND))
    assert stopped == ["alpha"]
    assert {r["id"] for r in store.list_sessions()} == {"alpha", "beta"}
    assert not broadcasts
    assert ws.sent == [_receipt("failed")]


@pytest.mark.parametrize("target", ["_close_browser_tabs", "_remove_conversation_instances", "_broadcast"])
def test_a_later_cleanup_failure_cannot_reverse_a_committed_delete(isolated, monkeypatch, target):
    store, broadcasts, _ = isolated

    def refuse(_):
        raise OSError("cleanup unavailable")

    async def unexpected_list(*_):
        pytest.fail("delete already committed")

    monkeypatch.setattr(server if target == "_broadcast" else lifecycle, target, refuse)
    monkeypatch.setattr(lifecycle, "handle_list_sessions", unexpected_list)
    ws = Socket()
    asyncio.run(lifecycle.handle_delete_session(ws, COMMAND))
    assert {r["id"] for r in store.list_sessions()} == {"beta"}
    assert ws.sent == [_receipt("deleted")]
    assert broadcasts == ([] if target == "_broadcast" else [BROADCAST])


def test_disconnected_requester_does_not_change_a_committed_result(isolated):
    class LostSocket(Socket):
        async def send_text(self, text):
            self.sent.append(json.loads(text))
            raise OSError("closed")

    store, broadcasts, stopped = isolated
    ws = LostSocket()
    asyncio.run(lifecycle.handle_delete_session(ws, COMMAND))
    assert ws.sent == [_receipt("deleted")]
    assert stopped == ["alpha"]
    assert broadcasts == [BROADCAST]
    assert {r["id"] for r in store.list_sessions()} == {"beta"}


@pytest.mark.parametrize("cmd, fields", [
    (COMMAND, COMMAND),
    ({"action": "list_projects", "request_id": "read-b"}, {"action": "list_projects", "request_id": "read-b"}),
    ({"action": "delete_session", "session_id": "alpha"}, {"action": "delete_session"}),
    ({**COMMAND, "request_id": "bad\nvalue"}, {"action": "delete_session"}),
])
def test_forbidden_identifies_only_a_valid_correlated_request(isolated, monkeypatch, cmd, fields):
    store, broadcasts, stopped = isolated
    assert "delete_session" in rbac.WS_ADMIN_ACTIONS
    monkeypatch.setattr(rbac, "authorize_ws_action", lambda *a, **kw: (False, "owner required"))
    ws = Socket()
    asyncio.run(_run_command(ws, cmd))
    assert ws.sent == [{"type": "error", "error": "forbidden", "detail": "owner required", **fields}]
    assert {r["id"] for r in store.list_sessions()} == {"alpha", "beta"}
    assert not broadcasts and not stopped


def test_viewer_receives_a_correlated_denial_before_the_delete_handler(isolated, monkeypatch):
    store, broadcasts, stopped = isolated
    ws = Socket()
    ws.scope = {"state": {"authority": {
        "speaker_kind": "api_key", "principal_id": "viewer",
        "scopes": ["chat:read"], "workspace_id": "ws-alpha",
    }}}
    monkeypatch.setattr(server, "_handle_ws_command", lambda *_: pytest.fail("viewer reached handler"))
    asyncio.run(_run_command(ws, COMMAND))
    [denied] = ws.sent
    assert denied == {"type": "error", "error": "forbidden", "detail": denied["detail"], **COMMAND}
    assert {r["id"] for r in store.list_sessions()} == {"alpha", "beta"}
    assert not broadcasts and not stopped


def test_an_invalid_request_id_cannot_downgrade_to_an_uncorrelated_delete(isolated):
    store, broadcasts, stopped = isolated
    with pytest.raises(OperationError) as exc:
        asyncio.run(lifecycle.handle_delete_session(Socket(), {**COMMAND, "request_id": "bad\nvalue"}))
    assert exc.value.code == "invalid_request"
    assert {r["id"] for r in store.list_sessions()} == {"alpha", "beta"}
    assert not broadcasts and not stopped
