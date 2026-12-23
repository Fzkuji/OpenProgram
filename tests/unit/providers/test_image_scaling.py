"""The size an image is sent in: scaled once, to what a model sees
(``openprogram/models/providers/shared/image_scaling.py``)."""
from __future__ import annotations

import base64
import io
import time

import pytest
from PIL import Image

from openprogram.models.providers.shared import image_scaling as scaling
from openprogram.models.providers.shared import media_budget
from openprogram.models.providers.types import ImageContent, UserMessage


def _image(size, mode="RGB", format="PNG", **options) -> bytes:
    out = io.BytesIO()
    color = {"RGB": (200, 30, 40), "RGBA": (200, 30, 40, 0), "L": 90, "P": 3, "1": 1, "CMYK": (0, 200, 200, 0),
             "I;16": 40000}[mode]
    Image.new(mode, size, color).save(out, format, **options)
    return out.getvalue()


def _opened(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


# Rows of the table in Anthropic's vision guide, "How Claude resizes and pads images".
@pytest.mark.parametrize("size, side, patches, shown", [
    ((1920, 1080), 1568, 1568, (1456, 819)),
    ((3840, 2160), 2576, 4784, (2576, 1449)),
    ((1075, 1520), 1568, 1568, (924, 1307)),
    ((1000, 1000), 1568, 1568, (1000, 1000)),
    ((1, 9000), 2576, 4784, (1, 2576)),
])
def test_the_size_is_the_one_the_provider_computes(size, side, patches, shown):
    assert scaling.fitting_size(*size, side, patches) == shown


@pytest.mark.parametrize("format, mime", [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")])
def test_an_image_that_fits_is_sent_as_it_is_without_the_library(monkeypatch, format, mime):
    raw = _image((1600, 900), format=format)
    monkeypatch.setattr(scaling, "_render", lambda *_: pytest.fail("an image that fits was decoded"))
    image = scaling.fit(raw)
    assert (image.data, image.mime, image.size, image.changed) == (raw, mime, (1600, 900), False)
    assert scaling.note(image, "/a.png") == ""


@pytest.mark.parametrize("size", [(9000, 9000), (9000, 300), (300, 9000), (2577, 1000)])
@pytest.mark.parametrize("format", ["PNG", "JPEG"])
def test_a_large_image_is_accepted_beside_twenty_others(size, format):
    """Over 8,000 px a provider refuses any image, over 3,000 px one of more than 20."""
    image = scaling.fit(_image(size, format=format))
    assert max(_opened(image.data).size) <= scaling.MAX_SIDE
    assert _opened(image.data).size == image.size
    assert len(image.data) <= scaling.MAX_BYTES
    assert (image.original, image.scaled, image.mime) == (size, True, f"image/{format.lower()}")
    # What was scaled fits, so it is never scaled again, and the media budget leaves it alone.
    assert scaling.fits(image.data)
    history = [UserMessage(timestamp=0, content=[ImageContent(
        data=base64.b64encode(image.data).decode(), mime_type=image.mime)])] * 25
    assert media_budget.bound_images(history) == history


def test_the_same_image_gives_the_same_bytes():
    raw = _image((4000, 3000), format="JPEG")
    assert scaling.fit(raw).data == scaling.fit(raw).data


@pytest.mark.parametrize("format, mode", [
    ("BMP", "RGB"), ("TIFF", "RGB"), ("TIFF", "CMYK"), ("TIFF", "I;16"), ("TIFF", "1"), ("ICO", "RGBA"),
    ("PNG", "I;16"), ("PNG", "P"), ("GIF", "P"), ("JPEG", "CMYK"), ("JPEG", "L"), ("AVIF", "RGB"),
])
def test_other_formats_and_modes_become_one_that_is_sent(format, mode):
    size = (200, 200) if format == "ICO" else (3000, 200)
    options = {"sizes": [size]} if format == "ICO" else {}
    image = scaling.fit(_image(size, mode, format, **options))
    assert image.mime in scaling.SENT
    assert scaling.fits(image.data)
    if mode == "I;16":
        # 40,000 of 65,535 stays that share of 255; cut off, it would be white.
        assert abs(_opened(image.data).getpixel((5, 5)) - 156) <= 2


def test_a_gif_is_sent_as_its_first_frame():
    """Gemini takes no GIF and OpenAI none that is animated, and the history holds it for each of them."""
    out = io.BytesIO()
    frames = [Image.new("RGB", (80, 60), color) for color in ("red", "blue")]
    frames[0].save(out, "GIF", save_all=True, append_images=frames[1:])
    image = scaling.fit(out.getvalue())
    assert (image.mime, image.size, image.scaled) == ("image/png", (80, 60), False)
    assert _opened(image.data).convert("RGB").getpixel((5, 5)) == (255, 0, 0)


def test_a_transparent_image_stays_transparent():
    assert _opened(scaling.fit(_image((3000, 200), "RGBA")).data).getpixel((5, 5))[3] == 0


def test_a_photo_is_shown_as_the_camera_was_held():
    exif = Image.Exif()
    exif[0x0112] = 6
    raw = _image((4000, 1000), format="JPEG", exif=exif)
    image = scaling.fit(raw)
    assert image.original == (1000, 4000)
    assert image.size[0] < image.size[1]
    assert _opened(image.data).getexif().get(0x0112, 1) == 1
    assert scaling.scope(raw) == f"1000x4000 px, shown at {image.size[0]}x{image.size[1]} px"


def test_a_photo_in_a_png_over_the_byte_limit_becomes_a_jpeg():
    noise = Image.effect_noise((2000, 1500), 90).convert("RGB")
    out = io.BytesIO()
    noise.save(out, "PNG")
    image = scaling.fit(out.getvalue())
    assert image.mime == "image/jpeg" and len(image.data) <= scaling.MAX_BYTES
    assert not image.scaled and image.changed


def test_a_region_is_shown_in_full_size():
    whole = Image.new("RGB", (6000, 4000), "white")
    whole.paste((255, 0, 0), (5000, 3000, 5100, 3100))
    out = io.BytesIO()
    whole.save(out, "PNG")
    part = scaling.fit(out.getvalue(), region=(4900, 2900, 5200, 3200))
    assert part.size == (300, 300) and not part.scaled and part.original == (6000, 4000)
    shown = _opened(part.data)
    assert shown.getpixel((150, 150)) == (255, 0, 0) and shown.getpixel((50, 50)) == (255, 255, 255)
    # Past the edge is the edge; a part outside says how large the image is.
    assert scaling.fit(out.getvalue(), region=(5900, 3900, 9999, 9999)).size == (100, 100)
    with pytest.raises(scaling.Unreadable, match="6000x4000 px"):
        scaling.fit(out.getvalue(), region=(7000, 0, 8000, 100))


def test_the_note_says_the_size_the_scale_and_how_to_see_a_part():
    image = scaling.fit(_image((5152, 2000)))
    said = scaling.note(image, "/shots/a.png")
    assert "5152x2000 px" in said and "2576x1000 px" in said and "1 px shown is 2 px of the original" in said
    assert 'read("/shots/a.png", region=[left, top, right, bottom])' in said


@pytest.mark.parametrize("raw, reason", [
    (b"plain text", "format"),
    (b"", "format"),
    (_image((3000, 3000))[:-500], "damaged"),
    (_image((300, 300), format="JPEG")[:-200], "damaged"),
    (_image((300, 300))[:40], "damaged"),
], ids=["text", "nothing", "cut PNG", "cut JPEG", "only the head"])   # the bytes are longer than a name may be on Windows
def test_what_cannot_be_sent_says_why(raw, reason):
    with pytest.raises(scaling.Unreadable, match=reason):
        scaling.fit(raw)


def test_an_image_of_too_many_pixels_is_refused_before_it_is_decoded():
    """A few KB that decode to gigabytes: the header is read, the pixels are not."""
    raw = bytearray(_image((100, 100)))
    raw[16:24] = (60000).to_bytes(4, "big") * 2
    from zlib import crc32
    raw[29:33] = crc32(bytes(raw[12:29])).to_bytes(4, "big")
    started = time.process_time()
    with pytest.raises(scaling.Unreadable, match="too many pixels"):
        scaling.fit(bytes(raw))
    assert time.process_time() - started < 0.5


def test_a_progressive_jpeg_is_held_whole_so_all_its_pixels_count(monkeypatch):
    monkeypatch.setattr(scaling, "MAX_DECODED_PIXELS", 10_000_000)
    assert scaling.fit(_image((6000, 6000), "L", "JPEG")).size == (1932, 1932)
    with pytest.raises(scaling.Unreadable, match="too many pixels"):
        scaling.fit(_image((6000, 6000), "L", "JPEG", progressive=True))


def test_a_jpeg_of_endless_scans_is_refused_before_it_is_decoded():
    """A scan of a hundred bytes passes over every pixel: 700 KB kept a core, and all other images, for minutes."""
    raw = _image((6000, 4000), "L", "JPEG", progressive=True)
    assert scaling.fit(raw).scaled
    last = raw[raw.rfind(b"\xff\xda"):-2]
    started = time.process_time()
    with pytest.raises(scaling.Unreadable, match="scans"):
        scaling.fit(raw[:-2] + last * 5000 + b"\xff\xd9")
    assert time.process_time() - started < 0.5


def test_scans_are_told_from_the_bytes_of_metadata_and_of_what_follows_the_image():
    raw = _image((3000, 100), format="JPEG")
    comment = b"\xff\xda" * 200
    raw = raw[:2] + b"\xff\xfe" + (len(comment) + 2).to_bytes(2, "big") + comment + raw[2:] + b"\xff\xda" * 200
    assert scaling.fit(raw).scaled


def test_an_icon_whose_list_names_another_size_is_measured_by_its_picture(monkeypatch):
    png = _image((3000, 2000), "L")
    raw = b"\0\0\1\0\1\0" + bytes((16, 16, 0, 0, 1, 0, 32, 0)) + len(png).to_bytes(4, "little") \
        + (22).to_bytes(4, "little") + png
    assert scaling.fit(raw).original == (3000, 2000)
    monkeypatch.setattr(scaling, "MAX_DECODED_PIXELS", 5_000_000)
    monkeypatch.setattr("PIL.PngImagePlugin.PngImageFile.load", lambda *_: pytest.fail("decoded"))
    with pytest.raises(scaling.Unreadable, match="3000x2000 px are too many"):
        scaling.fit(raw)


def test_a_file_over_the_source_limit_is_not_decoded(monkeypatch):
    monkeypatch.setattr(scaling, "MAX_SOURCE_BYTES", 1000)
    monkeypatch.setattr(scaling, "_render", lambda *_: pytest.fail("decoded"))
    with pytest.raises(scaling.Unreadable, match="bytes"):
        scaling.fit(_image((3000, 3000)))


def test_scaling_a_camera_photo_stays_within_its_cpu_time():
    """0.2 s on the machine it was written on; a JPEG is decoded at a fraction of its size."""
    raw = _image((6000, 4000), format="JPEG")
    scaling.fit(raw)
    started = time.process_time()
    scaling.fit(raw)
    assert time.process_time() - started < 1.5


def test_a_screenshot_is_no_larger_than_the_model_that_points_at_it_sees():
    """The model names pixels of the image it sees: one the provider scaled again would be clicked beside."""
    assert scaling.screenshot_scale(1200, 800) == 1.0
    assert scaling.screenshot_scale(3024, 1964) == pytest.approx(1568 / 3024)
    token = scaling.set_screenshot_patches(scaling.patches_seen("claude-sonnet-4-5"))
    try:
        for size in ((1568, 1018), (3024, 1964), (1920, 1080), (1000, 3000)):
            png, scale = scaling.scaled_png(_image(size))
            shown = _opened(png).size
            assert scaling.fitting_size(*shown, 1568, 1568) == shown
            assert shown[0] == pytest.approx(size[0] * scale, abs=1)
    finally:
        scaling.reset_screenshot_patches(token)


@pytest.mark.parametrize("model, patches", [
    ("claude-sonnet-4-5", 1568), ("claude-opus-4-6", 1568), ("us.anthropic.claude-3-5-sonnet-20241022-v2:0", 1568),
    ("claude-opus-4-7", 4784), ("claude-opus-5", 4784), ("gpt-5", 4784), (None, 4784),
])
def test_which_models_see_fewer_patches(model, patches):
    assert scaling.patches_seen(model) == patches


def _sent_by(door: str, raw: bytes) -> tuple[str, dict]:
    """The prompt and the one image a turn gets from an image sent to ``door``."""
    data = base64.b64encode(raw).decode()
    if door == "openai":
        from openprogram.interfaces.server.routes.openai_compatible import turn_input_parts
        text, images = turn_input_parts([{"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}}]}], continuing=False)
    elif door == "anthropic":
        from openprogram.interfaces.server.routes.anthropic_compatible import anthropic_turn_parts
        text, images = anthropic_turn_parts([{"role": "user", "content": [
            {"type": "text", "text": "look"},
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}}]}])
    elif door == "acp":
        from openprogram.interfaces.acp.server import _blocks_to_attachments
        images, notes = _blocks_to_attachments([{"type": "image", "data": data, "mimeType": "image/png"}])
        text = "\n".join(["look", *notes])
    else:
        from openprogram.runtime.agent.runtime import _build_pi_context
        context, _ = _build_pi_context([{"type": "text", "text": "look"}, {"type": "image", "data": data}])
        blocks = context.messages[0].content
        text = "\n".join(block.text for block in blocks if block.type == "text")
        images = [{"data": block.data, "media_type": block.mime_type} for block in blocks if block.type == "image"]
    (image,) = images
    return text, image


@pytest.mark.parametrize("door", ["openai", "anthropic", "acp", "program"])
def test_every_door_an_image_comes_in_by_scales_it_and_says_so(door):
    text, image = _sent_by(door, _image((9000, 300)))
    assert _opened(base64.b64decode(image["data"])).size == (2576, 86)
    assert text.startswith("look") and "9000x300 px" in text
    small = _image((900, 300))
    text, image = _sent_by(door, small)
    assert text == "look" and base64.b64decode(image["data"]) == small
