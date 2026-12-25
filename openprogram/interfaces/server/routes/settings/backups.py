"""Settings > Backup, and the diagnostic file of a problem report.

Endpoints, all for the owner alone:
  GET    /api/backups                    the archives, the schedule, the backup being made and how
                                         the last backup and the last restore ended
  POST   /api/backups                    {include_credentials} → a new archive, once it is made
  POST   /api/backups/cancel             ends the backup being made
  POST   /api/backups/upload             body = an archive from elsewhere → kept among them
  GET    /api/backups/{name}/download    the archive
  POST   /api/backups/{name}/restore     restored by the worker that replaces this one
  DELETE /api/backups/{name}             the archive is deleted
  GET    /api/diagnostics/report         what a problem report names, and where it is written
  GET    /api/diagnostics/bundle         the zip of ``openprogram diagnostics``

The work is in :mod:`openprogram.operations.backup_requests` and
:mod:`openprogram.operations.diagnostics.bundle`.
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
import tarfile
import tempfile

from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import BaseModel

from openprogram.host._platform.language import said, tr
from openprogram.host._platform.lean_imports import on_use
from openprogram.interfaces.server.routes.self_updates import require_owner
from openprogram.operations.self_update.control.projection import ProjectionAccessError

backup_requests = on_use("openprogram.operations.backup_requests")

_log = logging.getLogger(__name__)
_HEADERS = {"Cache-Control": "no-store"}
_STATUS = {"not_found": 404, "busy": 409, "cancelled": 409, "unreadable": 422, "disk_full": 507}


class CreateBackup(BaseModel):
    include_credentials: bool = False


def _refusal(status: int, error: str, code: str = "") -> JSONResponse:
    return JSONResponse({"error": error, **({"code": code} if code else {})}, status_code=status, headers=_HEADERS)


def _not_owner(request: Request) -> JSONResponse | None:
    try:
        require_owner(request)
    except ProjectionAccessError:
        return _refusal(403, tr("Only the owner can do this.", "只有所有者可以执行这个操作。"), "forbidden")
    return None


def _failure(exc: Exception) -> JSONResponse:
    from openprogram.operations.backup import RestoreBusyError

    if isinstance(exc, backup_requests.BackupError):
        return _refusal(_STATUS.get(exc.code, 500), said(exc), exc.code)
    if isinstance(exc, RestoreBusyError):
        return _refusal(409, tr("Another backup or restore is running.", "正在进行另一次备份或恢复。"), "busy")
    _log.warning("a backup request failed", exc_info=exc)
    return _refusal(500, f"{type(exc).__name__}: {exc}")


def _upload_file() -> tuple[int, Path]:
    """An open file for an archive that arrives. In the backups directory, so keeping it is a rename; the suffix
    keeps it out of the list."""
    from openprogram.operations.backup import backups_dir

    descriptor, name = tempfile.mkstemp(prefix=".upload-", suffix=".part", dir=backups_dir())
    return descriptor, Path(name)


def _failures() -> tuple[type[Exception], ...]:
    return (backup_requests.BackupError, RuntimeError, OSError, tarfile.TarError)


def register(app):
    @app.get("/api/backups")
    def api_backups(request: Request):
        if (refused := _not_owner(request)) is not None:
            return refused
        from openprogram.state.paths import get_state_dir
        from openprogram.state.settings import setting_value

        # Looked at before the outcome: a backup that ends in between is in the list, not still being made.
        running = backup_requests.running()
        folder_error = None
        try:
            backups = backup_requests.list_backups()
        except OSError as exc:
            backups, folder_error = [], str(backup_requests.explain(exc))
        return JSONResponse({
            "backups": backups,
            "directory": str(get_state_dir() / "backups"),
            "folder_error": folder_error,
            "running": running,
            "last_backup": backup_requests.last_backup(),
            "automatic": setting_value(backup_requests.SCHEDULE_SETTING),
            "automatic_kept": backup_requests.AUTOMATIC_KEPT,
            "pending_restore": backup_requests.pending_restore(),
            "last_restore": backup_requests.last_restore(),
        }, headers=_HEADERS)

    # Sync (``def``): it waits for the process that makes the archive, for minutes; FastAPI runs it in its
    # thread pool.
    @app.post("/api/backups")
    def api_backup_create(request: Request, body: CreateBackup):
        if (refused := _not_owner(request)) is not None:
            return refused
        try:
            return JSONResponse(backup_requests.create(include_credentials=body.include_credentials), headers=_HEADERS)
        except _failures() as exc:
            return _failure(exc)

    @app.post("/api/backups/cancel")
    def api_backup_cancel(request: Request):
        if (refused := _not_owner(request)) is not None:
            return refused
        return JSONResponse({"cancelled": backup_requests.cancel()}, headers=_HEADERS)

    @app.post("/api/backups/upload")
    async def api_backup_upload(request: Request):
        if (refused := await asyncio.to_thread(_not_owner, request)) is not None:
            return refused
        descriptor, temporary = await asyncio.to_thread(_upload_file)
        try:
            with os.fdopen(descriptor, "wb") as target:
                async for chunk in request.stream():
                    await asyncio.to_thread(target.write, chunk)
            return JSONResponse(await asyncio.to_thread(backup_requests.adopt_upload, temporary), headers=_HEADERS)
        except _failures() as exc:
            return _failure(exc)
        finally:
            await asyncio.to_thread(temporary.unlink, missing_ok=True)

    @app.get("/api/backups/{name}/download")
    def api_backup_download(request: Request, name: str):
        if (refused := _not_owner(request)) is not None:
            return refused
        try:
            path = backup_requests.archive_path(name)
        except backup_requests.BackupError as exc:
            return _failure(exc)
        return FileResponse(path, media_type="application/gzip", filename=path.name, headers=_HEADERS)

    @app.post("/api/backups/{name}/restore")
    def api_backup_restore(request: Request, name: str):
        if (refused := _not_owner(request)) is not None:
            return refused
        try:
            request_id = backup_requests.request_restore(name)
        except _failures() as exc:
            return _failure(exc)
        try:
            backup_requests.restart_worker_soon()
        except Exception as exc:  # noqa: BLE001 - nothing may be left for a worker that starts later
            backup_requests.withdraw_restore()
            return _failure(exc)
        return JSONResponse({"id": request_id}, status_code=202, headers=_HEADERS)

    @app.delete("/api/backups/{name}")
    def api_backup_delete(request: Request, name: str):
        if (refused := _not_owner(request)) is not None:
            return refused
        try:
            backup_requests.archive_path(name).unlink()
        except _failures() as exc:
            return _failure(exc)
        return JSONResponse({"ok": True}, headers=_HEADERS)

    @app.get("/api/diagnostics/report")
    def api_diagnostics_report(request: Request):
        if (refused := _not_owner(request)) is not None:
            return refused
        from openprogram.operations.diagnostics import bundle

        return JSONResponse(bundle.report_facts(), headers=_HEADERS)

    @app.get("/api/diagnostics/bundle")
    def api_diagnostics_bundle(request: Request):
        if (refused := _not_owner(request)) is not None:
            return refused
        from openprogram.operations.diagnostics import bundle

        try:
            with tempfile.TemporaryDirectory(prefix="openprogram-diagnostics-") as folder:
                target = Path(folder) / "diagnostics.zip"
                bundle.build_bundle(target)
                content = target.read_bytes()
        except Exception as exc:  # noqa: BLE001 - the report can still be written without the file
            return _failure(exc)
        return Response(content, media_type="application/zip", headers={
            **_HEADERS, "Content-Disposition": f'attachment; filename="{bundle.default_name()}"'})
