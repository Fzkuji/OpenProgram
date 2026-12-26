"""Deletion of one and of several sessions over the Worker actions, using an isolated real store."""
import asyncio
import json
import threading

import pytest

from openprogram.host._platform import changes
from openprogram.interfaces.server import rbac, server
from openprogram.interfaces.server.server_runtime import private_chats
from openprogram.interfaces.server.server_runtime.websocket_dispatch import _run_command
from openprogram.interfaces.server.websocket_actions.session import deletion, lifecycle
from openprogram.interfaces.server.ws_errors import OperationError
from openprogram.runtime.context import session_database
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.session.session_store.index import ROWS_TOPIC


class Socket:
    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))


COMMAND = {"action": "delete_session", "session_id": "alpha", "request_id": "request-a"}


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    store.create_session("alpha", "main", title="Alpha")
    store.create_session("beta", "main", title="Beta")
    broadcasts, stopped = [], []
    monkeypatch.setattr(session_database, "default_db", lambda: store)
    monkeypatch.setattr(server, "_sessions", {})

    def broadcast(text: str) -> None:
        # Of the sender of the list, which another test's server may have left running, nothing is asked here.
        if threading.current_thread().name != "session-list-sender":
            broadcasts.append(json.loads(text))

    monkeypatch.setattr(server, "_broadcast", broadcast)
    monkeypatch.setattr(server, "_stop_session_work", lambda sid, **kw: stopped.append(sid))
    return store, broadcasts, stopped


def _receipt(status):
    return {"type": "session_delete_result", "data": {**COMMAND, "status": status}}


def test_committed_delete_confirms_only_to_the_sender(isolated):
    store, broadcasts, stopped = isolated
    ws = Socket()
    asyncio.run(lifecycle.handle_delete_session(ws, COMMAND))
    assert {r["id"] for r in store.list_sessions()} == {"beta"}
    assert stopped == ["alpha"]
    assert not broadcasts       # the other clients hear from the list's sender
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


def test_several_are_deleted_one_after_another_and_an_error_stops_none(isolated, monkeypatch):
    """With a private chat go its traces and the conversation an agent started from it."""
    store, _broadcasts, stopped = isolated
    store.create_session("secret", "main", **private_chats.session_fields(True))
    store.create_session("child", "main", title="child", private=True, private_of="secret")
    delete, forgotten = store.delete_session, []

    def refuse_beta(sid):
        if sid == "beta":
            raise OSError("private storage error")
        delete(sid)

    monkeypatch.setattr(store, "delete_session", refuse_beta)
    monkeypatch.setattr(private_chats, "forget_traces", lambda sid, sessions: forgotten.append(sid))
    signalled: list[str] = []
    stop = changes.subscribe(ROWS_TOPIC, signalled.extend)
    errors = asyncio.run(deletion.delete_sessions(["beta", "secret", "alpha"]))
    stop()
    for thread in threading.enumerate():
        if thread.name == "private-chat-traces":
            thread.join(10)
    assert isinstance(errors.pop("beta"), OSError) and errors == {"secret": None, "alpha": None}
    assert not any(store.is_there(sid) for sid in ("secret", "child", "alpha")) and store.is_there("beta")
    assert stopped == ["beta", "secret", "child", "alpha"] and sorted(forgotten) == ["child", "secret"]
    assert "beta" in signalled, "a window that took the row out gets it back"


def test_disconnected_requester_does_not_change_a_committed_result(isolated):
    class LostSocket(Socket):
        async def send_text(self, text):
            self.sent.append(json.loads(text))
            raise OSError("closed")

    store, _broadcasts, stopped = isolated
    ws = LostSocket()
    asyncio.run(lifecycle.handle_delete_session(ws, COMMAND))
    assert ws.sent == [_receipt("deleted")]
    assert stopped == ["alpha"]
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
