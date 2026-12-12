"""Wave 10F regression tests covering all Wave-10 review P0/P1/P2 fixes."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

from fastapi import FastAPI, Request
import httpx
import pytest

from openprogram.extensions.mcp.token_storage import FileTokenStorage
from openprogram.host.backend.docker import DockerBackend
from openprogram.host.backend.remote_sandbox import RemoteSandboxBackend
from openprogram.interfaces.channels import accounts as channel_accounts
from openprogram.interfaces.server.rate_limit import TenantQuotaPolicy, TenantRateLimiter
from openprogram.interfaces.server.rbac import authorize_ws_action
from openprogram.interfaces.server.replay_buffer import FrameReplayBuffer
from openprogram.interfaces.server.routes.execution import lifecycle as lifecycle_routes
from openprogram.interfaces.server.routes.execution import processes as processes_routes
from openprogram.interfaces.server.routes.settings import usage as usage_routes
import openprogram.interfaces.server.server  # noqa: F401
from openprogram.interfaces.server.server_runtime import broadcasts
from openprogram.models.providers.structured_output import repair_json_candidate
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger
from openprogram.operations.workspace_purge import purge_workspace_data
from openprogram.runtime.events.webhooks import (
    WebhookDeliveryWorker,
    WebhookDispatcher,
    WebhookStore,
)
from openprogram.runtime.execution.control.submission import trusted_runtime_actor
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.state.audit_chain import AuditChainStore
from openprogram.state.authority import ROLE_DEFAULT_SCOPES
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter
from openprogram.state.secrets.envelope import EnvelopeDecryptionError
from openprogram.state.private_files import PrivateAtomicWriteError
from openprogram.state.secrets.removal import redact_pii_and_secrets


def test_p0_cross_tenant_fork_invoices_sse_ws_and_rbac(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))

    # P0-1: trusted_runtime_actor maps workspace_id -> project_ids
    actor = trusted_runtime_actor({
        "state": {
            "authority": {
                "speaker_kind": "api_key",
                "speaker_id": "api_key/k1",
                "speaker_display": "OwnerKey",
                "principal_id": "u1",
                "authority_tier": "owner",
                "interaction": "non-interactive",
                "role": "owner",
                "scopes": ["*"],
                "workspace_id": "ws-a",
            }
        }
    })
    assert actor is not None and actor["project_ids"] == ("ws-a",)

    # P0-1 + P1-4: _handle_fork_live rejects foreign workspace execution even for owner-role key scoped to ws-a
    exec_store = ExecutionStore(tmp_path / "exec.sqlite")
    exec_store.create_revision(manifest={"name": "wf"}, revision_id="rev-1")
    ex_b = exec_store.create_execution(session_id="sess-in-ws-b", revision_id="rev-1")
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: exec_store)
    monkeypatch.setattr(
        "openprogram.runtime.execution.projections.public.project_id_for_session",
        lambda sid: "ws-b" if sid == "sess-in-ws-b" else ("ws-a" if sid == "s-ws-a" else None),
    )

    # P0-2: /api/usage/invoices/reconcile rejects non-str workspace_id / foreign workspace
    ledger = UsageLedger(tmp_path / "usage.db")
    ledger.append(UsageEvent(
        ts=10.0, tokens_known=True, input_tokens=10, output_tokens=5,
        provider="anthropic", model_id="claude-sonnet", call_kind="chat",
        cost_total=0.01, cost_source="table", workspace_id="ws-a", tenant_id="ws-a",
        break_cause="system_changed",
    ))
    ledger.append(UsageEvent(
        ts=10.0, tokens_known=True, input_tokens=10, output_tokens=5,
        provider="anthropic", model_id="claude-sonnet", call_kind="chat",
        cost_total=0.01, cost_source="table", workspace_id="ws-b", tenant_id="ws-b",
        break_cause="tools_changed",
    ))
    monkeypatch.setattr(usage_routes, "_ledger", lambda: ledger)

    # P1-1: cache_health_summary scopes break_cause to requested workspace
    ch_a = ledger.cache_health_summary(workspace_id="ws-a")
    assert ch_a["break_causes"] == {"system_changed": 1}

    app = FastAPI()
    auth_holder = {"val": {
        "speaker_kind": "api_key",
        "speaker_id": "api_key/ka",
        "speaker_display": "AdminA",
        "principal_id": "u-a",
        "authority_tier": "paired",
        "interaction": "non-interactive",
        "role": "admin",
        "scopes": list(ROLE_DEFAULT_SCOPES["admin"]),
        "workspace_id": "ws-a",
    }}

    @app.middleware("http")
    async def _inject(request: Request, call_next):
        request.scope.setdefault("state", {})["authority"] = auth_holder["val"]
        return await call_next(request)

    lifecycle_routes.register(app)
    usage_routes.register(app)

    async def _http_checks():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r_cross_fork = await client.post(f"/api/executions/{ex_b.execution_id}/fork-live", json={})
            assert r_cross_fork.status_code == 403
            r_int_ws = await client.post("/api/usage/invoices/reconcile", json={"workspace_id": 12345})
            assert r_int_ws.status_code == 400
            r_cross_inv = await client.post("/api/usage/invoices/reconcile", json={"workspace_id": "ws-b"})
            assert r_cross_inv.status_code == 403
            r_own_inv = await client.post("/api/usage/invoices/reconcile", json={"workspace_id": "ws-a"})
            assert r_own_inv.status_code == 200

    asyncio.run(_http_checks())
    ledger.close()

    # P0-4: Fail-closed SSE ReplayBuffer & WS broadcasts (including "*" bypass fixed for workspace-bound keys)
    buf = FrameReplayBuffer()
    buf.record(json.dumps({"type": "ev", "session_id": "s-none", "workspace_id": "ws-b"}))
    buf.record(json.dumps({"type": "ev", "session_id": "s-none"}))
    sl = buf.replay_since(0, workspace_id="ws-a", session_ids={"s-a"})
    assert sl.entries == ()

    ws_wild_a = SimpleNamespace(scope={"state": {"authority": {"speaker_kind": "api_key", "scopes": ["*"], "workspace_id": "ws-a"}}})
    assert broadcasts._ws_allows_broadcast(ws_wild_a, {"type": "ev", "session_id": "s-unmapped"}, "s-unmapped", "ws-b") is False
    assert broadcasts._ws_allows_broadcast(ws_wild_a, {"type": "ev", "session_id": "s-unmapped"}, "s-unmapped", None) is False
    assert broadcasts._ws_allows_broadcast(ws_wild_a, {"type": "ev", "session_id": "s-ws-a"}, "s-ws-a", None) is True
    assert broadcasts._ws_allows_broadcast(ws_wild_a, {"type": "ev", "session_id": "s1"}, "s1", "ws-a") is True

    # P0-5: Strict WS RBAC allowlist denies privileged/unmapped actions even with chat:write
    chat_scope = {"state": {"authority": {"speaker_kind": "api_key", "scopes": ["ws:connect", "chat:read", "chat:write"]}}}
    assert authorize_ws_action(chat_scope, "chat") == (True, None)
    assert authorize_ws_action(chat_scope, "set_sandbox")[0] is False
    assert authorize_ws_action(chat_scope, "unknown_backdoor_action")[0] is False


def test_p0_workspace_purge_safety_envelope_docker_remote_and_p1_fixes(tmp_path, monkeypatch):
    sd = tmp_path / "state"
    sd.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(sd))

    # P0-3: Path traversal blocked, dry_run never mutates audit.db, and chats/ layout + api_keys revoked
    audit_db = sd / "audit" / "audit.db"
    chain = AuditChainStore(audit_db, state_dir=sd)
    chain.append(category="auth", action="init", workspace_id="ws-x")
    before_count = len(chain.query())
    chain.close()

    with pytest.raises(ValueError, match="invalid workspace_id"):
        purge_workspace_data("../audit", state_dir=sd)

    chat_dir = sd / "projects" / "ws-x" / "chats" / "sess-real"
    chat_dir.mkdir(parents=True)
    (chat_dir / "log.jsonl").write_text("{}", encoding="utf-8")
    (sd / "api_keys.json").write_text(
        json.dumps({"keys": {"k1": {"key_id": "k1", "workspace_id": "ws-x", "revoked_at": None}}}),
        encoding="utf-8",
    )

    dry = purge_workspace_data("ws-x", state_dir=sd, dry_run=True)
    assert dry["audit_event_id"] is None and dry["api_keys_revoked"] == 1
    chain_chk = AuditChainStore(audit_db, state_dir=sd)
    assert len(chain_chk.query()) == before_count
    chain_chk.close()

    real_purge = purge_workspace_data("ws-x", state_dir=sd, dry_run=False)
    assert real_purge["api_keys_revoked"] == 1 and not (sd / "projects" / "ws-x").exists()
    keys_after = json.loads((sd / "api_keys.json").read_text(encoding="utf-8"))
    assert keys_after["keys"]["k1"]["revoked_at"] is not None

    # P0-6: Corrupted encrypted credentials NEVER wiped silently on _update / update_credentials
    monkeypatch.setenv("OPENPROGRAM_ENCRYPT_SECRETS", "1")
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "a" * 32)
    res = channel_accounts.save_credentials("slack", "acc1", {"bot_token": "xoxb-secret"})
    assert res.revision
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "b" * 32)
    with pytest.raises((PrivateAtomicWriteError, EnvelopeDecryptionError)):
        channel_accounts.update_credentials("slack", "acc1", {"extra": "1"})
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "a" * 32)
    assert channel_accounts.load_credentials("slack", "acc1") == {"bot_token": "xoxb-secret"}
    assert "xoxb-secret" not in channel_accounts.account_credentials_path("slack", "acc1").read_text(encoding="utf-8")

    tok_store = FileTokenStorage("srv")
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "a" * 32)
    tok_store._write({"tokens": {"access_token": "secret"}})
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "b" * 32)
    with pytest.raises((PrivateAtomicWriteError, EnvelopeDecryptionError)):
        tok_store._update(lambda d: d.update({"x": 1}))
    monkeypatch.setenv("OPENPROGRAM_MASTER_KEY", "a" * 32)
    assert tok_store._read() == {"tokens": {"access_token": "secret"}}

    # P0-7 + P1-10: RemoteSandboxBackend blocks metadata host, checks host_port, keeps transport open across calls
    with pytest.raises(ValueError, match="blocked"):
        RemoteSandboxBackend("http://169.254.169.254", allow_private=True)
    rs = RemoteSandboxBackend(
        "http://127.0.0.1:8787",
        allow_private=True,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"status": "ok", "host_port": 9000})),
    )
    assert rs.health_check()["status"] == "ok"
    assert rs.health_check()["status"] == "ok"  # 2nd call would fail if transport were closed!
    with pytest.raises(ValueError, match="host_port"):
        rs.forward_port(8080, host_port=99999)

    # P0-8: DockerBackend tag injection & port bounds rejected
    dk = DockerBackend(image="ubuntu:24.04", container="c1")
    with pytest.raises(ValueError, match="invalid snapshot tag"):
        dk.snapshot("--change=CMD /bin/sh")
    with pytest.raises(ValueError, match="container_port"):
        DockerBackend(image="ubuntu:24.04", publish_ports=((-1, 80),))

    # P1-5: Shared RPM counter across two TenantRateLimiter instances
    adp = LocalSQLiteStateAdapter(tmp_path / "rl.db")
    l1 = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=2, burst=2, max_concurrent=5), counter_adapter=adp)
    l2 = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=2, burst=2, max_concurrent=5), counter_adapter=adp)
    assert l1.acquire("t1").allowed is True
    assert l2.acquire("t1").allowed is True
    res3 = l1.acquire("t1")
    assert res3.allowed is False and res3.reason == "rpm_exceeded"
    assert l2.snapshot("t1")["rpm_used"] == 2
    adp.close()

    # P1-7: String-aware JSON trailing-comma repair preserves ', ]' inside strings
    repaired = repair_json_candidate('```json\n{"note": "keep, ] this", "nums": [1, 2,],}\n```')
    assert json.loads(repaired) == {"note": "keep, ] this", "nums": [1, 2]}

    # P1-9: Invalid JSON body on resize route returns 400 (not 503)
    app_proc = FastAPI()

    class _FakeProcStore:
        def get(self, pid: str):
            return {"id": pid, "session_id": "s1"}

    monkeypatch.setattr(processes_routes, "ProcessStore", _FakeProcStore)
    monkeypatch.setattr(processes_routes, "_authorize", lambda *a, **kw: None)
    processes_routes.register(app_proc)

    async def _check_resize_400():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_proc), base_url="http://test") as c:
            r = await c.post("/api/process/p1/resize", content=b"{bad", headers={"content-type": "application/json"})
            assert r.status_code == 400

    asyncio.run(_check_resize_400())

    # P1-11: Stale in_flight webhook deliveries are reclaimed by list_due_pending
    wh = WebhookStore(sd / "wh.db", state_dir=sd)
    sub, _ = wh.create_subscription("https://93.184.216.34/hook")
    dlv = wh.enqueue_delivery(webhook_id=sub.webhook_id, event_id="e1", event_type="turn.done", payload={})
    assert wh.claim_delivery(dlv.delivery_id) is True
    with sqlite3.connect(str(sd / "wh.db")) as wconn:
        wconn.execute("UPDATE webhook_deliveries SET updated_at = 1.0 WHERE delivery_id = ?", (dlv.delivery_id,))
    future_now = time.time() + 1000.0
    reclaimed = wh.list_due_pending(now=future_now, lease_timeout_s=60.0)
    assert len(reclaimed) == 1 and reclaimed[0].delivery_id == dlv.delivery_id
    # Resilient worker run_once skips failing delivery and completes cycle
    worker = WebhookDeliveryWorker(wh, WebhookDispatcher(wh, sender=lambda *a: (200, None)))
    assert len(worker.run_once(now=future_now)) == 1
    assert worker.status()["cycles"] == 1
    wh.close()

    # P1-13: redact_pii_and_secrets single pass preserves nested & string scrubbing
    scrub = redact_pii_and_secrets({"a": [{"email": "u@example.com", "api_key": "raw"}]})
    assert scrub["a"][0]["email"] == "[email redacted]" and scrub["a"][0]["api_key"] == "[secret removed]"
