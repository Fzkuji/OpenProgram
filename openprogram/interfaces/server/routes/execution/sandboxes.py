"""REST & WebSocket PTY routes for Sandbox lifecycle, CoW forking, egress checks, and PR Watchdog."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import os
from pathlib import Path
import shlex
from typing import Any

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse

from openprogram.operations.pr_watchdog import get_pr_watchdog_service
from openprogram.operations.sandbox_manager import get_sandbox_manager


def _authorize_any(
    request: Request,
    *scopes: str,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    from openprogram.interfaces.server.rbac import authorize_route_actor

    last_code = 403
    for scope in scopes:
        actor, _session, err_code = authorize_route_actor(request, scope)
        if err_code == 0 and actor is not None:
            return actor, None
        if err_code == 401:
            return None, JSONResponse({"error": "unauthorized"}, status_code=401)
        last_code = err_code
    return None, JSONResponse({"error": "forbidden"}, status_code=last_code)


def _caller_tenant(actor: dict[str, Any] | None) -> tuple[str, str | None, bool]:
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    if not isinstance(actor, dict) or not actor:
        return "default", None, True
    org = actor.get("org_id")
    clean_org = str(org).strip() if isinstance(org, str) and org.strip() else None
    ws = actor.get("workspace_id")
    clean_ws = str(ws).strip() if isinstance(ws, str) and ws.strip() else "default"
    scopes = set(actor.get("scopes") or ())
    unrestricted = (
        actor.get("authority_tier") == "owner"
        and actor.get("speaker_kind") not in SCOPED_SPEAKER_KINDS
    ) or ("*" in scopes)
    return clean_ws, clean_org, unrestricted


_MAX_FILE_SYNC_REQUEST_BYTES = 24 * 1024 * 1024


class _PayloadTooLargeError(ValueError):
    """Raised when an uploaded sandbox file JSON envelope exceeds the pre-parse byte cap."""


async def _json_body(request: Request, *, max_bytes: int | None = None) -> dict[str, Any]:
    if max_bytes is not None:
        raw_cl = request.headers.get("content-length")
        if raw_cl and raw_cl.strip().isdigit() and int(raw_cl.strip()) > max_bytes:
            raise _PayloadTooLargeError(f"request body exceeds max size ({max_bytes} bytes)")
        buf = bytearray()
        async for chunk in request.stream():
            if len(buf) + len(chunk) > max_bytes:
                raise _PayloadTooLargeError(f"request body exceeds max size ({max_bytes} bytes)")
            buf.extend(chunk)
        raw = bytes(buf)
    else:
        raw = await request.body()
    if not raw or not raw.strip():
        return {}
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("body must be a JSON object")
    return obj


async def _enforce_sandbox_abac(
    actor: dict[str, Any] | None,
    *,
    action: str,
    resource: dict[str, Any],
    workspace_id: str,
    org_id: str | None,
) -> JSONResponse | None:
    from openprogram.state.abac_policy import get_abac_policy_engine

    abac = get_abac_policy_engine()
    try:
        if not abac.has_active_policies():
            return None
        dec = await asyncio.to_thread(
            abac.evaluate,
            actor=actor if isinstance(actor, dict) else {"workspace_id": workspace_id, "org_id": org_id},
            action=action,
            resource=resource,
            workspace_id=workspace_id,
            org_id=org_id,
        )
    except Exception:
        return JSONResponse({"error": "abac_policy_unavailable"}, status_code=503)
    if dec.effect in {"deny", "require_approval"}:
        return JSONResponse(
            {
                "error": "abac_policy_denied",
                "effect": dec.effect,
                "policy_id": dec.matched_rule_id,
                "reason": dec.reason,
            },
            status_code=403,
        )
    return None


_BLOCKED_TENANT_DRIVER_OPTS = frozenset({
    "base_url",
    "control_url",
    "allow_private",
    "transport",
    "inject_vault_secrets",
    "secret_env",
    "api_key",
    "container",
    "internal_network",
    "hardened",
    "proxy_bind_host",
    "proxy_advertise_host",
    "strict_egress",
    "read_only",
    "use_warm_pool",
    "tmpfs_mb",
})


def _check_repo_path_allowed(raw_path: str, *, unrestricted: bool) -> JSONResponse | None:
    clean = str(raw_path or "").strip()
    if not clean or "\x00" in clean or ".." in Path(clean).parts:
        return JSONResponse({"error": "invalid repo_path"}, status_code=400)
    allowed_root_env = os.environ.get("OPENPROGRAM_WORKSPACE_ROOT", "").strip()
    if allowed_root_env and not unrestricted:
        resolved_repo = Path(clean).resolve()
        allowed_root = Path(allowed_root_env).resolve()
        if not resolved_repo.is_relative_to(allowed_root):
            return JSONResponse({"error": "repo_path escapes workspace root"}, status_code=403)
    return None


def _sanitize_driver_options(
    raw_opts: dict[str, Any] | None,
    *,
    driver: str,
    unrestricted: bool,
) -> tuple[dict[str, Any], JSONResponse | None]:
    opts = dict(raw_opts) if isinstance(raw_opts, dict) else {}
    if not unrestricted:
        forbidden = _BLOCKED_TENANT_DRIVER_OPTS.intersection(opts)
        if forbidden:
            return {}, JSONResponse(
                {"error": f"forbidden driver_options for scoped caller: {', '.join(sorted(forbidden))}"},
                status_code=403,
            )
    if driver == "remote" and "base_url" not in opts:
        env_url = os.environ.get("OPENPROGRAM_REMOTE_SANDBOX_URL", "").strip()
        if env_url:
            opts["base_url"] = env_url
    elif driver == "e2b" and "base_url" not in opts:
        env_url = os.environ.get("OPENPROGRAM_E2B_BASE_URL", "").strip()
        if env_url:
            opts["base_url"] = env_url
    elif driver == "firecracker" and "control_url" not in opts:
        env_url = os.environ.get("OPENPROGRAM_FIRECRACKER_CONTROL_URL", "").strip()
        if env_url:
            opts["control_url"] = env_url
    return opts, None


def register(app) -> None:
    router = APIRouter()

    @router.post("/api/sandboxes")
    async def create_sandbox(request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        req_ws = body.get("workspace_id")
        if isinstance(req_ws, str) and req_ws.strip():
            if not unrestricted and req_ws.strip() != ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            ws = req_ws.strip()
        driver_name = str(body.get("driver") or "local_cow")
        try:
            raw_mem = body.get("memory_mb", 512)
            raw_cpus = body.get("cpus", 1.0)
            if isinstance(raw_mem, bool) or isinstance(raw_cpus, bool):
                raise ValueError("memory_mb and cpus must be numeric")
            mem_mb = int(raw_mem)
            cpus_val = float(raw_cpus)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": f"invalid sandbox resource spec: {exc}"}, status_code=400)
        net_enabled = bool(body.get("network_enabled", True))
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:create",
            resource={
                "driver": driver_name,
                "memory_mb": mem_mb,
                "cpus": cpus_val,
                "network_enabled": net_enabled,
                "gpu_count": body.get("gpu_count"),
                "gpu_type": body.get("gpu_type"),
                "region": body.get("region"),
                "volumes": body.get("volumes") if isinstance(body.get("volumes"), list) else [],
                "expose_ports": body.get("expose_ports") if isinstance(body.get("expose_ports"), list) else [],
            },
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err
        raw_expose_ports = body.get("expose_ports") if isinstance(body.get("expose_ports"), list) else []
        for ep in raw_expose_ports:
            try:
                ep_int = int(ep)
            except (TypeError, ValueError):
                return JSONResponse({"error": "expose_ports must contain integers"}, status_code=400)
            ep_err = await _enforce_sandbox_abac(
                actor,
                action="sandbox:port_expose",
                resource={"port": ep_int, "driver": driver_name},
                workspace_id=ws,
                org_id=org,
            )
            if ep_err is not None:
                return ep_err
        safe_opts, opt_err = _sanitize_driver_options(
            body.get("driver_options") if isinstance(body.get("driver_options"), dict) else None,
            driver=driver_name,
            unrestricted=unrestricted,
        )
        if opt_err is not None:
            return opt_err
        allowed_ports_arg = (
            tuple(int(p) for p in body["allowed_ports"])
            if isinstance(body.get("allowed_ports"), list)
            else None
        )
        try:
            raw_idle = body.get("idle_hibernate_s")
            if raw_idle is not None and (isinstance(raw_idle, bool) or not isinstance(raw_idle, (int, float))):
                raise ValueError("idle_hibernate_s must be numeric")
            idle_hib_val = float(raw_idle) if raw_idle is not None else None
            rec = await asyncio.to_thread(
                get_sandbox_manager().create_sandbox,
                driver=driver_name,
                workspace_id=ws,
                org_id=org,
                image=body.get("image"),
                image_id=body.get("image_id"),
                idle_hibernate_s=idle_hib_val,
                memory_mb=mem_mb,
                cpus=cpus_val,
                network_enabled=net_enabled,
                allowed_domains=body.get("allowed_domains"),
                allowed_ports=allowed_ports_arg,
                ttl_s=float(body.get("ttl_s", 3600.0)),
                metadata=body.get("metadata") if isinstance(body.get("metadata"), dict) else None,
                driver_options=safe_opts,
                volumes=body.get("volumes") if isinstance(body.get("volumes"), list) else None,
                gpu_count=body.get("gpu_count"),
                gpu_type=body.get("gpu_type"),
                region=body.get("region"),
                expose_ports=body.get("expose_ports") if isinstance(body.get("expose_ports"), list) else None,
                allow_local_loopback=unrestricted,
            )
            return JSONResponse({"sandbox": rec})
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/sandboxes")
    async def list_sandboxes(request: Request, status: str | None = None, limit: int = 100):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        rows = await asyncio.to_thread(
            get_sandbox_manager().list_sandboxes,
            workspace_id=None if unrestricted else ws,
            status=status,
            limit=limit,
        )
        return JSONResponse({"sandboxes": rows})

    @router.get("/api/sandboxes/warm-pool/status")
    async def warm_pool_status(request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage")
        if err is not None:
            return err
        _ws, _org, unrestricted = _caller_tenant(actor)
        if not unrestricted and "sandboxes:manage" not in (actor.get("scopes") or ()):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        status = await asyncio.to_thread(get_sandbox_manager().get_warm_pool_status)
        return JSONResponse(status)

    @router.put("/api/sandboxes/warm-pool/config")
    async def configure_warm_pool_route(request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write")
        if err is not None:
            return err
        _ws, _org, unrestricted = _caller_tenant(actor)
        if not unrestricted:
            return JSONResponse({"error": "warm pool configuration requires unrestricted owner scope"}, status_code=403)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        profile_key = str(body.get("profile_key") or "").strip()
        if not profile_key:
            return JSONResponse({"error": "profile_key is required"}, status_code=400)
        try:
            cfg = await asyncio.to_thread(
                get_sandbox_manager().configure_warm_pool,
                profile_key,
                min_warm=int(body.get("min_warm", 0)),
                max_warm=int(body.get("max_warm", 4)),
                idle_ttl_s=float(body.get("idle_ttl_s", 900.0)),
            )
            return JSONResponse({"config": cfg})
        except (TypeError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.put("/api/sandboxes/{sandbox_id}/files")
    async def write_sandbox_file(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request, max_bytes=_MAX_FILE_SYNC_REQUEST_BYTES)
        except _PayloadTooLargeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=413)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        rel_path = str(body.get("path") or "").strip()
        if not rel_path:
            return JSONResponse({"error": "path is required"}, status_code=400)
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:file_write",
            resource={"sandbox_id": sandbox_id, "path": rel_path},
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err
        if isinstance(body.get("content_b64"), str):
            try:
                content_bytes = base64.b64decode(body["content_b64"], validate=True)
            except Exception:
                return JSONResponse({"error": "invalid base64 content_b64"}, status_code=400)
        elif isinstance(body.get("content"), str):
            content_bytes = body["content"].encode("utf-8")
        else:
            return JSONResponse({"error": "content or content_b64 string required"}, status_code=400)
        try:
            res = await asyncio.to_thread(
                get_sandbox_manager().write_file,
                sandbox_id,
                rel_path,
                content_bytes,
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse(res)
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except NotImplementedError as exc:
            return JSONResponse({"error": str(exc)}, status_code=501)

    @router.get("/api/sandboxes/{sandbox_id}/files")
    async def read_sandbox_file(sandbox_id: str, request: Request, path: str = ""):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        if not str(path or "").strip():
            return JSONResponse({"error": "path query parameter is required"}, status_code=400)
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:file_read",
            resource={"sandbox_id": sandbox_id, "path": str(path).strip()},
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err
        try:
            res = await asyncio.to_thread(
                get_sandbox_manager().read_file,
                sandbox_id,
                path,
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse(res)
        except FileNotFoundError:
            return JSONResponse({"error": "not_found"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except NotImplementedError as exc:
            return JSONResponse({"error": str(exc)}, status_code=501)

    @router.get("/api/sandboxes/{sandbox_id}/files/list")
    async def list_sandbox_files(sandbox_id: str, request: Request, path: str = ".", limit: int = 500):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            entries = await asyncio.to_thread(
                get_sandbox_manager().list_files,
                sandbox_id,
                path,
                workspace_id=None if unrestricted else ws,
                max_entries=limit,
            )
            return JSONResponse({"sandbox_id": sandbox_id, "entries": entries})
        except FileNotFoundError:
            return JSONResponse({"error": "not_found"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except NotImplementedError as exc:
            return JSONResponse({"error": str(exc)}, status_code=501)

    @router.get("/api/sandboxes/{sandbox_id}")
    async def get_sandbox(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        rec = await asyncio.to_thread(
            get_sandbox_manager().get_sandbox,
            sandbox_id,
            workspace_id=None if unrestricted else ws,
        )
        if rec is None:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        return JSONResponse({"sandbox": rec})

    @router.delete("/api/sandboxes/{sandbox_id}")
    async def delete_sandbox(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        deleted = await asyncio.to_thread(
            get_sandbox_manager().delete_sandbox,
            sandbox_id,
            workspace_id=None if unrestricted else ws,
        )
        if not deleted:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        return JSONResponse({"deleted": True, "sandbox_id": sandbox_id})

    @router.post("/api/sandboxes/{sandbox_id}/exec")
    async def exec_sandbox(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:exec",
            resource={"sandbox_id": sandbox_id, "command": str(body.get("command") or "")},
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err
        try:
            res = await asyncio.to_thread(
                get_sandbox_manager().exec_command,
                sandbox_id,
                str(body.get("command") or ""),
                timeout_s=float(body.get("timeout_s", 30.0)),
                cwd=body.get("cwd"),
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse(res)
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/sandboxes/{sandbox_id}/snapshot")
    async def snapshot_sandbox(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            body = {}
        try:
            snap = await asyncio.to_thread(
                get_sandbox_manager().snapshot_sandbox,
                sandbox_id,
                label=body.get("label"),
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse({"snapshot": snap})
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/sandboxes/{sandbox_id}/fork")
    async def fork_sandbox(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            body = {}
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:fork",
            resource={"sandbox_id": sandbox_id, "snapshot_id": body.get("snapshot_id")},
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err
        try:
            child = await asyncio.to_thread(
                get_sandbox_manager().fork_sandbox,
                sandbox_id,
                snapshot_id=body.get("snapshot_id"),
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse({"sandbox": child})
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/sandboxes/{sandbox_id}/snapshots")
    async def list_sandbox_snapshots(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            snaps = await asyncio.to_thread(
                get_sandbox_manager().list_snapshots,
                sandbox_id,
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse({"snapshots": snaps})
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)

    @router.post("/api/sandboxes/{sandbox_id}/egress-check")
    async def check_sandbox_egress(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        try:
            res = await asyncio.to_thread(
                get_sandbox_manager().check_egress,
                sandbox_id,
                str(body.get("host") or ""),
                port=int(body["port"]) if body.get("port") is not None else 443,
                resolved_ips=body.get("resolved_ips"),
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse(res)
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.websocket("/api/sandboxes/{sandbox_id}/pty")
    async def sandbox_pty_ws(websocket: WebSocket, sandbox_id: str):
        from openprogram.state.authority import authority_has_scope

        authority = (websocket.scope.get("state") or {}).get("authority")
        if not isinstance(authority, dict) or not authority:
            await websocket.close(code=4401)
            return
        if not authority_has_scope(authority, "sandboxes:manage"):
            await websocket.close(code=4403)
            return
        ws, _org, unrestricted = _caller_tenant(authority)
        try:
            cols = int(websocket.query_params.get("cols") or 120)
            rows = int(websocket.query_params.get("rows") or 36)
            raw_cmd = websocket.query_params.get("cmd")
            argv = shlex.split(raw_cmd) if raw_cmd else None
        except ValueError:
            await websocket.close(code=4400)
            return
        try:
            from openprogram.operations.sandbox_hibernator import get_sandbox_hibernator

            await get_sandbox_hibernator().ensure_awake_async(
                sandbox_id,
                workspace_id=None if unrestricted else ws,
            )
            stream = await asyncio.to_thread(
                get_sandbox_manager().open_pty_stream,
                sandbox_id,
                argv=argv,
                cols=cols,
                rows=rows,
                workspace_id=None if unrestricted else ws,
            )
        except (FileNotFoundError, ValueError):
            await websocket.close(code=4404)
            return

        await websocket.accept()
        try:
            await stream.start()
        except OSError as exc:
            await websocket.send_json({"type": "error", "error": f"cannot start {stream.argv[0]}: {exc}"})
            await websocket.close(code=1011)
            return
        reader_task: asyncio.Task[None] | None = None
        try:
            async def _pump_output() -> None:
                async for chunk in stream.stream_chunks():
                    await websocket.send_json({
                        "type": "output",
                        "data": chunk.decode("utf-8", errors="replace"),
                    })
                rc = await stream.close()
                with contextlib.suppress(Exception):
                    await websocket.send_json({"type": "exit", "code": rc})

            reader_task = asyncio.create_task(_pump_output())
            while True:
                try:
                    msg = await websocket.receive_json()
                except WebSocketDisconnect:
                    break
                if not isinstance(msg, dict):
                    continue
                mtype = str(msg.get("type") or "")
                if mtype == "input" and isinstance(msg.get("data"), str):
                    await stream.write(msg["data"])
                elif mtype == "resize":
                    await stream.resize(int(msg.get("cols") or 120), int(msg.get("rows") or 36))
                elif mtype == "close":
                    break
        finally:
            if reader_task is not None and not reader_task.done():
                reader_task.cancel()
                with contextlib.suppress(BaseException):
                    await reader_task
            await stream.close()

    @router.post("/api/sandboxes/{sandbox_id}/credentials")
    async def bind_sandbox_credentials(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        bindings = body.get("bindings")
        if not isinstance(bindings, list) or not bindings:
            return JSONResponse({"error": "bindings must be a non-empty list"}, status_code=400)
        if not unrestricted:
            for item in bindings:
                if isinstance(item, dict) and item.get("value") is not None:
                    return JSONResponse(
                        {"error": "scoped callers must reference stored vault secrets (secret_name), not inline value"},
                        status_code=400,
                    )
        try:
            placeholders = await asyncio.to_thread(
                get_sandbox_manager().register_sandbox_credentials,
                sandbox_id,
                bindings,
                workspace_id=None if unrestricted else ws,
            )
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except (ValueError, PermissionError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"sandbox_id": sandbox_id, "placeholders": placeholders})

    @router.get("/api/sandboxes/{sandbox_id}/credentials/audit")
    async def list_sandbox_credential_audit(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:read")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            events = await asyncio.to_thread(
                get_sandbox_manager().get_credential_audit,
                sandbox_id,
                workspace_id=None if unrestricted else ws,
            )
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return JSONResponse({"sandbox_id": sandbox_id, "events": events})

    # -- Autonomous PR / CI Verification Watchdog -----------------------------

    @router.post("/api/pr-watchdog/runs")
    async def create_watchdog_run(request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "executions:write", "workflows:run")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        req_ws = body.get("workspace_id")
        if isinstance(req_ws, str) and req_ws.strip():
            if not unrestricted and req_ws.strip() != ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            ws = req_ws.strip()
        raw_repo_path = str(body.get("repo_path") or "").strip()
        path_err = await asyncio.to_thread(_check_repo_path_allowed, raw_repo_path, unrestricted=unrestricted)
        if path_err is not None:
            return path_err
        try:
            run = await asyncio.to_thread(
                get_pr_watchdog_service().create_run,
                repo_path=raw_repo_path,
                branch=str(body.get("branch") or ""),
                base_branch=str(body.get("base_branch") or "main"),
                pr_number=body.get("pr_number"),
                workspace_id=ws,
                org_id=org,
                max_repair_attempts=int(body.get("max_repair_attempts", 3)),
                max_cost_usd=float(body.get("max_cost_usd", 5.0)),
            )
            return JSONResponse({"run": run})
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/pr-watchdog/runs")
    async def list_watchdog_runs(request: Request, limit: int = 50):
        actor, err = _authorize_any(request, "sandboxes:manage", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        rows = await asyncio.to_thread(
            get_pr_watchdog_service().list_runs,
            workspace_id=None if unrestricted else ws,
            limit=limit,
        )
        return JSONResponse({"runs": rows})

    @router.get("/api/pr-watchdog/runs/{run_id}")
    async def get_watchdog_run(run_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        run = await asyncio.to_thread(
            get_pr_watchdog_service().get_run,
            run_id,
            workspace_id=None if unrestricted else ws,
        )
        if run is None:
            return JSONResponse({"error": "watchdog_run_not_found"}, status_code=404)
        return JSONResponse({"run": run})

    @router.post("/api/pr-watchdog/runs/{run_id}/evaluate")
    async def evaluate_watchdog_run(run_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "executions:write", "workflows:run")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            run = await asyncio.to_thread(
                get_pr_watchdog_service().evaluate_and_heal,
                run_id,
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse({"run": run})
        except FileNotFoundError:
            return JSONResponse({"error": "watchdog_run_not_found"}, status_code=404)

    # -- Wave 21C: Live Memory Hibernation & Content-Addressed Image Builder --

    @router.post("/api/sandboxes/{sandbox_id}/hibernate")
    async def hibernate_sandbox_route(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:hibernate",
            resource={"sandbox_id": sandbox_id},
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err
        raw_step = body.get("step_index")
        if raw_step is not None and (isinstance(raw_step, bool) or not isinstance(raw_step, int)):
            return JSONResponse({"error": "step_index must be an integer"}, status_code=400)
        try:
            res = await asyncio.to_thread(
                get_sandbox_manager().hibernate_sandbox,
                sandbox_id,
                workspace_id=None if unrestricted else ws,
                execution_id=body.get("execution_id"),
                step_index=raw_step,
                process_manifest=body.get("process_manifest") if isinstance(body.get("process_manifest"), dict) else None,
                env_state=body.get("env_state") if isinstance(body.get("env_state"), dict) else None,
            )
            return JSONResponse(res)
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/sandboxes/{sandbox_id}/resume")
    async def resume_sandbox_route(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:resume",
            resource={"sandbox_id": sandbox_id, "checkpoint_id": body.get("checkpoint_id")},
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err
        try:
            res = await asyncio.to_thread(
                get_sandbox_manager().resume_sandbox,
                sandbox_id,
                workspace_id=None if unrestricted else ws,
                checkpoint_id=body.get("checkpoint_id"),
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.post("/api/sandboxes/{sandbox_id}/fork-live")
    async def fork_live_sandbox_route(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        abac_err = await _enforce_sandbox_abac(
            actor,
            action="sandbox:fork",
            resource={"sandbox_id": sandbox_id, "checkpoint_id": body.get("checkpoint_id")},
            workspace_id=ws,
            org_id=org,
        )
        if abac_err is not None:
            return abac_err
        try:
            res = await asyncio.to_thread(
                get_sandbox_manager().fork_live_sandbox,
                sandbox_id,
                checkpoint_id=body.get("checkpoint_id"),
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse(res)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/sandboxes/{sandbox_id}/checkpoints")
    async def list_sandbox_checkpoints_route(sandbox_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            ckpts = await asyncio.to_thread(
                get_sandbox_manager().list_memory_checkpoints,
                sandbox_id,
                workspace_id=None if unrestricted else ws,
            )
            return JSONResponse({"checkpoints": ckpts})
        except FileNotFoundError:
            return JSONResponse({"error": "sandbox_not_found"}, status_code=404)

    @router.post("/api/sandbox-images/build")
    async def build_sandbox_image_route(request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        try:
            body = await _json_body(request)
        except Exception:
            return JSONResponse({"error": "invalid_json"}, status_code=400)
        req_ws = body.get("workspace_id")
        if isinstance(req_ws, str) and req_ws.strip():
            if not unrestricted and req_ws.strip() != ws:
                return JSONResponse({"error": "forbidden"}, status_code=403)
            ws = req_ws.strip()
        name = str(body.get("name") or "").strip()
        spec = body.get("spec") if isinstance(body.get("spec"), dict) else body
        if not name:
            name = str(spec.get("base") or "env-image")
        from openprogram.host.backend.env_image_builder import get_env_image_builder

        try:
            res = await asyncio.to_thread(
                get_env_image_builder().build,
                name=name,
                spec=spec,
                workspace_id=ws,
            )
            return JSONResponse(res)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @router.get("/api/sandbox-images")
    async def list_sandbox_images_route(request: Request, limit: int = 100):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        from openprogram.state.sandbox.images import get_sandbox_image_store

        images = await asyncio.to_thread(
            get_sandbox_image_store().list_images,
            workspace_id=None if unrestricted else ws,
            limit=limit,
        )
        return JSONResponse({"images": images})

    @router.get("/api/sandbox-images/{image_id}")
    async def get_sandbox_image_route(image_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        from openprogram.state.sandbox.images import get_sandbox_image_store

        img = await asyncio.to_thread(
            get_sandbox_image_store().get_image,
            image_id,
            workspace_id=None if unrestricted else ws,
        )
        if img is None:
            return JSONResponse({"error": "image_not_found"}, status_code=404)
        return JSONResponse({"image": img})

    @router.get("/api/sandbox-images/{image_id}/events")
    async def stream_sandbox_image_events_route(image_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:read", "executions:read", "read:*")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        from openprogram.host.backend.env_image_builder import get_env_image_builder
        from openprogram.state.sandbox.images import get_sandbox_image_store

        img = await asyncio.to_thread(
            get_sandbox_image_store().get_image,
            image_id,
            workspace_id=None if unrestricted else ws,
        )
        if img is None:
            return JSONResponse({"error": "image_not_found"}, status_code=404)

        builder = get_env_image_builder()

        async def _stream():
            async for ev in builder.stream_events(image_id):
                if await request.is_disconnected():
                    break
                ev_name = str(ev.get("type") or "build.event").replace("\r", "").replace("\n", "")
                yield f"event: {ev_name}\ndata: {json.dumps(ev)}\n\n"

        from fastapi.responses import StreamingResponse

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache"},
        )

    @router.delete("/api/sandbox-images/{image_id}")
    async def delete_sandbox_image_route(image_id: str, request: Request):
        actor, err = _authorize_any(request, "sandboxes:manage", "sandboxes:write", "executions:write")
        if err is not None:
            return err
        ws, _org, unrestricted = _caller_tenant(actor)
        from openprogram.state.sandbox.images import get_sandbox_image_store

        deleted = await asyncio.to_thread(
            get_sandbox_image_store().delete_image,
            image_id,
            workspace_id=None if unrestricted else ws,
        )
        if not deleted:
            return JSONResponse({"error": "image_not_found"}, status_code=404)
        return JSONResponse({"deleted": True, "image_id": image_id})

    app.include_router(router)


__all__ = ["register"]
