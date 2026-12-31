"""Telemetry sent as OTLP JSON, and data loss prevention on the routes and between Workers."""
from __future__ import annotations

import asyncio
import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes import openai_compatible
from openprogram.interfaces.server.routes.identity import dlp as dlp_routes
from openprogram.models.usage.event import UsageEvent
from openprogram.operations.telemetry import exporters
from openprogram.operations.telemetry.config import TelemetryConfig
from openprogram.operations.telemetry.recorder import TelemetryRecorder
from openprogram.state.store import _current_turn_id
from openprogram.runtime.events import create_event_bus, make_event
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter
from openprogram.state.safeguards.dlp import (
    AnomalyDetector,
    DLPPolicy,
    DLPPolicyEngine,
    get_dlp_engine,
    reset_anomaly_detector,
    reset_dlp_engine,
)
from tests.component.operations.limited_sign_in import limited_sign_in  # noqa: F401


class _FakeTurnRun:
    def __init__(self, session_id: str, events: list[tuple[str, object]]) -> None:
        self.session_id = session_id
        self._events = list(events)
        self.left = False

    async def events(self):
        for item in self._events:
            yield item

    def leave(self) -> None:
        self.left = True


def _setup_state_env(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    return tmp_path / "state"


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )


def test_wave14e_zero_dep_otlp_http_json_exporter_and_hierarchical_spans(monkeypatch) -> None:
    posted: list[tuple[str, dict]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        posted.append((str(request.url.path), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={})

    transport = httpx.MockTransport(_handler)
    cfg = TelemetryConfig(
        enabled=True,
        endpoint="http://127.0.0.1:4318",
        protocol="http/json",
        headers={"x-api-key": "otel-secret"},
        traces=True,
        metrics=True,
    )
    providers = exporters.build(cfg, http_transport_override=transport)
    rec = TelemetryRecorder(providers.tracer(), providers.meter())
    bus = create_event_bus()
    rec.attach(bus)

    def _emit(ev_type: str, payload: dict, ts: float, **meta) -> None:
        ev = make_event(ev_type, "system", payload, {"session": "sess-1", **meta})
        bus.emit(dataclasses.replace(ev, ts=ts))

    # Turn + LLM + Tool hierarchical spans
    tid_hex = "a" * 32
    _emit("turn.start", {"session_id": "sess-1", "user_msg_id": "u1", "assistant_msg_id": "a1", "trace_id": tid_hex}, 100.0)
    _emit("model.response_started", {"request_id": "req-1"}, 100.1, turn="a1")
    tok = _current_turn_id.set("a1")
    try:
        rec.on_usage(UsageEvent(
            ts=100.3,
            session_id="sess-1",
            provider="anthropic",
            model_id="claude-sonnet-4",
            call_kind="chat",
            input_tokens=120,
            output_tokens=60,
            cost_total=0.015,
        ))
    finally:
        _current_turn_id.reset(tok)
    _emit("model.response_completed", {"request_id": "req-1", "status": "completed"}, 100.4, turn="a1")
    _emit("tool.before", {"tool_call_id": "tc-1", "tool": "grep"}, 100.5, turn="a1")
    _emit("tool.after", {"tool_call_id": "tc-1", "tool": "grep", "is_error": False, "result_text": "hit"}, 100.8, turn="a1")
    _emit("turn.end", {"assistant_msg_id": "a1"}, 101.0)

    assert providers.flush() is True
    providers.shutdown()

    trace_posts = [body for path, body in posted if path == "/v1/traces"]
    metric_posts = [body for path, body in posted if path == "/v1/metrics"]
    assert trace_posts and metric_posts

    otlp_spans = trace_posts[0]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    span_names = {sp["name"] for sp in otlp_spans}
    assert "invoke_agent openprogram" in span_names
    assert "chat claude-sonnet-4" in span_names
    assert "execute_tool grep" in span_names
    # Parent-child linkage preserved in OTLP JSON
    child_llm = next(sp for sp in otlp_spans if sp["name"] == "chat claude-sonnet-4")
    assert "parentSpanId" in child_llm and child_llm["traceId"] == tid_hex

    otlp_metrics = metric_posts[0]["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    metric_names = {m["name"] for m in otlp_metrics}
    assert "openprogram.turn.count" in metric_names
    assert "openprogram.token.usage" in metric_names

    # Verify http/protobuf seamlessly falls back to http/json if opentelemetry.sdk is absent
    real_import = __import__

    def _deny_otel_sdk(name, *args, **kwargs):
        if name.startswith("opentelemetry"):
            raise ImportError("no opentelemetry installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr("builtins.__import__", _deny_otel_sdk)
    pb_cfg = TelemetryConfig(enabled=True, endpoint="http://127.0.0.1:4318", protocol="http/protobuf")
    fallback_providers = exporters.build(pb_cfg, http_transport_override=transport)
    assert isinstance(fallback_providers.tracer_provider, exporters.OTLPJsonTracerProvider)


def test_wave14e_persistent_dlp_distributed_anomaly_rest_and_v1_wiring(tmp_path: Path, monkeypatch, limited_sign_in) -> None:  # noqa: F811
    state = _setup_state_env(monkeypatch, tmp_path)
    reset_dlp_engine()
    reset_anomaly_detector()

    try:
        # 1. Persistent DLPPolicyEngine survives close/reopen
        db_file = tmp_path / "dlp.sqlite"
        eng1 = DLPPolicyEngine(db_path=db_file)
        try:
            eng1.set_policy(
                DLPPolicy(enabled=True, mode="redact", custom_patterns=(("internal_id", r"INT-\d{4}"),)),
                workspace_id="ws-p",
            )
        finally:
            eng1.close()

        eng2 = DLPPolicyEngine(db_path=db_file)
        try:
            pol = eng2.get_policy(workspace_id="ws-p")
            assert pol.enabled is True and pol.mode == "redact"
            assert pol.custom_patterns == (("internal_id", r"INT-\d{4}"),)
            dec = eng2.inspect_text("leak INT-1234 here", workspace_id="ws-p")
            assert dec.matched and "[DLP REDACTED]" in dec.sanitized_text
            assert eng2.delete_policy(workspace_id="ws-p") is True
        finally:
            eng2.close()

        # 2. Multi-worker AnomalyDetector backed by shared RateLimitCountersAdapter
        adapter = LocalSQLiteStateAdapter(state / "shared_rl.db")
        try:
            now_box = [1000.0]
            det1 = AnomalyDetector(
                window_seconds=60.0,
                max_dlp_hits_per_window=3,
                max_cost_per_window_usd=1.0,
                clock=lambda: now_box[0],
                counter_adapter=adapter,
            )
            det2 = AnomalyDetector(
                window_seconds=60.0,
                max_dlp_hits_per_window=3,
                max_cost_per_window_usd=1.0,
                clock=lambda: now_box[0],
                counter_adapter=adapter,
            )
            assert det1.record_event("user-x", dlp_hits=2, cost_usd=0.6) == []
            alerts = det2.record_event("user-x", dlp_hits=1, cost_usd=0.5)
            kinds = {a.kind for a in alerts}
            assert "dlp_burst" in kinds
            assert "cost_spike" in kinds
        finally:
            adapter.close()

        # 3. REST /api/identity/dlp CRUD + RBAC + dry-run inspect
        raw_app = FastAPI()
        raw_app.include_router(dlp_routes.router)
        app = OwnerAuthMiddleware(raw_app, auth_state=_auth_state())

        client_a = limited_sign_in("dlp:read", "dlp:write", workspace_id="ws-dlp-a")
        client_b = limited_sign_in("dlp:read", "dlp:write", workspace_id="ws-dlp-b")

        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            r_put = client.put(
                "/api/identity/dlp",
                headers=client_a,
                json={"scope_type": "workspace", "scope_id": "ws-dlp-a", "policy": {"enabled": True, "mode": "redact"}},
            )
            assert r_put.status_code == 200
            assert r_put.json()["policy"]["mode"] == "redact"

            # Cross-workspace write rejected
            r_cross = client.put(
                "/api/identity/dlp",
                headers=client_b,
                json={"scope_type": "workspace", "scope_id": "ws-dlp-a", "policy": {"enabled": True, "mode": "block"}},
            )
            assert r_cross.status_code == 403

            r_insp = client.post(
                "/api/identity/dlp/inspect",
                headers=client_a,
                json={"text": "contact alice@example.com for help"},
            )
            assert r_insp.status_code == 200
            assert r_insp.json()["matched"] is True
            assert "alice@example.com" not in r_insp.json()["sanitized_text"]

        # 4. Inline DLP wired onto /v1/* ingress and egress
        dlp_engine = get_dlp_engine()
        dlp_engine.set_policy(DLPPolicy(enabled=True, mode="block"), workspace_id="ws-block")
        _clean, err_in = openai_compatible.apply_v1_dlp(
            "my ssn is 123-45-6789",
            direction="prompt_ingress",
            authority={"workspace_id": "ws-block", "principal_id": "p1"},
        )
        assert err_in is not None and err_in.status == 400 and err_in.code == "dlp_blocked"

        dlp_engine.set_policy(DLPPolicy(enabled=True, mode="redact"), workspace_id="ws-redact")
        run_out = _FakeTurnRun(
            "s_dlp",
            [
                ("text", "Email alice@example.com"),
                ("done", SimpleNamespace(final_text="Email alice@example.com", failed=False, usage={"input": 5, "output": 5})),
            ],
        )
        comp = asyncio.run(
            openai_compatible._completion(
                run_out,
                "main",
                "chatcmpl_dlp",
                100,
                authority={"workspace_id": "ws-redact", "principal_id": "p1"},
            )
        )
        comp_body = json.loads(comp.body.decode("utf-8"))
        assert "alice@example.com" not in comp_body["choices"][0]["message"]["content"]

        # Delete via REST
        with TestClient(app, base_url="http://127.0.0.1:18100") as client:
            r_del = client.delete(
                "/api/identity/dlp?scope_type=workspace&scope_id=ws-dlp-a",
                headers=client_a,
            )
            assert r_del.status_code == 200 and r_del.json()["deleted"] is True
    finally:
        reset_anomaly_detector()
        reset_dlp_engine()
