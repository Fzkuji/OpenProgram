"""Wave 14B tests: ControlPlaneDaemons, concurrent batch drainer & CAS router sync."""
from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from openprogram.models.providers.streaming.routing import AdaptiveModelRouter
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.operations.worker.fleet import WorkerRegistry
from openprogram.state.api_batches import BatchJobStore
from openprogram.state.api_files import ApiFileStore
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)


class _Clock:
    def __init__(self, initial: float = 10_000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _clean_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_SCHEDULER_PATH", raising=False)
    reset_state_backend_adapter()
    yield
    reset_state_backend_adapter()


def test_batch_claim_and_concurrent_ordered_execution(tmp_path) -> None:
    files = ApiFileStore(db_path=tmp_path / "files.db", blobs_dir=tmp_path / "blobs")
    batches = BatchJobStore(db_path=tmp_path / "batches.db")
    try:
        lines = [
            json.dumps({
                "custom_id": f"req-{i}",
                "method": "POST",
                "url": "/v1/responses",
                "body": {"input": f"hello {i}"},
            })
            for i in range(6)
        ]
        fmeta = files.create_file(
            "in.jsonl",
            ("\n".join(lines) + "\n").encode("utf-8"),
            purpose="batch",
            workspace_id="ws-b",
        )
        batch = batches.create_batch(
            input_file_id=fmeta["id"],
            endpoint="/v1/responses",
            workspace_id="ws-b",
            file_store=files,
        )
        c1 = batches.claim_next_pending_batch(worker_id="w1")
        c2 = batches.claim_next_pending_batch(worker_id="w2")
        assert c1 is not None and c1["id"] == batch["id"] and c1["status"] == "in_progress"
        assert c2 is None

        active = 0
        peak = 0

        async def _exec(item: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0)
                return 200, {"echo": item["custom_id"]}
            finally:
                active -= 1

        done = asyncio.run(
            batches.execute_batch_async(
                batch["id"],
                _exec,
                file_store=files,
                max_concurrency=3,
                already_claimed=True,
            )
        )
        assert done["status"] == "completed"
        assert done["request_counts"] == {"total": 6, "completed": 6, "failed": 0}
        loaded = files.read_content(done["output_file_id"], workspace_id="ws-b")
        assert loaded is not None
        out_rows = [json.loads(line) for line in loaded[1].decode("utf-8").splitlines() if line.strip()]
        assert [r["custom_id"] for r in out_rows] == [f"req-{i}" for i in range(6)]
    finally:
        batches.close()
        files.close()


def test_adaptive_router_cas_publish_merges_concurrent_workers(tmp_path) -> None:
    clock = _Clock(2000.0)
    kv = LocalSQLiteStateAdapter(tmp_path / "router_kv.db", clock=clock)
    r1 = AdaptiveModelRouter(clock=clock, wall_clock=clock, adapter=kv)
    r2 = AdaptiveModelRouter(clock=clock, wall_clock=clock, adapter=kv)
    try:
        r1.record_outcome("openai", "gpt-5", latency_ms=100.0, ok=True, cache_read_tokens=10, input_tokens=100)
        clock.now += 1.0
        r2.record_outcome("openai", "gpt-5", latency_ms=300.0, ok=False, cache_read_tokens=20, input_tokens=100)
        clock.now += 1.0
        r1.record_outcome("openai", "gpt-5", latency_ms=200.0, ok=True, cache_read_tokens=30, input_tokens=100)

        r3 = AdaptiveModelRouter(clock=clock, wall_clock=clock, adapter=kv)
        synced = r3.sync_from_shared()
        assert synced == 1
        snap = next(r for r in r3.snapshot() if r["provider"] == "openai" and r["model_id"] == "gpt-5")
        assert snap["samples"] == 3
        assert snap["cache_read_tokens"] == 60
        assert snap["input_tokens"] == 300
        assert snap["p95_latency_ms"] >= 200.0
    finally:
        kv.close()


def test_control_plane_daemons_drain_batches_and_routes_and_respect_a_drain(tmp_path, monkeypatch) -> None:
    clock = _Clock(8000.0)
    adapter = LocalSQLiteStateAdapter(tmp_path / "cp_state.db", clock=clock)
    monkeypatch.setattr("openprogram.state.backend_adapter._DEFAULT_ADAPTER", adapter)
    fleet = WorkerRegistry(adapter=adapter, clock=clock)
    fleet.register(worker_id="w-main", capabilities=("batches",))

    files = ApiFileStore(db_path=tmp_path / "files.db", blobs_dir=tmp_path / "blobs")
    batches = BatchJobStore(db_path=tmp_path / "batches.db")
    peer_router = AdaptiveModelRouter(clock=clock, wall_clock=clock, adapter=adapter)
    peer_router.record_outcome("anthropic", "claude-4", latency_ms=150.0, ok=True)
    daemon_router = AdaptiveModelRouter(clock=clock, wall_clock=clock, adapter=adapter)

    try:
        bf = files.create_file(
            "b.jsonl",
            (json.dumps({"custom_id": "b1", "method": "POST", "url": "/v1/responses", "body": {"input": "hi"}}) + "\n").encode("utf-8"),
            purpose="batch",
        )
        b_rec = batches.create_batch(input_file_id=bf["id"], endpoint="/v1/responses", file_store=files)

        async def _ok_batch(_item):
            return 200, {"done": True}

        daemons = ControlPlaneDaemons(
            worker_id="w-main",
            router_sync_interval_s=10.0,
            batch_store=batches,
            file_store=files,
            batch_executor_factory=lambda _b: _ok_batch,
            fleet_registry=fleet,
            adaptive_router=daemon_router,
            clock=clock,
        )

        # Run 1 tick -> everything drains cleanly
        rep = asyncio.run(daemons.run_once())
        assert rep.errors == ()
        assert rep.batches_executed == 1
        assert rep.router_routes_synced == 1
        assert daemons.active_jobs_count() == 0

        assert batches.get_batch(b_rec["id"])["status"] == "completed"

        # Draining worker stops claiming new batches
        fleet.mark_draining("w-main")
        batches.create_batch(input_file_id=bf["id"], endpoint="/v1/responses", file_store=files)
        clock.now += 20.0
        peer_router.record_outcome("anthropic", "claude-4", latency_ms=120.0, ok=True)

        rep2 = asyncio.run(daemons.run_once())
        assert rep2.batches_executed == 0
        assert rep2.router_routes_synced == 1
    finally:
        batches.close()
        files.close()
        adapter.close()
