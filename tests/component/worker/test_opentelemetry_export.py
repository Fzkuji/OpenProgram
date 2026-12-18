"""OpenTelemetry export: off by default, one trace per turn, no content unless asked."""
from __future__ import annotations

import dataclasses

import pytest
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from openprogram.models.usage.event import UsageEvent
from openprogram.operations import telemetry
from openprogram.operations.telemetry import exporters
from openprogram.operations.telemetry.config import TelemetryConfig, resolve
from openprogram.operations.telemetry.recorder import CONTENT_LIMIT, TelemetryRecorder, content
from openprogram.runtime.events import create_event_bus, make_event
from openprogram.state import settings
from openprogram.state.store import _current_turn_id

SECRET = "sk-ant-api03-" + "A" * 40
ON = TelemetryConfig(enabled=True)


def _recorder(config: TelemetryConfig = ON):
    spans, reader = InMemorySpanExporter(), InMemoryMetricReader()
    providers = exporters.build(config, span_exporter_override=spans, metric_reader_override=reader)
    recorder = TelemetryRecorder(
        providers.tracer(), providers.meter(),
        log_user_prompts=config.log_user_prompts, log_tool_details=config.log_tool_details,
    )
    bus = create_event_bus()
    recorder.attach(bus)
    return bus, recorder, spans, reader


def _emit(bus, type, payload, ts, **metadata):
    event = make_event(type, "system", payload, {"session": "s1", **metadata})
    bus.emit(dataclasses.replace(event, ts=ts))


def _usage(ts, **fields):
    defaults = dict(ts=ts, session_id="s1", provider="anthropic", model_id="claude-x",
                    call_kind="chat", input_tokens=100, output_tokens=20, cache_read_tokens=5,
                    cost_total=0.25, cost_source="model_catalog")
    return UsageEvent(**{**defaults, **fields})


def _turn(bus, recorder, *, tool_args=None, result="file contents", fail=False):
    _emit(bus, "chat.before_send", {"session_id": "s1", "msg_id": "u1",
                                    "text": f"deploy with {SECRET}"}, 1.0)
    _emit(bus, "user.prompt_submitted", {"msg_id": "u1", "chars": 52}, 1.0)
    _emit(bus, "turn.start", {"session_id": "s1", "user_msg_id": "u1", "assistant_msg_id": "a1"}, 1.0)
    _emit(bus, "model.response_started", {"request_id": "r1"}, 1.1, turn="a1")
    token = _current_turn_id.set("a1")
    try:
        recorder.on_usage(_usage(1.9))
        # A title written beside the turn: its own span, under the turn.
        recorder.on_usage(_usage(1.95, call_kind="title", model_id="small", input_tokens=7,
                                 output_tokens=3, cache_read_tokens=0, cost_total=0.0))
    finally:
        _current_turn_id.reset(token)
    _emit(bus, "model.response_completed", {"request_id": "r1", "status": "completed",
                                            "is_error": False}, 2.0, turn="a1")
    _emit(bus, "tool.before", {"tool": "read", "tool_call_id": "t1",
                               "args": tool_args or {"path": "a.txt", "api_key": SECRET}}, 2.1, turn="a1")
    _emit(bus, "tool.after", {"tool": "read", "tool_call_id": "t1", "is_error": False,
                              "result_text": result}, 2.6, turn="a1")
    if fail:
        _emit(bus, "turn.failed", {"session_id": "s1", "user_msg_id": "u1", "assistant_msg_id": "a1",
                                   "error_type": "ProviderError"}, 3.0)
    else:
        _emit(bus, "turn.end", {"session_id": "s1", "user_msg_id": "u1", "assistant_msg_id": "a1",
                                "usage": {}}, 3.0)


def _by_name(spans):
    return {span.name: span for span in spans.get_finished_spans()}


def test_export_is_off_by_default():
    assert resolve({}, env={}).enabled is False
    assert settings.setting_value("telemetry.otel.enabled") is False
    assert telemetry.install_telemetry(TelemetryConfig()) is False
    assert telemetry.telemetry_running() is False


def test_environment_turns_it_on_and_the_sdk_switch_keeps_it_off():
    on = resolve({}, env={"OPENPROGRAM_ENABLE_TELEMETRY": "1", "OTEL_EXPORTER_OTLP_PROTOCOL": "grpc"})
    assert on.enabled and on.protocol == "grpc"
    assert not on.log_user_prompts and not on.log_tool_details
    assert resolve({"telemetry.otel.enabled": True}, env={"OTEL_SDK_DISABLED": "true"}).enabled is False
    # A protocol no exporter here speaks falls back to http/protobuf; http/json has
    # the built-in OTLP/HTTP JSON exporter, so it is kept.
    assert resolve({"telemetry.otel.enabled": True},
                   env={"OTEL_EXPORTER_OTLP_PROTOCOL": "http/thrift"}).protocol == "http/protobuf"
    assert resolve({"telemetry.otel.enabled": True},
                   env={"OTEL_EXPORTER_OTLP_PROTOCOL": "http/json"}).protocol == "http/json"
    stored = resolve({"telemetry.otel.enabled": True, "telemetry.otel.protocol": "http/protobuf",
                      "telemetry.otel.endpoint": "http://collector:4318/"},
                     env={"OTEL_EXPORTER_OTLP_PROTOCOL": "grpc", "OTEL_METRICS_EXPORTER": "none"})
    assert (stored.protocol, stored.endpoint, stored.metrics, stored.traces) == (
        "http/protobuf", "http://collector:4318", False, True)


def test_settings_validate_endpoint_and_headers():
    assert settings._validate_otlp_endpoint("") is None
    assert settings._validate_otlp_endpoint("https://otel.example.com:4318") is None
    assert settings._validate_otlp_endpoint("otel.example.com") is not None
    assert settings._validate_otlp_headers({"Authorization": "Bearer x"}) is None
    assert settings._validate_otlp_headers({"Authorization": 1}) is not None
    assert settings._validate_otlp_headers(["x"]) is not None


def test_a_turn_is_one_trace_with_model_and_tool_children():
    bus, recorder, spans, _ = _recorder()
    _turn(bus, recorder)
    named = _by_name(spans)
    assert set(named) == {"invoke_agent openprogram", "chat claude-x", "chat small", "execute_tool read"}
    turn = named["invoke_agent openprogram"]
    for child in ("chat claude-x", "chat small", "execute_tool read"):
        assert named[child].parent.span_id == turn.context.span_id
        assert named[child].context.trace_id == turn.context.trace_id

    model = named["chat claude-x"].attributes
    assert model["gen_ai.provider.name"] == "anthropic"
    assert model["gen_ai.request.model"] == "claude-x"
    assert model["gen_ai.usage.input_tokens"] == 100
    assert model["gen_ai.usage.output_tokens"] == 20
    assert model["gen_ai.usage.cache_read.input_tokens"] == 5
    assert model["openprogram.cost.usd"] == 0.25
    assert model["openprogram.outcome"] == "completed"
    assert named["chat claude-x"].end_time - named["chat claude-x"].start_time == 900_000_000
    assert named["chat small"].attributes["openprogram.call_kind"] == "title"

    tool = named["execute_tool read"]
    assert tool.attributes["gen_ai.tool.name"] == "read"
    assert tool.attributes["openprogram.outcome"] == "ok"
    assert tool.attributes["openprogram.tool.result.length"] == len("file contents")
    assert tool.end_time - tool.start_time == 500_000_000

    attrs = turn.attributes
    assert attrs["gen_ai.conversation.id"] == "s1"
    assert attrs["openprogram.user_prompt.length"] == 52
    assert attrs["gen_ai.usage.input_tokens"] == 107
    assert attrs["openprogram.model.calls"] == 2
    assert attrs["openprogram.tool.calls"] == 1
    assert attrs["openprogram.outcome"] == "completed"
    assert turn.status.status_code != StatusCode.ERROR


def test_no_prompt_or_tool_content_leaves_by_default():
    bus, recorder, spans, _ = _recorder()
    _turn(bus, recorder)
    exported = repr([dict(span.attributes) for span in spans.get_finished_spans()])
    assert "openprogram.user_prompt'" not in exported
    assert "openprogram.tool.arguments" not in exported
    assert "openprogram.tool.result'" not in exported
    assert "deploy with" not in exported and "file contents" not in exported
    assert SECRET not in exported


def test_opt_in_content_is_exported_without_secrets():
    config = TelemetryConfig(enabled=True, log_user_prompts=True, log_tool_details=True)
    bus, recorder, spans, _ = _recorder(config)
    _turn(bus, recorder, result=f"token={SECRET}")
    named = _by_name(spans)
    prompt = named["invoke_agent openprogram"].attributes["openprogram.user_prompt"]
    assert prompt.startswith("deploy with ") and SECRET not in prompt
    tool = named["execute_tool read"].attributes
    assert "a.txt" in tool["openprogram.tool.arguments"]
    assert SECRET not in tool["openprogram.tool.arguments"]
    assert SECRET not in tool["openprogram.tool.result"]
    assert len(content("x" * (CONTENT_LIMIT + 10))) == CONTENT_LIMIT + len("…[truncated]")


def test_a_failed_turn_and_tool_are_errors():
    bus, recorder, spans, _ = _recorder()
    _emit(bus, "turn.start", {"session_id": "s1", "user_msg_id": "u1", "assistant_msg_id": "a1"}, 1.0)
    _emit(bus, "tool.before", {"tool": "bash", "tool_call_id": "t1", "args": {}}, 1.1, turn="a1")
    _emit(bus, "tool.after", {"tool": "bash", "tool_call_id": "t1", "is_error": True,
                              "result_text": "boom"}, 1.2, turn="a1")
    _emit(bus, "model.response_started", {"request_id": "r1"}, 1.3, turn="a1")
    _emit(bus, "turn.failed", {"session_id": "s1", "user_msg_id": "u1", "assistant_msg_id": "a1",
                               "error_type": "ProviderError"}, 2.0)
    named = _by_name(spans)
    turn = named["invoke_agent openprogram"]
    assert turn.status.status_code == StatusCode.ERROR
    assert turn.attributes["error.type"] == "ProviderError"
    assert turn.attributes["openprogram.outcome"] == "failed"
    assert named["execute_tool bash"].status.status_code == StatusCode.ERROR
    # The request still open when the turn failed ends with it.
    assert named["chat"].attributes["openprogram.outcome"] == "abandoned"


def test_metrics_count_tokens_cost_tools_and_turns():
    bus, recorder, _, reader = _recorder()
    _emit(bus, "session.start", {"session_id": "s1"}, 0.5)
    _turn(bus, recorder)
    points: dict[str, list] = {}
    for resource in reader.get_metrics_data().resource_metrics:
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                points[metric.name] = list(metric.data.data_points)

    tokens = {(p.attributes["type"], p.attributes["model"]): p.value for p in points["openprogram.token.usage"]}
    assert tokens[("input", "claude-x")] == 100
    assert tokens[("output", "claude-x")] == 20
    assert tokens[("cache_read", "claude-x")] == 5
    assert tokens[("input", "small")] == 7
    assert sum(p.value for p in points["openprogram.cost.usage"]) == pytest.approx(0.25)
    assert sum(p.value for p in points["openprogram.model.request.count"]) == 2
    tools = points["openprogram.tool.call.count"]
    assert [(p.attributes["tool"], p.attributes["outcome"], p.value) for p in tools] == [("read", "ok", 1)]
    assert points["openprogram.tool.call.duration"][0].sum == pytest.approx(500)
    assert [p.attributes["outcome"] for p in points["openprogram.turn.count"]] == ["completed"]
    assert sum(p.value for p in points["openprogram.session.count"]) == 1


def test_a_tool_call_lasts_as_long_as_its_tool_ran():
    """A read that started before its turn is told of at its turn, with the time it ran."""
    bus, _, spans, reader = _recorder()
    _emit(bus, "turn.start", {"session_id": "s1", "assistant_msg_id": "a1"}, 1.0)
    _emit(bus, "tool.before", {"tool": "read", "tool_call_id": "t1", "args": {}}, 2.5, turn="a1")
    _emit(bus, "tool.after", {"tool": "read", "tool_call_id": "t1", "is_error": False, "result_text": "",
                              "ran_early": {"started_at": 1.5, "ended_at": 2.25}}, 2.5, turn="a1")
    _emit(bus, "tool.before", {"tool": "bash", "tool_call_id": "t2", "args": {}}, 2.75, turn="a1")
    _emit(bus, "turn.failed", {"session_id": "s1", "assistant_msg_id": "a1", "error_type": "Gone"}, 3.0)

    named = _by_name(spans)
    read, unfinished = named["execute_tool read"], named["execute_tool bash"]
    assert (read.start_time, read.end_time) == (1_500_000_000, 2_250_000_000)
    assert (unfinished.start_time, unfinished.end_time) == (2_750_000_000, 3_000_000_000)
    assert unfinished.attributes["openprogram.outcome"] == "abandoned"
    assert {read.parent.span_id, unfinished.parent.span_id} == {
        named["invoke_agent openprogram"].context.span_id}
    [duration] = [metric.data.data_points[0].sum for resource in reader.get_metrics_data().resource_metrics
                  for scope in resource.scope_metrics for metric in scope.metrics
                  if metric.name == "openprogram.tool.call.duration"]
    assert duration == pytest.approx(750)


def test_handlers_fail_open():
    class Broken:
        def start_span(self, *args, **kwargs):
            raise RuntimeError("exporter gone")

    recorder = TelemetryRecorder(Broken(), None)
    bus = create_event_bus()
    recorder.attach(bus)
    _turn(bus, recorder)  # nothing raises into the emitter
    recorder.on_usage(object())


def test_missing_grpc_exporter_leaves_export_off(monkeypatch):
    def missing(config):
        raise exporters.TelemetryUnavailable("needs the extra")

    monkeypatch.setattr(exporters, "span_exporter", missing)
    monkeypatch.setattr(telemetry, "build", lambda config, **kw: exporters.build(config))
    assert telemetry.install_telemetry(TelemetryConfig(enabled=True, protocol="grpc", metrics=False)) is False
    assert telemetry.telemetry_running() is False


def test_http_exporter_targets_signal_paths_and_skips_proxies_for_loopback():
    config = TelemetryConfig(enabled=True, endpoint="http://localhost:4318", headers={"x-team": "a"})
    kwargs = exporters._exporter_kwargs(config, "traces")
    assert kwargs["endpoint"] == "http://localhost:4318/v1/traces"
    assert kwargs["headers"] == {"x-team": "a"}
    assert kwargs["session"].trust_env is False
    remote = exporters._exporter_kwargs(TelemetryConfig(enabled=True, endpoint="https://otel.example.com"), "metrics")
    assert remote["endpoint"] == "https://otel.example.com/v1/metrics"
    assert remote["session"].trust_env is True
    assert "headers" not in remote  # OTEL_EXPORTER_OTLP_HEADERS stays with the SDK


def test_install_and_shutdown_end_open_spans():
    bus = create_event_bus()
    spans = InMemorySpanExporter()
    try:
        assert telemetry.install_telemetry(ON, bus=bus, span_exporter=spans,
                                           metric_reader=InMemoryMetricReader()) is True
        assert telemetry.telemetry_running()
        _emit(bus, "turn.start", {"session_id": "s1", "user_msg_id": "u1", "assistant_msg_id": "a1"}, 1.0)
    finally:
        telemetry.shutdown_telemetry()
    assert telemetry.telemetry_running() is False
    (turn,) = spans.get_finished_spans()
    assert turn.attributes["openprogram.outcome"] == "abandoned"
    # Unsubscribed: later events go nowhere.
    _emit(bus, "turn.start", {"session_id": "s1", "user_msg_id": "u2", "assistant_msg_id": "a2"}, 2.0)
    assert len(spans.get_finished_spans()) == 1
