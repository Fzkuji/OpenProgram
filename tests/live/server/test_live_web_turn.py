"""Real local functional tests for the FastAPI WebSocket chat and session/context HTTP APIs."""
from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient

from openprogram.interfaces.server.server import create_app
from openprogram.runtime.agent_registry import manager

pytestmark = [pytest.mark.live, pytest.mark.slow]


def _drain_bootstrap(ws) -> None:
    for _ in range(30):
        env = json.loads(ws.receive_text())
        if env.get("type") == "provider_info":
            return
    raise AssertionError("bootstrap did not emit provider_info")


def test_live_web_server_ws_turn_and_context_apis(live_env, live_model) -> None:
    agent_id = f"live-web-{uuid.uuid4().hex[:6]}"
    manager.create(
        agent_id,
        provider=live_model.provider,
        model_id=live_model.id,
        system_prompt="You are a concise verification assistant. Reply accurately.",
    )
    session_id = f"web-{uuid.uuid4().hex[:8]}"
    live_env.store.create_session(session_id, agent_id)

    app = create_app()
    model_ref = f"{live_model.provider}/{live_model.id}"
    client_req_id = f"req-{uuid.uuid4().hex[:8]}"

    with TestClient(
        app,
        base_url="http://127.0.0.1:18100",
        client=("127.0.0.1", 50000),
        headers={"Authorization": f"Bearer {app.state.owner_auth.token}"},
    ) as client:
        with client.websocket_connect("/ws", headers={"host": "127.0.0.1:18100"}) as ws:
            _drain_bootstrap(ws)
            ws.send_text(json.dumps({
                "action": "chat",
                "session_id": session_id,
                "agent_id": agent_id,
                "text": "Compute 19 * 3 + 7 and reply with only the integer.",
                "turn_model": model_ref,
                "turn_permission_mode": "bypass",
                "client_request_id": client_req_id,
            }))

            acked = False
            exec_id = ""
            result_text = ""
            deltas: list[str] = []
            seen_types: list[str] = []

            for _ in range(400):
                env = json.loads(ws.receive_text())
                ftype = str(env.get("type") or "")
                seen_types.append(ftype)
                if ftype == "error":
                    raise AssertionError(f"unexpected WS error envelope: {env}")
                if ftype == "chat_ack":
                    data = env.get("data") or {}
                    if data.get("session_id") == session_id:
                        acked = True
                        exec_id = str(data.get("execution_id") or "")
                elif ftype == "chat_response":
                    data = env.get("data") or {}
                    if data.get("session_id") not in (None, session_id):
                        continue
                    rtype = str(data.get("type") or "")
                    if rtype == "error":
                        raise AssertionError(f"unexpected chat error: {data}")
                    if rtype == "stream_event":
                        ev = data.get("event") or {}
                        if ev.get("type") == "text":
                            deltas.append(str(ev.get("text") or ""))
                    elif rtype == "result":
                        result_text = str(data.get("content") or data.get("text") or "")
                        if acked:
                            break
                elif ftype == "running_task_clear" and acked:
                    data = env.get("data") or {}
                    if data.get("session_id") in (None, session_id) and (
                        not exec_id or data.get("execution_id") in (None, exec_id)
                    ):
                        break
            else:
                raise AssertionError(f"WS turn did not finish within frame budget; seen={seen_types[-20:]}")

        assert acked, "did not receive chat_ack for WS turn"

        dag_resp = client.get(f"/api/sessions/{session_id}/dag")
        assert dag_resp.status_code == 200, dag_resp.text

        branch = live_env.store.get_branch(session_id)
        assistant_msgs = [m for m in branch if m.get("role") == "assistant"]
        assert assistant_msgs, f"expected persisted assistant message on {session_id}: {branch}"
        persisted_text = str(assistant_msgs[-1].get("content") or "")
        combined = result_text or "".join(deltas) or persisted_text
        assert "64" in combined and "64" in persisted_text, (
            f"expected 64 in streamed={combined!r} and persisted={persisted_text!r}"
        )

        ctx_resp = client.get(f"/api/sessions/{session_id}/context")
        assert ctx_resp.status_code == 200, ctx_resp.text
        ctx_body = ctx_resp.json()
        assert int(ctx_body.get("total_used") or 0) > 0, ctx_body
        assert int(ctx_body.get("window") or 0) > 0, ctx_body

        tok_resp = client.get(f"/api/sessions/{session_id}/tokens")
        assert tok_resp.status_code == 200, tok_resp.text
        tok_body = tok_resp.json()
        assert int(tok_body.get("context_tokens") or tok_body.get("total_tokens") or ctx_body.get("total_used") or 0) > 0
        print(
            f"[live_web_turn] model={model_ref} total_used={ctx_body.get('total_used')} "
            f"window={ctx_body.get('window')} reply={persisted_text!r}"
        )
