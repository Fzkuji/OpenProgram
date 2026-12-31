"""Owner-authenticated self-update projections and the update controller's requests."""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import Query, Request
from fastapi.responses import JSONResponse

from openprogram.operations.self_update.control.projection import ProjectionAccessError
from openprogram.operations.self_update.control.projection import list_status
from openprogram.operations.self_update.control.projection import read_evidence
from openprogram.operations.self_update.control.projection import read_status
from openprogram.operations.self_update.store import SelfUpdateStore
from openprogram.operations.self_update.types import ConcurrentUpdateError, SelfUpdateError, UpdateNotFoundError


from openprogram.runtime.permissions.refusal import Refused


def require_owner(request: Request, session_id: str = "") -> None:
    from openprogram.operations.self_update.candidate_source import require_local_owner

    authority = getattr(request.state, "authority", None)
    if not isinstance(authority, dict):
        raise ProjectionAccessError("owner authentication required")
    try:
        require_local_owner(SimpleNamespace(**authority, source="web", session_id=session_id))
    except (ValueError, RuntimeError, Refused):
        raise ProjectionAccessError("owner authentication required") from None


def _response(request, session_id, reader, **kwargs):
    try:
        require_owner(request, session_id)
        result = reader(SelfUpdateStore(), session_id=session_id, **kwargs)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})
    except ProjectionAccessError:
        code, error = 403, "self-update access denied"
    except UpdateNotFoundError:
        code, error = 404, "self-update not found"
    except ConcurrentUpdateError:
        code, error = 503, "self-update snapshot temporarily unavailable"
    except (SelfUpdateError, OSError, ValueError, KeyError, TypeError):
        code, error = 409, "self-update state is invalid or inconsistent"
    return JSONResponse({"error": error}, status_code=code, headers={"Cache-Control": "no-store"})


def register(app):
    @app.post("/api/self-updates/{update_id}/dispatch")
    def api_self_update_dispatch(request: Request, update_id: str):
        """Start the verifier of an update in its trial, in this worker."""
        headers = {"Cache-Control": "no-store"}
        try:
            require_owner(request)
        except ProjectionAccessError:
            return JSONResponse({"reason": "owner_mismatch"}, status_code=403, headers=headers)
        from openprogram.operations.self_update.control.recovery import dispatch_hot_update
        try:
            dispatched = dispatch_hot_update(update_id)
        except (SelfUpdateError, ValueError):
            return JSONResponse({"reason": "nothing_to_dispatch"}, status_code=409, headers=headers)
        return JSONResponse({"dispatched": dispatched}, status_code=200 if dispatched else 409, headers=headers)

    @app.post("/api/self-updates/{update_id}/turn-check")
    def api_self_update_turn_check(request: Request, update_id: str):
        """Run one real Agent turn on this version for the switch controller."""
        headers = {"Cache-Control": "no-store"}
        try:
            require_owner(request)
        except ProjectionAccessError:
            return JSONResponse({"reason": "owner_mismatch"}, status_code=403, headers=headers)
        from openprogram.operations.self_update.control.turn_check import run_turn_check
        try:
            return JSONResponse(run_turn_check(update_id), headers=headers)
        except (SelfUpdateError, ValueError) as exc:
            return JSONResponse({"reason": "not_verifying", "error": str(exc)[:500]}, status_code=409, headers=headers)

    @app.get("/api/self-updates/{update_id}/evidence")
    def api_self_update_evidence(request: Request, update_id: str,
                                session_id: str = Query(min_length=1, max_length=256),
                                evidence_id: str = Query(min_length=1, max_length=256)):
        return _response(request, session_id, read_evidence, update_id=update_id, evidence_id=evidence_id)

    @app.get("/api/self-updates")
    def api_self_updates(request: Request, session_id: str = Query(min_length=1, max_length=256),
                         limit: int = Query(20, ge=1, le=50), cursor: str | None = Query(None, max_length=2048)):
        return _response(request, session_id, list_status, limit=limit, cursor=cursor)

    @app.get("/api/self-updates/{update_id}")
    def api_self_update(request: Request, update_id: str, session_id: str = Query(min_length=1, max_length=256)):
        return _response(request, session_id, read_status, update_id=update_id)
