"""Wave 10D tests: W3C OTel propagation, PII redaction, Workspace purge, and WebhookDeliveryWorker."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from types import SimpleNamespace

from fastapi import FastAPI, Request
import httpx

from openprogram.interfaces.server.routes.projects import register as register_projects_routes
from openprogram.models.providers.http_transport.http_client import (
    _attach_trace_hook,
    inject_trace_headers,
)
from openprogram.models.usage.event import UsageEvent
from openprogram.models.usage.ledger import UsageLedger
from openprogram.operations.workspace_purge import purge_workspace_data
from openprogram.operations.telemetry.metrics_export import TraceJsonFormatter
from openprogram.operations.telemetry.recorder import TelemetryRecorder
from openprogram.operations.worker.idle_reaper import IdleResourceReaper
from openprogram.operations.worker.runner import get_webhook_worker_status
from openprogram.runtime.events.webhooks import (
    WebhookDeliveryWorker,
    WebhookDispatcher,
    WebhookStore,
)
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state.audit_chain import AuditChainStore
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter
from openprogram.state.secrets.removal import redact_pii_and_secrets
from tests.support.conversations import keep_conversation
from openprogram.state.trace_context import (
    bind_trace_context,
    current_traceparent,
    new_child_span,
    parse_traceparent,
)


class _DummySpan:
    def __init__(self, name: str, attributes: dict):
        self.name = name
        self.attributes = dict(attributes)

    def set_attribute(self, k, v):
        self.attributes[k] = v

    def set_attributes(self, mapping):
        self.attributes.update(mapping)

    def set_status(self, _st):
        pass

    def end(self, end_time=None):
        pass


class _DummyTracer:
    def __init__(self):
        self.spans: list[_DummySpan] = []

    def start_span(self, name, context=None, start_time=None, attributes=None):
        sp = _DummySpan(name, attributes or {})
        self.spans.append(sp)
        return sp


def test_trace_propagation_pii_redaction_and_telemetry(tmp_path):
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    root_span = "00f067aa0ba902b7"

    with bind_trace_context(
        trace_id=trace_id,
        span_id=root_span,
        tenant_id="tenant-1",
        workspace_id="ws-1",
    ):
        assert parse_traceparent(current_traceparent()) == (trace_id, root_span, "01")
        with new_child_span() as (child_tid, child_sid):
            assert child_tid == trace_id
            assert child_sid != root_span

            # 1) Provider HTTP header hook & inject_trace_headers
            req = httpx.Request("POST", "https://api.example.com/v1/messages")
            asyncio.run(_attach_trace_hook(req))
            assert req.headers["traceparent"] == f"00-{trace_id}-{child_sid}-01"
            assert inject_trace_headers({})["traceparent"] == f"00-{trace_id}-{child_sid}-01"

            # 2) TelemetryRecorder stamps trace/tenant/workspace attributes on spans
            tracer = _DummyTracer()
            rec = TelemetryRecorder(tracer, None)
            sp = rec._span("execute_tool bash", 100.0, {"gen_ai.tool.name": "bash"})
            assert sp.attributes["openprogram.trace_id"] == trace_id
            assert sp.attributes["openprogram.span_id"] == child_sid
            assert sp.attributes["openprogram.tenant_id"] == "tenant-1"
            assert sp.attributes["openprogram.workspace_id"] == "ws-1"

            # 3) TraceJsonFormatter includes trace fields and scrubs PII/secrets
            fmt = TraceJsonFormatter()
            log_rec = logging.LogRecord(
                "op.test",
                logging.INFO,
                __file__,
                1,
                "user alice@example.com phone 415-555-0199 token sk-ant-abcdefghijklmnopqrstuvwx",
                (),
                None,
            )
            parsed = json.loads(fmt.format(log_rec))
            assert parsed["trace_id"] == trace_id
            assert parsed["workspace_id"] == "ws-1"
            assert "alice@example.com" not in parsed["message"]
            assert "415-555-0199" not in parsed["message"]
            assert "[email redacted]" in parsed["message"]

            # 4) AuditChainStore redacts PII while keeping hash+HMAC chain valid
            chain = AuditChainStore(tmp_path / "audit" / "audit.db", state_dir=tmp_path)
            entry = chain.append(
                category="security",
                action="user.login",
                workspace_id="ws-1",
                metadata={
                    "email": "bob@example.com",
                    "ssn": "123-45-6789",
                    "ip": "10.24.8.12",
                },
            )
            assert entry.metadata["email"] == "[email redacted]"
            assert entry.metadata["ssn"] == "[ssn redacted]"
            assert entry.metadata["ip"] == "10.24.8.12"
            assert chain.verify_chain().valid is True
            chain.close()

    # Standalone PIIRedactor Luhn card, JWT & IPv4 coverage
    scrubbed = redact_pii_and_secrets({
        "card": "4532-0151-1283-0366",
        "jwt": "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3OCJ9.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
        "ip": "10.24.8.12",
    })
    assert scrubbed["card"] == "[card redacted]"
    assert scrubbed["jwt"] == "[jwt redacted]"
    assert scrubbed["ip"] == "[ip redacted]"


def test_workspace_purge_route_reaper_and_webhook_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))

    # 1) Populate usage.db, webhooks.db, projects/ws-purge, sessions/s1, audit.db
    ledger = UsageLedger(tmp_path / "usage.db")
    ledger.append(UsageEvent(
        ts=100.0,
        tokens_known=True,
        input_tokens=50,
        output_tokens=10,
        principal_id="user:alice@example.com",
        tenant_id="ws-purge",
        workspace_id="ws-purge",
        cost_source="table",
    ))
    ledger.close()

    proj_dir = tmp_path / "projects" / "ws-purge"
    proj_dir.mkdir(parents=True)
    (proj_dir / "notes.txt").write_text("sensitive", encoding="utf-8")

    # Two conversations; only one of them names the workspace.
    sess_dir = keep_conversation(tmp_path, "sess-purge")
    keep_conversation(tmp_path, "sess-purge", project_id="ws-purge")
    other_dir = keep_conversation(tmp_path, "sess-other")

    wh_store = WebhookStore(tmp_path / "webhooks" / "webhooks.db", state_dir=tmp_path)
    wh_store.create_subscription("https://93.184.216.34/hook", workspace_id="ws-purge")
    wh_store.close()

    chain = AuditChainStore(tmp_path / "audit" / "audit.db", state_dir=tmp_path)
    chain.append(category="execution", action="turn.run", workspace_id="ws-purge")
    chain.close()

    # Dry run leaves data intact
    dry = purge_workspace_data("ws-purge", state_dir=tmp_path, dry_run=True)
    assert dry["usage_events_anonymized"] == 1
    assert dry["subscriptions_deleted"] == 1
    assert dry["sessions_deleted"] == 1
    assert proj_dir.exists() and sess_dir.exists()

    # 2) REST route POST /api/workspaces/{workspace_id}/purge enforces admin/owner role
    app = FastAPI()
    current_auth: dict = {"val": {
        "speaker_kind": "api_key",
        "speaker_id": "api_key/k1",
        "speaker_display": "Member One",
        "principal_id": "member-1",
        "authority_tier": "paired",
        "interaction": "non-interactive",
        "role": "member",
        "scopes": ["projects:write"],
        "workspace_id": "ws-purge",
    }}

    @app.middleware("http")
    async def _inject(request: Request, call_next):
        request.scope.setdefault("state", {})["authority"] = current_auth["val"]
        return await call_next(request)

    register_projects_routes(app)

    async def _call_purge():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r_forbidden = await client.post("/api/workspaces/ws-purge/purge", json={})
            assert r_forbidden.status_code == 403
            current_auth["val"] = owner_authority("owner/install/0123456789abcdef")
            r_ok = await client.post("/api/workspaces/ws-purge/purge", json={"anonymize_audit": True})
            assert r_ok.status_code == 200
            body = r_ok.json()
            assert body["ok"] is True
            assert body["usage_events_anonymized"] == 1
            assert body["subscriptions_deleted"] == 1
            assert body["files_removed"] >= 2

    asyncio.run(_call_purge())
    assert not proj_dir.exists()
    assert not sess_dir.exists() and other_dir.exists()

    conn = sqlite3.connect(str(tmp_path / "usage.db"))
    rows = conn.execute("SELECT workspace_id, principal_id FROM usage_events").fetchall()
    conn.close()
    assert len(rows) == 1 and str(rows[0][0]).startswith("redacted:")

    chain2 = AuditChainStore(tmp_path / "audit" / "audit.db", state_dir=tmp_path)
    assert chain2.verify_chain().valid is True
    chain2.close()

    # 3) IdleResourceReaper retention slot
    reaper = IdleResourceReaper(
        lsp_reaper=lambda _: [],
        mcp_reaper=lambda _: [],
        docker_reaper=lambda **_: [],
        worktree_reaper=lambda **_: [],
        retention_reaper=lambda: 3,
    )
    rep = reaper.run_once()
    assert rep.retention_purged == 3

    # 4) WebhookDeliveryWorker retries 503 -> 200 and dead-letters exhausted failures + scrubs PII + sends traceparent
    wh2 = WebhookStore(tmp_path / "webhooks2.db", state_dir=tmp_path)
    sub_ok, _ = wh2.create_subscription("https://93.184.216.34/ok", event_types=["turn.*"], workspace_id="ws-2")
    attempts_seen: dict[str, list[tuple[dict[str, str], dict]]] = {}
    calls_for_ok = {"n": 0}

    def _sender(url: str, headers: dict[str, str], body: bytes) -> tuple[int, str | None]:
        parsed = json.loads(body.decode("utf-8"))
        attempts_seen.setdefault(url, []).append((dict(headers), parsed))
        calls_for_ok["n"] += 1
        if calls_for_ok["n"] == 1:
            return 503, "temporary outage"
        return 200, None

    disp = WebhookDispatcher(wh2, sender=_sender, backoff_base_s=0.0)
    lock_adp = LocalSQLiteStateAdapter(tmp_path / "wh_locks.db")
    worker = WebhookDeliveryWorker(wh2, disp, poll_interval_s=0.1, lock_adapter=lock_adp, worker_id="w1")
    with bind_trace_context(trace_id="4bf92f3577b34da6a3ce929d0e0e4736", span_id="00f067aa0ba902b7"):
        queued = disp.enqueue_event(
            SimpleNamespace(type="turn.done", id="ev-1", payload={"email": "pii@example.com"}),
            max_attempts=2,
        )
        assert len(queued) == 1 and queued[0].status == "pending"
        first = worker.run_once()
        assert len(first) == 1 and first[0].status == "pending" and first[0].attempts == 1
        assert attempts_seen[sub_ok.url][0][1]["payload"]["email"] == "[email redacted]"
        assert attempts_seen[sub_ok.url][0][0]["traceparent"] == "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"

    second = worker.run_once()
    assert len(second) == 1 and second[0].status == "delivered" and worker.status()["delivered_total"] == 1

    # Exhaust max_attempts -> dead_lettered
    disp_fail = WebhookDispatcher(wh2, sender=lambda _u, _h, _b: (502, "bad gateway"), backoff_base_s=0.0)
    worker_fail = WebhookDeliveryWorker(wh2, disp_fail, poll_interval_s=0.1)
    q2 = disp_fail.enqueue_event(SimpleNamespace(type="turn.err", id="ev-2", payload={}), max_attempts=2)
    assert len(q2) == 1
    assert worker_fail.run_once()[0].status == "pending"
    assert worker_fail.run_once()[0].status == "dead_lettered"
    assert get_webhook_worker_status()["running"] is False
    lock_adp.close()
    wh2.close()
