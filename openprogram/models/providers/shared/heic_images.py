"""HEIC pictures, what an iPhone photographs in, read with the decoder of macOS.

Of the providers only Gemini takes HEIC, and Pillow does not read it. macOS decodes it itself
(ImageIO, through the PyObjC frameworks computer use already needs), so nothing
is added to the installation; on another system :func:`size` says that the
picture is not read there. ``image_scaling`` does the rest, as for any image.
"""
from __future__ import annotations

import importlib.util
import sys
from typing import Any

#: The brands of a HEIF file whose picture is HEVC, which is what HEIC names.
_BRANDS = frozenset({b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs"})


def container_mime(head: bytes) -> str | None:
    """``image/heic`` or ``image/avif`` as the first bytes of a HEIF file say, or None.
    The file names its own brand first and then those it can be read as."""
    if head[4:8] != b"ftyp":
        return None
    end = min(int.from_bytes(head[:4], "big"), len(head))
    for at in (8, *range(16, end - 3, 4)):
        brand = head[at:at + 4]
        if brand in _BRANDS:
            return "image/heic"
        if brand in (b"avif", b"avis"):
            return "image/avif"
    return None


def _source(raw: bytes) -> tuple[Any, Any, int]:
    """ImageIO's module, the file opened by it, and which of its pictures is the one shown."""
    import Quartz

    source = Quartz.CGImageSourceCreateWithData(raw, {Quartz.kCGImageSourceShouldCache: False})
    return Quartz, source, 0 if source is None else Quartz.CGImageSourceGetPrimaryImageIndex(source)


def _whole(raw: bytes) -> bool:
    """Whether the file holds its index and its pictures to their end. ImageIO
    calls a file that was cut short complete and draws what is missing black.
    What follows the pictures (a camera's video, a maker's own data) may be cut."""
    at, found = 0, set()
    while at + 8 <= len(raw):
        size, kind = int.from_bytes(raw[at:at + 4], "big"), raw[at + 4:at + 8]
        if size == 1:
            size = int.from_bytes(raw[at + 8:at + 16], "big")
        elif size == 0:
            size = len(raw) - at        # to the end of the file, wherever that is
        if kind in (b"meta", b"moov", b"mdat"):
            if at + size > len(raw):
                return False
            found.add(kind == b"mdat")
        if size < 8:
            break
        at += size
    return len(found) == 2


def readable() -> bool:
    """Whether this system decodes HEIC."""
    return sys.platform == "darwin" and importlib.util.find_spec("Quartz") is not None


def size(raw: bytes) -> tuple[int, int] | None:
    """Width and height as the picture is shown, or None when the file is damaged or incomplete."""
    if not _whole(raw):
        return None
    import objc

    with objc.autorelease_pool():
        Quartz, source, index = _source(raw)
        facts = Quartz.CGImageSourceCopyPropertiesAtIndex(source, index, None) if source is not None else None
        if not facts:
            return None
        wide = int(facts.get(Quartz.kCGImagePropertyPixelWidth) or 0)
        high = int(facts.get(Quartz.kCGImagePropertyPixelHeight) or 0)
        turned = int(facts.get(Quartz.kCGImagePropertyOrientation) or 1)
    if min(wide, high) <= 0:
        return None
    return (high, wide) if turned in (5, 6, 7, 8) else (wide, high)


def decoded(Image: Any, raw: bytes, side: int) -> Any:
    """The picture as a Pillow image in sRGB, turned as the camera was held, at most ``side``
    pixels a side; None when it is damaged. A transparent one keeps its transparency."""
    import objc

    with objc.autorelease_pool():
        Quartz, source, index = _source(raw)
        picture = None if source is None else Quartz.CGImageSourceCreateThumbnailAtIndex(source, index, {
            # Made from the picture itself; the preview a camera adds is small.
            Quartz.kCGImageSourceCreateThumbnailFromImageAlways: True,
            Quartz.kCGImageSourceCreateThumbnailWithTransform: True,
            Quartz.kCGImageSourceThumbnailMaxPixelSize: side,
        })
        if picture is None:
            return None
        wide, high = Quartz.CGImageGetWidth(picture), Quartz.CGImageGetHeight(picture)
        # The file's word: what ImageIO scales has a channel for it either way.
        facts = Quartz.CGImageSourceCopyPropertiesAtIndex(source, index, None) or {}
        clear = bool(facts.get(Quartz.kCGImagePropertyHasAlpha))
        pixels = bytearray(wide * high * 4)
        canvas = Quartz.CGBitmapContextCreate(
            pixels, wide, high, 8, wide * 4, Quartz.CGColorSpaceCreateWithName(Quartz.kCGColorSpaceSRGB),
            Quartz.kCGImageAlphaPremultipliedLast if clear else Quartz.kCGImageAlphaNoneSkipLast)
        if canvas is None:
            return None
        Quartz.CGContextDrawImage(canvas, Quartz.CGRectMake(0, 0, wide, high), picture)
        Quartz.CGContextFlush(canvas)
        del canvas, picture, source
    if clear:
        return Image.frombuffer("RGBa", (wide, high), pixels, "raw", "RGBa", 0, 1)
    return Image.frombuffer("RGB", (wide, high), pixels, "raw", "RGBX", 0, 1)


__all__ = ["container_mime", "decoded", "readable", "size"]
