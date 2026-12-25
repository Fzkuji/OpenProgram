"""The typed events a turn or a Program run yields, and the results they end with.

Each event is built from one Worker frame (``frame_events``); ``raw`` keeps
that frame's data for anything the type does not name. The two events that
wait for an answer, :class:`ApprovalRequest` and :class:`Question`, answer
through the client that delivered them: their methods return an awaitable
from :class:`AsyncOpenProgram` and block from :class:`OpenProgram`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable


@dataclass(frozen=True)
class Usage:
    """Tokens a turn used: every model request of it summed, the requests
    before an approval pause included; ``requests`` counts them."""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    requests: int = 0


@dataclass(frozen=True)
class Event:
    """Base of every event: the conversation it belongs to and the frame data."""

    session_id: str
    raw: dict = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class TurnStarted(Event):
    """The Worker took the turn (``chat_ack``)."""

    execution_id: str | None = None
    msg_id: str | None = None
    permission_mode: str | None = None


@dataclass(frozen=True)
class StatusChanged(Event):
    """The turn's execution moved: ``queued``, ``running``, ``paused`` (waiting
    for an answer), ``cancelling``, ``completed``, ``failed``, ``cancelled``."""

    status: str = ""
    reason: str | None = None


@dataclass(frozen=True)
class TextDelta(Event):
    """A piece of the reply's text, in order."""

    text: str = ""


@dataclass(frozen=True)
class ThinkingDelta(Event):
    """A piece of the model's visible reasoning."""

    text: str = ""


@dataclass(frozen=True)
class ToolCall(Event):
    """The model called a tool (once per call, even when a wait repeats it)."""

    id: str = ""
    name: str = ""
    arguments: Any = None


@dataclass(frozen=True)
class ToolResult(Event):
    """A tool call ended."""

    id: str = ""
    name: str = ""
    output: Any = None
    is_error: bool = False


@dataclass(frozen=True)
class UsageUpdate(Event):
    """What the turn used, reported as it ends (just before the stream does)."""

    usage: Usage = field(default_factory=Usage)


@dataclass(frozen=True)
class OtherEvent(Event):
    """A stream event this SDK has no type for; ``kind`` is its ``type``."""

    kind: str = ""


@dataclass(frozen=True)
class ApprovalRequest(Event):
    """A tool call waits for the owner's approval (a ``question.asked`` of kind ``approval``).

    Answer with :meth:`approve` or :meth:`deny`; the turn stays paused until
    one of them, or the wait's own timeout. ``scopes`` are the scopes
    :meth:`approve` may name: ``once`` always, ``session`` or ``always`` (a
    project rule) when the Worker offers them.
    """

    id: str = ""
    execution_id: str = ""
    tool: str | None = None
    arguments: Any = None
    prompt: str = ""
    #: Why it is asked, and what a yes for longer covers.
    reason: str = ""
    detail: str = ""
    risk_level: str | None = None
    scopes: tuple[str, ...] = ("once",)
    _answer: Callable[..., Any] | None = field(default=None, repr=False, compare=False)

    def approve(self, scope: str = "once"):
        """Let the call run; ``scope`` widens the grant (see ``scopes``)."""
        return self._answer(self, "answer", {"answer": "approve", "scope": scope})

    def deny(self, reason: str | None = None):
        """Refuse the call; ``reason`` reaches the model."""
        return self._answer(self, "decline", reason)


#: The kind of a question whose answer goes into a page or a command and nowhere else.
PROTECTED_FORM = "secure_input"


@dataclass(frozen=True)
class Question(Event):
    """The agent asks something (a ``question.asked`` of kind ``ask``,
    ``confirm``, ``form`` or ``ask_many``, or a Program's follow-up question).

    The answer's shape follows ``kind``: a string from ``options`` (or any
    string when ``allow_custom``), a list for ``multi``, a bool for
    ``confirm``, a dict matching ``schema`` for ``form``, a list with one
    answer per entry of ``questions`` for ``ask_many``; a ``follow_up``
    question takes a string. One of kind :data:`PROTECTED_FORM` asks for a
    password, a PIN or a code: it can only be declined here, or left open for
    the person to fill in in OpenProgram.
    """

    id: str = ""
    execution_id: str = ""
    kind: str = "ask"
    prompt: str = ""
    options: tuple[str, ...] = ()
    multi: bool = False
    allow_custom: bool = True
    schema: dict = field(default_factory=dict)
    questions: tuple = ()
    _answer: Callable[..., Any] | None = field(default=None, repr=False, compare=False)

    def answer(self, value: Any):
        """Answer the question."""
        return self._answer(self, "answer", value)

    def decline(self, reason: str | None = None):
        """Leave it unanswered; the agent goes on without an answer."""
        return self._answer(self, "decline", reason)


@dataclass(frozen=True)
class TurnResult:
    """How a turn ended.

    ``status`` is ``completed`` or ``cancelled`` (a failed turn raises
    :class:`TurnFailed` instead). ``text`` is the reply's text, the part
    written before the stop for a cancelled turn. ``usage`` adds up every
    model request of the turn; ``None`` when the Worker reported none.
    """

    session_id: str
    text: str
    status: str = "completed"
    execution_id: str | None = None
    msg_id: str | None = None
    reply_id: str | None = None
    structured_output: Any = None
    parsed: Any = None
    tool_calls: tuple[ToolCall, ...] = ()
    usage: Usage | None = None
    local_command: str | None = None
    raw: dict = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class ProgramResult:
    """How a Program run ended: its code node's ``output`` and ``status``."""

    session_id: str
    name: str
    output: Any
    status: str
    execution_id: str
    node_id: str


@dataclass(frozen=True)
class SessionInfo:
    """One conversation as the sidebar lists it."""

    id: str
    title: str
    agent_id: str | None = None
    status: str = ""
    created_at: float = 0.0
    updated_at: float = 0.0
    project: str | None = None
    archived: bool = False
    raw: dict = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class AgentInfo:
    """One saved Agent."""

    id: str
    name: str
    default: bool = False
    model: str | None = None
    raw: dict = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class ModelInfo:
    """One model enabled in Settings; ``id`` is what ``model=`` takes."""

    id: str
    provider: str
    name: str
    raw: dict = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class Message:
    """One stored message of a conversation's current branch."""

    id: str
    role: str
    text: str
    raw: dict = field(default_factory=dict, repr=False, compare=False)


# -- frames to events --------------------------------------------------------

def _arguments(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def stream_event(session_id: str, data: dict) -> Event | None:
    """The event a ``chat_response`` ``stream_event`` frame's data stands for."""
    event = data.get("event")
    if not isinstance(event, dict):
        return None
    kind = event.get("type")
    if kind == "text":
        return TextDelta(session_id, data, text=str(event.get("text") or ""))
    if kind == "thinking":
        return ThinkingDelta(session_id, data, text=str(event.get("text") or ""))
    if kind == "tool_use":
        return ToolCall(session_id, data, id=str(event.get("tool_call_id") or ""),
                        name=str(event.get("tool") or ""), arguments=_arguments(event.get("input")))
    if kind == "tool_result":
        return ToolResult(session_id, data, id=str(event.get("tool_call_id") or ""),
                          name=str(event.get("tool") or ""), output=event.get("result"),
                          is_error=bool(event.get("is_error")))
    return OtherEvent(session_id, data, kind=str(kind or ""))


def usage_of(data: dict) -> Usage | None:
    """The turn's :class:`Usage` from its ``result`` frame's data, if reported."""
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return None

    def count(name: str) -> int:
        value = usage.get(name)
        return value if type(value) is int else 0

    return Usage(input_tokens=count("input_tokens"), output_tokens=count("output_tokens"),
                 cache_read_tokens=count("cache_read_tokens"),
                 cache_write_tokens=count("cache_write_tokens"),
                 requests=count("provider_request_count"))


def waiting_event(data: dict, answer: Callable[..., Any]) -> Event:
    """The :class:`ApprovalRequest` or :class:`Question` a ``question.asked`` frame opens."""
    session_id = str(data.get("session_id") or "")
    if data.get("kind") == "approval":
        scopes = data.get("allowed_scopes")
        return ApprovalRequest(
            session_id, data, id=str(data.get("id") or ""),
            execution_id=str(data.get("execution_id") or ""), tool=data.get("tool"),
            arguments=data.get("args"), prompt=str(data.get("prompt") or ""),
            reason=str(data.get("reason") or ""), detail=str(data.get("detail") or ""), risk_level=data.get("risk_level"),
            scopes=tuple(scopes) if isinstance(scopes, list) and scopes else ("once",),
            _answer=answer,
        )
    return Question(
        session_id, data, id=str(data.get("id") or ""),
        execution_id=str(data.get("execution_id") or ""), kind=str(data.get("kind") or "ask"),
        prompt=str(data.get("prompt") or ""),
        options=tuple(str(item) for item in data.get("options") or ()),
        multi=bool(data.get("multi")), allow_custom=data.get("allow_custom") is not False,
        schema=dict(data.get("schema") or {}), questions=tuple(data.get("questions") or ()),
        _answer=answer,
    )


def message_text(content: Any) -> str:
    """The text of a stored message, whichever shape it was saved in."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(part.get("text") or "") for part in content
                       if isinstance(part, dict) and part.get("type") in (None, "text"))
    return "" if content is None else str(content)


__all__ = [
    "AgentInfo", "ApprovalRequest", "Event", "Message", "ModelInfo", "OtherEvent", "ProgramResult",
    "Question", "SessionInfo", "StatusChanged", "TextDelta", "ThinkingDelta", "ToolCall", "ToolResult",
    "TurnResult", "TurnStarted", "Usage", "UsageUpdate",
]
