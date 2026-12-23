"""The messages between the host and the interpreter that runs code: one JSON object each.

Over a pipe a message is its length in four bytes and then its text in UTF-8,
over the standard streams it is a line. The host reads what a sandbox wrote,
so it takes no more than ``MAX_FRAME_BYTES`` of it. The other way go the
answers the code waits for. :func:`encode_reply` makes every one of them fit:
an answer that is not sent leaves the code waiting until its time is up.
"""
from __future__ import annotations

import json
import os
import struct
from typing import Any

#: The longest message the host takes from the code.
MAX_FRAME_BYTES = 2 * 1024 * 1024
#: The longest it sends to the code, which may have asked for many long files at once.
MAX_REPLY_BYTES = 32 * 1024 * 1024
MAX_OPS = 100
MAX_BATCH_CONCURRENCY = 8
MAX_OUTPUT_BYTES = 256 * 1024
#: The memory the interpreter, and each program its code starts, may take.
MEMORY_LIMIT_MB = 512

_HEADER = struct.Struct("!I")


def _encode(value: Any) -> bytes:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return text.encode("utf-8", errors="replace")


def encode_reply(message: dict[str, Any], *, max_bytes: int = MAX_REPLY_BYTES) -> bytes:
    """``message`` as JSON in at most ``max_bytes``.

    When it takes more, or holds what JSON has no form for, each of its
    results gets an even share of the room (:func:`_fit`).
    """
    try:
        body = _encode(message)
        if len(body) <= max_bytes:
            return body
    except (TypeError, ValueError, RecursionError):
        pass
    results = message["results"] if "results" in message else [message["result"]]
    fitted = [_fit(result, max_bytes // (len(results) + 1)) for result in results]
    return _encode({**message, **({"results": fitted} if "results" in message else {"result": fitted[0]})})


def _fit(result: dict[str, Any], room: int) -> dict[str, Any]:
    """``result`` if it can be sent in ``room`` bytes, else what of it can: the text, or why there is none."""
    try:
        size = len(_encode(result))
        if size <= room:
            return result
        why = f"the result takes {size} bytes with them, and {room} fit"
    except (TypeError, ValueError, RecursionError) as exc:
        why = f"{type(exc).__name__}: {exc}"
    text_only = {**result, "details": {}, "details_left_out": why[:300]}
    size = len(_encode(text_only))
    if size <= room:
        return text_only
    return {
        "ok": False, "error": "PTC_RESULT_TOO_LONG",
        "message": f"the call was made, but its result takes {size} bytes and {room} fit: ask for fewer at a time",
    }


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


def write_frame_fd(fd: int, message: dict[str, Any]) -> None:
    """Write ``message`` to the pipe ``fd``, made to fit (:func:`encode_reply`)."""
    body = encode_reply(message)
    left = memoryview(_HEADER.pack(len(body)) + body)
    while left:
        written = os.write(fd, left)
        if written <= 0:
            raise OSError("short write on PTC pipe")
        left = left[written:]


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
