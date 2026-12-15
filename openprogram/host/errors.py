"""OpenProgramError: the base of every error type the SDK defines, local or remote.

``except OpenProgramError`` catches what went wrong in the work the SDK was
asked to do: a model call that failed (``LLMError``), a reply that does not
fit its schema (``StructuredOutputError``), a pick the model never made
(``DecisionError``), arguments a command cannot take, a Worker that refused a
request. A mistake in the call itself (a wrong type, an unknown option)
raises ``TypeError`` or ``ValueError``, as any Python function does.

``Cancelled`` (``openprogram.host.cancellation``) is not an OpenProgramError:
like ``KeyboardInterrupt`` it derives from ``BaseException``, so an ``except
Exception`` cannot swallow a stop.

Every public error type is importable from ``openprogram.errors``. The base
lives in this layer so that each layer above it can derive its own.
"""
from __future__ import annotations


class OpenProgramError(Exception):
    """Base of every error type the SDK defines.

    ``code`` names the failure in a word a caller can branch on without
    parsing the message (``"rate_limit"``, ``"validation_failed"``,
    ``"connection_lost"``); it is None when the error's type says it all.
    """

    code: str | None = None

    def __init__(self, *args: object, code: str | None = None) -> None:
        super().__init__(*args)
        if code is not None:
            self.code = code


__all__ = ["OpenProgramError"]
