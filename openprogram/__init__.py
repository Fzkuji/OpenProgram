"""Public entries: configured Agents, task-local Context, Apps and the remote client.

Imports are lazy. Importing ``openprogram`` does not create a Runtime, session,
provider, tool registration, or user interface, and does not import ``mcp``,
``httpx`` or ``argparse``.

Exports, by role (the groups of ``__all__``):

- **Agents**: ``Agent``, ``Context``, ``agent``, ``agent_async``, ``run_scope``,
  ``Runtime``, ``create_runtime``
- **Software as tools**: ``App``
- **Results and errors**: ``JsonSchemaOutput``, ``OpenProgramError`` (the
  base of every error type the SDK defines), ``StructuredOutputError``,
  ``LLMError``, ``Cancelled``, ``check_cancelled``, ``cancel_scope``
- **Durable steps**: ``step``, ``workflow``, ``parallel``
- **Testing**: ``script_roles``
- **Remote client** (drives a running Worker): ``OpenProgram``,
  ``AsyncOpenProgram``, ``AsyncSession``, ``SDKMiddleware``

``openprogram.mcp`` (``connect``, ``connect_async``) gives a standalone script
the tools of an MCP server, and ``openprogram.errors`` has every error type,
the subclasses and ``ErrorReason`` included. A host that runs conversation turns imports
``ChatAgent``, ``TurnRequest`` and ``TurnResult`` from
``openprogram.runtime.conversation``.

Names exported here in 1.x and moved since (``ChatAgent``, ``Session``,
``TurnRequest``, ``TurnResult``, ``decision``, ``CancelledError``) still
resolve, with a ``DeprecationWarning`` that says where they live now; they go
in 2.0.

This package is also the composition root of the layers (see
``tests/contracts/repository/test_layer_order.py``): every layer below
Programs that needs one reaches it through a port, and the port asks
``host.runtime_facts.load_programs`` to load the Programs layer, which is
installed here and nowhere else. The host and models layers fill the ports
of the layers below them here too (``host.lower_layers``,
``models.lower_layers``), and memory gives the session store, which it reads
and which therefore never imports it, its rule for waiting turns
(``state.facts.memory``). What converts a conversation of the old form is given
to the store in the same way (``state.facts.old_conversations``).
"""

__all__ = [
    # Agents
    "Agent",
    "Context",
    "agent",
    "agent_async",
    "run_scope",
    "Runtime",
    "create_runtime",
    # Software as tools
    "App",
    # Results and errors
    "JsonSchemaOutput",
    "OpenProgramError",
    "StructuredOutputError",
    "LLMError",
    "Cancelled",
    "check_cancelled",
    "cancel_scope",
    # Durable steps
    "step",
    "workflow",
    "parallel",
    # Testing
    "script_roles",
    # Remote client
    "OpenProgram",
    "AsyncOpenProgram",
    "AsyncSession",
    "SDKMiddleware",
]

_LAZY = {
    # Agents
    "Agent": ("openprogram.runtime.agent.core", "Agent"),
    "Context": ("openprogram.runtime.context", "Context"),
    "agent": ("openprogram.runtime.agent.invoke", "agent"),
    "agent_async": ("openprogram.runtime.agent.invoke", "agent_async"),
    "run_scope": ("openprogram.runtime.agent.scopes.runtime", "run_scope"),
    "Runtime": ("openprogram.runtime.agent.runtime", "Runtime"),
    "create_runtime": ("openprogram.runtime.agent.runtime.factory", "create_runtime"),
    # Software as tools
    "App": ("openprogram.interfaces.app", "App"),
    # Results and errors
    "JsonSchemaOutput": ("openprogram.models.providers.structured_output", "JsonSchemaOutput"),
    "OpenProgramError": ("openprogram.host.errors", "OpenProgramError"),
    "StructuredOutputError": ("openprogram.models.providers.structured_output", "StructuredOutputError"),
    "LLMError": ("openprogram.models.providers.failures.errors", "LLMError"),
    "Cancelled": ("openprogram.host.cancellation", "Cancelled"),
    "check_cancelled": ("openprogram.host.cancellation", "check_cancelled"),
    "cancel_scope": ("openprogram.host.cancellation", "cancel_scope"),
    # Durable steps
    "step": ("openprogram.runtime.agent.durable_steps", "step"),
    "workflow": ("openprogram.runtime.agent.durable_steps", "workflow"),
    "parallel": ("openprogram.runtime.agent.durable_steps", "parallel"),
    # Testing
    "script_roles": ("openprogram.runtime.agent.testing", "script_roles"),
    # Remote client
    "OpenProgram": ("openprogram.interfaces.sdk", "OpenProgram"),
    "AsyncOpenProgram": ("openprogram.interfaces.sdk", "AsyncOpenProgram"),
    "AsyncSession": ("openprogram.interfaces.sdk", "AsyncSession"),
    "SDKMiddleware": ("openprogram.interfaces.sdk", "SDKMiddleware"),
}

# 1.x exports that moved: name -> (module, attribute or None for the module, new import).
_MOVED = {
    "ChatAgent": ("openprogram.runtime.conversation.chat", "ChatAgent",
                  "from openprogram.runtime.conversation import ChatAgent"),
    "TurnRequest": ("openprogram.runtime.agent.turns.request", "TurnRequest",
                    "from openprogram.runtime.conversation import TurnRequest"),
    "TurnResult": ("openprogram.runtime.conversation.turn_runtime.types", "TurnResult",
                   "from openprogram.runtime.conversation import TurnResult"),
    "Session": ("openprogram.state.follow_up_session", "Session",
                "from openprogram.state.follow_up_session import Session"),
    "decision": ("openprogram.runtime.agent.decision", None,
                 "from openprogram.runtime.agent import decision"),
    "CancelledError": ("openprogram.host.cancellation", "Cancelled",
                       "from openprogram import Cancelled"),
}


#: How long a load that meets another thread's import is tried again.
_PROGRAMS_RETRY_SECONDS = 30.0


def _load_programs() -> None:
    """Load the Programs layer once; a caller without it degrades.

    A thread that imports a module inside ``openprogram.programs`` before the
    package itself is loaded holds that module and waits for the package,
    which the load holds. Python ends the cycle by raising in one of the two.
    The load then tries again after the other import. No lock is held around
    it: Python sees only its own module locks, so a cycle through another
    lock would never end.
    """
    import importlib
    import logging
    import time
    from importlib._bootstrap import _DeadlockError

    give_up_at = time.monotonic() + _PROGRAMS_RETRY_SECONDS
    while True:
        try:
            prog = importlib.import_module("openprogram.programs")
            prog.ensure_programs_loaded()
            importlib.import_module("openprogram.programs._host.registry").load_interrupted_programs()
            return
        except _DeadlockError:
            if time.monotonic() >= give_up_at:
                logging.getLogger(__name__).error("Programs did not load", exc_info=True)
                return
            time.sleep(0.02)  # the other import takes the package this one let go
        except Exception:  # noqa: BLE001 — a caller without Programs degrades
            logging.getLogger(__name__).error("Programs did not load", exc_info=True)
            return


def _waiting_groups(branches):
    from openprogram.state.memory.waiting_turns import waiting_groups

    return waiting_groups(branches)


def _convert_conversation(root, id):
    from openprogram.operations.convert_records import convert_here

    return convert_here(root, id)


def _remove_old_conversation(root, id):
    from openprogram.operations.convert_records import remove

    remove(root, id)


def _install_layers() -> None:
    from openprogram.host import lower_layers as host_lower_layers
    from openprogram.host import runtime_facts
    from openprogram.models import lower_layers as models_lower_layers
    from openprogram.state.facts import memory as memory_facts
    from openprogram.state.facts import old_conversations

    old_conversations.register(convert=_convert_conversation, remove=_remove_old_conversation)
    memory_facts.register(waiting_groups=_waiting_groups)
    runtime_facts.register(load_programs=_load_programs)
    # The host and models layers fill the ports of the layers below them
    # here, before any module of those layers runs, so a process that only
    # reads a setting or a project still has their checks and facts.
    host_lower_layers.register()
    models_lower_layers.register()


_install_layers()


def __getattr__(name):
    import importlib
    target = _LAZY.get(name)
    if target is not None:
        module_path, attr = target
        value = getattr(importlib.import_module(module_path), attr)
        globals()[name] = value  # cache: later lookups skip __getattr__
        return value
    moved = _MOVED.get(name)
    if moved is not None:
        import sys
        import warnings
        module_path, attr, new_import = moved
        # ``from openprogram import X`` looks X up twice, first from the import
        # system's own hasattr; warn once, at the importing line.
        if sys._getframe(1).f_globals.get("__name__") != "importlib._bootstrap":
            warnings.warn(
                f"openprogram.{name} is deprecated and goes in 2.0; use: {new_import}",
                DeprecationWarning, stacklevel=2)
        module = importlib.import_module(module_path)
        return module if attr is None else getattr(module, attr)  # not cached: each use warns
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__():
    return sorted(set(globals()) | set(__all__))
