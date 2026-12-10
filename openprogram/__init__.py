"""Public entries for configured Agents, task-local Context, and unified Apps.

Imports are lazy. Importing ``openprogram`` does not create a Runtime, session,
provider, tool registration, or user interface, and does not import ``mcp``,
``httpx``, ``argparse``, or ``openprogram.interfaces.sdk.app``.

Exports are grouped by role:

- **Primary**: ``Agent``, ``Context``, ``App``, ``JsonSchemaOutput``,
  ``StructuredOutputError``, ``LLMError``, ``CancelledError``,
  ``check_cancelled``, ``run_scope``
- **Testing**: ``script_roles``
- **Advanced**: ``Runtime``, ``create_runtime``, ``agent``, ``agent_async``,
  ``decision``, ``step``
- **Host / Internal**: ``ChatAgent``, ``Session``, ``TurnRequest``, ``TurnResult``

See ``openprogram.mcp`` (``connect``, ``connect_async``) for configured MCP
servers in standalone scripts, and ``openprogram.interfaces.sdk.OpenProgram``
for driving a running Worker.

This package is also the composition root of the layers (see
``tests/contracts/repository/test_layer_order.py``): every layer below
Programs that needs one reaches it through a port, and the port asks
``host.runtime_facts.load_programs`` to load the Programs layer, which is
installed here and nowhere else. The host and models layers fill the ports
of the layers below them here too (``host.lower_layers``,
``models.lower_layers``).
"""

__all__ = [
    # Primary
    "Agent",
    "Context",
    "App",
    "OpenProgram",
    "AsyncOpenProgram",
    "AsyncSession",
    "SDKMiddleware",
    "JsonSchemaOutput",
    "StructuredOutputError",
    "LLMError",
    "CancelledError",
    "check_cancelled",
    "run_scope",
    # Testing
    "script_roles",
    # Advanced
    "Runtime",
    "create_runtime",
    "agent",
    "agent_async",
    "decision",
    "step",
    # Host / Internal
    "ChatAgent",
    "Session",
    "TurnRequest",
    "TurnResult",
]

_LAZY = {
    # Primary
    "Agent": ("openprogram.runtime.agent.core", "Agent"),
    "Context": ("openprogram.runtime.context", "Context"),
    "App": ("openprogram.interfaces.sdk.app", "App"),
    "JsonSchemaOutput": ("openprogram.models.providers.structured_output", "JsonSchemaOutput"),
    "StructuredOutputError": ("openprogram.models.providers.structured_output", "StructuredOutputError"),
    "LLMError": ("openprogram.models.providers.failures.errors", "LLMError"),
    "CancelledError": ("openprogram.host.cancellation", "CancelledError"),
    "check_cancelled": ("openprogram.host.cancellation", "check_cancelled"),
    "run_scope": ("openprogram.runtime.agent.scopes.runtime", "run_scope"),
    # Testing
    "script_roles": ("openprogram.runtime.agent.testing", "script_roles"),
    # Advanced
    "Runtime": ("openprogram.runtime.agent.runtime", "Runtime"),
    "create_runtime": ("openprogram.runtime.agent.runtime.factory", "create_runtime"),
    "agent": ("openprogram.runtime.agent.invoke", "agent"),
    "agent_async": ("openprogram.runtime.agent.invoke", "agent_async"),
    "decision": ("openprogram.runtime.agent.decision", None),
    "step": ("openprogram.runtime.agent.durable_steps", "step"),
    # Host / Internal
    "ChatAgent": ("openprogram.runtime.conversation.chat", "ChatAgent"),
    "OpenProgram": ("openprogram.interfaces.sdk", "OpenProgram"),
    "AsyncOpenProgram": ("openprogram.interfaces.sdk", "AsyncOpenProgram"),
    "AsyncSession": ("openprogram.interfaces.sdk", "AsyncSession"),
    "SDKMiddleware": ("openprogram.interfaces.sdk", "SDKMiddleware"),
    "Session": ("openprogram.state.follow_up_session", "Session"),
    "TurnRequest": ("openprogram.runtime.agent.turns.request", "TurnRequest"),
    "TurnResult": ("openprogram.runtime.conversation.turn_runtime.types", "TurnResult"),
}


def _load_programs() -> None:
    """Load the Programs layer once; a caller without it degrades."""
    import importlib
    import logging

    try:
        importlib.import_module("openprogram.programs")
    except Exception as exc:  # noqa: BLE001 — a caller without Programs degrades
        logging.getLogger(__name__).warning("Programs did not load: %s", exc)


def _install_layers() -> None:
    from openprogram.host import lower_layers as host_lower_layers
    from openprogram.host import runtime_facts
    from openprogram.models import lower_layers as models_lower_layers

    runtime_facts.register(load_programs=_load_programs)
    # The host and models layers fill the ports of the layers below them
    # here, before any module of those layers runs, so a process that only
    # reads a setting or a project still has their checks and facts.
    host_lower_layers.register()
    models_lower_layers.register()


_install_layers()


def __getattr__(name):
    target = _LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib
    module_path, attr = target
    module = importlib.import_module(module_path)
    value = module if attr is None else getattr(module, attr)
    globals()[name] = value  # cache: later lookups skip __getattr__
    return value


def __dir__():
    return sorted(list(globals()) + __all__)
