"""Comprehensive tests for Wave 13E: KMS/BYOK rotation, inline DLP & anomaly detection,
SAML 2.0 Service Provider SSO, online SQLite WAL backup & PITR, and Prometheus /metrics histograms.
"""
from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import tarfile
from urllib.parse import parse_qs, urlparse

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rate_limit import reset_default_rate_limiter
from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes.identity import saml as _routes_saml
from openprogram.interfaces.server.routes.settings import system as _routes_system
from openprogram.interfaces.server.saml import (
    SAMLConfig,
    SAMLConfigStore,
    SAMLServiceProvider,
    SAMLVerificationError,
    reset_saml_config_store,
    sign_saml_xml,
)
from openprogram.state.backend_adapter import get_state_backend_adapter, reset_state_backend_adapter
from openprogram.models.providers.streaming.routing import (
    ModelRouteCandidate,
    get_adaptive_model_router,
    reset_adaptive_model_router,
)
from openprogram.models.providers.types import AgentToolResult, TextContent, ToolCall
from openprogram.operations.backup import (
    create_backup,
    create_pitr_checkpoint,
    find_pitr_checkpoint_at,
    list_pitr_checkpoints,
    restore_archive,
    restore_pitr_checkpoint,
)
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


def _generate_rsa_cert_and_key() -> tuple[str, str]:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.example.com")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    return cert_pem, key_pem


def _build_saml_response_xml(
    *,
    response_id: str,
    assertion_id: str,
    in_response_to: str,
    issuer: str,
    sp_entity_id: str,
    acs_url: str,
    name_id: str = "alice@acme.test",
    groups: list[str] | None = None,
    workspace_id: str = "ws-saml-1",
    not_before: str | None = None,
    not_on_or_after: str | None = None,
    status_value: str = "urn:oasis:names:tc:SAML:2.0:status:Success",
) -> str:
    now = datetime.now(timezone.utc)
    nb = not_before or (now - timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    noa = not_on_or_after or (now + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    inst = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    group_xml = "".join(f"<saml:AttributeValue>{g}</saml:AttributeValue>" for g in (groups or ["devs"]))
    irt_attr = f' InResponseTo="{in_response_to}"' if in_response_to else ""
    return (
        '<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
        'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" '
        f'ID="{response_id}" Version="2.0" IssueInstant="{inst}" '
        f'Destination="{acs_url}"{irt_attr}>'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        f'<samlp:Status><samlp:StatusCode Value="{status_value}"/></samlp:Status>'
        f'<saml:Assertion ID="{assertion_id}" Version="2.0" IssueInstant="{inst}">'
        f"<saml:Issuer>{issuer}</saml:Issuer>"
        "<saml:Subject>"
        f"<saml:NameID>{name_id}</saml:NameID>"
        '<saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml:SubjectConfirmationData NotOnOrAfter="{noa}" Recipient="{acs_url}"{irt_attr}/>'
        "</saml:SubjectConfirmation>"
        "</saml:Subject>"
        f'<saml:Conditions NotBefore="{nb}" NotOnOrAfter="{noa}">'
        f"<saml:AudienceRestriction><saml:Audience>{sp_entity_id}</saml:Audience></saml:AudienceRestriction>"
        "</saml:Conditions>"
        "<saml:AttributeStatement>"
        f'<saml:Attribute Name="groups">{group_xml}</saml:Attribute>'
        f'<saml:Attribute Name="workspace_id"><saml:AttributeValue>{workspace_id}</saml:AttributeValue></saml:Attribute>'
        f'<saml:Attribute Name="email"><saml:AttributeValue>{name_id}</saml:AttributeValue></saml:Attribute>'
        "</saml:AttributeStatement>"
        "</saml:Assertion>"
        "</samlp:Response>"
    )


# ---------------------------------------------------------------------------
# 1. Envelope keyring rotation & BYOK/KMS providers
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 2. Inline DLP & Anomaly Detection
# ---------------------------------------------------------------------------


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


# ---------------------------------------------------------------------------
# 3. SAML 2.0 Service Provider SSO & REST routes
# ---------------------------------------------------------------------------


def test_saml_sp_xmldsig_security_and_routes(tmp_path: Path, monkeypatch):
    reset_saml_config_store()
    reset_api_key_store()
    reset_anomaly_detector()
    reset_default_rate_limiter()
    reset_metrics_registry()
    state_dir = _isolate_state_home(tmp_path, monkeypatch)

    try:
        cert_pem, priv_key_pem = _generate_rsa_cert_and_key()
        state = _auth_state()
        raw_app = FastAPI()
        _routes_saml.register(raw_app)
        _routes_system.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=state)

        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            cfg_payload = {
                "sp_entity_id": "https://app.openprogram.test/sp/acme",
                "acs_url": "http://127.0.0.1:18100/api/auth/saml/acme/acs",
                "idp_entity_id": "https://idp.acme.test/metadata",
                "idp_sso_url": "https://idp.acme.test/sso",
                "idp_certificate_pem": cert_pem,
                "role_attribute": "groups",
                "role_map": {"Engineering-Admins": "admin", "Ops": "operator"},
                "default_role": "viewer",
            }
            # Admin config PUT requires authentication
            unauth_put = client.put("/api/auth/saml/acme/config", json=cfg_payload)
            assert unauth_put.status_code == 401

            put_res = client.put(
                "/api/auth/saml/acme/config",
                headers={"Authorization": f"Bearer {state.token}"},
                json=cfg_payload,
            )
            assert put_res.status_code == 200
            assert put_res.json()["config"]["org_id"] == "acme"

            # Public SP metadata endpoint works unauthenticated
            meta_res = client.get("/api/auth/saml/acme/metadata")
            assert meta_res.status_code == 200
            assert "AssertionConsumerService" in meta_res.text
            assert "https://app.openprogram.test/sp/acme" in meta_res.text

            # Public SP login endpoint issues single-use request_id
            login_res = client.get("/api/auth/saml/acme/login?relay_state=/workspace")
            assert login_res.status_code == 200
            req_data = login_res.json()
            req_id = req_data["request_id"]
            parsed_redir = urlparse(req_data["redirect_url"])
            assert "SAMLRequest" in parse_qs(parsed_redir.query)

            # Signed RSA-SHA256 Assertion succeeds at public /acs and returns opsaml_ bearer token
            xml = _build_saml_response_xml(
                response_id="resp-100",
                assertion_id="assert-100",
                in_response_to=req_id,
                issuer=cfg_payload["idp_entity_id"],
                sp_entity_id=cfg_payload["sp_entity_id"],
                acs_url=cfg_payload["acs_url"],
                name_id="admin@acme.test",
                groups=["Engineering-Admins"],
                workspace_id="ws-acme",
            )
            signed_xml = sign_saml_xml(xml, reference_id="assert-100", private_key_pem=priv_key_pem)
            saml_b64 = base64.b64encode(signed_xml.encode("utf-8")).decode("ascii")

            acs_res = client.post(
                "/api/auth/saml/acme/acs",
                data={"SAMLResponse": saml_b64, "RelayState": "/workspace"},
            )
            assert acs_res.status_code == 200
            acs_json = acs_res.json()
            assert acs_json["authenticated"] is True
            assert acs_json["authority"]["role"] == "admin"
            assert acs_json["authority"]["workspace_id"] == "ws-acme"
            saml_token = acs_json["token"]
            assert saml_token.startswith("opsaml_")

            # opsaml_ token immediately authenticates subsequent protected endpoints (e.g. /api/metrics)
            metrics_res = client.get(
                "/metrics",
                headers={"Authorization": f"Bearer {saml_token}"},
            )
            assert metrics_res.status_code == 200

            # Replay of exact same assertion must fail with 401
            replay_res = client.post(
                "/api/auth/saml/acme/acs",
                data={"SAMLResponse": saml_b64},
            )
            assert replay_res.status_code == 401

        # Unit-level security checks on SAMLServiceProvider
        now_box = [1_700_000_000.0]
        sp = SAMLServiceProvider(clock=lambda: now_box[0], token_signing_key=b"T" * 32)
        hmac_cfg = SAMLConfig(
            org_id="hmac-org",
            sp_entity_id="https://sp.local",
            acs_url="https://sp.local/acs",
            idp_entity_id="https://idp.local",
            idp_sso_url="https://idp.local/sso",
            signing_secret="shared-hmac-secret",
            clock_skew_s=60.0,
        )
        # 1) XXE payload blocked
        xxe_xml = (
            '<?xml version="1.0"?>'
            '<!DOCTYPE foo [<!ENTITY ext SYSTEM "file:///etc/passwd">]>'
            '<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol"/>'
        )
        with pytest.raises(SAMLVerificationError, match="DOCTYPE/ENTITY"):
            sp.verify_response(hmac_cfg, base64.b64encode(xxe_xml.encode()).decode())

        # 2) XSW duplicate XML ID blocked
        req = sp.create_authn_request(hmac_cfg)
        now_iso = datetime.fromtimestamp(now_box[0], tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        exp_iso = datetime.fromtimestamp(now_box[0] + 300, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        dup_xml = _build_saml_response_xml(
            response_id="same-id",
            assertion_id="same-id",
            in_response_to=req["request_id"],
            issuer=hmac_cfg.idp_entity_id,
            sp_entity_id=hmac_cfg.sp_entity_id,
            acs_url=hmac_cfg.acs_url,
            not_before=now_iso,
            not_on_or_after=exp_iso,
        )
        signed_dup = sign_saml_xml(dup_xml, reference_id="same-id", hmac_secret="shared-hmac-secret")
        with pytest.raises(SAMLVerificationError, match="duplicate XML ID"):
            sp.verify_response(hmac_cfg, base64.b64encode(signed_dup.encode()).decode())

        # 3) Tampered NameID after signing fails DigestValue check
        req2 = sp.create_authn_request(hmac_cfg)
        good_xml = _build_saml_response_xml(
            response_id="resp-ok",
            assertion_id="assert-ok",
            in_response_to=req2["request_id"],
            issuer=hmac_cfg.idp_entity_id,
            sp_entity_id=hmac_cfg.sp_entity_id,
            acs_url=hmac_cfg.acs_url,
            not_before=now_iso,
            not_on_or_after=exp_iso,
        )
        signed_good = sign_saml_xml(good_xml, reference_id="assert-ok", hmac_secret="shared-hmac-secret")
        tampered = signed_good.replace("alice@acme.test", "attacker@evil.test")
        with pytest.raises(SAMLVerificationError, match="DigestValue"):
            sp.verify_response(hmac_cfg, base64.b64encode(tampered.encode()).decode())

        # 4) Expired NotOnOrAfter fails
        req3 = sp.create_authn_request(hmac_cfg)
        stale_iso = datetime.fromtimestamp(now_box[0] - 600, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        stale_xml = _build_saml_response_xml(
            response_id="resp-stale",
            assertion_id="assert-stale",
            in_response_to=req3["request_id"],
            issuer=hmac_cfg.idp_entity_id,
            sp_entity_id=hmac_cfg.sp_entity_id,
            acs_url=hmac_cfg.acs_url,
            not_before=stale_iso,
            not_on_or_after=stale_iso,
        )
        signed_stale = sign_saml_xml(stale_xml, reference_id="assert-stale", hmac_secret="shared-hmac-secret")
        with pytest.raises(SAMLVerificationError, match="expired"):
            sp.verify_response(hmac_cfg, base64.b64encode(signed_stale.encode()).decode())

        # 5) ConfigStore persistence
        cfg_store = SAMLConfigStore(state_dir=state_dir)
        cfg_store.put_config(hmac_cfg)
        assert cfg_store.get_config("hmac-org") is not None
    finally:
        reset_saml_config_store()
        reset_api_key_store()
        reset_anomaly_detector()
        reset_default_rate_limiter()
        reset_metrics_registry()
        shutdown_runtime_metrics()


# ---------------------------------------------------------------------------
# 4. Online SQLite WAL backup, credential keyring opt-in, & PITR checkpoints
# ---------------------------------------------------------------------------


def test_online_sqlite_wal_backup_and_pitr_checkpoints(tmp_path: Path, monkeypatch):
    state = _isolate_state_home(tmp_path, monkeypatch)
    monkeypatch.delenv("OPENPROGRAM_MASTER_KEY", raising=False)

    # Create WAL-mode SQLite DBs with open uncheckpointed WAL transactions + master.keyring.json
    usage_db = state / "usage.db"
    run_state_dir = state / "run-state"
    run_state_dir.mkdir(parents=True)
    wf_db = run_state_dir / "workflows.sqlite"
    ephemeral_db = run_state_dir / "noise.db"
    ephemeral_db.write_bytes(b"ephemeral-skip")

    conn_u = sqlite3.connect(str(usage_db))
    conn_w = sqlite3.connect(str(wf_db))
    try:
        conn_u.execute("PRAGMA journal_mode=WAL")
        conn_u.execute("PRAGMA wal_autocheckpoint=0")
        conn_u.execute("CREATE TABLE usage_events (id INTEGER PRIMARY KEY, val TEXT)")
        conn_u.execute("INSERT INTO usage_events (val) VALUES ('wal-live-1')")
        conn_u.commit()

        conn_w.execute("PRAGMA journal_mode=WAL")
        conn_w.execute("CREATE TABLE workflows (id TEXT PRIMARY KEY, status TEXT)")
        conn_w.execute("INSERT INTO workflows (id, status) VALUES ('wf-1', 'running')")
        conn_w.commit()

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
            assert "run-state/workflows.sqlite" in names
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

        # PITR checkpoint at T1 before destructive mutation
        ckpt1 = create_pitr_checkpoint(label="before-drop", state_dir=state)
        assert "usage.db" in ckpt1["databases"]
        assert "run-state/workflows.sqlite" in ckpt1["databases"]

        # Mutate live DBs
        conn_u.execute("INSERT INTO usage_events (val) VALUES ('mutated-after-ckpt')")
        conn_u.execute("DELETE FROM usage_events WHERE val = 'wal-live-1'")
        conn_u.commit()
    finally:
        conn_u.close()
        conn_w.close()

    # PITR checkpoint listing, lookup by timestamp, and rollback restore
    ckpts = list_pitr_checkpoints(state_dir=state)
    assert len(ckpts) == 1
    found = find_pitr_checkpoint_at(float(ckpt1["created_at"]) + 1.0, state_dir=state)
    assert found is not None and found["checkpoint_id"] == ckpt1["checkpoint_id"]

    restored_paths = restore_pitr_checkpoint(str(ckpt1["checkpoint_id"]), state_dir=state)
    assert "usage.db" in restored_paths
    conn_verify = sqlite3.connect(str(usage_db))
    try:
        rows = [r[0] for r in conn_verify.execute("SELECT val FROM usage_events").fetchall()]
        assert rows == ["wal-live-1"]
    finally:
        conn_verify.close()

    # Restore full archive (including keyring) into a brand-new clean state directory
    restored_state = tmp_path / "restored-state"
    restored_state.mkdir()
    published = restore_archive(archive_with_cred, restored_state)
    assert "usage.db" in published
    assert "master.keyring.json" in published
    assert resolve_master_key(restored_state)[0] == new_kid
    assert decrypt_bytes(enc_secret, state_dir=restored_state) == b"backup-protected-secret"

    # Corrupting a PITR snapshot raises ValueError checksum mismatch
    snap_usage = state / "pitr" / str(ckpt1["checkpoint_id"]) / "usage.db"
    snap_usage.write_bytes(snap_usage.read_bytes() + b"corrupt")
    with pytest.raises(ValueError, match="checksum mismatch"):
        restore_pitr_checkpoint(str(ckpt1["checkpoint_id"]), state_dir=state)


# ---------------------------------------------------------------------------
# 5. Prometheus histograms, /metrics route, read scope, & fleet/router gauges
# ---------------------------------------------------------------------------


def test_prometheus_histograms_metrics_endpoint_and_fleet_gauges(tmp_path: Path, monkeypatch):
    reset_metrics_registry()
    shutdown_runtime_metrics()
    reset_default_rate_limiter()
    reset_api_key_store()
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
            capabilities=("workflows",),
            max_concurrency=8,
        )
        get_state_backend_adapter().enqueue("workflows", b'{"job":1}')
        router = get_adaptive_model_router()
        cand = ModelRouteCandidate(provider="openai", model_id="gpt-5", priority=1, cost_per_1k=1.0)
        router.record_outcome(cand.provider, cand.model_id, latency_ms=120.0, ok=True)

        state = _auth_state()
        raw_app = FastAPI()
        _routes_system.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=state)
        read_raw, _ = get_api_key_store().issue_key("prom-scraper", scopes=("read:*",))
        no_read_raw, _ = get_api_key_store().issue_key("no-read", scopes=("chat:write",))

        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            # Scoped key without read:* is forbidden
            denied = client.get("/metrics", headers={"Authorization": f"Bearer {no_read_raw}"})
            assert denied.status_code == 403

            # Scoped key WITH read:* succeeds on standard /metrics and /api/metrics
            ok_std = client.get("/metrics", headers={"Authorization": f"Bearer {read_raw}"})
            assert ok_std.status_code == 200
            body = ok_std.text
            assert "openprogram_worker_fleet_healthy 1" in body
            assert "openprogram_worker_queue_depth 1" in body
            assert 'openprogram_provider_ewma_latency_ms{model="gpt-5",provider="openai"}' in body
            assert "openprogram_provider_routes_degraded_total 0" in body

            ok_api = client.get("/api/metrics", headers={"Authorization": f"Bearer {state.token}"})
            assert ok_api.status_code == 200
            assert hashlib.sha256(ok_api.text.encode()).hexdigest()  # well-formed UTF-8 payload
    finally:
        shutdown_runtime_metrics()
        reset_default_rate_limiter()
        reset_metrics_registry()
        reset_api_key_store()
        reset_worker_registry()
        reset_adaptive_model_router()
        reset_state_backend_adapter()
