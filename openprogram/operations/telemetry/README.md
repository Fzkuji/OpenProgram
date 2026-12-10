# `openprogram/operations/telemetry/`

> OpenTelemetry export: traces of turns, model calls and tool calls, and their metrics.

## Overview

Off by default. ``telemetry.otel.enabled`` (or ``OPENPROGRAM_ENABLE_TELEMETRY=1``)
turns it on when the worker starts; the data goes over OTLP to the configured
collector and nowhere else.

  install_telemetry()   read the configuration, subscribe, start exporting
  shutdown_telemetry()  end open spans, flush within a bounded wait, stop

``config.py`` resolves settings and environment, ``exporters.py`` builds the
SDK providers (the optional ``telemetry`` extra), ``recorder.py`` maps events
and usage to spans and metrics, and ``metrics_export.py`` provides the
in-memory Prometheus metrics registry, W3C ``traceparent`` helpers, and
trace-correlated JSON logging. Design:
docs/reference/design/runtime/operations/opentelemetry-export.html.

## Files in this directory

- **`config.py`** — Whether OpenTelemetry export runs, where it sends, and what it may include
- **`exporters.py`** — OpenTelemetry exporters: zero-dependency OTLP/HTTP JSON plus optional OTel SDK
- **`metrics_export.py`** — Prometheus metrics registry, W3C traceparent helpers, and structured JSON logging
- **`prompt_rollouts.py`** — Deterministic prompt canary rollouts with automated SLA rollback
- **`recorder.py`** — Turns the event layer and the usage ledger into spans and metrics
- **`trace_store.py`** — Native WAL SQLite trace analytics store and prompt version A/B registry

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
