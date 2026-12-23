"""The execution commands on the wire: one definition of their fields.

The Worker checks a command against these types, and the TypeScript and Swift
clients take their field names from what ``scripts/generators/wire_types.py``
generates from them. What answers a command, and the other frames, is in
``interfaces/server/wire_schema.py``.
"""
# No ``from __future__ import annotations``: with it ``NotRequired`` is a string
# when the class is made, and ``__required_keys__`` counts the field as required.
import types
from functools import cache
from typing import Any, Literal, NotRequired, TypedDict, Union, get_args, get_origin, get_type_hints, is_typeddict


class NoPayload(TypedDict):
    """The payload of a command that takes none: an empty object."""


class ContinuePayload(TypedDict):
    # What a paused execution whose code changed goes on with.
    code_change_policy: NotRequired[Literal["keep_original", "use_latest"]]


class SteerPayload(TypedDict):
    message: str
    attachments: NotRequired[list[dict[str, Any]]]


class ForkPayload(TypedDict):
    manifest_id: str
    checkpoint_id: str
    proof_hash: str


class RetryPayload(TypedDict):
    checkpoint_id: NotRequired[str | None]


class WaitAnswerPayload(TypedDict):
    wait_id: str
    # What ``question.asked`` calls ``wait_generation``.
    generation: int
    answer: Any


class WaitDeclinePayload(TypedDict):
    wait_id: str
    generation: int
    reason: NotRequired[str | None]


class ExecutionTarget(TypedDict):
    """What every command names: itself, its execution and the version the client saw."""

    type: Literal["execution.command"]
    command_id: str
    execution_id: str
    expected_version: int


class PauseCommand(ExecutionTarget):
    action: Literal["execution.pause"]
    payload: NotRequired[NoPayload]


class ContinueCommand(ExecutionTarget):
    action: Literal["execution.continue"]
    payload: NotRequired[ContinuePayload]


class StepCommand(ExecutionTarget):
    action: Literal["execution.step"]
    payload: NotRequired[NoPayload]


class SteerCommand(ExecutionTarget):
    action: Literal["execution.steer"]
    payload: SteerPayload


class CancelCommand(ExecutionTarget):
    action: Literal["execution.cancel"]
    payload: NotRequired[NoPayload]


class ForkCommand(ExecutionTarget):
    action: Literal["execution.fork"]
    payload: ForkPayload


class RetryCommand(ExecutionTarget):
    action: Literal["execution.retry"]
    payload: NotRequired[RetryPayload]


class WaitAnswerCommand(ExecutionTarget):
    action: Literal["execution.wait.answer"]
    payload: WaitAnswerPayload


class WaitDeclineCommand(ExecutionTarget):
    action: Literal["execution.wait.decline"]
    payload: WaitDeclinePayload


class CancelRequestCommand(TypedDict):
    """A stop that names a send, for a client not told its execution yet.

    Only for a Worker that announces ``cancel_by_request``. No version is
    needed: a send has none before its execution exists.
    """

    type: Literal["execution.command"]
    action: Literal["execution.cancel"]
    command_id: str
    session_id: str
    client_request_id: str
    expected_version: NotRequired[int]
    payload: NotRequired[NoPayload]


ExecutionCommand = Union[
    PauseCommand, ContinueCommand, StepCommand, SteerCommand, CancelCommand,
    ForkCommand, RetryCommand, WaitAnswerCommand, WaitDeclineCommand,
]

#: The command of each runtime-control operation.
COMMANDS: dict[str, type] = {
    "pause": PauseCommand, "continue": ContinueCommand, "step": StepCommand,
    "steer": SteerCommand, "cancel": CancelCommand, "fork": ForkCommand,
    "retry": RetryCommand, "wait_answer": WaitAnswerCommand, "wait_decline": WaitDeclineCommand,
}


@cache
def fields_of(record: type) -> dict[str, Any]:
    """Each field of a ``TypedDict`` with its type; what is required is in ``__required_keys__``."""
    return get_type_hints(record)


#: The ``action`` that carries each operation.
PUBLIC_COMMAND_ACTIONS: dict[str, str] = {
    operation: get_args(fields_of(command)["action"])[0] for operation, command in COMMANDS.items()
}


def mismatch(value: Any, expected: Any, where: str = "", *, without: str | None = None) -> str | None:
    """Where ``value`` is not of the type ``expected``, else ``None``.

    A record has exactly the fields of its definition. ``without`` leaves one
    field of the outermost record unread. ``True`` is no number.
    """
    if expected is Any:
        return None
    if is_typeddict(expected):
        if not isinstance(value, dict):
            return where or expected.__name__
        fields = fields_of(expected)
        for name in dict.fromkeys([*value, *sorted(expected.__required_keys__)]):
            if without is not None and name == without:
                continue
            path = f"{where}.{name}" if where else str(name)
            if name not in fields or name not in value:
                return path
            found = mismatch(value[name], fields[name], path)
            if found:
                return found
        return None
    origin = get_origin(expected)
    if origin in (Union, types.UnionType):
        matches = any(mismatch(value, item) is None for item in get_args(expected))
    elif origin is Literal:
        matches = any(type(value) is type(item) and value == item for item in get_args(expected))
    elif origin is list:
        if not isinstance(value, list):
            return where or "list"
        return next((found for index, item in enumerate(value)
                     if (found := mismatch(item, get_args(expected)[0], f"{where}[{index}]"))), None)
    elif origin is dict:
        if not isinstance(value, dict):
            return where or "dict"
        key_type, item_type = get_args(expected)
        return next((found for key, item in value.items()
                     if (found := mismatch(key, key_type, f"{where}[{key!r}]")
                         or mismatch(item, item_type, f"{where}[{key!r}]"))), None)
    elif expected is type(None):
        matches = value is None
    elif expected is float:
        matches = isinstance(value, (int, float)) and not isinstance(value, bool)
    elif expected is int:
        matches = isinstance(value, int) and not isinstance(value, bool)
    else:
        matches = isinstance(value, expected)
    return None if matches else where or "value"


_ID_LIMITS = {"command_id": 256, "execution_id": 256, "session_id": 256, "client_request_id": 128}
_NON_EMPTY_IN_PAYLOAD = ("wait_id", "manifest_id", "checkpoint_id", "proof_hash")
STEER_MESSAGE_LIMIT = 4096
STEER_ATTACHMENT_LIMIT = 20


def _envelope_error(cmd: Any, command: type) -> str | None:
    if mismatch(cmd, command, without="payload") is not None:
        return "invalid_command"
    if any(name in cmd and not 0 < len(cmd[name]) <= limit for name, limit in _ID_LIMITS.items()):
        return "invalid_command"
    return "invalid_command" if cmd.get("expected_version", 0) < 0 else None


def _payload_within_limits(operation: str, payload: dict) -> bool:
    if any(payload.get(name) == "" for name in _NON_EMPTY_IN_PAYLOAD):
        return False
    if operation != "steer":
        return True
    message, attachments = payload["message"], payload.get("attachments", [])
    return (len(message) <= STEER_MESSAGE_LIMIT and len(attachments) <= STEER_ATTACHMENT_LIMIT
            and bool(message.strip() or attachments))


def validate_execution_command_request(cmd: dict, operation: str) -> str | None:
    """Validate the one public command envelope before touching a runtime.

    Target identity, actor, session, project, lease, and capability data are
    server-owned.  A transport cannot supply any of them as a second control
    path.
    """
    command = COMMANDS.get(operation)
    if command is None or _envelope_error(cmd, command) is not None:
        return "invalid_command"
    # A payload left out is an empty one, so a command that needs one is
    # refused for its payload.
    payload = cmd.get("payload", {})
    if not isinstance(payload, dict):
        return "invalid_command"
    if mismatch(payload, fields_of(command)["payload"]) is not None or not _payload_within_limits(operation, payload):
        return "invalid_payload"
    return None


def validate_request_target(cmd: dict) -> str | None:
    """Validate a stop that names a send: only a cancel may."""
    error = _envelope_error(cmd, CancelRequestCommand)
    if error is not None:
        return error
    # Any empty value was always read as no payload.
    return "invalid_payload" if cmd.get("payload") else None


def command_frame(command: type, **fields: Any) -> dict[str, Any]:
    """The frame of one ``command``, for a client written in Python.

    ``TypeError`` for a name the definition does not have or a required one
    that is missing: that is an error in the calling code. The values are
    checked by the Worker that receives the frame.
    """
    types_of = fields_of(command)
    fields = {name: get_args(types_of[name])[0] for name in ("type", "action")} | fields
    for record, given in ((command, fields), (types_of["payload"], fields.get("payload", {}))):
        unknown, missing = given.keys() - fields_of(record), record.__required_keys__ - given.keys()
        if unknown or missing:
            raise TypeError(f"{record.__name__}: unknown {sorted(unknown)}, missing {sorted(missing)}")
    return fields


__all__ = [
    "COMMANDS", "CancelCommand", "CancelRequestCommand", "ContinueCommand", "ContinuePayload",
    "ExecutionCommand", "ExecutionTarget", "ForkCommand", "ForkPayload", "NoPayload",
    "PUBLIC_COMMAND_ACTIONS", "PauseCommand", "RetryCommand", "RetryPayload",
    "STEER_ATTACHMENT_LIMIT", "STEER_MESSAGE_LIMIT", "SteerCommand", "SteerPayload", "StepCommand",
    "WaitAnswerCommand", "WaitAnswerPayload", "WaitDeclineCommand", "WaitDeclinePayload",
    "command_frame", "fields_of", "mismatch", "validate_execution_command_request",
    "validate_request_target",
]
