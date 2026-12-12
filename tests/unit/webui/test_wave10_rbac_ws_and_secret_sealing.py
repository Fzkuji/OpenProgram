"""Wave 10A tests: SSE/WS RBAC, WS broadcast tenant isolation, shared limiters, and secret sealing."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from fastapi import FastAPI
from mcp.shared.auth import OAuthToken

from openprogram.extensions.mcp.token_storage import FileTokenStorage
from openprogram.host.security.backend_endpoint import _base64url_no_pad
from openprogram.interfaces.channels import accounts as channel_accounts
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rate_limit import (
    _extract_tenant,
    rate_limiter_from_env,
)
from openprogram.interfaces.server.rbac import (
    authorize_ws_action,
    get_api_key_store,
    reset_api_key_store,
)
from openprogram.interfaces.server.routes.execution import events_stream as sse_routes
from openprogram.interfaces.server.routes.identity import api_keys as api_keys_routes
import openprogram.interfaces.server.server  # noqa: F401
from openprogram.interfaces.server.server_runtime import broadcasts, websocket_dispatch
from openprogram.models.providers.streaming.budget import (
    SpendCircuitBreaker,
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
from openprogram.runtime.scheduler import worker as sched_worker
from openprogram.state.backend_adapter import reset_state_backend_adapter
from openprogram.state.secrets.envelope import is_envelope


async def _call_asgi(app, method: str, path: str, *, bearer: str | None = None, body: dict | None = None):
    raw = json.dumps(body).encode("utf-8") if body is not None else b""
    headers = [(b"host", b"127.0.0.1:18100")]
    if bearer:
        headers.append((b"authorization", f"Bearer {bearer}".encode("utf-8")))
    if body is not None:
        headers.append((b"content-type", b"application/json"))
    sent: list[dict] = []
    calls = 0

    async def _recv():
        nonlocal calls
        calls += 1
        return {"type": "http.request", "body": raw, "more_body": False} if calls == 1 else {"type": "http.disconnect"}

    async def _send(msg: dict):
        sent.append(msg)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "state": {},
            "client": ("127.0.0.1", 18100),
            "server": ("127.0.0.1", 18100),
        },
        _recv,
        _send,
    )
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    return sent[0]["status"], (json.loads(text) if text else {})


def test_sse_rbac_ws_dispatch_and_broadcast_tenant_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_api_key_store()
    raw_owner_token = b"w" * 32
    auth_state = OwnerAuthState.from_raw_token(
        raw_owner_token,
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=("http://127.0.0.1:18100",),
    )
    owner_bearer = _base64url_no_pad(raw_owner_token)

    app = FastAPI()
    api_keys_routes.register(app)
    sse_routes.register(app)
    wrapped = OwnerAuthMiddleware(app, auth_state)

    async def _run():
        _, v_res = await _call_asgi(
            wrapped, "POST", "/api/auth/keys", bearer=owner_bearer,
            body={"name": "v", "workspace_id": "ws-alpha", "role": "viewer"},
        )
        viewer_key = v_res["key"]

        _, p_res = await _call_asgi(
            wrapped, "POST", "/api/auth/keys", bearer=owner_bearer,
            body={"name": "p", "workspace_id": "ws-beta", "role": "paired"},
        )
        paired_key = p_res["key"]

        # Paired key lacks events:read -> 403 (not 401)
        st_denied, _ = await _call_asgi(wrapped, "GET", "/api/events/stream", bearer=paired_key)
        assert st_denied == 403

        # Viewer key has events:read -> passes OwnerAuthMiddleware & _authorize_sse_request
        viewer_auth = get_api_key_store().authenticate(viewer_key)
        assert viewer_auth is not None
        req_ok = SimpleNamespace(scope={"state": {"authority": viewer_auth}})
        pid, _, _, err_code = sse_routes._authorize_sse_request(req_ok)
        assert pid == viewer_auth["principal_id"] and err_code == 0

        # WS action authorization for viewer opk_ key
        viewer_scope = {
            "state": {
                "authority": {
                    "speaker_kind": "api_key",
                    "principal_id": "u-v",
                    "scopes": ["chat:read"],
                    "workspace_id": "ws-alpha",
                }
            }
        }
        assert authorize_ws_action(viewer_scope, "get_sessions") == (True, None)
        assert authorize_ws_action(viewer_scope, "chat")[0] is False
        assert authorize_ws_action(viewer_scope, "cancel")[0] is False

        sent_frames: list[str] = []

        class FakeWS:
            def __init__(self, scope):
                self.scope = scope

            async def send_text(self, text: str):
                sent_frames.append(text)

        called_handlers: list[str] = []

        async def _fake_handle(ws, cmd):
            called_handlers.append(str(cmd.get("action")))

        monkeypatch.setattr(websocket_dispatch.state, "_handle_ws_command", _fake_handle)
        await websocket_dispatch._run_command(FakeWS(viewer_scope), {"action": "chat"})
        assert called_handlers == []
        assert json.loads(sent_frames[0])["error"] == "forbidden"
        await websocket_dispatch._run_command(FakeWS(viewer_scope), {"action": "get_sessions"})
        assert called_handlers == ["get_sessions"]

        # Broadcast isolation filters out foreign workspace-scoped api_key sockets
        ws_alpha = SimpleNamespace(
            scope={"state": {"authority": {"speaker_kind": "api_key", "scopes": ["chat:read"], "workspace_id": "ws-alpha"}}},
        )
        ws_beta = SimpleNamespace(
            scope={"state": {"authority": {"speaker_kind": "api_key", "scopes": ["chat:read"], "workspace_id": "ws-beta"}}},
        )
        delivered_targets: list[object] = []
        monkeypatch.setattr(broadcasts.state, "_ws_connections", [ws_alpha, ws_beta])
        monkeypatch.setattr(
            "openprogram.interfaces.server.ws_delivery.send_to_connection",
            lambda ws, _frame, _loop: delivered_targets.append(ws),
        )
        broadcasts._broadcast(json.dumps({"type": "event", "workspace_id": "ws-alpha", "session_id": "s1"}))
        assert delivered_targets == [ws_alpha]
        _ = viewer_key

    try:
        asyncio.run(_run())
    finally:
        reset_api_key_store()


def test_shared_limiters_scheduler_spend_gate_and_universal_secret_sealing(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_SHARED_LIMITERS", "1")
    monkeypatch.setenv("OPENPROGRAM_ENCRYPT_SECRETS", "1")
    monkeypatch.delenv("OPENPROGRAM_MASTER_KEY", raising=False)
    reset_state_backend_adapter()
    reset_spend_circuit_breaker()

    try:
        rl = rate_limiter_from_env()
        sb = get_spend_circuit_breaker()
        assert rl._counter_adapter is not None
        assert sb._counter_adapter is not None
        assert _extract_tenant({"state": {"authority": {"speaker_kind": "api_key", "workspace_id": "ws-7", "principal_id": "p1"}}}) == "ws:ws-7"

        # Scheduler spend gate halts run cleanly when breaker exhausted
        tight = SpendCircuitBreaker(global_cap_usd=0.05)
        tight.record_spend(0.10)
        monkeypatch.setattr("openprogram.models.providers.streaming.budget.get_spend_circuit_breaker", lambda: tight)
        refusals: list[tuple[str, str | None]] = []
        monkeypatch.setattr(sched_worker, "report_refusal", lambda eid, msg: refusals.append((eid, msg)))
        monkeypatch.setattr(
            sched_worker,
            "_verify_execution_spec",
            lambda _spec: ({"kind": "prompt", "prompt": "do work", "cwd": str(tmp_path)}, None),
        )
        out = sched_worker._spawn(
            {
                "id": "job-spend",
                "prompt": "do work",
                "execution": {"kind": "prompt", "prompt": "do work", "cwd": str(tmp_path)},
            },
            str(tmp_path / "logs"),
        )
        assert out is None
        assert refusals and "spend circuit breaker" in (refusals[0][1] or "")

        # Channel credentials encrypted at rest + readable + plain migration safe
        channel_accounts.create("telegram", "work")
        channel_accounts.save_credentials("telegram", "work", {"bot_token": "123:SECRET-BOT"})
        cred_path = channel_accounts.account_credentials_path("telegram", "work")
        raw_disk = json.loads(cred_path.read_text(encoding="utf-8"))
        assert is_envelope(raw_disk) and "SECRET-BOT" not in json.dumps(raw_disk)
        assert channel_accounts.load_credentials("telegram", "work")["bot_token"] == "123:SECRET-BOT"
        channel_accounts.update_credentials("telegram", "work", {"chat_id": "999"})
        assert channel_accounts.load_credentials("telegram", "work") == {
            "bot_token": "123:SECRET-BOT",
            "chat_id": "999",
        }

        # MCP OAuth FileTokenStorage encrypted at rest
        tok_storage = FileTokenStorage("srv-oauth")
        asyncio.run(tok_storage.set_tokens(OAuthToken(access_token="mcp-oauth-secret", token_type="Bearer")))
        raw_mcp = json.loads(tok_storage._path.read_text(encoding="utf-8"))
        assert is_envelope(raw_mcp) and "mcp-oauth-secret" not in json.dumps(raw_mcp)
        loaded_tok = asyncio.run(tok_storage.get_tokens())
        assert loaded_tok is not None and loaded_tok.access_token == "mcp-oauth-secret"
    finally:
        reset_spend_circuit_breaker()
        reset_state_backend_adapter()
