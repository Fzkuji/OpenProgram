"""The wire definition: who reads it, what it accepts, and what is generated from it."""
import copy
from typing import NotRequired, TypedDict, get_type_hints

import pytest

from openprogram.interfaces.server import wire_schema
from openprogram.runtime.execution.control import command_schema, submission
from scripts.generators import wire_types

_PAYLOADS = {
    "pause": [{}],
    "continue": [{}, {"code_change_policy": "use_latest"}],
    "step": [{}],
    "steer": [{"message": "go on", "attachments": [{"data": "AA=="}]}, {"message": "go on"}],
    "cancel": [{}],
    "fork": [{"manifest_id": "m", "checkpoint_id": "c", "proof_hash": "p"}],
    "retry": [{}, {"checkpoint_id": "c"}, {"checkpoint_id": None}],
    "wait_answer": [{"wait_id": "w", "generation": 2, "answer": {"answer": "approve"}}],
    "wait_decline": [{"wait_id": "w", "generation": 2, "reason": "no"}, {"wait_id": "w", "generation": 2}],
    "cancel_request": [{}],
}
_VALUES = (None, True, 1, 1.5, "", "x", [], ["x"], [{}], {}, {"x": 1})


def _command(operation: str, payload: dict) -> dict:
    target = ({"session_id": "s", "client_request_id": "r"} if operation == "cancel_request"
              else {"execution_id": "e", "expected_version": 3})
    action = "execution.cancel" if operation == "cancel_request" else submission.PUBLIC_COMMAND_ACTIONS[operation]
    return {"type": "execution.command", "action": action, "command_id": "k", **target, "payload": payload}


def _changes(command: dict):
    """``command`` with one key removed, added, renamed or given another value."""
    for where in ("", "payload"):
        record = command[where] if where else command
        for change in ("added", *(f"{how} {name}" for name in record for how in ("removed", "renamed")),
                       *(f"{name}={value!r}" for name in record for value in _VALUES)):
            changed = copy.deepcopy(command)
            into = changed[where] if where else changed
            if change == "added":
                into["session"] = "s"
            elif change.startswith("removed "):
                del into[change[8:]]
            elif change.startswith("renamed "):
                into[change[8:] + "_x"] = into.pop(change[8:])
            else:
                name = change.split("=")[0]
                into[name] = copy.deepcopy(next(v for v in _VALUES if f"{name}={v!r}" == change))
            yield f"{where} {change}".strip(), changed


#: The changes that leave a command valid, as the hand-written check this
#: definition replaced decided them; it refused every other one.
_ACCEPTED = {
    "*": {"command_id='x'", "execution_id='x'", "expected_version=1", "session_id='x'", "client_request_id='x'"},
    "pause": {"removed payload", "payload={}"},
    "continue": {"removed payload", "payload={}", "payload removed code_change_policy"},
    "step": {"removed payload", "payload={}"},
    "cancel": {"removed payload", "payload={}"},
    "retry": {"removed payload", "payload={}", "payload removed checkpoint_id", "payload checkpoint_id='x'",
              "payload checkpoint_id=None"},
    "steer": {"payload removed attachments", "payload message='x'", "payload attachments=[]",
              "payload attachments=[{}]"},
    "fork": {"payload manifest_id='x'", "payload checkpoint_id='x'", "payload proof_hash='x'"},
    "wait_answer": {"payload wait_id='x'", "payload generation=1", *(f"payload answer={value!r}" for value in _VALUES)},
    "wait_decline": {"payload wait_id='x'", "payload generation=1", "payload removed reason", "payload reason=None",
                     "payload reason=''", "payload reason='x'"},
    # Its payload was only asked to be empty, whatever the empty value.
    "cancel_request": {"removed payload", "payload={}", "payload=None", "payload=''", "payload=[]"},
}

#: These change the envelope and are refused for the payload.
_WRONG_PAYLOAD = {"removed payload", "payload={}", "payload={'x': 1}"}


@pytest.mark.parametrize("operation", _PAYLOADS)
def test_a_command_is_valid_only_with_the_fields_of_its_definition(operation):
    def verdict(command):
        if operation == "cancel_request":
            return submission.validate_request_target(command)
        return submission.validate_execution_command_request(command, operation)

    for payload in _PAYLOADS[operation]:
        command = _command(operation, payload)
        assert verdict(command) is None
        for change, changed in _changes(command):
            if change in _ACCEPTED["*"] | _ACCEPTED[operation] or (
                    # An empty message is one with files.
                    change == "payload message=''" and "attachments" in payload):
                expected = None
            elif change.startswith("payload ") or change in _WRONG_PAYLOAD or (
                    operation == "cancel_request" and change.startswith("payload=")):
                expected = "invalid_payload"
            else:
                expected = "invalid_command"
            assert verdict(changed) == expected, (payload, change)


def test_a_command_past_a_limit_is_refused():
    check = submission.validate_execution_command_request
    steer = _command("steer", {"message": "x" * 4096, "attachments": [{}] * 20})
    assert check(steer, "steer") is None
    assert check({**steer, "payload": {"message": "x" * 4097}}, "steer") == "invalid_payload"
    assert check({**steer, "payload": {"message": "x", "attachments": [{}] * 21}}, "steer") == "invalid_payload"
    assert check({**steer, "payload": {"message": " \n"}}, "steer") == "invalid_payload"
    for field, value in (("command_id", "k" * 257), ("execution_id", "e" * 257), ("expected_version", -1)):
        assert check({**steer, field: value}, "steer") == "invalid_command"
    stop = _command("cancel_request", {})
    assert submission.validate_request_target({**stop, "expected_version": 0}) is None
    for field, value in (("session_id", "s" * 257), ("client_request_id", "r" * 129), ("expected_version", -1)):
        assert submission.validate_request_target({**stop, field: value}) == "invalid_command"
    # Only a caller in Python can give a key that is no string.
    assert check(_command("pause", {None: 1}), "pause") == "invalid_payload"
    assert check("execution.pause", "pause") == check(_command("pause", {}), "wait") == "invalid_command"


def test_a_released_phone_answers_a_wait_under_the_name_the_question_gives_it():
    """``wait_generation`` is read as ``generation``; both together are refused."""
    for operation in ("wait_answer", "wait_decline"):
        payload = _PAYLOADS[operation][0]
        renamed = {("wait_generation" if name == "generation" else name): value for name, value in payload.items()}
        read = submission._accept_released_wait_payload(_command(operation, renamed), operation)
        assert read == _command(operation, payload)
        both = submission._accept_released_wait_payload(_command(operation, {**payload, **renamed}), operation)
        assert submission.validate_execution_command_request(both, operation) == "invalid_payload"


@pytest.mark.parametrize("target", wire_types.TARGETS, ids=lambda path: path.name + " of " + path.parent.parent.name)
def test_a_generated_file_is_what_the_definition_renders(target):
    assert target.read_text(encoding="utf-8") == wire_types.TARGETS[target](), "run python -m scripts.generators.wire_types"


def test_every_record_of_the_definition_is_generated():
    defined = {item for module in (command_schema, wire_schema) for item in vars(module).values()
               if isinstance(item, type) and hasattr(item, "__required_keys__") and item.__module__ == module.__name__}
    # Only the bases other records inherit from are not rendered by themselves.
    assert defined - {*wire_types.SENT, *wire_types.RECEIVED, *wire_types.FRAMES} == {
        command_schema.ExecutionTarget, wire_schema.NumberedFrame}


def test_optional_fields_are_known_as_optional():
    """With ``from __future__ import annotations`` in a schema file every field would count as required."""
    assert command_schema.WaitDeclinePayload.__required_keys__ == {"wait_id", "generation"}
    assert wire_schema.ChatCommand.__required_keys__ == {"action", "text"}
    assert set(get_type_hints(command_schema.CancelCommand)) - command_schema.CancelCommand.__required_keys__ == {"payload"}


class _Part(TypedDict):
    some_id: str


class _Sent(TypedDict):
    parts: list[_Part]
    protocol: NotRequired[int | None]


class _Holds(TypedDict):
    part: _Part


def test_the_two_renderings_of_a_record():
    assert wire_types.render_typescript("made", (_Part, _Sent)).splitlines() == [
        "// made", "", "",
        "export interface _Part {", "  some_id: string;", "}", "",
        "export interface _Sent {", "  parts: _Part[];", "  protocol?: number | null;", "}",
    ]
    swift = wire_types.render_swift("made", sent=(_Sent,), received=(_Part,))
    for line in ("var parts: [_Part]", "var `protocol`: Int?", 'json["parts"] = parts.map(\\.json)',
                 'if let `protocol` { json["protocol"] = `protocol` }',
                 'var someId: String? { return json["some_id"] as? String }'):
        assert line in swift
    assert 'var parts: [_Part]? { return (json["parts"] as? [[String: Any]]).map { $0.map(_Part.init(json:)) } }' in (
        wire_types.render_swift("made", sent=(), received=(_Sent,)))
    assert 'var part: [String: Any]? { return json["part"] as? [String: Any] }' in (
        wire_types.render_swift("made", sent=(_Part,), received=(_Holds,)))


def test_repeat_send_identifies_the_original_receipt_and_its_branch():
    from tests.support.wire_frames import check_frame

    request = {"session_id": "s", "client_request_id": "r"}
    assert check_frame({"action": "chat", "text": "hello", "request_id": "transport",
                        "expected_branch_id": "left", **request}) is wire_schema.ChatCommand
    receipt = {**request, "admitted_branch_id": "left", "execution_id": "e", "status_version": 3}
    assert check_frame({"type": "chat_ack", "data": {
        **receipt, "msg_id": "original",
    }}) is wire_schema.ChatAckFrame
    refusal = {"type": "error", "msg_id": "refusal", "content": "Already admitted", "timestamp": 1.0}
    for code, fields in (
        ("request_admitted", {**receipt, "original_msg_id": "original", "status": "running"}),
        ("request_pending", {**request, "retry_after_ms": 1000}),
        ("send_not_saved", {**receipt, "original_msg_id": "original", "status": "cancelled"}),
    ):
        assert check_frame({"type": "chat_response", "data": {
            **refusal, **fields, "code": code,
        }}) is wire_schema.ChatRefusalFrame
