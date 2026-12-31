"""Batches that outlive their Worker, data loss prevention, and the shared stores."""
from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.identity import dlp as dlp_routes
from openprogram.models.providers.streaming.routing import AdaptiveModelRouter
from openprogram.operations.telemetry.exporters import (
    OTLPHttpJsonExporter,
    OTLPJsonCounter,
    OTLPJsonHistogram,
    OTLPJsonTracerProvider,
)
from openprogram.state.api_batches import BatchJobStore
from openprogram.state.api_files import ApiFileStore
from openprogram.state.audit_chain import (
    get_audit_chain_store,
    reset_audit_chain_store,
)
from openprogram.state.authority import ROLE_DEFAULT_SCOPES, build_worker_authority
from openprogram.state.safeguards.dlp import (
    AnomalyDetector,
    DLPPolicy,
    DLPPolicyEngine,
    StreamingDLPFilter,
    get_anomaly_detector,
    reset_anomaly_detector,
    reset_dlp_engine,
)
from openprogram.state.secrets.removal import PIIRedactionPolicy
from tests.component.operations.limited_sign_in import limited_sign_in  # noqa: F401


@pytest.fixture(autouse=True)
def _clean_singletons(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", raising=False)
    reset_dlp_engine()
    reset_anomaly_detector()
    reset_audit_chain_store()
    yield
    reset_dlp_engine()
    reset_anomaly_detector()
    reset_audit_chain_store()


def _owner_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def test_a_batch_keeps_the_rights_of_its_caller_and_a_lease_that_ran_out_is_taken_over(tmp_path) -> None:
    files = ApiFileStore(tmp_path / "files.db", blobs_dir=tmp_path / "files_blob")
    batches = BatchJobStore(tmp_path / "batches.db")
    try:
        up = files.create_file(
            "reqs.jsonl",
            b'{"custom_id":"r1","method":"POST","url":"/v1/chat/completions","body":{"model":"m1","messages":[{"role":"user","content":"hi"}]}}\n',
            purpose="batch",
            workspace_id="ws_member",
        )
        member_auth = {
            "speaker_kind": "oauth_client",
            "speaker_id": "client-1",
            "speaker_display": "oauth:client-1",
            "principal_id": "oauth/client-1",
            "authority_tier": "paired",
            "role": "member",
            "scopes": sorted(ROLE_DEFAULT_SCOPES["member"]),
            "workspace_id": "ws_member",
        }
        b = batches.create_batch(
            input_file_id=up["id"],
            endpoint="/v1/chat/completions",
            workspace_id="ws_member",
            authority=member_auth,
            file_store=files,
        )
        replayed = build_worker_authority(b.get("authority"), fallback_principal="system:batch_worker")
        assert replayed["role"] == "member"
        assert replayed["authority_tier"] == "paired"
        assert replayed["workspace_id"] == "ws_member"

        # Batch expired lease reclaim + bad-input marks failed
        claimed1 = batches.claim_next_pending_batch(worker_id="w1", lease_ttl_s=60)
        assert claimed1 is not None and claimed1["claimed_by"] == "w1"
        batches._store.execute(
            "UPDATE api_batches SET lease_expires_at = 1 WHERE batch_id = ?",
            (b["id"],),
        )
        reclaimed = batches.claim_next_pending_batch(worker_id="w2", lease_ttl_s=60)
        assert reclaimed is not None and reclaimed["claimed_by"] == "w2"

        files.delete_file(up["id"], workspace_id="ws_member")
        with pytest.raises(FileNotFoundError):
            batches.execute_batch(
                b["id"], lambda _item: (200, {}), file_store=files, already_claimed=True
            )
        failed_rec = batches.get_batch(b["id"])
        assert failed_rec is not None and failed_rec["status"] == "failed"
    finally:
        files.close()
        batches.close()


def test_p0_dlp_streaming_window_and_audit_wiring(tmp_path) -> None:
    # 1. Regex ReDoS & count bounds rejected
    with pytest.raises(ValueError, match="nested quantifiers"):
        DLPPolicy.from_dict({"mode": "redact", "custom_patterns": [["evil", "(a+)+b"]]})
    with pytest.raises(ValueError, match="at most"):
        DLPPolicy.from_dict({
            "mode": "redact",
            "custom_patterns": [[f"p{i}", "abc"] for i in range(40)],
        })

    # 2. StreamingDLPFilter catches split-chunk secrets in both redact & block modes
    db_p = tmp_path / "dlp.sqlite"
    engine_a = DLPPolicyEngine(db_path=db_p)
    engine_b = DLPPolicyEngine(db_path=db_p)
    try:
        engine_a.set_policy(
            DLPPolicy(enabled=True, mode="redact", pii_policy=PIIRedactionPolicy()),
            workspace_id="ws_stream",
        )
        # Cross-worker reload without manual call!
        assert engine_b.get_policy(workspace_id="ws_stream").mode == "redact"

        flt_redact = StreamingDLPFilter(engine_b, workspace_id="ws_stream", holdback_chars=64)
        secret_msg = "Here is token sk-proj-abcdefghijklmnopqrstuvwxyz123456 end"
        emitted: list[str] = []
        for i in range(0, len(secret_msg), 3):
            out, dec = flt_redact.push(secret_msg[i:i + 3])
            assert dec is None
            if out:
                emitted.append(out)
        tail, _ = flt_redact.finish()
        emitted.append(tail)
        joined = "".join(emitted)
        assert "abcdefghijklmnopqrstuvwxyz123456" not in joined

        # Block mode buffers until clean or aborts before emitting blocked token
        engine_a.set_policy(DLPPolicy(enabled=True, mode="block"), workspace_id="ws_block")
        flt_block = StreamingDLPFilter(engine_b, workspace_id="ws_block", holdback_chars=64)
        out1, dec1 = flt_block.push("leak sk-12345")
        assert out1 == ""
        out2, dec2 = flt_block.push("67890abcdefghij")
        assert out2 == ""
        out3, dec3 = flt_block.push("klmnopqrstuvwxyz!")
        assert out3 == "" and dec3 is not None and dec3.blocked is True

        # Audit chain .append() works without AttributeError + AnomalyDetector persists alerts
        chain = get_audit_chain_store()
        engine_b.inspect_text(
            "secret=sk-testsecretkey1234567890abcdef",
            direction="response_egress",
            workspace_id="ws_stream",
            record_audit=True,
        )
        entries = chain.query(category="dlp")
        assert len(entries) >= 1 and entries[0].action == "dlp.redact"

        det = get_anomaly_detector()
        alerts = det.record_event("user_x", dlp_hits=10)
        assert alerts and alerts[0].kind == "dlp_burst"
        det2 = AnomalyDetector(persist=True)
        try:
            assert any(a.actor_key == "user_x" for a in det2.get_alerts("user_x"))
        finally:
            det2.close()
    finally:
        engine_a.close()
        engine_b.close()


def test_a_limited_caller_changes_and_sees_only_its_own_workspace(limited_sign_in) -> None:  # noqa: F811
    raw_app = FastAPI()
    raw_app.include_router(dlp_routes.router)
    client = TestClient(OwnerAuthMiddleware(raw_app, auth_state=_owner_state()), base_url="http://127.0.0.1:18100")
    client_a = limited_sign_in("dlp:read", "dlp:write", workspace_id="ws_a")

    refused = client.put(
        "/api/identity/dlp",
        headers=client_a,
        json={"scope_type": "workspace", "scope_id": "ws_b", "mode": "off", "enabled": False},
    )
    assert refused.status_code == 403

    assert get_anomaly_detector().record_event("workspace:ws_b", dlp_hits=10)
    seen = client.get("/api/identity/dlp/anomalies?actor_key=workspace:ws_b", headers=client_a)
    assert seen.status_code == 200
    assert seen.json()["alerts"] == []


def test_a_metric_keeps_a_limited_number_of_series() -> None:
    cnt = OTLPJsonCounter("req_total", max_series=16)
    for i in range(30):
        cnt.add(1, {"idx": str(i)})
    snap_m = cnt.snapshot_otlp(1000)
    assert snap_m is not None and len(snap_m["sum"]["dataPoints"]) == 17  # 16 + overflow
    hist = OTLPJsonHistogram("dur", max_series=16)
    for i in range(25):
        hist.record(float(i), {"idx": str(i)})
    assert len(hist.snapshot_otlp(1000)["histogram"]["dataPoints"]) == 17

    exp = OTLPHttpJsonExporter("http://localhost:4318")
    tp = OTLPJsonTracerProvider(exp, max_batch_size=100, flush_interval_s=None)
    assert tp._flush_thread is None
    tp.shutdown()


def test_the_router_does_not_overwrite_what_another_worker_measured() -> None:
    class _ContendedKV:
        def __init__(self) -> None:
            self.data = json.dumps({"provider": "p", "model_id": "m", "samples": 99, "ewma_latency_ms": 50.0}).encode()
            self.set_calls = 0

        def get(self, ns, k):
            del ns, k
            return self.data

        def cas(self, ns, k, expected, new_val, ttl_s=None):
            del ns, k, expected, new_val, ttl_s
            return False  # Force CAS exhaustion

        def set(self, ns, k, val, ttl_s=None):
            del ns, k, val, ttl_s
            self.set_calls += 1

    kv_contended = _ContendedKV()
    router = AdaptiveModelRouter(adapter=kv_contended)
    router.record_outcome("p", "m", latency_ms=100.0, ok=True)
    assert kv_contended.set_calls == 0  # Did NOT clobber peer stats!
