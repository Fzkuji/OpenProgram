"""POST /api/performance/frames: long animation frames the Web page measured.

The page (``apps/web/lib/performance/frame-watch.ts``) batches frames over 50 ms
and sends them when it is idle; this route copies each, with its fields
bounded, into the performance log (``operations/diagnostics/performance_log``).
Nothing is answered but 204, and nothing is shown anywhere.
"""
from __future__ import annotations

from typing import Any

from fastapi import Request
from fastapi.responses import Response

MAX_BODY = 64 * 1024
MAX_FRAMES = 50
MAX_SCRIPTS = 5
_TEXT = 300


def _text(value: Any) -> str:
    return value[:_TEXT] if isinstance(value, str) else ""


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value != value or value in (float("inf"), float("-inf")):
        return None
    return round(float(value), 1)


def _script(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    script = {
        "url": _text(raw.get("url")),
        "fn": _text(raw.get("fn")),
        "pos": _number(raw.get("pos")),
        "invoker": _text(raw.get("invoker")),
        "type": _text(raw.get("type")),
        "ms": _number(raw.get("ms")),
    }
    return {key: value for key, value in script.items() if value not in ("", None)}


def frame_fields(raw: Any) -> dict[str, Any] | None:
    """One frame as it is logged, or None when it is not one."""
    if not isinstance(raw, dict):
        return None
    ms = _number(raw.get("ms"))
    if ms is None:
        return None
    fields: dict[str, Any] = {"ms": ms, "route": _text(raw.get("route")) or "/",
                              "entry": _text(raw.get("entry")) or "long-animation-frame"}
    for key in ("blocking", "render", "style"):
        value = _number(raw.get(key))
        if value is not None:
            fields[key] = value
    at = _number(raw.get("at"))
    if at is not None:
        fields["at"] = at
    scripts = raw.get("scripts")
    if isinstance(scripts, list):
        kept = [script for script in map(_script, scripts[:MAX_SCRIPTS]) if script]
        if kept:
            fields["scripts"] = kept
    return fields


def register(app) -> None:
    @app.post("/api/performance/frames", include_in_schema=False)
    async def _performance_frames(request: Request) -> Response:
        if int(request.headers.get("content-length") or 0) > MAX_BODY:
            return Response(status_code=413)
        body = await request.body()
        if len(body) > MAX_BODY:
            return Response(status_code=413)
        import json

        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            return Response(status_code=400)
        frames = payload.get("frames") if isinstance(payload, dict) else None
        if not isinstance(frames, list):
            return Response(status_code=400)
        from openprogram.operations.diagnostics.performance_log import record

        for raw in frames[:MAX_FRAMES]:
            fields = frame_fields(raw)
            if fields is not None:
                record("frame", **fields)
        return Response(status_code=204)
