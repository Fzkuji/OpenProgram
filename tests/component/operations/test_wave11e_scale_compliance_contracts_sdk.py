"""Tests for Wave 11E: SQLite v2, O(k) topic fanout, WORM retention, compliance evidence, contracts, SDK/CLI parity."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from fastapi import FastAPI
import pytest
from starlette.testclient import TestClient

from openprogram.interfaces.cli.commands.maintenance.enterprise import (
    dispatch_analytics,
    dispatch_approvals,
    dispatch_compliance,
)
from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.sdk.sync import OpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.replay_buffer import (
    BroadcastTopicIndex,
    FrameReplayBuffer,
)
from openprogram.interfaces.server.routes.identity import compliance as compliance_routes
from openprogram.interfaces.server.routes.settings import system as system_routes
from openprogram.models.providers.streaming.routing import (
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.operations.compliance import (
    ComplianceEvidenceBuilder,
    verify_evidence_bundle,
)
from openprogram.operations.workspace_purge import purge_workspace_data
from openprogram.operations.telemetry.trace_store import (
    get_trace_analytics_store,
    reset_trace_analytics_store,
)
from openprogram.runtime.events.catalog import (
    EVENT_CATALOG,
    get_event_catalog,
    render_typescript_contracts,
    validate_event_payload,
)
from openprogram.state.audit_chain import (
    AuditChainStore,
    reset_audit_chain_store,
)
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter
from openprogram.state.secrets.vault import SecretVaultStore


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_STATE_DIR", str(tmp_path))
    reset_audit_chain_store()
    reset_trace_analytics_store()
    reset_adaptive_model_router()
    yield
    reset_audit_chain_store()
    reset_trace_analytics_store()
    reset_adaptive_model_router()


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


# ---------------------------------------------------------------------------
# 1. LocalSQLiteStateAdapter v2: thread-local readers & bucketed counters
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 2. O(k) WS/SSE Topic-Indexed Broadcast Fanout
# ---------------------------------------------------------------------------


def test_replay_buffer_and_ws_topic_index_o_k_routing():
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

    idx = BroadcastTopicIndex()
    ws_a = SimpleNamespace(name="ws_a")
    ws_b = SimpleNamespace(name="ws_b")
    ws_wild = SimpleNamespace(name="ws_wild")
    ws_legacy = SimpleNamespace(name="ws_legacy")
    idx.register(ws_a, {"sess_1"})
    idx.register(ws_b, {"sess_2"})
    idx.register(ws_wild, None)
    conns = [ws_a, ws_b, ws_wild, ws_legacy]
    cand = idx.candidates(conns, "sess_1")
    assert ws_a in cand and ws_wild in cand and ws_legacy in cand
    assert ws_b not in cand
    idx.unregister(ws_a)
    assert ws_a not in idx.candidates([ws_b, ws_wild], "sess_1")


# ---------------------------------------------------------------------------
# 3. WORM Retention Locks, Privacy Enforcement & Compliance Evidence REST
# ---------------------------------------------------------------------------


def test_worm_retention_locks_privacy_block_and_compliance_evidence(tmp_path):
    audit_db = tmp_path / "audit" / "audit.db"
    chain = AuditChainStore(audit_db, state_dir=tmp_path)
    try:
        lock = chain.set_retention_lock(
            "ws_corp",
            retain_until=5000.0,
            legal_hold=True,
            reason="litigation_hold",
            set_by="admin_1",
            now=1000.0,
        )
        assert lock["legal_hold"] is True
        # Cannot shorten active WORM lock
        with pytest.raises(ValueError, match="shorten"):
            chain.set_retention_lock(
                "ws_corp", retain_until=2000.0, legal_hold=True, now=1100.0
            )
        # Cannot clear legal hold via set_retention_lock
        with pytest.raises(ValueError, match="legal hold"):
            chain.set_retention_lock(
                "ws_corp", retain_until=6000.0, legal_hold=False, now=1100.0
            )
    finally:
        chain.close()

    # Purge is blocked by legal_hold and recorded as denied
    with pytest.raises(PermissionError, match="legal_hold"):
        purge_workspace_data("ws_corp", state_dir=tmp_path, now=1200.0)

    # Create a secret in vault and verify compliance bundle never leaks secret plaintext
    vault = SecretVaultStore(tmp_path / "secrets" / "secrets.db", state_dir=tmp_path)
    try:
        vault.set_secret("workspace", "ws_corp", "API_TOKEN", "SUPER_SECRET_VALUE_999")
    finally:
        vault.close()

    builder = ComplianceEvidenceBuilder(state_dir=tmp_path)
    bundle = builder.build_bundle(framework="all", workspace_id="ws_corp", now=1300.0)
    serialized = json.dumps(bundle)
    assert "SUPER_SECRET_VALUE_999" not in serialized
    assert bundle["evidence"]["audit"]["chain_valid"] is True
    assert bundle["evidence"]["cryptography"]["encrypted_secrets_count"] == 1
    assert verify_evidence_bundle(bundle, state_dir=tmp_path)["valid"] is True

    # Tampering breaks signature verification
    tampered = json.loads(serialized)
    tampered["evidence"]["cryptography"]["encrypted_secrets_count"] = 99
    assert verify_evidence_bundle(tampered, state_dir=tmp_path)["valid"] is False

    # REST compliance & contract endpoints
    state = _auth_state()
    app = FastAPI()
    compliance_routes.register(app)
    system_routes.register(app)
    with TestClient(OwnerAuthMiddleware(app, auth_state=state), base_url="http://127.0.0.1:18100") as client:
        hdrs = {"Authorization": f"Bearer {state.token}"}
        ev_resp = client.get("/api/compliance/evidence?framework=soc2&workspace_id=ws_corp", headers=hdrs)
        assert ev_resp.status_code == 200
        ver_resp = client.post("/api/compliance/evidence/verify", headers=hdrs, json=ev_resp.json())
        assert ver_resp.status_code == 200 and ver_resp.json()["valid"] is True

        rel_resp = client.post(
            "/api/compliance/retention/ws_corp/release-hold",
            headers=hdrs,
            json={"reason": "resolved"},
        )
        assert rel_resp.status_code == 200
        assert rel_resp.json()["retention_lock"]["legal_hold"] is False

        # Even after releasing hold, active retain_until blocks until expiry
        with pytest.raises(PermissionError, match="worm_retention_active"):
            purge_workspace_data("ws_corp", state_dir=tmp_path, now=4000.0)
        dry = purge_workspace_data("ws_corp", state_dir=tmp_path, dry_run=True, now=4000.0)
        assert dry["blocked"] is True and dry["block_reason"] == "worm_retention_active"
        # After retention window passes, purge succeeds
        ok_purge = purge_workspace_data("ws_corp", state_dir=tmp_path, now=6000.0)
        assert ok_purge["blocked"] is False

        # Contracts endpoints
        cat = client.get("/api/system/events/catalog", headers=hdrs)
        assert cat.status_code == 200
        assert "turn.start" in cat.json()["events"]
        ts_resp = client.get("/api/system/contracts/typescript", headers=hdrs)
        assert ts_resp.status_code == 200
        assert "export interface OpenProgramEventMap" in ts_resp.text
        oa_resp = client.get("/api/system/contracts/openapi", headers=hdrs)
        assert oa_resp.status_code == 200
        assert "x-openprogram-event-catalog" in oa_resp.json()


# ---------------------------------------------------------------------------
# 4. Event Catalog Validation, SDK v2 Parity & CLI Domains
# ---------------------------------------------------------------------------


def test_event_catalog_validation_and_ts_contracts():
    assert len(EVENT_CATALOG) >= 15
    assert validate_event_payload("turn.start", {"session_id": "s1", "assistant_msg_id": "a1"}) == []
    errs = validate_event_payload("turn.start", {"session_id": 123})
    assert any("missing_required_field:assistant_msg_id" in e for e in errs)
    assert any("invalid_type:session_id:expected_string" in e for e in errs)
    ts_code = render_typescript_contracts({"paths": {"/api/compliance/evidence": {}}})
    assert "TurnStartPayload" in ts_code
    assert '"/api/compliance/evidence"' in ts_code
    assert get_event_catalog()["version"] == "2026-01"


def test_sdk_v2_and_cli_enterprise_parity(capsys):
    calls: list[tuple[str, str, object]] = []

    class _FakeConn:
        async def http(self, method: str, path: str, body=None, **_kwargs):
            calls.append((method, path, body))
            if "/workspaces" in path:
                return {"workspaces": []} if method == "GET" else {"workspace": {"workspace_id": "w1"}}
            if path.startswith("/api/orgs"):
                return {"orgs": [{"org_id": "o1"}]} if method == "GET" else {"org": {"org_id": "o1"}}
            if path.startswith("/api/secrets"):
                return {"secrets": []} if method == "GET" else {"ok": True}
            if path.startswith("/api/approvals"):
                return {"approvals": []} if "pending" in path else {"status": "resolved"}
            if path.startswith("/api/analytics/models/health"):
                return {"models": [{"provider": "openai", "model_id": "gpt-4o"}]}
            if path.startswith("/api/analytics"):
                return {"prompts": []} if path.endswith("/prompts") else {"traces": [], "summary": {}}
            if path.startswith("/api/compliance"):
                return {"retention_locks": []} if "retention" in path and method == "GET" else {"valid": True}
            return {"ok": True}

        async def close(self):
            return None

    async def _run_sdk():
        client = AsyncOpenProgram(url="http://127.0.0.1:18100")
        client._connection = _FakeConn()

        assert await client.orgs.list() == [{"org_id": "o1"}]
        await client.orgs.create("o1", "Acme")
        await client.workspaces.list("o1")
        await client.workspaces.create("o1", "ws1", "ws")
        await client.secrets.set("K", "V")
        await client.secrets.list()
        await client.secrets.delete("K")
        await client.approvals.list_pending()
        await client.approvals.decide("w1", decision="approve")
        await client.approvals.issue_tokens("w1")
        await client.traces.query()
        await client.traces.get("t1")
        await client.prompts.list()
        await client.prompts.register("p", "v1", "hi")
        await client.prompts.compare("v1", "v2")
        assert await client.routing.get_model_health() == [{"provider": "openai", "model_id": "gpt-4o"}]
        await client.compliance.get_evidence()
        await client.compliance.verify_evidence({})
        await client.compliance.list_retention_locks()
        await client.compliance.set_retention_lock("ws", retain_until=9999.0)
        await client.system.get_event_catalog()
        await client.gateway.create_response("main", "hi")
        await client.gateway.create_message("main", [{"role": "user", "content": "hi"}])

    asyncio.run(_run_sdk())

    # Every new method exists on sync OpenProgram wrapper too.
    for method_name in (
        "list_orgs", "create_org", "list_workspaces", "create_workspace",
        "list_secrets", "set_secret", "delete_secret",
        "list_pending_approvals", "decide_approval", "issue_approval_tokens",
        "query_traces", "get_trace", "list_prompts", "register_prompt",
        "compare_prompts", "model_router_health", "compliance_evidence",
        "verify_compliance_evidence", "list_retention_locks", "set_retention_lock",
        "event_catalog", "create_response", "create_anthropic_message",
    ):
        assert callable(getattr(OpenProgram, method_name))

    # CLI parser & execution check
    get_trace_analytics_store().record_trace(trace_id="tr_cli", model="gpt-4o", latency_ms=10.0)
    get_adaptive_model_router().record_outcome("openai", "gpt-4o", latency_ms=50.0, ok=True)
    parser = build_parser()

    args_tr = parser.parse_args(["analytics", "traces", "--json"])
    assert dispatch_analytics(args_tr, parser) == 0
    assert "tr_cli" in capsys.readouterr().out

    args_hl = parser.parse_args(["analytics", "models-health", "--json"])
    assert dispatch_analytics(args_hl, parser) == 0
    assert "gpt-4o" in capsys.readouterr().out

    args_rs = parser.parse_args(["compliance", "retention-set", "ws_cli", "--retain-until", "9999999999", "--json"])
    assert dispatch_compliance(args_rs, parser) == 0
    assert "ws_cli" in capsys.readouterr().out

    args_ev = parser.parse_args(["compliance", "evidence", "--framework", "soc2", "--json"])
    assert dispatch_compliance(args_ev, parser) == 0
    assert "HMAC-SHA256" in capsys.readouterr().out

    args_ap = parser.parse_args(["approvals", "pending", "--json"])
    assert dispatch_approvals(args_ap, parser) == 0
    assert "approvals" in capsys.readouterr().out
