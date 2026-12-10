"""Length-prefixed UTF-8 JSON framing for multiplexed PTC stdio RPC."""
from __future__ import annotations

import json
import os
import struct
from typing import Any

MAX_FRAME_BYTES = 2 * 1024 * 1024
MAX_OPS = 100
MAX_BATCH_CONCURRENCY = 8
MAX_OUTPUT_BYTES = 256 * 1024

_HEADER = struct.Struct("!I")


def encode_frame(payload: dict[str, Any], *, max_bytes: int = MAX_FRAME_BYTES) -> bytes:
    """Serialize *payload* into a length-prefixed JSON frame."""
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    if len(body) > max_bytes:
        raise ValueError(f"PTC frame exceeds {max_bytes} bytes ({len(body)} bytes)")
    return _HEADER.pack(len(body)) + body


def read_frame_fd(fd: int, *, max_bytes: int = MAX_FRAME_BYTES) -> dict[str, Any] | None:
    """Read one length-prefixed JSON frame from binary file descriptor *fd*, or None on EOF."""
    header = _read_exact_fd(fd, _HEADER.size)
    if not header:
        return None
    if len(header) < _HEADER.size:
        raise EOFError("truncated PTC frame header")
    (length,) = _HEADER.unpack(header)
    if length > max_bytes:
        raise ValueError(f"PTC frame length {length} exceeds {max_bytes}")
    body = _read_exact_fd(fd, length)
    if len(body) < length:
        raise EOFError("truncated PTC frame body")
    obj = json.loads(body.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("PTC frame must decode to a JSON object")
    return obj


def write_frame_fd(fd: int, payload: dict[str, Any], *, max_bytes: int = MAX_FRAME_BYTES) -> None:
    """Write one complete length-prefixed JSON frame to file descriptor *fd*."""
    wire = encode_frame(payload, max_bytes=max_bytes)
    view = memoryview(wire)
    sent = 0
    while sent < len(wire):
        written = os.write(fd, view[sent:])
        if written <= 0:
            raise OSError("short write on PTC pipe")
        sent += written


def _read_exact_fd(fd: int, n: int) -> bytes:
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        chunk = os.read(fd, remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)
