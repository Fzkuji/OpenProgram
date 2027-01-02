"""Agent configuration and shared execution primitives.

Agent methods create call scopes automatically. ``Context``
(``openprogram.runtime.context``) supplies named content and history
visibility. Runtime uses the existing providers and Session DAG.
"""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from openprogram.runtime.agent import decision as decision
    from openprogram.runtime.agent.control_flow import (
        conditional as conditional,
        route as route,
        validate_and_retry as validate_and_retry,
    )
    from openprogram.runtime.agent.core import Agent as Agent
    from openprogram.runtime.agent.invoke import (
        agent as agent,
        agent_async as agent_async,
        allm as allm,
        llm as llm,
    )
    from openprogram.runtime.agent.runtime import Runtime as Runtime
    from openprogram.runtime.agent.scopes.call import (
        auto_trace_module as auto_trace_module,
        auto_trace_package as auto_trace_package,
        traced as traced,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str | None]] = {
    "traced": ("openprogram.runtime.agent.scopes.call", "traced"),
    "auto_trace_module": ("openprogram.runtime.agent.scopes.call", "auto_trace_module"),
    "auto_trace_package": ("openprogram.runtime.agent.scopes.call", "auto_trace_package"),
    "Runtime": ("openprogram.runtime.agent.runtime", "Runtime"),
    "llm": ("openprogram.runtime.agent.invoke", "llm"),
    "allm": ("openprogram.runtime.agent.invoke", "allm"),
    "agent": ("openprogram.runtime.agent.invoke", "agent"),
    "agent_async": ("openprogram.runtime.agent.invoke", "agent_async"),
    "Agent": ("openprogram.runtime.agent.core", "Agent"),
    "decision": ("openprogram.runtime.agent.decision", None),
    "validate_and_retry": ("openprogram.runtime.agent.control_flow", "validate_and_retry"),
    "route": ("openprogram.runtime.agent.control_flow", "route"),
    "conditional": ("openprogram.runtime.agent.control_flow", "conditional"),
}

__all__ = [
    "traced",
    "auto_trace_module",
    "auto_trace_package",
    "Runtime",
    "llm",
    "allm",
    "agent",
    "agent_async",
    "Agent",
    "decision",
    "validate_and_retry",
    "route",
    "conditional",
]


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    module = importlib.import_module(module_name)
    value = module if attr_name is None else getattr(module, attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))

