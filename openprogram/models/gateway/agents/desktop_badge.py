"""The isolated Claude Desktop's launcher icon: Claude.app's own with
OpenProgram's badge.

After yetone/magpie ``internal/desktopiso/desktopiso.go`` (``Icon``,
``largestPNG``, ``Badged``; MIT License, Copyright (c) yetone). The
launcher ``Claude OpenProgram.app`` (``claude_desktop.add_launcher``) shows
Claude.app's icon with a disc at its bottom right, so the copy that runs on
OpenProgram is told apart from the user's own Desktop in the Dock and
Launchpad. The disc is a little over a third of the icon across and sits on
the artwork's corner, not the canvas's (macOS's icon grid keeps the picture
inside about 80% of it); in it is OpenProgram's mark as the app icon draws it
(``docs/reference/design/ui/desktop/app-icon.html``): the indigo tile, the
lavender cell and the three overlapping discs, indigo, violet and sky.

OpenProgram carries no image library, so the pictures are read and written
here: an ``.icns`` is a list of typed chunks, the large ones PNG files, and a
PNG is zlib-compressed filtered rows. The badge is drawn at 1024 pixels with
edges smoothed by each pixel's covered part; the smaller sizes the ``.icns``
also holds (512, 256, 128, as magpie writes) are scaled by macOS's ``sips``,
and left to macOS to scale where it can't.
"""
from __future__ import annotations

import math
import shutil
import struct
import subprocess
import tempfile
import zlib
from pathlib import Path
from typing import Callable, Optional

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
#: The .icns chunk type of each PNG size written (magpie ``Icon``).
SIZES = (("ic10", 1024), ("ic09", 512), ("ic08", 256), ("ic07", 128))
_TYPES = dict((size, kind) for kind, size in SIZES)

# OpenProgram's mark (app-icon.html): the tile's gradient, the cell's, and
# each disc as (offset from the centre, radius) in parts of the tile's side
TILE = ((0x4B, 0x4F, 0xD6), (0x3A, 0x3A, 0xA8), (0x23, 0x21, 0x4F))
CELL = ((0xF4, 0xF2, 0xFF), (0xE6, 0xE2, 0xFA))
CELL_RADIUS = 0.364
DISCS = (((-0.084, -0.070), 0.159, (0x4F, 0x46, 0xE5)),
         ((0.094, 0.057), 0.124, (0x8B, 0x5C, 0xF6)),
         ((-0.038, 0.132), 0.081, (0x38, 0xBD, 0xF8)))


class Picture:
    """An RGBA picture, 8 bits a channel, not premultiplied, rows top first."""

    def __init__(self, width: int, height: int, pixels: bytearray) -> None:
        if len(pixels) != width * height * 4:
            raise ValueError("pixels don't match the size")
        self.width, self.height, self.pixels = width, height, pixels


# --- .icns -----------------------------------------------------------------

def chunks(data: bytes) -> list[tuple[bytes, bytes]]:
    """Each chunk of an .icns file as (type, data), up to one that doesn't fit."""
    if len(data) < 8 or data[:4] != b"icns":
        raise ValueError("not an icns file")
    out = []
    at = 8
    while at + 8 <= len(data):
        size = struct.unpack(">I", data[at + 4:at + 8])[0]
        if size < 8 or at + size > len(data):
            break
        out.append((data[at:at + 4], data[at + 8:at + size]))
        at += size
    return out


def png_size(data: bytes) -> Optional[tuple[int, int]]:
    """A PNG's width and height from its header, ``None`` for no PNG."""
    if not data.startswith(PNG_SIGNATURE) or len(data) < 24 or data[12:16] != b"IHDR":
        return None
    return struct.unpack(">II", data[16:24])


def largest_png(icns: bytes) -> tuple[bytes, Picture]:
    """The largest PNG picture an .icns holds (magpie ``largestPNG``), one it
    can read, as its file and its pixels: a larger one it can't is passed
    over."""
    found = []
    for _kind, data in chunks(icns):
        size = png_size(data)
        if size is not None:
            found.append((size[0] * size[1], data))
    for _area, data in sorted(found, key=lambda item: -item[0]):
        try:
            return data, decode_png(data)
        except ValueError:
            continue
    raise ValueError("no PNG picture in the icns")


def build_icns(entries: list[tuple[str, bytes]]) -> bytes:
    """An .icns of ``(type, PNG)`` entries, in their order."""
    body = b"".join(kind.encode("ascii") + struct.pack(">I", 8 + len(data)) + data for kind, data in entries)
    return b"icns" + struct.pack(">I", 8 + len(body)) + body


# --- PNG -------------------------------------------------------------------

_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}


def _unfilter(kind: int, line: bytearray, prev: bytearray, bpp: int) -> bytearray:
    if kind == 0:
        return line
    n = len(line)
    if kind == 1:
        for i in range(bpp, n):
            line[i] = (line[i] + line[i - bpp]) & 0xFF
    elif kind == 2:
        return bytearray(map(lambda x, up: (x + up) & 0xFF, line, prev))
    elif kind == 3:
        for i in range(n):
            left = line[i - bpp] if i >= bpp else 0
            line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
    elif kind == 4:
        for i in range(min(bpp, n)):
            line[i] = (line[i] + prev[i]) & 0xFF
        for i in range(bpp, n):
            a, b, c = line[i - bpp], prev[i], prev[i - bpp]
            pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - c - c)
            line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 0xFF
    else:
        raise ValueError(f"PNG filter {kind} is unknown")
    return line


def decode_png(data: bytes) -> Picture:
    """A PNG as RGBA: 8- and 16-bit grey, grey with alpha, RGB and RGBA, and
    8-bit palette pictures, not interlaced; anything else is a ValueError."""
    if not data.startswith(PNG_SIGNATURE):
        raise ValueError("not a PNG")
    at, header, palette, trns, idat = 8, None, b"", b"", []
    while at + 8 <= len(data):
        length = struct.unpack(">I", data[at:at + 4])[0]
        kind = data[at + 4:at + 8]
        body = data[at + 8:at + 8 + length]
        if len(body) != length:
            raise ValueError("PNG cut short")
        if kind == b"IHDR":
            if length < 13:
                raise ValueError("PNG header cut short")
            header = struct.unpack(">IIBBBBB", body[:13])
        elif kind == b"PLTE":
            palette = body
        elif kind == b"tRNS":
            trns = body
        elif kind == b"IDAT":
            idat.append(body)
        elif kind == b"IEND":
            break
        at += 12 + length
    if header is None or not idat:
        raise ValueError("PNG without a picture")
    width, height, depth, color, _method, _filter, interlace = header
    if color not in _CHANNELS or interlace != 0 or depth not in (8, 16) or (color == 3 and depth != 8):
        raise ValueError("PNG of a kind not read here")
    if width <= 0 or height <= 0 or width * height > 4096 * 4096:
        raise ValueError("PNG of an unusual size")
    try:
        raw = zlib.decompress(b"".join(idat))
    except zlib.error as exc:
        raise ValueError("PNG data unreadable") from exc
    channels = _CHANNELS[color]
    step = depth // 8
    bpp = channels * step
    stride = width * bpp
    if len(raw) < height * (stride + 1):
        raise ValueError("PNG cut short")
    out = bytearray(width * height * 4)
    prev = bytearray(stride)
    for y in range(height):
        start = y * (stride + 1)
        line = _unfilter(raw[start], bytearray(raw[start + 1:start + 1 + stride]), prev, bpp)
        prev = line
        samples = line[::2] if step == 2 else line  # 16 bits: the high byte
        row = out[y * width * 4:(y + 1) * width * 4]
        if color == 6:
            row[:] = samples
        elif color == 2:
            row[0::4], row[1::4], row[2::4] = samples[0::3], samples[1::3], samples[2::3]
            row[3::4] = b"\xff" * width
        elif color == 0:
            row[0::4] = row[1::4] = row[2::4] = samples
            row[3::4] = b"\xff" * width
        elif color == 4:
            row[0::4] = row[1::4] = row[2::4] = samples[0::2]
            row[3::4] = samples[1::2]
        else:  # palette
            if not palette:
                raise ValueError("PNG palette missing")
            colors = [palette[i:i + 3] + bytes([trns[i // 3] if i // 3 < len(trns) else 0xFF])
                      for i in range(0, len(palette) - 2, 3)]
            try:
                row[:] = b"".join(colors[index] for index in samples)
            except IndexError as exc:
                raise ValueError("PNG palette index out of range") from exc
        out[y * width * 4:(y + 1) * width * 4] = row
    return Picture(width, height, out)


def _chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)


def encode_png(picture: Picture) -> bytes:
    """``picture`` as an 8-bit RGBA PNG."""
    stride = picture.width * 4
    raw = b"".join(b"\x00" + bytes(picture.pixels[y * stride:(y + 1) * stride]) for y in range(picture.height))
    header = struct.pack(">IIBBBBB", picture.width, picture.height, 8, 6, 0, 0, 0)
    return PNG_SIGNATURE + _chunk(b"IHDR", header) + _chunk(b"IDAT", zlib.compress(raw, 9)) + _chunk(b"IEND", b"")


# --- the badge -------------------------------------------------------------

def _mix(colors: tuple[tuple[int, int, int], ...], t: float) -> tuple[float, float, float]:
    """The gradient through ``colors`` at ``t`` (0 to 1), evenly spaced."""
    t = min(max(t, 0.0), 1.0) * (len(colors) - 1)
    i = min(int(t), len(colors) - 2)
    f = t - i
    a, b = colors[i], colors[i + 1]
    return (a[0] + (b[0] - a[0]) * f, a[1] + (b[1] - a[1]) * f, a[2] + (b[2] - a[2]) * f)


def _over(dst: list[float], color: tuple[float, float, float], alpha: float) -> None:
    """``color`` at ``alpha`` over ``dst`` (r, g, b, a; not premultiplied)."""
    if alpha <= 0:
        return
    out_a = alpha + dst[3] * (1 - alpha)
    if out_a <= 0:
        return
    for c in range(3):
        dst[c] = (color[c] * alpha + dst[c] * dst[3] * (1 - alpha)) / out_a
    dst[3] = out_a


def badge_pixel(x: float, y: float, d: float) -> tuple[float, float, float, float]:
    """The badge's colour and coverage at ``(x, y)`` (the pixel's centre) of a
    disc ``d`` across: a hairline rim, the tile's gradient inside, the cell
    and the three discs on it. Each shape's edge is covered by how far the
    pixel's centre is inside it, so the edges come out smooth."""
    c = d / 2
    dx, dy = x - c, y - c
    dist = math.hypot(dx, dy)
    outer = min(max(c - dist + 0.5, 0.0), 1.0)
    if outer <= 0:
        return (0.0, 0.0, 0.0, 0.0)
    px = [0.0, 0.0, 0.0, 0.0]
    rim = max(d * 0.03, 1.0)
    _over(px, (0.0, 0.0, 0.0), outer * 40 / 255)
    inner = min(max(c - rim - dist + 0.5, 0.0), 1.0)
    if inner > 0:
        # the tile's gradient runs from its top left to its bottom right
        _over(px, _mix(TILE, (x + y) / (2 * d)), inner)
        side = d  # the mark's tile side: its cell fills the disc as it fills the tile
        cell = math.hypot(dx + 0.058 * side, dy + 0.095 * side)
        cover = min(max(CELL_RADIUS * side - math.hypot(dx, dy) + 0.5, 0.0), 1.0) * inner
        if cover > 0:
            _over(px, _mix(CELL, cell / (0.51 * side)), cover)
        for (ox, oy), radius, color in DISCS:
            gap = radius * side - math.hypot(dx - ox * side, dy - oy * side)
            cover = min(max(gap + 0.5, 0.0), 1.0) * inner
            if cover > 0:
                _over(px, color, cover)
    return (px[0], px[1], px[2], px[3])


def badged(base: Picture) -> Picture:
    """``base`` with OpenProgram's badge over its bottom right (magpie
    ``Badged``): a disc 38% of the icon across, its right and bottom edges
    at 91%."""
    size = base.width
    d = size * 38 // 100
    right = size * 91 // 100
    left = right - d
    pixels = bytearray(base.pixels)
    for y in range(d):
        for x in range(d):
            r, g, b, a = badge_pixel(x + 0.5, y + 0.5, d)
            if a <= 0:
                continue
            at = ((left + y) * size + left + x) * 4
            dst = [pixels[at], pixels[at + 1], pixels[at + 2], pixels[at + 3] / 255]
            _over(dst, (r, g, b), a)
            pixels[at:at + 4] = bytes((round(min(max(dst[0], 0), 255)), round(min(max(dst[1], 0), 255)),
                                       round(min(max(dst[2], 0), 255)), round(dst[3] * 255)))
    return Picture(size, base.height, pixels)


# --- the icon --------------------------------------------------------------

def _sips(source: bytes, size: int) -> Optional[bytes]:
    """``source`` (a PNG) scaled to ``size`` pixels square by macOS's
    ``sips``; ``None`` where it can't be."""
    tool = shutil.which("sips") or ("/usr/bin/sips" if Path("/usr/bin/sips").exists() else None)
    if tool is None:
        return None
    with tempfile.TemporaryDirectory(prefix="openprogram-icon-") as folder:
        given, made = Path(folder) / "in.png", Path(folder) / "out.png"
        given.write_bytes(source)
        try:
            subprocess.run([tool, "-s", "format", "png", "-z", str(size), str(size), str(given),
                            "--out", str(made)], capture_output=True, timeout=60, check=True)
            out = made.read_bytes()
        except (OSError, subprocess.SubprocessError):
            return None
    return out if png_size(out) == (size, size) else None


Scaler = Callable[[bytes, int], Optional[bytes]]


def icon(claude_icns: bytes, scale: Optional[Scaler] = None) -> bytes:
    """The launcher's .icns from Claude.app's (magpie ``Icon``): its largest
    picture at 1024 pixels with the badge, then at 512, 256 and 128 scaled
    from that. A ValueError where Claude's icon holds no picture this reads."""
    scale = scale or _sips
    base_png, base = largest_png(claude_icns)
    if (base.width, base.height) != (1024, 1024):
        bigger = scale(base_png, 1024)
        if bigger is not None:
            base = decode_png(bigger)
    if base.width != base.height or base.width not in _TYPES:
        raise ValueError("Claude's icon is of an unusual size")
    big = encode_png(badged(base))
    entries = [(_TYPES[base.width], big)]
    for kind, size in SIZES:
        if size >= base.width:
            continue
        small = scale(big, size)
        if small is not None:
            entries.append((kind, small))
    return build_icns(entries)
