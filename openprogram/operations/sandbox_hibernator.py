"""Idle sandbox auto-hibernation & single-flight transparent wake-on-request controller."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import os
import secrets
import threading
import time
from typing import Any, Callable

_log = logging.getLogger(__name__)

_HIBERNATOR_LOCK = threading.Lock()
_DEFAULT_HIBERNATOR: SandboxHibernator | None = None
_MAX_WAKE_LOCKS = 1024


class SandboxHibernator:
    """Tracks idle sandbox activity for zero-burn auto-hibernation and single-flight wakes."""

    def __init__(self, *, manager: Any = None, clock: Callable[[], float] = time.time) -> None:
        self._manager = manager
        self._clock = clock
        self._lock = threading.Lock()
        self._wake_hooks: dict[str, Callable[[dict[str, Any]], Any]] = {}
        self._sync_wake_locks: dict[str, threading.Lock] = {}
        self._async_wake_locks: dict[tuple[int, str], asyncio.Lock] = {}

    def _mgr(self) -> Any:
        if self._manager is not None:
            return self._manager
        from openprogram.operations.sandbox_manager import get_sandbox_manager

        return get_sandbox_manager()

    def register_wake_hook(
        self,
        sandbox_id: str,
        callback: Callable[[dict[str, Any]], Any] | None,
    ) -> None:
        """Register (or clear) a callback invoked once whenever *sandbox_id* wakes from hibernation."""
        sid = str(sandbox_id or "").strip()
        with self._lock:
            if callback is None:
                self._wake_hooks.pop(sid, None)
            else:
                self._wake_hooks[sid] = callback

    def _sync_lock_for(self, sandbox_id: str) -> threading.Lock:
        with self._lock:
            lk = self._sync_wake_locks.get(sandbox_id)
            if lk is None:
                if len(self._sync_wake_locks) >= _MAX_WAKE_LOCKS:
                    stale = [k for k, v in self._sync_wake_locks.items() if not v.locked()]
                    for k in stale[: len(self._sync_wake_locks) - _MAX_WAKE_LOCKS + 1]:
                        self._sync_wake_locks.pop(k, None)
                lk = threading.Lock()
                self._sync_wake_locks[sandbox_id] = lk
            return lk

    def _async_lock_for(self, sandbox_id: str) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        key = (loop_id, sandbox_id)
        with self._lock:
            lk = self._async_wake_locks.get(key)
            if lk is None:
                if len(self._async_wake_locks) >= _MAX_WAKE_LOCKS:
                    stale = [k for k, v in self._async_wake_locks.items() if not v.locked()]
                    for k in stale[: len(self._async_wake_locks) - _MAX_WAKE_LOCKS + 1]:
                        self._async_wake_locks.pop(k, None)
                lk = asyncio.Lock()
                self._async_wake_locks[key] = lk
            return lk

    def hibernate_idle_sandboxes(self, *, now: float | None = None) -> list[dict[str, Any]]:
        """Auto-hibernate every running sandbox whose idle threshold has elapsed."""
        mgr = self._mgr()
        ts = float(self._clock()) if now is None else float(now)
        if hasattr(mgr, "list_idle_hibernate_candidates"):
            candidates = mgr.list_idle_hibernate_candidates(now=ts, limit=200)
        else:
            candidates = mgr.list_sandboxes(status="ready", limit=500)
        hibernated: list[dict[str, Any]] = []
        for rec in candidates:
            idle_limit = rec.get("idle_hibernate_s")
            if idle_limit is None or float(idle_limit) <= 0.0:
                continue
            expires_at = float(rec.get("expires_at") or 0.0)
            if expires_at <= ts:
                continue
            last_act = float(rec.get("last_activity_at") or rec.get("created_at") or ts)
            if (ts - last_act) >= float(idle_limit):
                try:
                    res = mgr.hibernate_sandbox(
                        str(rec["sandbox_id"]),
                        workspace_id=str(rec["workspace_id"]),
                    )
                    hibernated.append(res["sandbox"])
                except Exception:
                    _log.debug("idle hibernate failed for %s", rec["sandbox_id"], exc_info=True)
        return hibernated

    def _run_wake_hook_sync(self, sandbox_id: str, sandbox_rec: dict[str, Any]) -> None:
        with self._lock:
            cb = self._wake_hooks.get(sandbox_id)
        if cb is not None:
            cb(sandbox_rec)

    @contextlib.contextmanager
    def _distributed_wake_guard_sync(self, sandbox_id: str):
        from openprogram.state.backend_adapter import (
            distributed_coordination_enabled,
            get_state_backend_adapter,
        )

        if not distributed_coordination_enabled():
            yield
            return
        adapter = get_state_backend_adapter()
        lock_name = f"sandbox:wake:{sandbox_id}"
        owner = f"{os.getpid()}:{secrets.token_hex(6)}"
        deadline = time.monotonic() + 5.0
        acquired = False
        while not acquired and time.monotonic() < deadline:
            acquired = adapter.acquire(lock_name, owner=owner, ttl_s=30.0)
            if not acquired:
                time.sleep(0.05)
        try:
            yield
        finally:
            if acquired:
                with contextlib.suppress(Exception):
                    adapter.release(lock_name, owner=owner)

    @contextlib.asynccontextmanager
    async def _distributed_wake_guard_async(self, sandbox_id: str):
        from openprogram.state.backend_adapter import (
            distributed_coordination_enabled,
            get_state_backend_adapter,
        )

        if not distributed_coordination_enabled():
            yield
            return
        adapter = get_state_backend_adapter()
        lock_name = f"sandbox:wake:{sandbox_id}"
        owner = f"{os.getpid()}:{secrets.token_hex(6)}"
        deadline = time.monotonic() + 5.0
        acquired = False
        while not acquired and time.monotonic() < deadline:
            acquired = await asyncio.to_thread(adapter.acquire, lock_name, owner=owner, ttl_s=30.0)
            if not acquired:
                await asyncio.sleep(0.05)
        try:
            yield
        finally:
            if acquired:
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(adapter.release, lock_name, owner=owner)

    def ensure_awake(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Synchronously wake *sandbox_id* under a single-flight lock if currently hibernated."""
        mgr = self._mgr()
        lk = self._sync_lock_for(sandbox_id)
        with lk, self._distributed_wake_guard_sync(sandbox_id):
            rec = mgr.get_sandbox(sandbox_id, workspace_id=workspace_id)
            if rec is None or rec.get("status") == "deleted":
                raise FileNotFoundError(f"sandbox {sandbox_id!r} not found")
            if rec.get("status") != "hibernated":
                mgr.touch_activity(sandbox_id)
                return {"sandbox": rec, "woke": False, "checkpoint": None}
            res = mgr.resume_sandbox(sandbox_id, workspace_id=workspace_id)
            if res.get("woke"):
                self._run_wake_hook_sync(sandbox_id, res["sandbox"])
            return res

    async def ensure_awake_async(
        self,
        sandbox_id: str,
        *,
        workspace_id: str | None = None,
    ) -> dict[str, Any]:
        """Asynchronously wake *sandbox_id* coalescing concurrent requests cleanly."""
        mgr = self._mgr()
        alk = self._async_lock_for(sandbox_id)
        async with alk, self._distributed_wake_guard_async(sandbox_id):
            rec = await asyncio.to_thread(mgr.get_sandbox, sandbox_id, workspace_id=workspace_id)
            if rec is None or rec.get("status") == "deleted":
                raise FileNotFoundError(f"sandbox {sandbox_id!r} not found")
            if rec.get("status") != "hibernated":
                await asyncio.to_thread(mgr.touch_activity, sandbox_id)
                return {"sandbox": rec, "woke": False, "checkpoint": None}
            res = await asyncio.to_thread(mgr.resume_sandbox, sandbox_id, workspace_id=workspace_id)
            if res.get("woke"):
                with self._lock:
                    cb = self._wake_hooks.get(sandbox_id)
                if cb is not None:
                    out = await asyncio.to_thread(cb, res["sandbox"])
                    if inspect.isawaitable(out):
                        await out
            return res


def get_sandbox_hibernator() -> SandboxHibernator:
    global _DEFAULT_HIBERNATOR
    with _HIBERNATOR_LOCK:
        if _DEFAULT_HIBERNATOR is None:
            _DEFAULT_HIBERNATOR = SandboxHibernator()
        return _DEFAULT_HIBERNATOR


def reset_sandbox_hibernator() -> None:
    global _DEFAULT_HIBERNATOR
    with _HIBERNATOR_LOCK:
        _DEFAULT_HIBERNATOR = None


__all__ = [
    "SandboxHibernator",
    "get_sandbox_hibernator",
    "reset_sandbox_hibernator",
]
