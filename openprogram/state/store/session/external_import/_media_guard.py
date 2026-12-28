"""Shared security and labeling helpers for external session media and documents.

External transcripts (Antigravity, Claude Code, Codex, Hermes, DeepSeek Harness)
can reference local files, inline payloads, or non-image attachments. Every local
file read must go through :func:`read_guarded_media` (or :func:`is_path_within`)
so paths are strictly contained within canonical allowed roots, capped in size
before reading into memory, and verified against strict magic-byte signatures.
"""
from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

from openprogram.host._platform.filesystem import file_uri_path

#: Default per-attachment byte cap before loading into memory (8 MiB).
DEFAULT_MAX_MEDIA_BYTES = 8 << 20
_READ_CHUNK_BYTES = 64 << 10
_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp"})
_MIME_ALIASES = {
    "image/jpg": "image/jpeg",
    "image/x-png": "image/png",
    "image/x-ms-bmp": "image/bmp",
    "audio/x-wav": "audio/wav",
    "audio/mp3": "audio/mpeg",
    "video/x-m4v": "video/mp4",
}
_DOCUMENT_NAME_KEYS = ("title", "filename", "file_name", "name")


def normalize_mime(raw: Any) -> str:
    """Normalize a MIME header/field value (lowercase, strip parameters, apply aliases)."""
    text = str(raw or "").split(";", 1)[0].strip().lower()
    return _MIME_ALIASES.get(text, text)


def _mime_from(mime_or_item: Any) -> str:
    if isinstance(mime_or_item, dict):
        for key in ("mime_type", "mimeType", "media_type", "content_type"):
            value = mime_or_item.get(key)
            if value:
                return normalize_mime(value)
        return ""
    return normalize_mime(mime_or_item)


def media_label(mime_or_item: Any) -> str:
    """Placeholder label for an attachment, ensuring non-images are never labeled ``[image]``."""
    mime = _mime_from(mime_or_item)
    if mime == "application/pdf":
        return "[pdf]"
    if mime == "image" or mime.startswith("image/"):
        return "[image]"
    if mime == "video" or mime.startswith("video/"):
        return "[video]"
    if mime == "audio" or mime.startswith("audio/"):
        return "[audio]"
    return "[file]"


def document_label(block: dict[str, Any]) -> str:
    """Placeholder label for a document/PDF/file block, preserving its display name."""
    name = ""
    for holder in (block, block.get("source") if isinstance(block.get("source"), dict) else None):
        if not isinstance(holder, dict):
            continue
        for key in _DOCUMENT_NAME_KEYS:
            value = holder.get(key)
            if isinstance(value, str) and value.strip():
                name = value.strip()
                break
        if name:
            break
    return f"[document: {name}]" if name else "[document]"


def detect_media_mime(head: bytes) -> Optional[str]:
    """Identify a supported binary media/document MIME type solely from magic bytes."""
    if len(head) >= 8 and head[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(head) >= 3 and head[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if len(head) >= 6 and head[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 2 and head[:2] == b"BM":
        return "image/bmp"
    if len(head) >= 5 and head[:5] == b"%PDF-":
        return "application/pdf"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"M4A ", b"M4B ", b"M4P "):
            return "audio/mp4"
        return "video/mp4"
    if len(head) >= 4 and head[:4] == b"\x1a\x45\xdf\xa3":
        return "video/webm"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if len(head) >= 3 and head[:3] == b"ID3":
        return "audio/mpeg"
    if len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0:
        return "audio/mpeg"
    if len(head) >= 4 and head[:4] == b"OggS":
        return "audio/ogg"
    if len(head) >= 4 and head[:4] == b"fLaC":
        return "audio/flac"
    return None


def _local_path_from_uri(uri: Any) -> Optional[Path]:
    """Convert a local absolute path or ``file://`` URI string to a ``Path``; reject everything else."""
    raw = str(uri or "").strip()
    if not raw or "\x00" in raw:
        return None
    if raw.startswith("file://"):
        parsed = urlsplit(raw)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return None
        local = file_uri_path(raw)
        if not local:
            local = unquote(parsed.path)
        raw = local
        if not raw or "\x00" in raw:
            return None
    elif "://" in raw or raw.startswith(("data:", "blob:", "about:")):
        return None
    path = Path(raw)
    if not path.is_absolute():
        return None
    return path


def is_path_within(path: Any, allowed_roots: Sequence[str | Path]) -> Optional[Path]:
    """Return the canonical ``Path`` if ``path`` resolves strictly inside ``allowed_roots``."""
    if not allowed_roots:
        return None
    candidate = path if isinstance(path, Path) else _local_path_from_uri(path)
    if candidate is None or not candidate.is_absolute():
        return None
    raw_str = str(candidate)
    if "\x00" in raw_str:
        return None
    try:
        real_target = os.path.realpath(raw_str)
    except (OSError, ValueError):
        return None
    for root in allowed_roots:
        root_str = str(root or "").strip()
        if not root_str or "\x00" in root_str:
            continue
        try:
            real_root = os.path.realpath(root_str)
            if os.path.commonpath([real_root, real_target]) == real_root and real_target != real_root:
                return Path(real_target)
        except (OSError, ValueError):
            continue
    return None


def _family_of(mime: str) -> str:
    if mime == "application/pdf":
        return "pdf"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    return "file"


def read_guarded_media(
    uri: Any,
    *,
    allowed_roots: Sequence[str | Path],
    declared_mime: str = "",
    max_bytes: int = DEFAULT_MAX_MEDIA_BYTES,
    allowed_families: frozenset[str] = frozenset({"image"}),
) -> tuple[bytes, str, str]:
    """Safely read a local attachment inside ``allowed_roots`` with size and magic-byte checks.

    Returns ``(raw_bytes, verified_mime, label)``. On any policy rejection (path outside
    ``allowed_roots``, symlink escape, non-regular file, size cap exceeded, MIME mismatch,
    or disallowed family), returns ``(b"", "", label)`` without leaking file bytes.
    """
    declared = normalize_mime(declared_mime)
    declared_label = media_label(declared)
    if declared and _family_of(declared) not in allowed_families:
        return b"", "", declared_label

    real_target = is_path_within(uri, allowed_roots)
    if real_target is None:
        return b"", "", declared_label

    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    fd = -1
    try:
        fd = os.open(real_target, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > max_bytes:
            return b"", "", declared_label
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(_READ_CHUNK_BYTES, max_bytes + 1 - total))
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                return b"", "", declared_label
            chunks.append(chunk)
    except OSError:
        return b"", "", declared_label
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass

    data = b"".join(chunks)
    if not data:
        return b"", "", declared_label
    detected = detect_media_mime(data[:32])
    if detected is None:
        return b"", "", "[file]"
    if declared and detected != declared:
        return b"", "", "[file]"
    if _family_of(detected) not in allowed_families:
        return b"", "", media_label(detected)
    return data, detected, media_label(detected)


def is_valid_image_bytes(data: bytes, declared_mime: str = "") -> Optional[str]:
    """Return verified raster image MIME type when ``data`` matches magic bytes, else ``None``."""
    detected = detect_media_mime(data[:32])
    if detected not in _IMAGE_MIMES:
        return None
    declared = normalize_mime(declared_mime)
    if declared and declared != detected:
        return None
    return detected
