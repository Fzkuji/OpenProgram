"""Wave 12B tests: DistributedQueueAdapter, CrossWorkerBroadcastBridge, KV responses state, and multi-worker leases."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

import openprogram.interfaces.server.server as server_state
from openprogram.interfaces.server.replay_buffer import (
    CrossWorkerBroadcastBridge,
    FrameReplayBuffer,
    reset_replay_buffer,
)
from openprogram.interfaces.server.routes import openai_compatible
from openprogram.interfaces.server.server_runtime import broadcasts
from openprogram.runtime.events import make_event
from openprogram.runtime.events.webhooks import (
    WebhookDeliveryWorker,
    WebhookDispatcher,
    WebhookStore,
)
from openprogram.runtime.scheduler import worker as sched_worker
from openprogram.state.backend_adapter import (
    DistributedQueueAdapter,
    LocalSQLiteStateAdapter,
    RedisStateAdapter,
    distributed_coordination_enabled,
    reset_state_backend_adapter,
)


class _FakeRedis:
    def __init__(self) -> None:
        self._kv: dict[str, bytes] = {}
        self._lists: dict[str, list[str]] = {}
        self._ttls: dict[str, int] = {}

    def ping(self) -> bool:
        return True

    def get(self, key: str):
        val = self._kv.get(key)
        return val

    def set(self, key: str, value: bytes | str, nx: bool = False, ex: int | None = None):
        if nx and key in self._kv:
            return False
        raw = value.encode("utf-8") if isinstance(value, str) else bytes(value)
        self._kv[key] = raw
        if ex is not None:
            self._ttls[key] = int(ex)
        return True

    def delete(self, key: str) -> int:
        self._ttls.pop(key, None)
        return 1 if self._kv.pop(key, None) is not None else 0

    def scan_iter(self, match: str = "*"):
        prefix = match[:-1] if match.endswith("*") else match
        return [k for k in list(self._kv) if k.startswith(prefix)]

    def expire(self, key: str, ttl: int) -> bool:
        if key in self._kv:
            self._ttls[key] = int(ttl)
            return True
        return False


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now


class _MockWS:
    def __init__(
        self,
        *,
        workspace_id: str | None = None,
        principal_id: str | None = None,
        speaker_kind: str = "api_key",
        authority_tier: str = "paired",
        session_filter: str | None = None,
    ) -> None:
        self.sent: list[str] = []
        if authority_tier == "owner" and principal_id is not None:
            from openprogram.runtime.permissions.authority import owner_authority

            auth = dict(owner_authority(principal_id))
            if workspace_id is not None:
                auth["workspace_id"] = workspace_id
        else:
            auth = {
                "speaker_kind": speaker_kind,
                "authority_tier": authority_tier,
                "scopes": ["ws:connect"],
            }
            if workspace_id is not None:
                auth["workspace_id"] = workspace_id
            if principal_id is not None:
                auth["principal_id"] = principal_id
        self.scope = {
            "state": {
                "authority": auth,
                "owner_principal_id": principal_id,
            }
        }
        self._session_filter = session_filter

    def accepts_session(self, session_id: str | None) -> bool:
        if self._session_filter is None:
            return True
        return session_id == self._session_filter

    async def send_text(self, payload: str) -> None:
        self.sent.append(payload)


@pytest.fixture(autouse=True)
def _clean_singletons(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_SHARED_LIMITERS", raising=False)
    monkeypatch.delenv("OPENPROGRAM_STATE_BACKEND", raising=False)
    reset_state_backend_adapter()
    reset_replay_buffer()
    broadcasts.uninstall_cross_worker_broadcast_bridge()
    broadcasts.reset_broadcast_topic_index()
    openai_compatible.set_response_kv_adapter(None)
    openai_compatible._RESPONSE_CONVERSATIONS.clear()
    openai_compatible._CONVERSATION_OWNERS.clear()
    yield
    openai_compatible.set_response_kv_adapter(None)
    openai_compatible._RESPONSE_CONVERSATIONS.clear()
    openai_compatible._CONVERSATION_OWNERS.clear()
    broadcasts.uninstall_cross_worker_broadcast_bridge()
    broadcasts.reset_broadcast_topic_index()
    reset_replay_buffer()
    reset_state_backend_adapter()


def test_distributed_queue_adapter_sqlite_and_redis(tmp_path, monkeypatch) -> None:
    assert distributed_coordination_enabled() is False
    monkeypatch.setenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", "1")
    assert distributed_coordination_enabled() is True

    clock = _FakeClock(1000.0)
    adapter = LocalSQLiteStateAdapter(tmp_path / "queue.db", clock=clock)
    assert isinstance(adapter, DistributedQueueAdapter)
    try:
        j_low = adapter.enqueue("runs", b"low", priority=1, dedupe_key="k1")
        j_dup = adapter.enqueue("runs", b"low-dup", priority=99, dedupe_key="k1")
        assert j_dup == j_low
        j_high = adapter.enqueue("runs", b"high", priority=10)
        j_delayed = adapter.enqueue("runs", b"later", priority=50, delay_s=30.0)

        depth0 = adapter.queue_depth("runs")
        assert depth0 == {"ready": 2, "leased": 0, "total": 3}

        lease1 = adapter.lease_next("runs", consumer="w1", visibility_timeout_s=10.0)
        lease2 = adapter.lease_next("runs", consumer="w2", visibility_timeout_s=10.0)
        lease3 = adapter.lease_next("runs", consumer="w3", visibility_timeout_s=10.0)
        assert lease1 is not None and lease1.job_id == j_high and lease1.payload == b"high"
        assert lease2 is not None and lease2.job_id == j_low and lease2.payload == b"low"
        assert lease3 is None

        # Wrong consumer cannot ack or nack
        assert adapter.ack("runs", j_high, consumer="w2") is False
        assert adapter.nack("runs", j_high, consumer="w2") is False
        assert adapter.ack("runs", j_high, consumer="w1") is True

        # Only its owner extends a lease; extended, it outlasts its first timeout
        assert adapter.extend_lease("runs", j_low, consumer="w1", visibility_timeout_s=60.0) is False
        clock.now += 9.0
        assert adapter.extend_lease("runs", j_low, consumer="w2", visibility_timeout_s=10.0) is True
        clock.now += 9.0
        assert adapter.lease_next("runs", consumer="w3", visibility_timeout_s=10.0) is None

        # Visibility timeout expiry makes j_low redeliverable to w3 with attempts=2
        clock.now += 2.0
        redelivered = adapter.lease_next("runs", consumer="w3", visibility_timeout_s=10.0)
        assert redelivered is not None
        assert redelivered.job_id == j_low
        assert redelivered.attempts == 2
        assert redelivered.lease_owner == "w3"
        assert adapter.extend_lease("runs", j_low, consumer="w2") is False  # taken over

        # nack returns it ready
        assert adapter.nack("runs", j_low, consumer="w3", delay_s=0.0) is True
        depth1 = adapter.queue_depth("runs")
        assert depth1["ready"] == 1 and depth1["total"] == 2

        # Delayed job becomes visible after delay_s
        clock.now += 25.0
        nxt1 = adapter.lease_next("runs", consumer="w1")
        nxt2 = adapter.lease_next("runs", consumer="w1")
        assert {nxt1.job_id, nxt2.job_id} == {j_low, j_delayed}
        assert adapter.ack("runs", j_low, consumer="w1") is True
        assert adapter.ack("runs", j_delayed, consumer="w1") is True
        assert adapter.queue_depth("runs") == {"ready": 0, "leased": 0, "total": 0}
    finally:
        adapter.close()

    # RedisStateAdapter parity with minimal fake Redis client
    rclock = _FakeClock(2000.0)
    radapter = RedisStateAdapter(client=_FakeRedis(), clock=rclock)
    assert isinstance(radapter, DistributedQueueAdapter)
    r1 = radapter.enqueue("q", b"one", priority=2, dedupe_key="d1")
    assert radapter.enqueue("q", b"dup", priority=2, dedupe_key="d1") == r1
    r2 = radapter.enqueue("q", b"two", priority=9)
    assert radapter.queue_depth("q") == {"ready": 2, "leased": 0, "total": 2}
    got1 = radapter.lease_next("q", consumer="ra", visibility_timeout_s=5.0)
    assert got1 is not None and got1.job_id == r2
    assert radapter.extend_lease("q", r2, consumer="rb") is False
    assert radapter.extend_lease("q", r2, consumer="ra", visibility_timeout_s=20.0) is True
    rclock.now += 10.0
    assert radapter.queue_depth("q") == {"ready": 1, "leased": 1, "total": 2}
    assert radapter.nack("q", r2, consumer="ra") is True
    assert radapter.ack("q", r2, consumer="ra") is False  # already nacked
    got2 = radapter.lease_next("q", consumer="rb", visibility_timeout_s=5.0)
    assert got2 is not None and got2.job_id == r2 and got2.attempts == 2
    assert radapter.ack("q", r2, consumer="rb") is True


def test_cross_worker_broadcast_bridge_fanout_and_tenant_isolation(tmp_path) -> None:
    alice = "owner/install/0123456789abcdef"
    bob = "owner/install/fedcba9876543210"
    adapter = LocalSQLiteStateAdapter(tmp_path / "pubsub.db")
    try:
        # Worker A installs bridge and emits tenant-scoped + principal-scoped frames
        bridge_a = broadcasts.install_cross_worker_broadcast_bridge(
            adapter,
            worker_id="worker-a",
            start_poller=False,
        )
        broadcasts._broadcast(
            {"type": "run_event", "data": {"session_id": "s_ws1", "workspace_id": "ws_1", "msg": "hi"}}
        )
        broadcasts._broadcast_to_principal(
            {"type": "owner_notice", "data": {"session_id": "s_ws1", "workspace_id": "ws_1"}},
            principal_id=alice,
        )
        # Worker A's own poll ignores its self-published frames (0 remote frames)
        assert bridge_a.poll_once() == 0

        # Simulate Worker B on separate ReplayBuffer + WS connections with a running loop
        async def _verify_worker_b() -> None:
            buf_b = FrameReplayBuffer()
            sse_queue, unsub_sse = buf_b.subscribe(session_ids=("s_ws1",), workspace_id="ws_1", include_all_principals=True)
            ws_owner_alice = _MockWS(workspace_id="ws_1", principal_id=alice, speaker_kind="owner", authority_tier="owner")
            ws_owner_bob = _MockWS(workspace_id="ws_1", principal_id=bob, speaker_kind="owner", authority_tier="owner")
            ws_ws1_api = _MockWS(workspace_id="ws_1", principal_id="api_1")
            ws_foreign_ws = _MockWS(workspace_id="ws_2", principal_id="api_2")

            with server_state._ws_lock:
                old_conns = server_state._ws_connections
                old_loop = server_state._loop
                server_state._ws_connections = [ws_owner_alice, ws_owner_bob, ws_ws1_api, ws_foreign_ws]
                server_state._loop = asyncio.get_running_loop()
            try:
                bridge_b = CrossWorkerBroadcastBridge(
                    adapter,
                    worker_id="worker-b",
                    replay_buffer=buf_b,
                    on_remote_frame=broadcasts._deliver_remote_frame,
                )
                count = bridge_b.poll_once()
                assert count == 2
                for _ in range(4):
                    await asyncio.sleep(0)
                # SSE queue on Worker B received both frames
                assert sse_queue.qsize() == 2
                assert len(ws_owner_alice.sent) == 2
                assert len(ws_owner_bob.sent) == 1
                assert "run_event" in ws_owner_bob.sent[0]
                assert len(ws_ws1_api.sent) == 1
                assert len(ws_foreign_ws.sent) == 0
            finally:
                unsub_sse()
                with server_state._ws_lock:
                    server_state._ws_connections = old_conns
                    server_state._loop = old_loop

        asyncio.run(_verify_worker_b())
    finally:
        broadcasts.uninstall_cross_worker_broadcast_bridge()
        adapter.close()


def test_cross_worker_responses_kv_continuation_and_tenant_isolation(tmp_path) -> None:
    adapter = LocalSQLiteStateAdapter(tmp_path / "kv_resp.db")
    try:
        openai_compatible.set_response_kv_adapter(adapter)
        openai_compatible.remember_response_conversation("resp_100", "api_conv_1")
        openai_compatible._remember_conversation_owner(
            "api_conv_1",
            {"workspace_id": "ws_alpha", "principal_id": "user_1"},
        )

        # Simulate Worker B by clearing Worker A's in-memory caches
        openai_compatible._RESPONSE_CONVERSATIONS.clear()
        openai_compatible._CONVERSATION_OWNERS.clear()

        assert openai_compatible.resolve_previous_response("resp_100") == "api_conv_1"
        assert openai_compatible._conversation_allowed_for_actor(
            "api_conv_1",
            {"session_id": "api_conv_1", "agent_id": "main"},
            {"speaker_kind": "api_key", "workspace_id": "ws_alpha", "principal_id": "user_2", "scopes": ["chat:write"]},
        ) is True
        assert openai_compatible._conversation_allowed_for_actor(
            "api_conv_1",
            {"session_id": "api_conv_1", "agent_id": "main"},
            {"speaker_kind": "api_key", "workspace_id": "ws_beta", "principal_id": "user_3", "scopes": ["chat:write"]},
        ) is False
    finally:
        adapter.close()


def test_multiworker_scheduler_and_webhook_distributed_leases(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", "1")
    shared_adapter = LocalSQLiteStateAdapter(tmp_path / "state_adapter.db")
    try:
        # Patch scheduler task loading/spawning in tmp_path
        tasks = [
            {
                "id": "job_cron_1",
                "cron": "* * * * *",
                "prompt": "ping",
                "enabled": True,
                "catch_up": False,
            }
        ]
        sched_dir = tmp_path / "schedules"
        sched_dir.mkdir(parents=True, exist_ok=True)
        sched_file = sched_dir / "tasks.json"
        monkeypatch.setattr(sched_worker, "_resolve_path", lambda: str(sched_file))
        monkeypatch.setattr(sched_worker, "_load", lambda _p: list(tasks))
        monkeypatch.setattr(sched_worker, "_entry_due", lambda *_a, **_k: True)
        monkeypatch.setattr(sched_worker, "_record_missed", lambda *_a, **_k: False)
        claims = {"n": 0}

        def _fake_claim(entry, _now, reboot=False):
            claims["n"] += 1
            return (f"tok_{claims['n']}", False, None, {"claimed": True})

        monkeypatch.setattr(sched_worker, "_claim_entry", _fake_claim)
        monkeypatch.setattr(sched_worker, "_spawn", lambda *_a, **_k: SimpleNamespace(pid=None))

        import datetime as dt

        fixed_now = dt.datetime(2026, 12, 8, 12, 30)
        fired_w1 = sched_worker._tick(
            {},
            now=fixed_now,
            lock_adapter=shared_adapter,
            worker_id="sched-a",
        )
        fired_w2 = sched_worker._tick(
            {},
            now=fixed_now,
            lock_adapter=shared_adapter,
            worker_id="sched-b",
        )
        assert fired_w1 == 1
        assert fired_w2 == 0
        assert claims["n"] == 1

        # WebhookDeliveryWorker auto-binds distributed lock adapter when enabled
        wh_store = WebhookStore(tmp_path / "wh.db", state_dir=tmp_path)
        try:
            wh_store.create_subscription(
                url="https://127.0.0.1/cb",
                event_types=("execution.completed",),
                workspace_id="ws_1",
                allow_private_urls=True,
            )
            sent_urls: list[str] = []
            disp = WebhookDispatcher(
                wh_store,
                sender=lambda url, _h, _b: (sent_urls.append(url) or 200, None),
                allow_private_urls=True,
            )
            queued = disp.enqueue_event(
                make_event("execution.completed", "runtime", {"workspace_id": "ws_1"})
            )
            assert len(queued) == 1
            delivery_id = queued[0].delivery_id

            # Auto-bound lock adapter exists because OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE=1
            w1 = WebhookDeliveryWorker(wh_store, disp, worker_id="wh-1")
            w2 = WebhookDeliveryWorker(wh_store, disp, worker_id="wh-2")
            assert w1._lock_adapter is not None
            assert w2._lock_adapter is not None

            # Simulate delivery lease currently held by another worker
            assert shared_adapter.acquire(f"webhook_delivery:{delivery_id}", owner="wh-holder", ttl_s=60.0) is True
            assert w2.run_once(now=9999999999.0) == []
            assert sent_urls == []

            shared_adapter.release(f"webhook_delivery:{delivery_id}", owner="wh-holder")
            # Now w1 acquires lease and delivers once cleanly
            res = w1.run_once(now=9999999999.0)
            assert len(res) == 1 and res[0].status == "delivered"
            assert sent_urls == ["https://127.0.0.1/cb"]
        finally:
            wh_store.close()
    finally:
        shared_adapter.close()
