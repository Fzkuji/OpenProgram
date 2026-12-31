"""Unit tests for Wave 6E: Observability metrics export, W3C traceparent, and bench."""
from __future__ import annotations

import json
import logging

from openprogram.operations.telemetry.metrics_export import (
    RuntimeMetricsRegistry,
    TraceJsonFormatter,
    bind_trace_context,
    format_traceparent,
    parse_traceparent,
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


def test_backend_benchmark_harness_runs_cleanly(tmp_path):
    report = backend_bench.run_benchmarks(scale="small", work_dir=tmp_path)
    names = {row["name"] for row in report["benchmarks"]}
    assert {
        "memory_bm25_search",
        "ws_replay_record_and_slice",
        "work_board_create_and_claim",
        "metrics_registry_observe",
    } <= names
    assert all(row["ops_per_sec"] > 0 for row in report["benchmarks"])
