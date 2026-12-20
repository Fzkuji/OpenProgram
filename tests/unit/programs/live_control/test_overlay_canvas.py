"""Tests for Skydive on-screen overlay canvas commands, persistence, in-place updates, and live model switch."""
from __future__ import annotations

import asyncio
import time

from openprogram.programs.applications.live_control.commands import (
    MUTATING,
    Command,
    Rejected,
    parse_line,
)
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.frames import Frame
from openprogram.programs.applications.live_control.realtime import TOOLS as REALTIME_TOOLS
from openprogram.programs.applications.live_control.session import (
    ANNOTATION_TTL_S,
    LiveControlSession,
    clear_active,
)


def _sample_frame(width: int = 1280, height: int = 800, scale: float = 2.0) -> Frame:
    return Frame(
        seq=1,
        ts=time.monotonic(),
        jpeg=b"\xff\xd8\xff",
        width=width,
        height=height,
        scale=scale,
        origin=(0.0, 0.0),
    )


def test_parse_overlay_commands_and_non_mutating():
    assert "overlay" not in MUTATING

    cmd = parse_line('overlay text hero center "福" size=160 color=#ef4444 bg=glass weight=700')
    assert isinstance(cmd, Command)
    assert cmd.verb == "overlay"
    assert cmd.args["op"] == "upsert"
    assert cmd.args["kind"] == "text"
    assert cmd.args["id"] == "hero"
    assert cmd.args["center"] is True
    assert cmd.args["text"] == "福"
    assert cmd.args["fontSize"] == 160
    assert cmd.args["color"] == "#ef4444"
    assert cmd.args["bg"] == "glass"
    assert cmd.args["weight"] == 700

    upd = parse_line('overlay update hero scale=1.8 color=#f59e0b "大福"')
    assert isinstance(upd, Command)
    assert upd.verb == "overlay"
    assert upd.args["op"] == "update"
    assert upd.args["id"] == "hero"
    assert upd.args["scale"] == 1.8
    assert upd.args["color"] == "#f59e0b"
    assert upd.args["text"] == "大福"

    card = parse_line('overlay card note center 360 180 "Line 1" title="Summary" bg=glass opacity=0.95')
    assert isinstance(card, Command)
    assert card.args["kind"] == "card"
    assert card.args["w"] == 360
    assert card.args["h"] == 180
    assert card.args["title"] == "Summary"
    assert card.args["text"] == "Line 1"
    assert card.args["opacity"] == 0.95

    circ = parse_line('overlay circle c1 400 300 80 "Focus" color=#22c55e')
    assert isinstance(circ, Command)
    assert circ.args["kind"] == "circle"
    assert circ.args["r"] == 80
    assert circ.args["label"] == "Focus"

    arr = parse_line('overlay arrow a1 100 100 500 300 "Click here" color=#3b82f6')
    assert isinstance(arr, Command)
    assert arr.args["kind"] == "arrow"
    assert arr.args["x"] == 100 and arr.args["y2"] == 300

    rem = parse_line("overlay remove hero")
    assert isinstance(rem, Command) and rem.args == {"op": "remove", "id": "hero"}

    clr = parse_line("overlay clear")
    assert isinstance(clr, Command) and clr.args == {"op": "clear"}

    # Unsafe CSS values are rejected by the parser.
    bad_color = parse_line('overlay text t1 center "hi" color=url(javascript:alert(1))')
    assert isinstance(bad_color, Rejected)
    assert "color" in bad_color.reason


def test_executor_overlay_scales_coordinates_and_emits_persistent_payloads():
    emitted: list[dict] = []
    ex = LiveExecutor(mode="dry-run", on_annotation=emitted.append)
    frame = _sample_frame(width=1280, height=800, scale=2.0)

    async def scenario():
        lines = [
            'overlay text hero center "福" size=140 color=#ef4444',
            'overlay update hero scale=1.5 color=#f59e0b',
            'overlay arrow ptr 200 100 600 400 "Here"',
            'overlay remove ptr',
            'overlay clear',
        ]
        for line in lines:
            cmd = parse_line(line)
            assert isinstance(cmd, Command), f"failed to parse {line!r}: {cmd}"
            res = await ex.execute(cmd, frame)
            assert res.ok, res.error

    asyncio.run(scenario())

    assert len(emitted) == 5
    text_ann, upd_ann, arrow_ann, rem_ann, clr_ann = emitted

    # Frame is 1280x800 at Retina scale 2.0 => logical screen is 640x400 => center is (320, 200).
    assert text_ann["op"] == "upsert"
    assert text_ann["persistent"] is True
    assert text_ann["id"] == "hero"
    assert text_ann["kind"] == "text"
    assert text_ann["x"] == 320.0 and text_ann["y"] == 200.0
    assert text_ann["fontSize"] == 140
    assert text_ann["color"] == "#ef4444"

    assert upd_ann["op"] == "update"
    assert upd_ann["id"] == "hero"
    assert upd_ann["scale"] == 1.5
    assert upd_ann["color"] == "#f59e0b"

    assert arrow_ann["op"] == "upsert"
    assert arrow_ann["kind"] == "arrow"
    assert arrow_ann["x"] == 100.0 and arrow_ann["y"] == 50.0
    assert arrow_ann["x2"] == 300.0 and arrow_ann["y2"] == 200.0

    assert rem_ann["op"] == "remove" and rem_ann["id"] == "ptr"
    assert clr_ann["op"] == "clear"


def test_session_overlay_persistence_in_place_update_context_and_model_switch():
    async def scenario():
        session = LiveControlSession(
            planner_model="openai-codex/gpt-6.1-terra",
            mode="watch",
            start_capture=False,
        )
        events: list[tuple[str, dict]] = []
        sub = session.subscribe()
        _loop, q = sub

        # 1. Persistent overlay survives past ANNOTATION_TTL_S while ephemeral annotate expires.
        session.apply_overlay({
            "op": "upsert",
            "persistent": True,
            "id": "hero",
            "kind": "text",
            "x": 720,
            "y": 450,
            "text": "福",
            "fontSize": 120,
            "color": "#ef4444",
        })
        session.apply_overlay({
            "id": "temp-box",
            "kind": "box",
            "x": 100,
            "y": 100,
            "width": 80,
            "height": 30,
            "label": "Temp",
        })
        assert len(session.snapshot()["annotations"]) == 2

        # Simulate time advancing beyond ephemeral TTL.
        with session._lock:
            for item in session._annotations:
                if item.get("id") == "temp-box":
                    item["at"] = time.time() - ANNOTATION_TTL_S - 5.0
        session._prune_annotations()
        assert [a["id"] for a in session.snapshot()["annotations"]] == ["hero"]

        # 2. In-place update preserves exact id, scales fontSize, and updates color.
        session.apply_overlay({
            "op": "update",
            "id": "hero",
            "scale": 1.5,
            "color": "#f59e0b",
        })
        anns = session.snapshot()["annotations"]
        assert len(anns) == 1
        hero = anns[0]
        assert hero["id"] == "hero"
        assert hero["fontSize"] == 180
        assert hero["color"] == "#f59e0b"
        assert hero["text"] == "福"

        # 3. Planner context includes active overlay items for multi-turn follow-ups.
        ctx = session._format_overlay_context(_sample_frame())
        assert ctx is not None
        assert 'id="hero"' in ctx
        assert "size=180" in ctx
        assert "福" in ctx

        # 4. Live planner model switch updates both session and planner cleanly.
        switched = session.set_planner_model("google-vertex/gemini-4-neon")
        assert switched == "google-vertex/gemini-4-neon"
        assert session.planner_model == "google-vertex/gemini-4-neon"
        assert session.planner.model_ref == "google-vertex/gemini-4-neon"
        await asyncio.sleep(0)
        while not q.empty():
            ev = q.get_nowait()
            events.append((ev.get("type", ""), ev.get("data") or {}))
        assert any(k == "model.changed" and d.get("planner_model") == "google-vertex/gemini-4-neon" for k, d in events)
        session.unsubscribe(sub)

        # 5. Clear removes all overlay items.
        session.apply_overlay({"op": "clear"})
        assert session.snapshot()["annotations"] == []
        assert session._format_overlay_context(_sample_frame()) is None
        clear_active(session.id)

    asyncio.run(scenario())


def test_realtime_tools_expose_overlay_canvas():
    names = {t.get("name") for t in REALTIME_TOOLS}
    assert "overlay" in names
    overlay_tool = next(t for t in REALTIME_TOOLS if t.get("name") == "overlay")
    props = overlay_tool["parameters"]["properties"]
    assert {"op", "kind", "id", "text", "fontSize", "scale", "color", "bg"}.issubset(props.keys())
