"""Agent configuration and shared execution primitives.

Agent methods create call scopes automatically. ``Context``
(``openprogram.runtime.context``) supplies named content and history
visibility. Runtime uses the existing providers and Session DAG.
"""

from openprogram.runtime.agent.scopes.call import (
    traced, auto_trace_module, auto_trace_package,
)
from openprogram.runtime.agent.runtime import Runtime
from openprogram.runtime.agent.invoke import agent, agent_async, allm, llm
from openprogram.runtime.agent.core import Agent
from openprogram.runtime.agent import decision
from openprogram.runtime.agent.control_flow import (
    validate_and_retry, route, conditional
)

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

