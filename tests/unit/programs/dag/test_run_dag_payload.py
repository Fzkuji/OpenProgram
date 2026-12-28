"""Unit tests for the read-only ``run`` tab DAG projection and WS action."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from openprogram.interfaces.server.websocket_actions import dag_nodes
from openprogram.runtime.execution.projections.dag import (
    build_run_dag_payload,
    build_session_dag,
)
from openprogram.state.store import SessionNodeWriter, SessionStore
from openprogram.state.store.session.nodes import Call, ROLE_CODE, ROLE_LLM, ROLE_USER


class _FakeWs:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, payload: str) -> None:
        self.sent.append(json.loads(payload))


def _seed_session(tmp_path: Path, session_id: str = "s-run"):
    store = SessionStore(tmp_path / "sessions")
    store.create_session(session_id, agent_id="main")
    writer = SessionNodeWriter(store, session_id)
    writer.append(Call(id="u1", role=ROLE_USER, name="user", output="run analysis", predecessor="ROOT"))
    writer.append(Call(
        id="c1",
        role=ROLE_CODE,
        name="analyze_repo",
        input={"path": "/repo", "runtime": "ignored-runtime"},
        output={"summary": "ok " * 120},
        caller="u1",
        predecessor="u1",
        metadata={"status": "completed", "duration_seconds": 1.25},
    ))
    writer.append(Call(
        id="l1",
        role=ROLE_LLM,
        name="model",
        input=[{"role": "user", "content": "summarize"}],
        output="Detailed summary " * 40,
        caller="c1",
        metadata={"status": "completed", "duration_seconds": 0.75, "prompt_text": "summarize prompt"},
    ))
    writer.append(Call(
        id="c2",
        role=ROLE_CODE,
        name="fetch_file",
        input={"file": "README.md"},
        output="boom error detail",
        caller="l1",
        metadata={"status": "error", "duration_seconds": 0.2, "error": "boom error detail"},
    ))
    writer.append(Call(
        id="c_hidden",
        role=ROLE_CODE,
        name="hidden_helper",
        input={"secret": "x"},
        output="should not appear",
        caller="c1",
        metadata={"status": "completed", "expose": "hidden"},
    ))
    return store


def test_build_run_dag_payload_session_and_single_run(tmp_path: Path):
    store = _seed_session(tmp_path)
    with patch("openprogram.runtime.context.session_database.default_db", return_value=store), \
         patch("openprogram.state.store.current.current_store", return_value=store):
        session_payload = build_run_dag_payload("s-run")
        assert session_payload["ok"] is True
        assert session_payload["mode"] == "session"
        assert session_payload["runs"] and session_payload["runs"][0]["id"] == "c1"
        assert session_payload["runs"][0]["name"] == "analyze_repo"
        assert session_payload["summary"]["total"] >= 3
        assert session_payload["summary"]["error"] == 1

        # Default build_session_dag still truncates for backward compatibility.
        legacy = build_session_dag("s-run")
        assert legacy is not None
        user_node = next(n for n in legacy["children"] if n["path"] == "u1")
        code_node = next(n for n in user_node["children"] if n["path"] == "c1")
        assert len(code_node["output"]) <= 200

        # Single-run projection carries full node I/O and filters hidden nodes.
        run_payload = build_run_dag_payload("s-run", root_node_id="c1")
        assert run_payload["mode"] == "run"
        assert run_payload["root_node_id"] == "c1"
        tree = run_payload["tree"]
        assert tree is not None and tree["path"] == "c1"
        assert "runtime" not in tree["params"]
        assert "ok " * 100 in tree["output"]
        child_ids = [c["path"] for c in tree.get("children", [])]
        assert "l1" in child_ids
        assert "c_hidden" not in child_ids

        # Graph metadata comes from build_session_graph without leaking text payloads.
        assert isinstance(run_payload["graph"], list)
        if run_payload["graph"]:
            assert "input" not in run_payload["graph"][0]
            assert "preview" not in run_payload["graph"][0]


def test_build_run_dag_payload_truncates_large_io(tmp_path: Path):
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s-big", agent_id="main")
    writer = SessionNodeWriter(store, "s-big")
    writer.append(Call(
        id="big1",
        role=ROLE_CODE,
        name="big_task",
        input={"blob": "a" * 500},
        output="b" * 500,
        predecessor="ROOT",
        metadata={"status": "completed"},
    ))
    with patch("openprogram.runtime.context.session_database.default_db", return_value=store), \
         patch("openprogram.state.store.current.current_store", return_value=store):
        payload = build_run_dag_payload("s-big", root_node_id="big1", max_text_chars=120)
        assert payload["truncated"] is True
        assert "[truncated" in payload["tree"]["output"]
        assert "[truncated" in payload["tree"]["params"]["blob"]


def test_ws_get_run_dag_action_validation_and_reply(tmp_path: Path):
    ws = _FakeWs()
    asyncio.run(dag_nodes.handle_get_run_dag(ws, {"action": "get_run_dag", "request_id": "req-1"}))
    assert len(ws.sent) == 1
    assert ws.sent[0]["type"] == "run_dag"
    assert ws.sent[0]["data"]["ok"] is False
    assert ws.sent[0]["data"]["request_id"] == "req-1"
    assert ws.sent[0]["data"]["action"] == "get_run_dag"

    store = _seed_session(tmp_path, session_id="s-ws")
    ws2 = _FakeWs()
    with patch("openprogram.runtime.context.session_database.default_db", return_value=store), \
         patch("openprogram.state.store.current.current_store", return_value=store):
        asyncio.run(dag_nodes.handle_get_run_dag(
            ws2,
            {"action": "get_run_dag", "session_id": "s-ws", "root_node_id": "c1", "request_id": "req-2"},
        ))
    assert len(ws2.sent) == 1
    frame = ws2.sent[0]
    assert frame["type"] == "run_dag"
    assert frame["data"]["ok"] is True
    assert frame["data"]["request_id"] == "req-2"
    assert frame["data"]["action"] == "get_run_dag"
    assert frame["data"]["tree"]["path"] == "c1"


def test_get_run_dag_registered_in_rbac_and_dispatch():
    from openprogram.interfaces.server import rbac, server as _server  # noqa: F401
    from openprogram.interfaces.server.server_runtime import websocket_dispatch

    assert "get_run_dag" in rbac.WS_READ_ACTIONS
    assert "get_run_dag" in rbac.ALL_MAPPED_WS_ACTIONS
    allowed, reason = rbac.authorize_ws_action(
        {"state": {"authority": {"scopes": ["chat:read"]}}},
        "get_run_dag",
    )
    assert (allowed, reason) == (True, None)
    denied, denied_reason = rbac.authorize_ws_action(
        {"state": {"authority": {"scopes": ["chat:write"]}}},
        "get_run_dag",
    )
    assert denied is False and "missing scope chat:read" in (denied_reason or "")
    assert "get_run_dag" in websocket_dispatch.CONCURRENT_ACTIONS
    assert "get_run_dag" in websocket_dispatch._PER_SESSION_LANES
