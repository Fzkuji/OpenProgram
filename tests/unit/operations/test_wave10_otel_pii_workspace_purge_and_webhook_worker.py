"""Wave 10D tests: W3C OTel propagation and PII redaction."""
from __future__ import annotations

import asyncio
import json
import logging

import httpx

from openprogram.models.providers.http_transport.http_client import (
    _attach_trace_hook,
    inject_trace_headers,
)
from openprogram.operations.telemetry.metrics_export import TraceJsonFormatter
from openprogram.operations.telemetry.recorder import TelemetryRecorder
from openprogram.state.audit_chain import AuditChainStore
from openprogram.state.secrets.removal import redact_pii_and_secrets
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
