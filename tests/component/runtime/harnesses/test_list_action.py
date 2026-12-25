"""``list_harnesses`` answers as a correlated reply the web can match.

The web's ``wsRequest`` with a request id takes a frame only when its data
echoes both the ``request_id`` and the ``action``; a reply missing either
waits out the timeout before the page falls back to HTTP.
"""
from __future__ import annotations

import asyncio
import json

from openprogram.interfaces.server.websocket_actions import harnesses as action


class _Socket:
    def __init__(self):
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


def test_the_reply_echoes_the_request_id_and_the_action(monkeypatch):
    import openprogram.runtime.harnesses.models as models

    monkeypatch.setattr(models, "list_harnesses", lambda **asked: [{"id": "codex"}])
    socket = _Socket()
    asyncio.run(action.handle_list_harnesses(socket, {"request_id": "r1", "session_id": "s1"}))
    [frame] = socket.sent
    assert frame["type"] == "harnesses_list"
    assert frame["data"]["request_id"] == "r1"
    assert frame["data"]["action"] == "list_harnesses"
    assert frame["data"]["harnesses"] == [{"id": "codex"}]


def test_a_conversation_that_runs_in_an_agent_asks_for_that_one_alone(monkeypatch):
    import openprogram.runtime.harnesses.models as models

    asked = []
    monkeypatch.setattr(models, "list_harnesses", lambda **options: asked.append(options["only"]) or [])
    for cmd in ({"harness": "codex"}, {}):
        asyncio.run(action.handle_list_harnesses(_Socket(), cmd))
    assert asked == ["codex", ""]


def test_list_harnesses_probes_readers_concurrently(monkeypatch):
    import threading
    import time
    import openprogram.runtime.harnesses.models as models

    models.forget()
    barrier = threading.Barrier(3, timeout=2.0)

    def make_reader(hid: str):
        def _read():
            barrier.wait()
            time.sleep(0.05)
            return {"id": hid, "installed": False, "models": []}
        return _read

    monkeypatch.setattr(
        models,
        "_READERS",
        {"a": make_reader("a"), "b": make_reader("b"), "c": make_reader("c")},
    )
    rows = models.list_harnesses()
    assert [row["id"] for row in rows] == ["a", "b", "c"]
