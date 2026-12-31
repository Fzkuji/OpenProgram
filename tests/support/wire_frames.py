"""Check a frame the Worker sent, or a command a client sent, against the wire definition."""
from __future__ import annotations

from openprogram.interfaces.server import wire_schema as wire
from openprogram.runtime.execution.control.command_schema import (
    PUBLIC_COMMAND_ACTIONS,
    CancelRequestCommand,
    COMMANDS,
    mismatch,
)

_FRAMES = {
    "chat_ack": (wire.ChatAckFrame,),
    "chat_waiting": (wire.ChatWaitingFrame,),
    "waiting_messages": (wire.WaitingMessagesFrame,),
    ("chat_response", "result"): (wire.TurnResultFrame,),
    # A send that started no turn, or a turn that failed.
    ("chat_response", "error"): (wire.ChatRefusalFrame, wire.TurnErrorFrame),
    "execution.command.updated": (wire.ExecutionCommandUpdatedFrame,),
    "question.asked": (wire.QuestionAskedFrame,),
    "question.replied": (wire.QuestionRepliedFrame,),
    "question.rejected": (wire.QuestionRejectedFrame,),
    "history_fragment": (wire.HistoryFragmentFrame,),
}
_COMMANDS = {PUBLIC_COMMAND_ACTIONS[operation]: command for operation, command in COMMANDS.items()}


def definitions_of(frame: dict) -> tuple[type, ...]:
    """The definitions ``frame`` may follow; empty for a frame that has none yet."""
    if frame.get("type") == "error" and frame.get("error") == "forbidden" and "data" not in frame:
        return (wire.AccessRefusal,)
    if frame.get("action") == "chat":
        return (wire.ChatCommand,)
    if frame.get("action") == "waiting_message":
        return (wire.WaitingMessageCommand,)
    if frame.get("type") == "execution.command":
        return (CancelRequestCommand if "client_request_id" in frame else _COMMANDS[frame["action"]],)
    data = frame.get("data")
    kind = data.get("type") if isinstance(data, dict) else None
    return _FRAMES.get(frame.get("type")) or _FRAMES.get((frame.get("type"), kind)) or ()


def check_frame(frame: dict) -> type:
    """The definition ``frame`` follows; fails when it follows none of its own."""
    definitions = definitions_of(frame)
    wrong = {}
    for definition in definitions:
        wrong[definition.__name__] = mismatch(frame, definition)
        if wrong[definition.__name__] is None:
            return definition
    raise AssertionError(f"not as defined: {wrong}" if wrong else f"no definition for {frame.get('type')}")
