"""An image in the size a model sees, made once where the image enters the conversation.

A provider scales a larger image down before the model sees it, and refuses
one that is too large: over 8,000 pixels a side, over 3,000 in a request of
more than 20 images, over 5 MiB of base64 on Bedrock, or in a format it does not
take. An image in the history goes with every later request,
so one the provider refuses ends the conversation. :func:`fit` returns the
bytes that are sent and kept, so every request carries the same ones; whoever
calls it says where the original is, and :func:`note` tells the model.

The size is the one Anthropic scales an image to for its models with the
highest resolution (Claude 4.7 and later: 2,576 pixels a side and 4,784 patches
of 28 pixels). It is one size for every model, so that changing the model does
not change the bytes. A screenshot whose pixels are pointed at has a size of
its own, :func:`screenshot_scale`.

Pillow scales the image. It is imported by the first image that needs it: one
that fits is told from its header alone. A HEIC picture, which Pillow does not
read, is decoded by macOS (``heic_images``).

Whatever does not come in by a door that calls :func:`fit` (a request through
the gateway, history kept before this rule) is looked at once more where every
request to a provider passes (``refused_images``).
"""
from __future__ import annotations

import base64
import importlib
import io
import math
import re
import struct
import threading
import warnings
from contextvars import ContextVar, Token
from dataclasses import dataclass
from typing import Any, Callable

from . import heic_images

PATCH = 28
MAX_SIDE = 2576
MAX_PATCHES = 4784
#: 5 MiB once in base64, the least any provider allows.
MAX_BYTES = 5 * 1024 * 1024 * 3 // 4
#: The largest file that is read to be scaled.
MAX_SOURCE_BYTES = 64 * 1024 * 1024
#: The most pixels that are decoded, 400 MB of memory. A baseline JPEG is
#: decoded at a fraction of its size when it is scaled, so a larger one passes,
#: up to the 179 million pixels at which Pillow refuses any image.
MAX_DECODED_PIXELS = 100_000_000
#: The most scans of a progressive JPEG. Each passes over every pixel and may
#: take only a hundred bytes; encoders write about ten.
MAX_JPEG_SCANS = 50

#: The longest side of a screenshot the model points at.
SCREENSHOT_SIDE = 1568
#: The patches a Claude model before 4.7 sees of an image.
STANDARD_PATCHES = 1568
#: How many patches the model that reads the running tool's screenshot sees.
_screenshot_patches: ContextVar[int] = ContextVar("screenshot_patches", default=MAX_PATCHES)

#: The formats Anthropic, OpenAI and Gemini all take, then those that are
#: converted: media type -> (Pillow's name, the module that reads it). A GIF is
#: converted to its first frame, all that Claude sees of it: Gemini takes none,
#: and OpenAI refuses one that is animated.
SENT = frozenset({"image/png", "image/jpeg", "image/webp"})
_READERS = {
    "image/png": ("PNG", "PngImagePlugin"),
    "image/jpeg": ("JPEG", "JpegImagePlugin"),
    "image/webp": ("WEBP", "WebPImagePlugin"),
    "image/gif": ("GIF", "GifImagePlugin"),
    "image/bmp": ("BMP", "BmpImagePlugin"),
    "image/tiff": ("TIFF", "TiffImagePlugin"),
    "image/x-icon": ("ICO", "IcoImagePlugin"),
    "image/avif": ("AVIF", "AvifImagePlugin"),
}
#: A marker between the segments and scans of a JPEG: no stuffed byte, restart or fill byte.
_JPEG_MARKER = re.compile(rb"\xff[\x01-\xcf\xd8-\xfe]")
_BMP_HEADERS = frozenset({12, 40, 52, 56, 64, 108, 124})

# Two images decoded at once would take twice the memory, and the second gains nothing.
_one_at_a_time = threading.Lock()


class Unreadable(ValueError):
    """The bytes are no image that can be sent; the text says why."""


@dataclass(frozen=True)
class Fitted:
    """An image as it is sent. ``size`` is its own, ``original`` that of the
    whole image it came from, and ``region`` the part of that image it shows."""

    data: bytes
    mime: str
    size: tuple[int, int]
    original: tuple[int, int]
    region: tuple[int, int, int, int]
    #: False when ``data`` are the bytes given.
    changed: bool = True

    @property
    def scaled(self) -> bool:
        return self.size != (self.region[2] - self.region[0], self.region[3] - self.region[1])


def mime_of(head: bytes) -> str | None:
    """The media type of an image as its first bytes say, or None."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if head[:4] in (b"II*\0", b"MM\0*"):
        return "image/tiff"
    if head[:4] == b"\0\0\1\0" and len(head) >= 6 and head[4] and not head[5]:
        return "image/x-icon"
    if (heif := heic_images.container_mime(head)) is not None:
        return heif
    # Two letters alone are the start of many a text.
    if head[:2] == b"BM" and head[6:10] == b"\0\0\0\0" and int.from_bytes(head[14:18], "little") in _BMP_HEADERS:
        return "image/bmp"
    return None


def sides(read: Callable[[int], bytes]) -> tuple[int, int]:
    """Width and height as the head of a PNG, JPEG, GIF or WebP says, or
    ``(0, 0)``. ``read(n)`` gives the first ``n`` bytes."""
    head = read(32)
    if head.startswith(b"\x89PNG") and len(head) >= 24:
        return struct.unpack(">II", head[16:24])
    if head.startswith(b"GIF8") and len(head) >= 10:
        return struct.unpack("<HH", head[6:10])
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP" and len(head) >= 30:
        if head[12:16] == b"VP8X":
            return int.from_bytes(head[24:27], "little") + 1, int.from_bytes(head[27:30], "little") + 1
        if head[12:16] == b"VP8L":
            bits = int.from_bytes(head[21:25], "little")
            return (bits & 0x3FFF) + 1, (bits >> 14 & 0x3FFF) + 1
        width, height = struct.unpack("<HH", head[26:30])
        return width & 0x3FFF, height & 0x3FFF
    if not head.startswith(b"\xff\xd8"):
        return 0, 0
    # A JPEG names its size after its metadata, of which a camera writes much.
    for size in (4 * 1024, 1024 * 1024):
        body, at = read(size), 2
        while at + 9 <= len(body) and body[at] == 0xFF:
            marker = body[at + 1]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                height, width = struct.unpack(">HH", body[at + 5:at + 9])
                return width, height
            at += 1 if marker == 0xFF else 2 + int.from_bytes(body[at + 2:at + 4], "big")
    return 0, 0


def fitting_size(width: int, height: int, side: int = MAX_SIDE, patches: int = MAX_PATCHES) -> tuple[int, int]:
    """The largest size of the same shape with at most ``side`` pixels a side
    and ``patches`` patches, as Anthropic computes it
    (platform.claude.com, "How Claude resizes and pads images")."""

    def fits(w: int, h: int) -> bool:
        across, down = math.ceil(w / PATCH), math.ceil(h / PATCH)
        return max(across, down) * PATCH <= side and across * down <= patches

    if fits(width, height):
        return width, height
    if height > width:
        high, wide = fitting_size(height, width, side, patches)
        return wide, high
    shape = width / height
    low, high = 1, width
    while low + 1 < high:
        middle = (low + high) // 2
        if fits(middle, max(round(middle / shape), 1)):
            low = middle
        else:
            high = middle
    return low, max(round(low / shape), 1)


def screenshot_scale(width: float, height: float) -> float:
    """What a screenshot of ``width`` x ``height`` pixels is scaled by, at most
    1. The model answers with pixels of the image it sees, so a screenshot must
    be small enough that the provider does not scale it again."""
    wide, high = max(1, math.ceil(width)), max(1, math.ceil(height))
    shown = fitting_size(wide, high, SCREENSHOT_SIDE, min(_screenshot_patches.get(), MAX_PATCHES))
    return min(1.0, max(shown) / max(wide, high))


def set_screenshot_patches(patches: int) -> Token:
    """Say how many patches the model sees that the running tool calls answer;
    reset the returned token with :func:`reset_screenshot_patches`."""
    return _screenshot_patches.set(max(1, int(patches)))


def reset_screenshot_patches(token: Token) -> None:
    _screenshot_patches.reset(token)


def patches_seen(model_id: str | None) -> int:
    """How many patches of an image the model sees: Claude before 4.7 sees fewer."""
    from .simple_options import claude_version

    version = claude_version(model_id)
    return STANDARD_PATCHES if version is not None and version < (4, 7) else MAX_PATCHES


def _whole(raw: bytes, mime: str) -> bool:
    """Whether the image ends as its format does. A cut one is refused by the
    provider."""
    if mime == "image/png":
        return b"IEND" in raw[-32:]
    if mime == "image/jpeg":
        return raw.rstrip(b"\0").endswith(b"\xff\xd9")
    return len(raw) >= 8 + int.from_bytes(raw[4:8], "little")


def fit(raw: bytes, region: tuple[int, int, int, int] | None = None) -> Fitted:
    """``raw`` as it is sent to a model: the same bytes when they can be sent,
    else scaled, converted or both. ``region`` (left, top, right, bottom, in
    pixels of the image) sends that part alone. :class:`Unreadable` when the
    bytes are no image that can be sent.

    Takes up to a second or two of one core for a large image: call it off the
    event loop."""
    mime = mime_of(raw[:32])
    if mime is None:
        raise Unreadable("not an image in a format that can be read")
    if region is None and fits(raw):
        size = sides(lambda count: raw[:count])
        return Fitted(raw, mime, size, size, (0, 0, *size), changed=False)
    if len(raw) > MAX_SOURCE_BYTES:
        raise Unreadable(f"{len(raw)} bytes, more than the {MAX_SOURCE_BYTES} that are read")
    if mime == "image/jpeg" and _scans(raw) > MAX_JPEG_SCANS:
        raise Unreadable(f"it has more than {MAX_JPEG_SCANS} scans")
    if mime == "image/heic" and not heic_images.readable():
        raise Unreadable("it is a HEIC picture, which only macOS can read; save it as a JPEG or PNG")
    with _one_at_a_time:
        return _render(raw, mime, region)


def _scans(raw: bytes) -> int:
    """The scans of a JPEG, counted up to one over ``MAX_JPEG_SCANS``."""
    at, scans = 2, 0
    while scans <= MAX_JPEG_SCANS and (found := _JPEG_MARKER.search(raw, at)):
        at, marker = found.end(), raw[found.end() - 1]
        if marker == 0xD9:
            break
        scans += marker == 0xDA
        at += int.from_bytes(raw[at:at + 2], "big")
    return scans


def fits(raw: bytes) -> bool:
    """Whether :func:`fit` returns ``raw`` itself, without work."""
    mime = mime_of(raw[:32])
    if mime not in SENT or len(raw) > MAX_BYTES:
        return False
    size = sides(lambda count: raw[:count])
    return min(size) > 0 and fitting_size(*size) == size and _whole(raw, mime)


def _pillow(mime: str) -> tuple[Any, str]:
    """``PIL.Image`` and the one format it may read the bytes as: Pillow
    otherwise tries every format it knows, some of which start other programs."""
    from PIL import Image

    if mime == "image/heic":
        return Image, ""
    name, module = _READERS[mime]
    if mime == "image/avif":
        from PIL import features

        if not features.check("avif"):
            raise Unreadable("the image library of this platform does not read AVIF")
    importlib.import_module(f"PIL.{module}")
    # The limit is ours (``MAX_DECODED_PIXELS``); Pillow's warning below it says nothing more.
    warnings.simplefilter("ignore", Image.DecompressionBombWarning)
    return Image, name


def _render(raw: bytes, mime: str, region: tuple[int, int, int, int] | None) -> Fitted:
    try:
        Image, reader = _pillow(mime)
    except ImportError as exc:
        raise Unreadable("this installation has no image library; reinstall the complete "
                         "OpenProgram release") from exc
    try:
        if mime == "image/heic":
            return _finished(Image, *_heic(Image, raw, region), mime, region)
        with _opened(Image, raw, reader) as image:
            return _finished(Image, *_decoded(image, mime, region), mime, region)
    except Unreadable:
        raise
    except Image.DecompressionBombError as exc:
        raise Unreadable("it has too many pixels to be read") from exc
    except Exception as exc:  # noqa: BLE001 - a decoder raises whatever a damaged file makes it raise
        raise Unreadable("the image data is damaged or incomplete") from exc


def _opened(Image: Any, raw: bytes, reader: str) -> Any:
    if reader != "ICO":
        return Image.open(io.BytesIO(raw), formats=(reader,))
    # Opening an icon decodes it, and its list may name another size than the
    # picture in it has. This is that picture, its largest, not yet decoded.
    from PIL.IcoImagePlugin import IcoFile

    return IcoFile(io.BytesIO(raw)).frame(0)


def _heic(Image: Any, raw: bytes, region: tuple[int, int, int, int] | None) -> tuple[Any, tuple[int, int], None]:
    """What :func:`_decoded` returns, of a HEIC picture: in sRGB, so without a profile."""
    original = heic_images.size(raw)
    if original is None:
        raise Unreadable("the image data is damaged or incomplete")
    _check_pixels(original, original)
    side = max(original) if region is not None else max(fitting_size(*original)) * 3 // 2
    image = heic_images.decoded(Image, raw, side)
    if image is None:
        raise Unreadable("the image data is damaged or incomplete")
    return image, original, None


def _decoded(image: Any, mime: str, region: tuple[int, int, int, int] | None) -> tuple[Any, tuple[int, int], Any]:
    """The pixels of an opened image, turned as it is shown, then the size of the
    whole image and its colour profile. Without ``region`` a JPEG may come out
    smaller than it is, though larger than it is sent."""
    if mime != "image/jpeg" or image.info.get("progressive"):
        # Before the tags: a PNG is decoded to find them. A progressive JPEG
        # is held whole, also where it is decoded at a fraction of its size.
        _check_pixels(image.size, image.size)
    turned = _turned(image)
    original = image.size[::-1] if turned in (5, 6, 7, 8) else image.size
    if region is None and mime == "image/jpeg":
        # Decoded at 1/2, 1/4 or 1/8 where that leaves half as much again as is shown.
        goal = fitting_size(*original)
        goal = goal[::-1] if turned in (5, 6, 7, 8) else goal
        image.draft(None, (goal[0] * 3 // 2, goal[1] * 3 // 2))
    _check_pixels(image.size, original)
    profile = image.info.get("icc_profile") if image.mode in ("RGB", "RGBA", "P") else None
    image.load()
    if turned != 1:
        from PIL import ImageOps

        image = ImageOps.exif_transpose(image)
    return image, original, profile


def _finished(Image: Any, image: Any, original: tuple[int, int], profile: bytes | None, mime: str,
              region: tuple[int, int, int, int] | None) -> Fitted:
    box = (0, 0, *original) if region is None else _inside(region, original)
    shown = fitting_size(box[2] - box[0], box[3] - box[1])
    if region is not None:
        image = image.crop(box)
    image = _plain(image)
    if image.size != shown:
        image = image.resize(shown, Image.Resampling.LANCZOS, reducing_gap=3.0)
    data, sent = _encoded(Image, image, mime, profile)
    return Fitted(data, sent, shown, original, box)


def _turned(image: Any) -> int:
    """How a photo is turned before it is shown: a camera stores it as it was held."""
    return image.getexif().get(0x0112, 1)


def _check_pixels(decoded: tuple[int, int], size: tuple[int, int]) -> None:
    if decoded[0] * decoded[1] > MAX_DECODED_PIXELS:
        raise Unreadable(f"{size[0]}x{size[1]} px are too many pixels to be read")


def _inside(region: tuple[int, int, int, int], size: tuple[int, int]) -> tuple[int, int, int, int]:
    left, top = max(0, int(region[0])), max(0, int(region[1]))
    right, bottom = min(size[0], int(region[2])), min(size[1], int(region[3]))
    if left >= right or top >= bottom:
        raise Unreadable(f"region [{', '.join(str(int(edge)) for edge in region)}] has no pixel of the image, "
                         f"which is {size[0]}x{size[1]} px; it is [left, top, right, bottom]")
    return left, top, right, bottom


def _plain(image: Any) -> Any:
    """The image with 8 bits a channel in a mode that scales and is written well."""
    if image.mode in ("L", "RGB", "RGBA", "LA"):
        return image
    if image.mode == "1":
        return image.convert("L")
    if image.mode.startswith("I"):
        # 16 bits of grey; a plain conversion cuts every value over 255.
        return image.convert("I").point(lambda value: value / 256).convert("L")
    clear = "transparency" in image.info or image.mode in ("PA", "RGBa", "La")
    return image.convert("RGBA" if clear else "RGB")


def _encoded(Image: Any, image: Any, mime: str, profile: bytes | None) -> tuple[bytes, str]:
    """A JPEG stays a JPEG, a HEIC picture is a photograph and becomes one, and
    all else becomes a PNG, whose text stays sharp; a PNG over ``MAX_BYTES`` is a
    photograph and becomes a JPEG. What is transparent becomes a PNG."""
    extra = {"icc_profile": profile} if profile and image.mode in ("RGB", "RGBA") else {}
    if mime != "image/jpeg" and (mime != "image/heic" or image.mode in ("RGBA", "LA")):
        out = io.BytesIO()
        image.save(out, "PNG", compress_level=6, **extra)
        if out.tell() <= MAX_BYTES:
            return out.getvalue(), "image/png"
        if image.mode in ("RGBA", "LA"):
            image = image.convert("RGBA")
            white = Image.new("RGBA", image.size, "white")
            image = Image.alpha_composite(white, image).convert("RGB")
    for quality in (90, 75, 50):
        out = io.BytesIO()
        image.save(out, "JPEG", quality=quality, **extra)
        if out.tell() <= MAX_BYTES:
            return out.getvalue(), "image/jpeg"
    raise Unreadable("it is too large to be sent")


def scope(raw: bytes) -> str:
    """The size of a file whose image the model sees smaller than it is, for
    the line that names the file, or ""."""
    if mime_of(raw[:32]) == "image/heic":
        size = (heic_images.size(raw) if heic_images.readable() else None) or (0, 0)
    else:
        size = sides(lambda count: raw[:count])
    if min(size) <= 0 or fitting_size(*size) == size:
        return ""
    if raw.startswith(b"\xff\xd8"):
        try:
            Image, reader = _pillow("image/jpeg")
            with Image.open(io.BytesIO(raw), formats=(reader,)) as image:
                size = size[::-1] if _turned(image) in (5, 6, 7, 8) else size
        except Exception:  # noqa: BLE001 - a damaged file is refused where it is scaled
            return ""
    shown = fitting_size(*size)
    return f"{size[0]}x{size[1]} px, shown at {shown[0]}x{shown[1]} px"


def fit_attachment(item: dict) -> tuple[dict, str]:
    """A person's image, ``{"data": base64, "media_type": ...}``, as it is sent,
    and what the model is told of it (:func:`note`). The base64 may be written
    in lines; it is sent without them."""
    try:
        written = "".join((item.get("data") or "").split())
        raw = base64.b64decode(written, validate=True)
    except (AttributeError, TypeError, ValueError) as exc:
        raise Unreadable("the image data is damaged or incomplete") from exc
    image = fit(raw)
    data = base64.b64encode(image.data).decode("ascii") if image.changed else written
    return {**item, "data": data, "media_type": image.mime}, note(image)


def scaled_png(raw: bytes) -> tuple[bytes, float]:
    """A screenshot the model points at and what it was scaled by
    (:func:`screenshot_scale`); ``raw`` and 1.0 when it fits or is no PNG."""
    size = sides(lambda count: raw[:count]) if raw.startswith(b"\x89PNG") else (0, 0)
    if min(size) <= 0:
        return raw, 1.0
    scale = screenshot_scale(*size)
    if scale >= 1.0:
        return raw, 1.0
    if size[0] * size[1] > MAX_DECODED_PIXELS:
        return raw, 1.0
    shown = max(1, round(size[0] * scale)), max(1, round(size[1] * scale))
    try:
        with _one_at_a_time:
            Image, reader = _pillow("image/png")
            with Image.open(io.BytesIO(raw), formats=(reader,)) as image:
                out = io.BytesIO()
                _plain(image).resize(shown, Image.Resampling.LANCZOS, reducing_gap=3.0).save(out, "PNG")
    except (ImportError, OSError, ValueError, SyntaxError):
        # The screenshot as it is still shows the screen, and its pixels are the screen's.
        return raw, 1.0
    return out.getvalue(), shown[0] / size[0]


def note(image: Fitted, path: str | None = None) -> str:
    """What the model is told of an image that was scaled, or "" when it was
    not: the size of the original, and how to see a part of it in full size."""
    if not image.scaled:
        return ""
    whole = image.region == (0, 0, *image.original)
    wide = image.region[2] - image.region[0]
    text = (f"The {'original' if whole else 'part'} is {wide}x{image.region[3] - image.region[1]} px and is shown "
            f"at {image.size[0]}x{image.size[1]} px: 1 px shown is {wide / image.size[0]:.3g} px of the original.")
    if path and image.original[0] * image.original[1] <= MAX_DECODED_PIXELS:
        text += (f' To see a part in full size: read("{path}", region=[left, top, right, bottom]), '
                 "in px of the original.")
    return text


__all__ = ["Fitted", "MAX_BYTES", "MAX_DECODED_PIXELS", "MAX_PATCHES", "MAX_SIDE", "MAX_SOURCE_BYTES", "SENT",
           "Unreadable", "fit", "fit_attachment", "fits", "fitting_size", "mime_of", "note", "patches_seen",
           "reset_screenshot_patches", "scaled_png", "scope", "screenshot_scale", "set_screenshot_patches", "sides"]
