"""An MCP session that several Workers serve."""
from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.mcp_server.http_transport import register_mcp_http_routes
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)
from tests.component.operations.limited_sign_in import limited_sign_in  # noqa: F401


@pytest.fixture(autouse=True)
def _clean_wave15b_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_state_backend_adapter()
    yield
    reset_state_backend_adapter()


def test_multiworker_durable_mcp_sessions_and_last_event_id_replay(tmp_path: Path, limited_sign_in):  # noqa: F811
    shared_adapter = LocalSQLiteStateAdapter(tmp_path / "shared_mcp_kv.db")
    try:
        app_a = FastAPI()
        mgr_a = register_mcp_http_routes(app_a, adapter=shared_adapter)

        app_b = FastAPI()
        mgr_b = register_mcp_http_routes(app_b, adapter=shared_adapter)

        own = limited_sign_in("mcp:invoke", workspace_id="ws-mcp")
        other = limited_sign_in("mcp:invoke", workspace_id="ws-mcp")

        auth_state = OwnerAuthState(
            b"owner-test-token-bytes-0123456789",
            "owner:local",
            "127.0.0.1",
            18100,
            frozenset({"http://127.0.0.1:18100"}),
        )
        client_a = TestClient(OwnerAuthMiddleware(app_a, auth_state=auth_state), base_url="http://127.0.0.1:18100")
        client_b = TestClient(OwnerAuthMiddleware(app_b, auth_state=auth_state), base_url="http://127.0.0.1:18100")

        # 1) Initialize session on Worker A
        init_res = client_a.post(
            "/v1/mcp",
            headers=own,
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        assert init_res.status_code == 200
        sid = init_res.headers["mcp-session-id"]
        assert sid.startswith("mcp_")

        # 2) Worker B has ZERO local sessions yet, but seamlessly serves tools/list via shared KV hydration
        tools_res = client_b.post(
            "/v1/mcp",
            headers={**own, "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert tools_res.status_code == 200
        assert "tools" in tools_res.json()["result"]

        # 3) Cross-caller hijack on Worker B is rejected with 403 Forbidden
        hijack_res = client_b.post(
            "/v1/mcp",
            headers={**other, "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 3, "method": "ping"},
        )
        assert hijack_res.status_code == 403

        # 4) Worker A publishes 3 sequenced notifications; Worker B replays only > Last-Event-ID (1 -> 2, 3)
        seq1 = asyncio.run(mgr_a.publish_notification(sid, {"method": "notifications/progress", "n": 1}))
        seq2 = asyncio.run(mgr_a.publish_notification(sid, {"method": "notifications/progress", "n": 2}))
        seq3 = asyncio.run(mgr_a.publish_notification(sid, {"method": "notifications/progress", "n": 3}))
        assert (seq1, seq2, seq3) == (1, 2, 3)

        sse_res = client_b.get(
            "/v1/mcp?once=true",
            headers={
                **own,
                "Mcp-Session-Id": sid,
                "Last-Event-ID": "1",
            },
        )
        assert sse_res.status_code == 200
        sse_body = sse_res.text
        assert "id: 1\n" not in sse_body
        assert '"n": 1' not in sse_body
        assert "id: 2\n" in sse_body
        assert '"n": 2' in sse_body
        assert "id: 3\n" in sse_body
        assert '"n": 3' in sse_body

        # 5) Closing session on Worker B immediately invalidates Worker A
        del_res = client_b.delete(
            "/v1/mcp",
            headers={**own, "Mcp-Session-Id": sid},
        )
        assert del_res.status_code == 200
        stale_res = client_a.post(
            "/v1/mcp",
            headers={**own, "Mcp-Session-Id": sid},
            json={"jsonrpc": "2.0", "id": 4, "method": "ping"},
        )
        assert stale_res.status_code == 404

        asyncio.run(mgr_a.aclose_all())
        asyncio.run(mgr_b.aclose_all())
    finally:
        shared_adapter.close()
