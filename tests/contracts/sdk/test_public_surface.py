"""The public SDK surface is a decision, not a side effect.

Each set below is what a user of the package can reach: the names
``from openprogram import ...`` offers, and the public members of the classes
it hands out. Adding a method to one of these classes, or a name to the package
root, changes the SDK; this test makes that a deliberate edit here, next to the
others, instead of something that leaks out of a host-side change.
"""
from __future__ import annotations

from collections.abc import MutableMapping

import openprogram
from openprogram.runtime.conversation import ChatAgent


def _public(cls, base=object) -> set[str]:
    return {name for name in dir(cls) if not name.startswith("_") and name not in dir(base)}


AGENT_SETTINGS = {"model", "effort", "instructions", "context", "tools", "runtime", "method_options"}
AGENT_METHODS = {"choose", "achoose", "arun", "from_spec"}
# Kept on Agent for 1.x callers; they warn and go in 2.0 (ChatAgent has them).
AGENT_DEPRECATED = {"run_turn", "resume_turn", "arun_turn", "aresume_turn"}
TURN_METHODS = {"run_turn", "resume_turn", "arun_turn", "aresume_turn"}


def test_package_root_exports():
    assert set(openprogram.__all__) == {
        "Agent", "Context", "agent", "agent_async", "run_scope", "Runtime", "create_runtime",
        "App",
        "JsonSchemaOutput", "OpenProgramError", "StructuredOutputError", "LLMError", "Cancelled",
        "check_cancelled", "cancel_scope",
        "step", "workflow", "parallel",
        "script_roles",
        "OpenProgram", "AsyncOpenProgram", "AsyncSession", "SDKMiddleware",
    }
    assert len(openprogram.__all__) == len(set(openprogram.__all__))
    assert set(openprogram.__all__) <= set(openprogram._LAZY)


def test_agent_members():
    assert _public(openprogram.Agent) == AGENT_SETTINGS | AGENT_METHODS | AGENT_DEPRECATED
    # Every SDK method is one a subclass cannot replace by accident.
    assert openprogram.Agent._sdk_entry_points == AGENT_METHODS


def test_chat_agent_members():
    assert _public(ChatAgent) == AGENT_SETTINGS | AGENT_METHODS | TURN_METHODS | {"turn_kind"}
    for name in TURN_METHODS:
        assert getattr(ChatAgent, name).__module__ == "openprogram.runtime.agent.turns.api"


def test_context_members():
    assert _public(openprogram.Context, MutableMapping) == {
        "DELETE", "bind", "current", "derive", "for_session", "merge", "session_id", "thread",
    }


def test_app_members():
    assert _public(openprogram.App) == {
        "acall", "add_command", "build_mcp_server", "build_parser", "call", "command",
        "commands", "main", "run", "schema", "serve_mcp", "serve_mcp_stdio",
    }


def test_runtime_members():
    assert _public(openprogram.Runtime) == {
        "ask", "async_exec", "can_ask", "close", "confirm", "exec", "form",
        "last_agent_iteration_count", "last_blocks", "last_usage", "list_models",
        "set_question_transport", "set_workdir",
    }


def test_every_error_type_shares_one_base():
    import openprogram.errors as errors

    assert len(errors.__all__) == len(set(errors.__all__)) and set(errors.__all__) == set(errors._LAZY)
    for name in errors.__all__:
        value = getattr(errors, name)
        if name == "ErrorReason":
            continue
        if name == "Cancelled":
            # A stop is not an error to catch with ``except Exception``.
            assert issubclass(value, BaseException) and not issubclass(value, Exception)
            continue
        assert issubclass(value, errors.OpenProgramError), name
    # The package root's error names are the same objects.
    for name in ("OpenProgramError", "StructuredOutputError", "LLMError", "Cancelled"):
        assert getattr(openprogram, name) is getattr(errors, name)
