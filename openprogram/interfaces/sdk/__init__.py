"""Client SDK — drive a running OpenProgram Worker from Python.

Where ``from openprogram import Agent`` runs an agent inside this process,
this package talks to the Worker, the one the App, the Web UI and the TUI
use: a conversation started here shows in their sidebars, uses their
models, permissions and memory, and can be continued there.

    from openprogram.interfaces.sdk import OpenProgram

    with OpenProgram() as op:
        result = op.session().run("Summarize README.md")
        print(result.text)

``AsyncOpenProgram`` is the same client for ``asyncio``. It wraps only the
Worker's public protocol (the WebSocket ``chat`` command and its frames,
``execution.command``, ``question.asked``, and the HTTP routes); see
docs/interfaces/sdk.html and
docs/reference/design/integrations/client-sdk.html.

Conversations are methods of the client; everything else the Worker keeps
is a namespace of it, one per kind of resource::

    op.sandboxes.create(image="python:3.12")
    op.workflows.runs.signal(run_id, "approved")
    for event in op.events.stream(session_ids=[sid]):
        ...

``resources/`` holds the asynchronous namespaces and ``sync_resources`` their
blocking twins, generated from them. The flat names of earlier releases
(``op.create_sandbox``) still work and warn.

The package imports no server code, so it works against a Worker of
another installation or another computer (``url=`` and ``token=``).
"""
from __future__ import annotations

from openprogram.interfaces.sdk.client import AsyncOpenProgram, AsyncProgramRun, AsyncSession, AsyncTurn
from openprogram.interfaces.sdk.errors import (
    AuthenticationError,
    CommandRejected,
    ConnectionLost,
    OpenProgramError,
    ProgramFailed,
    ProgramNotFound,
    RequestError,
    TurnFailed,
    TurnRefused,
    WorkerNotFound,
)
from openprogram.interfaces.sdk.middleware import SDKMiddleware
from openprogram.interfaces.sdk.events import (
    AgentInfo,
    ApprovalRequest,
    Event,
    Message,
    ModelInfo,
    OtherEvent,
    ProgramResult,
    Question,
    SessionInfo,
    StatusChanged,
    TextDelta,
    ThinkingDelta,
    ToolCall,
    ToolResult,
    TurnResult,
    TurnStarted,
    Usage,
    UsageUpdate,
)
from openprogram.interfaces.sdk.run_client import AsyncRunClient, RunClient
from openprogram.interfaces.sdk.sync import OpenProgram, ProgramRun, Session, Turn

__all__ = [
    "AgentInfo", "App", "ApprovalRequest", "AsyncOpenProgram", "AsyncProgramRun", "AsyncRunClient", "AsyncSession", "AsyncTurn",
    "AuthenticationError", "CommandRejected", "ConnectionLost", "Event", "Message", "ModelInfo",
    "OpenProgram", "OpenProgramError", "OtherEvent", "ProgramFailed", "ProgramNotFound", "ProgramResult",
    "ProgramRun", "Question", "RequestError", "RunClient", "SDKMiddleware", "Session", "SessionInfo", "StatusChanged", "TextDelta",
    "ThinkingDelta", "ToolCall", "ToolResult", "Turn", "TurnFailed", "TurnRefused", "TurnResult",
    "TurnStarted", "Usage", "UsageUpdate", "WorkerNotFound",
]


def __getattr__(name: str):
    if name == "App":
        # Lives in openprogram.interfaces.app (``from openprogram import App``).
        from openprogram.interfaces.app import App

        globals()["App"] = App
        return App
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
