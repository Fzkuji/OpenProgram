"""The graph is worked out only for a page that shows it: on a long
conversation it is most of what ``list_branches`` costs."""
from __future__ import annotations

import asyncio

import pytest

import openprogram.interfaces.server.server  # noqa: F401 -- loads the action modules in their own order
from openprogram.interfaces.server.websocket_actions import branch


class _Page:
    def __init__(self, **known):
        self.__dict__.update(known)

    async def send_text(self, text):
        pass


@pytest.mark.parametrize("known, asked, graph", [
    ({"_history_protocol": 3}, {}, False),
    ({"_history_protocol": 3, "_history_graph_session": "other"}, {}, False),
    ({"_history_protocol": 3, "_history_graph_session": "s1"}, {}, True),
    ({"_history_protocol": 3}, {"graph_visible": True}, True),
    ({"_history_protocol": 3, "_history_graph_session": "s1"}, {"include_graph": False}, False),
    ({}, {}, True),
])
def test_the_graph_is_for_the_page_that_shows_it(monkeypatch, known, asked, graph):
    built = []
    monkeypatch.setattr(branch, "build_branches_payload",
                        lambda session_id, *, include_graph: built.append(include_graph) or {"session_id": session_id})
    asyncio.run(branch.handle_list_branches(_Page(**known), {"action": "list_branches", "session_id": "s1", **asked}))
    assert built == [graph]
