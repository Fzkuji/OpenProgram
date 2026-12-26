"""A turn's projection parses and measures each stored value once."""
from __future__ import annotations

import json
from types import SimpleNamespace

from openprogram.interfaces.server.persistence import aggregate_tool_messages
from openprogram.interfaces.server.websocket_actions.session import tool_output
from openprogram.interfaces.server.websocket_actions.session.tool_output import (
    TOOL_OUTPUT_INLINE_MAX_BYTES,
    _serialized_string_prefix,
    _truncate_tool_outputs_for_wire,
)
from openprogram.state.store.session.reading import parts
from openprogram.state.store.session.reading.parts import extra_of, parsed_once


def _counted(monkeypatch, module, name: str) -> list:
    calls: list = []
    real = getattr(module.json, name)

    class Counting:
        def __getattr__(self, attribute):
            return getattr(json, attribute)

    counting = Counting()
    setattr(counting, name, lambda *args, **kwargs: (calls.append(args[0]), real(*args, **kwargs))[1])
    monkeypatch.setattr(module, "json", counting)
    return calls


def _turn(result: str) -> list[dict]:
    block = {"type": "tool", "tool": "read", "tool_call_id": "call-1", "input": "{}", "result": result}
    return [
        {"id": "reply", "role": "assistant", "content": "",
         "extra": json.dumps({"blocks": [{"type": "text", "text": "hi"}, block]})},
        {"id": "row-1", "role": "tool", "caller": "reply", "function": "read", "content": result,
         "extra": json.dumps({"tool_use": {"tool_call_id": "call-1", "arguments": {"path": "a"}}})},
    ]


def test_inside_one_reading_every_reader_of_an_extra_string_gets_the_one_parse(monkeypatch):
    parses = _counted(monkeypatch, parts, "loads")
    rows = _turn("short")
    with parsed_once():
        folded = aggregate_tool_messages([dict(row) for row in rows])
        _truncate_tool_outputs_for_wire(folded)
        assert extra_of(rows[0]) is extra_of(dict(rows[0]))
    assert len(parses) == 2  # the reply's extra and the tool row's, once each


def test_outside_a_reading_nothing_is_remembered(monkeypatch):
    parses = _counted(monkeypatch, parts, "loads")
    row = _turn("short")[0]
    assert extra_of(row) == extra_of(row)
    assert extra_of(row) is not extra_of(row)
    assert len(parses) == 4
    with parsed_once():
        inside = extra_of(row)
    assert extra_of(row) is not inside


def test_a_string_that_is_no_json_is_tried_once_inside_a_reading(monkeypatch):
    parses = _counted(monkeypatch, parts, "loads")
    row = {"extra": "{not json"}
    with parsed_once():
        assert extra_of(row) == {}
        assert extra_of(row) == {}
    assert len(parses) == 1


def test_a_result_that_cannot_reach_the_cap_is_never_serialized(monkeypatch):
    dumps = _counted(monkeypatch, tool_output, "dumps")
    with parsed_once():
        folded = aggregate_tool_messages([dict(row) for row in _turn("x" * 5000)])
    dumps.clear()
    assert _truncate_tool_outputs_for_wire(folded) == folded
    assert dumps == []


def test_a_long_result_on_the_wire_twice_is_measured_once_and_cut_the_same(monkeypatch):
    result = "é\n" * TOOL_OUTPUT_INLINE_MAX_BYTES
    with parsed_once():
        folded = aggregate_tool_messages([dict(row) for row in _turn(result)])
        dumps = _counted(monkeypatch, tool_output, "dumps")
        reply = _truncate_tool_outputs_for_wire(folded)[0]
    whole = [value for value in dumps if value == result]
    assert len(whole) == 1
    # Nothing of a row's ``extra`` is sent, so its copy of the result is not cut.
    assert not any(isinstance(value, dict) and "blocks" in value for value in dumps)
    cuts = [reply["tool_calls"][0], reply["blocks"][1]]
    for cut in cuts:
        assert cut["truncated"] is True
        assert cut["total_bytes"] == len(json.dumps(result, ensure_ascii=False).encode())
        assert cut["result"] == cuts[0]["result"]
        assert len(json.dumps(cut["result"], ensure_ascii=False).encode()) <= TOOL_OUTPUT_INLINE_MAX_BYTES
    assert [cut["node_id"] for cut in cuts] == ["row-1", "call-1"]
    assert result.startswith(cuts[0]["result"]) and len(cuts[0]["result"]) > 8000


def test_the_prefix_is_the_longest_that_fits_whatever_the_characters():
    for text in ("a" * 100_000, "\x01" * 100_000, "汉" * 100_000, "a\n" * 60_000, "short"):
        prefix = _serialized_string_prefix(text, 1024)
        assert text.startswith(prefix)
        assert len(json.dumps(prefix, ensure_ascii=False).encode()) <= 1024
        longer = text[:len(prefix) + 1]
        assert longer == prefix or len(json.dumps(longer, ensure_ascii=False).encode()) > 1024


def test_the_view_of_a_conversation_parses_no_stored_extra(monkeypatch):
    from openprogram.interfaces.server.transcript import turn_index
    from openprogram.state.store.session._message_adapter import TranscriptOutline

    rows = [{"id": "prompt", "role": "user", "content": "go"},
            *[{**row, "predecessor": "prompt"} if row["id"] == "reply" else row for row in _turn("short")]]

    class Store:
        def transcript_since(self, _session_id, _stamp):
            return SimpleNamespace(head_id="reply", token="", stamp=0, last=0)

        def transcript_shape(self, _session_id):
            return TranscriptOutline([dict(row) for row in rows], {}, {row["id"]: at for at, row in enumerate(rows)})

        def get_node(self, _session_id, _node_id):
            return None

        def get_branch_ids(self, _session_id, _head):
            return [row["id"] for row in rows if row["role"] != "tool"]

    parses = _counted(monkeypatch, parts, "loads")
    view = turn_index.build_view(Store(), "session-1")
    assert [turn.row_ids for turn in view.turns] == [("prompt", "reply")]
    assert parses == []
