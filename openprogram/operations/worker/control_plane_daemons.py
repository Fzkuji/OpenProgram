"""Supervised background control-plane daemons for workflows, timers, swarms, batches, and routing."""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, replace
import logging
import os
import threading
import time
from typing import Any, Awaitable, Callable

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ControlPlaneTickReport:
    """Counts and non-fatal errors produced by one control-plane daemon tick."""

    timers_fired: int = 0
    workflows_processed: int = 0
    swarms_dispatched: int = 0
    batches_executed: int = 0
    router_routes_synced: int = 0
    mesh_peers_synced: int = 0
    mesh_outbox_flushed: int = 0
    mesh_leases_reaped: int = 0
    mesh_workspace_pairs_synced: int = 0
    mesh_inference_models_synced: int = 0
    sandboxes_hibernated: int = 0
    forge_bindings_polled: int = 0
    forge_webhooks_processed: int = 0
    errors: tuple[str, ...] = ()


class ControlPlaneDaemons:
    """Drains due workflow timers, queued workflows/swarms, pending batches, and shared router SLAs."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        interval_s: float = 1.0,
        router_sync_interval_s: float = 15.0,
        max_workflows_per_tick: int = 4,
        max_swarms_per_tick: int = 2,
        max_batches_per_tick: int = 2,
        max_concurrent_swarms: int = 4,
        max_concurrent_batches: int = 4,
        batch_concurrency: int = 4,
        background_jobs: bool = False,
        workflow_engine: Any = None,
        swarm_orchestrator: Any = None,
        swarm_executor: Callable[..., Any] | None = None,
        batch_store: Any = None,
        file_store: Any = None,
        batch_executor_factory: Callable[[dict[str, Any]], Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]]] | None = None,
        fleet_registry: Any = None,
        adaptive_router: Any = None,
        mesh_coordinator: Any = None,
        mesh_sync_interval_s: float = 10.0,
        forge_poll_interval_s: float = 30.0,
        p2p_probe_interval_s: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.worker_id = str(worker_id or f"worker-{os.getpid()}").strip() or f"worker-{os.getpid()}"
        self.interval_s = max(0.1, float(interval_s))
        self.router_sync_interval_s = max(0.5, float(router_sync_interval_s))
        self.mesh_sync_interval_s = max(0.2, float(mesh_sync_interval_s))
        self.forge_poll_interval_s = max(0.5, float(forge_poll_interval_s))
        self.p2p_probe_interval_s = max(1.0, float(p2p_probe_interval_s))
        self.max_workflows_per_tick = max(1, int(max_workflows_per_tick))
        self.max_swarms_per_tick = max(1, int(max_swarms_per_tick))
        self.max_batches_per_tick = max(1, int(max_batches_per_tick))
        self.max_concurrent_swarms = max(1, int(max_concurrent_swarms))
        self.max_concurrent_batches = max(1, int(max_concurrent_batches))
        self.batch_concurrency = max(1, int(batch_concurrency))
        self.background_jobs = bool(background_jobs)
        self._workflow_engine = workflow_engine
        self._swarm_orchestrator = swarm_orchestrator
        self._swarm_executor = swarm_executor
        self._batch_store = batch_store
        self._file_store = file_store
        self._batch_executor_factory = batch_executor_factory
        self._fleet_registry = fleet_registry
        self._adaptive_router = adaptive_router
        self._mesh_coordinator = mesh_coordinator
        self._clock = clock
        self._last_router_sync: float = -1e9
        self._last_mesh_sync: float = -1e9
        self._last_forge_poll: float = -1e9
        self._last_p2p_probe: float = -1e9
        self._active_jobs = 0
        self._jobs_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._async_stop: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._inflight_swarms: set[str] = set()
        self._inflight_batches: set[str] = set()
        self._last_wake_flush: dict[str, float] = {}
        self._p2p_bound: Any = None
        self._p2p_tcp_bound: Any = None
        self._approval_push_dirty = False
        self._relay_pool: Any = None
        self._relay_channel: Any = None

    def active_jobs_count(self) -> int:
        with self._jobs_lock:
            return self._active_jobs

    @staticmethod
    def _drain_warm_pool_safe() -> None:
        from openprogram.host.backend import docker as docker_mod

        pool = getattr(docker_mod, "_WARM_POOL", None)
        if pool is not None:
            pool.drain_idle()

    def _begin_job(self) -> None:
        with self._jobs_lock:
            self._active_jobs += 1

    def _end_job(self) -> None:
        with self._jobs_lock:
            self._active_jobs = max(0, self._active_jobs - 1)

    def _resolve_workflow_engine(self) -> Any:
        if self._workflow_engine is not None:
            return self._workflow_engine
        from openprogram.runtime.execution.workflow_engine import get_workflow_engine

        return get_workflow_engine()

    def _resolve_swarm_orchestrator(self) -> Any:
        if self._swarm_orchestrator is not None:
            return self._swarm_orchestrator
        from openprogram.runtime.conversation.peer_agents.swarm_orchestrator import (
            get_swarm_orchestrator,
        )

        return get_swarm_orchestrator()

    def _resolve_batch_store(self) -> Any | None:
        if self._batch_store is not None:
            return self._batch_store
        from openprogram.state.api_batches import _DEFAULT_BATCH_STORE, get_batch_job_store
        from openprogram.state.paths import get_state_dir
        from openprogram.state.relational import configured_relational_dialect

        if (
            _DEFAULT_BATCH_STORE is not None
            or (get_state_dir() / "api_batches" / "batches.db").exists()
            or configured_relational_dialect() == "postgres"
        ):
            return get_batch_job_store()
        return None

    def _resolve_file_store(self) -> Any | None:
        if self._file_store is not None:
            return self._file_store
        from openprogram.state.api_files import get_api_file_store

        return get_api_file_store()

    def _resolve_fleet_registry(self) -> Any | None:
        if self._fleet_registry is not None:
            return self._fleet_registry
        from openprogram.operations.worker import fleet as _fleet_mod

        if getattr(_fleet_mod, "_DEFAULT_FLEET", None) is not None:
            return _fleet_mod.get_worker_registry()
        return None

    def _resolve_router(self) -> Any | None:
        if self._adaptive_router is not None:
            return self._adaptive_router
        from openprogram.models.providers.streaming.routing import get_adaptive_model_router

        return get_adaptive_model_router()

    def _is_worker_draining(self, fleet_reg: Any) -> bool:
        if fleet_reg is None:
            return False
        for w in fleet_reg.list_workers(include_stale=True):
            if w.worker_id == self.worker_id:
                return bool(w.draining)
        return False

    def register_local_worker(
        self,
        fleet_reg: Any,
        *,
        capabilities: tuple[str, ...] = ("workflows", "swarms", "sandboxes"),
    ) -> Any:
        """Register this daemon worker in ``fleet_reg`` with region/zone/GPU placement env vars."""
        if fleet_reg is None:
            return None
        region = os.environ.get("OPENPROGRAM_WORKER_REGION", "").strip().lower()
        zone = os.environ.get("OPENPROGRAM_WORKER_ZONE", "").strip().lower()
        gpu_type = os.environ.get("OPENPROGRAM_WORKER_GPU_TYPE", "").strip().lower()
        raw_gpu = os.environ.get("OPENPROGRAM_WORKER_GPU_COUNT", "0").strip()
        try:
            gpu_count = max(0, int(raw_gpu or 0))
        except ValueError:
            gpu_count = 0
        labels: dict[str, str] = {}
        raw_labels = os.environ.get("OPENPROGRAM_WORKER_LABELS", "").strip()
        if raw_labels:
            import json as _json

            parsed = None
            with contextlib.suppress(ValueError):
                parsed = _json.loads(raw_labels)
            if isinstance(parsed, dict):
                labels = {str(k).strip(): str(v).strip() for k, v in parsed.items() if str(k).strip()}
            else:
                for pair in raw_labels.split(","):
                    if "=" in pair:
                        k, v = pair.split("=", 1)
                        if k.strip():
                            labels[k.strip()] = v.strip()
        return fleet_reg.register(
            self.worker_id,
            capabilities=capabilities,
            region=region,
            zone=zone,
            gpu_type=gpu_type,
            gpu_count=gpu_count,
            labels=labels,
        )

    def _should_accept_swarm_dispatch(
        self,
        fleet_reg: Any,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
    ) -> bool:
        if fleet_reg is None:
            return True
        req_region = os.environ.get("OPENPROGRAM_WORKER_REGION", "").strip().lower() or None
        selected = fleet_reg.select_worker(
            capability="swarms",
            region=req_region,
            org_id=org_id,
            workspace_id=workspace_id,
        )
        if selected is None:
            # If tenant residency explicitly forbids every region or our region, do not claim!
            if org_id or workspace_id:
                return False
            return True
        if selected.worker_id == self.worker_id:
            return True
        workers = fleet_reg.list_workers(include_stale=False)
        known = {w.worker_id for w in workers}
        return self.worker_id not in known

    async def _drain_workflows_and_timers(self, wf_engine: Any) -> tuple[int, int, list[str]]:
        timers_fired = 0
        workflows_processed = 0
        errors: list[str] = []

        try:
            self._begin_job()
            try:
                fired = await wf_engine.process_due_timers(limit=self.max_workflows_per_tick * 2)
                timers_fired = sum(1 for item in fired if item.get("status") != "failed")
            finally:
                self._end_job()
        except Exception as exc:
            errors.append(f"workflow_timers: {type(exc).__name__}: {exc}")
            _log.debug("control plane timer drain failed", exc_info=True)

        for _ in range(self.max_workflows_per_tick):
            self._begin_job()
            try:
                outcome = await wf_engine.process_next_queued_workflow(consumer=self.worker_id)
            except Exception as exc:
                errors.append(f"workflow_queue: {type(exc).__name__}: {exc}")
                _log.debug("control plane workflow queue drain failed", exc_info=True)
                break
            finally:
                self._end_job()
            if outcome is None:
                break
            workflows_processed += 1

        return timers_fired, workflows_processed, errors

    def _track_task(self, task: asyncio.Task[Any]) -> None:
        self._active_tasks.add(task)

        def _on_done(done_task: asyncio.Task[Any]) -> None:
            self._active_tasks.discard(done_task)
            if not done_task.cancelled():
                exc = done_task.exception()
                if exc is not None:
                    _log.debug("control plane background job failed: %s", exc, exc_info=exc)

        task.add_done_callback(_on_done)

    async def drain_active_tasks(self, *, timeout_s: float = 5.0) -> int:
        """Wait for or cancel in-flight background swarm/batch tasks cleanly."""
        tasks = [t for t in list(self._active_tasks) if not t.done()]
        if not tasks:
            return 0
        done, pending = await asyncio.wait(tasks, timeout=max(0.05, float(timeout_s)))
        for p in pending:
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return len(done) + len(pending)

    async def _drain_swarms(
        self,
        orchestrator: Any,
        fleet_reg: Any,
        *,
        background: bool = False,
    ) -> tuple[int, list[str]]:
        if self._swarm_executor is None:
            return 0, []
        dispatched = 0
        errors: list[str] = []
        try:
            queued = await asyncio.to_thread(orchestrator.list_swarms)
        except Exception as exc:
            errors.append(f"swarm_list: {type(exc).__name__}: {exc}")
            return 0, errors

        inline_coros: list[Any] = []
        inline_ids: list[str] = []
        try:
            for rec in queued:
                if rec.status != "queued" or rec.swarm_id in self._inflight_swarms:
                    continue
                if dispatched >= self.max_swarms_per_tick:
                    break
                if len(self._inflight_swarms) >= self.max_concurrent_swarms:
                    break
                can_take = await asyncio.to_thread(
                    self._should_accept_swarm_dispatch,
                    fleet_reg,
                    org_id=getattr(rec, "org_id", None),
                    workspace_id=getattr(rec, "workspace_id", None),
                )
                if not can_take:
                    continue
                sid = rec.swarm_id
                self._inflight_swarms.add(sid)
                self._begin_job()

                def _cleanup_swarm(swarm_id: str = sid, once: list[bool] = [False]) -> None:  # noqa: B006
                    if once[0]:
                        return
                    once[0] = True
                    self._inflight_swarms.discard(swarm_id)
                    self._end_job()

                async def _run_one(
                    swarm_id: str = sid,
                    cleanup: Callable[[], None] = _cleanup_swarm,
                ) -> None:
                    def _lazy_placement_resolver(spec: Any, ctx: dict[str, Any]) -> dict[str, Any] | None:
                        if not getattr(spec, "placement", None):
                            return None
                        from openprogram.operations.mesh.scheduler import get_mesh_compute_scheduler

                        return get_mesh_compute_scheduler().make_swarm_placement_resolver()(spec, ctx)

                    async def _lazy_placement_releaser(lease_id: str) -> None:
                        from openprogram.operations.mesh.scheduler import get_mesh_compute_scheduler

                        await asyncio.to_thread(
                            get_mesh_compute_scheduler().release,
                            lease_id,
                            reason="swarm_task_done",
                        )

                    try:
                        await orchestrator.run_swarm(
                            swarm_id,
                            executor=self._swarm_executor,
                            consumer=self.worker_id,
                            placement_resolver=_lazy_placement_resolver,
                            placement_releaser=_lazy_placement_releaser,
                        )
                    except Exception as exc:
                        if background:
                            _log.debug("control plane swarm dispatch failed for %s", swarm_id, exc_info=True)
                        else:
                            errors.append(f"swarm_run({swarm_id}): {type(exc).__name__}: {exc}")
                    finally:
                        cleanup()

                if background:
                    task = asyncio.create_task(_run_one(), name=f"cp-swarm-{sid}")
                    task.add_done_callback(lambda _t, cleanup=_cleanup_swarm: cleanup())
                    self._track_task(task)
                else:
                    inline_coros.append(_run_one())
                    inline_ids.append(sid)
                dispatched += 1

            if inline_coros:
                coros_to_run = inline_coros
                inline_coros = []
                inline_ids = []
                await asyncio.gather(*coros_to_run)
        finally:
            for coro in inline_coros:
                coro.close()
            for sid in inline_ids:
                self._inflight_swarms.discard(sid)
                self._end_job()
        return dispatched, errors

    async def _drain_batches(
        self,
        batch_store: Any,
        file_store: Any,
        *,
        background: bool = False,
    ) -> tuple[int, list[str]]:
        executed = 0
        errors: list[str] = []
        if batch_store is None or self._batch_executor_factory is None:
            return 0, errors

        inline_coros: list[Any] = []
        inline_bids: list[str] = []
        try:
            for _ in range(self.max_batches_per_tick):
                if len(self._inflight_batches) >= self.max_concurrent_batches:
                    break
                try:
                    claimed = await asyncio.to_thread(
                        batch_store.claim_next_pending_batch,
                        worker_id=self.worker_id,
                    )
                except Exception as exc:
                    errors.append(f"batch_claim: {type(exc).__name__}: {exc}")
                    break
                if claimed is None:
                    break
                bid = str(claimed["id"])
                if bid in self._inflight_batches:
                    continue
                self._inflight_batches.add(bid)
                self._begin_job()

                def _cleanup_batch(batch_id: str = bid, once: list[bool] = [False]) -> None:  # noqa: B006
                    if once[0]:
                        return
                    once[0] = True
                    self._inflight_batches.discard(batch_id)
                    self._end_job()

                async def _run_batch(
                    rec: dict[str, Any] = claimed,
                    batch_id: str = bid,
                    cleanup: Callable[[], None] = _cleanup_batch,
                ) -> None:
                    try:
                        executor = self._batch_executor_factory(rec)
                        await batch_store.execute_batch_async(
                            batch_id,
                            executor,
                            file_store=file_store,
                            max_concurrency=self.batch_concurrency,
                            already_claimed=True,
                        )
                    except Exception as exc:
                        if background:
                            _log.debug("control plane batch execution failed for %s", batch_id, exc_info=True)
                        else:
                            errors.append(f"batch_exec({batch_id}): {type(exc).__name__}: {exc}")
                    finally:
                        cleanup()

                if background:
                    task = asyncio.create_task(_run_batch(), name=f"cp-batch-{bid}")
                    task.add_done_callback(lambda _t, cleanup=_cleanup_batch: cleanup())
                    self._track_task(task)
                else:
                    inline_coros.append(_run_batch())
                    inline_bids.append(bid)
                executed += 1

            if inline_coros:
                coros_to_run = inline_coros
                inline_coros = []
                inline_bids = []
                await asyncio.gather(*coros_to_run)
        finally:
            for coro in inline_coros:
                coro.close()
            for bid in inline_bids:
                self._inflight_batches.discard(bid)
                self._end_job()
        return executed, errors

    async def _sync_router_if_due(self, router: Any) -> tuple[int, list[str]]:
        if router is None:
            return 0, []
        now = float(self._clock())
        if (now - self._last_router_sync) < self.router_sync_interval_s:
            return 0, []
        try:
            synced = int(await asyncio.to_thread(router.sync_from_shared))
            self._last_router_sync = now
            return synced, []
        except Exception as exc:
            return 0, [f"router_sync: {type(exc).__name__}: {exc}"]

    async def run_once(self, *, background_jobs: bool | None = None) -> ControlPlaneTickReport:
        """Execute one non-blocking control-plane orchestration cycle across all queues."""
        eff_bg = self.background_jobs if background_jobs is None else bool(background_jobs)
        errors: list[str] = []
        fleet_reg = await asyncio.to_thread(self._resolve_fleet_registry)
        draining = False
        try:
            draining = await asyncio.to_thread(self._is_worker_draining, fleet_reg)
        except Exception as exc:
            errors.append(f"fleet_drain_check: {type(exc).__name__}: {exc}")

        timers_fired = 0
        workflows_processed = 0
        swarms_dispatched = 0
        batches_executed = 0
        forge_polled = 0
        forge_wh_processed = 0

        if not draining:
            with contextlib.suppress(Exception):
                from openprogram.operations.audit_outbox import get_audit_outbox_store

                await asyncio.to_thread(
                    get_audit_outbox_store().drain_to_webhooks,
                    limit=20,
                    worker_id=self.worker_id,
                )
            wf_engine = self._resolve_workflow_engine()
            timers_fired, workflows_processed, wf_errs = await self._drain_workflows_and_timers(wf_engine)
            errors.extend(wf_errs)

            orchestrator = self._resolve_swarm_orchestrator()
            swarms_dispatched, sw_errs = await self._drain_swarms(
                orchestrator, fleet_reg, background=eff_bg
            )
            errors.extend(sw_errs)

            batch_store = await asyncio.to_thread(self._resolve_batch_store)
            if batch_store is not None and self._batch_executor_factory is not None:
                file_store = await asyncio.to_thread(self._resolve_file_store)
                batches_executed, b_errs = await self._drain_batches(
                    batch_store, file_store, background=eff_bg
                )
                errors.extend(b_errs)

            self._begin_job()
            try:
                forge_polled, forge_errs = await self._poll_forge_if_due()
                errors.extend(forge_errs)

                forge_wh_processed, forge_wh_errs = await self._drain_forge_webhooks()
                errors.extend(forge_wh_errs)
            finally:
                self._end_job()

        router = self._resolve_router()
        router_synced, r_errs = await self._sync_router_if_due(router)
        errors.extend(r_errs)

        try:
            await asyncio.to_thread(self._drain_warm_pool_safe)
        except Exception as exc:
            errors.append(f"warm_pool_drain: {type(exc).__name__}: {exc}")

        mesh_synced, mesh_flushed, mesh_leases_reaped, mesh_pairs_synced, mesh_models_synced, mesh_errs = await self._sync_mesh_if_due()
        errors.extend(mesh_errs)

        sandboxes_hibernated = 0
        try:
            sandboxes_hibernated = await asyncio.to_thread(self._hibernate_idle_sandboxes_safe)
        except Exception as exc:
            errors.append(f"sandbox_hibernate: {type(exc).__name__}: {exc}")

        return ControlPlaneTickReport(
            timers_fired=timers_fired,
            workflows_processed=workflows_processed,
            swarms_dispatched=swarms_dispatched,
            batches_executed=batches_executed,
            router_routes_synced=router_synced,
            mesh_peers_synced=mesh_synced,
            mesh_outbox_flushed=mesh_flushed,
            mesh_leases_reaped=mesh_leases_reaped,
            mesh_workspace_pairs_synced=mesh_pairs_synced,
            mesh_inference_models_synced=mesh_models_synced,
            sandboxes_hibernated=sandboxes_hibernated,
            forge_bindings_polled=forge_polled,
            forge_webhooks_processed=forge_wh_processed,
            errors=tuple(errors),
        )

    @staticmethod
    def _hibernate_idle_sandboxes_safe() -> int:
        from openprogram.operations import sandbox_manager
        from openprogram.state.paths import get_state_dir
        from openprogram.state.relational import configured_relational_dialect

        has_db = (
            sandbox_manager._DEFAULT_MANAGER is not None
            or (get_state_dir() / "sandboxes" / "sandboxes.sqlite").exists()
            or configured_relational_dialect() == "postgres"
        )
        if not has_db:
            return 0
        from openprogram.operations.sandbox_hibernator import get_sandbox_hibernator

        return len(get_sandbox_hibernator().hibernate_idle_sandboxes())

    def _resolve_mesh_coordinator(self) -> Any | None:
        if self._mesh_coordinator is not None:
            return self._mesh_coordinator
        from openprogram.state.paths import get_state_dir
        from openprogram.state.relational import configured_relational_dialect

        has_db = (get_state_dir() / "agents" / "mesh_federation.db").exists()
        if not has_db and configured_relational_dialect() != "postgres":
            return None
        try:
            from openprogram.operations.mesh.coordinator import get_mesh_coordinator

            return get_mesh_coordinator()
        except Exception:
            return None

    async def _handle_peer_wakeup(self, peer_node_id: str, reason: str) -> None:
        coord = await asyncio.to_thread(self._resolve_mesh_coordinator)
        if coord is None:
            return
        with contextlib.suppress(Exception):
            await asyncio.to_thread(coord.store().reset_outbox_backoff_for_peer, peer_node_id)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(coord.flush_outbox(peer_node_id, force_due=True), timeout=10.0)
        with contextlib.suppress(Exception):
            from openprogram.operations.mesh.workspace_sync import sync_all_workspace_pairs

            await asyncio.wait_for(sync_all_workspace_pairs(coord), timeout=10.0)

    def _on_peer_reachable_cb(self, peer_node_id: str, reason: str) -> None:
        loop = self._loop
        if self._stop_event.is_set() or loop is None or loop.is_closed():
            return
        now = time.monotonic()
        with self._lifecycle_lock:
            if (now - self._last_wake_flush.get(peer_node_id, -1e9)) < 3.0:
                return
            if len(self._last_wake_flush) >= 256:
                oldest_key = min(self._last_wake_flush, key=self._last_wake_flush.__getitem__)
                self._last_wake_flush.pop(oldest_key, None)
            self._last_wake_flush[peer_node_id] = now

        def _schedule() -> None:
            if self._stop_event.is_set() or len(self._active_tasks) >= 32:
                return
            task = asyncio.create_task(self._handle_peer_wakeup(peer_node_id, reason))
            self._active_tasks.add(task)
            task.add_done_callback(self._active_tasks.discard)

        with contextlib.suppress(RuntimeError, AttributeError):
            loop.call_soon_threadsafe(_schedule)

    def trigger_mesh_sync(self) -> bool:
        """Reset mesh sync throttle and serialize an immediate daemon tick without racing run_once()."""
        self._last_mesh_sync = 0.0
        self._last_p2p_probe = 0.0
        loop = self._loop
        if self._stop_event.is_set() or loop is None or loop.is_closed():
            return False

        def _kick() -> None:
            if self._stop_event.is_set() or len(self._active_tasks) >= 32:
                return
            for existing in self._active_tasks:
                if existing.get_name() == "cp-mesh-reload-sync" and not existing.done():
                    return
            t = asyncio.create_task(self._sync_mesh_if_due(), name="cp-mesh-reload-sync")
            self._active_tasks.add(t)
            t.add_done_callback(self._active_tasks.discard)

        with contextlib.suppress(RuntimeError, AttributeError):
            loop.call_soon_threadsafe(_kick)
            return True
        return False

    async def _sync_mesh_if_due(self) -> tuple[int, int, int, int, int, list[str]]:
        now = self._clock()
        if (now - self._last_mesh_sync) < self.mesh_sync_interval_s:
            return 0, 0, 0, 0, 0, []
        self._last_mesh_sync = now
        coord = await asyncio.to_thread(self._resolve_mesh_coordinator)
        if coord is None:
            return 0, 0, 0, 0, 0, []
        if hasattr(coord, "get_session_store") and hasattr(coord, "set_session_store") and coord.get_session_store() is None:
            try:
                from openprogram.state.store.session.session_store import shared as _ss_shared

                if _ss_shared._default_store is not None:
                    coord.set_session_store(_ss_shared._default_store)
            except Exception:
                _log.debug("mesh daemon session store attach skipped", exc_info=True)
        if hasattr(coord, "get_relay_rpc") and hasattr(coord, "set_relay_rpc") and coord.get_relay_rpc() is None:
            try:
                from openprogram.operations.mesh.relay_rpc import bootstrap_mesh_relay_rpc

                bootstrap_mesh_relay_rpc(coord, loop=asyncio.get_running_loop(), register_global_hook=True)
            except Exception:
                _log.debug("mesh daemon relay RPC bootstrap skipped", exc_info=True)
        errs: list[str] = []
        leases_reaped = 0
        models_synced = 0
        pairs_synced = 0
        try:
            def _maintain_mesh_compute() -> tuple[int, int]:
                from openprogram.operations.mesh.continuity import (
                    collect_local_runtime_snapshot,
                    get_mesh_continuity_hub,
                )
                from openprogram.operations.mesh.llm_mesh_bridge import get_mesh_inference_bridge
                from openprogram.operations.mesh.telemetry import sync_telemetry_from_crdt

                st = coord.store()
                reaped = st.expire_stale_compute_leases()
                sync_telemetry_from_crdt(st)
                hub = get_mesh_continuity_hub()
                with contextlib.suppress(Exception):
                    hub.sync_from_crdt(st)
                try:
                    snap_now = self._clock()
                    last_snap_at = float(getattr(self, "_last_runtime_snap_at", 0.0))
                    if (snap_now - last_snap_at) >= 15.0:
                        ident = st.get_identity()
                        snap_payload = collect_local_runtime_snapshot(st)
                        hub.publish_runtime_snapshot(
                            ident.node_id,
                            active_processes=snap_payload["active_processes"],
                            listening_ports=snap_payload["listening_ports"],
                            detected_runtimes=snap_payload["detected_runtimes"],
                        )
                        self._last_runtime_snap_at = snap_now
                except Exception:
                    _log.debug("mesh runtime snapshot publish skipped", exc_info=True)
                synced_cnt = 0
                try:
                    pool_res = get_mesh_inference_bridge(st).sync_to_provider_pool()
                    synced_cnt = len(pool_res.get("upserted") or ())
                except Exception:
                    _log.debug("mesh GPU provider pool sync skipped", exc_info=True)
                return reaped, synced_cnt

            leases_reaped, models_synced = await asyncio.to_thread(_maintain_mesh_compute)
        except Exception as exc:
            errs.append(f"mesh_compute_maint: {type(exc).__name__}: {exc}")
        synced = 0
        flushed = 0
        try:
            res = await asyncio.wait_for(coord.sync_all_peers(), timeout=15.0)
            synced = sum(1 for item in res.values() if isinstance(item, dict) and item.get("ok"))
            flushed = sum(
                int(item.get("flushed_outbox") or 0)
                for item in res.values()
                if isinstance(item, dict) and item.get("ok")
            )
        except Exception as exc:
            errs.append(f"mesh_sync: {type(exc).__name__}: {exc}")
        try:
            from openprogram.operations.mesh.workspace_sync import sync_all_workspace_pairs

            ws_res = await asyncio.wait_for(sync_all_workspace_pairs(coord), timeout=15.0)
            pairs_synced = int(ws_res.get("synced") or 0)
            for ws_err in ws_res.get("errors") or ():
                errs.append(f"mesh_workspace_sync: {ws_err}")
        except Exception as exc:
            errs.append(f"mesh_workspace_sync: {type(exc).__name__}: {exc}")
        if (
            os.environ.get("OPENPROGRAM_DISABLE_P2P_AUTOSTART") != "1"
            and os.environ.get("OPENPROGRAM_DISABLE_MESH_WATCH") != "1"
        ):
            try:
                from openprogram.host.backend.mesh import register_mesh_sync_trigger
                from openprogram.operations.mesh.workspace_watcher import get_mesh_workspace_watcher

                watcher = get_mesh_workspace_watcher()
                register_mesh_sync_trigger(watcher.trigger_path)
                await watcher.refresh_watches(coord)
            except Exception:
                _log.debug("mesh workspace watcher refresh skipped", exc_info=True)
        try:
            from openprogram.operations.mesh.approval_bridge import get_mesh_approval_bridge

            await asyncio.to_thread(get_mesh_approval_bridge().publish_local_waits, coord)
        except Exception:
            _log.debug("mesh approval waits publish skipped", exc_info=True)
        try:
            from openprogram.operations.mesh.lan_discovery import get_mesh_lan_discovery

            lan = get_mesh_lan_discovery()
            if os.environ.get("OPENPROGRAM_DISABLE_P2P_AUTOSTART") != "1":
                await lan.start(coord)
            await asyncio.to_thread(lan.announce_once, coord)
        except Exception:
            _log.debug("mesh LAN beacon announce skipped", exc_info=True)
        if os.environ.get("OPENPROGRAM_DISABLE_P2P_AUTOSTART") != "1":
            try:
                from openprogram.operations.mesh.approval_bridge import (
                    get_mesh_approval_bridge,
                    notify_approval_wait_changed,
                    register_p2p_approval_pusher,
                )
                from openprogram.operations.mesh.continuity import register_p2p_continuity_pusher
                from openprogram.runtime.execution.waits import register_wait_change_listener

                cur_loop = asyncio.get_running_loop()

                def _push_continuity_p2p(ev_payload: dict[str, Any]) -> None:
                    if cur_loop.is_closed() or self._stop_event.is_set():
                        return

                    def _schedule() -> None:
                        if cur_loop.is_closed() or self._stop_event.is_set() or len(self._active_tasks) >= 32:
                            return
                        task = cur_loop.create_task(coord.broadcast_continuity_push(ev_payload, timeout_s=1.5))
                        self._track_task(task)

                    with contextlib.suppress(RuntimeError):
                        cur_loop.call_soon_threadsafe(_schedule)

                register_p2p_continuity_pusher(_push_continuity_p2p)

                def _push_approval_p2p(_ev_payload: dict[str, Any]) -> None:
                    if cur_loop.is_closed() or self._stop_event.is_set():
                        return

                    async def _run_coalesced_approval_push() -> None:
                        while not self._stop_event.is_set() and not cur_loop.is_closed():
                            self._approval_push_dirty = False
                            await get_mesh_approval_bridge().push_local_waits_delta(coord)
                            if not self._approval_push_dirty:
                                break

                    def _schedule_approval() -> None:
                        if cur_loop.is_closed() or self._stop_event.is_set() or len(self._active_tasks) >= 32:
                            return
                        for existing in self._active_tasks:
                            if existing.get_name() == "cp-mesh-approval-push" and not existing.done():
                                self._approval_push_dirty = True
                                return
                        task = cur_loop.create_task(
                            _run_coalesced_approval_push(),
                            name="cp-mesh-approval-push",
                        )
                        self._track_task(task)

                    with contextlib.suppress(RuntimeError):
                        cur_loop.call_soon_threadsafe(_schedule_approval)

                register_p2p_approval_pusher(_push_approval_p2p)
                register_wait_change_listener(notify_approval_wait_changed)
            except Exception:
                _log.debug("mesh P2P continuity/approval pusher bind skipped", exc_info=True)
            try:
                from openprogram.operations.mesh.p2p_nat import configured_turn_ice_server
                from openprogram.operations.mesh.p2p_quic import build_p2p_quic_transport
                from openprogram.operations.mesh.p2p_rendezvous import BlindMailboxRendezvous
                from openprogram.operations.mesh.p2p_tcp import build_p2p_tcp_transport
                from openprogram.operations.mesh.p2p_udp import P2PUDPTransport

                rpc = coord.get_relay_rpc() if hasattr(coord, "get_relay_rpc") else None
                if rpc is not None and hasattr(rpc, "get_p2p_transport"):
                    p2p_tcp = rpc.get_p2p_tcp_transport() if hasattr(rpc, "get_p2p_tcp_transport") else None
                    if p2p_tcp is None and hasattr(rpc, "attach_p2p_tcp_transport"):
                        p2p_tcp = build_p2p_tcp_transport(rpc)
                        rpc.attach_p2p_tcp_transport(p2p_tcp)
                    if p2p_tcp is not None and p2p_tcp.local_port <= 0:
                        await p2p_tcp.start()
                        self._p2p_tcp_bound = p2p_tcp
                    if p2p_tcp is not None:
                        await asyncio.to_thread(p2p_tcp.sync_peer_endpoints_from_crdt)

                    p2p_quic = rpc.get_p2p_quic_transport() if hasattr(rpc, "get_p2p_quic_transport") else None
                    if p2p_quic is None and hasattr(rpc, "attach_p2p_quic_transport"):
                        p2p_quic = build_p2p_quic_transport(
                            node_id=str(getattr(rpc, "node_id", "") or ""),
                            mesh_id=str(getattr(rpc, "mesh_id", "default") or "default"),
                            on_envelope=getattr(rpc, "handle_inbound_envelope", None),
                        )
                        if p2p_quic is not None:
                            rpc.attach_p2p_quic_transport(p2p_quic)
                    if p2p_quic is not None and p2p_quic.local_port <= 0:
                        await p2p_quic.start()

                    p2p = rpc.get_p2p_transport()
                    if p2p is None:
                        p2p = P2PUDPTransport(rpc)
                        rpc.attach_p2p_transport(p2p)
                    if p2p.local_port <= 0:
                        await p2p.start()
                    if self._p2p_bound is not p2p and hasattr(p2p, "set_on_peer_reachable"):
                        if self._p2p_bound is not None and hasattr(self._p2p_bound, "set_on_peer_reachable"):
                            with contextlib.suppress(Exception):
                                self._p2p_bound.set_on_peer_reachable(None)
                        p2p.set_on_peer_reachable(self._on_peer_reachable_cb)
                        self._p2p_bound = p2p
                    await asyncio.to_thread(p2p.sync_peer_endpoints_from_crdt)
                    try:
                        from openprogram.operations.mesh.relay_client import (
                            MeshRelayClientPool,
                            parse_env_relay_endpoints,
                        )

                        def _load_relays() -> list[dict[str, Any]]:
                            rows = list(coord.store().list_relay_endpoints(active_only=True))
                            return rows + parse_env_relay_endpoints()

                        relay_rows = await asyncio.to_thread(_load_relays)
                        if self._relay_pool is None:
                            self._relay_pool = MeshRelayClientPool()
                        self._relay_channel = rpc
                        await self._relay_pool.sync_endpoints(
                            relay_rows,
                            channel=rpc,
                            loop=asyncio.get_running_loop(),
                        )
                    except Exception:
                        _log.debug("mesh relay client pool sync skipped", exc_info=True)
                    if (now - self._last_p2p_probe) >= self.p2p_probe_interval_s:
                        self._last_p2p_probe = now
                        nat = await p2p.probe_nat_on_socket(timeout_s=1.0)
                        if p2p_tcp is not None:
                            try:
                                tcp_nat = await p2p_tcp.probe_nat_on_socket(timeout_s=1.0)
                                nat = replace(
                                    nat,
                                    tcp_local_port=tcp_nat.tcp_local_port,
                                    tcp_mapped_ip=tcp_nat.tcp_mapped_ip,
                                    tcp_mapped_port=tcp_nat.tcp_mapped_port,
                                    tcp_router_mapped_port=tcp_nat.tcp_router_mapped_port,
                                    tcp_ipv6_port=tcp_nat.tcp_ipv6_port,
                                )
                            except Exception:
                                _log.warning("mesh P2P TCP NAT merge skipped", exc_info=True)
                        with contextlib.suppress(Exception):
                            turn_cfg = configured_turn_ice_server()
                            if turn_cfg and turn_cfg.get("url"):
                                nat = replace(nat, turn_url=str(turn_cfg["url"]))
                        notify_res = await p2p.notify_endpoint_change(nat, include_known_peers=True)
                        if int((notify_res or {}).get("gossip_sent") or 0) == 0:
                            await p2p.gossip_endpoints_to_peers(timeout_s=1.0)
                        rb = BlindMailboxRendezvous()
                        if rb.enabled and hasattr(rpc, "crypto"):
                            with contextlib.suppress(Exception):
                                def _collect_peer_pubs() -> dict[str, str]:
                                    peers = coord.store().list_peers(active_only=True)
                                    out: dict[str, str] = {}
                                    for peer in peers:
                                        pid = str(getattr(peer, "node_id", "") or "")
                                        pub = rpc.crypto.get_peer_pubkey(pid) or str(getattr(peer, "pubkey_b64", "") or "")
                                        if pid and pub:
                                            out[pid] = pub
                                    return out

                                peer_pubs = await asyncio.to_thread(_collect_peer_pubs)
                                if peer_pubs:
                                    await rb.publish_profile(
                                        local_priv_x25519_b64=rpc.crypto.private_key_b64,
                                        mesh_id=rpc.mesh_id,
                                        local_node_id=rpc.node_id,
                                        peer_keys=peer_pubs,
                                        profile_payload={
                                            "udp_candidates": nat.endpoint_candidates(),
                                            "tcp_candidates": nat.tcp_endpoint_candidates(),
                                            "quic_port": p2p_quic.local_port if p2p_quic is not None else 0,
                                            "tls_cert_sha256": (
                                                p2p_tcp.local_tls_cert_sha256()
                                                if p2p_tcp is not None and hasattr(p2p_tcp, "local_tls_cert_sha256")
                                                else ""
                                            ),
                                            "quic_cert_sha256": (
                                                p2p_quic.local_tls_cert_sha256()
                                                if p2p_quic is not None
                                                else ""
                                            ),
                                            "turn_url": nat.turn_url,
                                        },
                                    )
                                    peer_profs = await rb.poll_peer_profiles(
                                        local_priv_x25519_b64=rpc.crypto.private_key_b64,
                                        mesh_id=rpc.mesh_id,
                                        local_node_id=rpc.node_id,
                                        peer_keys=peer_pubs,
                                    )
                                    for peer_id, doc in peer_profs.items():
                                        udp_c = [
                                            (str(c["ip"]), int(c["port"]))
                                            for c in (doc.get("udp_candidates") or ())
                                            if isinstance(c, dict) and c.get("ip") and c.get("port")
                                        ]
                                        if udp_c:
                                            p2p.register_peer_candidates(peer_id, udp_c)
                                        if p2p_tcp is not None:
                                            tcp_c = [
                                                (str(c["ip"]), int(c["port"]))
                                                for c in (doc.get("tcp_candidates") or ())
                                                if isinstance(c, dict) and c.get("ip") and c.get("port")
                                            ]
                                            if tcp_c:
                                                p2p_tcp.register_peer_candidates(peer_id, tcp_c)
                                            pin = str(doc.get("tls_cert_sha256") or "").strip().lower()
                                            if len(pin) == 64:
                                                p2p_tcp.register_peer_cert_pin(peer_id, pin)
                                        if p2p_quic is not None and udp_c:
                                            q_port = int(doc.get("quic_port") or 0)
                                            if q_port > 0:
                                                p2p_quic.register_peer_candidates(
                                                    peer_id,
                                                    [(ip_s, q_port) for ip_s, _p in udp_c],
                                                )
                                            qpin = str(doc.get("quic_cert_sha256") or "").strip().lower()
                                            if len(qpin) == 64:
                                                p2p_quic.register_peer_cert_pin(peer_id, qpin)
                        await p2p.probe_all_better_routes(timeout_s=0.8)
            except Exception:
                _log.debug("mesh P2P transport daemon sync skipped", exc_info=True)
        return synced, flushed, leases_reaped, pairs_synced, models_synced, errs

    async def _poll_forge_if_due(self) -> tuple[int, list[str]]:
        now = self._clock()
        if (now - self._last_forge_poll) < self.forge_poll_interval_s:
            return 0, []
        self._last_forge_poll = now
        try:
            from openprogram.state.forge_connections import has_initialized_forge_store

            if not has_initialized_forge_store():
                return 0, []
            from openprogram.operations.forge_plane import get_forge_control_plane

            polled = await asyncio.wait_for(
                asyncio.to_thread(get_forge_control_plane().poll_active_bindings),
                timeout=15.0,
            )
            return int(polled), []
        except Exception as exc:
            return 0, [f"forge_poll: {type(exc).__name__}: {exc}"]

    async def _drain_forge_webhooks(self) -> tuple[int, list[str]]:
        try:
            from openprogram.state.forge_connections import has_initialized_forge_store

            if not has_initialized_forge_store():
                return 0, []
            from openprogram.operations.forge_plane import get_forge_control_plane

            results = await asyncio.wait_for(
                asyncio.to_thread(
                    get_forge_control_plane().drain_webhook_queue,
                    worker_id=self.worker_id,
                    limit=4,
                ),
                timeout=15.0,
            )
            errs = [
                f"forge_webhook_job {item.get('job_id')}: {item.get('error')}"
                for item in results
                if not item.get("ok") and item.get("error")
            ]
            processed = sum(1 for item in results if item.get("ok"))
            return processed, errs
        except Exception as exc:
            return 0, [f"forge_webhooks: {type(exc).__name__}: {exc}"]

    async def _async_loop(self) -> None:
        stop_ev = asyncio.Event()
        self._async_stop = stop_ev
        self._loop = asyncio.get_running_loop()
        try:
            while not self._stop_event.is_set() and not stop_ev.is_set():
                try:
                    await self.run_once()
                except Exception:
                    _log.debug("control plane daemon tick failed", exc_info=True)
                if self._stop_event.is_set():
                    break
                try:
                    await asyncio.wait_for(stop_ev.wait(), timeout=self.interval_s)
                except asyncio.TimeoutError:
                    continue
        finally:
            with contextlib.suppress(Exception):
                if self._relay_pool is not None:
                    await self._relay_pool.stop_all(channel=self._relay_channel)
                    self._relay_pool = None
                    self._relay_channel = None
                if self._p2p_bound is not None and hasattr(self._p2p_bound, "set_on_peer_reachable"):
                    self._p2p_bound.set_on_peer_reachable(None)
                self._p2p_bound = None
                if self._p2p_tcp_bound is not None and hasattr(self._p2p_tcp_bound, "stop"):
                    await self._p2p_tcp_bound.stop()
                self._p2p_tcp_bound = None
                from openprogram.host.backend.mesh import register_mesh_sync_trigger
                from openprogram.operations.mesh.approval_bridge import (
                    notify_approval_wait_changed,
                    register_p2p_approval_pusher,
                )
                from openprogram.operations.mesh.continuity import register_p2p_continuity_pusher
                from openprogram.operations.mesh.workspace_watcher import stop_mesh_workspace_watcher
                from openprogram.runtime.execution.waits import unregister_wait_change_listener

                register_mesh_sync_trigger(None)
                register_p2p_continuity_pusher(None)
                register_p2p_approval_pusher(None)
                unregister_wait_change_listener(notify_approval_wait_changed)
                await stop_mesh_workspace_watcher()
            await self.drain_active_tasks(timeout_s=2.0)
            self._async_stop = None
            self._loop = None

    def _thread_main(self) -> None:
        asyncio.run(self._async_loop())

    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            t = threading.Thread(
                target=self._thread_main,
                daemon=True,
                name="openprogram-control-plane-daemons",
            )
            t.start()
            self._thread = t

    def stop(self, *, timeout_s: float = 2.0) -> None:
        with self._lifecycle_lock:
            self._stop_event.set()
            async_ev = self._async_stop
            loop = self._loop
            if async_ev is not None and loop is not None:
                try:
                    if loop.is_running():
                        loop.call_soon_threadsafe(async_ev.set)
                except Exception:
                    _log.debug("control plane loop wake on stop failed", exc_info=True)
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            t.join(timeout=max(0.1, float(timeout_s)))


_DAEMONS_LOCK = threading.Lock()
_DEFAULT_DAEMONS: ControlPlaneDaemons | None = None


def get_control_plane_daemons(**kwargs: Any) -> ControlPlaneDaemons:
    global _DEFAULT_DAEMONS
    with _DAEMONS_LOCK:
        if _DEFAULT_DAEMONS is None:
            _DEFAULT_DAEMONS = ControlPlaneDaemons(**kwargs)
        return _DEFAULT_DAEMONS


def start_control_plane_daemons(**kwargs: Any) -> ControlPlaneDaemons:
    kwargs.setdefault("background_jobs", True)
    daemons = get_control_plane_daemons(**kwargs)
    daemons.start()
    return daemons


def stop_control_plane_daemons(*, timeout_s: float = 2.0) -> None:
    global _DEFAULT_DAEMONS
    with _DAEMONS_LOCK:
        daemons = _DEFAULT_DAEMONS
        _DEFAULT_DAEMONS = None
    if daemons is not None:
        daemons.stop(timeout_s=timeout_s)


__all__ = [
    "ControlPlaneDaemons",
    "ControlPlaneTickReport",
    "get_control_plane_daemons",
    "start_control_plane_daemons",
    "stop_control_plane_daemons",
]
