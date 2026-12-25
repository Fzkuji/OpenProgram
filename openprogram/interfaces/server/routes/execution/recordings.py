"""Recording routes — a demonstration recorded on the execution computer.

Endpoints:
  POST /api/recordings                       {purpose, source} → {id, started_at, max_seconds}
  GET  /api/recordings/{id}                  state, elapsed time, step and image counts
  GET  /api/recordings/{id}/events           the same status as a stream, sent again on each change
  POST /api/recordings/{id}/stop             the summary shown in the composer
  POST /api/recordings/{id}/discard          stops and deletes, also one that ended
  POST /api/recordings/{id}/narration        {t, text} → appends a ``say`` event
  POST /api/recordings/{id}/steps            {events, image?} → steps the App's browser reports (source ``browser``)
  GET  /api/recordings/{id}/steps            the step lines and their screenshots, for the card
  GET  /api/recordings/{id}/images/{name}    one screenshot

A recording watches the local screen and input, so only the local owner
on the execution computer can start or read one. The recorder is the
built-in application ``workflow_recording``, reached through the service
it provides; while the application is disabled every route answers 404.
"""
from __future__ import annotations

import asyncio
import base64
import json
import re

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse

from openprogram.host._platform.language import tr

_MAX_IMAGE_BYTES = 4 * 1024 * 1024
_IMAGE = re.compile(r"^\d{4}\.jpg$")
#: A stream with nothing to say still sends a comment this often, so a
#: connection that went away is noticed and closed.
_STREAM_KEEPALIVE_SECONDS = 30.0


def _recorder():
    from openprogram.programs._host import services as _services
    return _services.lookup("workflow_recording")


#: The answer while the workflow recording application is not loaded.
NOT_ENABLED = {"error": "Workflow recording is not enabled.", "reason_code": "workflow_recording_not_enabled"}


def _local_owner(request: Request) -> JSONResponse | None:
    from openprogram.interfaces.server.owner_auth import require_local_owner_request
    from openprogram.operations.self_update.control.projection import ProjectionAccessError
    try:
        require_local_owner_request(request, message="Record on the execution computer.")
    except ProjectionAccessError:
        return JSONResponse({"error": tr("Recording is only available to the local owner on this computer.", "只有这台电脑上的所有者可以录制。")},
                            status_code=403)
    return None


def register(app):
    def missing(_id: str) -> JSONResponse:
        return JSONResponse({"error": tr("Unknown recording.", "没有这段录制。")}, status_code=404)

    @app.post("/api/recordings")
    async def api_recording_start(request: Request):
        if (recording := _recorder()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        try:
            body = await request.json()
        except ValueError:
            body = {}
        purpose = str((body or {}).get("purpose") or "workflow")
        source = str((body or {}).get("source") or "screen")
        try:
            started = await asyncio.to_thread(recording.start, purpose, source)
        except recording.RecordingError as exc:
            live = recording.active()
            return JSONResponse({"error": str(exc), "capability": exc.capability,
                                 **({"active": live.id} if live is not None else {})}, status_code=409)
        return JSONResponse({"id": started.id, "started_at": started.started,
                             "max_seconds": recording.MAX_SECONDS})

    @app.get("/api/recordings/{recording_id}")
    def api_recording_status(recording_id: str, request: Request):
        if (recording := _recorder()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        live = recording.get(recording_id)
        if live is not None:
            return JSONResponse(live.status(), headers={"Cache-Control": "no-store"})
        try:
            directory = recording.directory_of(recording_id)
        except recording.RecordingError:
            return missing(recording_id)
        return JSONResponse({**recording.summary(directory), "state": "finished"},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/recordings/{recording_id}/events")
    async def api_recording_events(recording_id: str, request: Request):
        """The recording's status as server-sent events: one now, and one
        each time it changes (a step, typing begun, the end), so the
        recording bar never asks again on a timer. The stream ends with the
        finished status, or with ``{"state": "missing"}`` for a recording
        that does not exist."""
        if (recording := _recorder()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        from openprogram.host._platform import changes

        loop = asyncio.get_running_loop()
        wake = asyncio.Event()

        def poke(keys: tuple[str, ...]) -> None:
            if not keys or recording_id in keys:
                loop.call_soon_threadsafe(wake.set)

        def current() -> dict:
            live = recording.get(recording_id)
            if live is not None:
                return live.status()
            try:
                directory = recording.directory_of(recording_id)
            except recording.RecordingError:
                return {"state": "missing"}
            return {**recording.summary(directory), "state": "finished"}

        async def stream():
            unsubscribe = changes.subscribe(recording.TOPIC, poke)
            try:
                changed = True
                while True:
                    if changed:
                        wake.clear()
                        status = current()
                        yield f"data: {json.dumps(status, ensure_ascii=False)}\n\n"
                        if status.get("state") in {"finished", "missing"}:
                            return
                    try:
                        await asyncio.wait_for(wake.wait(), _STREAM_KEEPALIVE_SECONDS)
                        changed = True
                    except asyncio.TimeoutError:
                        # Nothing changed: the status is sent again only when it does.
                        yield ": keepalive\n\n"
                        changed = False
            finally:
                unsubscribe()

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.post("/api/recordings/{recording_id}/stop")
    async def api_recording_stop(recording_id: str, request: Request):
        if (recording := _recorder()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        live = recording.get(recording_id)
        if live is not None:
            await asyncio.to_thread(live.finish, "done")
        try:
            directory = recording.directory_of(recording_id)
        except recording.RecordingError:
            return missing(recording_id)
        return JSONResponse(recording.summary(directory))

    @app.post("/api/recordings/{recording_id}/discard")
    async def api_recording_discard(recording_id: str, request: Request):
        if (recording := _recorder()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        try:
            await asyncio.to_thread(recording.discard, recording_id)
        except recording.RecordingError:
            return missing(recording_id)
        return JSONResponse({"ok": True})

    @app.post("/api/recordings/{recording_id}/narration")
    async def api_recording_narration(recording_id: str, request: Request):
        if (recording := _recorder()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        live = recording.get(recording_id)
        if live is None:
            return missing(recording_id)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse({"error": "Expected JSON."}, status_code=400)
        t = body.get("t")
        live.add_narration(int(t) if isinstance(t, (int, float)) else None, str(body.get("text") or ""))
        return JSONResponse({"ok": True})

    @app.post("/api/recordings/{recording_id}/steps")
    async def api_recording_add_steps(recording_id: str, request: Request):
        if (recording := _recorder()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        live = recording.get(recording_id)
        if live is None or live.state != "recording":
            return missing(recording_id)
        try:
            body = await request.json()
            image = base64.b64decode(str(body.get("image") or ""), validate=True)
        except (ValueError, AttributeError):
            return JSONResponse({"error": "Expected JSON."}, status_code=400)
        if len(image) > _MAX_IMAGE_BYTES or not image.startswith(b"\xff\xd8"):
            image = b""
        steps = await asyncio.to_thread(live.add_page_events, body.get("events"), image or None)
        return JSONResponse({"ok": True, "steps": steps})

    @app.get("/api/recordings/{recording_id}/steps")
    def api_recording_steps(recording_id: str, request: Request):
        if (recording := _recorder()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        try:
            directory = recording.directory_of(recording_id)
        except recording.RecordingError:
            return missing(recording_id)
        return JSONResponse({**recording.summary(directory), "rows": recording.step_rows(directory)},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/recordings/{recording_id}/images/{name}")
    def api_recording_image(recording_id: str, name: str, request: Request):
        if (recording := _recorder()) is None:
            return JSONResponse(NOT_ENABLED, status_code=404)
        if (refused := _local_owner(request)) is not None:
            return refused
        if not _IMAGE.match(name):
            return missing(recording_id)
        try:
            directory = recording.directory_of(recording_id)
        except recording.RecordingError:
            return missing(recording_id)
        path = directory / "images" / name
        if not path.is_file():
            return missing(recording_id)
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})
