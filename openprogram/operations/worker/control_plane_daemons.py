"""Supervised background control-plane daemons for workflows, timers, swarms, batches, and routing.

Each queue has its own follower on one event loop. It looks when its store
announced work (``state.work``), when the next work is due, and every
:data:`RESYNC_SECONDS` in case another process added some; between that it
sleeps, so an empty queue costs nothing and a long workflow holds up no other
queue. Workers that share their stores do not hear each other's commits:
with them each queue is looked into every ``interval_s``.
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass, replace
import logging
import os
import threading
import time
from typing import Any, Awaitable, Callable

from openprogram.host._platform import background_passes, changes
from openprogram.operations.worker.fleet import DRAIN_TOPIC
from openprogram.state import work
from openprogram.state.backend_adapter import stores_shared

_log = logging.getLogger(__name__)

#: A look into every store even when nobody announced work.
RESYNC_SECONDS = 300.0
#: The next try where work is due and could not be taken.
RETRY_SECONDS = 5.0
#: The longest wait for work that is due later: the clock of a wait may stand still while the
#: computer sleeps, so the time of day is looked at this often.
SLICE_SECONDS = 60.0
#: How often to ask whether this Worker drains where no file event tells of another process's order.
DRAIN_POLL_SECONDS = 2.0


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


#: The follower of the mesh, which is no queue of a store.
_MESH = "mesh"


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
        self._p2p_quic_bound: Any = None
        #: What wakes each follower, made on the loop.
        self._woken: dict[str, asyncio.Event] = {}
        #: Looks into a queue since the start, for its limit in tests.
        self.looks = 0
        self._approval_push_dirty = False
        self._relay_pool: Any = None
        self._relay_channel: Any = None
        self._mesh_entered = False
        self._mesh_pass: asyncio.Task[Any] | None = None

    def active_jobs_count(self) -> int:
        with self._jobs_lock:
            return self._active_jobs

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
        me = fleet_reg.get(self.worker_id)
        return bool(me is not None and me.draining)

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

    async def _drain_audit(self) -> int:
        def drain() -> int:
            from openprogram.operations.audit_outbox import get_audit_outbox_store

            return int(get_audit_outbox_store().drain_to_webhooks(limit=20, worker_id=self.worker_id) or 0)

        with contextlib.suppress(Exception):
            return await asyncio.to_thread(drain)
        return 0

    async def _drain_timers(self, wf_engine: Any) -> tuple[int, list[str]]:
        timers_fired = 0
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
        return timers_fired, errors

    async def _drain_workflows(self, wf_engine: Any) -> tuple[int, list[str]]:
        workflows_processed = 0
        errors: list[str] = []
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

        return workflows_processed, errors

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
                    self._wake(work.SWARMS)  # One that waited for room may start.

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
                    self._wake(work.BATCHES)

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
        """Look into every queue once, one after another."""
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
            await self._drain_audit()
            wf_engine = self._resolve_workflow_engine()
            timers_fired, timer_errs = await self._drain_timers(wf_engine)
            errors.extend(timer_errs)
            workflows_processed, wf_errs = await self._drain_workflows(wf_engine)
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
    def _sandbox_store_exists() -> bool:
        from openprogram.operations import sandbox_manager
        from openprogram.state.paths import get_state_dir
        from openprogram.state.relational import configured_relational_dialect

        return (
            sandbox_manager._DEFAULT_MANAGER is not None
            or (get_state_dir() / "sandboxes" / "sandboxes.sqlite").exists()
            or configured_relational_dialect() == "postgres"
        )

    @classmethod
    def _hibernate_idle_sandboxes_safe(cls) -> int:
        if not cls._sandbox_store_exists():
            return 0
        from openprogram.operations.sandbox_hibernator import get_sandbox_hibernator

        return len(get_sandbox_hibernator().hibernate_idle_sandboxes())

    def _resolve_mesh_coordinator(self) -> Any | None:
        """The coordinator while the mesh runs here, else ``None``.

        The server holds the connections (``operations.mesh.transport``) and
        synchronising starts once they are open; a process without a server
        opens them in its own first pass.
        """
        if self._mesh_coordinator is not None:
            return self._mesh_coordinator
        from openprogram.operations.mesh import transport, use

        held = transport.current()
        try:
            needed = held.running if held is not None else use.need().needed
        except Exception:  # noqa: BLE001 - the mesh's database cannot be read now: it goes on as it was
            _log.warning("whether the mesh is in use is not known", exc_info=True)
            needed = self._mesh_entered
        if not needed:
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

    @staticmethod
    def _expire_leases() -> int:
        """End the leases on this computer that ran out; the mesh being unused keeps none alive."""
        from openprogram.state.mesh_use import forget, mesh_use

        until = mesh_use().lease_until
        if not until or until > time.time():
            return 0
        from openprogram.state.mesh_state import get_mesh_state_store

        try:
            return get_mesh_state_store().expire_stale_compute_leases()
        finally:
            forget()

    async def _leave_mesh(self) -> None:
        """Undo what synchronising set up. Nothing where it never ran."""
        # A pass that goes on would open again what is closed here.
        passing = self._mesh_pass
        if passing is not None and passing is not asyncio.current_task():
            passing.cancel()
            await asyncio.wait({passing})
        if not self._mesh_entered:
            return
        self._mesh_entered = False
        from openprogram.host.backend.mesh import register_mesh_sync_trigger
        from openprogram.operations.mesh.approval_bridge import (
            notify_approval_wait_changed,
            register_p2p_approval_pusher,
        )
        from openprogram.operations.mesh.continuity import register_p2p_continuity_pusher
        from openprogram.operations.mesh.workspace_watcher import stop_mesh_workspace_watcher
        from openprogram.runtime.execution.waits import unregister_wait_change_listener

        # The changes of this computer stop being sent before the connections close.
        register_mesh_sync_trigger(None)
        register_p2p_continuity_pusher(None)
        register_p2p_approval_pusher(None)
        unregister_wait_change_listener(notify_approval_wait_changed)
        udp, tcp, quic, pool, channel = (
            self._p2p_bound, self._p2p_tcp_bound, self._p2p_quic_bound, self._relay_pool, self._relay_channel)
        self._p2p_bound = self._p2p_tcp_bound = self._p2p_quic_bound = self._relay_pool = self._relay_channel = None
        if udp is not None and hasattr(udp, "set_on_peer_reachable"):
            udp.set_on_peer_reachable(None)
        if quic is not None and channel is not None:
            channel.attach_p2p_quic_transport(None)  # A stopped one keeps no certificate: the next pass makes another.
        for close in (
            *([pool.stop_all(channel=channel)] if pool is not None else ()),
            *(part.stop() for part in (tcp, quic) if part is not None),
            stop_mesh_workspace_watcher(),
        ):
            try:
                await close
            except Exception:  # noqa: BLE001 - the others still close
                _log.debug("a mesh connection of the control plane did not close", exc_info=True)

    def leave_mesh(self, *, timeout_s: float = 5.0) -> None:
        """Stop synchronising and close this loop's connections, before the server closes its own."""
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        with contextlib.suppress(RuntimeError, TimeoutError):
            asyncio.run_coroutine_threadsafe(self._leave_mesh(), loop).result(timeout_s)

    def trigger_mesh_sync(self) -> bool:
        """Synchronise at once, on the follower of the mesh. Whether it runs."""
        self._last_mesh_sync = 0.0
        self._last_p2p_probe = 0.0
        loop = self._loop
        if self._stop_event.is_set() or loop is None or loop.is_closed():
            return False
        with contextlib.suppress(RuntimeError):  # the loop is closing
            loop.call_soon_threadsafe(self._wake, _MESH)
            return True
        return False

    async def _sync_mesh_if_due(self) -> tuple[int, int, int, int, int, list[str]]:
        now = self._clock()
        if (now - self._last_mesh_sync) < self.mesh_sync_interval_s:
            return 0, 0, 0, 0, 0, []
        coord = await asyncio.to_thread(self._resolve_mesh_coordinator)
        if coord is None:
            return 0, 0, await asyncio.to_thread(self._expire_leases), 0, 0, []
        self._last_mesh_sync = now
        self._mesh_entered = True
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
                    hub.publish_runtime_snapshot(
                        st.get_identity().node_id, detected_runtimes=collect_local_runtime_snapshot())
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
            for peer_id, item in (res or {}).items():
                if not isinstance(item, dict):
                    continue
                if item.get("ok"):
                    synced += 1
                    flushed += int(item.get("flushed_outbox") or 0)
                else:
                    peer_err = str(item.get("error") or "sync failed")
                    errs.append(f"mesh_sync({peer_id}): {peer_err}")
                    _log.warning("mesh peer sync failed for %s: %s", peer_id, peer_err)
        except Exception as exc:
            errs.append(f"mesh_sync: {type(exc).__name__}: {exc}")
            _log.warning("mesh sync failed: %s: %s", type(exc).__name__, exc)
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
                        self._p2p_quic_bound = p2p_quic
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
                                    peers = coord.store().list_peers()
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

    # -- Followers ---------------------------------------------------------

    def _wake(self, name: str) -> None:
        """Let ``name``'s follower look now. On the loop; nothing without one."""
        woken = self._woken.get(name)
        if woken is not None:
            woken.set()

    async def _look_timers(self) -> tuple[int, float | None]:
        engine = self._resolve_workflow_engine()
        fired, _errors = await self._drain_timers(engine)
        return fired, await asyncio.to_thread(engine.next_timer_due)

    async def _look_workflows(self) -> tuple[int, float | None]:
        engine = self._resolve_workflow_engine()
        processed, _errors = await self._drain_workflows(engine)
        next_due = getattr(engine._queue_adapter(), "next_due", None)  # of a shared one the interval asks
        return processed, await asyncio.to_thread(next_due, "workflows") if next_due is not None else None

    async def _look_audit(self) -> tuple[int, float | None]:
        def next_due() -> float | None:
            from openprogram.operations.audit_outbox import get_audit_outbox_store

            return get_audit_outbox_store().next_due()

        return await self._drain_audit(), await asyncio.to_thread(next_due)

    async def _look_swarms(self) -> tuple[int, float | None]:
        orchestrator = self._resolve_swarm_orchestrator()
        fleet = await asyncio.to_thread(self._resolve_fleet_registry)
        dispatched, _errors = await self._drain_swarms(orchestrator, fleet, background=self.background_jobs)
        if self._swarm_executor is None or len(self._inflight_swarms) >= self.max_concurrent_swarms:
            return dispatched, None  # The end of one of them wakes this.
        waiting = [rec for rec in await asyncio.to_thread(orchestrator.list_swarms)
                   if rec.status == "queued" and rec.swarm_id not in self._inflight_swarms]
        return dispatched, time.time() if waiting else None

    async def _look_batches(self) -> tuple[int, float | None]:
        store = await asyncio.to_thread(self._resolve_batch_store)
        if store is None or self._batch_executor_factory is None:
            return 0, None
        executed, _errors = await self._drain_batches(
            store, await asyncio.to_thread(self._resolve_file_store), background=self.background_jobs)
        if len(self._inflight_batches) >= self.max_concurrent_batches:
            return executed, None
        return executed, await asyncio.to_thread(store.next_due)

    async def _look_forge(self) -> tuple[int, float | None]:
        from openprogram.state.forge_connections import get_forge_connection_store, has_initialized_forge_store

        if not await asyncio.to_thread(has_initialized_forge_store):
            return 0, None
        self._begin_job()
        try:
            polled, _errors = await self._poll_forge_if_due()
            processed, _errors = await self._drain_forge_webhooks()
        finally:
            self._end_job()

        def next_due() -> float | None:
            store = get_forge_connection_store()
            due = store.next_webhook_due()
            if store.list_pr_bindings(status="active", limit=1):
                poll = time.time() + self._last_forge_poll + self.forge_poll_interval_s - self._clock()
                due = poll if due is None else min(due, poll)
            return due

        return polled + processed, await asyncio.to_thread(next_due)

    async def _look_sandboxes(self) -> tuple[int, float | None]:
        def look() -> tuple[int, float | None]:
            if not self._sandbox_store_exists():
                return 0, None
            from openprogram.operations.sandbox_manager import get_sandbox_manager

            return self._hibernate_idle_sandboxes_safe(), get_sandbox_manager().next_hibernation()

        return await asyncio.to_thread(look)

    async def _follow(self, name: str, look: Callable[[], Awaitable[tuple[int, float | None]]]) -> None:
        """Take ``name``'s work as it comes and as it falls due, except while this Worker drains."""
        woken = self._woken[name]
        while True:
            woken.clear()
            due: float | None = None
            taken = 0
            try:
                fleet = await asyncio.to_thread(self._resolve_fleet_registry)
                if not await asyncio.to_thread(self._is_worker_draining, fleet):
                    self.looks += 1
                    taken, due = await look()
            except Exception:  # noqa: BLE001 - the queue is looked into again
                _log.debug("control plane %s look failed", name, exc_info=True)
                due = 0.0
            timeout = self.interval_s if stores_shared() else RESYNC_SECONDS
            if due is not None:
                left = due - time.time()
                timeout = min(timeout, SLICE_SECONDS, left if left > 0 else 0.0 if taken else RETRY_SECONDS)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(woken.wait(), timeout)
            background_passes.because("signal" if woken.is_set() else "interval")

    async def _follow_mesh(self) -> None:
        """Synchronise with the paired computers while the mesh runs, and end leases of this one always."""
        from openprogram.state.mesh_use import mesh_use

        woken = self._woken[_MESH]
        while True:
            woken.clear()
            before = self._last_mesh_sync
            await self._pass_over_mesh()
            timeout = RESYNC_SECONDS
            if self._mesh_entered:
                timeout = self.mesh_sync_interval_s
                if self._last_mesh_sync != before:  # else it failed before it began
                    timeout = max(0.05, self._last_mesh_sync + timeout - self._clock())
            elif until := (await asyncio.to_thread(mesh_use)).lease_until:
                timeout = min(timeout, max(1.0, until - time.time()))
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(woken.wait(), timeout)
            background_passes.because("signal" if woken.is_set() else "interval")

    async def _pass_over_mesh(self) -> None:
        """One synchronisation, in a task of its own: leaving the mesh cancels it and not its follower."""
        self._mesh_pass = passing = asyncio.create_task(
            background_passes.run("mesh-sync-pass", self._sync_mesh_if_due()), name="cp-mesh-pass")
        try:
            await asyncio.wait({passing})
        finally:
            self._mesh_pass = None
            passing.cancel()
        if not passing.cancelled() and passing.exception() is not None:
            _log.debug("mesh synchronisation failed", exc_info=passing.exception())

    async def _follow_router(self) -> None:
        """Take over the route measurements of the other Workers, where there are any."""
        while stores_shared():
            await self._sync_router_if_due(self._resolve_router())
            await asyncio.sleep(self.router_sync_interval_s)

    async def _follow_drain(self) -> None:
        """Hold the queues when somebody orders this Worker to drain, and go on when it is taken back."""
        loop = asyncio.get_running_loop()
        asked = asyncio.Event()

        def ask(_keys: tuple[str, ...]) -> None:
            with contextlib.suppress(RuntimeError):  # the loop is closed
                loop.call_soon_threadsafe(asked.set)

        unsubscribe = changes.subscribe(DRAIN_TOPIC, ask)
        draining: bool | None = None
        try:
            while True:
                asked.clear()
                with contextlib.suppress(Exception):
                    fleet = await asyncio.to_thread(self._resolve_fleet_registry)
                    if fleet is not None and hasattr(fleet, "read_drain"):
                        await asyncio.to_thread(fleet.read_drain)
                    now = await asyncio.to_thread(self._is_worker_draining, fleet)
                    if draining is not None and now != draining:
                        for woken in self._woken.values():
                            woken.set()
                    draining = now
                told = changes.file_events_available() and not stores_shared()
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(asked.wait(), RESYNC_SECONDS if told else DRAIN_POLL_SECONDS)
                background_passes.because("signal" if asked.is_set() else "interval")
        finally:
            unsubscribe()

    async def _async_loop(self) -> None:
        stop_ev = asyncio.Event()
        self._async_stop = stop_ev
        loop = asyncio.get_running_loop()
        looks = {
            work.AUDIT: self._look_audit,
            work.TIMERS: self._look_timers,
            work.WORKFLOWS: self._look_workflows,
            work.SWARMS: self._look_swarms,
            work.BATCHES: self._look_batches,
            work.FORGE: self._look_forge,
            work.SANDBOXES: self._look_sandboxes,
        }
        self._woken = {name: asyncio.Event() for name in (*looks, _MESH)}
        self._loop = loop
        loop.set_default_executor(background_passes.Executor(thread_name_prefix="control-plane"))

        def announced(name: str) -> Callable[[tuple[str, ...]], None]:
            def wake(_keys: tuple[str, ...]) -> None:
                with contextlib.suppress(RuntimeError):  # the loop is closed
                    loop.call_soon_threadsafe(self._wake, name)

            return wake

        unsubscribe = [changes.subscribe(work.topic(name), announced(name)) for name in looks]
        followers = [asyncio.create_task(background_passes.follow(f"control-plane-{name}", self._follow(name, look)), name=f"cp-{name}") for name, look in looks.items()]
        followers += [asyncio.create_task(background_passes.follow("mesh-sync", self._follow_mesh()), name="cp-mesh"),
                      asyncio.create_task(background_passes.follow("router-sync", self._follow_router()), name="cp-router"),
                      asyncio.create_task(background_passes.follow("control-plane-drain", self._follow_drain()), name="cp-drain")]
        try:
            if not self._stop_event.is_set():
                await stop_ev.wait()
        finally:
            for end in unsubscribe:
                end()
            for follower in followers:
                follower.cancel()
            await asyncio.gather(*followers, return_exceptions=True)
            with contextlib.suppress(Exception):
                await self._leave_mesh()
            await self.drain_active_tasks(timeout_s=2.0)
            self._async_stop = None
            self._woken = {}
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


def mesh_transport_changed(running: bool) -> None:
    """The server opened the mesh's connections, or is about to close them."""
    with _DAEMONS_LOCK:
        daemons = _DEFAULT_DAEMONS
    if daemons is None:
        return
    if running:
        daemons.trigger_mesh_sync()
    else:
        daemons.leave_mesh()


__all__ = [
    "ControlPlaneDaemons",
    "ControlPlaneTickReport",
    "get_control_plane_daemons",
    "mesh_transport_changed",
    "start_control_plane_daemons",
    "stop_control_plane_daemons",
]
