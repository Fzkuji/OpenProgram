"""Wave 13F-2 tests: RelationalStore, PR watchdog, fleet HA, router, DLP & metrics."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from openprogram.models.providers.streaming.routing import (
    AdaptiveModelRouter,
    ModelRouteCandidate,
)
from openprogram.models.usage.context import usage_scope
from openprogram.operations.pr_watchdog import CICheckResult, PRWatchdogService
from openprogram.operations.telemetry.metrics_export import RuntimeMetricsRegistry
from openprogram.operations.worker.fleet import WorkerRegistry
from openprogram.runtime.tool_calls.screening import screen
from openprogram.state.backend_adapter import LocalSQLiteStateAdapter
from openprogram.state.safeguards.dlp import (
    DLPPolicy,
    get_anomaly_detector,
    get_dlp_engine,
    reset_dlp_engine,
)
from openprogram.state.relational import RelationalStore, SchemaMigration


def _isolate_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    monkeypatch.setattr(paths, "_root_mode_checked", set())
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    return state


def test_relational_store_savepoint_rolls_back_only_the_inner_part(tmp_path):
    store = RelationalStore(db_path=tmp_path / "rel.sqlite", store_name="rel")
    try:
        store.apply_migrations(
            "rel",
            [SchemaMigration(version=1, description="init", sql_sqlite="CREATE TABLE kv (k TEXT PRIMARY KEY, v TEXT)")],
        )
        with store.transaction():
            store.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("outer", "1"))
            with pytest.raises(RuntimeError), store.transaction():
                store.execute("INSERT INTO kv (k, v) VALUES (?, ?)", ("inner", "2"))
                raise RuntimeError("abort inner only")
        rows = store.fetchall("SELECT k FROM kv ORDER BY k")
        assert [r["k"] for r in rows] == ["outer"]
    finally:
        store.close()


def test_pr_watchdog_pending_ci_fleet_drain_and_router_merge(tmp_path, monkeypatch):
    state = _isolate_home(tmp_path, monkeypatch)

    # 1) PRWatchdogService treats queued/in_progress CI as pending (not passed)
    svc = PRWatchdogService(db_path=state / "wd.sqlite")
    try:
        repo = tmp_path / "repo"
        repo.mkdir(exist_ok=True)
        run = svc.create_run(repo_path=str(repo), branch="feat/ci")
        res = svc.evaluate_and_heal(
            run["run_id"],
            verifier_fn=lambda _r: {"passed": True, "checks": 2, "failures": []},
            ci_fetcher=lambda _r: [CICheckResult(name="tests", status="in_progress", conclusion="")],
        )
        assert res["status"] == "pending"
        assert res["ready_to_merge"] is False
    finally:
        svc.close()

    # 2) WorkerRegistry sticky drain survives concurrent heartbeat & clean stop_heartbeat_loop
    adapter = LocalSQLiteStateAdapter(state / "fleet_kv.sqlite")
    reg = WorkerRegistry(adapter=adapter)
    try:
        reg.register("w1", host="h1", pid=100, capabilities=("workflows",))
        reg.mark_draining("w1")
        hb = reg.heartbeat("w1", active_jobs=2)
        assert hb is not None and hb.draining is True
        reg.start_heartbeat_loop("w1", interval_s=0.5)
        reg.stop_heartbeat_loop()
    finally:
        adapter.close()

    # 3) AdaptiveModelRouter sample-weighted sync & cross-worker KV prefix affinity pin
    r_kv = LocalSQLiteStateAdapter(state / "router_kv.sqlite")
    try:
        now = [1000.0]
        r1 = AdaptiveModelRouter(adapter=r_kv, clock=lambda: now[0], wall_clock=lambda: now[0])
        r2 = AdaptiveModelRouter(adapter=r_kv, clock=lambda: now[0], wall_clock=lambda: now[0])

        for _ in range(50):
            r1.record_outcome("anthropic", "claude-sonnet", latency_ms=100.0, ok=True)
        now[0] += 5.0
        # Fresh peer r2 records only 1 slow sample: sync_from_shared must blend, not wipe r1's 50 samples
        r2.record_outcome("anthropic", "claude-sonnet", latency_ms=1000.0, ok=True)
        r1.sync_from_shared()
        snap = {(s["provider"], s["model_id"]): s for s in r1.snapshot()}
        assert snap[("anthropic", "claude-sonnet")]["ewma_latency_ms"] < 200.0

        # Cross-worker KV prefix pin influences r2 even though r1 recorded it
        r1.record_prefix_affinity("pref-1", "openai", "gpt-4o", ttl_s=60.0)
        cand_pinned = ModelRouteCandidate(provider="openai", model_id="gpt-4o")
        cand_other = ModelRouteCandidate(provider="google", model_id="gemini-2.5")
        assert r2.health_score(cand_pinned, prefix_key="pref-1") < r2.health_score(cand_other, prefix_key="pref-1")
    finally:
        r_kv.close()


def test_screening_uses_the_workspace_policy_and_metrics_stay_bounded(tmp_path, monkeypatch):
    _isolate_home(tmp_path, monkeypatch)
    reset_dlp_engine()
    try:
        # 1) Screening a result picks up workspace_id from usage_scope and bounds caches
        dlp = get_dlp_engine()
        dlp.set_policy(DLPPolicy(enabled=True, mode="redact"), workspace_id="ws-dlp")

        @dataclass
        class _FakeResult:
            content: list[Any]
            details: dict[str, Any]
            is_error: bool = False

            def model_copy(self, *, update: dict[str, Any]):
                data = {"content": self.content, "details": self.details, "is_error": self.is_error, **update}
                return _FakeResult(**data)

        class _TextPart(SimpleNamespace):
            def model_copy(self, *, update: dict[str, Any]):
                return _TextPart(type=self.type, text=update.get("text", self.text))

        call = SimpleNamespace(id="call-dlp", name="bash", arguments={})
        res = _FakeResult(
            content=[_TextPart(type="text", text="secret=sk-1234567890abcdefghijklmnop")],
            details={},
        )
        with usage_scope(workspace_id="ws-dlp"):
            scrubbed = screen(call, res)
        assert "sk-1234567890abcdefghijklmnop" not in scrubbed.content[0].text
        assert dlp._compiled_cache is not None
        assert get_anomaly_detector() is not None

        # 2) RuntimeMetricsRegistry rejects negative counters, evicts stale types, and validates histogram buckets
        reg = RuntimeMetricsRegistry(max_series=16)
        with pytest.raises(ValueError, match="non-negative"):
            reg.inc("bad_counter", -1.0)
        reg.observe_histogram("lat_ms", 12.0, buckets=(10.0, 50.0))
        with pytest.raises(ValueError, match="buckets mismatch"):
            reg.observe_histogram("lat_ms", 15.0, buckets=(5.0, 100.0))
        for i in range(20):
            reg.set_gauge(f"ephemeral_g_{i}", float(i))
        assert "ephemeral_g_0" not in reg._metric_types
    finally:
        reset_dlp_engine()
