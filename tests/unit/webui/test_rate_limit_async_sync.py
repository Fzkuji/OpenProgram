"""Unit tests verifying TenantRateLimiter / RateLimitMiddleware never block the asyncio event loop."""
from __future__ import annotations

import asyncio
import threading
import time
from pathlib import Path
from typing import Any, Callable

import pytest

from openprogram.interfaces.server.rate_limit import (
    RateLimitMiddleware,
    TenantQuotaPolicy,
    TenantRateLimiter,
)
from openprogram.state import tenant_quotas


class _GatedQuotaStore:
    """Fake TenantQuotaStore whose I/O pauses on an Event to prove off-loop & lock-free execution."""

    def __init__(
        self,
        rows: list[dict[str, Any]],
        *,
        on_list: Callable[[], None] | None = None,
    ) -> None:
        self._rows = list(rows)
        self._version = "v1"
        self._loaded = True
        self._local_version = "v1"
        self.db_path = Path(":memory:")
        self.io_threads: list[int] = []
        self._on_list = on_list
        self._loop: asyncio.AbstractEventLoop | None = None
        self.entered_async: asyncio.Event | None = None
        self.release: threading.Event | None = None

    def set_rows(self, rows: list[dict[str, Any]], version: str) -> None:
        self._rows = list(rows)
        self._version = version
        self._local_version = version

    def arm_gate(self, loop: asyncio.AbstractEventLoop) -> tuple[asyncio.Event, threading.Event]:
        self._loop = loop
        self.entered_async = asyncio.Event()
        self.release = threading.Event()
        return self.entered_async, self.release

    def clear_gate(self) -> None:
        self._loop = None
        self.entered_async = None
        self.release = None

    def current_version(self) -> str:
        self.io_threads.append(threading.get_ident())
        if self._loop is not None and self.entered_async is not None:
            self._loop.call_soon_threadsafe(self.entered_async.set)
        if self.release is not None:
            self.release.wait(timeout=5.0)
        return self._version

    def list_quotas(self) -> list[dict[str, Any]]:
        self.io_threads.append(threading.get_ident())
        if self._on_list is not None:
            self._on_list()
        return list(self._rows)


def test_rate_limit_sync_never_blocks_asyncio_event_loop_or_acquire_lock(monkeypatch: pytest.MonkeyPatch):
    fake_store = _GatedQuotaStore(
        [{"tenant_id": "t_slow", "rpm": 2, "burst": 2, "max_concurrent": 4, "tpm": 0}],
    )
    monkeypatch.setattr(tenant_quotas, "_DEFAULT_QUOTA_STORE", fake_store)
    monkeypatch.setattr(tenant_quotas, "get_tenant_quota_store", lambda: fake_store)

    limiter = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=600, burst=100, max_concurrent=32))

    async def _ok_app(_scope, _receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    mw = RateLimitMiddleware(_ok_app, limiter, trust_tenant_header=True)

    async def _http(tenant: str) -> int:
        sent: list[dict[str, Any]] = []

        async def _send(msg: dict[str, Any]) -> None:
            sent.append(msg)

        await mw(
            {"type": "http", "path": "/api/ping", "headers": [(b"x-tenant-id", tenant.encode())]},
            lambda: None,
            _send,
        )
        return sent[0]["status"]

    async def _scenario() -> None:
        loop = asyncio.get_running_loop()
        loop_tid = threading.get_ident()

        # 1. Cold start via middleware runs initial sync off-loop: while paused on the gate,
        #    other event-loop tasks and direct acquire() calls proceed without blocking.
        entered, release = fake_store.arm_gate(loop)
        first_req = asyncio.create_task(_http("t_slow"))
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        # Event loop is NOT stalled AND self._lock is NOT held while I/O is blocked!
        res_concurrent = limiter.acquire("t_concurrent")
        limiter.release("t_concurrent")
        assert res_concurrent.allowed is True

        release.set()
        fake_store.clear_gate()
        assert await asyncio.wait_for(first_req, timeout=2.0) == 200
        assert await _http("t_slow") == 200
        assert await _http("t_slow") == 429

        # 2. Warm periodic refresh (>2s later) schedules off-loop sync without blocking
        #    either the event loop or concurrent middleware / acquire() requests.
        fake_store.set_rows(
            [{"tenant_id": "t_updated", "rpm": 1, "burst": 1, "max_concurrent": 4, "tpm": 0}],
            "v2",
        )
        entered2, release2 = fake_store.arm_gate(loop)
        bg_done = asyncio.Event()
        orig_bg = limiter._run_background_sync

        def _signaling_bg() -> None:
            try:
                orig_bg()
            finally:
                loop.call_soon_threadsafe(bg_done.set)

        monkeypatch.setattr(limiter, "_run_background_sync", _signaling_bg)
        limiter._quota_checked_at = time.monotonic() - 10.0

        # Direct acquire() from the event loop returns immediately and schedules off-loop refresh.
        res_direct = limiter.acquire("t_other")
        limiter.release("t_other")
        assert res_direct.allowed is True

        # Background worker thread reaches slow I/O gate off the event loop.
        await asyncio.wait_for(entered2.wait(), timeout=2.0)

        # While background sync is paused in I/O, middleware + direct acquire() both succeed immediately.
        assert await _http("t_other") == 200
        res_while_syncing = limiter.acquire("t_other")
        limiter.release("t_other")
        assert res_while_syncing.allowed is True

        # Release the gate and await background sync completion.
        release2.set()
        await asyncio.wait_for(bg_done.wait(), timeout=2.0)
        assert not limiter._bg_sync_inflight

        # Propagated quota for t_updated (burst=1) is now enforced.
        assert await _http("t_updated") == 200
        assert await _http("t_updated") == 429

        assert fake_store.io_threads, "expected quota store I/O to run"
        assert loop_tid not in fake_store.io_threads, "quota store I/O must never run on event-loop thread"

    asyncio.run(_scenario())


def test_rate_limit_sqlite_fast_path_skips_redundant_reads_and_propagates_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    monkeypatch.setattr("openprogram.state.relational.configured_relational_dialect", lambda: "sqlite")
    monkeypatch.setattr("openprogram.state.backend_adapter.distributed_coordination_enabled", lambda: False)

    db_path = tmp_path / "identity" / "tenant_quotas.sqlite"
    store = tenant_quotas.TenantQuotaStore(db_path=db_path)
    monkeypatch.setattr(tenant_quotas, "_DEFAULT_QUOTA_STORE", store)
    monkeypatch.setattr(tenant_quotas, "get_tenant_quota_store", lambda: store)

    try:
        store.upsert_quota("t_fast", rpm=2, burst=2, max_concurrent=4)
        limiter = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=600, burst=100))

        # Initial sync loads t_fast quota.
        assert limiter.sync_from_quota_store(force=False) == 1
        assert limiter.snapshot("t_fast")["policy"]["burst"] == 2

        # Spy on store SQLite/KV methods: unchanged file + unchanged _local_version must do 0 reads.
        ver_calls = 0
        list_calls = 0
        orig_ver = store.current_version
        orig_list = store.list_quotas

        def _counted_ver():
            nonlocal ver_calls
            ver_calls += 1
            return orig_ver()

        def _counted_list(*args, **kwargs):
            nonlocal list_calls
            list_calls += 1
            return orig_list(*args, **kwargs)

        monkeypatch.setattr(store, "current_version", _counted_ver)
        monkeypatch.setattr(store, "list_quotas", _counted_list)

        limiter._quota_checked_at = time.monotonic() - 10.0
        assert limiter.acquire("t_fast").allowed is True
        limiter.release("t_fast")
        assert ver_calls == 0 and list_calls == 0

        # Updating the quota in-process bumps _local_version and propagates after interval.
        store.upsert_quota("t_fast", rpm=5, burst=5, max_concurrent=4)
        limiter._quota_checked_at = time.monotonic() - 10.0
        assert limiter.snapshot("t_fast")["policy"]["burst"] == 5
        assert ver_calls == 1 and list_calls == 1

        # External process / second store writing to the same SQLite file propagates without manual invalidation.
        other_store = tenant_quotas.TenantQuotaStore(db_path=db_path)
        try:
            other_store.upsert_quota("t_fast", rpm=7, burst=7, max_concurrent=4)
            limiter._quota_checked_at = time.monotonic() - 10.0
            assert limiter.snapshot("t_fast")["policy"]["burst"] == 7
        finally:
            other_store.close()

        # Direct external SQLite write bypassing KV adapter (no remote version bump) also propagates.
        import sqlite3

        conn = sqlite3.connect(str(db_path))
        try:
            conn.execute(
                "UPDATE tenant_quotas SET rpm = ?, burst = ?, updated_at = ? WHERE tenant_id = ?",
                (999, 999, time.time() + 10.0, "t_fast"),
            )
            conn.commit()
        finally:
            conn.close()
        limiter._quota_checked_at = time.monotonic() - 10.0
        snap = limiter.snapshot("t_fast")["policy"]
        assert snap["rpm"] == 999 and snap["burst"] == 999
    finally:
        store.close()


def test_manual_set_policy_wins_over_inflight_sync(monkeypatch: pytest.MonkeyPatch):
    limiter = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=600, burst=100))

    # Simulate a manual set_policy() arriving while sync_from_quota_store() is reading the store.
    fake_store = _GatedQuotaStore(
        [{"tenant_id": "t_race", "rpm": 2, "burst": 2, "max_concurrent": 4, "tpm": 0}],
        on_list=lambda: limiter.set_policy("t_race", TenantQuotaPolicy(rpm=99, burst=99, max_concurrent=8)),
    )
    monkeypatch.setattr(tenant_quotas, "_DEFAULT_QUOTA_STORE", fake_store)
    monkeypatch.setattr(tenant_quotas, "get_tenant_quota_store", lambda: fake_store)

    limiter.sync_from_quota_store(force=True)
    assert limiter.snapshot("t_race")["policy"]["rpm"] == 99
    assert limiter.snapshot("t_race")["policy"]["burst"] == 99
