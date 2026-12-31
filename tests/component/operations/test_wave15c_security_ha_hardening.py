"""MCP sessions changed by two Workers at once."""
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


def _test_auth_state() -> OwnerAuthState:
    return OwnerAuthState(
        b"owner-test-token-bytes-0123456789",
        "owner:local",
        "127.0.0.1",
        18100,
        frozenset({"http://127.0.0.1:18100"}),
    )


@pytest.fixture(autouse=True)
def _clean_wave15c_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_state_backend_adapter()
    yield
    reset_state_backend_adapter()


def test_mcp_cas_concurrency_resurrection_live_sse_and_lru_cleanup(tmp_path: Path, limited_sign_in):  # noqa: F811
    adapter = LocalSQLiteStateAdapter(tmp_path / "mcp_cas.db")
    try:
        app_a = FastAPI()
        mgr_a = register_mcp_http_routes(app_a, adapter=adapter)
        app_b = FastAPI()
        mgr_b = register_mcp_http_routes(app_b, adapter=adapter)
        mgr_b.max_sessions = 2

        c_a = TestClient(OwnerAuthMiddleware(app_a, auth_state=_test_auth_state()), base_url="http://127.0.0.1:18100")

        init_res = c_a.post(
            "/v1/mcp",
            headers=limited_sign_in("mcp:invoke", workspace_id="ws-mcp"),
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
        )
        sid = init_res.headers["mcp-session-id"]

        # Concurrent notifications across BOTH managers preserve all events with unique contiguous seqs
        async def _concurrent_pub():
            tasks = [
                mgr_a.publish_notification(sid, {"idx": i})
                if i % 2 == 0
                else mgr_b.publish_notification(sid, {"idx": i})
                for i in range(10)
            ]
            return await asyncio.gather(*tasks)

        seqs = asyncio.run(_concurrent_pub())
        assert sorted(seqs) == list(range(1, 11))

        # Test LRU cleanup on mgr_b hydration (P2-3)
        cid2 = "abcdef0100000002"
        cid3 = "abcdef0100000003"
        s2 = asyncio.run(mgr_a.create(cid2))
        s3 = asyncio.run(mgr_a.create(cid3))
        asyncio.run(mgr_b.publish_notification(s2.session_id, {"x": 2}))
        asyncio.run(mgr_b.get_owned(s2.session_id, client_id=cid2))
        asyncio.run(mgr_b.get_owned(s3.session_id, client_id=cid3))
        asyncio.run(mgr_b.get_owned(sid, client_id=None))
        assert s2.session_id not in mgr_b._sessions
        assert s2.session_id not in mgr_b._event_logs
        assert asyncio.run(mgr_b.is_session_alive(sid)) is True

        # CAS deletion prevents publish_notification & get_owned from resurrecting deleted session
        del_code = asyncio.run(mgr_b.close_owned(sid, client_id=None))
        assert del_code == 200
        assert asyncio.run(mgr_a.is_session_alive(sid)) is False
        with pytest.raises(LookupError):
            asyncio.run(mgr_a.publish_notification(sid, {"late": True}))
        sess_after, err_after = asyncio.run(mgr_a.get_owned(sid, client_id=None))
        assert sess_after is None and err_after == 404

        asyncio.run(mgr_a.aclose_all())
        asyncio.run(mgr_b.aclose_all())
    finally:
        adapter.close()
