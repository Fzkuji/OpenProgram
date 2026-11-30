"""What the client SDK raises.

Every error is an :class:`OpenProgramError`. Those that answer something the
Worker said carry its ``code`` (the frame's or response's error code) so a
caller can branch on it without parsing the message.
"""
from __future__ import annotations

from typing import Any


class OpenProgramError(Exception):
    """Base of every SDK error."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class WorkerNotFound(OpenProgramError):
    """No Worker answers for this profile, and none could be started."""


class AuthenticationError(OpenProgramError):
    """The Worker refused the credential (HTTP 401 or 403)."""


class ConnectionLost(OpenProgramError):
    """The connection to the Worker closed.

    ``execution_id`` names the turn or run it was following, when the
    Worker had named one: the work goes on, or resumes, on the Worker, and
    ``client.session(session_id)`` reads where it ended.
    """

    def __init__(self, message: str, *, execution_id: str | None = None) -> None:
        super().__init__(message, code="connection_lost")
        self.execution_id = execution_id


class RequestError(OpenProgramError):
    """The Worker refused a request; ``status`` is the HTTP status, 0 on the socket."""

    def __init__(self, message: str, *, status: int = 0, code: str | None = None,
                 payload: Any = None) -> None:
        super().__init__(message, code=code)
        self.status = status
        self.payload = payload


class ProgramNotFound(RequestError):
    """No Program entry has that name, or it is not an Agent method."""


class TurnRefused(OpenProgramError):
    """The Worker did not start the turn: the conversation is busy, the
    request was malformed, no model is enabled."""


class TurnFailed(OpenProgramError):
    """The turn ran and failed.

    ``reason``, ``retryable`` and ``kind`` are the runtime's classification
    of the failure when the Worker gave one (``error_kind`` capability);
    ``issues`` are a structured-output failure's validation issues.
    """

    def __init__(self, message: str, *, code: str | None = None, reason: str | None = None,
                 retryable: bool | None = None, kind: str | None = None,
                 issues: list | None = None) -> None:
        super().__init__(message, code=code)
        self.reason = reason
        self.retryable = retryable
        self.kind = kind
        self.issues = list(issues or [])


class ProgramFailed(TurnFailed):
    """A Program run ended failed; ``output`` is what its code node holds."""

    def __init__(self, message: str, *, output: Any = None, code: str | None = None) -> None:
        super().__init__(message, code=code)
        self.output = output


class CommandRejected(OpenProgramError):
    """The Worker refused a control command (an answer, a stop); ``code`` says why."""


__all__ = [
    "AuthenticationError", "CommandRejected", "ConnectionLost", "OpenProgramError",
    "ProgramFailed", "ProgramNotFound", "RequestError", "TurnFailed", "TurnRefused",
    "WorkerNotFound",
]
