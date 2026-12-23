"""Reading the lines of other programs' conversation files."""
from __future__ import annotations

from typing import Any

from openprogram.host._platform import json_codec


def loads(raw: bytes | bytearray | memoryview | str) -> Any:
    """The value of a JSON text whose bytes may not all be UTF-8."""
    return json_codec.loads(raw, errors="replace")
