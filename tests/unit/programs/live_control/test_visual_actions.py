"""Target location cannot change the requested action, retry it, or select another surface."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from openprogram.models.providers.catalog import models
from openprogram.models.providers.streaming import stream
from openprogram.programs.applications.live_control import pointing, vision
from openprogram.programs.applications.live_control.commands import Rejected
from openprogram.programs.applications.live_control.executor import LiveExecutor
from openprogram.programs.applications.live_control.frames import Frame, FrameRing
from openprogram.programs.applications.live_control.realtime import RealtimeLiveSession
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.ocr import TextBox


def test_only_the_unknown_drag_endpoint_goes_to_vision(monkeypatch):
    frame = Frame(b"synthetic", 800, 400, 0, 1)
    read = Mock(return_value=[TextBox("A", 50, 60, 100, 40)])
    infer = AsyncMock(return_value=[[480, 220]])
    monkeypatch.setattr(pointing, "_read", read)
    monkeypatch.setattr(vision, "_infer", infer)
    locator = vision.Locator(lambda: "graphics/model")
    request = {"line": "drag", "target": "A", "destination": "blue folder on right"}
    found = asyncio.run(locator.locate(request, frame, space="norm1000"))
    assert found.command.args == {"x1": 125, "y1": 200, "x2": 600, "y2": 550}
    infer.assert_awaited_once_with("graphics/model", frame, ["blue folder on right"], None)
    read.assert_called_once_with(frame)
    read.return_value *= 2
    duplicate = asyncio.run(locator.locate({**request, "target": "left icon", "destination": "A"}, frame))
    assert isinstance(duplicate, Rejected) and "Multiple" in duplicate.reason
    assert infer.await_count == 1


def test_no_extra_model_and_invalid_actions_never_send_an_image(monkeypatch):
    frame = Frame(b"test", 800, 400, 0, 1)
    infer = AsyncMock()
    monkeypatch.setattr(pointing, "_read", lambda _: [])
    monkeypatch.setattr(vision, "_infer", infer)
    locator = vision.Locator(lambda: "local")
    for req in ({"line": "click", "target": "graphic"}, {"line": "click", "target": "a", "destination": "b"},
                {"line": "type", "target": "anything"}, {"line": "drag", "target": "only one"}):
        assert isinstance(asyncio.run(locator.locate(req, frame)), Rejected)
    infer.assert_not_awaited()


@pytest.mark.parametrize("reply", [
    '{"points":[[50,40]],"points":[[580,100]]}',
    '{"points":[[true,1]]}', '{"points":[[3,4.5]]}', '{"points":[[800,200]]}', '{"points":[[2,-1]]}',
    '{"points":[[1,2],[3,4]]}', '{"points":[[3,4]],"action":"delete"}', '{"points":[]}', 'not json: private',
])
def test_bad_reply_is_not_dispatched_or_echoed(monkeypatch, reply):
    monkeypatch.setattr(pointing, "_read", lambda _: [])
    monkeypatch.setattr(models, "find_model_ref", lambda *_: SimpleNamespace(input=["image"]))
    answer = SimpleNamespace(stop_reason="stop", content=[SimpleNamespace(type="text", text=reply)])
    monkeypatch.setattr(stream, "complete_simple", AsyncMock(return_value=answer))
    ex = LiveExecutor(mode="background")
    ex.execute = AsyncMock()
    rt = RealtimeLiveSession(backend=object(), executor=ex, ring=FrameRing(), locator_model=lambda: "example/test")
    rt.ring.push(jpeg=b"private", width=800, height=400)
    out = asyncio.run(rt._handle_tool("quick_step", {"line": "click", "target": "icon"}))
    assert not out["ok"] and not out["dispatched"] and "No input" in out["error"] and "private" not in str(out)
    ex.execute.assert_not_awaited()


def test_repaint_while_waiting_for_vision_sends_no_input(monkeypatch):
    monkeypatch.setattr(pointing, "_read", lambda _: [])
    ring = FrameRing()
    start = ring.push(jpeg=b"old", width=800, height=400)

    async def inference(_model, _frame, _labels, _valid):
        ring.push(jpeg=b"new", width=800, height=400)
        return [[50, 50]]

    monkeypatch.setattr(vision, "_infer", inference)
    ex = LiveExecutor(mode="background")
    ex.execute = AsyncMock()
    rt = RealtimeLiveSession(backend=object(), executor=ex, ring=ring, locator_model=lambda: "example/test")
    rt._last_screen = start
    out = asyncio.run(rt._handle_tool("quick_step", {"line": "click", "target": "icon"}, source=start.source))
    assert not out["ok"] and "View changed" in out["error"]
    ex.execute.assert_not_awaited()


def test_an_unfinished_model_answer_cannot_dispatch_a_valid_looking_point(monkeypatch):
    monkeypatch.setattr(pointing, "_read", lambda _: [])
    monkeypatch.setattr(models, "find_model_ref", lambda *_: SimpleNamespace(input=["image"]))
    answer = SimpleNamespace(stop_reason="aborted", content=[SimpleNamespace(type="text", text='{"points":[[4,5]]}')])
    monkeypatch.setattr(stream, "complete_simple", AsyncMock(return_value=answer))
    found = asyncio.run(vision.Locator(lambda: "example/test").locate(
        {"line": "click", "target": "round icon"}, Frame(b"test", 80, 40, 0, 1)))
    assert isinstance(found, Rejected) and "No input" in found.reason


@pytest.mark.parametrize("mode", ["dry-run", "drive", "background"])
def test_mode_switch_during_location_cannot_retarget_pending_input(monkeypatch, mode):
    ex = LiveExecutor(mode="background", refused=frozenset())
    monkeypatch.setattr(ex, "_screen", Mock())
    ex.execute = AsyncMock(return_value=SimpleNamespace(ok=True, error="", observed={}, cursor=None, via="test"))
    rt = RealtimeLiveSession(backend=object(), executor=ex, ring=FrameRing(), locator_model=lambda: "example/test")
    rt.ring.push(jpeg=b"before", width=800, height=400)

    async def switch(*args, **kwargs):
        ex.set_mode("drive", drive_consent=True)
        if mode != "drive":
            ex.set_mode(mode)
        return [[30, 20]]

    monkeypatch.setattr(pointing, "_read", lambda _: [])
    monkeypatch.setattr(vision, "_infer", switch)
    out = asyncio.run(rt._handle_tool("quick_step", {"line": "click", "target": "red dot"}))
    ex.execute.assert_not_awaited()
    assert not out["ok"] and not out["dispatched"]


@pytest.mark.parametrize("request_args", [{"line": "click", "target": "leftmost icon"}, {"line": 'click "Open"'}])
def test_queued_target_belongs_to_original_picture(monkeypatch, request_args):
    ex = LiveExecutor(mode="background", refused=frozenset())
    ex.execute = AsyncMock(return_value=SimpleNamespace(ok=True, error="", observed={}, cursor=None, via="test"))
    rt = RealtimeLiveSession(backend=object(), executor=ex, ring=FrameRing(), locator_model=lambda: "example/test")
    before = rt.ring.push(jpeg=b"old", width=800, height=400)
    rt._last_screen = rt.ring.push(jpeg=b"new", width=800, height=400)
    monkeypatch.setattr(pointing, "_read", lambda _: [TextBox("Open", 10, 20, 80, 40)])
    infer = AsyncMock(return_value=[[50, 40]])
    monkeypatch.setattr(vision, "_infer", infer)
    out = asyncio.run(rt._handle_tool("quick_step", request_args, source=before.source))
    ex.execute.assert_not_awaited()
    assert not out["ok"] and not out["dispatched"]
    if infer.await_count:
        assert infer.await_args.args[1] is before


def test_vision_infer_disables_reasoning_and_caps_tokens(monkeypatch):
    from openprogram.models.providers.catalog import models
    from openprogram.models.providers.streaming import stream

    captured = {}

    async def fake_complete(_model, _context, options):
        captured["options"] = options
        return SimpleNamespace(
            stop_reason="stop",
            content=[SimpleNamespace(type="text", text='{"points":[[10,20]]}')],
        )

    monkeypatch.setattr(models, "find_model_ref", lambda _ref: SimpleNamespace(input=["text", "image"]))
    monkeypatch.setattr(stream, "complete_simple", fake_complete)
    frame = Frame(jpeg=b"img", width=100, height=100, ts=0, seq=1)
    assert asyncio.run(vision._infer("example/test", frame, ["button"])) == [[10, 20]]
    assert captured["options"].max_tokens == 128
    assert captured["options"].reasoning == "off"
    assert captured["options"].response_format is None


@pytest.mark.parametrize("provider, model_id, api, expected_reasoning, expected_max", [
    ("anthropic", "claude-haiku-5-5", "anthropic-messages", "off", 128),
    ("anthropic", "claude-sonnet-5-5", "anthropic-messages", "off", 128),
    ("anthropic", "claude-opus-5-5", "anthropic-messages", "low", 256),
    ("openai", "gpt-6.2-sol", "openai-responses", "low", 256),
    ("openai", "gpt-6.3-astra", "openai-responses", "low", 256),
    ("openai", "gpt-6-luna", "openai-responses", "off", 128),
])
def test_vision_infer_picks_supported_reasoning_and_structured_schema(
    monkeypatch, provider, model_id, api, expected_reasoning, expected_max
):
    captured = {}

    async def fake_complete(_model, _context, options):
        captured["options"] = options
        return SimpleNamespace(
            stop_reason="stop",
            content=[SimpleNamespace(type="text", text='{"points":[[10,20]]}')],
        )

    fake_model = SimpleNamespace(
        provider=provider,
        id=model_id,
        api=api,
        reasoning=True,
        structured_output=True,
        input=["text", "image"],
    )
    monkeypatch.setattr(models, "find_model_ref", lambda _ref: fake_model)
    monkeypatch.setattr(stream, "complete_simple", fake_complete)
    frame = Frame(jpeg=b"img", width=100, height=100, ts=0, seq=1)
    assert asyncio.run(vision._infer(f"{provider}/{model_id}", frame, ["button"])) == [[10, 20]]
    opts = captured["options"]
    assert opts.reasoning == expected_reasoning
    assert opts.max_tokens == expected_max
    assert opts.response_format is not None
    items = opts.response_format.schema["properties"]["points"]["items"]
    assert "minItems" not in items and "maxItems" not in items


def _make_jpeg(width: int, height: int, *, quality: int = 90, noisy: bool = False) -> bytes:
    import io
    from PIL import Image, ImageDraw

    if noisy:
        import os
        img = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3))
    else:
        img = Image.new("RGB", (width, height), (24, 28, 36))
        draw = ImageDraw.Draw(img)
        draw.rectangle((width // 4, height // 4, (width * 3) // 4, (height * 3) // 4), fill=(48, 130, 240))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def test_vision_infer_downscales_oversized_frame_and_maps_coordinates_back(monkeypatch):
    import base64
    import io
    import json
    from PIL import Image

    raw = _make_jpeg(2000, 1250, quality=92, noisy=True)
    frame = Frame(jpeg=raw, width=2000, height=1250, ts=0, seq=1)
    seen = {}

    async def fake_complete(_model, context, options):
        parts = context.messages[0].content
        seen["query"] = json.loads(parts[0].text)
        seen["jpeg"] = base64.b64decode(parts[1].data)
        seen["options"] = options
        return SimpleNamespace(
            stop_reason="stop",
            content=[SimpleNamespace(type="text", text=seen.get("reply", '{"points":[[784,490]]}'))],
        )

    monkeypatch.setattr(models, "find_model_ref", lambda _ref: SimpleNamespace(input=["text", "image"]))
    monkeypatch.setattr(stream, "complete_simple", fake_complete)

    expected_edge = vision.VISION_MAX_EDGE
    expected_h = int(round(1250 * expected_edge / 2000.0))
    mapped = asyncio.run(vision._infer("example/test", frame, ["button"]))
    assert seen["query"]["size"] == [expected_edge, expected_h]
    with Image.open(io.BytesIO(seen["jpeg"])) as sent_img:
        assert sent_img.size == (expected_edge, expected_h)
    assert len(seen["jpeg"]) < len(raw)
    assert mapped == [[int(round(784 * 2000 / expected_edge)), int(round(490 * 1250 / expected_h))]]

    # Edge point clamps inside original bounds.
    seen["reply"] = f'{{"points":[[{expected_edge - 1},{expected_h - 1}]]}}'
    edge = asyncio.run(vision._infer("example/test", frame, ["corner"]))
    assert 0 <= edge[0][0] < 2000 and 0 <= edge[0][1] < 1250

    # Point outside scaled dimensions (even though inside original dimensions) is rejected.
    seen["reply"] = f'{{"points":[[{expected_edge},10]]}}'
    with pytest.raises(ValueError, match="no unique location"):
        asyncio.run(vision._infer("example/test", frame, ["bad"]))


def test_vision_infer_reencodes_large_compact_jpeg_and_preserves_small_verbatim(monkeypatch):
    import base64
    import json

    noisy_compact = _make_jpeg(900, 600, quality=98, noisy=True)
    assert len(noisy_compact) > vision.VISION_REENCODE_BYTES
    seen = {}

    async def fake_complete(_model, context, _options):
        parts = context.messages[0].content
        seen["query"] = json.loads(parts[0].text)
        seen["jpeg"] = base64.b64decode(parts[1].data)
        return SimpleNamespace(
            stop_reason="stop",
            content=[SimpleNamespace(type="text", text='{"points":[[450,300]]}')],
        )

    monkeypatch.setattr(models, "find_model_ref", lambda _ref: SimpleNamespace(input=["text", "image"]))
    monkeypatch.setattr(stream, "complete_simple", fake_complete)

    big_frame = Frame(jpeg=noisy_compact, width=900, height=600, ts=0, seq=1)
    assert asyncio.run(vision._infer("example/test", big_frame, ["mid"])) == [[450, 300]]
    assert seen["query"]["size"] == [900, 600]
    assert len(seen["jpeg"]) < len(noisy_compact)

    # Standard 1568px frame within byte threshold passes through verbatim with zero drift.
    std_jpeg = _make_jpeg(1568, 879, quality=70, noisy=False)
    assert len(std_jpeg) < vision.VISION_REENCODE_BYTES
    std_frame = Frame(jpeg=std_jpeg, width=1568, height=879, ts=0, seq=2)
    assert asyncio.run(vision._infer("example/test", std_frame, ["mid"])) == [[450, 300]]
    assert seen["query"]["size"] == [1568, 879]
    assert seen["jpeg"] == std_jpeg
