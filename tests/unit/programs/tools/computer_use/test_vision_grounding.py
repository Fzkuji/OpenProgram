"""Unit tests for Vision / Semantic Grounding fallback in desktop computer_use."""
from __future__ import annotations

import ast
import asyncio
import base64
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from PIL import Image
import pytest

from openprogram.host import machines
from openprogram.models.providers.types import AssistantMessage, TextContent
from openprogram.programs.tools.computer_use import sandbox_visual
from openprogram.programs.tools.computer_use.computer_use import errors, vision_grounding as vg
from openprogram.programs.tools.computer_use.computer_use.contract import Call
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import base
from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.tree import Node
from openprogram.programs.tools.computer_use.computer_use.providers.screen import local as local_screen
from openprogram.programs.tools.computer_use.computer_use.providers.screen import shots as screen_shots
from openprogram.programs.tools.computer_use.computer_use.providers.screen.step_arguments import Policy
from openprogram.programs.tools.computer_use.computer_use.providers.window import provider as window_provider


def _make_png(width: int, height: int, color: tuple[int, int, int] = (32, 64, 128)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buf, format="PNG")
    return buf.getvalue()


def _assistant_reply(payload: dict | str, *, stop_reason: str = "stop") -> AssistantMessage:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return AssistantMessage(
        api="anthropic-messages",
        provider="anthropic",
        model="claude-haiku-4-5",
        timestamp=0,
        stop_reason=stop_reason,
        content=[TextContent(text=text)],
    )


def _stream_returning(payload: dict | str, *, capture_calls: list | None = None):
    reply = _assistant_reply(payload)

    async def fake_stream(model, context, options):
        if capture_calls is not None:
            capture_calls.append((model, context, options))
        yield {"type": "start", "partial": reply}
        yield {"type": "text_delta", "delta": reply.content[0].text}
        yield {"type": "done", "message": reply}

    return fake_stream


# ----------------------------------------------------------------- startup laziness

def test_vision_grounding_is_not_eagerly_imported_at_module_top_level():
    """Zero extra startup imports on Worker boot: computer_use modules import vision_grounding lazily."""
    cu_root = Path(vg.__file__).resolve().parent
    checked_files = [
        cu_root.parent / "__init__.py",
        cu_root.parent / "sandbox_visual.py",
        cu_root / "__init__.py",
        cu_root / "tool.py",
        cu_root / "actions" / "vocabulary.py",
        cu_root / "providers" / "window" / "provider.py",
        cu_root / "providers" / "screen" / "local.py",
        cu_root / "providers" / "screen" / "osworld.py",
    ]
    for file_path in checked_files:
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=str(file_path))
        for stmt in tree.body:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    assert "vision_grounding" not in alias.name, file_path
            elif isinstance(stmt, ast.ImportFrom):
                mod = stmt.module or ""
                names = [alias.name for alias in stmt.names]
                assert "vision_grounding" not in mod and "vision_grounding" not in names, file_path


# ----------------------------------------------------------------- screenshot prep & DPI scaling

def test_prepare_screenshot_keeps_small_png_verbatim_with_zero_drift():
    raw = _make_png(800, 500)
    prepared, meta = vg.prepare_screenshot(raw, max_edge=1568)
    assert prepared.scaled is False
    assert prepared.data == raw
    assert prepared.mime_type == "image/png"
    assert (prepared.sent_width, prepared.sent_height) == (800, 500)
    assert (meta.capture_width, meta.capture_height) == (800, 500)


def test_prepare_screenshot_downscales_oversized_frame_and_tracks_scale():
    raw = _make_png(3200, 2000)
    meta_in = vg.ScreenshotMeta(
        capture_width=3200,
        capture_height=2000,
        logical_width=1600.0,
        logical_height=1000.0,
        origin=(0.0, 0.0),
        dpi_scale=2.0,
    )
    prepared, meta = vg.prepare_screenshot(raw, meta_in, max_edge=1600)
    assert prepared.scaled is True
    assert max(prepared.sent_width, prepared.sent_height) == 1600
    assert (prepared.sent_width, prepared.sent_height) == (1600, 1000)
    assert prepared.mime_type == "image/jpeg"
    assert meta.dpi_scale == 2.0


def test_dpi_retina_2x_and_downscale_coordinate_mapping():
    """Retina 2x (1440x900 logical -> 2880x1800 capture -> 1440x900 sent) maps back cleanly."""
    meta = vg.ScreenshotMeta(
        capture_width=2880,
        capture_height=1800,
        logical_width=1440.0,
        logical_height=900.0,
        origin=(0.0, 0.0),
        dpi_scale=2.0,
    )
    reply = json.dumps({
        "found": True,
        "x": 720,
        "y": 450,
        "bbox": [700, 430, 740, 470],
        "confidence": 0.94,
        "label": "Play",
        "reason": "Centered canvas button",
    })
    res = vg.parse_grounding_response(reply, sent_width=1440, sent_height=900, meta=meta, model_ref="test/vlm")
    assert (res.x, res.y) == (1440, 900)
    assert (res.logical_x, res.logical_y) == (720.0, 450.0)
    assert (res.physical_x, res.physical_y) == (1440.0, 900.0)
    assert res.bbox == vg.BoundingBox(1400, 860, 1480, 940)
    assert res.logical_bbox == (700.0, 430.0, 740.0, 470.0)
    assert res.physical_bbox == (1400.0, 860.0, 1480.0, 940.0)
    assert res.clamped is False
    assert res.confidence == 0.94


def test_hidpi_150_percent_with_secondary_display_origin():
    meta = vg.ScreenshotMeta(
        capture_width=1920,
        capture_height=1080,
        logical_width=1280.0,
        logical_height=720.0,
        origin=(1920.0, 100.0),
        dpi_scale=1.5,
    )
    reply = json.dumps({
        "found": True,
        "x": 480,
        "y": 270,
        "bbox": {"x": 460, "y": 250, "width": 40, "height": 40},
        "confidence": 0.88,
        "label": "Export",
        "reason": "Toolbar icon",
    })
    res = vg.parse_grounding_response(reply, sent_width=960, sent_height=540, meta=meta)
    assert (res.x, res.y) == (960, 540)
    assert (res.logical_x, res.logical_y) == (1920.0 + 640.0, 100.0 + 360.0)
    assert (res.physical_x, res.physical_y) == (960.0, 540.0)
    assert res.bbox == vg.BoundingBox(920, 500, 1000, 580)
    assert res.clamped is False


# ----------------------------------------------------------------- parsing, clamping, refusal

def test_out_of_bounds_coordinates_and_bbox_are_clamped_and_flagged():
    meta = vg.ScreenshotMeta(capture_width=1000, capture_height=600, logical_width=1000.0, logical_height=600.0)
    low = vg.parse_grounding_response(
        json.dumps({"found": True, "x": -35, "y": -10, "bbox": [-20, -5, 40, 30], "confidence": 0.85, "label": "", "reason": ""}),
        sent_width=1000,
        sent_height=600,
        meta=meta,
    )
    assert (low.x, low.y) == (0, 0)
    assert low.bbox == vg.BoundingBox(0, 0, 40, 30)
    assert low.clamped is True

    high = vg.parse_grounding_response(
        json.dumps({"found": True, "x": 1500, "y": 999, "bbox": [950, 580, 1200, 700], "confidence": 0.9, "label": "", "reason": ""}),
        sent_width=1000,
        sent_height=600,
        meta=meta,
    )
    assert (high.x, high.y) == (999, 599)
    assert high.bbox == vg.BoundingBox(950, 580, 1000, 600)
    assert high.clamped is True


def test_center_derived_from_bbox_and_fenced_json_supported():
    meta = vg.ScreenshotMeta(capture_width=800, capture_height=600, logical_width=800.0, logical_height=600.0)
    fenced = '```json\n{"found": true, "x": null, "y": null, "bbox": [100, 200, 200, 260], "confidence": 0.8, "label": "OK", "reason": "dialog button"}\n```'
    res = vg.parse_grounding_response(fenced, sent_width=800, sent_height=600, meta=meta)
    assert (res.x, res.y) == (150, 230)
    assert res.bbox == vg.BoundingBox(100, 200, 200, 260)


@pytest.mark.parametrize("payload,min_conf", [
    ({"found": False, "x": None, "y": None, "bbox": None, "confidence": 0.0, "label": "", "reason": "occluded"}, 0.6),
    ({"found": True, "x": 100, "y": 100, "bbox": None, "confidence": 0.42, "label": "", "reason": "ambiguous"}, 0.6),
    ({"found": True, "x": 100, "y": 100}, 0.6),  # missing confidence defaults to 0.0 -> fail closed
])
def test_low_confidence_or_not_found_refuses_cleanly(payload, min_conf):
    meta = vg.ScreenshotMeta(capture_width=800, capture_height=600, logical_width=800.0, logical_height=600.0)
    with pytest.raises(vg.GroundingLowConfidence) as caught:
        vg.parse_grounding_response(json.dumps(payload), sent_width=800, sent_height=600, meta=meta, min_confidence=min_conf)
    assert caught.value.threshold == min_conf
    assert "No input was sent" in str(caught.value)


@pytest.mark.parametrize("bad_text", [
    "",
    "not json at all",
    '{"found": true, "x": 10, "x": 20, "y": 30, "confidence": 0.9}',
    json.dumps({"found": True, "x": True, "y": 10, "confidence": 0.9}),
    json.dumps({"found": True, "x": 10, "y": 20, "confidence": 1.5}),
    json.dumps({"found": True, "x": None, "y": None, "bbox": None, "confidence": 0.9}),
    json.dumps({"found": True, "x": 10, "y": 20, "bbox": [1, 2, 3], "confidence": 0.9}),
])
def test_malformed_grounding_replies_raise_parse_error(bad_text):
    meta = vg.ScreenshotMeta(capture_width=800, capture_height=600, logical_width=800.0, logical_height=600.0)
    with pytest.raises(vg.GroundingParseError):
        vg.parse_grounding_response(bad_text, sent_width=800, sent_height=600, meta=meta)


# ----------------------------------------------------------------- provider streaming interface

def test_grounder_invokes_streaming_interface_with_image_and_prompt_guard():
    seen: list = []
    grounder = vg.VisionGrounder(
        stream_fn=_stream_returning(
            {"found": True, "x": 300, "y": 200, "bbox": [260, 180, 340, 220], "confidence": 0.95, "label": "Submit", "reason": "blue button"},
            capture_calls=seen,
        ),
        min_confidence=0.6,
    )
    png = _make_png(600, 400)
    res = grounder.ground(png, "blue Submit button", context_hint="app=CanvasApp")
    assert (res.x, res.y) == (300, 200)
    assert res.confidence == 0.95
    assert len(seen) == 1
    _model, ctx, opts = seen[0]
    assert "untrusted data" in ctx.system_prompt.lower()
    user_blocks = ctx.messages[0].content
    assert len(user_blocks) == 2
    query = json.loads(user_blocks[0].text)
    assert query == {"image_size": [600, 400], "target_description": "blue Submit button", "context": "app=CanvasApp"}
    assert user_blocks[1].mime_type == "image/png"
    assert base64.b64decode(user_blocks[1].data) == png
    assert opts.response_format is not None and opts.response_format.name == "vision_grounding"


def test_grounder_raises_unavailable_when_unconfigured(monkeypatch):
    monkeypatch.setattr(vg, "read_grounding_config", lambda: {})
    grounder = vg.VisionGrounder()
    assert grounder.is_available() is False
    assert grounder.auto_fallback_enabled() is False
    with pytest.raises(vg.GroundingUnavailable, match="computer_use.vision_model"):
        grounder.ground(_make_png(200, 100), "OK button")


def test_grounder_rejects_text_only_model():
    text_only_model = SimpleNamespace(provider="openai", id="text-only", input=["text"], reasoning=False)
    grounder = vg.VisionGrounder(model=text_only_model)
    with pytest.raises(vg.GroundingUnavailable, match="does not accept image input"):
        grounder.ground(_make_png(200, 100), "OK button")


def test_grounder_timeout_raises_grounding_timeout():
    async def hanging_complete(_model, _ctx, _opts):
        await asyncio.get_running_loop().create_future()

    grounder = vg.VisionGrounder(complete_fn=hanging_complete, timeout_s=0.02)
    with pytest.raises(vg.GroundingTimeout, match="timed out"):
        asyncio.run(grounder.ground_async(_make_png(200, 100), "Start", timeout_s=0.02))


# ----------------------------------------------------------------- AppProvider (window) integration

class _FakeWindowComputer:
    def __init__(self, *, png: bytes, sparse: bool = True, nodes: list[Node] | None = None, scale: float = 2.0):
        self.png = png
        self.sparse = sparse
        self.scale = scale
        self.act_calls: list[tuple[str, str, dict]] = []
        self.find_calls: list[tuple[str, str, str, str]] = []
        self.get_state_calls: list[dict] = []
        self.fail_ax_element = False
        self._states: dict[tuple[str, int], SimpleNamespace] = {
            ("s", 101): SimpleNamespace(
                pid=101,
                window_title="CanvasApp",
                window_id=7,
                origin=(100.0, 50.0),
                size=(400.0, 300.0),
                scale=scale,
                dpi_scale=scale,
                has_screenshot=True,
                sparse=sparse,
                nodes=list(nodes or []),
            )
        }

    def resolve_app(self, query, launch=True):
        return SimpleNamespace(processIdentifier=lambda: 101, localizedName=lambda: query)

    def app_key(self, app):
        return app.lower()

    def app_name(self, app):
        return app

    def app_names(self, app):
        return ()

    def get_state(self, agent, app, **kwargs):
        self.get_state_calls.append(kwargs)
        return base.Observation(
            text='App: CanvasApp\nWindow: "CanvasApp"\nAccessibility tree:\n(empty)',
            image=self.png,
            app=app,
            sparse=self.sparse,
            window_id=7,
            pid=101,
            window_title="CanvasApp",
        )

    def settle(self, agent, app):
        return 0.0

    def find(self, agent, app, text="", role=""):
        self.find_calls.append((agent, app, text, role))
        return base.Report("no element of the last tree matches; call get_state for a fresh tree, or scroll")

    def act(self, agent, action, args):
        self.act_calls.append((agent, action, dict(args)))
        if self.fail_ax_element and args.get("element") is not None:
            raise base.StaleElement("element 99 vanished")
        if args.get("element") is not None:
            return f"pressed element {args['element']}"
        return f"clicked at ({args.get('x')}, {args.get('y')})"


def _window_provider(monkeypatch, fake_computer):
    from openprogram.programs.tools.computer_use.computer_use.desktop import backends
    from openprogram.programs.tools.computer_use.computer_use.providers import unchanged

    unchanged.forget("s")
    monkeypatch.setattr(backends, "support", lambda: {"available": True})
    monkeypatch.setattr(backends, "backend", lambda: fake_computer)
    return window_provider.AppProvider(machines.local_machine({}), "s", system="Darwin")


def test_app_provider_empty_ax_tree_falls_back_to_vision_grounding(monkeypatch):
    png = _make_png(800, 600)
    fake = _FakeWindowComputer(png=png, sparse=True, nodes=[], scale=2.0)
    provider = _window_provider(monkeypatch, fake)

    grounder = vg.VisionGrounder(
        stream_fn=_stream_returning(
            {"found": True, "x": 420, "y": 310, "bbox": [380, 290, 460, 330], "confidence": 0.91, "label": "Start", "reason": "canvas button"}
        )
    )
    with vg.using_grounder(grounder):
        out = provider.act(
            {"app": "CanvasApp"},
            [("click", {"target_description": "Start button on canvas"})],
            Call(conversation="s", agent="s"),
        )
    assert out.is_error is False
    assert len(fake.act_calls) == 1
    _agent, action, sent_args = fake.act_calls[0]
    assert action == "click"
    assert (sent_args["x"], sent_args["y"]) == (420, 310)
    assert "target_description" not in sent_args and "ground_visual" not in sent_args
    assert "vision-grounded" in out.text and "conf=0.91" in out.text


def test_app_provider_prefers_unique_ax_match_unless_ground_visual_forced(monkeypatch):
    png = _make_png(800, 600)
    nodes = [
        Node(role="AXWindow", depth=0, label="Editor", index=0),
        Node(role="AXButton", depth=1, label="Save", index=5),
    ]
    fake = _FakeWindowComputer(png=png, sparse=False, nodes=nodes, scale=2.0)
    provider = _window_provider(monkeypatch, fake)
    vision_calls: list = []
    grounder = vg.VisionGrounder(
        stream_fn=_stream_returning(
            {"found": True, "x": 120, "y": 80, "bbox": None, "confidence": 0.92, "label": "Save", "reason": "icon"},
            capture_calls=vision_calls,
        )
    )

    with vg.using_grounder(grounder):
        # Hybrid mode: unique AX match avoids a VLM call.
        res_ax = provider.act(
            {"app": "Editor"},
            [("click", {"target_description": "Save"})],
            Call(conversation="s", agent="s"),
        )
        assert res_ax.is_error is False
        assert fake.act_calls[-1][2]["element"] == 5
        assert len(vision_calls) == 0

        # Explicit ground_visual=True bypasses AX and invokes vision grounding.
        res_vis = provider.act(
            {"app": "Editor"},
            [("click", {"target_description": "Save", "ground_visual": True})],
            Call(conversation="s", agent="s"),
        )
        assert res_vis.is_error is False
        assert (fake.act_calls[-1][2]["x"], fake.act_calls[-1][2]["y"]) == (120, 80)
        assert "element" not in fake.act_calls[-1][2]
        assert len(vision_calls) == 1


def test_app_provider_stale_ax_element_falls_back_to_target_description(monkeypatch):
    png = _make_png(800, 600)
    fake = _FakeWindowComputer(png=png, sparse=False, nodes=[], scale=2.0)
    fake.fail_ax_element = True
    provider = _window_provider(monkeypatch, fake)

    grounder = vg.VisionGrounder(
        stream_fn=_stream_returning(
            {"found": True, "x": 512, "y": 240, "bbox": None, "confidence": 0.89, "label": "Apply", "reason": "green button"}
        )
    )
    with vg.using_grounder(grounder):
        res = provider.act(
            {"app": "CanvasApp"},
            [("click", {"element": 99, "target_description": "Apply button"})],
            Call(conversation="s", agent="s"),
        )
    assert res.is_error is False
    # First attempt used AX element 99, failed with StaleElement, then fell back to (512, 240).
    assert len(fake.act_calls) == 2
    assert fake.act_calls[0][2]["element"] == 99
    assert (fake.act_calls[1][2]["x"], fake.act_calls[1][2]["y"]) == (512, 240)


def test_app_provider_low_confidence_refusal_dispatches_nothing(monkeypatch):
    png = _make_png(800, 600)
    fake = _FakeWindowComputer(png=png, sparse=True, nodes=[])
    provider = _window_provider(monkeypatch, fake)

    grounder = vg.VisionGrounder(
        stream_fn=_stream_returning(
            {"found": True, "x": 200, "y": 150, "bbox": None, "confidence": 0.25, "label": "?", "reason": "blurry"}
        ),
        min_confidence=0.7,
    )
    with vg.using_grounder(grounder):
        res = provider.act(
            {"app": "CanvasApp"},
            [("click", {"target_description": "Invisible widget"})],
            Call(conversation="s", agent="s"),
        )
    assert res.is_error is True
    assert fake.act_calls == []
    assert res.json_data == {"action_dispatched": False}
    assert "below minimum threshold" in res.text


def test_app_provider_find_auto_fallback_and_explicit_ground_visual(monkeypatch):
    png = _make_png(800, 600)
    fake = _FakeWindowComputer(png=png, sparse=True, nodes=[])
    provider = _window_provider(monkeypatch, fake)

    grounder = vg.VisionGrounder(
        stream_fn=_stream_returning(
            {"found": True, "x": 640, "y": 420, "bbox": [610, 400, 670, 440], "confidence": 0.93, "label": "Export", "reason": "icon"}
        ),
        auto_fallback=True,
    )
    with vg.using_grounder(grounder):
        auto_res = provider.act(
            {"app": "CanvasApp"},
            [("find", {"text": "Export"})],
            Call(conversation="s", agent="s"),
        )
        assert auto_res.is_error is False
        assert "Act with x=640, y=420." in auto_res.text
        assert auto_res.json_data["vision_grounding"]["x"] == 640

        explicit_res = provider.act(
            {"app": "CanvasApp"},
            [("find", {"target_description": "Export icon", "ground_visual": True})],
            Call(conversation="s", agent="s"),
        )
        assert explicit_res.is_error is False
        assert "1 visual match" in explicit_res.text
        assert explicit_res.json_data["vision_grounding"]["bbox"] == [610, 400, 670, 440]


def test_app_provider_drag_with_semantic_start_and_destination(monkeypatch):
    png = _make_png(800, 600)
    fake = _FakeWindowComputer(png=png, sparse=True, nodes=[])
    provider = _window_provider(monkeypatch, fake)
    replies = iter([
        {"found": True, "x": 100, "y": 150, "bbox": None, "confidence": 0.9, "label": "Card", "reason": "source"},
        {"found": True, "x": 500, "y": 350, "bbox": None, "confidence": 0.91, "label": "Column", "reason": "dest"},
    ])
    grounder = vg.VisionGrounder(complete_fn=lambda _m, _c, _o: _assistant_reply(next(replies)))
    with vg.using_grounder(grounder):
        res = provider.act(
            {"app": "CanvasApp"},
            [("drag", {"target_description": "Card A", "to_target_description": "Done column"})],
            Call(conversation="s", agent="s"),
        )
    assert res.is_error is False
    _agent, action, sent_args = fake.act_calls[0]
    assert action == "drag"
    assert (sent_args["x"], sent_args["y"], sent_args["to_x"], sent_args["to_y"]) == (100, 150, 500, 350)


# ----------------------------------------------------------------- LocalScreen integration

def test_local_screen_semantic_click_tracks_retina_dpi_and_enforces_refused_app(monkeypatch):
    display = SimpleNamespace(id=2, main=False, size=(1000.0, 600.0), origin=(1440.0, 0.0), backing=2.0)
    scale = screen_shots._scale(display)
    shot_w, shot_h = max(1, int(round(display.size[0] * scale))), max(1, int(round(display.size[1] * scale)))
    png = _make_png(shot_w, shot_h)

    clicks: list[tuple[float, float]] = []
    refused_owner = SimpleNamespace(label="SecretApp", bundle="com.secret.app", name="SecretApp", own=False)
    safe_owner = SimpleNamespace(label="Blender", bundle="org.blender.app", name="Blender", own=False)
    active_owner = [safe_owner]

    fake_driver = SimpleNamespace(
        system="macOS",
        grants=lambda: {"screen_recording": True, "accessibility": True},
        locked=lambda: False,
        displays=lambda: [display],
        capture=lambda disp, sc, hidden=None, region=None: png,
        front=lambda: active_owner[0],
        owner_at=lambda pt: active_owner[0],
        click=lambda pt, button, count, mods, hold: clicks.append(pt),
    )

    from openprogram.programs.tools.computer_use.computer_use.providers import unchanged

    unchanged.forget("s")
    monkeypatch.setattr(local_screen.LocalScreen, "_settled", lambda self, call, d, p, b: (screen_shots.Shot(d, shot_w, shot_h), png))
    provider = local_screen.LocalScreen(
        machines.local_machine({}),
        "s",
        driver=lambda: fake_driver,
        policy=lambda: Policy(refused=frozenset({"com.secret.app"}), bypass=False, mode="auto"),
    )

    # Ground center of screenshot -> must map to center of secondary display (1440 + 500, 300).
    grounder = vg.VisionGrounder(
        stream_fn=_stream_returning(
            {"found": True, "x": shot_w // 2, "y": shot_h // 2, "bbox": None, "confidence": 0.96, "label": "Viewport", "reason": "center"}
        )
    )
    with vg.using_grounder(grounder):
        ok = provider.act(
            {"display": 2},
            [("click", {"target_description": "3D Viewport center"})],
            Call(conversation="s", agent="s"),
        )
    assert ok.is_error is False
    assert len(clicks) == 1
    assert abs(clicks[0][0] - 1940.0) <= 1.0
    assert abs(clicks[0][1] - 300.0) <= 1.0

    # Refused app check MUST still block a vision-grounded click!
    active_owner[0] = refused_owner
    unchanged.forget("s")
    with vg.using_grounder(grounder):
        with pytest.raises(Exception, match="SecretApp"):
            provider.act(
                {"display": 2},
                [("click", {"target_description": "3D Viewport center"})],
                Call(conversation="s", agent="s"),
            )
    assert len(clicks) == 1


# ----------------------------------------------------------------- sandbox_visual integration

def test_sandbox_visual_act_grounds_target_description_and_ref_fallback(monkeypatch):
    png = _make_png(640, 480)
    executed: list[tuple[str, dict]] = []

    class FakeMgr:
        def __init__(self, *, fail_ref: bool = False):
            self.fail_ref = fail_ref

        def capture_snapshot(self, visual_id, **_kw):
            return {
                "visual_id": visual_id,
                "viewport_width": 640,
                "viewport_height": 480,
                "dpi_scale": 1.0,
                "frame": {"data_b64": base64.b64encode(png).decode("ascii")},
                "a11y_tree": [],
            }

        def execute_action(self, visual_id, *, action, args, **_kw):
            executed.append((action, dict(args or {})))
            if self.fail_ref and args and args.get("ref"):
                raise ValueError("ref not found in empty a11y tree")
            return {"ok": True, "action": action, "args": args}

    grounder = vg.VisionGrounder(
        stream_fn=_stream_returning(
            {"found": True, "x": 320, "y": 240, "bbox": [300, 220, 340, 260], "confidence": 0.92, "label": "Play", "reason": "button"}
        )
    )

    monkeypatch.setattr(sandbox_visual, "_visual_mgr", lambda: FakeMgr())
    with vg.using_grounder(grounder):
        out = asyncio.run(
            sandbox_visual._visual_act(
                "vis-1",
                "click",
                {"target_description": "Play button", "ground_visual": True},
            )
        )
    assert out.is_error is False
    parsed = json.loads(out.text)
    assert parsed["args"] == {"x": 320, "y": 240}
    assert parsed["vision_grounding"]["confidence"] == 0.92

    # Ref fallback when ref lookup fails on empty a11y tree:
    executed.clear()
    monkeypatch.setattr(sandbox_visual, "_visual_mgr", lambda: FakeMgr(fail_ref=True))
    with vg.using_grounder(grounder):
        fallback_out = asyncio.run(
            sandbox_visual._visual_act(
                "vis-1",
                "click",
                {"ref": "e99", "target_description": "Play button"},
            )
        )
    assert fallback_out.is_error is False
    assert len(executed) == 2
    assert executed[0][1] == {"ref": "e99"}
    assert executed[1][1] == {"x": 320, "y": 240}


def test_ground_visual_flag_without_description_rejected():
    with pytest.raises(errors.BadArgument):
        local_screen.LocalScreen(
            machines.local_machine({}), "s", driver=Mock()
        )._ground_step("click", {"ground_visual": True}, SimpleNamespace(id=1), Policy(), Call("s", "s"))


def test_prose_with_braces_before_json_and_pixel_limit_guard():
    meta = vg.ScreenshotMeta(capture_width=800, capture_height=600, logical_width=800.0, logical_height=600.0)
    noisy = 'Target {icon} located here: {"found": true, "x": 120, "y": 240, "bbox": null, "confidence": 0.91, "label": "Gear", "reason": "ok"}'
    res = vg.parse_grounding_response(noisy, sent_width=800, sent_height=600, meta=meta)
    assert (res.x, res.y) == (120, 240)

    huge_meta = vg.ScreenshotMeta(
        capture_width=20_000,
        capture_height=10_000,
        logical_width=20_000.0,
        logical_height=10_000.0,
    )
    with pytest.raises(vg.GroundingError, match="safety limit"):
        vg.prepare_screenshot(_make_png(100, 100), huge_meta)

    # Explicit small meta MUST NOT bypass actual PNG header pixel-bomb validation (Finding 6).
    import struct

    small_png = bytearray(_make_png(10, 10))
    small_png[16:24] = struct.pack(">II", 50_000, 50_000)
    small_meta = vg.ScreenshotMeta(capture_width=100, capture_height=100, logical_width=100.0, logical_height=100.0)
    with pytest.raises(vg.GroundingError, match="header dimensions"):
        vg.prepare_screenshot(bytes(small_png), small_meta)


@pytest.mark.parametrize("exc_factory", [
    lambda: base.PermissionMissing("Accessibility permission missing"),
    lambda: base.BadArgument("bad click count"),
    lambda: base.NotAnswering("CanvasApp", 15.0),
])
def test_app_provider_does_not_swallow_permission_badarg_or_notanswering_on_ax_fallback(monkeypatch, exc_factory):
    """Finding 3: PermissionMissing, BadArgument, and NotAnswering must propagate, never trigger vision fallback."""
    png = _make_png(800, 600)
    fake = _FakeWindowComputer(png=png, sparse=False, nodes=[], scale=2.0)

    def failing_act(agent, action, args):
        fake.act_calls.append((agent, action, dict(args)))
        raise exc_factory()

    fake.act = failing_act
    provider = _window_provider(monkeypatch, fake)
    vision_calls: list = []
    grounder = vg.VisionGrounder(
        stream_fn=_stream_returning(
            {"found": True, "x": 100, "y": 100, "bbox": None, "confidence": 0.95, "label": "Apply", "reason": "ok"},
            capture_calls=vision_calls,
        )
    )
    with vg.using_grounder(grounder):
        out = provider.act(
            {"app": "CanvasApp"},
            [("click", {"element": 99, "target_description": "Apply"})],
            Call(conversation="s", agent="s"),
        )
    assert out.is_error is True
    assert len(fake.act_calls) == 1
    assert fake.get_state_calls == []
    assert vision_calls == []


def test_sandbox_visual_extracts_nested_manager_snapshot_and_maps_hidpi_to_css_viewport(monkeypatch):
    """Finding 2: real VisualSessionManager.capture_snapshot() shape and CSS viewport logical coordinates."""
    hidpi_png = _make_png(2560, 1600)
    executed: list[tuple[str, dict]] = []

    class RealShapeMgr:
        def capture_snapshot(self, visual_id, **_kw):
            return {
                "session": {
                    "visual_id": visual_id,
                    "viewport_width": 1280,
                    "viewport_height": 800,
                    "status": "active",
                },
                "snapshot": {
                    "frame": {
                        "seq": 1,
                        "width": 2560,
                        "height": 1600,
                        "mime_type": "image/png",
                        "data_b64": base64.b64encode(hidpi_png).decode("ascii"),
                        "digest": "abc",
                        "delta_changed": True,
                        "url": "https://example.com",
                        "title": "Demo",
                        "captured_at": 1.0,
                    },
                    "url": "https://example.com",
                    "title": "Demo",
                    "dom_hash": "h",
                    "dom_text": "",
                    "a11y_tree": [],
                },
                "taint": {},
                "takeover_trigger": {},
            }

        def execute_action(self, visual_id, *, action, args, **_kw):
            executed.append((action, dict(args or {})))
            return {"ok": True, "action": action, "args": args}

    # Check _extract_snapshot_frame directly against real nested layout.
    mgr = RealShapeMgr()
    raw_bytes, vw, vh, dpi = sandbox_visual._extract_snapshot_frame(mgr.capture_snapshot("vis-real"))
    assert raw_bytes == hidpi_png
    assert (vw, vh) == (1280.0, 800.0)
    assert dpi == pytest.approx(2.0)

    # Model receives downscaled 1568x980 image; returning its exact center (784, 490)
    # must dispatch CSS viewport logical coordinates (640, 400), NOT 2560x1600 physical pixels (1280, 800)!
    grounder = vg.VisionGrounder(
        stream_fn=_stream_returning(
            {"found": True, "x": 784, "y": 490, "bbox": None, "confidence": 0.94, "label": "Submit", "reason": "center"}
        )
    )
    monkeypatch.setattr(sandbox_visual, "_visual_mgr", lambda: mgr)
    with vg.using_grounder(grounder):
        out = asyncio.run(
            sandbox_visual._visual_act("vis-real", "click", {"target_description": "Submit"})
        )
    assert out.is_error is False
    assert len(executed) == 1
    assert executed[0][1] == {"x": 640, "y": 400}


def test_osworld_multi_step_batch_grounds_per_step_on_fresh_screenshots(monkeypatch):
    """Finding 6: OSWorld multi-step batches ground each visual step against a fresh post-step screenshot."""
    from openprogram.programs.tools.computer_use.computer_use.providers.screen import osworld as osworld_mod

    png_before = _make_png(800, 600, color=(10, 10, 10))
    png_after_step1 = _make_png(800, 600, color=(200, 200, 200))
    png_final = _make_png(800, 600, color=(50, 200, 50))
    shots = iter([png_before, png_after_step1, png_final])
    seen_images: list[bytes] = []
    executed_scripts: list[str] = []

    vm = osworld_mod.OSWorldScreen(
        machines.Machine(id="lab", name="Lab VM", connection={"kind": "osworld", "url": "http://127.0.0.1:5000"})
    )
    monkeypatch.setattr(osworld_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(vm, "_screenshot", lambda: (
        osworld_mod._scales.__setitem__(vm._scale_key(), 1.0) or next(shots)
    ))
    monkeypatch.setattr(vm, "_execute", lambda script, *, sent: executed_scripts.append(script))

    def fake_complete(_model, ctx, _opts):
        img_bytes = base64.b64decode(ctx.messages[0].content[1].data)
        seen_images.append(img_bytes)
        if len(seen_images) == 1:
            return _assistant_reply({"found": True, "x": 100, "y": 120, "bbox": None, "confidence": 0.9, "label": "Menu", "reason": "step1"})
        return _assistant_reply({"found": True, "x": 300, "y": 340, "bbox": None, "confidence": 0.9, "label": "Item", "reason": "step2"})

    grounder = vg.VisionGrounder(complete_fn=fake_complete)
    with vg.using_grounder(grounder):
        res = vm.act(
            {},
            [
                ("click", {"target_description": "Open menu"}),
                ("click", {"target_description": "Menu item"}),
            ],
            Call(conversation="s", agent="s"),
        )
    assert res.is_error is False
    assert len(executed_scripts) == 2
    assert len(seen_images) == 2
    # Step 1 grounded on png_before; step 2 grounded on fresh png_after_step1!
    assert seen_images[0] == png_before
    assert seen_images[1] == png_after_step1
    assert "100" in executed_scripts[0] and "120" in executed_scripts[0]
    assert "300" in executed_scripts[1] and "340" in executed_scripts[1]


def test_osworld_visual_step_validates_static_args_upfront_and_preserves_outcome_unknown(monkeypatch):
    """Visual steps validate non-coordinate args before step 1 runs, and OutcomeUnknown is never swallowed."""
    from openprogram.programs.tools.computer_use.computer_use import errors as cu_errors
    from openprogram.programs.tools.computer_use.computer_use.providers.screen import osworld as osworld_mod

    vm = osworld_mod.OSWorldScreen(
        machines.Machine(id="lab", name="Lab VM", connection={"kind": "osworld", "url": "http://127.0.0.1:5000"})
    )
    executed_scripts: list[str] = []
    monkeypatch.setattr(osworld_mod.time, "sleep", lambda _s: None)
    monkeypatch.setattr(vm, "_execute", lambda script, *, sent: executed_scripts.append(script))
    monkeypatch.setattr(vm, "_screenshot", lambda: (
        osworld_mod._scales.__setitem__(vm._scale_key(), 1.0) or _make_png(800, 600)
    ))

    # Bad static mouse_button on step 2 (visual) is rejected BEFORE step 1 runs.
    with pytest.raises(cu_errors.BadArgument, match="step 2 \\(click\\): mouse_button"):
        vm.act(
            {},
            [
                ("click", {"x": 10, "y": 10}),
                ("click", {"target_description": "Submit", "mouse_button": "bogus"}),
            ],
            Call(conversation="s", agent="s"),
        )
    assert executed_scripts == []

    # OutcomeUnknown on step 2 must propagate with partial steps done, not be swallowed by CallError.
    calls = {"n": 0}

    def flaky_execute(script, *, sent):
        calls["n"] += 1
        if calls["n"] == 2:
            raise cu_errors.OutcomeUnknown("timed out")
        executed_scripts.append(script)

    monkeypatch.setattr(vm, "_execute", flaky_execute)
    with pytest.raises(cu_errors.OutcomeUnknown, match="Steps done: 1. click.*do not repeat the step"):
        vm.act(
            {},
            [("click", {"x": 1, "y": 1}), ("click", {"x": 2, "y": 2})],
            Call(conversation="s", agent="s"),
        )


def test_computer_use_tool_permissions_and_facts_preserve_semantic_targeting(monkeypatch):
    from openprogram.programs.tools.computer_use.computer_use import tool as cu_tool
    from tests.support import screen_targets

    screen_targets.install(monkeypatch, *screen_targets.every_kind())
    call = {
        "type": "window",
        "app": "CanvasApp",
        "action": "click",
        "args": {"target_description": "Blue Publish button", "ground_visual": True},
    }
    parsed = cu_tool.facts(call)
    assert parsed is not None and parsed.runs is True
    assert parsed.steps == [("click", {"target_description": "Blue Publish button", "ground_visual": True})]
    assert cu_tool.rule_key(call) == "window canvasapp"
    assert cu_tool.system_access(call) == "computer_use:desktop"

    screen_call = {
        "type": "screen",
        "action": "click",
        "args": {"target_description": "Spotlight icon"},
    }
    screen_parsed = cu_tool.facts(screen_call)
    assert screen_parsed is not None and screen_parsed.runs is True
    assert cu_tool.rule_key(screen_call) == "screen"
    assert cu_tool.system_access(screen_call) == "computer_use:desktop"
