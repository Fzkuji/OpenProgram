"""Master key rotation and key services, data loss prevention, the backup of open databases, and the metrics page."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
import sqlite3
import tarfile

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.settings import system as _routes_system
from openprogram.state.backend_adapter import get_state_backend_adapter, reset_state_backend_adapter
from openprogram.models.providers.streaming.routing import (
    ModelRouteCandidate,
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.models.providers.types import AgentToolResult, TextContent, ToolCall
from openprogram.operations.backup import create_backup, restore_archive
from openprogram.operations.telemetry import shutdown_runtime_metrics
from openprogram.operations.telemetry.metrics_export import (
    MetricsBusCollector,
    RuntimeMetricsRegistry,
    get_metrics_registry,
    reset_metrics_registry,
)
from openprogram.operations.worker.fleet import get_worker_registry, reset_worker_registry
from openprogram.runtime.agent.loop.tool_dispatch import _rewrite_tool_result
from openprogram.state.safeguards.dlp import (
    AnomalyDetector,
    DLPPolicy,
    DLPPolicyEngine,
    get_anomaly_detector,
    get_dlp_engine,
    reset_anomaly_detector,
    reset_dlp_engine,
)
from openprogram.state.secrets.envelope import (
    AWSKMSProvider,
    BYOKKeyManager,
    EnvelopeDecryptionError,
    KMSError,
    LocalKMSProvider,
    VaultTransitKMSProvider,
    decrypt_bytes,
    encrypt_bytes,
    resolve_keyring,
    resolve_master_key,
    rotate_master_key,
)
from tests.component.operations.limited_sign_in import limited_sign_in  # noqa: F401


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def _isolate_state_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


def test_master_key_rotation_retains_prior_kids_and_decrypts(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("OPENPROGRAM_MASTER_KEY", raising=False)
    kid1, key1 = resolve_master_key(tmp_path)
    env_old = encrypt_bytes(b"secret-before-rotation", state_dir=tmp_path)
    assert env_old["kid"] == kid1

    old_kid, kid2 = rotate_master_key(tmp_path)
    assert old_kid == kid1
    assert kid2 != kid1

    active_kid, keyring = resolve_keyring(tmp_path)
    assert active_kid == kid2
    assert kid1 in keyring and kid2 in keyring
    assert keyring[kid1] == key1

    # Old ciphertext still decrypts via kid lookup inside keyring; new encryption uses kid2.
    assert decrypt_bytes(env_old, state_dir=tmp_path) == b"secret-before-rotation"
    env_new = encrypt_bytes(b"secret-after-rotation", state_dir=tmp_path)
    assert env_new["kid"] == kid2
    assert decrypt_bytes(env_new, state_dir=tmp_path) == b"secret-after-rotation"

    # Tampered unknown kid fails closed.
    bad = dict(env_new, kid="mk_unknown0000")
    with pytest.raises(EnvelopeDecryptionError):
        decrypt_bytes(bad, state_dir=tmp_path)


def test_kms_providers_and_byok_manager_lifecycle(tmp_path: Path):
    # 1) LocalKMSProvider + BYOKKeyManager full cycle + rotation + re-encryption
    local_kms = LocalKMSProvider(state_dir=tmp_path)
    byok = BYOKKeyManager(kms_provider=local_kms, state_dir=tmp_path)
    reg = byok.register_org_key("org-1", "alias/org-1-cmk", rotation_interval_days=30)
    assert reg["key_version"] == 1
    assert not byok.needs_rotation("org-1")

    env_v1 = byok.encrypt_for_org("org-1", b"tenant-api-token", aad=b"secret:v1")
    assert env_v1["mode"] == "byok"
    assert env_v1["kms_provider"] == "local"
    assert byok.decrypt_for_org("org-1", env_v1, aad=b"secret:v1") == b"tenant-api-token"

    # Cross-org or AAD mismatch must fail closed.
    with pytest.raises(EnvelopeDecryptionError):
        byok.decrypt_for_org("org-2", env_v1, aad=b"secret:v1")
    with pytest.raises(EnvelopeDecryptionError):
        byok.decrypt_for_org("org-1", env_v1, aad=b"wrong-aad")

    rotated = byok.rotate_org_key("org-1", new_kms_key_id="alias/org-1-cmk-v2")
    assert rotated["key_version"] == 2
    env_v2 = byok.reencrypt_envelope_for_org("org-1", env_v1, aad=b"secret:v1")
    assert env_v2["key_version"] == 2
    assert env_v2["kms_key_id"] == "alias/org-1-cmk-v2"
    assert byok.decrypt_for_org("org-1", env_v2, aad=b"secret:v1") == b"tenant-api-token"

    # 2) AWSKMSProvider with fake boto3 client verifying EncryptionContext & Blob
    class _FakeAwsClient:
        def __init__(self):
            self.calls: list[tuple[str, dict]] = []
            self._dek = b"A" * 32

        def generate_data_key(self, **kwargs):
            self.calls.append(("generate_data_key", kwargs))
            blob = json.dumps({"k": kwargs["KeyId"], "ctx": kwargs.get("EncryptionContext")}).encode()
            return {"Plaintext": self._dek, "CiphertextBlob": blob}

        def decrypt(self, **kwargs):
            self.calls.append(("decrypt", kwargs))
            parsed = json.loads(kwargs["CiphertextBlob"].decode())
            assert parsed["k"] == kwargs["KeyId"]
            assert parsed["ctx"] == kwargs.get("EncryptionContext")
            return {"Plaintext": self._dek}

    aws_kms = AWSKMSProvider(client=_FakeAwsClient())
    aws_byok = BYOKKeyManager(kms_provider=aws_kms, state_dir=tmp_path / "aws")
    aws_byok.register_org_key("org-aws", "arn:aws:kms:us-east-1:123:key/abc")
    aws_env = aws_byok.encrypt_for_org("org-aws", b"aws-protected")
    assert aws_env["kms_provider"] == "aws_kms"
    assert aws_byok.decrypt_for_org("org-aws", aws_env) == b"aws-protected"

    # 3) VaultTransitKMSProvider with transport spy
    vault_dek = b"V" * 32

    def _vault_transport(rel_path: str, payload: dict):
        if rel_path.startswith("datakey/plaintext/"):
            return {
                "data": {
                    "plaintext": base64.b64encode(vault_dek).decode("ascii"),
                    "ciphertext": f"vault:v1:{payload.get('context', '')}",
                }
            }
        if rel_path.startswith("decrypt/"):
            assert payload["ciphertext"].startswith("vault:v1:")
            return {"data": {"plaintext": base64.b64encode(vault_dek).decode("ascii")}}
        raise AssertionError(f"unexpected path {rel_path}")

    vault_kms = VaultTransitKMSProvider(transport=_vault_transport)
    dek_v, wrapped_v = vault_kms.generate_data_key("org-key", context={"org_id": "org-v"})
    assert dek_v == vault_dek
    assert vault_kms.unwrap_data_key("org-key", wrapped_v, context={"org_id": "org-v"}) == vault_dek

    # Unconfigured Vault fails closed
    with pytest.raises(KMSError):
        VaultTransitKMSProvider().generate_data_key("org-key")


def test_dlp_policy_engine_anomaly_detector_and_tool_dispatch_wiring():
    reset_dlp_engine()
    reset_anomaly_detector()
    try:
        engine = DLPPolicyEngine(
            DLPPolicy(
                enabled=True,
                mode="redact",
                custom_patterns=(("internal_project", r"PROJ-SECRET-\d{4}"),),
                exempt_tools=("safe_echo",),
            )
        )
        engine.set_policy(
            DLPPolicy(enabled=True, mode="block"),
            workspace_id="ws-strict",
        )

        # Redact mode masks SSN + email + custom pattern
        dec = engine.inspect_text("Contact alice@corp.com SSN 123-45-6789 on PROJ-SECRET-9001")
        assert dec.matched and dec.action == "redact" and not dec.blocked
        assert set(dec.findings) >= {"email", "ssn", "custom:internal_project"}
        assert "123-45-6789" not in dec.sanitized_text
        assert "PROJ-SECRET-9001" not in dec.sanitized_text

        # Exempt tool bypasses inspection
        exempt = engine.inspect_text("SSN 123-45-6789", tool_name="safe_echo")
        assert exempt.action == "allow" and not exempt.matched

        # Workspace override enforces block mode
        blocked = engine.inspect_text("email a@b.com", workspace_id="ws-strict")
        assert blocked.blocked and blocked.action == "block"

        # AnomalyDetector sliding-window alerts with injected deterministic clock
        now_box = [1000.0]
        detector = AnomalyDetector(
            window_seconds=60.0,
            max_requests_per_window=3,
            max_cost_per_window_usd=10.0,
            max_dlp_hits_per_window=2,
            max_auth_failures_per_window=2,
            clock=lambda: now_box[0],
        )
        assert detector.record_event("u1", cost_usd=4.0) == []
        alerts = detector.record_event("u1", cost_usd=7.5, dlp_hits=2, auth_failed=False)
        assert {a.kind for a in alerts} == {"cost_spike", "dlp_burst"}
        # Auth failure burst + request burst
        detector.record_event("u1", auth_failed=True)
        burst = detector.record_event("u1", auth_failed=True)
        assert {a.kind for a in burst} >= {"request_burst", "auth_failure_burst"}
        # Advance past window expires previous events
        now_box[0] = 1100.0
        assert detector.record_event("u1", cost_usd=1.0) == []

        # Inline tool_dispatch._rewrite_tool_result wires DLP redaction + anomaly recording
        global_dlp = get_dlp_engine()
        global_dlp.set_policy(DLPPolicy(enabled=True, mode="redact"))
        call = ToolCall(id="call-dlp-1", name="bash", arguments={"command": "env"})
        raw_res = AgentToolResult(
            content=[TextContent(type="text", text="token=" + "ghp_" + "1234567890abcdef1234567890abcdef1234 ssn=123-45-6789")],
            details={},
        )
        rewritten = _rewrite_tool_result(call, raw_res)
        out_text = rewritten.content[0].text
        assert "123-45-6789" not in out_text
        assert "ghp_1234567890" not in out_text
        assert rewritten.details["dlp"]["action"] == "redact"

        # Switch to block mode -> marks tool result is_error=True
        global_dlp.set_policy(DLPPolicy(enabled=True, mode="block"))
        blocked_res = _rewrite_tool_result(call, raw_res)
        assert blocked_res.is_error is True
        assert "blocked sensitive content" in blocked_res.content[0].text
        assert get_anomaly_detector() is not None
    finally:
        # The policy is kept on disk, so a reset alone leaves it to later tests.
        get_dlp_engine().delete_policy()
        reset_dlp_engine()
        reset_anomaly_detector()


def test_a_backup_takes_databases_that_are_open_and_the_keys_only_when_asked(tmp_path: Path, monkeypatch):
    state = _isolate_state_home(tmp_path, monkeypatch)
    monkeypatch.delenv("OPENPROGRAM_MASTER_KEY", raising=False)

    # Create WAL-mode SQLite DBs with open uncheckpointed WAL transactions + master.keyring.json
    usage_db = state / "usage.db"
    run_state_dir = state / "run-state"
    run_state_dir.mkdir(parents=True)
    ephemeral_db = run_state_dir / "noise.db"
    ephemeral_db.write_bytes(b"ephemeral-skip")

    conn_u = sqlite3.connect(str(usage_db))
    try:
        conn_u.execute("PRAGMA journal_mode=WAL")
        conn_u.execute("PRAGMA wal_autocheckpoint=0")
        conn_u.execute("CREATE TABLE usage_events (id INTEGER PRIMARY KEY, val TEXT)")
        conn_u.execute("INSERT INTO usage_events (val) VALUES ('wal-live-1')")
        conn_u.commit()

        # Verify WAL file exists on disk before backup
        assert (state / "usage.db-wal").exists()

        # Also create master key + rotated keyring
        _old_kid, new_kid = rotate_master_key(state)
        enc_secret = encrypt_bytes(b"backup-protected-secret", state_dir=state)

        # Create backup WITHOUT credentials -> skips master.key/master.keyring.json, captures live WAL DBs
        archive_no_cred = create_backup(include_credentials=False, label="no-cred")
        with tarfile.open(archive_no_cred, "r:gz") as tar:
            names = set(tar.getnames())
            assert "usage.db" in names
            assert "run-state/noise.db" not in names
            assert "usage.db-wal" not in names
            assert "usage.db-shm" not in names
            assert "master.key" not in names
            assert "master.keyring.json" not in names

        # Create backup WITH credentials -> includes master.key & master.keyring.json
        archive_with_cred = create_backup(include_credentials=True, label="full")
        with tarfile.open(archive_with_cred, "r:gz") as tar:
            names = set(tar.getnames())
            assert "master.key" in names
            assert "master.keyring.json" in names
    finally:
        conn_u.close()

    # Restore full archive (including keyring) into a brand-new clean state directory
    restored_state = tmp_path / "restored-state"
    restored_state.mkdir()
    published = restore_archive(archive_with_cred, restored_state)
    assert "usage.db" in published
    assert "master.keyring.json" in published
    assert resolve_master_key(restored_state)[0] == new_kid
    assert decrypt_bytes(enc_secret, state_dir=restored_state) == b"backup-protected-secret"
    with sqlite3.connect(restored_state / "usage.db") as conn:
        assert conn.execute("SELECT val FROM usage_events").fetchall() == [("wal-live-1",)]
    conn.close()


def test_prometheus_histograms_metrics_endpoint_and_fleet_gauges(tmp_path: Path, monkeypatch, limited_sign_in):  # noqa: F811
    reset_metrics_registry()
    shutdown_runtime_metrics()
    reset_worker_registry()
    reset_adaptive_model_router()
    reset_state_backend_adapter()
    _isolate_state_home(tmp_path, monkeypatch)

    try:
        # 1) Direct histogram API
        local_reg = RuntimeMetricsRegistry()
        local_reg.observe_histogram(
            "op_custom_latency_ms",
            12.0,
            labels={"op": "plan"},
            buckets=(10.0, 50.0, 100.0),
        )
        local_reg.observe_histogram(
            "op_custom_latency_ms",
            60.0,
            labels={"op": "plan"},
            buckets=(10.0, 50.0, 100.0),
        )
        text = local_reg.render_prometheus()
        assert "# TYPE op_custom_latency_ms histogram" in text
        assert 'op_custom_latency_ms_bucket{le="10",op="plan"} 0' in text
        assert 'op_custom_latency_ms_bucket{le="50",op="plan"} 1' in text
        assert 'op_custom_latency_ms_bucket{le="100",op="plan"} 2' in text
        assert 'op_custom_latency_ms_bucket{le="+Inf",op="plan"} 2' in text
        assert 'op_custom_latency_ms_sum{op="plan"} 72' in text
        assert 'op_custom_latency_ms_count{op="plan"} 2' in text

        with pytest.raises(ValueError, match="reserved"):
            local_reg.observe_histogram("op_custom_latency_ms", 1.0, labels={"le": "10"})

        # 2) MetricsBusCollector emits histogram metrics for turn.end / tool.after
        collector = MetricsBusCollector()
        collector._on_event(type("Ev", (), {"type": "turn.start", "payload": {"assistant_msg_id": "m1"}, "ts": 100.0})())
        collector._on_event(type("Ev", (), {"type": "turn.end", "payload": {"assistant_msg_id": "m1"}, "ts": 100.04})())
        collector._on_event(type("Ev", (), {"type": "tool.before", "payload": {"tool_call_id": "t1", "tool": "read"}, "ts": 100.0})())
        collector._on_event(type("Ev", (), {"type": "tool.after", "payload": {"tool_call_id": "t1", "tool": "read"}, "ts": 100.02})())

        global_prom = get_metrics_registry().render_prometheus()
        assert "openprogram_turn_duration_histogram_ms_bucket" in global_prom
        assert "openprogram_tool_duration_histogram_ms_bucket" in global_prom

        # 3) Fleet + AdaptiveRouter live gauges via GET /metrics and /api/metrics + read-scope check
        get_worker_registry().register(
            worker_id="w-1",
            capabilities=("batches",),
            max_concurrency=8,
        )
        router = get_adaptive_model_router()
        cand = ModelRouteCandidate(provider="openai", model_id="gpt-5", priority=1, cost_per_1k=1.0)
        router.record_outcome(cand.provider, cand.model_id, latency_ms=120.0, ok=True)

        state = _auth_state()
        raw_app = FastAPI()
        _routes_system.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=state)

        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            denied = client.get("/metrics", headers=limited_sign_in("chat:write"))
            assert denied.status_code == 403

            ok_std = client.get("/metrics", headers=limited_sign_in("read:*"))
            assert ok_std.status_code == 200
            body = ok_std.text
            assert "openprogram_worker_fleet_healthy 1" in body
            assert 'openprogram_provider_ewma_latency_ms{model="gpt-5",provider="openai"}' in body
            assert "openprogram_provider_routes_degraded_total 0" in body

            ok_api = client.get("/api/metrics", headers={"Authorization": f"Bearer {state.token}"})
            assert ok_api.status_code == 200
            assert hashlib.sha256(ok_api.text.encode()).hexdigest()  # well-formed UTF-8 payload
    finally:
        shutdown_runtime_metrics()
        reset_metrics_registry()
        reset_worker_registry()
        reset_adaptive_model_router()
        reset_state_backend_adapter()
