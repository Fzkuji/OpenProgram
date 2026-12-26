"""A turn writes its reply and little else.

One 19 s turn with four tool calls once wrote 445 KB for a 63 KB reply:
the resolved tool catalog in full (132 KB, every turn) and the whole context
breakdown (26 KB) again after each provider request. Over a long conversation
that was most of what was stored.
The turn here has the measured shape: 81 tools with real-sized descriptions
and schemas, six provider requests that each report their usage.
"""
from __future__ import annotations

import json

from openprogram.models.providers.types import Usage
from tests.component.providers.scripted_provider import ScriptedText, ScriptedToolCall
from tests.support.context_counts import follow_context
from tests.support.conversations import bytes_written
from tests.support.transcript.live_server import SESSION_ID, live_chat, wait_until

TOOLS = 81
REQUESTS = 6
#: Mean bytes of a tool's description and of its schema in the measured log.
DESCRIPTION_BYTES = 615
SCHEMA_BYTES = 545


def _catalog(chat) -> None:
    """Tools that weigh what the measured catalog weighed."""
    for index in range(TOOLS - 2):
        tool = chat.tools.tool(f"tool_{index}")
        tool.description = f"Tool {index}. " + "Describes one thing the agent can do. " * (DESCRIPTION_BYTES // 38)
        tool.parameters = {"type": "object", "properties": {
            f"argument_{n}": {"type": "string", "description": "What this argument selects. " * 3}
            for n in range(SCHEMA_BYTES // 110)
        }}
        chat.tools.extra.append(tool)


def _report_usage(chat, monkeypatch) -> None:
    """Each scripted response reports the prompt it was sent, as a provider does."""
    scripted = chat.model.stream_simple

    async def with_usage(model, context, options=None):
        async for event in scripted(model, context, options):
            message = getattr(event, "message", None)
            if message is not None and getattr(event, "type", "") == "done":
                message.usage = Usage(input=40_000 + 900 * chat.model.calls, output=120,
                                      request_input_estimate=38_000 + 900 * chat.model.calls)
            yield event

    monkeypatch.setattr(chat.model, "stream_simple", with_usage)


def _run_turn(chat, turn: int) -> None:
    for request in range(REQUESTS - 1):
        chat.model.add(ScriptedText(f"step {request}. "),
                       ScriptedToolCall("lookup", {"query": f"q{request}"}, f"call-{turn}-{request}"))
    chat.model.add(ScriptedText("the final answer"))
    chat.send(f"question {turn}")
    chat.wait_finished()
    from openprogram.interfaces.server.server_runtime import context_count

    # The transcript publisher can be idle before the count of the finished
    # reply is saved. Include that write in the turn under measurement.
    head = chat.sessions.get_session(SESSION_ID)["head_id"]
    wait_until(lambda: not context_count.pending(SESSION_ID)
               and (chat.server._sessions[SESSION_ID].get("_last_context_stats") or {}).get("head_id") == head,
               what="the finished reply's context count")


def test_a_turn_writes_little_beyond_its_reply(tmp_path, monkeypatch, record_property):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.server_runtime import context_stats

    # Undone before live_chat's own stubs are: undone later, it would put a stub back for good.
    with live_chat(tmp_path) as chat, follow_context(), monkeypatch.context() as inside:
        # The real refresh and breakdown, which live_chat stubs for its recordings.
        inside.setattr(server, "refresh_context_stats", context_stats.refresh_context_stats)
        _catalog(chat)
        _report_usage(chat, monkeypatch)
        _run_turn(chat, 0)
        written = bytes_written(inside)
        _run_turn(chat, 1)
        chat.wait_published()
        saved = chat.sessions.read_disk_meta(SESSION_ID)["_last_context_stats"]
        with server._sessions_lock:
            shown = dict(server._sessions[SESSION_ID].get("_last_context_stats") or {})
        reopened = chat.whole_read()[-1]["data"]

    reply = sum(size for name, size in written.items() if not name.startswith("item"))
    journal = written["item turn"]
    beyond = sum(written.values()) - reply - journal
    record_property("bytes_written", dict(written))
    print("\nbytes written:", dict(written.most_common()))
    print(f"reply {reply}, journal {journal}, everything else {beyond}")

    # What the ring showed live is what is stored for the next open.
    assert shown.get("basis") == "measured" and shown.get("total_used")
    assert "breakdown" not in shown and len(json.dumps(reopened["context_stats"])) <= 1_024
    assert {key: saved.get(key) for key in ("total_used", "basis", "estimated", "calibration")} == {
        key: shown.get(key) for key in ("total_used", "basis", "estimated", "calibration")}
    assert reopened["context_stats"]["total_used"] == shown["total_used"]

    # The catalog is named, not copied; a request adds a measurement, not a breakdown.
    assert journal < 12_000 + 220 * TOOLS
    assert written["item field _last_context_stats"] < 1_500 * REQUESTS
    assert beyond < 40_000
