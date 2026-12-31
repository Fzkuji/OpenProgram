"""A message cannot change settings its sender may not change.

``set_working_dirs``, ``set_permission`` and ``set_sandbox`` need
``system:reload``; a ``chat`` frame carries the same three settings and needs
``chat:write`` alone. What the frame may store, and what its one turn may run
with, follows the sender's right to the setting's own action
(``rbac.authorize_ws_action``).
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from tests.support.limited_callers import CallerTokens, limited_authority
from tests.support.owner_client import owner_client
from tests.unit.dag.test_rewind_modes import Session, store  # noqa: F401
from tests.unit.dag.test_shared_workspace_rewind import _checkout_server
from tests.support.claims import give_back

SID = "settings-chat"


class _WS:
    """A socket with the authority the owner middleware gives its caller."""

    def __init__(self, authority: dict | None) -> None:
        self.scope = {"state": {"authority": authority} if authority else {}}
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


@pytest.fixture
def chat(store, monkeypatch):  # noqa: F811
    """Sends one ``chat`` frame through the socket's own entry and answers what
    the turn would be admitted with; nothing runs."""
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.server_runtime import websocket_dispatch
    from openprogram.interfaces.server.websocket_actions.chat import turn
    from openprogram.operations.diagnostics import performance_log
    from openprogram.runtime.conversation.production_driver import AgentDriverError

    _checkout_server(monkeypatch, store)
    # A frame slower than 100 ms is logged, and the log starts a thread.
    monkeypatch.setattr(performance_log, "record", lambda _kind, **_fields: True)
    monkeypatch.setattr(server, "_get_or_create_session", lambda sid, **_kw: {"id": sid})

    def send(authority: dict | None, **frame) -> SimpleNamespace:
        admitted: dict = {}

        def capture(_s, _ws, req, _conv, _msg_id, run_cfg, effective_permission):
            admitted.update(
                dirs=run_cfg.additional_working_dirs, sandbox=run_cfg.sandbox_enabled,
                mode=turn._one_turn_fields(req).get("permission_mode", effective_permission),
                effort=run_cfg.thinking_effort,
            )
            raise AgentDriverError("stub", "stopped before the turn")

        monkeypatch.setattr(turn, "_admit_and_commit", capture)
        give_back(SID)
        ws = _WS(authority)
        asyncio.run(websocket_dispatch._run_command(
            ws, {"action": "chat", "text": "hi", "session_id": SID, **frame}))
        give_back(SID)
        return SimpleNamespace(admitted=admitted, sent=ws.sent)

    return send


def _conversation(store, tmp_path) -> str:  # noqa: F811
    """A conversation its owner set to Ask, with Sandbox on and one folder."""
    own = tmp_path / "own"
    own.mkdir()
    Session(store, SID).turn_edits()
    store.update_session(SID, permission_mode="ask", sandbox_enabled=True,
                         additional_working_dirs=[str(own)])
    return str(own)


def _wider() -> dict:
    return {"permission_mode": "bypass", "sandbox_enabled": False,
            "additional_working_dirs": ["/"]}


def _stored(store) -> tuple:  # noqa: F811
    row = store.get_session(SID)
    return row.get("permission_mode"), row.get("sandbox_enabled"), row.get("additional_working_dirs")


def test_a_message_of_a_limited_caller_leaves_the_owners_settings(store, chat, tmp_path):  # noqa: F811
    own = _conversation(store, tmp_path)
    result = chat(limited_authority("member"), thinking_effort="high", **_wider())

    # The message itself goes through, with what the sender may choose.
    assert result.admitted == {"dirs": [own], "sandbox": True, "mode": "ask", "effort": "high"}
    assert _stored(store) == ("ask", True, [own])


def test_a_first_message_of_a_limited_caller_starts_from_the_defaults(store, chat, monkeypatch):  # noqa: F811
    from openprogram.runtime.conversation.session_settings.session_config import project_defaults
    from openprogram.runtime.permissions.modes import resolve_mode

    monkeypatch.setattr(
        "openprogram.state.user.config.read_config",
        lambda: {"tools": {"default_permission_mode": "auto"}},
    )
    result = chat(limited_authority("member"), **_wider())

    default = resolve_mode(None, project_defaults(SID).get("permission_mode"))
    assert default != "bypass"
    assert (result.admitted["dirs"], result.admitted["sandbox"], result.admitted["mode"]) == ([], None, default)
    assert store.is_created(SID)
    mode, sandbox, dirs = _stored(store)
    assert (mode, sandbox, dirs or []) == (None, None, [])


def test_a_limited_caller_cannot_empty_the_list_of_folders(store, chat, tmp_path):  # noqa: F811
    own = _conversation(store, tmp_path)
    chat(limited_authority("member"), additional_working_dirs=[])
    assert _stored(store)[2] == [own]


@pytest.mark.parametrize("mode", ["bypass", "plan"])
def test_a_one_turn_mode_of_a_limited_caller_is_refused(store, chat, tmp_path, mode):  # noqa: F811
    """Sent only by a caller that chose it: running the turn in another mode
    than the one asked for (Bypass for Plan) would be worse than not at all."""
    own = _conversation(store, tmp_path)

    result = chat(limited_authority("member"), turn_permission_mode=mode, client_request_id="req-1")

    assert result.admitted == {}
    data = result.sent[0]["data"]
    assert (data["type"], data["code"], data["session_id"], data["client_request_id"], data["retry_query"]) == (
        "error", "permission_mode_forbidden", SID, "req-1", "hi")
    assert _stored(store) == ("ask", True, [own])


def _owner() -> dict:
    from openprogram.runtime.permissions.authority import local_owner_authority
    return local_owner_authority()


@pytest.mark.parametrize("caller", ["owner", "admin"])
def test_whoever_may_set_them_still_sets_them_with_a_message(store, chat, tmp_path, caller):  # noqa: F811
    _conversation(store, tmp_path)
    authority = {"owner": _owner, "admin": lambda: limited_authority("admin")}[caller]()

    result = chat(authority, **_wider())
    assert (result.admitted["dirs"], result.admitted["sandbox"], result.admitted["mode"]) == (["/"], False, "bypass")
    assert _stored(store) == ("bypass", False, ["/"])

    # For one turn only: nothing is stored.
    assert chat(authority, turn_permission_mode="plan").admitted["mode"] == "plan"
    assert _stored(store)[0] == "bypass"


def test_the_branch_settings_route_holds_the_sandbox_back_from_a_limited_caller(store, tmp_path, monkeypatch):  # noqa: F811
    """``POST …/branch_settings`` writes the same Sandbox setting."""
    from openprogram.interfaces.server.routes.execution import session_agent

    _checkout_server(monkeypatch, store)
    monkeypatch.setattr(session_agent, "emit_ws_frame", lambda _frame: None)
    _conversation(store, tmp_path)
    app = FastAPI()
    session_agent.register(app)
    url = f"/api/sessions/{SID}/branch_settings"
    tokens = CallerTokens(monkeypatch)
    member = owner_client(app, headers={"Authorization": f"Bearer {tokens.issue(role='member')}"})

    for body in ({"sandbox_enabled": False}, {"reset_fields": ["sandbox_enabled"]},
                 {"thinking_effort": "low", "sandbox_enabled": False}):
        assert member.post(url, json=body).status_code == 403, body
    row = store.get_session(SID)
    assert (row["sandbox_enabled"], row.get("thinking_effort")) == (True, None)

    assert member.post(url, json={"thinking_effort": "low"}).status_code == 200
    admin = owner_client(app, headers={"Authorization": f"Bearer {tokens.issue(role='admin')}"})
    assert admin.post(url, json={"sandbox_enabled": False}).status_code == 200
    assert store.get_session(SID)["sandbox_enabled"] is False
    assert owner_client(app).post(url, json={"sandbox_enabled": True}).status_code == 200
    assert store.get_session(SID)["sandbox_enabled"] is True
