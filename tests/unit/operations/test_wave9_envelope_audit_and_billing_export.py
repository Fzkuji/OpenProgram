"""Unit tests for Wave 9B: At-rest envelope encryption, hash-chained audit trail, and billing export."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone

from fastapi import FastAPI
import pytest

from openprogram.interfaces.server.routes.identity import audit as audit_routes
from openprogram.interfaces.server.routes.settings import usage as usage_routes
from openprogram.models.auth.store import AuthStore
from openprogram.models.auth.types import Credential, CredentialData
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger
from openprogram.runtime.permissions.audit import log_permission_denied
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state.audit_chain import (
    get_audit_chain_store,
    reset_audit_chain_store,
)
from openprogram.state.secrets.envelope import decrypt_bytes, encrypt_bytes, is_envelope, rotate_envelope


async def _call_asgi(
    app,
    method: str,
    path: str,
    *,
    query: str = "",
    authority: dict | None = None,
) -> tuple[int, dict[bytes, bytes], str]:
    sent: list[dict] = []

    async def _recv():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def _send(msg: dict):
        sent.append(msg)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "headers": [],
            "state": {"authority": authority} if authority is not None else {},
            "client": ("127.0.0.1", 18100),
            "server": ("127.0.0.1", 18100),
        },
        _recv,
        _send,
    )
    hdrs = {k.lower(): v for k, v in sent[0].get("headers", [])}
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    return sent[0]["status"], hdrs, text


def test_envelope_encryption_rotation_and_auth_store_integration(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_ENCRYPT_SECRETS", "1")
    monkeypatch.delenv("OPENPROGRAM_MASTER_KEY", raising=False)

    # Low-level encrypt/decrypt + wrong key detection + key rotation.
    env = encrypt_bytes(b'{"secret":"sk-test-123"}', state_dir=tmp_path)
    assert is_envelope(env) is True
    assert b"sk-test-123" not in json.dumps(env).encode("utf-8")
    assert decrypt_bytes(env, state_dir=tmp_path) == b'{"secret":"sk-test-123"}'

    new_key = b"k" * 32
    rotated = rotate_envelope(env, new_master_key=new_key, state_dir=tmp_path)
    assert decrypt_bytes(rotated, master_key=new_key) == b'{"secret":"sk-test-123"}'
    with pytest.raises(Exception):
        decrypt_bytes(rotated, master_key=b"x" * 32)

    # AuthStore transparently encrypts on disk when OPENPROGRAM_ENCRYPT_SECRETS=1 and decrypts cleanly.
    store = AuthStore(root=tmp_path, carry_over=False)
    cred = Credential(
        provider_id="openai",
        kind="api_key",
        payload=CredentialData(kind="api_key", auth_value="sk-openai-supersecret"),
        label="prod",
    )
    store.add_credential(cred)
    raw_disk = store.pool_file("openai").read_text(encoding="utf-8")
    assert "sk-openai-supersecret" not in raw_disk
    assert is_envelope(raw_disk)

    reloaded = AuthStore(root=tmp_path, carry_over=False)
    loaded_pool = reloaded.get("openai")
    assert len(loaded_pool.credentials) == 1
    assert loaded_pool.credentials[0].payload.auth_value == "sk-openai-supersecret"


def test_tamper_evident_audit_chain_and_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_audit_chain_store()
    try:
        log_permission_denied("sess-1", "bash", "policy", "UNTRUSTED_TIER")
        chain = get_audit_chain_store()
        chain.append(
            category="auth",
            action="api_key.issued",
            actor_principal="owner/install/0123456789abcdef",
            workspace_id="ws-alpha",
            resource="key_123",
        )
        verdict = chain.verify_chain()
        assert verdict.valid is True and verdict.checked == 2

        app = FastAPI()
        audit_routes.register(app)
        auth = owner_authority("owner/install/0123456789abcdef")

        async def _run():
            st_unauth, _, _ = await _call_asgi(app, "GET", "/api/audit/events")
            assert st_unauth == 401
            st_list, _, body_list = await _call_asgi(app, "GET", "/api/audit/events", authority=auth)
            assert st_list == 200 and len(json.loads(body_list)["events"]) == 2
            st_verify, _, body_ver = await _call_asgi(app, "GET", "/api/audit/verify", authority=auth)
            assert st_verify == 200 and json.loads(body_ver)["valid"] is True
            st_csv, hdrs_csv, body_csv = await _call_asgi(
                app, "GET", "/api/audit/export", query="format=csv", authority=auth
            )
            assert st_csv == 200 and b"text/csv" in hdrs_csv[b"content-type"]
            assert "api_key.issued" in body_csv

            # Tamper with an existing row directly in SQLite -> verify_chain returns 409!
            conn = sqlite3.connect(str(tmp_path / "audit" / "audit.db"))
            conn.execute("UPDATE audit_chain SET action = 'tampered' WHERE seq = 1")
            conn.commit()
            conn.close()

            st_bad, _, body_bad = await _call_asgi(app, "GET", "/api/audit/verify", authority=auth)
            assert st_bad == 409 and json.loads(body_bad)["valid"] is False
            assert json.loads(body_bad)["broken_seq"] == 1

        asyncio.run(_run())
    finally:
        reset_audit_chain_store()


def test_usage_workspace_rollup_and_csv_jsonl_export(tmp_path, monkeypatch):
    ledger = UsageLedger(tmp_path / "usage.db")
    ledger.append(UsageEvent(
        event_id="ev-b1",
        ts=1_700_000_100.0,
        principal_id="p-a",
        tenant_id="ws-1",
        workspace_id="ws-1",
        session_id="s-1",
        call_kind="chat",
        provider="openai",
        model_id="gpt-4.1",
        input_tokens=100,
        output_tokens=50,
        total_tokens=150,
        cost_total=0.12,
        cost_source="model_catalog",
    ))
    ledger.append(UsageEvent(
        event_id="ev-b2",
        ts=1_700_000_200.0,
        principal_id="p-b",
        tenant_id="ws-2",
        workspace_id="ws-2",
        session_id="s-2",
        call_kind="chat",
        provider="anthropic",
        model_id="claude-sonnet",
        input_tokens=200,
        output_tokens=100,
        total_tokens=300,
        cost_total=0.25,
        cost_source="model_catalog",
    ))
    monkeypatch.setattr(usage_routes, "_ledger", lambda: ledger)

    app = FastAPI()
    usage_routes.register(app)
    owner = owner_authority("owner/install/0123456789abcdef")

    async def _run():
        st_ws, _, body_ws = await _call_asgi(app, "GET", "/api/usage/workspaces", authority=owner)
        assert st_ws == 200
        workspaces = {r["workspace_id"]: r for r in json.loads(body_ws)["workspaces"]}
        assert set(workspaces) == {"ws-1", "ws-2"}
        assert workspaces["ws-1"]["cost_total"] == pytest.approx(0.12)

        st_csv, hdrs_csv, body_csv = await _call_asgi(
            app, "GET", "/api/usage/export", query="format=csv&workspace_id=ws-1", authority=owner
        )
        assert st_csv == 200 and b"text/csv" in hdrs_csv[b"content-type"]
        lines = body_csv.strip().splitlines()
        assert len(lines) == 2 and "ev-b1" in lines[1] and "ev-b2" not in body_csv
        row = dict(zip(lines[0].split(","), lines[1].split(",")))
        when = datetime.strptime(row["time_utc"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        assert when.timestamp() == int(float(row["ts"]))

        st_jsonl, hdrs_jsonl, body_jsonl = await _call_asgi(
            app, "GET", "/api/usage/export", query="format=jsonl", authority=owner
        )
        assert st_jsonl == 200 and b"application/x-ndjson" in hdrs_jsonl[b"content-type"]
        assert len(body_jsonl.strip().splitlines()) == 2

    asyncio.run(_run())
