"""Wave 11B tests: OIDC/JWKS, Org/Workspace/Project + SCIM, AES-GCM SecretVault, Egress Proxy, WarmPool & SQLite APIKeyStore."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import sqlite3
import subprocess
import time
import urllib.parse

from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
import httpx
import jwt
from jwt.algorithms import RSAAlgorithm
import pytest

from openprogram.host.backend import SHELLS, backend_for
from openprogram.host.backend.base import RunResult
from openprogram.host.backend.docker import (
    DockerBackend,
    get_docker_warm_pool,
    reset_docker_warm_pool,
)
from openprogram.host.backend.remote_sandbox import RemoteSandboxBackend
from openprogram.host.sandbox.network_policy import parse_domains
from openprogram.host.sandbox.network_runner import ManagedEgressProxy
from openprogram.interfaces.server.oidc import (
    OIDCConfig,
    OIDCVerificationError,
    OIDCVerifier,
    configure_oidc_verifier,
    reset_oidc_verifier,
)
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rbac import (
    APIKeyStore,
    get_api_key_store,
    reset_api_key_store,
)
from openprogram.interfaces.server.routes.identity import orgs as orgs_routes
from openprogram.interfaces.server.routes.identity import secrets as secrets_routes
from openprogram.operations.privacy import purge_tenant_workspace_data
from openprogram.state.org_hierarchy import (
    PolicySpec,
    reset_org_hierarchy_store,
)
from openprogram.state.secret_removal import (
    active_secret_redaction_scope,
    remove_secret_values,
    remove_secrets,
)
from openprogram.state.secret_vault import (
    SecretVaultStore,
    get_secret_vault,
    reset_secret_vault,
)


def _generate_rsa_jwk(kid: str = "k-test-1"):
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_jwk = json.loads(RSAAlgorithm.to_jwk(priv.public_key()))
    pub_jwk["kid"] = kid
    pub_jwk["use"] = "sig"
    pub_jwk["alg"] = "RS256"
    return priv, {"keys": [pub_jwk]}


def test_secret_vault_encryption_precedence_and_runtime_redaction(tmp_path, monkeypatch) -> None:
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(sd))
    monkeypatch.setenv("OPENPROGRAM_ENCRYPT_SECRETS", "1")
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "m" * 32)
    reset_secret_vault()
    try:
        vault = get_secret_vault()
        meta_org = vault.set_secret("org", "org-1", "shared_key", "org-secret-9999", env_name="API_SECRET")
        meta_ws = vault.set_secret("workspace", "ws-1", "shared_key", "ws-secret-8888", env_name="API_SECRET")
        meta_proj = vault.set_secret("project", "proj-1", "proj_only", "proj-secret-7777", env_name="PROJ_SECRET")
        assert meta_org.env_name == "API_SECRET" and meta_ws.env_name == "API_SECRET" and meta_proj.env_name == "PROJ_SECRET"

        # Plaintext NEVER stored in SQLite bytes
        raw_db_bytes = (sd / "secrets" / "secrets.db").read_bytes()
        assert b"org-secret-9999" not in raw_db_bytes
        assert b"ws-secret-8888" not in raw_db_bytes
        assert b"proj-secret-7777" not in raw_db_bytes

        # Metadata listing never reveals secret value
        listed = vault.list_secrets()
        assert len(listed) == 3
        for item in listed:
            d = item.to_dict()
            assert "value" not in d and "cipher_json" not in d

        # Precedence: workspace overrides org, project adds proj_only
        resolved = vault.resolve_env(org_id="org-1", workspace_id="ws-1", project_id="proj-1")
        assert resolved == {
            "API_SECRET": "ws-secret-8888",
            "PROJ_SECRET": "proj-secret-7777",
        }

        # Runtime active_secret_redaction_scope scrubs injected arbitrary plaintexts everywhere
        with active_secret_redaction_scope(resolved):
            scrubbed_text = remove_secrets("leaked ws-secret-8888 and proj-secret-7777 in stdout")
            scrubbed_obj = remove_secret_values({"out": "header ws-secret-8888 tail"})
        assert "ws-secret-8888" not in scrubbed_text and "proj-secret-7777" not in scrubbed_text
        assert "ws-secret-8888" not in scrubbed_obj["out"]

        # Outside scope, normal text is untouched
        assert "ws-secret-8888" in remove_secrets("leaked ws-secret-8888")
        assert isinstance(vault, SecretVaultStore)
    finally:
        reset_secret_vault()


def test_managed_egress_proxy_warm_pool_docker_and_remote_shells(tmp_path, monkeypatch) -> None:
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(sd))
    reset_secret_vault()
    reset_docker_warm_pool()
    dk: DockerBackend | None = None
    proxy: ManagedEgressProxy | None = None
    try:
        # 1. ManagedEgressProxy binds loopback, enforces auth (407) and domain allowlist (403)
        domains = parse_domains({"example.com": "allow"})
        proxy = ManagedEgressProxy(domains, bind_host="127.0.0.1", advertise_host="127.0.0.1")
        proxy_url = proxy.start()
        assert proxy.running is True
        parsed = urllib.parse.urlsplit(proxy_url)
        assert parsed.hostname == "127.0.0.1" and parsed.port and parsed.port > 0

        async def _probe_proxy():
            reader, writer = await asyncio.open_connection("127.0.0.1", parsed.port)
            writer.write(b"CONNECT evil.example.net:443 HTTP/1.1\r\nHost: evil.example.net:443\r\n\r\n")
            await writer.drain()
            line = await reader.readline()
            writer.close()
            await writer.wait_closed()
            assert b"407" in line

            import base64

            creds = base64.b64encode(f"{parsed.username}:{parsed.password}".encode()).decode()
            r2, w2 = await asyncio.open_connection("127.0.0.1", parsed.port)
            w2.write(
                f"CONNECT blocked-domain.invalid:443 HTTP/1.1\r\n"
                f"Host: blocked-domain.invalid:443\r\nProxy-Authorization: Basic {creds}\r\n\r\n".encode()
            )
            await w2.drain()
            line2 = await r2.readline()
            w2.close()
            await w2.wait_closed()
            assert b"403" in line2

        asyncio.run(_probe_proxy())
        proxy.stop()
        assert proxy.running is False
        proxy = None

        # 2. DockerBackend auto-spawns ManagedEgressProxy, partitions warm pool by workspace, & scrubs vault secrets
        vault = get_secret_vault()
        vault.set_secret("workspace", "ws-a", "stripe_key", "custom-super-secret-xyz", env_name="STRIPE_SECRET")

        dk_a = DockerBackend(
            image="ubuntu:24.04",
            workspace_id="ws-a",
            allowed_domains={"api.openai.com": "allow"},
            proxy_bind_host="127.0.0.1",
            proxy_advertise_host="127.0.0.1",
        )
        dk_b = DockerBackend(
            image="ubuntu:24.04",
            workspace_id="ws-b",
            allowed_domains={"api.openai.com": "allow"},
            proxy_bind_host="127.0.0.1",
            proxy_advertise_host="127.0.0.1",
        )
        dk = dk_a
        assert dk_a.warm_pool_profile_key != dk_b.warm_pool_profile_key

        monkeypatch.setenv("OPENPROGRAM_DOCKER_WARM_POOL_SIZE", "4")
        pool = get_docker_warm_pool()
        assert pool.release(dk_a.warm_pool_profile_key, "warm-cid-a", destroyer=lambda _ids: None) is True
        assert pool.acquire(dk_b.warm_pool_profile_key, destroyer=lambda _ids: None) is None
        assert pool.acquire(dk_a.warm_pool_profile_key, destroyer=lambda _ids: None) == "warm-cid-a"

        captured_env: dict[str, str] = {}
        captured_argv: list[str] = []

        def fake_subprocess_run(argv, **kwargs):
            captured_argv[:] = list(argv)
            if kwargs.get("env"):
                captured_env.update(kwargs["env"])
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout="result=custom-super-secret-xyz",
                stderr="",
            )

        monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
        res = dk_a.run("echo test", timeout=10.0)
        assert isinstance(res, RunResult)
        assert dk_a.egress_proxy_url is not None and dk_a.egress_proxy_url.startswith("http://openprogram:")
        assert f"HTTP_PROXY={dk_a.egress_proxy_url}" in captured_argv
        assert captured_env.get("STRIPE_SECRET") == "custom-super-secret-xyz"
        assert "STRIPE_SECRET" in captured_argv
        assert "custom-super-secret-xyz" not in " ".join(captured_argv)  # secret value never in argv!
        assert "custom-super-secret-xyz" not in res.stdout  # secret never leaked back to LLM!
        dk_a.close()
        dk = None

        # 3. SHELLS["remote_sandbox"] & _docker_backend forward connection options + RemoteSandbox scrubs output
        assert "remote_sandbox" in SHELLS

        @dataclass
        class _FakeMachine:
            id: str
            method: str
            connection: dict = field(default_factory=dict)
            is_local: bool = False

        rs_machine = _FakeMachine(
            id="m-remote",
            method="remote_sandbox",
            connection={
                "base_url": "http://127.0.0.1:9999",
                "api_token": "tok-r",
                "allow_private": True,
                "workspace_id": "ws-a",
            },
        )
        rb = backend_for(rs_machine, session_id="s-1")
        assert isinstance(rb, RemoteSandboxBackend)

        seen_reqs: list[tuple[dict, dict]] = []

        def _mock_remote(req: httpx.Request) -> httpx.Response:
            seen_reqs.append((dict(req.headers), json.loads(req.content.decode("utf-8"))))
            return httpx.Response(200, json={"exit_code": 0, "stdout": "echoed custom-super-secret-xyz", "stderr": ""})

        rb._transport = httpx.MockTransport(_mock_remote)
        r_out = rb.run("env", timeout=5.0)
        assert seen_reqs[0][0]["x-openprogram-workspace"] == "ws-a"
        assert seen_reqs[0][1]["env"]["STRIPE_SECRET"] == "custom-super-secret-xyz"
        assert "custom-super-secret-xyz" not in r_out.stdout

        dk_machine = _FakeMachine(
            id="m-dk",
            method="docker",
            connection={
                "image": "python:3.12-slim",
                "memory_mb": 1024,
                "cpus": 2.0,
                "read_only": True,
                "use_warm_pool": True,
                "workspace_id": "ws-a",
                "allowed_domains": {"pypi.org": "allow"},
            },
        )
        db = backend_for(dk_machine, session_id="s-2")
        assert isinstance(db, DockerBackend)
        assert db.memory_mb == 1024 and db.read_only is True and db.use_warm_pool is True and db.workspace_id == "ws-a"
    finally:
        if dk is not None:
            dk.close()
        if proxy is not None:
            proxy.stop()
        reset_docker_warm_pool()
        reset_secret_vault()


def test_oidc_verifier_org_hierarchy_scim_secrets_routes_and_sqlite_api_keys(tmp_path, monkeypatch) -> None:
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(sd))
    reset_oidc_verifier()
    reset_org_hierarchy_store()
    reset_secret_vault()
    reset_api_key_store()
    try:
        # 1. OIDC RS256 verification (valid, expired, wrong aud, wrong iss, bad sig)
        priv, jwks = _generate_rsa_jwk("kid-1")
        other_priv, _ = _generate_rsa_jwk("kid-other")
        cfg = OIDCConfig(
            issuer="https://idp.example.com",
            audience="openprogram-api",
            jwks_data=jwks,
            role_map={"eng-admins": "admin", "eng-members": "member"},
        )
        verifier = OIDCVerifier(cfg)
        now = int(time.time())
        valid_jwt = jwt.encode(
            {
                "iss": "https://idp.example.com",
                "aud": "openprogram-api",
                "sub": "alice",
                "email": "alice@example.com",
                "groups": ["eng-members", "eng-admins"],
                "workspace_id": "ws-ent",
                "org_id": "org-ent",
                "exp": now + 300,
                "iat": now,
            },
            priv,
            algorithm="RS256",
            headers={"kid": "kid-1"},
        )
        auth = verifier.verify_jwt(valid_jwt)
        assert auth["speaker_kind"] == "oidc"
        assert auth["role"] == "admin"
        assert auth["workspace_id"] == "ws-ent"
        assert "orgs:*" in auth["scopes"] and "secrets:*" in auth["scopes"]

        for bad_tok in (
            jwt.encode(
                {"iss": "https://idp.example.com", "aud": "openprogram-api", "sub": "a", "exp": now - 120},
                priv, algorithm="RS256", headers={"kid": "kid-1"},
            ),
            jwt.encode(
                {"iss": "https://idp.example.com", "aud": "wrong-aud", "sub": "a", "exp": now + 300},
                priv, algorithm="RS256", headers={"kid": "kid-1"},
            ),
            jwt.encode(
                {"iss": "https://evil.example.com", "aud": "openprogram-api", "sub": "a", "exp": now + 300},
                priv, algorithm="RS256", headers={"kid": "kid-1"},
            ),
            jwt.encode(
                {"iss": "https://idp.example.com", "aud": "openprogram-api", "sub": "a", "exp": now + 300},
                other_priv, algorithm="RS256", headers={"kid": "kid-1"},
            ),
        ):
            with pytest.raises(OIDCVerificationError):
                verifier.verify_jwt(bad_tok)

        # 2. WAL SQLite APIKeyStore auto-migrates legacy api_keys.json & handles concurrent access
        legacy_raw_hash = "0" * 64
        (sd / "api_keys.json").write_text(
            json.dumps({
                "version": 1,
                "keys": [
                    {
                        "key_id": "key_legacy1",
                        "prefix": "abcd1234",
                        "key_hash": legacy_raw_hash,
                        "name": "migrated",
                        "principal_id": "apikey/ws-ent/key_legacy1",
                        "workspace_id": "ws-ent",
                        "role": "member",
                        "scopes": ["executions:read"],
                        "created_at": 100.0,
                    }
                ],
            }),
            encoding="utf-8",
        )
        ks = get_api_key_store()
        assert isinstance(ks, APIKeyStore)
        assert (sd / "api_keys.db").is_file()
        assert any(k.key_id == "key_legacy1" for k in ks.list_keys())

        async def _concurrent_issue_and_auth():
            issued = await asyncio.gather(
                *[asyncio.to_thread(ks.issue_key, f"k-{i}", workspace_id="ws-ent", role="member") for i in range(6)]
            )
            auths = await asyncio.gather(*[asyncio.to_thread(ks.authenticate, tok) for tok, _ in issued])
            assert all(a is not None and a["workspace_id"] == "ws-ent" for a in auths)

        asyncio.run(_concurrent_issue_and_auth())

        # 3. Full HTTP stack via OwnerAuthMiddleware + OIDC + OrgHierarchy + SCIM + SecretVault routes
        configure_oidc_verifier(cfg)
        app = FastAPI()
        orgs_routes.register(app)
        secrets_routes.register(app)
        owner_state = OwnerAuthState.from_raw_token(
            b"z" * 32,
            owner_principal_id="owner/install/0123456789abcdef",
            bind_host="127.0.0.1",
            port=18200,
            allowed_origins=["http://127.0.0.1:18200"],
        )
        wrapped = OwnerAuthMiddleware(app, auth_state=owner_state)

        async def _exercise_api():
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=wrapped),
                base_url="http://127.0.0.1:18200",
                headers={"Authorization": f"Bearer {valid_jwt}"},
            ) as c:
                r1 = await c.post(
                    "/api/orgs",
                    json={
                        "org_id": "org-ent",
                        "name": "Acme Corp",
                        "policy": {
                            "model_allowlist": ["claude-sonnet-4", "gpt-4o"],
                            "spend_cap_usd": 500.0,
                            "egress_allowed_domains": ["github.com", "pypi.org"],
                            "audit_retention_lock_days": 30,
                            "permission_preset": "full",
                        },
                    },
                )
                assert r1.status_code == 201
                r2 = await c.post(
                    "/api/orgs/org-ent/workspaces",
                    json={
                        "workspace_id": "ws-ent",
                        "name": "Engineering",
                        "policy": {
                            "model_allowlist": ["claude-sonnet-4"],
                            "spend_cap_usd": 200.0,
                            "egress_allowed_domains": ["github.com"],
                            "audit_retention_lock_days": 90,
                            "permission_preset": "workspace",
                        },
                    },
                )
                assert r2.status_code == 201
                r3 = await c.post(
                    "/api/workspaces/ws-ent/projects",
                    json={
                        "project_id": "proj-1",
                        "name": "Backend",
                        "policy": {"spend_cap_usd": 50.0},
                    },
                )
                assert r3.status_code == 201
                rp = await c.get("/api/workspaces/ws-ent/effective-policy?project_id=proj-1")
                assert rp.status_code == 200
                pol = rp.json()["policy"]
                # Restrictive cascade verified
                assert pol["model_allowlist"] == ["claude-sonnet-4"]
                assert pol["spend_cap_usd"] == 50.0
                assert pol["egress_allowed_domains"] == ["github.com"]
                assert pol["audit_retention_lock_days"] == 90
                assert pol["permission_preset"] == "workspace"

                # SCIM v2 Users + Groups
                ru = await c.post(
                    "/api/scim/v2/Users",
                    json={"userName": "bob@example.com", "displayName": "Bob", "emails": [{"value": "bob@example.com"}]},
                )
                assert ru.status_code == 201
                uid = ru.json()["id"]
                assert (await c.get("/api/scim/v2/Users")).json()["totalResults"] == 1
                assert (await c.patch(f"/api/scim/v2/Users/{uid}", json={"active": False})).json()["active"] is False
                rg = await c.post(
                    "/api/scim/v2/Groups",
                    json={"displayName": "Eng", "role": "member", "members": [{"value": uid}]},
                )
                assert rg.status_code == 201
                gid = rg.json()["id"]
                assert (await c.get(f"/api/scim/v2/Groups/{gid}")).json()["role"] == "member"

                # SecretVault routes never return plaintext
                rs = await c.post(
                    "/api/secrets",
                    json={"scope_type": "workspace", "scope_id": "ws-ent", "name": "db_pass", "value": "top-secret-pw"},
                )
                assert rs.status_code == 201
                assert "top-secret-pw" not in rs.text
                rlist = await c.get("/api/secrets?scope_type=workspace&scope_id=ws-ent")
                assert rlist.status_code == 200
                assert len(rlist.json()["secrets"]) == 1 and "top-secret-pw" not in rlist.text

        asyncio.run(_exercise_api())
        assert PolicySpec.from_dict({"spend_cap_usd": 1}).spend_cap_usd == 1.0

        # 4. GDPR purge revokes keys in api_keys.db AND deletes workspace secrets in secrets.db
        purge_res = purge_tenant_workspace_data("ws-ent", state_dir=sd, dry_run=False)
        assert purge_res["api_keys_revoked"] >= 7
        assert purge_res["secrets_deleted"] == 1
        assert get_secret_vault().list_secrets(scope_type="workspace", scope_id="ws-ent") == []
        with sqlite3.connect(str(sd / "api_keys.db")) as conn:
            active_cnt = conn.execute(
                "SELECT COUNT(*) FROM api_keys WHERE workspace_id = 'ws-ent' AND revoked_at IS NULL"
            ).fetchone()[0]
            assert active_cnt == 0
    finally:
        reset_oidc_verifier()
        reset_org_hierarchy_store()
        reset_secret_vault()
        reset_api_key_store()
