"""Settings > Backup: the snapshots of project folders that Rewind restores from.

Endpoints, all for the owner alone:
  GET    /api/project-snapshots        the projects with their space, the setting and its limits
  DELETE /api/project-snapshots/{id}   the snapshots of one project are deleted

The work is in :mod:`openprogram.state.store.snapshot.project_snapshots`.
"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import tr
from openprogram.interfaces.server.routes.settings.backups import _HEADERS, _not_owner, _refusal

SETTING = "execution.file_snapshots"


def register(app):
    # Sync (``def``): the size of a store is read file by file; FastAPI runs it in its thread pool.
    @app.get("/api/project-snapshots")
    def api_project_snapshots(request: Request):
        if (refused := _not_owner(request)) is not None:
            return refused
        from openprogram.state.settings import setting_value
        from openprogram.state.store.snapshot import project_snapshots
        from openprogram.state.store.snapshot.project_snapshots import listing, retention

        projects = project_snapshots.usage()
        return JSONResponse({
            "projects": projects,
            "bytes": sum(row["bytes"] for row in projects),
            "mode": setting_value(SETTING),
            "limits": {"files": listing.MAX_FILES, "bytes": listing.MAX_BYTES,
                       "total_bytes": retention.MAX_TOTAL_BYTES, "days": retention.MAX_AGE_DAYS},
        }, headers=_HEADERS)

    @app.delete("/api/project-snapshots/{id}")
    def api_project_snapshots_delete(request: Request, id: str):
        if (refused := _not_owner(request)) is not None:
            return refused
        from openprogram.state.store.snapshot import project_snapshots

        try:
            deleted = project_snapshots.delete(id)
        except KeyError:
            return _refusal(404, tr("There are no snapshots of this project.", "这个项目没有快照。"), "not_found")
        except project_snapshots.NoSnapshot:
            deleted = False
        except OSError as error:
            return _refusal(500, f"{type(error).__name__}: {error}", "failed")
        if not deleted:
            return _refusal(409, tr("A command or an agent still works in this project. Try again when it has ended.", "仍有命令或 Agent 在这个项目中运行。请在它结束后重试。"), "busy")
        return JSONResponse({"ok": True}, headers=_HEADERS)
