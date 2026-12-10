"""Unit tests for Wave 6E: Observability metrics export, W3C traceparent, multi-tenant rate limiting, and bench."""
from __future__ import annotations

import asyncio
import json
import logging

from openprogram.interfaces.server.rate_limit import (
    RateLimitMiddleware,
    TenantQuotaPolicy,
    TenantRateLimiter,
)
from openprogram.operations.telemetry.metrics_export import (
    RuntimeMetricsRegistry,
    TraceJsonFormatter,
    bind_trace_context,
    format_traceparent,
    get_metrics_registry,
    parse_traceparent,
    reset_metrics_registry,
)
from scripts.testing.perf import backend_bench


def test_metrics_registry_quantiles_and_prometheus_format():
    reg = RuntimeMetricsRegistry()
    reg.inc("op_requests_total", 2.0, labels={"route": "/api/chat", "status": "200"})
    reg.set_gauge("op_active_ws", 5.0)
    for ms in (10.0, 20.0, 30.0, 40.0, 100.0):
        reg.observe("op_turn_duration_ms", ms, labels={"agent": "main"})

    stats = reg.summary("op_turn_duration_ms", labels={"agent": "main"})
    assert stats["count"] == 5
    assert stats["sum"] == 200.0
    assert stats["p50"] == 30.0
    assert stats["p95"] > 40.0

    prom = reg.render_prometheus()
    assert "# TYPE op_requests_total counter" in prom
    assert 'op_requests_total{route="/api/chat",status="200"} 2' in prom
    assert "# TYPE op_active_ws gauge" in prom
    assert "op_active_ws 5" in prom
    assert 'op_turn_duration_ms{agent="main",quantile="0.5"} 30' in prom
    assert 'op_turn_duration_ms_count{agent="main"} 5' in prom


def test_traceparent_parsing_and_structured_json_logging():
    tid = "4bf92f3577b34da6a3ce929d0e0e4736"
    sid = "00f067aa0ba902b7"
    hdr = format_traceparent(tid, sid, "01")
    assert parse_traceparent(hdr) == (tid, sid, "01")
    assert parse_traceparent("00-" + "0" * 32 + "-" + sid + "-01") is None
    assert parse_traceparent("bad-header") is None

    fmt = TraceJsonFormatter()
    rec = logging.LogRecord(
        name="openprogram.test",
        level=logging.INFO,
        pathname="x.py",
        lineno=1,
        msg="hello %s",
        args=("world",),
        exc_info=None,
    )
    with bind_trace_context(trace_id=tid, span_id=sid, tenant_id="acme"):
        parsed = json.loads(fmt.format(rec))
    assert parsed["trace_id"] == tid
    assert parsed["span_id"] == sid
    assert parsed["tenant_id"] == "acme"
    assert parsed["message"] == "hello world"


def test_tenant_rate_limiter_rpm_burst_concurrency_and_tpm():
    now = {"t": 100.0}
    limiter = TenantRateLimiter(
        default_policy=TenantQuotaPolicy(rpm=60, burst=2, max_concurrent=2, tpm=100),
        clock=lambda: now["t"],
    )

    with limiter.guard("t1") as r1:
        assert r1.allowed and r1.remaining == 1
        with limiter.guard("t1") as r2:
            assert r2.allowed and r2.remaining == 0
            # Concurrency cap hit before 3rd request allowed.
            r3 = limiter.acquire("t1")
            assert not r3.allowed and r3.reason == "concurrency_limit"

    # Burst exhausted now (0 tokens left).
    r4 = limiter.acquire("t1")
    assert not r4.allowed and r4.reason == "rpm_exceeded"
    assert int(r4.headers()["Retry-After"]) >= 1

    # Advancing clock 2 seconds at 60 RPM refills 2 tokens.
    now["t"] += 2.0
    with limiter.guard("t1") as r5:
        assert r5.allowed

    # Rolling 60s TPM quota enforces budget and resets after window.
    assert limiter.consume_tokens("t1", 70).allowed is True
    denied_tpm = limiter.consume_tokens("t1", 40)
    assert not denied_tpm.allowed and denied_tpm.reason == "tpm_exceeded"
    now["t"] += 61.0
    assert limiter.consume_tokens("t1", 40).allowed is True


def test_rate_limit_middleware_and_metrics_singleton():
    reset_metrics_registry()
    reg = get_metrics_registry()
    reg.inc("boot_checks_total")

    async def _app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    limiter = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=60, burst=1, max_concurrent=2))
    mw = RateLimitMiddleware(_app, limiter)

    async def _call(path: str):
        sent: list[dict] = []

        async def _send(msg):
            sent.append(msg)

        await mw({"type": "http", "path": path, "headers": [(b"x-tenant-id", b"org1")]}, lambda: None, _send)
        return sent

    async def _scenario():
        # /healthz bypasses rate limiting cleanly.
        assert (await _call("/healthz"))[0]["status"] == 200
        res1 = await _call("/api/chat")
        assert res1[0]["status"] == 200
        hdrs = dict(res1[0]["headers"])
        assert b"x-ratelimit-limit" in hdrs
        # 2nd burst request returns 429 cleanly.
        res2 = await _call("/api/chat")
        assert res2[0]["status"] == 429

    asyncio.run(_scenario())
    assert "boot_checks_total 1" in get_metrics_registry().render_prometheus()
    reset_metrics_registry()


def test_backend_benchmark_harness_runs_cleanly(tmp_path):
    report = backend_bench.run_benchmarks(scale="small", work_dir=tmp_path)
    names = {row["name"] for row in report["benchmarks"]}
    assert {
        "memory_bm25_search",
        "ws_replay_record_and_slice",
        "work_board_create_and_claim",
        "tenant_rate_limiter_guard",
        "metrics_registry_observe",
    } <= names
    assert all(row["ops_per_sec"] > 0 for row in report["benchmarks"])


def test_rate_limiter_spoofing_ws_burst_clamp_tpm_cap_and_eviction():
    import pytest

    now = {"t": 100.0}
    limiter = TenantRateLimiter(
        default_policy=TenantQuotaPolicy(rpm=60, burst=5, max_concurrent=2, tpm=50),
        clock=lambda: now["t"],
        max_tenants=3,
    )
    # set_policy clamps existing bucket tokens down immediately.
    assert limiter.acquire("clamp").allowed is True
    limiter.release("clamp")
    limiter.set_policy("clamp", TenantQuotaPolicy(rpm=60, burst=1, max_concurrent=2, tpm=50))
    assert limiter.snapshot("clamp")["remaining_burst"] == 1

    # Single request exceeding tpm returns charge_exceeds_tpm_limit with retry_after_s=0.0.
    huge = limiter.consume_tokens("clamp", 51)
    assert not huge.allowed
    assert huge.reason == "charge_exceeds_tpm_limit"
    assert huge.retry_after_s == 0.0

    # Idle tenant eviction keeps tracked states bounded to max_tenants.
    for idx, tid in enumerate(("u1", "u2", "u3", "u4")):
        now["t"] += 1.0 + idx
        assert limiter.acquire(tid).allowed is True
        limiter.release(tid)
    assert len(limiter._states) <= 3

    async def _ok_app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    # Default trust_tenant_header=False ignores spoofed X-Tenant-Id and shares client IP quota.
    strict_limiter = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=60, burst=1, max_concurrent=2))
    mw_untrusted = RateLimitMiddleware(_ok_app, strict_limiter)
    mw_trusted = RateLimitMiddleware(_ok_app, strict_limiter, trust_tenant_header=True)

    async def _run_mw():
        async def _http(mw, headers, client=("10.0.0.1", 1234)):
            sent: list[dict] = []

            async def _send(msg: dict) -> None:
                sent.append(msg)

            await mw(
                {"type": "http", "path": "/api/chat", "headers": headers, "client": client},
                lambda: None,
                _send,
            )
            return sent

        r1 = await _http(mw_untrusted, [(b"x-tenant-id", b"spoof-a")])
        r2 = await _http(mw_untrusted, [(b"x-tenant-id", b"spoof-b")])
        assert r1[0]["status"] == 200
        assert r2[0]["status"] == 429  # Same client IP shares bucket when header is untrusted.

        # Trusted mode honors X-Tenant-Id for isolated tenant bucket and enforces WS handshakes.
        r3 = await _http(mw_trusted, [(b"x-tenant-id", b"real-ws-tenant")])
        assert r3[0]["status"] == 200
        ws_sent: list[dict] = []

        async def _ws_send(msg: dict) -> None:
            ws_sent.append(msg)

        await mw_trusted(
            {"type": "websocket", "path": "/ws", "headers": [(b"x-tenant-id", b"real-ws-tenant")]},
            lambda: None,
            _ws_send,
        )
        assert ws_sent == [{"type": "websocket.close", "code": 1008, "reason": "rpm_exceeded"}]

    asyncio.run(_run_mw())

    # Metrics sanitization, reserved quantile guard, cross-type collision, \r escaping, and /api/metrics route.
    reset_metrics_registry()
    reg = get_metrics_registry()
    reg.inc("http-requests.total", 3, labels={"http.method": "GET\rX-Evil"})
    with pytest.raises(ValueError, match="quantile"):
        reg.observe("latency_ms", 5.0, labels={"quantile": "0.5"})
    with pytest.raises(ValueError, match="already registered"):
        reg.set_gauge("http_requests_total", 1.0)
    rendered = reg.render_prometheus()
    assert 'http_requests_total{http_method="GET\\rX-Evil"} 3' in rendered

    from fastapi import FastAPI
    from openprogram.interfaces.server.routes.settings import system as system_routes

    mini_app = FastAPI()
    system_routes.register(mini_app)

    async def _call_metrics():
        sent: list[dict] = []

        async def _recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg: dict) -> None:
            sent.append(msg)

        await mini_app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/api/metrics",
                "raw_path": b"/api/metrics",
                "query_string": b"",
                "headers": [],
                "client": ("127.0.0.1", 18100),
                "server": ("127.0.0.1", 18100),
            },
            _recv,
            _send,
        )
        return sent

    http_msgs = asyncio.run(_call_metrics())
    assert http_msgs[0]["status"] == 200
    body = b"".join(m.get("body", b"") for m in http_msgs if m["type"] == "http.response.body").decode("utf-8")
    assert "http_requests_total" in body
    reset_metrics_registry()
