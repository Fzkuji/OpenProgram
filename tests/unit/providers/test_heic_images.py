"""HEIC pictures on their way to a model (``shared/heic_images.py``, ``shared/image_scaling.py``)."""
from __future__ import annotations

import asyncio
import base64
import io
import sys

import pytest
from PIL import Image

from openprogram.models.providers.shared import heic_images, image_scaling as scaling

on_macos = pytest.mark.skipif(sys.platform != "darwin", reason="macOS has the decoder")


def heic(image: Image.Image, turned: int = 1) -> bytes:
    """``image`` as macOS writes it, stored as a camera held ``turned`` stores it."""
    import Quartz
    from Foundation import NSMutableData

    png = io.BytesIO()
    image.save(png, "PNG")
    source = Quartz.CGImageSourceCreateWithData(png.getvalue(), None)
    out = NSMutableData.data()
    file = Quartz.CGImageDestinationCreateWithData(out, "public.heic", 1, None)
    Quartz.CGImageDestinationAddImage(file, Quartz.CGImageSourceCreateImageAtIndex(source, 0, None),
                                      {Quartz.kCGImagePropertyOrientation: turned})
    assert Quartz.CGImageDestinationFinalize(file)
    return bytes(out)


def _opened(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def _near(pixel, color, by=12) -> bool:
    return all(abs(a - b) <= by for a, b in zip(pixel, color))


def _head(major: bytes, *others: bytes) -> bytes:
    body = b"ftyp" + major + bytes(4) + b"".join(others)
    return (len(body) + 4).to_bytes(4, "big") + body


@pytest.mark.parametrize("head, mime", [
    (_head(b"heic", b"mif1", b"heic"), "image/heic"), (_head(b"mif1", b"mif1", b"heic"), "image/heic"),
    (_head(b"heix"), "image/heic"), (_head(b"avif", b"mif1"), "image/avif"),
    (_head(b"mif1", b"miaf", b"avif"), "image/avif"), (_head(b"isom", b"mp42"), None),
    (_head(b"mif1")[:16] + b"heic", None),
])
def test_what_a_heif_file_holds_is_told_from_its_brands(head, mime):
    assert scaling.mime_of(head) == mime


@on_macos
def test_a_photograph_becomes_a_jpeg_of_the_size_a_model_sees():
    whole = Image.new("RGB", (4032, 3024), (200, 30, 40))
    whole.paste((20, 60, 220), (0, 0, 1000, 800))
    raw = heic(whole)
    image = scaling.fit(raw)
    assert (image.mime, image.original, image.scaled) == ("image/jpeg", (4032, 3024), True)
    assert image.size == scaling.fitting_size(4032, 3024) == _opened(image.data).size
    assert _near(_opened(image.data).getpixel((50, 50)), (20, 60, 220))
    assert _near(_opened(image.data).getpixel((1500, 1500)), (200, 30, 40))
    # Its bytes are one that is sent: the next door does nothing to them.
    assert scaling.fits(image.data) and not scaling.fit(image.data).changed
    assert scaling.fit(raw).data == image.data
    assert scaling.scope(raw) == f"4032x3024 px, shown at {image.size[0]}x{image.size[1]} px"


@on_macos
@pytest.mark.parametrize("turned, corner", [(1, (5, 5)), (3, (295, 195)), (6, (195, 5)), (8, (5, 295))])
def test_it_is_shown_as_the_camera_was_held(turned, corner):
    whole = Image.new("RGB", (300, 200), "white")
    whole.paste((0, 0, 255), (0, 0, 60, 60))
    image = scaling.fit(heic(whole, turned))
    assert image.size == image.original == ((200, 300) if turned in (6, 8) else (300, 200))
    shown = _opened(image.data)
    assert _near(shown.getpixel(corner), (0, 0, 255), 30)
    assert shown.getexif().get(0x0112, 1) == 1


@on_macos
def test_a_transparent_one_stays_transparent():
    whole = Image.new("RGBA", (400, 300), (200, 30, 40, 128))
    whole.paste((0, 0, 0, 0), (0, 0, 100, 100))
    image = scaling.fit(heic(whole))
    assert image.mime == "image/png"
    assert _opened(image.data).getpixel((10, 10))[3] == 0
    assert _near(_opened(image.data).getpixel((300, 200)), (200, 30, 40, 128))


@on_macos
def test_a_part_is_shown_in_full_size():
    whole = Image.new("RGB", (6000, 4000), "white")
    whole.paste((255, 0, 0), (5000, 3000, 5100, 3100))
    part = scaling.fit(heic(whole), region=(4900, 2900, 5200, 3200))
    assert part.size == (300, 300) and not part.scaled and part.original == (6000, 4000)
    assert _near(_opened(part.data).getpixel((150, 150)), (255, 0, 0), 25)
    assert _near(_opened(part.data).getpixel((50, 50)), (255, 255, 255))


@on_macos
def test_one_of_too_many_pixels_or_damaged_is_refused(monkeypatch):
    raw = heic(Image.new("RGB", (800, 600), "white"))
    with pytest.raises(scaling.Unreadable, match="damaged"):
        scaling.fit(raw[:300])
    assert scaling.scope(raw[:300]) == ""
    monkeypatch.setattr(scaling, "MAX_DECODED_PIXELS", 100_000)
    monkeypatch.setattr(heic_images, "decoded", lambda *_: pytest.fail("decoded"))
    with pytest.raises(scaling.Unreadable, match="800x600 px are too many"):
        scaling.fit(raw)


@on_macos
def test_a_file_that_was_cut_short_is_refused_and_not_shown_black():
    raw = heic(Image.effect_noise((1600, 1200), 90).convert("RGB"))
    pictures = raw.index(b"mdat") - 4
    for kept in (pictures, len(raw) // 2, len(raw) * 99 // 100, len(raw) - 1):
        with pytest.raises(scaling.Unreadable, match="damaged or incomplete"):
            scaling.fit(raw[:kept])
        with pytest.raises(scaling.Unreadable, match="damaged or incomplete"):
            scaling.fit(raw[:kept], region=(0, 0, 100, 100))
        assert scaling.scope(raw[:kept]) == ""
    # The pictures are whole though what a camera adds after them is not.
    for after in (b"", bytes(50), (10_000).to_bytes(4, "big") + b"mpvd" + bytes(100)):
        assert _opened(scaling.fit(raw + after).data).convert("L").getextrema() == (0, 255)


def test_a_system_without_the_decoder_says_so(monkeypatch):
    monkeypatch.setattr(heic_images, "readable", lambda: False)
    raw = _head(b"heic", b"mif1", b"heic") + bytes(200)
    with pytest.raises(scaling.Unreadable, match="only macOS"):
        scaling.fit(raw)
    assert scaling.scope(raw) == ""


@on_macos
def test_every_door_of_a_conversation_takes_one(tmp_path):
    from openprogram.interfaces.acp.server import _blocks_to_attachments
    from openprogram.interfaces.channels.inbound._attachments import attachment_notes, to_turn_attachments
    from openprogram.interfaces.server.routes.anthropic_compatible import anthropic_turn_parts
    from openprogram.interfaces.server.routes.openai_compatible import turn_input_parts
    from openprogram.interfaces.server.websocket_actions.chat import _attachments_for_dispatch
    from openprogram.models.providers.types import AgentToolResult, ImageContent
    from openprogram.programs.tools.files.read import _read_image
    from openprogram.runtime.agent.loop.tool_images import fit_images
    from openprogram.runtime.agent.runtime.shared import _build_pi_context

    raw = heic(Image.new("RGB", (640, 480), (10, 120, 60)))
    data = base64.b64encode(raw).decode()
    file = tmp_path / "IMG_1.HEIC"
    file.write_bytes(raw)
    row = {"path": str(file), "name": file.name, "mime": "image/heic", "size": len(raw)}
    tool = asyncio.run(fit_images(AgentToolResult(content=[ImageContent(data=data, mime_type="image/heic")])))
    sent = {
        "web": _attachments_for_dispatch([{"type": "image", "data": data, "media_type": "image/heic"}]),
        "phone": to_turn_attachments([row]),
        "editor": _blocks_to_attachments([{"type": "image", "data": data, "mimeType": "image/heic"}])[0],
        "openai": turn_input_parts([{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": f"data:image/heic;base64,{data}"}}]}], continuing=False)[1],
        "anthropic": anthropic_turn_parts([{"role": "user", "content": [{"type": "image", "source": {
            "type": "base64", "media_type": "image/heic", "data": data}}]}])[1],
        "read": _blocks(_read_image(str(file), len(raw), file.read_bytes).content),
        "tool": _blocks(tool.content),
        "program": _blocks(_build_pi_context([{"type": "image", "path": str(file)}])[0].messages[0].content),
    }
    for door, (image,) in sent.items():
        assert image["media_type"] == "image/jpeg", door
        assert _opened(base64.b64decode(image["data"])).size == (640, 480), door
    # The original file stays as it is, and is what the message names.
    assert file.read_bytes() == raw and str(file) in attachment_notes([row])[0]


def _blocks(content) -> list[dict]:
    return [{"data": block.data, "media_type": block.mime_type} for block in content if block.type == "image"]
