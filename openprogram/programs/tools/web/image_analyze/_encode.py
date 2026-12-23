"""Shared image-loading helpers for image_analyze providers.

Each provider has its own wire format (OpenAI wants a ``data:`` URL,
Claude wants ``source.data`` + ``mediaType``, Gemini wants
``inlineData``). They all share the load-bytes-from-path /
sniff-mime-type steps, which live here.
"""

from __future__ import annotations

import base64
from pathlib import Path


def detect_raster_mime(data: bytes) -> str | None:
    """Return the supported raster MIME from file signatures."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith(b"BM"):
        return "image/bmp"
    return None


def read_b64(path: str) -> tuple[str, str]:
    """Return (mime, base64_data) in the size a model sees. Raises for non-existent / unreadable files."""
    from openprogram.host.sandbox import validate_read_path
    violation = validate_read_path(path)
    if violation:
        from openprogram.runtime.permissions import refusal
        raise refusal.sandbox("image_analyze", violation)
    p = Path(path).expanduser()
    if not p.is_absolute():
        p = p.resolve()
    if not p.exists():
        raise FileNotFoundError(f"image not found: {path}")
    from openprogram.models.providers.shared.image_scaling import fit
    image = fit(p.read_bytes())
    return image.mime, base64.b64encode(image.data).decode("ascii")


__all__ = ["detect_raster_mime", "read_b64"]
