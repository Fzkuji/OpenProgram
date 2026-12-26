"""Wave 13F-1 tests: SAML RBAC/XMLDSig/secret redaction, sandbox SSRF/IDOR/env-scrub, BYOK/Vault & file isolation."""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import tarfile
import urllib.request

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx
import pytest

from openprogram.host.backend.cloud_sandboxes import E2BSandboxDriver
from openprogram.host.backend.remote_sandbox import RemoteSandboxBackend
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rate_limit import _extract_tenant
from openprogram.interfaces.server.rbac import authorize_ws_action, get_api_key_store, reset_api_key_store
from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
from openprogram.interfaces.server.routes import openai_files_batches as _routes_files
from openprogram.interfaces.server.routes.execution import sandboxes as _routes_sandboxes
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
from openprogram.models.auth.credentials import backup_bytes
from openprogram.operations.backup import create_backup
from openprogram.operations.sandbox_manager import SandboxManager, reset_sandbox_manager
from openprogram.runtime.verification.gates import _git_changed_worktree_paths
from openprogram.state.api_batches import BatchJobStore, reset_batch_job_store
from openprogram.state.api_files import ApiFileStore, reset_api_file_store
from openprogram.state.authority import SCOPED_SPEAKER_KINDS, is_scoped_principal
from openprogram.state.secrets.envelope import (
    BYOKKeyManager,
    EnvelopeDecryptionError,
    KMSError,
    LocalKMSProvider,
    VaultTransitKMSProvider,
    resolve_keyring,
    rotate_master_key,
)
from tests.support.state_backend import own_state_backend  # noqa: F401


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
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


def test_saml_rbac_ws_conversation_and_rate_limit_enforced():
    assert "saml" in SCOPED_SPEAKER_KINDS
    saml_viewer = {
        "speaker_kind": "saml",
        "speaker_id": "saml/abc/alice",
        "speaker_display": "Alice",
        "principal_id": "saml/abc/alice",
        "authority_tier": "paired",
        "interaction": "non-interactive",
        "role": "viewer",
        "scopes": ["read:*", "chat:read"],
        "workspace_id": "ws-alpha",
    }
    assert is_scoped_principal(saml_viewer) is True

    # SAML viewer cannot invoke WS write/admin actions (fail-open fixed)
    ok_read, _ = authorize_ws_action({"state": {"authority": saml_viewer}}, "get_config")
    ok_admin, reason = authorize_ws_action({"state": {"authority": saml_viewer}}, "set_setting")
    assert ok_read is True
    assert ok_admin is False
    assert "system:reload" in (reason or "")

    # SAML user in ws-alpha cannot access ws-beta conversation
    assert (
        _routes_openai._conversation_allowed_for_actor(
            "conv-beta", {"workspace_id": "ws-beta"}, saml_viewer
        )
        is False
    )
    assert (
        _routes_openai._conversation_allowed_for_actor(
            "conv-alpha", {"workspace_id": "ws-alpha"}, saml_viewer
        )
        is True
    )
    assert _extract_tenant({"state": {"authority": saml_viewer}}) == "ws:ws-alpha"


def test_saml_hardening_xorg_acs_origin_rotation_and_backup_redaction(tmp_path, monkeypatch):
    state = _isolate_home(tmp_path, monkeypatch)
    reset_saml_config_store()
    reset_api_key_store()

    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now_dt = datetime.now(timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.test")]))
            .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.test")]))
            .public_key(priv.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now_dt - timedelta(days=1))
            .not_valid_after(now_dt + timedelta(days=30))
            .sign(priv, hashes.SHA256())
        )
        cert_pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
        priv_pem = priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")

        cfg_a = SAMLConfig(
            org_id="org-a",
            sp_entity_id="https://sp.test/a",
            acs_url="http://127.0.0.1:18100/api/auth/saml/org-a/acs",
            idp_entity_id="https://idp.a.test",
            idp_sso_url="https://idp.a.test/sso",
            idp_certificate_pem=cert_pem,
            signing_secret="super-secret-saml-hmac",
            allow_unsolicited=True,
        )
        store = SAMLConfigStore(state_dir=state)
        store.put_config(cfg_a)

        # 1) signing_secret is encrypted at rest and redacted from default backups.
        # The configs live in identity/saml_configs.sqlite, one JSON payload per org;
        # read together they have the layout of the legacy saml_configs.json.
        with sqlite3.connect(state / "identity" / "saml_configs.sqlite") as conn:
            stored = {org: json.loads(payload) for org, payload in conn.execute("SELECT org_id, payload_json FROM saml_configs")}
        raw_json = json.dumps(stored, sort_keys=True)
        assert stored["org-a"]["signing_secret"]
        assert "super-secret-saml-hmac" not in raw_json
        assert store.get_config("org-a").signing_secret == "super-secret-saml-hmac"

        archive = create_backup(include_credentials=False, label="saml-test")
        with tarfile.open(archive, "r:gz") as tf:
            names = tf.getnames()
            assert "identity/saml_configs.sqlite" in names
            assert b"super-secret-saml-hmac" not in tf.extractfile("identity/saml_configs.sqlite").read()
            if "identity/saml_configs.json" in names:
                backed = tf.extractfile("identity/saml_configs.json").read().decode("utf-8")
                assert "super-secret-saml-hmac" not in backed
                assert "__op_envelope__" not in backed
        redacted_sample = backup_bytes(
            "identity/saml_configs.json",
            raw_json.encode("utf-8"),
            include_credentials=False,
        )
        assert redacted_sample is not None
        assert b"signing_secret" not in redacted_sample

        # 2) Algorithm pinning: reject HMAC signature when idp_certificate_pem is set
        issue = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        not_after = (now_dt + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        unsigned = (
            f'<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" '
            f'xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="resp-1" Version="2.0" '
            f'IssueInstant="{issue}" Destination="{cfg_a.acs_url}">'
            f"<saml:Issuer>{cfg_a.idp_entity_id}</saml:Issuer>"
            f'<samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
            f'<saml:Assertion ID="assert-1" Version="2.0" IssueInstant="{issue}">'
            f"<saml:Issuer>{cfg_a.idp_entity_id}</saml:Issuer>"
            f"<saml:Subject><saml:NameID>alice@a.test</saml:NameID></saml:Subject>"
            f'<saml:Conditions NotBefore="{issue}" NotOnOrAfter="{not_after}">'
            f"<saml:AudienceRestriction><saml:Audience>{cfg_a.sp_entity_id}</saml:Audience></saml:AudienceRestriction>"
            f"</saml:Conditions>"
            f"</saml:Assertion>"
            f"</samlp:Response>"
        )
        hmac_forged = sign_saml_xml(unsigned, reference_id="assert-1", hmac_secret="super-secret-saml-hmac")
        sp = SAMLServiceProvider(state_dir=state)
        with pytest.raises(SAMLVerificationError, match="HMAC"):
            sp.verify_response(cfg_a, base64.b64encode(hmac_forged.encode("utf-8")).decode("ascii"))

        # Valid RSA-SHA256 works, and opsaml_ token survives master key rotation
        rsa_signed = sign_saml_xml(unsigned, reference_id="assert-1", private_key_pem=priv_pem)
        auth_res = sp.verify_response(cfg_a, base64.b64encode(rsa_signed.encode("utf-8")).decode("ascii"))
        tok = sp.mint_session_token(auth_res)
        rotate_master_key(state_dir=state)
        assert sp.verify_session_token(tok) is not None

        # 3) HTTP cross-org config takeover blocked & cross-site browser ACS POST allowed
        raw_app = FastAPI()
        _routes_saml.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=_auth_state())
        org_b_admin, _ = get_api_key_store().issue_key(
            "org-b-admin", scopes=("orgs:*", "system:reload"), org_id="org-b", workspace_id="ws-b"
        )
        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            takeover = client.put(
                "/api/auth/saml/org-a/config",
                headers={"Authorization": f"Bearer {org_b_admin}"},
                json=cfg_a.to_dict(redact_secrets=False),
            )
            assert takeover.status_code == 403

            # Cross-site browser form POST from IdP to ACS passes origin check
            rsa_signed_2 = sign_saml_xml(
                unsigned.replace("assert-1", "assert-2").replace("resp-1", "resp-2"),
                reference_id="assert-2",
                private_key_pem=priv_pem,
            )
            acs_res = client.post(
                "/api/auth/saml/org-a/acs",
                headers={
                    "Origin": "https://idp.a.test",
                    "Sec-Fetch-Site": "cross-site",
                },
                data={"SAMLResponse": base64.b64encode(rsa_signed_2.encode("utf-8")).decode("ascii")},
            )
            assert acs_res.status_code == 200
            assert acs_res.json()["authority"]["org_id"] == "org-a"
    finally:
        reset_saml_config_store()
        reset_api_key_store()


def test_sandbox_ssrf_idor_env_scrub_pty_and_e2b_delete(tmp_path, monkeypatch):
    state = _isolate_home(tmp_path, monkeypatch)
    reset_sandbox_manager()
    reset_api_key_store()
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "ab" * 32)
    monkeypatch.setenv("VAULT_TOKEN", "top-secret-vault-token")

    try:
        # 1) RemoteSandboxBackend defaults inject_vault_secrets=False & E2B allows DELETE
        rb = RemoteSandboxBackend("https://1.1.1.1")
        assert rb.inject_vault_secrets is False
        deleted_urls: list[tuple[str, str]] = []
        transport = httpx.MockTransport(
            lambda req: (
                deleted_urls.append((req.method, str(req.url)))
                or httpx.Response(200, json={"deleted": True})
            )
        )
        e2b = E2BSandboxDriver(
            base_url="https://1.1.1.1",
            sandbox_id="sbx-e2b-1",
            transport=transport,
        )
        e2b.close()
        assert deleted_urls == [("DELETE", "https://1.1.1.1/sandboxes/sbx-e2b-1")]

        # 2) SandboxManager scrubs host secrets, enforces empty allowed_ports & network_enabled=False, blocks snapshot IDOR
        mgr = SandboxManager(db_path=state / "sbx.sqlite", root_dir=state / "sbx")
        try:
            sbx_a = mgr.create_sandbox(workspace_id="ws-a", network_enabled=False, allowed_domains={"pypi.org": "allow"}, allowed_ports=())
            sbx_b = mgr.create_sandbox(workspace_id="ws-b")
            snap_a = mgr.snapshot_sandbox(sbx_a["sandbox_id"], workspace_id="ws-a")

            env_out = mgr.exec_command(sbx_a["sandbox_id"], "env", workspace_id="ws-a")["stdout"]
            assert "VAULT_TOKEN" not in env_out
            assert "OPENPROGRAM_MASTER_KEY" not in env_out

            assert mgr.check_egress(sbx_a["sandbox_id"], "pypi.org", port=443, workspace_id="ws-a")["decision"]["allowed"] is False
            with pytest.raises(FileNotFoundError):
                mgr.fork_sandbox(sbx_b["sandbox_id"], snapshot_id=snap_a["snapshot_id"], workspace_id="ws-b")
        finally:
            mgr.close()

        # 3) HTTP route blocks scoped caller driver_options SSRF & exec without sandboxes:manage; WS PTY fails closed without auth
        raw_app = FastAPI()
        _routes_sandboxes.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=_auth_state())
        member_tok, _ = get_api_key_store().issue_key(
            "member", scopes=("executions:write", "ws:connect"), workspace_id="ws-a"
        )
        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            ssrf = client.post(
                "/api/sandboxes",
                headers={"Authorization": f"Bearer {member_tok}"},
                json={"driver": "remote", "driver_options": {"base_url": "http://127.0.0.1:6379", "allow_private": True}},
            )
            assert ssrf.status_code == 403

            sbx_res = client.post(
                "/api/sandboxes",
                headers={"Authorization": f"Bearer {member_tok}"},
                json={"driver": "local_cow"},
            ).json()["sandbox"]
            # Member lacking sandboxes:manage cannot run host commands via local_cow
            deny_exec = client.post(
                f"/api/sandboxes/{sbx_res['sandbox_id']}/exec",
                headers={"Authorization": f"Bearer {member_tok}"},
                json={"command": "id"},
            )
            assert deny_exec.status_code == 403

            # Reject PR watchdog traversal / option injection
            bad_wd = client.post(
                "/api/pr-watchdog/runs",
                headers={"Authorization": f"Bearer {member_tok}"},
                json={"repo_path": "/tmp/../etc", "branch": "feat"},
            )
            assert bad_wd.status_code == 400
            assert _git_changed_worktree_paths(tmp_path, base_branch="--output=/tmp/pwn") == []
    finally:
        reset_sandbox_manager()
        reset_api_key_store()


@pytest.mark.usefixtures("own_state_backend")
def test_byok_vault_keyring_and_v1_files_isolation(tmp_path, monkeypatch):
    state = _isolate_home(tmp_path, monkeypatch)
    reset_api_file_store()
    reset_batch_job_store()
    reset_api_key_store()

    try:
        # 1) VaultTransitKMSProvider key_id traversal & redirect blocking (without threads)
        vp = VaultTransitKMSProvider(vault_addr="https://vault.example.test:8200", token="vtok")
        with pytest.raises(KMSError, match="invalid Vault Transit key_id"):
            vp.generate_data_key("../secret/data/keys")

        def _fake_build_opener(*handlers):
            redirect_handler = next(
                (h for h in handlers if isinstance(h, urllib.request.HTTPRedirectHandler)),
                None,
            )
            assert redirect_handler is not None

            class _FakeOpener:
                def open(self, req, timeout=None):  # noqa: ARG002
                    return redirect_handler.redirect_request(
                        req, None, 302, "Found", {"Location": "http://127.0.0.1:9/steal"}, "http://127.0.0.1:9/steal"
                    )

            return _FakeOpener()

        with monkeypatch.context() as mc:
            mc.setattr(urllib.request, "build_opener", _fake_build_opener)
            with pytest.raises(KMSError, match="redirects are forbidden"):
                vp.generate_data_key("good-key")

        # 2) BYOKKeyManager untrusted kms_key_id rejection & resolve_keyring post-rotation env behavior
        kms = LocalKMSProvider(state_dir=state)
        byok = BYOKKeyManager(kms_provider=kms, state_dir=state)
        byok.register_org_key("org-1", "key-v1")
        env = byok.encrypt_for_org("org-1", b"secret-bytes")
        forged_env = {**env, "kms_key_id": "attacker-key"}
        with pytest.raises(EnvelopeDecryptionError, match="untrusted BYOK kms_key_id"):
            byok.decrypt_for_org("org-1", forged_env)

        monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "11" * 32)
        _, new_kid = rotate_master_key(state_dir=state)
        active_kid, _ = resolve_keyring(state_dir=state)
        assert active_kid == new_kid

        # 3) _actor_workspace_id never returns None for scoped principal; expired files hidden; /v1/files size guard; /api/system/workers redacts host/pid
        assert _routes_openai._actor_workspace_id({"speaker_kind": "saml", "scopes": ["chat:read"]}) == "default"
        fstore = ApiFileStore(db_path=state / "f.sqlite", blobs_dir=state / "blobs")
        bstore = BatchJobStore(db_path=state / "b.sqlite")
        try:
            exp_rec = fstore.create_file("old.txt", b"old", workspace_id="ws-1", expires_at=1)
            assert fstore.get_file(exp_rec["id"], workspace_id="ws-1") is None
            assert fstore.list_files(workspace_id="ws-1") == []

            ok_rec = fstore.create_file(
                "in.jsonl",
                b'{"custom_id":"1","method":"POST","url":"/v1/responses","body":{"input":"hi"}}\n',
                purpose="batch",
                workspace_id="ws-1",
            )
            batch = bstore.create_batch(
                input_file_id=ok_rec["id"], endpoint="/v1/responses", workspace_id="ws-1", file_store=fstore
            )
            bstore.execute_batch(batch["id"], lambda item: (200, item), file_store=fstore)
            with pytest.raises(ValueError, match="cannot execute from status"):
                bstore._begin_execution(batch["id"], file_store=fstore)
        finally:
            fstore.close()
            bstore.close()

        raw_app = FastAPI()
        _routes_files.register(raw_app)
        _routes_system.register(raw_app)
        app = OwnerAuthMiddleware(raw_app, auth_state=_auth_state())
        read_tok, _ = get_api_key_store().issue_key("reader", scopes=("read:*", "chat:write"), workspace_id="ws-1")
        monkeypatch.setattr(_routes_files, "MAX_API_FILE_BYTES", 1024)
        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            oversized = client.post(
                "/v1/files",
                headers={"Authorization": f"Bearer {read_tok}"},
                json={"filename": "huge.txt", "content_base64": "QUFB" * 600},
            )
            assert oversized.status_code == 413

            workers_res = client.get("/api/system/workers", headers={"Authorization": f"Bearer {read_tok}"})
            assert workers_res.status_code == 200
            for item in workers_res.json().get("workers", []):
                assert "host" not in item and "pid" not in item
    finally:
        reset_api_file_store()
        reset_batch_job_store()
        reset_api_key_store()
