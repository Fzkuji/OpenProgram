"""POST /api/performance/frames: long animation frames the Web page measured.

The page (``apps/web/lib/performance/frame-watch.ts``) batches frames over 50 ms
and sends them when it is idle; this route puts each into the performance log
(``operations/diagnostics/performance_log``), which takes only the fields and
the forms of ``operations/diagnostics/performance_fields``.
Nothing is answered but 204, and nothing is shown anywhere.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request
from fastapi.responses import Response

MAX_BODY = 64 * 1024
MAX_FRAMES = 50


def _record(frames: list[Any]) -> None:
    """In a thread: the first call imports the diagnostics, which nothing needs at start."""
    from openprogram.operations.diagnostics.performance_fields import frame_fields
    from openprogram.operations.diagnostics.performance_log import record

    for raw in frames:
        fields = frame_fields(raw)
        if fields is not None:
            record("frame", **fields)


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
        await asyncio.to_thread(_record, frames[:MAX_FRAMES])
        return Response(status_code=204)
