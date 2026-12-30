"""Unit tests for quiet SignInNeeded handling during unattended MCP startup/reconnect."""
from __future__ import annotations

import asyncio
import logging

import pytest

from openprogram.extensions.mcp import client as mcp_client, registry
from openprogram.extensions.mcp.config import parse_entry
from openprogram.extensions.mcp.token_storage import FileTokenStorage, SignInNeeded


def test_quiet_signin_needed_filter_suppresses_only_signin_needed() -> None:
    flt = mcp_client._QuietSignInNeededFilter(SignInNeeded)
    try:
        raise SignInNeeded(SignInNeeded.shown_reason)
    except SignInNeeded:
        rec_signin = logging.LogRecord("mcp.client.auth.oauth2", logging.ERROR, "", 1, "OAuth flow error", (), __import__("sys").exc_info())
    try:
        raise RuntimeError("real failure")
    except RuntimeError:
        rec_other = logging.LogRecord("mcp.client.auth.oauth2", logging.ERROR, "", 1, "OAuth flow error", (), __import__("sys").exc_info())

    assert flt.filter(rec_signin) is False
    assert flt.filter(rec_other) is True


def test_unattended_signin_needed_skips_repeat_refresh_until_tokens_change(tmp_path, monkeypatch, caplog) -> None:
    state = tmp_path / ".openprogram"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(mcp_client, "_reauth_needed", {})

    storage = FileTokenStorage("linear")
    storage._write({"tokens": {"access_token": "old", "refresh_token": "dead"}})

    cfg = parse_entry("linear", {"type": "http", "url": "https://mcp.linear.app/mcp", "auth": {"kind": "oauth"}})
    cli = mcp_client.MCPClient(cfg)
    cli._auth_storage_key = str(storage.path())
    cli._auth_token_fp = mcp_client._token_fingerprint(storage)

    with caplog.at_level(logging.INFO, logger=mcp_client.__name__):
        cli._record_reauth_required(SignInNeeded(SignInNeeded.shown_reason))

    assert cli.error == "mcp_reauthentication_required"
    assert cli.error_kind == "needs_reauth"
    assert cli.error_detail == SignInNeeded.shown_reason
    assert len(caplog.records) == 1
    assert caplog.records[0].exc_info is None

    # Second unattended _build_remote_auth with the exact same dead token pair raises SignInNeeded immediately.
    from openprogram.extensions.mcp import oauth_flow

    tok = oauth_flow.unattended.set(True)
    try:
        with pytest.raises(SignInNeeded):
            asyncio.run(cli._build_remote_auth())
    finally:
        oauth_flow.unattended.reset(tok)

    # Once stored tokens change (user re-authenticated), _build_remote_auth proceeds normally.
    storage._write({"tokens": {"access_token": "fresh", "refresh_token": "new"}})
    tok = oauth_flow.unattended.set(True)
    try:
        _headers, auth = asyncio.run(cli._build_remote_auth())
        assert auth is not None
    finally:
        oauth_flow.unattended.reset(tok)


def test_registry_logs_concise_warning_for_reauth_required(tmp_path, monkeypatch, caplog) -> None:
    cfg = parse_entry("linear", {"type": "http", "url": "https://mcp.linear.app/mcp", "auth": {"kind": "oauth"}})

    async def fake_start(self):
        self.error = "mcp_reauthentication_required"
        self.error_kind = "needs_reauth"
        self.error_detail = SignInNeeded.shown_reason

    monkeypatch.setattr(mcp_client.MCPClient, "start", fake_start)
    monkeypatch.setattr(registry, "_clients", {})
    monkeypatch.setattr(registry, "_registered_tool_names", {})

    with caplog.at_level(logging.WARNING, logger=registry.__name__):
        asyncio.run(registry._spawn(cfg))

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "requires re-authentication" in warnings[0].getMessage()
    assert "unavailable" not in warnings[0].getMessage()
    assert warnings[0].exc_info is None


def test_persisted_needs_reauth_survives_restart_and_suppresses_refresh_and_warning_storm(
    tmp_path, monkeypatch, caplog,
) -> None:
    import httpx
    from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

    from openprogram.extensions.mcp import oauth_flow
    from openprogram.extensions.mcp.token_storage import (
        refresh_all_expiring_mcp_tokens,
        refresh_expiring_mcp_token,
    )

    state = tmp_path / ".openprogram"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(mcp_client, "_reauth_needed", {})
    monkeypatch.setattr(registry, "_clients", {})
    monkeypatch.setattr(registry, "_registered_tool_names", {})

    storage = FileTokenStorage("linear")
    asyncio.run(storage.set_tokens(OAuthToken(access_token="expired", refresh_token="dead_rt", expires_in=-60)))
    asyncio.run(storage.set_client_info(OAuthClientInformationFull(
        client_id="cid", redirect_uris=["http://127.0.0.1:43199/callback"],
    )))
    storage.set_discovery({"oauth_metadata": {"token_endpoint": "https://api.linear.app/oauth/token"}})

    # 1. Proactive refresh hits 400 once, persists reauth_needed cleanly without raising, and never retries.
    http_calls = 0

    def _reject_400(_request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(400, json={"error": "invalid_grant"})

    first = refresh_expiring_mcp_token("linear", transport=httpx.MockTransport(_reject_400))
    assert first["refreshed"] is False
    assert first["reason"] == "needs_reauth"
    assert http_calls == 1
    assert storage.reauth_needed() is not None
    assert storage.needs_proactive_refresh() is False

    # Subsequent sweep makes 0 HTTP calls and records 0 errors.
    sweep = refresh_all_expiring_mcp_tokens(transport=httpx.MockTransport(_reject_400))
    assert sweep["refreshed"] == 0
    assert sweep["errors"] == []
    assert http_calls == 1

    # 2. Simulate full worker restart (empty in-memory _reauth_needed): unattended _spawn
    #    honors persisted needs_reauth with 0 HTTP traffic and 0 WARNING/ERROR logs.
    monkeypatch.setattr(mcp_client, "_reauth_needed", {})
    cfg = parse_entry("linear", {"type": "http", "url": "https://mcp.linear.app/mcp", "auth": {"kind": "oauth"}})

    tok = oauth_flow.unattended.set(True)
    try:
        with caplog.at_level(logging.WARNING):
            asyncio.run(registry._spawn(cfg))
    finally:
        oauth_flow.unattended.reset(tok)

    cli = registry.get_client("linear")
    assert cli is not None
    assert cli.error == "mcp_reauthentication_required"
    assert cli.error_kind == "needs_reauth"
    assert [r for r in caplog.records if r.levelno >= logging.WARNING] == []

    # 3. Attended sign-in (unattended=False) clears persisted reauth_needed so user can re-auth.
    tok = oauth_flow.unattended.set(False)
    try:
        _headers, auth = asyncio.run(cli._build_remote_auth())
        assert auth is not None
        assert storage.reauth_needed() is None
    finally:
        oauth_flow.unattended.reset(tok)


def test_oauth_provider_400_refresh_does_not_spam_sdk_warning(tmp_path, monkeypatch, caplog) -> None:
    import httpx
    from mcp.shared.auth import OAuthClientMetadata, OAuthToken

    from openprogram.extensions.mcp.token_storage import PersistentOAuthProvider

    state = tmp_path / ".openprogram"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    storage = FileTokenStorage("linear")
    asyncio.run(storage.set_tokens(OAuthToken(access_token="expired", refresh_token="dead", expires_in=-10)))

    async def _noop(*_args):
        raise AssertionError("unexpected redirect")

    provider = PersistentOAuthProvider(
        server_url="https://mcp.linear.app/mcp",
        storage=storage,
        redirect_handler=_noop,
        callback_handler=_noop,
        client_metadata=OAuthClientMetadata(redirect_uris=["http://127.0.0.1:43199/callback"]),
    )
    provider.context.current_tokens = OAuthToken(access_token="expired", refresh_token="dead")

    with caplog.at_level(logging.WARNING, logger="mcp.client.auth.oauth2"):
        ok = asyncio.run(provider._handle_refresh_response(httpx.Response(400, json={"error": "invalid_grant"})))

    assert ok is False
    assert provider.context.current_tokens is None
    assert caplog.records == []
