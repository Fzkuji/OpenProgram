"""REST & SSE routes for sandbox persistent volumes, signed HTTP previews, and file watching."""
from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse

from openprogram.operations.sandbox_manager import (
    _resolve_sandbox_path,
    get_sandbox_manager,
)
from openprogram.interfaces.server.rbac import caller_tenant
from openprogram.interfaces.server.routes.execution.sandboxes import (
    _authorize_any,
    _enforce_sandbox_abac,
    _json_body,
)
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_MAX_PREVIEW_BODY_BYTES = 8 * 1024 * 1024
_PREVIEW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
_STRIP_INBOUND_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "authorization",
    "cookie",
    "x-api-key",
    "x-openprogram-preview-token",
    "x-openprogram-token",
})
_STRIP_UPSTREAM_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
    "content-encoding",
    "set-cookie",
})
_SAFE_PREVIEW_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_PREVIEW_SECURITY_HEADERS = {
    "content-security-policy": "sandbox allow-scripts allow-forms",
    "x-content-type-options": "nosniff",
    "x-frame-options": "SAMEORIGIN",
    "referrer-policy": "no-referrer",
}


def _check_region_residency(
    *,
    region: str | None,
    workspace_id: str,
    org_id: str | None,
) -> str | None:
    clean_region = str(region).strip().lower() if isinstance(region, str) and region.strip() else None
    from openprogram.state import org_hierarchy
    from openprogram.state.paths import get_state_dir
    from openprogram.state.relational import configured_relational_dialect

    db_exists = (
        org_hierarchy._DEFAULT_HIERARCHY is not None
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
    )
    if not db_exists:
        return clean_region
    eff = org_hierarchy.get_org_hierarchy_store().resolve_policy(
        org_id=org_id,
        workspace_id=workspace_id,
    )
    allowed = getattr(eff, "allowed_regions", None)
    if allowed is not None:
        allowed_lower = tuple(str(r).strip().lower() for r in allowed)
        if not allowed_lower:
            raise PermissionError("tenant data residency policy permits no regions")
        if clean_region is None:
            pinned = getattr(eff, "data_residency_region", None)
            if pinned and pinned.lower() in allowed_lower:
                return pinned.lower()
            raise PermissionError("region is required by data residency policy")
        if clean_region not in allowed_lower:
            raise PermissionError(
                f"region {clean_region!r} is not in allowed_regions {list(allowed_lower)!r}"
            )
    pinned = getattr(eff, "data_residency_region", None)
    if pinned:
        pinned_low = pinned.strip().lower()
        if clean_region is None:
            return pinned_low
        if clean_region != pinned_low:
            raise PermissionError(
                f"region {clean_region!r} violates data residency policy {pinned_low!r}"
            )
    return clean_region


def _validate_preview_loopback(host: str | None) -> str:
    raw = str(host or "127.0.0.1").strip().lower()
    if raw in {"127.0.0.1", "localhost", "::1"}:
        return "127.0.0.1"
    raise PermissionError("preview proxy target_host must be loopback (127.0.0.1)")


def _is_text_like_content(content_type: str, payload: bytes) -> bool:
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct.startswith("text/"):
        return True
    if any(tok in ct for tok in ("json", "javascript", "ecmascript", "xml", "html", "svg")):
        return True
    if not ct:
        try:
            payload.decode("utf-8")
            return True
        except UnicodeDecodeError:
            return False
    return False


def _filter_query_params(raw_query: str) -> str:
    if not raw_query:
        return ""
    pairs = [(k, v) for k, v in parse_qsl(raw_query, keep_blank_values=True) if k != "preview_token"]
    return urlencode(pairs)


def _create_volume_sync(
    *,
    name: str,
    workspace_id: str,
    org_id: str | None,
    region: str | None,
    max_size_mb: int,
    metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    from openprogram.state.sandbox.volumes import get_sandbox_volume_store

    eff_region = _check_region_residency(region=region, workspace_id=workspace_id, org_id=org_id)
    vol = get_sandbox_volume_store().create_volume(
        name=name,
        workspace_id=workspace_id,
        org_id=org_id,
        region=eff_region,
        max_size_mb=max_size_mb,
        metadata=metadata,
    )
    return vol.to_dict()


def _get_volume_sync(
    volume_id: str,
    *,
    workspace_id: str,
    unrestricted: bool,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], bool]:
    from openprogram.state.sandbox.volumes import get_sandbox_volume_store

    store = get_sandbox_volume_store()
    vol = store.get_volume(volume_id)
    if vol is None:
        return None, [], True
    if not unrestricted and vol.workspace_id != workspace_id:
        return None, [], False
    atts = [a.to_dict() for a in store.list_attachments(volume_id=volume_id)]
    return vol.to_dict(), atts, True


def _delete_volume_sync(
    volume_id: str,
    *,
    workspace_id: str,
    unrestricted: bool,
    force: bool,
) -> tuple[bool, bool, bool]:
    from openprogram.state.sandbox.volumes import get_sandbox_volume_store

    store = get_sandbox_volume_store()
    vol = store.get_volume(volume_id)
    if vol is None:
        return False, False, True
    if not unrestricted and vol.workspace_id != workspace_id:
        return False, True, False
    deleted = store.delete_volume(volume_id, force=force)
    return deleted, True, True


def _snapshot_volume_sync(
    volume_id: str,
    *,
    workspace_id: str,
    unrestricted: bool,
    label: str,
) -> tuple[dict[str, Any] | None, bool]:
    from openprogram.state.sandbox.volumes import get_sandbox_volume_store

    store = get_sandbox_volume_store()
    vol = store.get_volume(volume_id)
    if vol is None:
        return None, True
    if not unrestricted and vol.workspace_id != workspace_id:
        return None, False
    snap = store.snapshot_volume(volume_id, label=label)
    return snap.to_dict(), True


def _restore_snapshot_sync(
    volume_id: str,
    snapshot_id: str,
    *,
    workspace_id: str,
    unrestricted: bool,
) -> tuple[dict[str, Any] | None, bool]:
    from openprogram.state.sandbox.volumes import get_sandbox_volume_store

    store = get_sandbox_volume_store()
    vol = store.get_volume(volume_id)
    if vol is None:
        return None, True
    if not unrestricted and vol.workspace_id != workspace_id:
        return None, False
    snap = store.restore_snapshot(volume_id, snapshot_id)
    return snap.to_dict(), True


def _validate_watch_target(
    sandbox_id: str,
    *,
    workspace_id: str | None,
    rel_path: str,
) -> None:
    rec = get_sandbox_manager()._require_active_sandbox(sandbox_id, workspace_id=workspace_id)
    if not rec.get("workdir"):
        raise ValueError(f"file watching requires a local workdir on sandbox {sandbox_id!r}")
    _resolve_sandbox_path(str(rec["workdir"]), rel_path, allow_root=True)


def register(app: Any) -> None:
    """Register sandbox volume, preview proxy, and file-watch routes on *app*."""
    router = APIRouter()

    @router.post("/api/sandboxes/volumes")
    async def create_volume_route(request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write")
        if err is not None:
            return err
        ws, org, unrestricted, _principal = caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        name = str(body.get("name") or "").strip()
        if not name:
            return JSONResponse({"error": "name is required"}, status_code=400)
        eff_ws = str(body.get("workspace_id") or ws).strip() if unrestricted else ws
        eff_org = body.get("org_id") if unrestricted and body.get("org_id") is not None else org
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:volume_create",
            resource={"name": name, "region": body.get("region")},
            workspace_id=eff_ws,
            org_id=eff_org,
        )
        if abac_err is not None:
            return abac_err
        try:
            vol_dict = await asyncio.to_thread(
                _create_volume_sync,
                name=name,
                workspace_id=eff_ws,
                org_id=str(eff_org) if eff_org is not None else None,
                region=str(body["region"]) if body.get("region") is not None else None,
                max_size_mb=int(body.get("max_size_mb", 1024)),
                metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else None,
            )
            return JSONResponse({"volume": vol_dict})
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/sandboxes/volumes")
    async def list_volumes_route(
        request: Request,
        workspace_id: str | None = None,
        org_id: str | None = None,
    ):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, org, unrestricted, _principal = caller_tenant(actor)
        eff_ws = workspace_id if unrestricted else ws
        eff_org = org_id if unrestricted else org

        def _list() -> list[dict[str, Any]]:
            from openprogram.state.sandbox.volumes import get_sandbox_volume_store

            return [
                v.to_dict()
                for v in get_sandbox_volume_store().list_volumes(
                    workspace_id=eff_ws,
                    org_id=eff_org,
                )
            ]

        vols = await asyncio.to_thread(_list)
        return JSONResponse({"volumes": vols})

    @router.get("/api/sandboxes/volumes/{volume_id}")
    async def get_volume_route(volume_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = caller_tenant(actor)
        vol, atts, allowed = await asyncio.to_thread(
            _get_volume_sync,
            volume_id,
            workspace_id=ws,
            unrestricted=unrestricted,
        )
        if not allowed:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if vol is None:
            return JSONResponse({"error": "volume_not_found"}, status_code=404)
        return JSONResponse({"volume": vol, "attachments": atts})

    @router.delete("/api/sandboxes/volumes/{volume_id}")
    async def delete_volume_route(volume_id: str, request: Request, force: bool = False):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = caller_tenant(actor)
        try:
            deleted, exists, allowed = await asyncio.to_thread(
                _delete_volume_sync,
                volume_id,
                workspace_id=ws,
                unrestricted=unrestricted,
                force=bool(force),
            )
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except ValueError as exc:
            code = 409 if "currently attached" in str(exc) else 400
            return JSONResponse({"error": str(exc)}, status_code=code)
        if not allowed:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if not exists:
            return JSONResponse({"error": "volume_not_found"}, status_code=404)
        return JSONResponse({"deleted": deleted, "volume_id": volume_id})

    @router.post("/api/sandboxes/volumes/{volume_id}/snapshots")
    async def snapshot_volume_route(volume_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        label = str(body.get("label") or "")
        try:
            snap, allowed = await asyncio.to_thread(
                _snapshot_volume_sync,
                volume_id,
                workspace_id=ws,
                unrestricted=unrestricted,
                label=label,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not allowed:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if snap is None:
            return JSONResponse({"error": "volume_not_found"}, status_code=404)
        return JSONResponse({"snapshot": snap})

    @router.post("/api/sandboxes/volumes/{volume_id}/restore")
    async def restore_volume_route(volume_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        snapshot_id = str(body.get("snapshot_id") or "").strip()
        if not snapshot_id:
            return JSONResponse({"error": "snapshot_id is required"}, status_code=400)
        try:
            snap, allowed = await asyncio.to_thread(
                _restore_snapshot_sync,
                volume_id,
                snapshot_id,
                workspace_id=ws,
                unrestricted=unrestricted,
            )
        except (FileNotFoundError, KeyError):
            return JSONResponse({"error": "snapshot_not_found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        if not allowed:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if snap is None:
            return JSONResponse({"error": "volume_not_found"}, status_code=404)
        return JSONResponse({"restored": True, "snapshot": snap})

    @router.post("/api/sandboxes/{sandbox_id}/ports")
    async def expose_port_route(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, org, unrestricted, _principal = caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        raw_port = body.get("port")
        if raw_port is None or isinstance(raw_port, bool):
            return JSONResponse({"error": "port integer is required"}, status_code=400)
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            return JSONResponse({"error": "port must be an integer"}, status_code=400)
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:port_expose",
            resource={"sandbox_id": sandbox_id, "port": port},
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err
        raw_tport = body.get("target_port")
        tport: int | None = None
        if raw_tport is not None:
            if not unrestricted:
                return JSONResponse(
                    {"error": "explicit target_port requires unrestricted owner scope"},
                    status_code=403,
                )
            if isinstance(raw_tport, bool):
                return JSONResponse({"error": "target_port must be an integer"}, status_code=400)
            try:
                tport = int(raw_tport)
            except (TypeError, ValueError):
                return JSONResponse({"error": "target_port must be an integer"}, status_code=400)
        try:
            exposed = await asyncio.to_thread(
                get_sandbox_manager().expose_port,
                sandbox_id,
                port,
                workspace_id=None if unrestricted else ws,
                ttl_s=float(body.get("ttl_s", 3600.0)),
                target_host=str(body.get("target_host") or "127.0.0.1"),
                target_port=tport,
                label=str(body.get("label") or ""),
                allow_local_loopback=unrestricted,
            )
            return JSONResponse(exposed)
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/sandboxes/{sandbox_id}/ports")
    async def list_ports_route(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = caller_tenant(actor)
        try:
            ports = await asyncio.to_thread(
                get_sandbox_manager().list_exposed_ports,
                sandbox_id,
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse({"sandbox_id": sandbox_id, "ports": ports})
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

    @router.delete("/api/sandboxes/{sandbox_id}/ports/{port}")
    async def revoke_port_route(sandbox_id: str, port: int, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted, _principal = caller_tenant(actor)
        try:
            revoked = await asyncio.to_thread(
                get_sandbox_manager().revoke_port,
                sandbox_id,
                port,
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse({"revoked": revoked, "sandbox_id": sandbox_id, "port": port})
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    async def _preview_proxy_handler(
        sandbox_id: str,
        port: int,
        request: Request,
        subpath: str = "",
    ) -> Response:
        mgr = get_sandbox_manager()
        raw_token = str(
            request.headers.get("x-openprogram-preview-token")
            or request.query_params.get("preview_token")
            or ""
        ).strip()
        target_host = "127.0.0.1"
        target_port = int(port)
        target_ws = "default"
        target_org: str | None = None
        if raw_token:
            claims = await asyncio.to_thread(
                mgr.verify_preview_token,
                raw_token,
                sandbox_id=sandbox_id,
                port=port,
            )
            if claims is None:
                return JSONResponse({"error": "invalid_or_expired_preview_token"}, status_code=401)
            target_host = str(claims.get("target_host") or "127.0.0.1")
            target_port = int(claims.get("target_port") or port)
            target_ws = str(claims.get("workspace_id") or "default")
            target_org = claims.get("org_id")
        else:
            req_method = request.method.upper()
            needed_scopes = (
                ("sandboxes:manage", "sandboxes:read", "executions:read")
                if req_method in _SAFE_PREVIEW_METHODS
                else ("sandboxes:manage", "sandboxes:write", "executions:write")
            )
            actor, err = _authorize_any(request, *needed_scopes)
            if err is not None:
                return err
            ws, _org, unrestricted, _principal = caller_tenant(actor)
            try:
                eff_ws = None if unrestricted else ws
                rec_box, exposed_list = await asyncio.to_thread(
                    lambda: (
                        mgr.get_sandbox(sandbox_id, workspace_id=eff_ws),
                        mgr.list_exposed_ports(sandbox_id, workspace_id=eff_ws),
                    )
                )
            except FileNotFoundError:
                return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
            except PermissionError as exc:
                return JSONResponse({"error": str(exc)}, status_code=403)
            match = next(
                (item for item in exposed_list if int(item.get("port", 0)) == int(port)),
                None,
            )
            if match is None:
                return JSONResponse({"error": "preview_port_not_exposed"}, status_code=404)
            target_host = str(match.get("target_host") or "127.0.0.1")
            target_port = int(match.get("target_port") or port)
            target_ws = str((rec_box or {}).get("workspace_id") or ws)
            target_org = (rec_box or {}).get("org_id")

        try:
            clean_host = _validate_preview_loopback(target_host)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)

        if any(ch in subpath for ch in ("\r", "\n", "\x00")) or ".." in subpath.split("/"):
            return JSONResponse({"error": "invalid preview path"}, status_code=400)

        from openprogram.operations.sandbox_hibernator import get_sandbox_hibernator

        auto_woke = False
        try:
            wake_res = await get_sandbox_hibernator().ensure_awake_async(
                sandbox_id,
                workspace_id=None if raw_token else target_ws,
            )
            auto_woke = bool(wake_res.get("woke"))
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        body_buf = bytearray()
        async for chunk in request.stream():
            if len(body_buf) + len(chunk) > _MAX_PREVIEW_BODY_BYTES:
                return JSONResponse({"error": "preview request body exceeds 8 MiB limit"}, status_code=413)
            body_buf.extend(chunk)
        req_body = bytes(body_buf)

        clean_subpath = quote(subpath.lstrip("/"), safe="/:@!$&'()*+,;=-._~")
        qs = _filter_query_params(str(request.url.query or ""))
        target_url = f"http://{clean_host}:{target_port}/{clean_subpath}"
        if qs:
            target_url = f"{target_url}?{qs}"

        forward_headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower() not in _STRIP_INBOUND_HEADERS
        }

        try:
            async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=15.0) as client:
                async with client.stream(
                    request.method,
                    target_url,
                    headers=forward_headers,
                    content=req_body if req_body else None,
                ) as upstream:
                    raw_cl = upstream.headers.get("content-length")
                    if raw_cl and raw_cl.strip().isdigit() and int(raw_cl.strip()) > _MAX_PREVIEW_BODY_BYTES:
                        return JSONResponse(
                            {"error": "preview upstream response exceeds 8 MiB limit"},
                            status_code=502,
                        )
                    resp_buf = bytearray()
                    async for chunk in upstream.aiter_bytes():
                        if len(resp_buf) + len(chunk) > _MAX_PREVIEW_BODY_BYTES:
                            return JSONResponse(
                                {"error": "preview upstream response exceeds 8 MiB limit"},
                                status_code=502,
                            )
                        resp_buf.extend(chunk)
                    resp_bytes = bytes(resp_buf)
                    up_status = upstream.status_code
                    resp_headers = {
                        k.lower(): v
                        for k, v in upstream.headers.items()
                        if k.lower() not in _STRIP_UPSTREAM_HEADERS
                    }
        except httpx.RequestError as exc:
            return JSONResponse(
                {"error": "preview_upstream_unreachable", "detail": str(exc)},
                status_code=502,
            )

        content_type = resp_headers.get("content-type", "")

        if resp_bytes and _is_text_like_content(content_type, resp_bytes):
            decoded = resp_bytes.decode("utf-8", errors="replace")

            def _dlp_inspect() -> Any:
                from openprogram.state.safeguards.dlp import get_dlp_engine

                return get_dlp_engine().inspect_text(
                    decoded,
                    direction="response_egress",
                    workspace_id=target_ws,
                    org_id=target_org,
                )

            decision = await asyncio.to_thread(_dlp_inspect)
            if decision.blocked:
                blocked_resp = JSONResponse(
                    {"error": "dlp_blocked", "findings": list(decision.findings)},
                    status_code=422,
                )
                for hk, hv in _PREVIEW_SECURITY_HEADERS.items():
                    blocked_resp.headers[hk] = hv
                return blocked_resp
            if decision.matched and decision.action == "redact":
                resp_bytes = decision.sanitized_text.encode("utf-8")

        for hk, hv in _PREVIEW_SECURITY_HEADERS.items():
            resp_headers[hk] = hv
        if auto_woke:
            resp_headers["x-openprogram-auto-woke"] = "1"

        return Response(
            content=resp_bytes,
            status_code=up_status,
            headers=resp_headers,
        )

    @router.api_route("/api/sandboxes/{sandbox_id}/preview/{port}", methods=_PREVIEW_METHODS)
    async def preview_root_route(sandbox_id: str, port: int, request: Request):
        return await _preview_proxy_handler(sandbox_id, port, request, subpath="")

    @router.api_route("/api/sandboxes/{sandbox_id}/preview/{port}/{subpath:path}", methods=_PREVIEW_METHODS)
    async def preview_subpath_route(sandbox_id: str, port: int, subpath: str, request: Request):
        return await _preview_proxy_handler(sandbox_id, port, request, subpath=subpath)

    @router.get("/api/sandboxes/{sandbox_id}/files/watch")
    async def watch_sandbox_files_route(
        sandbox_id: str,
        request: Request,
        path: str = ".",
        once: bool = False,
        max_events: int | None = None,
        poll_interval_s: float = 0.05,
    ):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, org, unrestricted, _principal = caller_tenant(actor)
        clean_path = str(path or ".").strip() or "."
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:file_watch",
            resource={"sandbox_id": sandbox_id, "path": clean_path},
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err
        eff_ws = None if unrestricted else ws
        try:
            await asyncio.to_thread(
                _validate_watch_target,
                sandbox_id,
                workspace_id=eff_ws,
                rel_path=clean_path,
            )
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

        mgr = get_sandbox_manager()

        async def _stream():
            async for event in mgr.watch_files(
                sandbox_id,
                workspace_id=eff_ws,
                rel_path=clean_path,
                poll_interval_s=max(0.05, min(float(poll_interval_s), 10.0)),
                max_events=max_events,
                once=bool(once),
            ):
                if await request.is_disconnected():
                    break
                yield f"event: file\ndata: {json.dumps(event)}\n\n"

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    app.include_router(router)
