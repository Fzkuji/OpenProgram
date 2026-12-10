"""Unit tests for Wave 7A: in-process Prometheus bus collector, traceparent HTTP/WS hooks, and quota env config."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from openprogram.interfaces.server.rate_limit import (
    TenantQuotaPolicy,
    forward_usage_to_default_limiter,
    get_default_rate_limiter,
    rate_limiter_from_env,
    reset_default_rate_limiter,
    trust_tenant_header_from_env,
)
from openprogram.interfaces.server.server_runtime.slow_replies import (
    SlowReplyMiddleware,
    note_ws_action,
)
from openprogram.models.usage.ledger import UsageEvent
from openprogram.models.usage.recorder import run_usage_hooks
from openprogram.operations.telemetry import (
    install_runtime_metrics,
    register_usage_observer,
    shutdown_runtime_metrics,
    unregister_usage_observer,
)
from openprogram.operations.telemetry.metrics_export import (
    get_metrics_registry,
    parse_traceparent,
    reset_metrics_registry,
)
from openprogram.runtime.events.bus import EventBus, make_event


def test_in_process_runtime_metrics_collects_bus_and_usage_events():
    reset_metrics_registry()
    shutdown_runtime_metrics()
    bus = EventBus()
    assert install_runtime_metrics(bus=bus) is True
    try:
        bus.emit(make_event("session.start", "chat", {"session_id": "s1"}))
        bus.emit(make_event("turn.start", "agent", {"assistant_msg_id": "m1", "session_id": "s1"}))
        bus.emit(make_event("tool.before", "tool", {"tool_call_id": "c1", "tool": "read"}))
        bus.emit(make_event("tool.after", "tool", {"tool_call_id": "c1", "tool": "read", "is_error": False}))
        bus.emit(make_event("turn.end", "agent", {"assistant_msg_id": "m1", "session_id": "s1"}))

        observed_custom: list[int] = []

        def _extra_obs(usage) -> None:
            observed_custom.append(int(usage.input_tokens))

        register_usage_observer(_extra_obs)
        try:
            run_usage_hooks(
                UsageEvent(
                    session_id="s1",
                    provider="anthropic",
                    model_id="claude-sonnet-4-6",
                    input_tokens=120,
                    output_tokens=45,
                    cost_total=0.0025,
                )
            )
        finally:
            unregister_usage_observer(_extra_obs)

        assert observed_custom == [120]
        prom = get_metrics_registry().render_prometheus()
        assert "openprogram_sessions_started_total 1" in prom
        assert 'openprogram_turns_total{status="completed"} 1' in prom
        assert 'openprogram_tool_calls_total{status="ok",tool="read"} 1' in prom
        assert 'openprogram_model_requests_total{model="claude-sonnet-4-6",provider="anthropic"} 1' in prom
        assert 'openprogram_tokens_total{direction="in"} 120' in prom
        assert 'openprogram_tokens_total{direction="out"} 45' in prom
    finally:
        shutdown_runtime_metrics()
        reset_metrics_registry()


def test_slow_reply_middleware_records_traceparent_http_and_ws_metrics():
    reset_metrics_registry()

    async def _app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = SlowReplyMiddleware(_app, threshold=99.0, record=lambda *_a, **_k: None)
    incoming_tid = "4bf92f3577b34da6a3ce929d0e0e4736"
    sent: list[dict] = []

    async def _send(msg):
        sent.append(msg)

    asyncio.run(
        mw(
            {
                "type": "http",
                "method": "GET",
                "path": "/api/sessions/0123456789abcdef",
                "route": SimpleNamespace(path="/api/sessions/:id"),
                "headers": [(b"traceparent", f"00-{incoming_tid}-00f067aa0ba902b7-01".encode("ascii"))],
            },
            lambda: None,
            _send,
        )
    )
    asyncio.run(
        mw(
            {
                "type": "http",
                "method": "GET",
                "path": "/random/unmatched/probe",
                "headers": [],
            },
            lambda: None,
            _send,
        )
    )
    resp_hdrs = {k.lower(): v for k, v in sent[0]["headers"]}
    parsed = parse_traceparent(resp_hdrs[b"traceparent"].decode("ascii"))
    assert parsed is not None and parsed[0] == incoming_tid

    note_ws_action("chat_send", 0.015, side=False)
    prom = get_metrics_registry().render_prometheus()
    assert 'openprogram_http_requests_total{method="GET",route="/api/sessions/:id",status="200"} 1' in prom
    assert 'openprogram_http_requests_total{method="GET",route="(unmatched)",status="200"} 1' in prom
    assert 'openprogram_ws_actions_total{action="chat_send",side="false"} 1' in prom
    reset_metrics_registry()

    from openprogram.operations.telemetry.metrics_export import RuntimeMetricsRegistry

    capped = RuntimeMetricsRegistry(max_series=16)
    for i in range(40):
        capped.inc("capped_counter", 1.0, labels={"id": str(i)})
    assert len(capped._counters) <= 16


def test_rate_limiter_env_config_and_usage_forwarding(monkeypatch):
    reset_default_rate_limiter()
    try:
        monkeypatch.setenv("OPENPROGRAM_RATE_LIMIT_RPM", "120")
        monkeypatch.setenv("OPENPROGRAM_RATE_LIMIT_BURST", "3")
        monkeypatch.setenv("OPENPROGRAM_RATE_LIMIT_MAX_CONCURRENT", "4")
        monkeypatch.setenv("OPENPROGRAM_RATE_LIMIT_TPM", "100")
        monkeypatch.setenv("OPENPROGRAM_TRUST_TENANT_HEADER", "true")

        assert trust_tenant_header_from_env() is True
        limiter = get_default_rate_limiter()
        assert limiter._default_policy == TenantQuotaPolicy(rpm=120, burst=3, max_concurrent=4, tpm=100)

        forward_usage_to_default_limiter(
            SimpleNamespace(input_tokens=40, output_tokens=20, principal_id="tenant-a")
        )
        assert limiter.snapshot("tenant-a")["tpm_used"] == 60
        r_over = limiter.consume_tokens("tenant-a", 50)
        assert not r_over.allowed and r_over.reason == "tpm_exceeded"

        env_built = rate_limiter_from_env()
        assert env_built._default_policy.tpm == 100
    finally:
        reset_default_rate_limiter()
