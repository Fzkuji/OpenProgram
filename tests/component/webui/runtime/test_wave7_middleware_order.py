"""Component tests for Wave 7A: middleware ordering (OwnerAuth -> RateLimit), traceparent, and /api/metrics."""
from __future__ import annotations

from fastapi.testclient import TestClient

from openprogram.interfaces.server.owner_auth import OwnerAuthState
from openprogram.interfaces.server.rate_limit import reset_default_rate_limiter
from openprogram.interfaces.server.server import create_app
from openprogram.operations.telemetry import shutdown_runtime_metrics
from openprogram.operations.telemetry.metrics_export import (
    parse_traceparent,
    reset_metrics_registry,
)


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def test_middleware_auth_runs_before_rate_limit_and_metrics_are_live(monkeypatch):
    reset_metrics_registry()
    shutdown_runtime_metrics()
    reset_default_rate_limiter()
    monkeypatch.setenv("OPENPROGRAM_RATE_LIMIT_RPM", "60")
    monkeypatch.setenv("OPENPROGRAM_RATE_LIMIT_BURST", "1")
    monkeypatch.setenv("OPENPROGRAM_RATE_LIMIT_MAX_CONCURRENT", "4")

    state = _auth_state()
    app = create_app(owner_auth=state)
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"

    try:
        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            # Unauthenticated request to /api/diagnostics must return 401 BEFORE RateLimit consumes quota.
            unauth = client.get("/api/diagnostics")
            assert unauth.status_code == 401

            headers = {
                "Authorization": f"Bearer {state.token}",
                "traceparent": f"00-{trace_id}-00f067aa0ba902b7-01",
                "X-Tenant-Id": "attacker-spoof-1",
            }
            first = client.get("/api/diagnostics", headers=headers)
            assert first.status_code == 200
            assert "X-RateLimit-Limit" in first.headers
            parsed = parse_traceparent(first.headers.get("traceparent"))
            assert parsed is not None and parsed[0] == trace_id

            # Rotating X-Tenant-Id must NOT bypass burst limit for the same authenticated principal.
            second = client.get(
                "/api/diagnostics",
                headers={**headers, "X-Tenant-Id": "attacker-spoof-2"},
            )
            assert second.status_code == 429
            assert second.json()["reason"] == "rpm_exceeded"

            # /healthz and /api/metrics stay exempt from rate limiting and expose live counters/gauges.
            health = client.get("/healthz")
            assert health.status_code == 200
            metrics = client.get("/api/metrics", headers={"Authorization": f"Bearer {state.token}"})
            assert metrics.status_code == 200
            text = metrics.text
            assert 'openprogram_http_requests_total{method="GET",route="/api/diagnostics",status="200"} 1' in text
            assert "openprogram_ws_connections" in text
            assert "openprogram_ws_queued_frames" in text
    finally:
        shutdown_runtime_metrics()
        reset_default_rate_limiter()
        reset_metrics_registry()
