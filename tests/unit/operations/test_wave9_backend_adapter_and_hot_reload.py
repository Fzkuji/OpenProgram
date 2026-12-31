"""Unit tests for Wave 9D: Distributed backend adapters, shared counters, and hot config reload."""
from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
import pytest

from openprogram.interfaces.server.routes.settings import system as system_routes
from openprogram.models.providers.streaming.budget import (
    BudgetExhaustedError,
    SpendCircuitBreaker,
    get_spend_circuit_breaker,
    reset_spend_circuit_breaker,
)
from openprogram.operations.worker.config_reloader import (
    reset_config_reloader,
)
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state.backend_adapter import (
    DistributedLockAdapter,
    KVStateAdapter,
    LocalSQLiteStateAdapter,
    PubSubReplayAdapter,
    RateLimitCountersAdapter,
)


def test_local_sqlite_state_adapter_kv_lock_counter_pubsub(tmp_path):
    now = {"t": 1000.0}
    adapter = LocalSQLiteStateAdapter(tmp_path / "state_adapter.db", clock=lambda: now["t"])
    assert isinstance(adapter, KVStateAdapter)
    assert isinstance(adapter, DistributedLockAdapter)
    assert isinstance(adapter, RateLimitCountersAdapter)
    assert isinstance(adapter, PubSubReplayAdapter)

    # CAS & TTL expiration.
    assert adapter.cas("ns", "k1", None, b"v1", ttl_s=10.0) is True
    assert adapter.cas("ns", "k1", None, b"v2") is False
    assert adapter.get("ns", "k1") == b"v1"
    now["t"] += 15.0
    assert adapter.get("ns", "k1") is None

    # Lease-backed lock acquire / renew / expiry takeover / release.
    assert adapter.acquire("job:1", owner="w1", ttl_s=5.0) is True
    assert adapter.acquire("job:1", owner="w2", ttl_s=5.0) is False
    assert adapter.renew("job:1", owner="w1", ttl_s=10.0) is True
    now["t"] += 11.0
    assert adapter.acquire("job:1", owner="w2", ttl_s=5.0) is True
    assert adapter.release("job:1", owner="w2") is True

    # PubSub publish + cursor replay.
    s1 = adapter.publish("chan", '{"n":1}')
    s2 = adapter.publish("chan", '{"n":2}')
    assert adapter.replay_since("chan", s1) == [(s2, '{"n":2}')]
    adapter.close()


def test_shared_counter_adapter_across_two_workers(tmp_path):
    now = {"t": 2000.0}
    shared = LocalSQLiteStateAdapter(tmp_path / "shared.db", clock=lambda: now["t"])

    # Two independent SpendCircuitBreaker instances share spend cap via counter_adapter.
    sb1 = SpendCircuitBreaker(tenant_cap_usd=0.50, counter_adapter=shared, clock=lambda: now["t"])
    sb2 = SpendCircuitBreaker(tenant_cap_usd=0.50, counter_adapter=shared, clock=lambda: now["t"])
    sb1.record_spend(0.60, tenant_id="tenant-x")
    with pytest.raises(BudgetExhaustedError):
        sb2.check_before_request(tenant_id="tenant-x")
    shared.close()


def test_hot_config_reload_route_updates_spend(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_config_reloader()
    reset_spend_circuit_breaker()
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps({
            "spend": {"global_cap_usd": 12.5, "tenant_cap_usd": 3.0},
        }),
        encoding="utf-8",
    )

    app = FastAPI()
    system_routes.register(app)
    auth = owner_authority("owner/install/0123456789abcdef")

    async def _call(authority=None):
        sent = []

        async def _recv():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def _send(msg):
            sent.append(msg)

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "POST",
                "scheme": "http",
                "path": "/api/system/reload",
                "raw_path": b"/api/system/reload",
                "query_string": b"",
                "headers": [],
                "state": {"authority": authority} if authority is not None else {},
                "client": ("127.0.0.1", 18100),
                "server": ("127.0.0.1", 18100),
            },
            _recv,
            _send,
        )
        return sent[0]["status"], json.loads(b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8"))

    async def _run():
        st_unauth, _ = await _call()
        assert st_unauth == 401
        st_ok, body = await _call(authority=auth)
        assert st_ok == 200 and body["ok"] is True
        assert "spend_circuit_breaker" in body["hooks_applied"]
        assert get_spend_circuit_breaker().snapshot()["global_cap_usd"] == pytest.approx(12.5)

    try:
        asyncio.run(_run())
    finally:
        reset_config_reloader()
        reset_spend_circuit_breaker()
