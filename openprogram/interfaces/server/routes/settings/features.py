"""Settings > Features: what this computer downloads only when asked.

``GET /api/features`` lists the features and the user's own browsers found
here; ``POST /api/features/{id}/install`` starts a download,
``POST /api/features/{id}/cancel`` stops it and
``POST /api/features/{id}/uninstall`` deletes the feature again. The state and
the downloads live in :mod:`openprogram.interfaces.server.optional_features`.
"""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.server.routes.self_updates import require_owner
from openprogram.operations.self_update.control.projection import ProjectionAccessError

_HEADERS = {"Cache-Control": "no-store"}


def _refusal(status: int, error: str) -> JSONResponse:
    return JSONResponse({"error": error}, status_code=status, headers=_HEADERS)


def register(app):
    from openprogram.interfaces.server import optional_features as features

    @app.get("/api/features")
    def api_features():
        return JSONResponse(features.report(), headers=_HEADERS)

    def change(request: Request, identifier: str, act) -> JSONResponse:
        try:
            require_owner(request)
        except ProjectionAccessError:
            return _refusal(403, tr("Only the owner can change what this computer downloads.", "只有所有者可以更改这台电脑下载的内容。"))
        try:
            act(identifier)
        except features.UnknownFeature:
            return _refusal(404, tr("No such feature.", "没有这项功能。"))
        except (features.NotRemovable, RuntimeError) as exc:
            return _refusal(409, said(exc))
        return JSONResponse(features.report(), headers=_HEADERS)

    @app.post("/api/features/{identifier}/install")
    def api_feature_install(request: Request, identifier: str):
        return change(request, identifier, features.install)

    @app.post("/api/features/{identifier}/cancel")
    def api_feature_cancel(request: Request, identifier: str):
        return change(request, identifier, features.cancel)

    @app.post("/api/features/{identifier}/uninstall")
    def api_feature_uninstall(request: Request, identifier: str):
        return change(request, identifier, features.uninstall)
