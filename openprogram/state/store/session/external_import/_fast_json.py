"""Fast JSON line decoding for external transcript importers."""
from __future__ import annotations

import json
from typing import Any

try:
    import orjson as _orjson
except ImportError:
    _orjson = None


def loads(raw: bytes | bytearray | memoryview | str) -> Any:
    """Parse JSON bytes or str via orjson when installed, falling back to stdlib json."""
    if _orjson is not None:
        try:
            return _orjson.loads(raw)
        except ValueError:
            pass
    if isinstance(raw, (bytes, bytearray, memoryview)):
        return json.loads(bytes(raw).decode("utf-8", errors="replace"))
    return json.loads(raw)
