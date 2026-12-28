"""Images and other media of a message, kept so later requests send them again.

A turn sends a tool result's screenshot, or a person's pasted picture, as an
image block. History keeps the node's text, and the media here: each block's
bytes once, named by their content, among the conversation's ``files/``
(``held.py``), and the node records where each one sat in the message
(``metadata.media``: ``[{"sha", "mime", "index", "path"}]``; the record stores
the path without the conversation's folder).
Rendering (``runtime.context.session_dag.media_content``) puts the blocks
back where they were, so the next turn's request
starts with the bytes the turn sent (Codex and Claude Code keep images in
history the same way; compaction leaves them out of what it summarizes).
"""
from __future__ import annotations

import base64
import binascii
import mimetypes
import os
from pathlib import Path
from typing import Any, Iterable

from openprogram.state.store.record.database import StoreError

DIRNAME = "files"

_EXTENSIONS = {"image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif",
               "image/webp": ".webp", "audio/wav": ".wav", "audio/mpeg": ".mp3",
               "video/mp4": ".mp4", "application/pdf": ".pdf"}


def _extension(mime: str) -> str:
    return _EXTENSIONS.get(mime) or mimetypes.guess_extension(mime or "") or ".bin"


def kept_path(record: dict, session_dir: str | os.PathLike) -> Path:
    """Where a kept block's bytes live in ``session_dir``."""
    return Path(session_dir) / DIRNAME / f"{record['sha']}{_extension(str(record.get('mime') or ''))}"


def _matches_magic(raw: bytes, mime: str) -> bool:
    """Validate file signature bytes for known image and PDF MIME types."""
    norm = (mime or "").partition(";")[0].strip().lower()
    if norm == "application/pdf":
        return raw.startswith(b"%PDF-")
    if norm == "image/png":
        return raw.startswith(b"\x89PNG\r\n\x1a\n")
    if norm == "image/jpeg":
        return raw.startswith(b"\xff\xd8\xff")
    if norm == "image/gif":
        return raw.startswith((b"GIF87a", b"GIF89a"))
    if norm == "image/webp":
        return len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP"
    return True


def save(session_dir: str | os.PathLike | None, data_b64: str, mime: str) -> dict | None:
    """Keep one block's bytes in the ``files/`` of ``session_dir`` and return its record
    ``{"sha", "mime", "path"}``, or None when they cannot be kept."""
    if not session_dir or not isinstance(data_b64, str) or not data_b64:
        return None
    try:
        raw = base64.b64decode(data_b64, validate=False)
    except (binascii.Error, ValueError):
        return None
    if not raw or not _matches_magic(raw, mime):
        return None
    from .held import hold      # it opens a record, which a reader of a request does not need
    try:
        stem = "document" if mime == "application/pdf" else "picture"
        path = hold(session_dir, raw, name=f"{stem}{_extension(mime)}", type=mime, attached=True)
    except (OSError, StoreError):
        return None
    return {"sha": path.stem, "mime": mime, "path": str(path)}


def records_for_blocks(session_dir: Any, blocks: Iterable[Any]) -> list[dict]:
    """``metadata.media`` for a message's content blocks: every block with
    bytes (an image, audio, video or document), at its index in ``blocks``."""
    records: list[dict] = []
    for index, block in enumerate(blocks or ()):
        data = getattr(block, "data", None)
        mime = getattr(block, "mime_type", None)
        if not isinstance(data, str) or not isinstance(mime, str):
            continue
        saved = save(session_dir, data, mime)
        if saved is not None:
            entry = {**saved, "index": index}
            fname = getattr(block, "filename", None) or getattr(block, "title", None)
            if isinstance(fname, str) and fname.strip():
                entry["filename"] = fname.strip()
            records.append(entry)
    return records


def records_for_attachments(session_dir: Any, attachments: Iterable[Any], first_index: int) -> list[dict]:
    """``metadata.media`` for a person's message: its image and PDF document
    attachments, in the order the turn puts them after the text, from
    ``first_index``."""
    records: list[dict] = []
    index = first_index
    for attachment in attachments or ():
        if not isinstance(attachment, dict):
            continue
        kind = attachment.get("type")
        if kind == "image":
            saved = save(session_dir, attachment.get("data") or "",
                         attachment.get("media_type") or "image/png")
            if saved is not None:
                records.append({**saved, "index": index})
            index += 1
        elif kind == "document" and (attachment.get("media_type") or "").partition(";")[0].strip().lower() == "application/pdf":
            saved = save(session_dir, attachment.get("data") or "", "application/pdf")
            if saved is not None:
                entry = {**saved, "index": index}
                fname = attachment.get("filename") or attachment.get("title")
                if isinstance(fname, str) and fname.strip():
                    entry["filename"] = fname.strip()
                records.append(entry)
            index += 1
    return records


def attachments_from_records(records: Any, session_dir: Any = None) -> list[dict]:
    """A kept message's images and PDF documents as the attachments a turn
    sends, in order: what a retry of that message sends again. A record whose
    file is gone is left out."""
    attachments: list[dict] = []
    for record in sorted((r for r in records or () if isinstance(r, dict)),
                         key=lambda r: r.get("index") if isinstance(r.get("index"), int) else 0):
        mime = str(record.get("mime") or "").partition(";")[0].strip().lower()
        if mime.startswith("image/"):
            data = load(record, session_dir)
            if data is not None:
                attachments.append({"type": "image", "data": data, "media_type": mime})
        elif mime == "application/pdf":
            data = load(record, session_dir)
            if data is not None:
                entry: dict[str, Any] = {"type": "document", "data": data, "media_type": mime}
                fname = record.get("filename")
                if isinstance(fname, str) and fname.strip():
                    entry["filename"] = fname.strip()
                attachments.append(entry)
    return attachments


def load(record: dict, session_dir: Any = None) -> str | None:
    """The base64 data of a kept block, or None when its file is gone."""
    if not isinstance(record, dict) or not isinstance(record.get("sha"), str):
        return None
    candidates = []
    if session_dir:
        candidates.append(kept_path(record, session_dir))
    if isinstance(record.get("path"), str):
        candidates.append(Path(record["path"]))
    for path in candidates:
        try:
            return base64.b64encode(path.read_bytes()).decode("ascii")
        except OSError:
            continue
    return None


__all__ = ["DIRNAME", "attachments_from_records", "kept_path", "load", "records_for_attachments",
           "records_for_blocks", "save"]
