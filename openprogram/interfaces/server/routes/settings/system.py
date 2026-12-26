"""Misc endpoints — /healthz liveness probe and external module registration."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
from pathlib import Path
from typing import Any

from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi import Request

from openprogram.host._platform import runtime_layout, served_version
from openprogram.host._platform.dev_releases import Releases
from openprogram.host._platform.language import said, tr
from openprogram.host._platform.process_ownership import run_with_deadline

_log = logging.getLogger(__name__)

_HEAD_SHA: str | None = None


def _read_revision(package: Path | None = None) -> str:
    """The source identity of ``package`` (by default this one) on disk now, or empty without evidence."""
    try:
        import openprogram
        root = Path(openprogram.__file__).resolve().parents[1]
        if (root / ".git").exists():
            res = run_with_deadline(
                ["git", "rev-parse", "HEAD"], cwd=str(root),
                encoding="utf-8", errors="replace", text=True, timeout=5,
            )
            return res.stdout.strip() if res.returncode == 0 else ""
        marker = (package or Path(openprogram.__file__).resolve().parent) / "_build_revision.txt"
        if marker.is_file() and not marker.is_symlink() and marker.stat().st_size < 128:
            revision = marker.read_text(encoding="ascii").strip()
            if re.fullmatch(r"[0-9a-f]{40}(?:-dirty)?", revision):
                return revision
    except Exception:
        # No git checkout and no build marker: the revision is unknown.
        _log.debug("build revision unavailable", exc_info=True)
    return ""


def _head_sha() -> str:
    """Frozen identity of the code this worker loaded at startup."""
    global _HEAD_SHA
    if _HEAD_SHA is None:
        _HEAD_SHA = _read_revision()
    return _HEAD_SHA


def _installed_revision() -> str:
    """Identity of the files being served, which a version taken over while running changes.

    Requests read the Web export, docs and terminal UI from disk, so this, not
    the startup revision, names what users are served.
    """
    import openprogram

    runtime = served_version.serving()
    if runtime is not None and isinstance(runtime.layout, Releases):
        # A deploy of a commit that changed nothing installed names it here only.
        try:
            return str(runtime.layout.record(runtime.version)["revision"])
        except (OSError, ValueError, KeyError):
            pass
    root = Path(openprogram.__file__).resolve().parents[1]
    if (root / ".git").exists():
        return _head_sha()
    return _read_revision(served_version.package_dir() if served_version.earlier() else None)


def _runtime_version() -> str | None:
    """The sealed version this worker serves, when it runs from one."""
    return served_version.serving().version if runtime_layout.current_runtime() is not None else None


#: (sealed version, its release number) of the last answer.
_release: tuple[str | None, str] | None = None


async def _product_version() -> str:
    """The release being served; it changes only when a version is taken over."""
    global _release
    version = _runtime_version()
    if _release is None or _release[0] != version:
        # The package's metadata is looked for in every folder of sys.path.
        # Not through github_release.availability, which loads an HTTP client.
        _release = version, await asyncio.to_thread(served_version.release)
    return _release[1]


def _subsystems() -> dict:
    from openprogram.operations.worker.subsystems import snapshot

    return snapshot()


def _boot_complete() -> bool:
    from openprogram.operations.worker.subsystems import is_boot_complete

    return is_boot_complete()


def register(app):
    _head_sha()  # Freeze before listening, not on the first post-update request.
    @app.get("/api/doctor")
    def doctor_api():
        """Run the same checks as ``openprogram doctor`` and return the
        results as JSON for the web UI / slash command.

        The checks start processes and read files, so they run on a thread,
        never on the event loop every other request waits on."""
        from openprogram.operations.diagnostics.checks import run_checks
        results = run_checks()
        return JSONResponse(content={
            "results": results,
            "all_ok": all(r["ok"] for r in results),
        })

    @app.get("/api/system/access")
    def system_access_api():
        from openprogram.host.system_access import report
        return JSONResponse(report(), headers={"Cache-Control": "no-store"})

    @app.get("/api/system/features")
    def system_features_api():
        """Which platform-dependent features this worker's computer has."""
        from openprogram.interfaces.server.host_features import report
        return JSONResponse(report(), headers={"Cache-Control": "no-store"})

    @app.get("/api/system/access/waits")
    def system_access_waits_api(request: Request, session_id: str | None = None):
        """Return owner-authorized durable desktop access waits for reconnect."""
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.waits import DurableWaitStore
        from openprogram.interfaces.server.routes.execution.lifecycle import _actor_and_session, _authorize_read

        actor, bound_session = _actor_and_session(request)
        if bound_session is not None:
            if session_id is not None and session_id != bound_session:
                return JSONResponse({"waits": []}, status_code=404)
            session_id = bound_session
        if session_id is None:
            scoped_sessions = actor.get("session_ids") if isinstance(actor, dict) else None
            if not isinstance(scoped_sessions, (list, tuple, set, frozenset)) or not scoped_sessions:
                return JSONResponse({"waits": []}, status_code=404)

        store = default_store()
        waits = DurableWaitStore(store).list_open(session_id=session_id)
        if session_id is None:
            allowed = {str(item) for item in scoped_sessions}
            waits = [
                wait for wait in waits
                if (execution := store.get_execution(wait.execution_id)) is not None
                and str(execution.session_id) in allowed
            ]
        visible = []
        for wait in waits:
            if wait.kind != "system_access":
                continue
            execution = store.get_execution(wait.execution_id)
            if execution is None or not _authorize_read(actor, session_id, execution, "execution.snapshot"):
                continue
            visible.append({
                "wait_id": wait.wait_id,
                "kind": wait.kind,
                "session_id": execution.session_id,
                "execution_id": wait.execution_id,
                "wait_generation": wait.claim_generation,
                "expected_version": execution.status_version,
                "required_capabilities": list(wait.request.get("required_capabilities", [])),
                "capabilities": list(wait.request.get("capabilities", [])),
                "expires_at": wait.expires_at,
                "reason_code": "system_access_required",
                # The application the paused step works in, when it names one.
                "target_app": _target_app(wait.request),
            })
        return JSONResponse({"waits": visible}, headers={"Cache-Control": "no-store"})

    def _local_owner_refusal(request: Request) -> JSONResponse | None:
        """Refuse anyone but the local owner on the execution computer."""
        from openprogram.interfaces.server.owner_auth import require_local_owner_request
        from openprogram.operations.self_update.control.projection import ProjectionAccessError
        try:
            require_local_owner_request(
                request,
                require_origin=True,
                message="Authorize on the execution computer.",
            )
        except ProjectionAccessError:
            return JSONResponse({"error": tr("System access setup requires the local owner on the execution computer.", "只能由所有者在执行任务的电脑上设置系统访问权限。")}, status_code=403)
        return None

    def _target_app(request: dict) -> str | None:
        metadata = request.get("request_metadata")
        args = metadata.get("args") if isinstance(metadata, dict) else None
        app_name = args.get("app") if isinstance(args, dict) else None
        return app_name.strip() if isinstance(app_name, str) and app_name.strip() else None

    @app.post("/api/system/access/guide")
    async def guide_system_access_api(request: Request):
        """Open each missing capability's System Settings pane with the drag guide.

        Body ``{"capabilities": [id, ...]}``, taken in order in the background:
        a dialog capability gets macOS's own dialog, a list capability its pane
        and the accessory window that closes itself once the switch is on.
        Returns ``{"ok": true, "started": [ids it will take]}``.
        """
        refusal = _local_owner_refusal(request)
        if refusal is not None:
            return refusal
        try:
            body = await request.json()
        except ValueError:
            body = None
        capabilities = body.get("capabilities") if isinstance(body, dict) else None
        if (not isinstance(capabilities, list) or not capabilities
                or not all(isinstance(item, str) for item in capabilities)):
            return JSONResponse({"error": "capabilities must be a non-empty list of capability ids."}, status_code=400)
        from starlette.concurrency import run_in_threadpool
        from openprogram.host.system_access import guide
        try:
            started = await run_in_threadpool(guide.start, capabilities)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except Exception:
            _log.warning("system settings guide could not start", exc_info=True)
            return JSONResponse({"error": tr("System Settings could not be opened on the execution computer.", "无法在执行任务的电脑上打开系统设置。")}, status_code=503)
        return JSONResponse({"ok": True, "started": started}, headers={"Cache-Control": "no-store"})

    @app.post("/api/system/access/setup")
    def setup_system_access_api(request: Request):
        """Explicitly initialize all native capabilities for this executor."""
        refusal = _local_owner_refusal(request)
        if refusal is not None:
            return refusal
        try:
            from openprogram.host.system_access import setup_all_access
            return JSONResponse(setup_all_access(), headers={"Cache-Control": "no-store"})
        except Exception:
            return JSONResponse({"error": tr("The unified system access setup could not be completed. Open System Settings on the execution computer.", "无法完成系统访问权限的设置。请在执行任务的电脑上打开系统设置。")}, status_code=503)

    @app.post("/api/system/access/{capability}")
    def request_system_access_api(capability: str, request: Request):
        from openprogram.host.system_access import request_access
        refusal = _local_owner_refusal(request)
        if refusal is not None:
            return refusal
        try:
            open_settings = request.query_params.get("open_settings", "false").lower() in {"1", "true", "yes"}
            return JSONResponse(request_access(capability, open_settings=open_settings), headers={"Cache-Control": "no-store"})
        except ValueError as exc:
            return JSONResponse({"error": said(exc)}, status_code=400)
        except RuntimeError as exc:
            return JSONResponse({"error": said(exc)}, status_code=409)
        except Exception:
            return JSONResponse({"error": tr("The system permission request could not be opened. Open System Settings on the execution computer.", "无法打开系统权限请求。请在执行任务的电脑上打开系统设置。")}, status_code=503)

    @app.get("/api/system/access/process-status")
    def system_access_process_status_api():
        """Authenticated worker-process token status for permission restarts."""
        from openprogram.host.system_access import (
            _in_process_screen_recording_granted,
            needs_permission_restart,
        )
        return JSONResponse(
            content={
                "needs_permission_restart": needs_permission_restart(),
                "screen_recording_in_process": _in_process_screen_recording_granted(),
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/healthz")
    async def healthz():
        """Liveness and product version, available before authentication.

        The desktop shell compares the version with its own after an update.
        It names the product release only, nothing about this machine or user.
        """
        return JSONResponse(content={"status": "ok", "version": await _product_version()})

    @app.get("/healthz/live")
    async def healthz_live(request: Request):
        """Kubernetes unauthenticated O(1) liveness probe."""
        auth = request.scope.get("state", {}).get("authority") if isinstance(request.scope.get("state"), dict) else None
        payload: dict[str, Any] = {"status": "alive"}
        if isinstance(auth, dict) and auth:
            payload["version"] = await _product_version()
            payload["pid"] = os.getpid()
        return JSONResponse(
            content=payload,
            headers={"Cache-Control": "no-store"},
        )

    _readiness_inflight: asyncio.Task[tuple[bool, dict[str, Any]]] | None = None

    async def _compute_deep_readiness_checks() -> tuple[bool, dict[str, Any]]:
        drain = get_drain_state()
        draining = drain.draining
        checked_at = time.time()

        def _check_state_dir() -> bool:
            try:
                from openprogram.state.paths import get_state_dir

                sd = get_state_dir()
                return bool(sd is not None and (sd.exists() or sd.parent.exists()))
            except Exception:
                return False

        def _check_relational_db() -> bool:
            try:
                from openprogram.state.org_hierarchy import get_org_hierarchy_store

                org_store = get_org_hierarchy_store()
                with org_store._lock:
                    cur = org_store._conn.execute("SELECT 1")
                    row = cur.fetchone() if cur is not None else None
                return row is not None
            except Exception:
                return False

        def _check_state_backend() -> bool:
            try:
                from openprogram.state.backend_adapter import get_state_backend_adapter

                get_state_backend_adapter().get("__healthz__", "probe")
                return True
            except Exception:
                return False

        def _check_worker_fleet() -> dict[str, Any]:
            try:
                from openprogram.operations.worker.fleet import get_worker_registry

                reg = get_worker_registry()
                workers = reg.list_workers(include_dead=False)
                return {"ok": True, "active_workers": len(workers), "draining": draining}
            except Exception:
                return {"ok": True, "active_workers": 0, "draining": draining}

        async def _timed(fn, default):
            try:
                return await asyncio.wait_for(asyncio.to_thread(fn), timeout=1.5)
            except Exception:
                return default

        state_ok, db_ok, kv_ok, fleet_info = await asyncio.gather(
            _timed(_check_state_dir, False),
            _timed(_check_relational_db, False),
            _timed(_check_state_backend, False),
            _timed(_check_worker_fleet, {"ok": True, "active_workers": 0, "draining": draining}),
        )
        ready = (not draining) and bool(state_ok) and bool(db_ok) and bool(kv_ok)
        status_label = "draining" if draining else ("ready" if ready else "not_ready")
        payload = {
            "status": status_label,
            "inflight": drain.inflight,
            "checked_at": checked_at,
            "checks": {
                "state_dir": bool(state_ok),
                "relational_db": bool(db_ok),
                "state_backend": bool(kv_ok),
                "draining": draining,
                "worker_fleet": fleet_info,
            },
        }
        return ready, payload

    async def _run_deep_readiness_checks() -> tuple[bool, dict[str, Any]]:
        nonlocal _readiness_inflight
        task = _readiness_inflight
        if task is None or task.done():
            task = asyncio.create_task(_compute_deep_readiness_checks())
            _readiness_inflight = task
        try:
            return await asyncio.shield(task)
        finally:
            if _readiness_inflight is task and task.done():
                _readiness_inflight = None

    @app.get("/readyz")
    @app.get("/healthz/ready")
    async def readyz(request: Request):
        """Deep Kubernetes readiness probe across draining state, state dir, relational DB & KV backend."""
        ready, full_payload = await _run_deep_readiness_checks()
        auth = request.scope.get("state", {}).get("authority") if isinstance(request.scope.get("state"), dict) else None
        is_authed = isinstance(auth, dict) and bool(auth)
        if is_authed:
            payload = full_payload
        else:
            checks = full_payload.get("checks") if isinstance(full_payload.get("checks"), dict) else {}
            payload = {
                "status": full_payload["status"],
                "checks": {
                    "state_dir": bool(checks.get("state_dir")),
                    "relational_db": bool(checks.get("relational_db")),
                    "state_backend": bool(checks.get("state_backend")),
                    "draining": bool(checks.get("draining")),
                },
            }
        return JSONResponse(
            content=payload,
            status_code=200 if ready else 503,
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/system/reload")
    async def system_config_reload(request: Request):
        """Hot-reload configuration and push live updates to rate limiters and spend caps."""
        from dataclasses import asdict
        from openprogram.interfaces.server.rbac import authorize_route_actor
        from openprogram.interfaces.server.server import register_server_reload_hooks
        from openprogram.operations.worker.config_reloader import get_config_reloader

        _, _, err_code = authorize_route_actor(request, "system:reload")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)

        reloader = get_config_reloader()
        register_server_reload_hooks(reloader)
        report = await asyncio.to_thread(reloader.reload)
        return JSONResponse(
            content={"ok": not report.errors, **asdict(report)},
            status_code=400 if report.errors else 200,
        )

    @app.get("/api/diagnostics")
    def runtime_diagnostics(request: Request):
        """Authenticated runtime and storage diagnostics."""
        import time as _time
        from openprogram.interfaces.server import server as _s

        info: dict = {
            "status": "ok",
            "checked_at": _time.time(),
            "uptime_seconds": int(_time.time() - _s.serving_since()),
            "revision": _head_sha(),
            "installed_revision": _installed_revision(),
            "runtime_version": _runtime_version(),
            "subsystems": _subsystems(),
            "boot_complete": _boot_complete(),
            "worker_pid": os.getpid(),
            "principal_id": getattr(request.state, "authority", {}).get("principal_id"),
        }
        delivery_summary = _ws_delivery_summary(_s)
        info["websocket_delivery"] = delivery_summary
        try:
            from openprogram.runtime.context.session_database import default_db

            db = default_db()
            info["database_ok"] = True
            info["has_visible_sessions"] = bool(db.list_sessions(limit=1))
        except Exception as exc:  # noqa: BLE001
            info["database_ok"] = False
            info["database_error"] = f"{type(exc).__name__}: {exc}"
            info["status"] = "degraded"
        try:
            from openprogram.programs import list_registered_agent_tools

            info["registered_tool_count"] = len(list_registered_agent_tools())
        except Exception:  # noqa: BLE001
            info["registered_tool_count"] = 0
        try:
            from openprogram.state.backend_adapter import get_state_backend_adapter

            info["state_backend"] = get_state_backend_adapter().health_check()
        except Exception as exc:  # noqa: BLE001
            info["state_backend"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        try:
            from openprogram.operations.worker.runner import get_webhook_worker_status

            info["webhook_worker"] = get_webhook_worker_status()
        except Exception as exc:  # noqa: BLE001
            info["webhook_worker"] = {"running": False, "error": f"{type(exc).__name__}: {exc}"}
        try:
            from openprogram.state.trace_context import current_traceparent

            info["otel"] = {"trace_context_active": current_traceparent() is not None}
        except Exception:  # noqa: BLE001
            info["otel"] = {"trace_context_active": False}
        try:
            from openprogram.runtime.conversation.run_control import active_turn_count
            from openprogram.runtime.execution.store import default_store as execution_store
            from openprogram.runtime.jobs.resource_governance import ResourceGovernor
            from openprogram.models.usage.ledger import default_ledger

            active_turns = int(active_turn_count())
            active_executions = sum(
                1
                for item in execution_store().list_nonterminal()
                if item.current_attempt_id is not None
                or item.status.value in {"running", "pausing", "cancelling"}
            )
            live_jobs = bool(ResourceGovernor(default_ledger).has_live_jobs())
            info["active_work"] = {
                "running": bool(active_turns or active_executions or live_jobs),
                "turns": active_turns,
                "executions": active_executions,
                "live_jobs": live_jobs,
            }
        except Exception:  # noqa: BLE001
            info["active_work"] = {"running": False, "turns": 0, "executions": 0, "live_jobs": False}
        return JSONResponse(content=info)

    @app.get("/api/system/workers")
    async def list_worker_fleet(request: Request):
        """List healthy registered backend workers and queue depths."""
        denied = _deny_without_read_scope(request)
        if denied is not None:
            return denied
        from openprogram.operations.worker.fleet import get_worker_registry
        from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope

        authority = (request.scope.get("state") or {}).get("authority")
        can_see_host = not (
            isinstance(authority, dict)
            and (
                authority.get("speaker_kind") in SCOPED_SPEAKER_KINDS
                or authority.get("authority_tier") != "owner"
            )
            and not authority_has_scope(authority, "system:reload")
        )
        reg = get_worker_registry()
        workers, summary = await asyncio.to_thread(
            lambda: (reg.list_workers(), reg.cluster_summary()),
        )
        serialized = []
        for w in workers:
            d = w.to_dict()
            if not can_see_host:
                d.pop("host", None)
                d.pop("pid", None)
            serialized.append(d)
        return JSONResponse({
            "workers": serialized,
            "summary": summary,
        })

    @app.post("/api/system/workers/{worker_id}/drain")
    async def drain_worker_node(worker_id: str, request: Request):
        """Mark a worker node as draining so peers stop dispatching new work to it."""
        from openprogram.interfaces.server.rbac import authorize_route_actor
        from openprogram.operations.worker.fleet import get_worker_registry

        _, _, err_code = authorize_route_actor(request, "system:reload")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        updated = await asyncio.to_thread(get_worker_registry().mark_draining, worker_id)
        if updated is None:
            return JSONResponse({"error": tr(f"unknown worker: {worker_id}", f"没有这个 Worker：{worker_id}")}, status_code=404)
        return JSONResponse({"ok": True, "worker": updated.to_dict()})

    @app.post("/api/system/drain")
    async def drain_local_worker(request: Request):
        """Enter graceful drain mode and await active turns/tunnels/PTYs up to timeout_s."""
        import math
        from openprogram.interfaces.server.rbac import authorize_route_actor
        from openprogram.operations.worker.runner import drain_active_work, register_worker_drain_callback

        _, _, err_code = authorize_route_actor(request, "system:reload")
        if err_code:
            return JSONResponse({"error": "unauthorized" if err_code == 401 else "forbidden"}, status_code=err_code)
        timeout_s: float | None = None
        raw_body = await request.body()
        if raw_body.strip():
            try:
                body = await request.json()
            except ValueError:
                return JSONResponse({"error": "invalid JSON body"}, status_code=400)
            if not isinstance(body, dict):
                return JSONResponse({"error": "request body must be a JSON object"}, status_code=400)
            if "timeout_s" in body and body["timeout_s"] is not None:
                raw_t = body["timeout_s"]
                if isinstance(raw_t, bool) or not isinstance(raw_t, (int, float)) or not math.isfinite(float(raw_t)):
                    return JSONResponse({"error": "timeout_s must be a finite number"}, status_code=400)
                timeout_s = max(0.0, min(300.0, float(raw_t)))
        register_worker_drain_callback(get_drain_state().begin_drain)
        get_drain_state().begin_drain()
        summary = await asyncio.to_thread(drain_active_work, timeout_s=timeout_s)
        return JSONResponse({"ok": True, **summary})

    def _deny_without_read_scope(request: Request) -> JSONResponse | None:
        from openprogram.state.authority import authority_has_scope

        authority = (request.scope.get("state") or {}).get("authority")
        if isinstance(authority, dict) and (
            authority.get("speaker_kind") in {"api_key", "oidc", "saml"}
            or authority.get("authority_tier") != "owner"
        ):
            if not authority_has_scope(authority, "read:*"):
                return JSONResponse({"error": "forbidden"}, status_code=403)
        return None

    async def _render_metrics_response(request: Request):
        denied = _deny_without_read_scope(request)
        if denied is not None:
            return denied
        from openprogram.interfaces.server import server as _s
        from openprogram.operations.telemetry.metrics_export import get_metrics_registry

        reg = get_metrics_registry()
        delivery_summary = _ws_delivery_summary(_s)
        reg.set_gauge("openprogram_ws_connections", float(delivery_summary["connections"]))
        reg.set_gauge("openprogram_ws_queued_frames", float(delivery_summary["queue_frames"]))
        try:
            from openprogram.operations.worker.fleet import get_worker_registry

            summary = await asyncio.to_thread(get_worker_registry().cluster_summary)
            total_w = int(summary.get("total", 0))
            healthy_w = int(summary.get("healthy", 0))
            stale_w = max(0, total_w - healthy_w)
            queues = summary.get("queues") or {}
            q_depth = sum(
                int(q.get("ready", 0))
                for q in queues.values()
                if isinstance(q, dict)
            )
            reg.set_gauge("openprogram_worker_fleet_total", float(total_w))
            reg.set_gauge("openprogram_worker_fleet_healthy", float(healthy_w))
            reg.set_gauge("openprogram_worker_fleet_draining", float(summary.get("draining", 0)))
            reg.set_gauge("openprogram_worker_fleet_stale", float(stale_w))
            reg.set_gauge("openprogram_worker_fleet_active_jobs", float(summary.get("active_jobs", 0)))
            reg.set_gauge("openprogram_worker_fleet_capacity", float(summary.get("total_capacity", 0)))
            reg.set_gauge("openprogram_worker_queue_depth", float(q_depth))
        except Exception:
            _log.debug("worker fleet metrics skipped", exc_info=True)
        try:
            from openprogram.models.providers.streaming.routing import get_adaptive_model_router

            routes = get_adaptive_model_router().snapshot()
            degraded_total = 0
            for row in routes:
                lbls = {"provider": str(row["provider"]), "model": str(row["model_id"])}
                reg.set_gauge("openprogram_provider_ewma_latency_ms", float(row["ewma_latency_ms"]), labels=lbls)
                reg.set_gauge("openprogram_provider_p95_latency_ms", float(row.get("p95_latency_ms", row["ewma_latency_ms"])), labels=lbls)
                reg.set_gauge("openprogram_provider_ewma_error_rate", float(row["ewma_error_rate"]), labels=lbls)
                reg.set_gauge("openprogram_provider_cache_hit_rate", float(row.get("ewma_cache_hit_rate", 0.0)), labels=lbls)
                degraded = 1 if row.get("degraded") else 0
                degraded_total += degraded
                reg.set_gauge("openprogram_provider_degraded", float(degraded), labels=lbls)
            reg.set_gauge("openprogram_provider_routes_degraded_total", float(degraded_total))
        except Exception:
            _log.debug("adaptive router metrics skipped", exc_info=True)
        body = reg.render_prometheus()
        return PlainTextResponse(
            content=body,
            media_type="text/plain; version=0.0.4; charset=utf-8",
        )

    @app.get("/api/metrics")
    async def prometheus_metrics(request: Request):
        """Authenticated Prometheus text exposition metrics."""
        return await _render_metrics_response(request)

    @app.get("/metrics")
    async def standard_prometheus_metrics(request: Request):
        """Standard Prometheus ``/metrics`` scrape endpoint enforcing read scope."""
        return await _render_metrics_response(request)

    @app.get("/api/system/events/catalog")
    def event_catalog_api(request: Request):
        """Canonical JSON Schema registry for webhook and SSE events."""
        denied = _deny_without_read_scope(request)
        if denied is not None:
            return denied
        from openprogram.runtime.events.catalog import get_event_catalog

        return JSONResponse(get_event_catalog())

    @app.get("/api/system/contracts/typescript")
    def typescript_contracts_api(request: Request):
        """Generated TypeScript interfaces for events and REST API routes."""
        denied = _deny_without_read_scope(request)
        if denied is not None:
            return denied
        from openprogram.runtime.events.catalog import render_typescript_contracts

        ts_body = render_typescript_contracts(app.openapi())
        return PlainTextResponse(content=ts_body, media_type="text/typescript; charset=utf-8")

    @app.get("/api/system/contracts/openapi")
    def openapi_contract_bundle_api(request: Request):
        """OpenAPI schema augmented with canonical x-openprogram-event-catalog."""
        denied = _deny_without_read_scope(request)
        if denied is not None:
            return denied
        from openprogram.runtime.events.catalog import get_event_catalog

        schema = dict(app.openapi())
        schema["x-openprogram-event-catalog"] = get_event_catalog()
        return JSONResponse(schema)


def _ws_delivery_summary(server_mod) -> dict[str, Any]:
    with server_mod._ws_lock:
        connections = list(server_mod._ws_connections)
    delivery = [
        metrics
        for connection in connections
        if isinstance(
            metrics := getattr(connection, "delivery_metrics", None),
            dict,
        )
    ]
    return {
        "connections": len(connections),
        "managed_connections": len(delivery),
        "queue_frames": sum(int(row["queue_frames"]) for row in delivery),
        "queue_bytes": sum(int(row["queue_bytes"]) for row in delivery),
        "oldest_age": max(
            (float(row["oldest_age"]) for row in delivery), default=0.0
        ),
        "coalesced": sum(int(row["coalesced"]) for row in delivery),
        "dropped": sum(int(row["dropped"]) for row in delivery),
        "send_failures": sum(int(row["send_failures"]) for row in delivery),
    }


class ServerDrainState:
    """Tracks in-flight HTTP requests and coordinates bounded graceful shutdown draining."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._inflight = 0
        self._draining = False
        self._drained_cond = threading.Condition(self._lock)

    @property
    def inflight(self) -> int:
        with self._lock:
            return self._inflight

    @property
    def draining(self) -> bool:
        with self._lock:
            return self._draining

    def begin_drain(self) -> None:
        with self._lock:
            self._draining = True

    def reset(self) -> None:
        with self._lock:
            self._draining = False
            self._inflight = 0
            self._drained_cond.notify_all()

    def enter_request(self) -> bool:
        with self._lock:
            if self._draining:
                return False
            self._inflight += 1
            return True

    def exit_request(self) -> None:
        with self._lock:
            if self._inflight > 0:
                self._inflight -= 1
            if self._inflight == 0:
                self._drained_cond.notify_all()

    def _wait_sync(self, timeout_s: float) -> bool:
        with self._drained_cond:
            if self._inflight == 0:
                return True
            return self._drained_cond.wait_for(lambda: self._inflight == 0, timeout=max(0.05, float(timeout_s)))

    async def wait_drained(self, timeout_s: float = 5.0) -> bool:
        if self.inflight == 0:
            return True
        return await asyncio.to_thread(self._wait_sync, timeout_s)


class InflightDrainMiddleware:
    """ASGI middleware tracking in-flight HTTP calls and rejecting traffic while draining."""

    def __init__(
        self,
        app,
        *,
        drain_state: ServerDrainState | None = None,
        bypass_paths: tuple[str, ...] = ("/healthz", "/readyz", "/healthz/live", "/healthz/ready"),
    ) -> None:
        self.app = app
        self._drain = drain_state or get_drain_state()
        self._bypass = frozenset(bypass_paths)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        if str(scope.get("path") or "") in self._bypass:
            await self.app(scope, receive, send)
            return
        if not self._drain.enter_request():
            resp = JSONResponse(
                {"error": "server_draining"},
                status_code=503,
                headers={"Retry-After": "5", "Cache-Control": "no-store"},
            )
            await resp(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)
        finally:
            self._drain.exit_request()


_DRAIN_LOCK = threading.Lock()
_DRAIN_STATE: ServerDrainState | None = None


def get_drain_state() -> ServerDrainState:
    global _DRAIN_STATE
    with _DRAIN_LOCK:
        if _DRAIN_STATE is None:
            _DRAIN_STATE = ServerDrainState()
        return _DRAIN_STATE


def reset_drain_state() -> None:
    get_drain_state().reset()
