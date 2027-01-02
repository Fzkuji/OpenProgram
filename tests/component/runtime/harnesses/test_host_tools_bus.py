"""Unit tests for dynamic collaboration bus tools on ``openprogram_conversation`` MCP
and ephemeral subprocess bus token injection/revocation for Antigravity ``agy`` and Cursor CLI."""
from __future__ import annotations

import contextvars
import json
import subprocess
import sys
import threading
import types
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.runtime.harnesses import host_tools
from openprogram.runtime.harnesses.antigravity import agy
from openprogram.runtime.harnesses.cursor import client as cursor_client


@pytest.fixture(autouse=True)
def _no_knowledge(monkeypatch: pytest.MonkeyPatch) -> None:
    from openprogram.runtime.conversation.session_settings import knowledge

    monkeypatch.setattr(knowledge, "used_by", lambda _req: [])
    monkeypatch.setattr(knowledge, "section", lambda _cols: "")


def _make_fake_tool(
    name: str,
    *,
    properties: dict[str, Any] | None = None,
    required: list[str] | None = None,
    handler=None,
):
    props = properties or {"arg": {"type": "string"}}

    async def _execute(call_id: str, arguments: dict[str, Any], cancel: Any, on_update: Any):
        text = handler(arguments) if handler is not None else json.dumps({"tool": name, "args": arguments})
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)],
            is_error=False,
        )

    return SimpleNamespace(
        name=name,
        description=f"Tool {name}",
        parameters={
            "type": "object",
            "properties": props,
            **({"required": required} if required else {}),
        },
        execute=_execute,
    )


@pytest.fixture
def registered_tools(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    all_names = (
        *host_tools.BASE_TOOLS,
        *host_tools.BUS_TOOLS,
        *host_tools.ROOM_TOOLS,
    )
    registry = {name: _make_fake_tool(name) for name in all_names}
    monkeypatch.setattr(host_tools, "_tool", lambda name: registry.get(name))
    return registry


def _req(
    session_id: str = "sess_1",
    *,
    agent_id: str = "main",
    assistant_msg_id: str = "msg_reply_1",
    branch_id: str = "branch_main",
    job_id: str | None = None,
    tools_override: Any = None,
    permission_mode: str = "auto",
    permission_rules: Any = None,
    source: str = "web",
    authority_tier: str = "owner",
) -> SimpleNamespace:
    return SimpleNamespace(
        session_id=session_id,
        agent_id=agent_id,
        assistant_msg_id=assistant_msg_id,
        branch_id=branch_id,
        job_id=job_id,
        tools_override=tools_override,
        permission_mode=permission_mode,
        permission_rules=permission_rules,
        source=source,
        authority_tier=authority_tier,
        speaker_kind="owner",
        interaction="interactive",
    )


def _install_fake_bus_module(
    monkeypatch: pytest.MonkeyPatch,
    *,
    in_room: bool | set[str] = False,
) -> SimpleNamespace:
    import openprogram.runtime.conversation.peer_agents as peer_agents_pkg

    minted: list[dict[str, Any]] = []
    revoked: list[str] = []
    mod = types.ModuleType("openprogram.runtime.conversation.peer_agents.bus")

    def mint_bus_token(
        session_id: str,
        branch_id: str = "",
        turn_id: str = "",
        job_id: str = "",
        ttl_s: int = 7200,
    ) -> str:
        tok = f"bus_tok_{len(minted) + 1}_{session_id}"
        minted.append({
            "token": tok,
            "session_id": session_id,
            "branch_id": branch_id,
            "turn_id": turn_id,
            "job_id": job_id,
            "ttl_s": ttl_s,
        })
        return tok

    def revoke_bus_token(token: str) -> None:
        revoked.append(token)

    def session_in_any_room(session_id: str) -> bool:
        if isinstance(in_room, set):
            return session_id in in_room
        return bool(in_room)

    mod.mint_bus_token = mint_bus_token  # type: ignore[attr-defined]
    mod.revoke_bus_token = revoke_bus_token  # type: ignore[attr-defined]
    mod.session_in_any_room = session_in_any_room  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "openprogram.runtime.conversation.peer_agents.bus", mod)
    monkeypatch.setattr(peer_agents_pkg, "bus", mod, raising=False)
    return SimpleNamespace(module=mod, minted=minted, revoked=revoked)


def test_default_exposes_bus_tools_without_room_tools_bloat(
    registered_tools: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_bus_module(monkeypatch, in_room=False)
    with host_tools.turn(_req(), "codex", cancel_event=threading.Event(), execution_context={}) as access:
        assert access is not None
        listed_names = [row["name"] for row in host_tools.listed(access.token)]
    assert listed_names == ["project_preview", *host_tools.BUS_TOOLS]
    for room_tool in host_tools.ROOM_TOOLS:
        assert room_tool not in listed_names


def test_bus_expose_to_harnesses_false_disables_bus_and_ambient_room_tools(
    registered_tools: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.state import settings
    from openprogram.state.user import config as user_config

    _install_fake_bus_module(monkeypatch, in_room=True)

    # Case 1: setting_value returns False directly (after WP-1A registers setting).
    monkeypatch.setattr(
        settings,
        "setting_value",
        lambda key: False if key == "bus.expose_to_harnesses" else True,
    )
    with host_tools.turn(
        _req(agent_id="planner"), "codex", cancel_event=threading.Event(), execution_context={},
    ) as access:
        assert access is not None
        listed_names = [row["name"] for row in host_tools.listed(access.token)]
    assert listed_names == ["project_preview"]

    # Case 2: KeyError fallback reads user_config when setting is not yet registered.
    def _raise_key_error(key: str) -> Any:
        raise KeyError(key)

    monkeypatch.setattr(settings, "setting_value", _raise_key_error)
    monkeypatch.setattr(
        user_config,
        "read_config",
        lambda: {"bus": {"expose_to_harnesses": False}},
    )
    with host_tools.turn(_req(), "claude_code", cancel_event=threading.Event(), execution_context={}) as access:
        assert access is not None
        assert [row["name"] for row in host_tools.listed(access.token)] == ["project_preview"]


def test_tools_override_filters_bus_and_explicitly_opts_in_room_tools(
    registered_tools: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_bus_module(monkeypatch, in_room=False)

    # Narrow non-collaboration list excludes BUS_TOOLS.
    with host_tools.turn(
        _req(tools_override=["read", "project_preview"]),
        "codex",
        cancel_event=threading.Event(),
        execution_context={},
    ) as access:
        assert access is not None
        assert [row["name"] for row in host_tools.listed(access.token)] == ["project_preview"]

    # Empty list disables all host tools for the turn.
    with host_tools.turn(
        _req(tools_override=[]),
        "codex",
        cancel_event=threading.Event(),
        execution_context={},
    ) as access:
        assert access is None

    # Dict disabled filter suppresses selected BUS_TOOLS while keeping the rest.
    with host_tools.turn(
        _req(tools_override={"mode": "automatic", "disabled": ["close_agent", "manage_session"]}),
        "codex",
        cancel_event=threading.Event(),
        execution_context={},
    ) as access:
        assert access is not None
        names = [row["name"] for row in host_tools.listed(access.token)]
        assert "send_message" in names and "agent" in names
        assert "close_agent" not in names and "manage_session" not in names

    # Explicit ROOM_TOOLS entry in tools_override opts in only that room tool on a non-room chat.
    with host_tools.turn(
        _req(tools_override=["project_preview", "send_message", "board_read"]),
        "codex",
        cancel_event=threading.Event(),
        execution_context={},
    ) as access:
        assert access is not None
        assert [row["name"] for row in host_tools.listed(access.token)] == [
            "project_preview",
            "send_message",
            "board_read",
        ]


def test_room_tools_exposed_conditionally_for_room_members_and_orchestrator_agents(
    registered_tools: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake_bus_module(monkeypatch, in_room={"sess_room"})

    # Session in active Room gets ROOM_TOOLS automatically.
    with host_tools.turn(
        _req(session_id="sess_room", agent_id="main"),
        "codex",
        cancel_event=threading.Event(),
        execution_context={},
    ) as access:
        assert access is not None
        names = [row["name"] for row in host_tools.listed(access.token)]
        for tool_name in (*host_tools.BUS_TOOLS, *host_tools.ROOM_TOOLS):
            assert tool_name in names

    # Planner and session-manager agents get ROOM_TOOLS even before joining a Room.
    for orchestrator_agent in ("planner", "session-manager"):
        with host_tools.turn(
            _req(session_id="sess_outside", agent_id=orchestrator_agent),
            "claude_code",
            cancel_event=threading.Event(),
            execution_context={},
        ) as access:
            assert access is not None
            names = [row["name"] for row in host_tools.listed(access.token)]
            for tool_name in host_tools.ROOM_TOOLS:
                assert tool_name in names

    # Unregistered ROOM_TOOLS are omitted cleanly when WP-2A has not registered them yet.
    for room_tool in host_tools.ROOM_TOOLS:
        registered_tools.pop(room_tool, None)
    with host_tools.turn(
        _req(session_id="sess_room", agent_id="planner"),
        "codex",
        cancel_event=threading.Event(),
        execution_context={},
    ) as access:
        assert access is not None
        names = [row["name"] for row in host_tools.listed(access.token)]
        assert all(rt not in names for rt in host_tools.ROOM_TOOLS)
        assert all(bt in names for bt in host_tools.BUS_TOOLS)


def test_readonly_hint_annotations_and_is_own_recognition(
    registered_tools: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.runtime.conversation.session_settings import knowledge

    monkeypatch.setattr(knowledge, "used_by", lambda _req: ["docs"])
    monkeypatch.setattr(knowledge, "section", lambda _cols: "Knowledge collection: docs")
    _install_fake_bus_module(monkeypatch, in_room=True)

    with host_tools.turn(_req(), "codex", cancel_event=threading.Event(), execution_context={}) as access:
        assert access is not None
        by_name = {row["name"]: row["annotations"] for row in host_tools.listed(access.token)}

    expected_read_only = {"search_knowledge", "list_agents", "read_conversation", "board_read"}
    for name, annotations in by_name.items():
        assert annotations["readOnlyHint"] is (name in expected_read_only), f"unexpected readOnlyHint for {name}"
        assert annotations["destructiveHint"] is False
        assert annotations["openWorldHint"] is False

    # Claude Code exact MCP tool names and ACP argument-matched names are recognized by is_own.
    for tool_name in (*host_tools.BASE_TOOLS, *host_tools.BUS_TOOLS, *host_tools.ROOM_TOOLS):
        assert host_tools.is_own(f"mcp__{host_tools.SERVER}__{tool_name}")
    assert host_tools.is_own("send_message", {"arg": "hello"})
    assert host_tools.is_own("board_post", {"arg": "update"})
    assert not host_tools.is_own("bash", {"command": "rm -rf /"})


def test_run_binds_session_turn_and_job_contextvars_and_skips_spurious_approval_cards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.execution.run_control.binding import get_current_session_id
    from openprogram.runtime.jobs.runner.shared import _current_job_id
    from openprogram.runtime.permissions.approvals import live as live_approvals
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.state.store import _current_turn_id

    captured: list[dict[str, Any]] = []

    def _inspect_context(args: dict[str, Any]) -> str:
        req = get_turn_request()
        captured.append({
            "session_id": get_current_session_id(),
            "turn_id": _current_turn_id.get(),
            "job_id": _current_job_id.get(),
            "req_session_id": getattr(req, "session_id", None),
            "args": dict(args),
        })
        return "sent-ok"

    tools = {
        "send_message": _make_fake_tool(
            "send_message",
            properties={"to": {"type": "string"}, "message": {"type": "string"}},
            required=["to"],
            handler=_inspect_context,
        ),
        "agent": _make_fake_tool(
            "agent",
            properties={"prompt": {"type": "string"}},
            required=["prompt"],
            handler=_inspect_context,
        ),
        "board_post": _make_fake_tool(
            "board_post",
            properties={"text": {"type": "string"}},
            handler=_inspect_context,
        ),
        "board_read": _make_fake_tool(
            "board_read",
            properties={"since": {"type": "integer"}},
            handler=_inspect_context,
        ),
    }
    monkeypatch.setattr(host_tools, "_tool", lambda name: tools.get(name))
    _install_fake_bus_module(monkeypatch, in_room=True)

    asked_cards: list[Any] = []
    monkeypatch.setattr(
        live_approvals,
        "ask_live_approval",
        lambda *_a, **_kw: asked_cards.append((_a, _kw)),
    )

    # Non-interactive peer-delivered turn in "ask" mode still executes owner bus/room calls cleanly
    # and binds exact ContextVars even when host_tools.call runs inside a clean contextvars.Context().
    peer_req = SimpleNamespace(
        session_id="sess_peer_b",
        agent_id="main",
        assistant_msg_id="turn_reply_42",
        branch_id="branch_b",
        job_id="job_relay_99",
        tools_override=None,
        permission_mode="ask",
        permission_rules=None,
        source="agent_spawn",
        authority_tier="owner",
        speaker_kind="runtime",
        interaction="non-interactive",
    )

    with host_tools.turn(
        peer_req,
        "claude_code",
        cancel_event=threading.Event(),
        execution_context={},
    ) as access:
        assert access is not None
        token = access.token
        clean_ctx = contextvars.Context()
        res_send = clean_ctx.run(
            host_tools.call, token, "send_message", {"to": "sess_a", "message": "pong"},
        )
        res_agent = contextvars.Context().run(
            host_tools.call, token, "agent", {"prompt": "check tests"},
        )
        res_post = contextvars.Context().run(
            host_tools.call, token, "board_post", {"text": "@reviewer ready"},
        )

    assert res_send["isError"] is False and res_send["content"][0]["text"] == "sent-ok"
    assert res_agent["isError"] is False
    assert res_post["isError"] is False
    assert asked_cards == []
    assert len(captured) == 3
    for row in captured:
        assert row["session_id"] == "sess_peer_b"
        assert row["turn_id"] == "turn_reply_42"
        assert row["job_id"] == "job_relay_99"
        assert row["req_session_id"] == "sess_peer_b"

    # Plan mode still allows read-only board_read while refusing mutating board_post.
    plan_req = _req(session_id="sess_plan", permission_mode="plan")
    with host_tools.turn(plan_req, "codex", cancel_event=threading.Event(), execution_context={}) as access:
        assert access is not None
        ok_read = host_tools.call(access.token, "board_read", {"since": 0})
        denied_post = host_tools.call(access.token, "board_post", {"text": "mutate"})
    assert ok_read["isError"] is False
    assert denied_post["isError"] is True

    # Explicit owner deny rule on send_message is still enforced.
    deny_req = _req(
        session_id="sess_denied",
        permission_mode="bypass",
        permission_rules=PermissionRules(deny=["send_message"]),
    )
    with host_tools.turn(deny_req, "codex", cancel_event=threading.Event(), execution_context={}) as access:
        assert access is not None
        denied_send = host_tools.call(access.token, "send_message", {"to": "sess_a", "message": "blocked"})
    assert denied_send["isError"] is True


def test_agy_run_injects_bus_env_and_revokes_token_on_exit_stop_and_popen_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.models.gateway import address as gateway_address
    from openprogram.runtime.agent.turns.request import reset_turn_request, set_turn_request
    from openprogram.runtime.execution.run_control.binding import (
        reset_current_session_id,
        set_current_session_id,
    )
    from openprogram.runtime.jobs.runner.shared import _current_job_id
    from openprogram.state.store import _current_turn_id

    bus_spy = _install_fake_bus_module(monkeypatch)
    monkeypatch.setattr(gateway_address, "worker_base_url", lambda **_kw: "http://127.0.0.1:18100")

    script = tmp_path / "dump_env_agy.py"
    script.write_text(
        "import json, os\n"
        "print(json.dumps({\n"
        "    'conversation_id': 'c1',\n"
        "    'status': 'SUCCESS',\n"
        "    'response': json.dumps({\n"
        "        'sid': os.environ.get('OPENPROGRAM_SESSION_ID'),\n"
        "        'tok': os.environ.get('OPENPROGRAM_BUS_TOKEN'),\n"
        "        'url': os.environ.get('OPENPROGRAM_URL'),\n"
        "    }),\n"
        "}))\n"
    )

    sid_tok = set_current_session_id("sess_agy_1")
    tid_tok = _current_turn_id.set("turn_agy_1")
    jid_tok = _current_job_id.set("job_agy_1")
    req_tok = set_turn_request(SimpleNamespace(session_id="sess_agy_1", branch_id="branch_agy_1"))
    try:
        run = agy.Run([sys.executable, str(script)], binary=sys.executable, cwd=str(tmp_path))
        assert run.wait(timeout=5.0) == 0
        env_seen = json.loads((run.envelope() or {})["response"])
        assert env_seen == {
            "sid": "sess_agy_1",
            "tok": "bus_tok_1_sess_agy_1",
            "url": "http://127.0.0.1:18100",
        }
        assert bus_spy.minted[0] == {
            "token": "bus_tok_1_sess_agy_1",
            "session_id": "sess_agy_1",
            "branch_id": "branch_agy_1",
            "turn_id": "turn_agy_1",
            "job_id": "job_agy_1",
            "ttl_s": 7200,
        }
        # Subsequent stop() after wait() does not double-revoke.
        run.stop()
        assert bus_spy.revoked == ["bus_tok_1_sess_agy_1"]

        # Long-running process stopped early via stop() revokes immediately.
        sleeper = agy.Run([sys.executable, "-c", "import time; time.sleep(30)"], binary=sys.executable, cwd=str(tmp_path))
        sleeper.stop()
        assert bus_spy.revoked == ["bus_tok_1_sess_agy_1", "bus_tok_2_sess_agy_1"]

        # Subprocess launch failure (OSError in Popen) revokes the freshly minted token in finally.
        def _boom(*_a: Any, **_kw: Any) -> Any:
            raise OSError("spawn failed")

        monkeypatch.setattr(subprocess, "Popen", _boom)
        with pytest.raises(agy.AgyError):
            agy.Run([sys.executable, "-c", "pass"], binary=sys.executable, cwd=str(tmp_path))
        assert bus_spy.revoked == [
            "bus_tok_1_sess_agy_1",
            "bus_tok_2_sess_agy_1",
            "bus_tok_3_sess_agy_1",
        ]
    finally:
        reset_turn_request(req_tok)
        _current_job_id.reset(jid_tok)
        _current_turn_id.reset(tid_tok)
        reset_current_session_id(sid_tok)


def test_cursor_run_injects_bus_env_and_revokes_token_on_exit_exception_and_popen_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from openprogram.models.gateway import address as gateway_address
    from openprogram.runtime.agent.turns.request import reset_turn_request, set_turn_request
    from openprogram.runtime.execution.run_control.binding import (
        reset_current_session_id,
        set_current_session_id,
    )
    from openprogram.runtime.jobs.runner.shared import _current_job_id
    from openprogram.state.store import _current_turn_id

    bus_spy = _install_fake_bus_module(monkeypatch)
    monkeypatch.setattr(gateway_address, "worker_base_url", lambda **_kw: "http://127.0.0.1:18100")

    script = tmp_path / "dump_env_cursor.py"
    script.write_text(
        "import json, os\n"
        "print(json.dumps({\n"
        "    'type': 'result',\n"
        "    'sid': os.environ.get('OPENPROGRAM_SESSION_ID'),\n"
        "    'tok': os.environ.get('OPENPROGRAM_BUS_TOKEN'),\n"
        "    'url': os.environ.get('OPENPROGRAM_URL'),\n"
        "}), flush=True)\n"
    )

    sid_tok = set_current_session_id("sess_cur_1")
    tid_tok = _current_turn_id.set("turn_cur_1")
    jid_tok = _current_job_id.set("job_cur_1")
    req_tok = set_turn_request(SimpleNamespace(session_id="sess_cur_1", branch_id="branch_cur_1"))
    try:
        run = cursor_client.Run([sys.executable, str(script)], binary=sys.executable, cwd=str(tmp_path))
        event, ended = run.next_event(timeout=5.0)
        assert not ended and event == {
            "type": "result",
            "sid": "sess_cur_1",
            "tok": "bus_tok_1_sess_cur_1",
            "url": "http://127.0.0.1:18100",
        }
        assert run.wait(timeout=5.0) == 0
        run.stop()
        assert bus_spy.revoked == ["bus_tok_1_sess_cur_1"]

        # Exception inside context-manager block stops process and revokes token in finally.
        with pytest.raises(RuntimeError, match="mid-turn abort"):
            with cursor_client.Run(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                binary=sys.executable,
                cwd=str(tmp_path),
            ):
                raise RuntimeError("mid-turn abort")
        assert bus_spy.revoked == ["bus_tok_1_sess_cur_1", "bus_tok_2_sess_cur_1"]

        # Popen failure revokes minted token without leaking.
        def _boom(*_a: Any, **_kw: Any) -> Any:
            raise OSError("cursor spawn failed")

        monkeypatch.setattr(subprocess, "Popen", _boom)
        with pytest.raises(cursor_client.CursorError):
            cursor_client.Run([sys.executable, "-c", "pass"], binary=sys.executable, cwd=str(tmp_path))
        assert bus_spy.revoked == [
            "bus_tok_1_sess_cur_1",
            "bus_tok_2_sess_cur_1",
            "bus_tok_3_sess_cur_1",
        ]
    finally:
        reset_turn_request(req_tok)
        _current_job_id.reset(jid_tok)
        _current_turn_id.reset(tid_tok)
        reset_current_session_id(sid_tok)
