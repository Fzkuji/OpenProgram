"""The local state adapter, the replay buffer's topics, the event catalogue and the contract endpoints."""
from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
import pytest
from starlette.testclient import TestClient

from openprogram.interfaces.cli.commands.maintenance.approvals import (
    dispatch_approvals,
)
from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.replay_buffer import (
    FrameReplayBuffer,
)
from openprogram.interfaces.server.routes.settings import system as system_routes
from openprogram.runtime.events.catalog import (
    EVENT_CATALOG,
    get_event_catalog,
    render_typescript_contracts,
    validate_event_payload,
)
from openprogram.state.audit_chain import reset_audit_chain_store
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_audit_chain_store()
    yield
    reset_audit_chain_store()


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def test_sqlite_adapter_v2_readers_lazy_ttl_and_bucketed_counters(tmp_path):
    now_ref = {"t": 1000.0}
    adapter = LocalSQLiteStateAdapter(tmp_path / "adapter.db", clock=lambda: now_ref["t"])
    try:
        adapter.set("ns", "alive", b"val1", ttl_s=100.0)
        adapter.set("ns", "short", b"val2", ttl_s=10.0)
        assert adapter.get("ns", "alive") == b"val1"
        assert adapter.get("ns", "short") == b"val2"

        # Advance time: lazy expiry hides expired key on reads without failing CAS.
        now_ref["t"] = 1020.0
        assert adapter.get("ns", "short") is None
        assert adapter.list_prefix("ns", "") == ["alive"]
        # CAS treating expired key as absent should succeed.
        assert adapter.cas("ns", "short", None, b"val2_new", ttl_s=50.0) is True
        assert adapter.get("ns", "short") == b"val2_new"

        # Multi-thread concurrent reads via thread-local read-only SQLite connections.
        async def _concurrent_reads():
            return await asyncio.gather(
                *[asyncio.to_thread(adapter.get, "ns", "alive") for _ in range(12)]
            )

        vals = asyncio.run(_concurrent_reads())
        assert all(v == b"val1" for v in vals)

        # Explicit purge clears expired entries.
        now_ref["t"] = 1200.0
        assert adapter.purge_expired() >= 2

        # Fixed-cardinality 1-second bucketed sliding window counters.
        now_ref["t"] = 2000.2
        assert adapter.incr_window("rpm:ws1", 3, window_s=10.0) == 3
        now_ref["t"] = 2000.8
        assert adapter.incr_window("rpm:ws1", 4, window_s=10.0) == 7
        assert adapter.get_window("rpm:ws1", window_s=10.0) == 7
        now_ref["t"] = 2011.0
        assert adapter.get_window("rpm:ws1", window_s=10.0) == 0
    finally:
        adapter.close()


def test_replay_buffer_o_k_routing():
    async def _run():
        buf = FrameReplayBuffer(max_frames=100)
        unsubs = []
        target_queue = None
        other_queue = None
        wildcard_queue = None
        try:
            for i in range(50):
                sid = f"sess_{i}"
                q, unsub = buf.subscribe(session_ids=[sid], include_all_principals=True)
                unsubs.append(unsub)
                if sid == "sess_7":
                    target_queue = q
                elif sid == "sess_8":
                    other_queue = q
            wildcard_queue, w_unsub = buf.subscribe(include_all_principals=True)
            unsubs.append(w_unsub)

            stats = buf.subscriber_index_stats()
            assert stats["total"] == 51
            assert stats["wildcard"] == 1
            assert stats["indexed_sessions"] == 50

            buf.record_envelope({"type": "turn.end", "session_id": "sess_7"}, session_id="sess_7")
            await asyncio.sleep(0)

            assert target_queue is not None and target_queue.qsize() == 1
            assert wildcard_queue.qsize() == 1
            assert other_queue is not None and other_queue.empty()
        finally:
            for fn in unsubs:
                fn()
        assert buf.subscriber_index_stats()["total"] == 0
        assert buf.subscriber_index_stats()["indexed_sessions"] == 0

    asyncio.run(_run())


def test_the_contract_endpoints_give_the_catalogue_and_both_schemas():
    state = _auth_state()
    app = FastAPI()
    system_routes.register(app)
    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url="http://127.0.0.1:18100") as client:
        hdrs = {"Authorization": f"Bearer {state.token}"}
        cat = client.get("/api/system/events/catalog", headers=hdrs)
        assert cat.status_code == 200
        assert "turn.start" in cat.json()["events"]
        ts_resp = client.get("/api/system/contracts/typescript", headers=hdrs)
        assert ts_resp.status_code == 200
        assert "export interface OpenProgramEventMap" in ts_resp.text
        oa_resp = client.get("/api/system/contracts/openapi", headers=hdrs)
        assert oa_resp.status_code == 200
        assert "x-openprogram-event-catalog" in oa_resp.json()
        assert "/api/system/events/catalog" in oa_resp.json()["paths"]


def test_event_catalog_validation_and_ts_contracts():
    assert set(EVENT_CATALOG) >= {
        "turn.start", "turn.end", "turn.failed", "question.asked", "approval.decided",
        "secret.rotated", "audit.entry",
    }
    assert validate_event_payload("turn.start", {"session_id": "s1", "assistant_msg_id": "a1"}) == []
    errs = validate_event_payload("turn.start", {"session_id": 123})
    assert any("missing_required_field:assistant_msg_id" in e for e in errs)
    assert any("invalid_type:session_id:expected_string" in e for e in errs)
    ts_code = render_typescript_contracts({"paths": {"/api/audit/verify": {}}})
    assert "TurnStartPayload" in ts_code
    assert '"/api/audit/verify"' in ts_code
    assert get_event_catalog()["version"] == "2026-01"


def test_the_command_line_lists_the_pending_approvals(capsys):
    args = build_parser().parse_args(["approvals", "pending", "--json"])
    assert dispatch_approvals(args, None) == 0
    assert json.loads(capsys.readouterr().out)["approvals"] == []
