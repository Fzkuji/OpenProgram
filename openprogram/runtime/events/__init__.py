"""The event layer, in one package.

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
"""
from openprogram.runtime.events.bus import (
    ORIGINS,
    WS_FRAME_EVENT,
    Event,
    EventBus,
    GateOutcome,
    create_event_bus,
    emit_safe,
    emit_ws_frame,
    get_event_bus,
    make_event,
)
from openprogram.runtime.events.registry import EVENTS, EventSpec
from openprogram.runtime.events.shell_hooks import (
    DEFAULT_SHELL_TIMEOUT_S,
    PROJECT_HOOKS_RELPATH,
    install_config_hooks,
    install_project_hooks,
    install_registered_project_hooks,
    load_project_hooks_config,
    make_shell_gate,
    make_shell_notifier,
    reload_config_hooks,
    uninstall_project_hooks,
)
from openprogram.runtime.events.rule_engine import (
    EventRule,
    ProactiveRuleEngine,
    load_rules_from_config,
    matches_condition,
)
from openprogram.runtime.events.tool_gate import (
    ToolGate,
    ToolGateDenied,
    decide_tool_gate,
    decide_tool_gate_detail,
    register_tool_gate,
)
from openprogram.runtime.events.bridges import install_event_bridges, translate_auth_event

__all__ = [
    "ORIGINS", "WS_FRAME_EVENT", "Event", "EventBus", "GateOutcome",
    "create_event_bus", "emit_safe", "emit_ws_frame", "get_event_bus",
    "make_event",
    "EVENTS", "EventSpec",
    "DEFAULT_SHELL_TIMEOUT_S", "PROJECT_HOOKS_RELPATH", "install_config_hooks",
    "install_project_hooks", "install_registered_project_hooks", "load_project_hooks_config",
    "make_shell_gate", "make_shell_notifier", "reload_config_hooks", "uninstall_project_hooks",
    "EventRule", "ProactiveRuleEngine", "load_rules_from_config", "matches_condition",
    "ToolGate", "ToolGateDenied", "decide_tool_gate", "decide_tool_gate_detail",
    "register_tool_gate",
    "install_event_bridges", "translate_auth_event",
]
