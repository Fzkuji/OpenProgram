"""The count shown for a conversation follows its shown branch, whoever moved it.

Real turns through the driver and the store: a typed message, an edited one, a
turn nobody typed and a switch of branches. Clients are sent the count of what
the shown branch holds, and opening the conversation never shows another one's.
"""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest

from openprogram.interfaces.server.server_runtime import context_count
from openprogram.models.providers.types import Usage
from tests.component.agent.execution.test_agent_continuation_real import (  # noqa: F401
    _wait,
    _WebSocket,
    real_agent_chat,
)
from tests.component.providers.scripted_provider import ScriptedText


@pytest.fixture
def chat(real_agent_chat, monkeypatch):  # noqa: F811
    """An open conversation whose provider measures every request, and the counts sent to clients."""
    h = real_agent_chat
    conv = {"id": h.session_id}
    monkeypatch.setitem(h.server._sessions, h.session_id, conv)
    monkeypatch.setattr(h.server, "_get_or_create_session", lambda *_a, **_k: conv)
    sent: list[dict] = []
    monkeypatch.setattr(h.server, "_broadcast_chat_response", lambda _sid, _msg, data: sent.append(dict(data))
                        if data.get("type") == "context_stats" else None)
    sizes: list[int] = []
    answer = h.provider.stream_simple

    async def measured(model, context, options=None):
        async for event in answer(model, context, options):
            if event.type == "done":
                event.message.usage = Usage(input=sizes.pop(0), output=5, tokens_reported=True)
            yield event

    monkeypatch.setattr(h.provider, "stream_simple", measured)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    unsubscribe = context_count.follow(loop)

    def reply(text: str, size: int) -> None:
        h.provider.add_response(ScriptedText(text))
        sizes.append(size)

    def settled() -> dict:
        """The last count sent, once nothing runs and none is on its way."""
        _wait(lambda: not h.server._is_run_active(h.session_id) and not context_count.pending(h.session_id)
              and sent and sent[-1]["head_id"] == h.sessions.get_session(h.session_id)["head_id"], detail=lambda: sent)
        return sent[-1]

    yield SimpleNamespace(h=h, conv=conv, sent=sent, reply=reply, settled=settled, sid=h.session_id)
    unsubscribe()
    loop.call_soon_threadsafe(loop.stop)
    thread.join(10)
    loop.close()


def _type(chat, text: str) -> str:
    """Send a typed message and wait for its count; the message's id."""
    from openprogram.interfaces.server.websocket_actions.chat import handle_chat

    asyncio.run(handle_chat(_WebSocket(), {"text": text, "session_id": chat.sid, "permission_mode": "bypass"}))
    chat.settled()
    return [row for row in chat.h.sessions.get_branch(chat.sid) if row["role"] == "user"][-1]["id"]


def _shown(count: dict) -> tuple:
    return count["basis"], count["total_used"]


def test_an_edited_turn_shows_its_own_count_at_once_and_when_it_ends(chat):
    from openprogram.interfaces.server.routes.chat_branches import _fork_user_turn_and_run

    chat.reply("a long answer " * 50, 1_500)
    asked = _type(chat, "a long question " * 200)
    assert _shown(chat.sent[-1]) == ("measured", 1_500)

    chat.h.provider.block_calls.add(1)
    chat.reply("short", 700)
    before = len(chat.sent)
    started = _fork_user_turn_and_run(chat.sid, asked, "short?")
    assert "__error__" not in started, started
    # While its first request runs, the ring no longer shows the branch that was left.
    first = _wait(lambda: chat.sent[before:] and chat.sent[before], detail=lambda: chat.sent)
    assert first["basis"] == "estimated" and first["head_id"] == started["msg_id"]
    chat.h.provider.release.set()
    assert _shown(chat.settled()) == ("measured", 700)


def test_a_turn_nobody_typed_shows_its_count(chat):
    """A merge, a scheduled run and a turn after a restart send their frames the same way."""
    from openprogram.runtime.conversation.turn_admission.owner_turn import start_owner_turn

    chat.reply("one", 900)
    _type(chat, "hello")
    chat.reply("two", 1_100)
    before = len(chat.sent)
    start_owner_turn(session_id=chat.sid, agent_id="main", text="go on", source="web")
    _wait(lambda: len(chat.sent) > before and chat.sent[-1]["total_used"] == 1_100, detail=lambda: chat.sent)
    assert _shown(chat.settled()) == ("measured", 1_100)
    # It continued the counted line: only its own request and its end were counted.
    assert [_shown(count) for count in chat.sent[before:]] == [("measured", 1_100)] * 2


def test_a_switched_branch_is_counted_and_never_opened_with_the_count_of_the_other(chat, monkeypatch):
    from openprogram.interfaces.server.routes.chat_branches import _fork_user_turn_and_run
    from openprogram.interfaces.server.websocket_actions.session.load import _context_stats_for_load

    chat.reply("a long answer " * 50, 1_500)
    asked = _type(chat, "a long question " * 200)
    left = chat.h.sessions.get_session(chat.sid)["head_id"]
    chat.reply("short", 700)
    _fork_user_turn_and_run(chat.sid, asked, "short?")
    chat.settled()

    monkeypatch.setattr(context_count, "SETTLE_SECONDS", 0.5)
    before = len(chat.sent)
    assert chat.h.server.switch_branch(chat.sid, left)["ok"]
    # Opened before the new count is made: no number, and the count on its way is not made twice.
    assert _context_stats_for_load(chat.conv, left) == ({}, False)
    count = chat.settled()
    assert [each["head_id"] for each in chat.sent[before:]] == [left]
    assert count["basis"] == "estimated" and count["total_used"] > 700
    stats, refresh = _context_stats_for_load(chat.conv, left)
    assert (stats["total_used"], refresh) == (count["total_used"], False)

    # A record saved before the branch moved in another process is not shown for the new head.
    chat.conv.clear()
    chat.conv.update(id=chat.sid, _last_context_stats={
        key: value for key, value in count.items() if key != "_context_rev"} | {"head_id": asked, "total_used": 5})
    assert _context_stats_for_load(chat.conv, left)[0]["total_used"] == count["total_used"]
