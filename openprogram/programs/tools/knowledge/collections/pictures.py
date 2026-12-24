"""The text in pictures: the pages of a scanned PDF, the pictures in Office files, and a picture a person adds by itself.

The recognizer is the one of the system that the screenshot tool uses too:
Windows Media OCR, Vision on macOS, tesseract on Linux when it is installed. It
reads the languages the system has, and nothing leaves the computer.
"""
from __future__ import annotations

import io
import sys
from collections.abc import Callable, Iterable
from typing import Any

#: Pictures recognized by one process at a time, and the longest side one is given with.
AT_ONCE = 8
_LONGEST = 2500
#: A smaller picture on a page is a logo or a stamp.
_LEAST_AREA = 200 * 200
#: The forms a picture in an Office file is read in. Drawings (EMF, WMF) hold commands for the system that made them:
#: they are not run, only their size is looked at.
_POINTS, _DRAWN = ("PNG", "JPEG", "GIF", "BMP", "DIB", "TIFF", "WEBP", "JPEG2000"), ("WMF",)
#: In square inches: 5 by 5 cm.
_LEAST_DRAWN = 4.0
#: The brightness from which the opaque parts of a picture were made for a dark page.
_LIGHT = 160
_MOST_FRAMES = 200

#: Why pictures give no text, by system.
MISSING = {
    "win32": "Windows has no text recognition for its languages; add a language with it in the Windows settings",
    "darwin": "the text recognition of macOS cannot be used",
}.get(sys.platform, "text recognition needs tesseract, which is not installed")


class NoRecognizer(Exception):
    """This system recognizes no text in pictures."""


def texts(pictures: list[Any], alive: Callable[..., None] = lambda **_facts: None) -> list[str]:
    """The text of each of these Pillow images, its lines from top to bottom. Raises :class:`NoRecognizer`."""
    pngs = [_png(picture) for picture in pictures]
    if sys.platform == "win32":
        from openprogram.host._platform import windows_ocr

        found = windows_ocr.recognize_all(pngs, every_language=True)
        if found is None:
            raise NoRecognizer
        return ["\n".join(line["text"] for line in lines) for lines in found]
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform import ocr

    if sys.platform != "darwin":
        import shutil

        if shutil.which("tesseract") is None:
            raise NoRecognizer
    elif not ocr.available():
        raise NoRecognizer
    read = []
    for picture, png in zip(pictures, pngs, strict=True):
        alive()
        read.append(_in_rows(ocr.recognize(png, *_size(picture)) if sys.platform == "darwin" else ocr.recognize_tesseract(png)))
    return read


def _size(picture: Any) -> tuple[int, int]:
    share = min(1.0, _LONGEST / max(picture.size))
    return max(1, round(picture.width * share)), max(1, round(picture.height * share))


def _grey(picture: Any) -> Any:
    """The picture in shades of grey. Behind transparent parts it gets white, or black where what is there is light."""
    if "A" not in picture.getbands() and "transparency" not in picture.info:
        return picture.convert("L")
    from PIL import Image, ImageStat

    both = picture.convert("LA")
    grey, opaque = both.getchannel("L"), both.getchannel("A")
    shown = opaque.point(lambda value: 255 if value > 127 else 0)
    light = shown.getbbox() is not None and ImageStat.Stat(grey, shown).mean[0] > _LIGHT
    whole = Image.new("L", picture.size, 0 if light else 255)
    whole.paste(grey, mask=opaque)
    return whole


def _png(picture: Any) -> bytes:
    grey = _grey(picture)
    if _size(picture) != picture.size:
        grey = grey.resize(_size(picture))
    out = io.BytesIO()
    grey.save(out, "PNG", compress_level=1)
    return out.getvalue()


def _in_rows(boxes: Iterable[Any]) -> str:
    """The recognized boxes as lines of text: those at the same height are one line."""
    rows: list[tuple[float, list[Any]]] = []
    for box in sorted(boxes, key=lambda one: one.y + one.height / 2):
        middle = box.y + box.height / 2
        if rows and middle - rows[-1][0] < box.height / 2:
            rows[-1][1].append(box)
        else:
            rows.append((middle, [box]))
    return "\n".join(" ".join(one.text for one in sorted(row, key=lambda one: one.x)) for _middle, row in rows)


def of_page(page: Any) -> Any | None:
    """The picture a scanned PDF page consists of, upright; ``None`` for a page without one. Raises what the
    decoder does for a form it cannot read."""
    from PIL import Image

    found = [picture for one in page.images if (picture := one.image) is not None
             and picture.width * picture.height >= _LEAST_AREA]
    if not found:
        return None
    if len(found) > 1 and len({picture.width for picture in found}) == 1:
        # Some scanners store a page in strips.
        whole = Image.new("L", (found[0].width, sum(picture.height for picture in found)), 255)
        top = 0
        for picture in found:
            whole.paste(picture.convert("L"), (0, top))
            top += picture.height
    else:
        whole = max(found, key=lambda picture: picture.width * picture.height)
    turned = (page.rotation or 0) % 360
    return whole.rotate(-turned, expand=True) if turned else whole


def of_member(data: bytes, crop: tuple[float, float, float, float], turns: int) -> Any | None:
    """A picture of an Office file as it is shown there, in shades of grey and no larger than it is recognized;
    ``None`` for one without room for text. Raises what the decoder does for a form it cannot read."""
    from PIL import Image, ImageOps, UnidentifiedImageError

    try:
        opened = Image.open(io.BytesIO(data), formats=_POINTS)
    except UnidentifiedImageError:
        with Image.open(io.BytesIO(data), formats=_DRAWN) as drawing:
            dpi = drawing.info.get("dpi") or 72
            across, down = dpi if isinstance(dpi, tuple) else (dpi, dpi)
            if drawing.width / across * drawing.height / down < _LEAST_DRAWN:
                return None
        raise
    with opened as picture:
        left, top, right, bottom = crop
        box = (round(picture.width * left), round(picture.height * top),
               round(picture.width * (1 - right)), round(picture.height * (1 - bottom)))
        if (box[2] - box[0]) * (box[3] - box[1]) < _LEAST_AREA or box[2] <= box[0]:
            return None
        # Office turns a photo itself and leaves the note of its camera in place, which then says nothing any more.
        shown = _grey(picture if turns else ImageOps.exif_transpose(picture)) if not any(crop) else _grey(picture.crop(box))
    if _size(shown) != shown.size:
        shown = shown.resize(_size(shown))
    return shown.rotate(-90 * turns, expand=True) if turns else shown


def of_file(path: str, alive: Callable[..., None]) -> list[str]:
    """The text of a picture file, one for each page of a TIFF. Raises :class:`NoRecognizer` and what Pillow does."""
    from PIL import Image, ImageOps, ImageSequence

    read: list[str] = []
    with Image.open(path) as picture:
        frames = []
        for number, frame in enumerate(ImageSequence.Iterator(picture)):
            if number >= (_MOST_FRAMES if picture.format == "TIFF" else 1):
                break
            frames.append(ImageOps.exif_transpose(frame.copy()))
            if len(frames) == AT_ONCE:
                alive()
                read += texts(frames, alive)
                frames = []
        if frames:
            read += texts(frames, alive)
    return read


__all__ = ["AT_ONCE", "MISSING", "NoRecognizer", "of_file", "of_member", "of_page", "texts"]
