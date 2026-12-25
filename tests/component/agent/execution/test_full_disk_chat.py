"""On a full disk a message is refused before anything is written, and a running turn ends while its end still fits."""
from __future__ import annotations

import asyncio
import errno
import json
import sqlite3

import pytest

from openprogram.host._platform import disk_space
from openprogram.state import disk_room
from tests.component.agent.execution import test_agent_continuation_real as _real
from tests.component.agent.execution import test_start_failures_chat as _chat
from tests.component.providers.scripted_provider import ScriptedText

# Shared pytest fixtures, bound at module level so pytest collects them here.
real_agent_chat = _real.real_agent_chat
frames = _chat.frames


@pytest.fixture
def left(monkeypatch):
    """Set how many bytes the disk has left."""
    def say(free: int) -> None:
        monkeypatch.setattr(disk_space, "space_of", lambda _path: disk_space.Space(free, 10 ** 12))
    say(10 ** 11)
    return say


def _send(h, text: str = "hello") -> list[dict]:
    """What the sender is told."""
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    told: list[dict] = []

    class Socket(_real._WebSocket):
        async def send_text(self, frame):
            told.append(json.loads(frame))

    asyncio.run(handle_chat(Socket(), {
        "text": text, "session_id": h.session_id, "permission_mode": "bypass", "client_request_id": f"send-{text}"}))
    _real._wait(lambda: not h.server._is_run_active(h.session_id), timeout=20)
    return [frame["data"] for frame in told if frame.get("type") == "chat_response" and frame["data"]["type"] == "error"]


def _assert_refused(h, errors: list[dict]) -> None:
    [refused] = errors
    assert refused["code"] == refused["kind"] == "disk_full" and refused["retryable"] is True
    assert "the message was not sent" in refused["content"]
    assert h.sessions.get_messages(h.session_id) == [] and h.store.list_for_session(h.session_id) == []


def test_a_message_is_refused_before_anything_is_written_and_goes_later(real_agent_chat, frames, left):
    h = real_agent_chat
    left(disk_space.NO_ROOM_BELOW - 1)
    _assert_refused(h, _send(h))

    left(10 ** 11)
    h.provider.add_response(ScriptedText("an answer"))
    assert _send(h, "again") == []
    assert h.sessions.get_branch(h.session_id)[-1]["content"] == "an answer"


@pytest.mark.parametrize("error", [
    OSError(errno.ENOSPC, "No space left on device"),
    sqlite3.OperationalError("database or disk is full"),
])
def test_a_message_the_disk_refuses_leaves_no_turn_behind(real_agent_chat, frames, left, monkeypatch, error):
    h = real_agent_chat
    if isinstance(error, sqlite3.Error):
        error.sqlite_errorcode = sqlite3.SQLITE_FULL
    from openprogram.interfaces.server.websocket_actions.chat import turn

    def refuse(*_args, **_kwargs):
        raise error

    with monkeypatch.context() as patch:
        patch.setattr(turn, "_write_user_message", refuse)
        _assert_refused(h, _send(h))
    h.provider.add_response(ScriptedText("an answer"))
    assert _send(h, "again") == [], "the slot of the refused send is free"
    assert h.sessions.get_branch(h.session_id)[-1]["content"] == "an answer"


def test_an_edit_on_a_full_disk_is_refused_with_its_reason(real_agent_chat, frames, left, monkeypatch):
    from openprogram.interfaces.server.routes.chat_branches import _fork_response, _fork_user_turn_and_run

    h = real_agent_chat
    h.provider.add_response(ScriptedText("an answer"))
    assert _send(h) == []
    before = [row["id"] for row in h.sessions.get_messages(h.session_id)]
    [question] = [row for row in h.sessions.get_branch(h.session_id) if row["role"] == "user"]
    monkeypatch.setitem(h.server._sessions, h.session_id, {"id": h.session_id, "messages": []})
    left(disk_space.NO_ROOM_BELOW - 1)

    for changed in ("another question", None):
        answer = _fork_response(_fork_user_turn_and_run(h.session_id, question["id"], changed))
        assert answer.status_code == 507, answer.body
        assert json.loads(answer.body) == {"error": disk_room.NOT_SENT, "code": "disk_full"}
    assert [row["id"] for row in h.sessions.get_messages(h.session_id)] == before
    assert not h.server._is_run_active(h.session_id)


def test_a_turn_of_the_scheduler_or_a_channel_is_refused_too(real_agent_chat, left):
    from openprogram.runtime.conversation.production_driver import AgentDriverError

    left(disk_space.NO_ROOM_BELOW - 1)
    with pytest.raises(AgentDriverError) as refused:
        _chat._admit_chat(real_agent_chat)
    assert refused.value.code == "disk_full"
    assert disk_space.is_disk_full(refused.value), "every other command that starts a turn says it too"


def test_a_running_turn_ends_before_its_next_call_and_keeps_what_it_has(real_agent_chat, frames, left):
    h = real_agent_chat
    left(disk_space.STOP_BELOW - 1)     # the message was admitted a moment before
    admits = disk_room.has_room_for_a_turn
    disk_room.has_room_for_a_turn = lambda: True
    try:
        _send(h)
    finally:
        disk_room.has_room_for_a_turn = admits
    _chat._drain(h)
    [reply] = _chat._replies(h)
    assert reply["status"] == "error" and "The disk is full, so the reply stopped here" in reply["content"]
    [told] = _chat._error_frames(frames)
    assert told["kind"] == "disk_full" and told["retryable"] is False
