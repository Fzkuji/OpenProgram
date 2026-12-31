"""Supervised background control-plane daemons for batches, pull request repair, and routing.

Each queue has its own follower on one event loop. It looks when its store
announced work (``state.work``), when the next work is due, and every
:data:`RESYNC_SECONDS` in case another process added some; between that it
sleeps, so an empty queue costs nothing and a long batch holds up no other
queue. Workers that share their stores do not hear each other's commits:
with them each queue is looked into every ``interval_s``.
"""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
import logging
import os
import threading
import time
from typing import Any, Awaitable, Callable

from openprogram.host._platform import background_passes, changes
from openprogram.operations.worker.fleet import DRAIN_TOPIC
from openprogram.state import work
from openprogram.state.backend_adapter import distributed_coordination_enabled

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

    batches_executed: int = 0
    router_routes_synced: int = 0
    forge_bindings_polled: int = 0
    errors: tuple[str, ...] = ()


class ControlPlaneDaemons:
    """Runs pending batches, checks the pull requests under repair, and takes over shared router SLAs."""

    def __init__(
        self,
        *,
        worker_id: str | None = None,
        interval_s: float = 1.0,
        router_sync_interval_s: float = 15.0,
        max_batches_per_tick: int = 2,
        max_concurrent_batches: int = 4,
        batch_concurrency: int = 4,
        background_jobs: bool = False,
        batch_store: Any = None,
        file_store: Any = None,
        batch_executor_factory: Callable[[dict[str, Any]], Callable[[dict[str, Any]], Awaitable[tuple[int, dict[str, Any]]]]] | None = None,
        fleet_registry: Any = None,
        adaptive_router: Any = None,
        forge_poll_interval_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.worker_id = str(worker_id or f"worker-{os.getpid()}").strip() or f"worker-{os.getpid()}"
        self.interval_s = max(0.1, float(interval_s))
        self.router_sync_interval_s = max(0.5, float(router_sync_interval_s))
        self.forge_poll_interval_s = max(0.5, float(forge_poll_interval_s))
        self.max_batches_per_tick = max(1, int(max_batches_per_tick))
        self.max_concurrent_batches = max(1, int(max_concurrent_batches))
        self.batch_concurrency = max(1, int(batch_concurrency))
        self.background_jobs = bool(background_jobs)
        self._batch_store = batch_store
        self._file_store = file_store
        self._batch_executor_factory = batch_executor_factory
        self._fleet_registry = fleet_registry
        self._adaptive_router = adaptive_router
        self._clock = clock
        self._last_router_sync: float = -1e9
        self._last_forge_poll: float = -1e9
        self._active_jobs = 0
        self._jobs_lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._async_stop: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._active_tasks: set[asyncio.Task[Any]] = set()
        self._inflight_batches: set[str] = set()
        #: What wakes each follower, made on the loop.
        self._woken: dict[str, asyncio.Event] = {}
        #: Looks into a queue since the start, for its limit in tests.
        self.looks = 0

    def active_jobs_count(self) -> int:
        with self._jobs_lock:
            return self._active_jobs

    def _begin_job(self) -> None:
        with self._jobs_lock:
            self._active_jobs += 1

    def _end_job(self) -> None:
        with self._jobs_lock:
            self._active_jobs = max(0, self._active_jobs - 1)

    def _resolve_batch_store(self) -> Any | None:
        if self._batch_store is not None:
            return self._batch_store
        from openprogram.state.api_batches import _DEFAULT_BATCH_STORE, get_batch_job_store
        from openprogram.state.paths import get_state_dir

        if (
            _DEFAULT_BATCH_STORE is not None
            or (get_state_dir() / "api_batches" / "batches.db").exists()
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
        """Wait for or cancel in-flight background batch tasks cleanly."""
        tasks = [t for t in list(self._active_tasks) if not t.done()]
        if not tasks:
            return 0
        done, pending = await asyncio.wait(tasks, timeout=max(0.05, float(timeout_s)))
        for p in pending:
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        return len(done) + len(pending)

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

        batches_executed = 0
        forge_polled = 0

        if not draining:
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
            finally:
                self._end_job()

        router = self._resolve_router()
        router_synced, r_errs = await self._sync_router_if_due(router)
        errors.extend(r_errs)

        return ControlPlaneTickReport(
            batches_executed=batches_executed,
            router_routes_synced=router_synced,
            forge_bindings_polled=forge_polled,
            errors=tuple(errors),
        )

    async def _poll_forge_if_due(self) -> tuple[int, list[str]]:
        now = self._clock()
        if (now - self._last_forge_poll) < self.forge_poll_interval_s:
            return 0, []
        self._last_forge_poll = now

        def check() -> int:
            from openprogram.operations import pull_request_repair

            return pull_request_repair.check_all()

        try:
            return await asyncio.wait_for(asyncio.to_thread(check), timeout=15.0), []
        except Exception as exc:
            return 0, [f"forge_poll: {type(exc).__name__}: {exc}"]

    # -- Followers ---------------------------------------------------------

    def _wake(self, name: str) -> None:
        """Let ``name``'s follower look now. On the loop; nothing without one."""
        woken = self._woken.get(name)
        if woken is not None:
            woken.set()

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
        def initialized() -> bool:
            from openprogram.state.forge_connections import has_initialized_forge_store

            return has_initialized_forge_store()

        if not await asyncio.to_thread(initialized):
            return 0, None
        self._begin_job()
        try:
            polled, _errors = await self._poll_forge_if_due()
        finally:
            self._end_job()

        def next_due() -> float | None:
            from openprogram.state.forge_connections import get_forge_connection_store

            if not get_forge_connection_store().list_pr_bindings(status="active", limit=1):
                return None
            return time.time() + self._last_forge_poll + self.forge_poll_interval_s - self._clock()

        return polled, await asyncio.to_thread(next_due)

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
            timeout = self.interval_s if distributed_coordination_enabled() else RESYNC_SECONDS
            if due is not None:
                left = due - time.time()
                timeout = min(timeout, SLICE_SECONDS, left if left > 0 else 0.0 if taken else RETRY_SECONDS)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(woken.wait(), timeout)
            background_passes.because("signal" if woken.is_set() else "interval")

    async def _follow_router(self) -> None:
        """Take over the route measurements of the other Workers, where there are any."""
        while distributed_coordination_enabled():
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
                told = changes.file_events_available() and not distributed_coordination_enabled()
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
            work.BATCHES: self._look_batches,
            work.FORGE: self._look_forge,
        }
        self._woken = {name: asyncio.Event() for name in looks}
        self._loop = loop
        loop.set_default_executor(background_passes.Executor(thread_name_prefix="control-plane"))

        def announced(name: str) -> Callable[[tuple[str, ...]], None]:
            def wake(_keys: tuple[str, ...]) -> None:
                with contextlib.suppress(RuntimeError):  # the loop is closed
                    loop.call_soon_threadsafe(self._wake, name)

            return wake

        unsubscribe = [changes.subscribe(work.topic(name), announced(name)) for name in looks]
        followers = [asyncio.create_task(background_passes.follow(f"control-plane-{name}", self._follow(name, look)), name=f"cp-{name}") for name, look in looks.items()]
        followers += [asyncio.create_task(background_passes.follow("router-sync", self._follow_router()), name="cp-router"),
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


__all__ = [
    "ControlPlaneDaemons",
    "ControlPlaneTickReport",
    "get_control_plane_daemons",
    "start_control_plane_daemons",
    "stop_control_plane_daemons",
]
