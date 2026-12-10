"""Whether OpenTelemetry export runs, where it sends, and what it may include.

Read once when the worker starts, from the ``telemetry.otel.*`` settings and
the environment. A stored setting wins over its environment variable; the
OpenTelemetry variables the SDK reads itself (``OTEL_EXPORTER_OTLP_*``,
``OTEL_RESOURCE_ATTRIBUTES``, ``OTEL_SERVICE_NAME``, ``OTEL_METRIC_EXPORT_INTERVAL``)
keep working when the matching setting is empty.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Mapping

_log = logging.getLogger(__name__)

#: Protocols this build can export with.
PROTOCOLS = ("http/protobuf", "http/json", "grpc")

_TRUE = {"1", "true", "yes", "on"}


def _flag(env: Mapping[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in _TRUE


@dataclass(frozen=True)
class TelemetryConfig:
    enabled: bool = False
    #: The collector's base address; empty leaves it to the SDK's variables.
    endpoint: str = ""
    protocol: str = "http/protobuf"
    #: Empty leaves ``OTEL_EXPORTER_OTLP_HEADERS`` to the SDK.
    headers: dict[str, str] = field(default_factory=dict)
    traces: bool = True
    metrics: bool = True
    log_user_prompts: bool = False
    log_tool_details: bool = False


def resolve(settings: Mapping[str, object], env: Mapping[str, str] | None = None) -> TelemetryConfig:
    """The configuration for ``settings`` (``telemetry.otel.*`` key → value) and ``env``."""
    env = os.environ if env is None else env
    if _flag(env, "OTEL_SDK_DISABLED"):
        return TelemetryConfig()
    enabled = bool(settings.get("telemetry.otel.enabled")) or _flag(env, "OPENPROGRAM_ENABLE_TELEMETRY")
    if not enabled:
        return TelemetryConfig()

    protocol = str(settings.get("telemetry.otel.protocol") or "auto")
    if protocol == "auto":
        protocol = env.get("OTEL_EXPORTER_OTLP_PROTOCOL", "").strip() or "http/protobuf"
    if protocol not in PROTOCOLS:
        _log.warning("OTLP protocol %r is not supported here; exporting over http/protobuf", protocol)
        protocol = "http/protobuf"

    raw_headers = settings.get("telemetry.otel.headers")
    headers = (
        {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
    )
    return TelemetryConfig(
        enabled=True,
        endpoint=str(settings.get("telemetry.otel.endpoint") or "").strip().rstrip("/"),
        protocol=protocol,
        headers=headers,
        traces=env.get("OTEL_TRACES_EXPORTER", "").strip().lower() != "none",
        metrics=env.get("OTEL_METRICS_EXPORTER", "").strip().lower() != "none",
        log_user_prompts=bool(settings.get("telemetry.otel.log_user_prompts"))
        or _flag(env, "OPENPROGRAM_OTEL_LOG_USER_PROMPTS"),
        log_tool_details=bool(settings.get("telemetry.otel.log_tool_details"))
        or _flag(env, "OPENPROGRAM_OTEL_LOG_TOOL_DETAILS"),
    )


SETTING_KEYS = (
    "telemetry.otel.enabled",
    "telemetry.otel.endpoint",
    "telemetry.otel.protocol",
    "telemetry.otel.headers",
    "telemetry.otel.log_user_prompts",
    "telemetry.otel.log_tool_details",
)


def from_settings() -> TelemetryConfig:
    """The configuration from the stored settings and this process's environment."""
    from openprogram.state.settings import setting_value

    return resolve({key: setting_value(key) for key in SETTING_KEYS})
