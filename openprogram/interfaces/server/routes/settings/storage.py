"""Settings > Storage: what uses the disk, and clearing what may go.

Endpoints, all for the owner alone:
  GET   /api/storage                    the last sizes, the disk, and the measurement or clearing that goes on
  GET   /api/storage/disk               the free space, and whether it is low
  POST  /api/storage/measure            the sizes are measured again, in a process of their own
  POST  /api/storage/measure/cancel     ends that
  GET   /api/storage/conversations      the conversations by size, from ``offset``, at most ``limit``
  GET   /api/storage/recordings         the recorded tasks, newest first; with ``unused`` those no conversation shows
  POST  /api/storage/recordings/{id}/delete   one of them is deleted
  POST  /api/storage/update-copies/{name}/delete   one copy of the data made before an update is deleted
  POST  /api/storage/{name}/clear       one category is cleared, once that is done

The work is in :mod:`openprogram.operations.storage`.
"""
from __future__ import annotations

import logging

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import tr
from openprogram.host._platform.lean_imports import on_use
from openprogram.interfaces.server.routes.self_updates import require_owner
from openprogram.operations.self_update.control.projection import ProjectionAccessError

report = on_use("openprogram.operations.storage.report")
free_space = on_use("openprogram.state.free_space")
clearing = on_use("openprogram.operations.storage.clearing")
update_copies = on_use("openprogram.operations.storage.update_copies")
recordings = on_use("openprogram.operations.storage.recordings")

_log = logging.getLogger(__name__)
_HEADERS = {"Cache-Control": "no-store"}
_STATUS = {"not_clearable": 404, "busy": 409, "in_use": 409}


def _refusal(status: int, error: str, code: str) -> JSONResponse:
    return JSONResponse({"error": error, "code": code}, status_code=status, headers=_HEADERS)


def _not_owner(request: Request) -> JSONResponse | None:
    try:
        require_owner(request)
    except ProjectionAccessError:
        return _refusal(403, tr("Only the owner can do this.", "只有所有者可以执行这个操作。"), "forbidden")
    return None


def _recorder():
    from openprogram.programs._host import services

    return services.lookup("workflow_recording")


def _is_recorded_now(id: str) -> bool:
    live = recorder.get(id) if (recorder := _recorder()) is not None else None
    return live is not None and live.state != "finished"


def register(app) -> None:
    @app.get("/api/storage")
    def api_storage(request: Request):
        if (refused := _not_owner(request)) is not None:
            return refused
        return JSONResponse(report.view(), headers=_HEADERS)

    @app.get("/api/storage/disk")
    def api_storage_disk(request: Request):
        if (refused := _not_owner(request)) is not None:
            return refused
        return JSONResponse(free_space.free_space() or {}, headers=_HEADERS)

    @app.post("/api/storage/measure")
    def api_storage_measure(request: Request):
        if (refused := _not_owner(request)) is not None:
            return refused
        return JSONResponse({"started": report.measure_soon()}, headers=_HEADERS)

    @app.post("/api/storage/measure/cancel")
    def api_storage_measure_cancel(request: Request):
        if (refused := _not_owner(request)) is not None:
            return refused
        return JSONResponse({"cancelled": report.cancel()}, headers=_HEADERS)

    @app.get("/api/storage/conversations")
    def api_storage_conversations(request: Request, offset: int = 0, limit: int = 20):
        if (refused := _not_owner(request)) is not None:
            return refused
        return JSONResponse(report.conversations(offset=offset, limit=max(1, min(100, limit))), headers=_HEADERS)

    @app.get("/api/storage/recordings")
    def api_storage_recordings(request: Request, unused: bool = False):
        if (refused := _not_owner(request)) is not None:
            return refused
        # ``usable``: a message may name one only while the application that recorded it is enabled.
        return JSONResponse({**recordings.listed(unused=unused, live=_is_recorded_now), "usable": _recorder() is not None},
                            headers=_HEADERS)

    @app.post("/api/storage/recordings/{recording_id}/delete")
    def api_storage_delete_recording(request: Request, recording_id: str):
        if (refused := _not_owner(request)) is not None:
            return refused
        try:
            return JSONResponse(recordings.delete(recording_id, live=_is_recorded_now), headers=_HEADERS)
        except KeyError:
            return _refusal(404, tr("This recording is no longer on this computer.", "这段录制已不在这台电脑上。"), "not_found")
        except recordings.InProgress as error:
            return _refusal(409, str(error), "recording")

    @app.post("/api/storage/update-copies/{name}/delete")
    def api_storage_delete_update_copy(request: Request, name: str):
        if (refused := _not_owner(request)) is not None:
            return refused
        try:
            freed, gone = update_copies.delete(name)
        except KeyError:
            return _refusal(404, tr("This copy is no longer on this computer.", "这份副本已不在这台电脑上。"), "not_found")
        except OSError as error:
            _log.warning("%s was not deleted", name, exc_info=True)
            return _refusal(500, f"{type(error).__name__}: {error}", "failed")
        report.cleared("backups", freed, None)
        return JSONResponse({"freed": freed, "left": int(not gone)}, headers=_HEADERS)

    # Sync (``def``): it lasts as long as the deletion; FastAPI runs it in its thread pool.
    @app.post("/api/storage/{name}/clear")
    def api_storage_clear(request: Request, name: str):
        if (refused := _not_owner(request)) is not None:
            return refused
        try:
            return JSONResponse(clearing.clear(name), headers=_HEADERS)
        except clearing.ClearError as error:
            return _refusal(_STATUS[error.code], str(error), error.code)
        except Exception as error:  # noqa: BLE001 - whoever pressed the button is told why
            _log.warning("%s was not cleared", name, exc_info=True)
            return _refusal(500, f"{type(error).__name__}: {error}", "failed")
