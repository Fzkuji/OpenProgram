# `openprogram/runtime/events/`

> The event layer, in one package.

## Overview

Everything event-related lives here:

* ``bus.py``         — Event / make_event / emit_safe / emit_ws_frame,
                       EventBus (notify emit + gate emit_gate + legacy
                       channels), GateOutcome, the process singleton.
* ``registry.py``    — EVENTS: the admission boundary (EventSpec per type).
* ``tool_gate.py``   — the tool.before gate surface (register_tool_gate /
                       decide_tool_gate / ToolGateDenied).
* ``shell_hooks.py`` — config.json ``hooks`` shell subscribers
                       (install_config_hooks, exit-code protocol).
* ``claude_hooks.py`` — Claude Code's event names, matchers and hook input.
* ``event_log.py``   — per-session events.jsonl with 5 MB rotation.
* ``bridges.py``     — type-B subsystem bridges (auth → bus).

Design doc: docs/reference/design/proactive/event-layer.html. Dependency
rule: this package never imports webui — webui subscribes to the bus, the
bus does not know webui.

## Files in this directory

- **`bridges.py`** — B 类系统事件桥：把子系统已有的信号翻译成统一 Event 进总线。
- **`bus.py`** — Event bus: the framework-wide event layer
- **`catalog.py`** — Canonical Webhook/SSE Event Catalog JSON Schema & TypeScript Contract Generator
- **`claude_hooks.py`** — Claude Code's hook format: its event names, its matchers and the input its commands read
- **`cursor_hooks.py`** — Cursor's hook format: the events of its ``hooks.json``, the input its commands read and their answers
- **`event_log.py`** — Event log
- **`hook_handlers.py`** — Hooks that are not shell commands: an HTTP endpoint, a model judgment, or a read-only verifier subagent
- **`hook_protocol.py`** — Bidirectional Claude-Code JSON hook protocol helpers
- **`registry.py`** — Central event registry
- **`rule_engine.py`** — Declarative proactive rule engine for the typed EventBus
- **`shell_hooks.py`** — Config-driven shell subscribers (Claude Code hooks exit-code protocol)
- **`tool_gate.py`** — tool.before gate
- **`triggers.py`** — Declarative inbound webhook trigger rules with signature verification and idempotency
- **`turn_performance.py`** — Numeric observations of owned Agent attempts for the Worker's local performance log
- **`webhooks.py`** — Outbound HMAC-signed webhook subscriptions, SSRF validation, retries, and SQLite DLQ

_Auto-generated from `__init__.py` docstring — keep that as the source of truth; re-run `python scripts/generators/gen_dir_readmes.py` from the repo root to refresh._
