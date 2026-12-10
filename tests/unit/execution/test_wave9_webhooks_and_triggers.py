"""Unit tests for Wave 9C: Outbound signed webhooks, SSRF guard, DLQ replay, and inbound triggers."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time

from fastapi import FastAPI
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.execution import webhooks as webhook_routes
from openprogram.runtime.events import Event
from openprogram.runtime.events.triggers import (
    reset_trigger_store,
)
from openprogram.runtime.events.webhooks import (
    WebhookDispatcher,
    WebhookStore,
    reset_webhook_store,
    sign_webhook_payload,
)
from openprogram.runtime.execution.store import ExecutionStore
from openprogram.runtime.execution.workflow_engine import (
    WorkflowDefinition,
    WorkflowEngine,
    WorkflowRegistry,
    WorkflowStateStore,
    get_workflow_engine,
    reset_workflow_engine,
)
from openprogram.runtime.execution.workflows import StepDefinition
from openprogram.runtime.scheduler.hooks import verify_provider_signature
from openprogram.host.security.backend_endpoint import _base64url_no_pad


async def _call_asgi(
    app,
    method: str,
    path: str,
    *,
    body: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
) -> tuple[int, dict]:
    sent: list[dict] = []
    calls = 0

    async def _recv():
        nonlocal calls
        calls += 1
        return {"type": "http.request", "body": body, "more_body": False} if calls == 1 else {"type": "http.disconnect"}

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
            "query_string": b"",
            "headers": headers or [],
            "state": {},
            "client": ("127.0.0.1", 18100),
            "server": ("127.0.0.1", 18100),
        },
        _recv,
        _send,
    )
    raw_text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    return sent[0]["status"], (json.loads(raw_text) if raw_text else {})


def test_outbound_webhook_ssrf_signing_dlq_and_replay(tmp_path):
    store = WebhookStore(tmp_path / "webhooks" / "webhooks.db")
    # SSRF rejects loopback / metadata targets by default.
    with pytest.raises(ValueError, match="rejected"):
        store.create_subscription("http://127.0.0.1:9999/hook", event_types=["workflow_*"])
    with pytest.raises(ValueError, match="rejected"):
        store.create_subscription("http://169.254.169.254/latest/meta-data", event_types=["*"])

    sub, secret = store.create_subscription(
        "https://hooks.example.com/events",
        event_types=["workflow_*"],
        secret="whsec_unit_secret",
        allow_private_urls=True,
    )

    attempts: list[dict[str, str]] = []
    should_fail = {"flag": True}

    def _mock_sender(url: str, hdrs: dict[str, str], payload: bytes):
        attempts.append({"url": url, **hdrs, "body": payload.decode("utf-8")})
        ts = int(hdrs["X-OpenProgram-Timestamp"])
        assert hdrs["X-OpenProgram-Signature-256"] == sign_webhook_payload(secret, ts, payload)
        if should_fail["flag"]:
            return 502, "HTTP 502"
        return 200, None

    dispatcher = WebhookDispatcher(store, sender=_mock_sender, allow_private_urls=True, backoff_base_s=0.0)
    ev = Event(id="ev-1", ts=time.time(), type="workflow_completed", origin="runtime", payload={"run_id": "r1"})
    deliveries = dispatcher.dispatch_event(ev, max_attempts=2)
    assert len(deliveries) == 1
    assert deliveries[0].status == "dead_lettered"
    assert deliveries[0].attempts == 2
    assert len(store.list_dlq()) == 1

    should_fail["flag"] = False
    replayed = dispatcher.replay_dlq(deliveries[0].delivery_id)
    assert replayed.status == "delivered"
    assert store.list_dlq() == []


def test_multi_provider_signatures_and_inbound_trigger_router(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_webhook_store()
    reset_trigger_store()
    reset_workflow_engine()

    # Verify Slack + Linear signature helpers.
    slack_ts = str(int(1_700_000_000))
    slack_body = b'{"event":{"type":"app_mention"}}'
    slack_sig = "v0=" + hmac.new(b"slk_sec", f"v0:{slack_ts}:".encode() + slack_body, hashlib.sha256).hexdigest()
    ok_slack, _ = verify_provider_signature(
        "slack", "slk_sec", {"x-slack-request-timestamp": slack_ts, "x-slack-signature": slack_sig}, slack_body, now=1_700_000_010.0
    )
    assert ok_slack is True
    bad_replay, _ = verify_provider_signature(
        "slack", "slk_sec", {"x-slack-request-timestamp": slack_ts, "x-slack-signature": slack_sig}, slack_body, now=1_700_001_000.0
    )
    assert bad_replay is False

    lin_body = b'{"action":"create"}'
    lin_sig = hmac.new(b"lin_sec", lin_body, hashlib.sha256).hexdigest()
    assert verify_provider_signature("linear", "lin_sec", {"linear-signature": lin_sig}, lin_body)[0] is True

    # Register real workflow engine and mount routes behind OwnerAuthMiddleware.
    exec_store = ExecutionStore(tmp_path / "exec.sqlite")
    wf_store = WorkflowStateStore(tmp_path / "wf.sqlite")
    reg = WorkflowRegistry()
    seen_runs: list[dict] = []

    def _wf_steps(inp):
        seen_runs.append(inp)
        return [StepDefinition(name="handle", fn=lambda data: {"ok": True})]

    reg.register(WorkflowDefinition(name="on-gh-push", steps_factory=_wf_steps, max_retries=0))
    engine = WorkflowEngine(registry=reg, state_store=wf_store, execution_store=exec_store)
    monkeypatch.setattr("openprogram.runtime.execution.workflow_engine.get_workflow_engine", lambda: engine)

    raw_token = b"z" * 32
    auth_state = OwnerAuthState.from_raw_token(
        raw_token,
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=("http://127.0.0.1:18100",),
    )
    owner_bearer = _base64url_no_pad(raw_token)
    app = FastAPI()
    webhook_routes.register(app)
    wrapped = OwnerAuthMiddleware(app, auth_state)

    async def _run():
        st_tr, tr_body = await _call_asgi(
            wrapped,
            "POST",
            "/api/triggers",
            body=json.dumps({
                "name": "gh-main-push",
                "source": "github",
                "event_type": "push",
                "workflow_name": "on-gh-push",
                "filter_expr": {"ref": "refs/heads/main"},
                "secret": "gh_hook_secret",
            }).encode("utf-8"),
            headers=[
                (b"host", b"127.0.0.1:18100"),
                (b"authorization", f"Bearer {owner_bearer}".encode("utf-8")),
                (b"content-type", b"application/json"),
            ],
        )
        assert st_tr == 201
        trig_id = tr_body["trigger"]["trigger_id"]

        hook_payload = json.dumps({"ref": "refs/heads/main", "after": "abc123"}).encode("utf-8")
        good_sig = "sha256=" + hmac.new(b"gh_hook_secret", hook_payload, hashlib.sha256).hexdigest()

        # Bad signature denied without owner auth (401).
        st_bad, _ = await _call_asgi(
            wrapped,
            "POST",
            f"/hooks/triggers/{trig_id}",
            body=hook_payload,
            headers=[(b"host", b"127.0.0.1:18100"), (b"x-github-event", b"push"), (b"x-hub-signature-256", b"sha256=bad")],
        )
        assert st_bad == 401

        # Valid GitHub webhook without owner auth runs workflow once and deduplicates repeat delivery!
        hdrs = [
            (b"host", b"127.0.0.1:18100"),
            (b"x-github-event", b"push"),
            (b"x-github-delivery", b"deliv-42"),
            (b"x-hub-signature-256", good_sig.encode("ascii")),
        ]
        st_ok, ok_body = await _call_asgi(wrapped, "POST", f"/hooks/triggers/{trig_id}", body=hook_payload, headers=hdrs)
        assert st_ok == 200 and ok_body["matched"] is True and ok_body["deduplicated"] is False
        st_dup, dup_body = await _call_asgi(wrapped, "POST", f"/hooks/triggers/{trig_id}", body=hook_payload, headers=hdrs)
        assert st_dup == 200 and dup_body["deduplicated"] is True
        assert dup_body["execution_id"] == ok_body["execution_id"]
        assert len(seen_runs) == 1

    try:
        asyncio.run(_run())
        assert callable(get_workflow_engine)
    finally:
        reset_webhook_store()
        reset_trigger_store()
        reset_workflow_engine()
