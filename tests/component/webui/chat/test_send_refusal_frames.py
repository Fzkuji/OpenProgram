"""The Worker's answers to a send it did not admit are the frames the clients are tested with."""
from __future__ import annotations

import asyncio
import json
import threading

import pytest

from openprogram.interfaces.send_refusal import SEND_REFUSALS, send_answer
from openprogram.interfaces.server import server
from openprogram.interfaces.server.server_runtime.websocket_dispatch import _run_command
from openprogram.runtime.permissions.authority import owner_authority
from tests.support.refusal_frames import CASES, REPEAT_CASES, frames_of
from tests.support.wire_frames import check_frame

#: No other test of this process gave this conversation to anybody.
_SESSION = "refused-send"
_IDS = {"session": _SESSION, "logical": "logical", "transport": "wire"}
_COMMAND = {"action": "chat", "text": "private text", "session_id": _SESSION, "client_request_id": "logical",
            "request_id": "wire"}


class _Page:
    def __init__(self, authority):
        self.scope = {"state": {"authority": authority}}
        self.sent = []

    async def send_text(self, text):
        self.sent.append(json.loads(text))


def _answers(command, authority=None):
    page = _Page(authority or owner_authority("owner/install/0123456789abcdef"))
    asyncio.run(_run_command(page, command))
    return page.sent


def _outcome(frames, *, after_ack=False, repeated=False):
    """A client's reading: one that has the acknowledgement no longer asks."""
    answers = [] if after_ack else [
        found for frame in frames
        if (found := send_answer(frame, session_id=_SESSION, request_id="wire", client_request_id="logical",
                                 repeated=repeated))]
    if not answers:
        return "ignored", None
    return ("refused", answers[0].code) if answers[0].refused else ("unknown", None)


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_every_frame_is_read_as_its_case_says(case):
    found = _outcome(frames_of(case, **_IDS), after_ack=case.get("after_ack", False))
    assert found == (case["expect"], case.get("code"))


@pytest.mark.parametrize("case", REPEAT_CASES, ids=lambda case: case["name"])
def test_a_refused_repeat_leaves_the_send_open(case):
    assert _outcome(frames_of(case, **_IDS), repeated=True) == (case["expect"], None)


def test_the_cases_cover_every_code_and_no_other():
    assert {case["code"] for case in CASES if case["expect"] == "refused"} == set(SEND_REFUSALS)
    assert all("code" not in case for case in CASES if case["expect"] != "refused")


@pytest.fixture
def _handler_must_not_run(monkeypatch):
    async def reached(_ws, _cmd):
        pytest.fail("a refused send reached its handler")

    monkeypatch.setattr(server, "WS_ACTIONS", {"chat": reached})


def _forbidden(monkeypatch):
    return {"speaker_kind": "api_key", "scopes": ["chat:read"]}


def _stopping(monkeypatch):
    stop = threading.Event()
    stop.set()
    monkeypatch.setattr(server, "_server_stopping", stop)


def _verifying(monkeypatch):
    monkeypatch.setattr("openprogram.operations.self_update.verification.ui_checks.permits_ws_command",
                        lambda *_: False)


def _no_action(monkeypatch):
    monkeypatch.setattr(server, "WS_ACTIONS", {})


def _away(monkeypatch, opens=None):
    """The conversation is on a computer whose connection ``opens`` (it does not, by default)."""
    from openprogram.interfaces.server.remote_machines import forward

    async def closed(_upstream):
        return False

    monkeypatch.setattr(forward, "target", lambda cmd: ("machine", cmd))
    monkeypatch.setattr(forward.links, "ambiguous", lambda _sid: False)
    monkeypatch.setattr(forward, "_is_local", lambda _sid: False)
    monkeypatch.setattr(forward.mesh_bridge, "is_mesh_peer", lambda _machine: False)
    monkeypatch.setattr(forward.Upstream, "_open", opens or closed)


@pytest.mark.usefixtures("_handler_must_not_run")
@pytest.mark.parametrize("prepare, code", [
    (_forbidden, "forbidden"), (_stopping, "worker_stopping"), (_verifying, "ui_verification_active"),
    (_no_action, "unknown_action"), (_away, "machine_unreachable"),
])
def test_a_send_refused_before_its_handler_is_answered_once_with_its_identifiers(monkeypatch, prepare, code):
    [frame] = _answers(_COMMAND, prepare(monkeypatch))
    assert _outcome([frame]) == ("refused", code)
    assert "private text" not in str(frame)
    # The same fields as the frame the clients are tested with.
    source = frame.get("data", frame)
    for case in CASES:
        if case.get("code") == code:
            for told in frames_of(case, **_IDS):
                assert told["type"] == frame["type"]
                assert told.get("data", told).keys() <= source.keys() | {"message"}, case["name"]
    if code == "forbidden":
        assert check_frame(frame).__name__ == "AccessRefusal"


def test_a_handler_that_fails_leaves_the_outcome_unknown(monkeypatch):
    async def fails(_ws, _cmd):
        raise RuntimeError("private detail")

    monkeypatch.setattr(server, "WS_ACTIONS", {"chat": fails})
    [frame] = _answers(_COMMAND)
    assert _outcome([frame]) == ("unknown", None) and "private detail" not in str(frame)


def test_an_api_key_is_told_of_a_failure_and_keeps_its_connection(monkeypatch):
    """The store of error notices is the owner's; a failure to write it closed the connection."""
    async def fails(_ws, _cmd):
        raise RuntimeError("private detail")

    monkeypatch.setattr(server, "WS_ACTIONS", {"chat": fails})
    monkeypatch.setattr(_Page, "close", lambda *_, **__: pytest.fail("the connection was closed"), raising=False)
    [frame] = _answers(_COMMAND, {"speaker_kind": "api_key", "scopes": ["chat:write"], "workspace_id": "default"})
    assert _outcome([frame]) == ("unknown", None)


def test_a_refusal_names_a_send_only_with_its_transmission():
    """Without it a client could not tell this answer from one to an earlier transmission."""
    key = {"speaker_kind": "api_key", "scopes": ["chat:read"]}
    for request_id in (None, "bad\nid"):
        [frame] = _answers({**_COMMAND, "request_id": request_id}, key)
        assert frame.keys() == {"type", "error", "action", "detail"}
        assert _outcome([frame]) == ("ignored", None)


@pytest.mark.usefixtures("_handler_must_not_run")
def test_a_message_whose_connection_broke_while_it_was_written_may_have_arrived(monkeypatch):
    written = []

    class Broken:
        async def send(self, text):
            written.append(json.loads(text)["text"])
            raise OSError("the connection ended")

        async def close(self):
            """Nothing to close."""

    async def opens(upstream):
        upstream.socket = Broken()
        return True

    _away(monkeypatch, opens)
    [frame] = _answers(_COMMAND)
    assert written == ["private text"]
    assert _outcome([frame]) == ("unknown", None)


def test_a_write_that_failed_late_leaves_the_next_connection_open(monkeypatch):
    """Another command had opened it; closing it lost that command's answer."""
    from openprogram.interfaces.server.remote_machines import forward

    closed = []

    class Connection:
        async def send(self, _text):
            """The reader notices the end first, and another command opens the next connection."""
            upstream.socket = following
            raise OSError("the connection ended")

        async def close(self):
            closed.append(self)

    async def lost():
        return await upstream.send("{}")

    upstream = forward.Upstream(None, "machine")
    upstream.socket, following = Connection(), Connection()
    assert asyncio.run(lost()) == forward.LOST
    assert upstream.socket is following and closed == []
