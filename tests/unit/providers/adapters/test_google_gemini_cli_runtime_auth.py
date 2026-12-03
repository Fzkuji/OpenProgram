"""Auth-acquisition tests for GeminiCLIRuntime.

Mirrors tests/unit/providers/adapters/openai_codex/test_openai_codex_runtime_auth.py — we exercise the
narrow auth helpers without instantiating a full Runtime (which needs a
live HTTP stack). The Gemini CLI's OAuth file is redirected to tmp_path
so import_from_gemini_cli never reads the developer's real file.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from openprogram.models.auth.credential_provider import CredentialProvider
from openprogram.models.auth.store import AuthStore, set_store_for_testing
from openprogram.models.auth.types import AuthConfigError, Credential, CredentialData
from openprogram.models.providers.adapters.google_gemini_cli import auth_adapter
from openprogram.models.providers.adapters.google_gemini_cli.credentials import (
    access_token_for,
    ensure_credential,
)


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    """Fresh store + redirected gemini_cli_credentials_path."""
    store = AuthStore(root=tmp_path / "store")
    set_store_for_testing(store)
    creds_path = tmp_path / ".gemini" / "oauth_creds.json"
    monkeypatch.setattr(
        auth_adapter, "gemini_cli_credentials_path", lambda: creds_path
    )
    yield store, tmp_path, creds_path
    set_store_for_testing(None)


def _write_creds(path: Path, access: str = "ya29.fake", refresh: str = "1//ref") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "access_token": access,
        "refresh_token": refresh,
        "scope": "https://www.googleapis.com/auth/cloud-platform",
        "token_type": "Bearer",
        "expiry_date": int((time.time() + 3600) * 1000),
    }))


def test_ensure_credential_imports_from_gemini_cli_file_when_pool_absent(isolated):
    store, _tmp, creds_path = isolated
    _write_creds(creds_path, access="ya29.fromfile")
    mgr = CredentialProvider(store=store)

    cred = ensure_credential(mgr)
    assert cred.kind == "import"
    assert access_token_for(cred) == "ya29.fromfile"
    # Pool created — a second acquire returns the same credential without
    # re-importing the file.
    assert len(store.get(auth_adapter.PROVIDER_ID).credentials) == 1
    cred2 = ensure_credential(mgr)
    assert cred2.id == cred.id


def test_ensure_credential_raises_when_no_pool_and_no_file(isolated):
    store, *_ = isolated
    mgr = CredentialProvider(store=store)
    with pytest.raises(AuthConfigError, match="Sign in with Google"):
        ensure_credential(mgr)


def test_access_token_reads_live_file_for_an_imported_login(isolated):
    """An imported login points at the CLI's on-disk JSON, so a
    token rotation on disk must propagate without us re-importing."""
    _store, _tmp, creds_path = isolated
    _write_creds(creds_path, access="ya29.original")
    cred = Credential(
        provider_id=auth_adapter.PROVIDER_ID,
        kind="import",
        payload=CredentialData(
            kind="import",
            data={
                "store_path": str(creds_path),
                "access_key_path": ["access_token"],
                "refresh_key_path": ["refresh_token"],
                "expires_key_path": ["expiry_date"],
            },
        ),
    )
    assert access_token_for(cred) == "ya29.original"

    # Simulate the gemini CLI rotating the token on disk.
    _write_creds(creds_path, access="ya29.rotated")
    assert access_token_for(cred) == "ya29.rotated"


def test_access_token_reads_oauth_payload_directly():
    cred = Credential(
        provider_id=auth_adapter.PROVIDER_ID,
        kind="oauth",
        payload=CredentialData(
            kind="oauth", auth_value="ya29.oauth_direct",
            data={
                "refresh_token": "1//ref",
                "expires_at_ms": int(time.time() * 1000) + 3600_000,
                "client_id": "fake",
            },
        ),
    )
    assert access_token_for(cred) == "ya29.oauth_direct"


def test_the_first_enabled_login_is_used(isolated):
    store, _tmp, creds_path = isolated

    def seed(token: str) -> Credential:
        return store.add_credential(Credential(
            provider_id=auth_adapter.PROVIDER_ID,
            kind="oauth",
            payload=CredentialData(
                kind="oauth", auth_value=token,
                data={
                    "refresh_token": "R",
                    "expires_at_ms": int(time.time() * 1000) + 3600_000,
                    "client_id": "fake",
                },
            ),
        ))

    personal = seed("ya29.personal")
    seed("ya29.work")
    mgr = CredentialProvider(store=store)
    assert access_token_for(ensure_credential(mgr)) == "ya29.personal"
    store.update(auth_adapter.PROVIDER_ID, personal.id, lambda c: setattr(c, "enabled", False))
    assert access_token_for(ensure_credential(mgr)) == "ya29.work"


def test_build_pkce_config_uses_ephemeral_loopback_and_google_oauth(monkeypatch):
    monkeypatch.setenv("GOOGLE_GEMINI_CLI_CLIENT_ID", "test-gemini-client-id")
    monkeypatch.setenv("GOOGLE_GEMINI_CLI_CLIENT_SECRET", "test-gemini-client-secret")
    cfg = auth_adapter.build_pkce_config()
    assert cfg.client_id == "test-gemini-client-id"
    assert cfg.extra_token_params.get("client_secret") == "test-gemini-client-secret"
    assert cfg.authorize_url == auth_adapter.OAUTH_AUTHORIZE_URL
    assert cfg.token_url == auth_adapter.OAUTH_TOKEN_URL
    assert cfg.callback_port == 0
    assert cfg.callback_host == "127.0.0.1"
    assert cfg.callback_path == "/oauth2callback"
    assert cfg.extra_authorize_params.get("access_type") == "offline"
    assert cfg.also_prompt_paste is True


def test_build_pkce_config_discovers_from_local_gemini_cli_or_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("GOOGLE_GEMINI_CLI_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_GEMINI_CLI_CLIENT_SECRET", raising=False)
    monkeypatch.setattr(auth_adapter, "OAUTH_CLIENT_ID", "")
    monkeypatch.setattr(auth_adapter, "OAUTH_CLIENT_SECRET", "")
    auth_adapter._discover_gemini_cli_oauth_for_path.cache_clear()

    # 1. Discovers credentials from local gemini package oauth2.js
    fake_bin = tmp_path / "bin" / "gemini"
    fake_bin.parent.mkdir(parents=True)
    fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    oauth2_js = (
        tmp_path
        / "node_modules"
        / "@google"
        / "gemini-cli-core"
        / "dist"
        / "src"
        / "code_assist"
        / "oauth2.js"
    )
    oauth2_js.parent.mkdir(parents=True)
    oauth2_js.write_text(
        "const OAUTH_CLIENT_ID = 'discovered-client-id';\n"
        "const OAUTH_CLIENT_SECRET = 'discovered-client-secret';\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(auth_adapter.shutil, "which", lambda _cmd: str(fake_bin))
    cfg = auth_adapter.build_pkce_config()
    assert cfg.client_id == "discovered-client-id"
    assert cfg.extra_token_params == {"client_secret": "discovered-client-secret"}

    # 2. Raises AuthConfigError when neither env nor local CLI provides credentials
    auth_adapter._discover_gemini_cli_oauth_for_path.cache_clear()
    monkeypatch.setattr(auth_adapter.shutil, "which", lambda _cmd: None)
    with pytest.raises(AuthConfigError):
        auth_adapter.build_pkce_config()


def test_gemini_refresh_rotates_access_token_and_updates_identity(monkeypatch):
    import base64
    from types import SimpleNamespace
    from openprogram.host.security import safe_http

    claims = base64.urlsafe_b64encode(
        json.dumps({"email": "refreshed@example.com"}).encode()
    ).rstrip(b"=").decode()
    id_tok = f"hdr.{claims}.sig"

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, url, **_kw):
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "access_token": "ya29.new",
                    "expires_in": 3600,
                    "id_token": id_tok,
                },
            )

    monkeypatch.setattr(safe_http, "safe_client", lambda *_a, **_kw: _FakeClient())
    cred = Credential(
        provider_id=auth_adapter.PROVIDER_ID,
        kind="oauth",
        payload=CredentialData(
            kind="oauth",
            auth_value="ya29.old",
            data={"refresh_token": "1//keep", "expires_at_ms": 1, "client_id": "cid"},
        ),
    )
    updated = auth_adapter._gemini_refresh(cred)
    assert updated.payload.auth_value == "ya29.new"
    assert updated.payload.data["refresh_token"] == "1//keep"
    assert updated.identity["email"] == "refreshed@example.com"
    assert updated.status == "ready"
    assert updated.read_only is False


def test_gemini_refresh_invalid_grant_raises_needs_reauth(monkeypatch):
    from types import SimpleNamespace
    from openprogram.host.security import safe_http
    from openprogram.models.auth.types import AuthNeedsReauthError

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, url, **_kw):
            return SimpleNamespace(status_code=400, json=lambda: {"error": "invalid_grant"})

    monkeypatch.setattr(safe_http, "safe_client", lambda *_a, **_kw: _FakeClient())
    cred = Credential(
        provider_id=auth_adapter.PROVIDER_ID,
        kind="oauth",
        payload=CredentialData(
            kind="oauth",
            auth_value="ya29.old",
            data={"refresh_token": "1//revoked", "expires_at_ms": 1, "client_id": "cid"},
        ),
    )
    with pytest.raises(AuthNeedsReauthError):
        auth_adapter._gemini_refresh(cred)


def test_reread_login_refreshes_stale_oauth_and_handles_reauth_error(isolated, monkeypatch):
    from types import SimpleNamespace
    from openprogram.host.security import safe_http

    store, _tmp, _creds_path = isolated
    good = store.add_credential(Credential(
        provider_id=auth_adapter.PROVIDER_ID,
        kind="oauth",
        payload=CredentialData(
            kind="oauth",
            auth_value="ya29.stale",
            data={"refresh_token": "1//good", "expires_at_ms": 1, "client_id": "cid"},
        ),
    ))
    revoked = store.add_credential(Credential(
        provider_id=auth_adapter.PROVIDER_ID,
        kind="oauth",
        payload=CredentialData(
            kind="oauth",
            auth_value="ya29.revoked",
            data={"refresh_token": "1//revoked", "expires_at_ms": 1, "client_id": "cid"},
        ),
    ))

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def post(self, url, **kw):
            if kw.get("data", {}).get("refresh_token") == "1//revoked":
                return SimpleNamespace(status_code=400, json=lambda: {"error": "invalid_grant"})
            return SimpleNamespace(
                status_code=200,
                json=lambda: {"access_token": "ya29.fresh", "expires_in": 3600},
            )

    monkeypatch.setattr(safe_http, "safe_client", lambda *_a, **_kw: _FakeClient())
    auth_adapter._reread_login()

    refreshed_good = store.find(auth_adapter.PROVIDER_ID, good.id)
    refreshed_revoked = store.find(auth_adapter.PROVIDER_ID, revoked.id)
    assert refreshed_good is not None and refreshed_good.payload.auth_value == "ya29.fresh"
    assert refreshed_revoked is not None and refreshed_revoked.status == "needs_login"
