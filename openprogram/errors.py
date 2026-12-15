"""Every error type the SDK defines, for ``except`` clauses.

    from openprogram import agent
    from openprogram.errors import ErrorReason, LLMError, StructuredOutputValidationError

    try:
        summary = agent("Summarize the report.", response_format=Summary)
    except StructuredOutputValidationError as error:
        print(error.issues)
    except LLMError as error:
        if error.reason is ErrorReason.RATE_LIMIT:
            ...

``OpenProgramError`` is the base of all of them, and its ``code`` names the
failure in a word. ``Cancelled`` is here too but is not an OpenProgramError:
like ``KeyboardInterrupt`` it derives from ``BaseException``, so an ``except
Exception`` cannot swallow a stop. A mistake in a call itself (a wrong type,
an unknown option) raises ``TypeError`` or ``ValueError``, as any Python
function does.

By where they come from:

- **Model calls**: ``LLMError`` (its ``reason`` is an ``ErrorReason``);
  ``StructuredOutputError`` and its subclasses ``StructuredOutputSchemaError``,
  ``StructuredOutputValidationError``, ``StructuredOutputGenerationError`` and
  ``StructuredOutputUnsupportedError``.
- **Agents**: ``DecisionError`` (the model never picked a valid option),
  ``ContextProviderError`` (a Context provider raised),
  ``RepetitiveOutputError`` (the model repeated itself without progress),
  ``UserDeclined`` and ``AskTimeout`` (``Runtime.ask``), ``EngineUnavailable``
  (a persistent turn with no conversation engine).
- **Durable steps**: ``StepError`` (a step, workflow or parallel branch whose
  name, inputs or result a durable run cannot record).
- **Apps**: ``CommandArgumentError``.
- **The remote client**: ``WorkerNotFound``, ``AuthenticationError``,
  ``ConnectionLost``, ``RequestError``, ``ProgramNotFound``, ``TurnRefused``,
  ``TurnFailed``, ``ProgramFailed``, ``CommandRejected``.
- **Stops**: ``Cancelled``.

Imports are lazy, as in ``openprogram``: importing this module loads none of
the modules that define the errors.
"""
from __future__ import annotations

__all__ = [
    "OpenProgramError",
    # Model calls
    "LLMError",
    "ErrorReason",
    "StructuredOutputError",
    "StructuredOutputSchemaError",
    "StructuredOutputValidationError",
    "StructuredOutputGenerationError",
    "StructuredOutputUnsupportedError",
    # Agents
    "DecisionError",
    "ContextProviderError",
    "RepetitiveOutputError",
    "UserDeclined",
    "AskTimeout",
    "EngineUnavailable",
    # Durable steps
    "StepError",
    # Apps
    "CommandArgumentError",
    # The remote client
    "WorkerNotFound",
    "AuthenticationError",
    "ConnectionLost",
    "RequestError",
    "ProgramNotFound",
    "TurnRefused",
    "TurnFailed",
    "ProgramFailed",
    "CommandRejected",
    # Stops
    "Cancelled",
]

_STRUCTURED = "openprogram.models.providers.structured_output"
_REMOTE = "openprogram.interfaces.sdk.errors"
_LAZY = {
    "OpenProgramError": "openprogram.host.errors",
    "LLMError": "openprogram.models.providers.failures.errors",
    "ErrorReason": "openprogram.models.providers.failures.errors",
    "StructuredOutputError": _STRUCTURED,
    "StructuredOutputSchemaError": _STRUCTURED,
    "StructuredOutputValidationError": _STRUCTURED,
    "StructuredOutputGenerationError": _STRUCTURED,
    "StructuredOutputUnsupportedError": _STRUCTURED,
    "DecisionError": "openprogram.runtime.agent.decision",
    "ContextProviderError": "openprogram.runtime.context.model",
    "RepetitiveOutputError": "openprogram.runtime.agent.loop.guards",
    "UserDeclined": "openprogram.runtime.agent.questions",
    "AskTimeout": "openprogram.runtime.agent.questions",
    "EngineUnavailable": "openprogram.runtime.agent.engine_link",
    "StepError": "openprogram.runtime.agent.durable_steps",
    "CommandArgumentError": "openprogram.interfaces.app.commands",
    "WorkerNotFound": _REMOTE,
    "AuthenticationError": _REMOTE,
    "ConnectionLost": _REMOTE,
    "RequestError": _REMOTE,
    "ProgramNotFound": _REMOTE,
    "TurnRefused": _REMOTE,
    "TurnFailed": _REMOTE,
    "ProgramFailed": _REMOTE,
    "CommandRejected": _REMOTE,
    "Cancelled": "openprogram.host.cancellation",
}


def __getattr__(name: str):
    try:
        module = _LAZY[name]
    except KeyError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None
    import importlib

    value = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
