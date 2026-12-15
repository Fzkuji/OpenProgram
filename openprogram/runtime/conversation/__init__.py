"""Conversations: chat sessions and the turns that run in them.

A turn takes a user message, runs the Agent call core
(``openprogram.runtime.agent``) with the session's history and
settings, and writes the result back into the session. ``turn_runtime`` runs
one turn, ``chat`` is the ``ChatAgent`` entry, and ``production_driver``
drives a turn as a canonical execution.

Importing this package registers the conversation engine with the call core
(``engine_registration``), so ``Agent.run_turn`` and the core's lookups of
the running turn reach it, and claims the core's cancellation check
(``run_control``), so a stopped turn aborts at the next Agent method entry.

Programs sit above conversations and are never imported here. What a
Program does at a moment of a turn (a chat Goal admitting and settling its
turns, the task board following a reply, ``send_file`` attaching files) it
registers with ``turn_hooks``; what a turn asks of the screen tool, the tool
answers through ``screen_tool``; the tool registry and its policy chain are
reached through ``openprogram.runtime.program_host``.

A host that runs conversation turns from Python imports what it needs here:

    from openprogram.runtime.conversation import ChatAgent, TurnRequest, TurnResult

(importing this package is also what registers the engine those turns run on).
"""

# The call core, context and permission packages sit below this one;
# register what they read from conversations (see each module's docstring).
from openprogram.runtime.conversation.layer_registrations import context_registration as _context_registration  # noqa: E402,F401
from openprogram.runtime.conversation.layer_registrations import permission_registration as _permission_registration  # noqa: E402,F401

# Register the Agent hooks with the execution control plane.
from openprogram.runtime.conversation.layer_registrations import execution_hooks as _execution_hooks  # noqa: E402,F401
from openprogram.runtime.conversation.layer_registrations import engine_registration as _engine_registration  # noqa: E402,F401
# Claim the call core's cancellation check and session-id provider.
from openprogram.runtime.conversation import run_control as _run_control  # noqa: E402,F401

_EXPORTS = {
    "ChatAgent": ("openprogram.runtime.conversation.chat", "ChatAgent"),
    "TurnRequest": ("openprogram.runtime.agent.turns.request", "TurnRequest"),
    "TurnResult": ("openprogram.runtime.conversation.turn_runtime.types", "TurnResult"),
}

__all__ = ["ChatAgent", "TurnRequest", "TurnResult"]


def __getattr__(name):
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib
    value = getattr(importlib.import_module(target[0]), target[1])
    globals()[name] = value
    return value
