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
