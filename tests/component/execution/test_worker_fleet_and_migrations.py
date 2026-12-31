"""Wave 13A tests: RelationalStore migrations and WorkerRegistry fleet drain."""
from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
import pytest
from starlette.testclient import TestClient

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.settings import system as _routes_system
from openprogram.operations.worker.fleet import (
    WorkerRegistry,
    get_worker_registry,
    reset_worker_registry,
)
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    reset_state_backend_adapter,
)
from openprogram.state.relational import RelationalStore, SchemaMigration
from tests.support.limited_callers import CallerTokens


def _auth_state() -> OwnerAuthState:
    return OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=frozenset({"http://127.0.0.1:18100"}),
    )


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def _isolated(tmp_path: Path, monkeypatch):
    state_dir = tmp_path / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    reset_worker_registry()
    reset_state_backend_adapter()
    yield
    reset_worker_registry()
    reset_state_backend_adapter()


def test_relational_store_migrations_run_once(tmp_path: Path) -> None:
    rel_sql = RelationalStore(db_path=tmp_path / "migs.sqlite", store_name="test")
    try:
        migs = [
            SchemaMigration(version=1, description="init", sql_sqlite="CREATE TABLE items (id TEXT PRIMARY KEY, val REAL);"),
            SchemaMigration(version=2, description="add_tag", sql_sqlite="ALTER TABLE items ADD COLUMN tag TEXT DEFAULT '';"),
        ]
        assert rel_sql.apply_migrations("test", migs) == [1, 2]
        assert rel_sql.apply_migrations("test", migs) == []
        assert rel_sql.applied_versions("test") == (1, 2)
        assert rel_sql.health_check()["ok"] is True
    finally:
        rel_sql.close()


def test_worker_fleet_registry_drain_and_system_routes(tmp_path: Path, monkeypatch) -> None:
    clock = _FakeClock(1000.0)
    adapter = LocalSQLiteStateAdapter(tmp_path / "fleet.db", clock=clock)
    try:
        reg = WorkerRegistry(adapter=adapter, clock=clock)
        reg.register("w_busy", capabilities=("batches",), max_concurrency=4, ttl_s=30.0)
        reg.register("w_idle", capabilities=("batches",), max_concurrency=4, ttl_s=30.0)
        reg.heartbeat("w_busy", active_jobs=3)
        reg.heartbeat("w_idle", active_jobs=0)

        assert {w.worker_id: w.active_jobs for w in reg.list_workers()} == {"w_busy": 3, "w_idle": 0}

        # A Worker that drains no longer counts as ready
        drained = reg.mark_draining("w_idle")
        assert drained is not None and drained.draining is True
        summary = reg.cluster_summary()
        assert (summary["ready"], summary["draining"], summary["total_capacity"]) == (1, 1, 4)

        # Advancing clock past TTL drops stale nodes
        clock.now += 40.0
        assert reg.list_workers(include_stale=False) == []
        summary = reg.cluster_summary()
        assert summary["healthy"] == 0
    finally:
        adapter.close()

    # REST routes + auth
    app = FastAPI()
    _routes_system.register(app)
    fleet_reg = get_worker_registry()
    fleet_reg.register("worker-http-1", capabilities=("batches",))
    callers = CallerTokens(monkeypatch)
    raw_read = callers.issue("ops-reader", scopes=("read:*",))
    raw_admin = callers.issue("ops-admin", scopes=("read:*", "system:reload"))
    client = TestClient(OwnerAuthMiddleware(app, auth_state=_auth_state()), base_url="http://127.0.0.1:18100")

    assert client.get("/api/system/workers").status_code == 401
    list_res = client.get("/api/system/workers", headers={"Authorization": f"Bearer {raw_read}"})
    assert list_res.status_code == 200
    assert any(w["worker_id"] == "worker-http-1" for w in list_res.json()["workers"])

    assert (
        client.post(
            "/api/system/workers/worker-http-1/drain",
            headers={"Authorization": f"Bearer {raw_read}"},
        ).status_code
        == 403
    )
    drain_res = client.post(
        "/api/system/workers/worker-http-1/drain",
        headers={"Authorization": f"Bearer {raw_admin}"},
    )
    assert drain_res.status_code == 200
    assert drain_res.json()["worker"]["draining"] is True
