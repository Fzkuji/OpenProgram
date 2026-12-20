"""Unit tests for Live Control streaming command DSL and coordinate mapping."""
from __future__ import annotations

from openprogram.programs.applications.live_control.commands import (
    MUTATING,
    Command,
    LineParser,
    Rejected,
    parse_line,
    to_frame_pixels,
)


def test_parse_all_verbs_and_options():
    assert parse_line("") is None
    assert parse_line("# comment") is None
    assert parse_line("```") is None

    c = parse_line("click 120 340 right x2")
    assert isinstance(c, Command)
    assert c.verb == "click"
    assert c.args == {"x": 120, "y": 340, "button": "right", "count": 2}
    assert c.verb in MUTATING

    t = parse_line(r'type "hello\nworld"')
    assert isinstance(t, Command)
    assert t.args["text"] == "hello\nworld"

    p = parse_line("press command+shift+t")
    assert isinstance(p, Command)
    assert p.args["keys"] == ["cmd", "shift", "t"]

    ann_pin = parse_line('annotate 400 200 "Click Search"')
    assert isinstance(ann_pin, Command)
    assert ann_pin.args == {"x": 400, "y": 200, "w": 0, "h": 0, "label": "Click Search"}

    ann_box = parse_line('annotate 10 20 300 40 "Search bar"')
    assert isinstance(ann_box, Command)
    assert ann_box.args == {"x": 10, "y": 20, "w": 300, "h": 40, "label": "Search bar"}

    w = parse_line("wait 50000")
    assert isinstance(w, Command)
    assert w.args["ms"] == 10_000

    assert isinstance(parse_line("hold cmd"), Command)
    assert isinstance(parse_line("release all"), Command)
    assert isinstance(parse_line('done "finished"'), Command)


def test_parse_rejects_invalid_syntax():
    assert isinstance(parse_line("click 10"), Rejected)
    assert isinstance(parse_line("unknown_verb 1 2"), Rejected)
    assert isinstance(parse_line('type "unterminated'), Rejected)
    assert isinstance(parse_line("hold a"), Rejected)


def test_line_parser_streams_incrementally():
    parser = LineParser()
    assert parser.feed("click 10 ") == []
    first = parser.feed("20\ntype \"hi")
    assert len(first) == 1 and isinstance(first[0], Command)
    assert first[0].verb == "click"
    second = parser.feed("\"\ndone \"ok\"")
    assert len(second) == 1 and second[0].verb == "type"
    flushed = parser.flush()
    assert len(flushed) == 1 and flushed[0].verb == "done"


def test_coordinate_space_mapping():
    assert to_frame_pixels(500, 250, 1280, 800, "pixels") == (500.0, 250.0)
    assert to_frame_pixels(500, 250, 1280, 800, "norm1000") == (640.0, 200.0)
