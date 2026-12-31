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
from openprogram.runtime.scheduler import worker as sched_worker
from openprogram.state.backend_adapter import (
    DistributedQueueAdapter,
    LocalSQLiteStateAdapter,
    distributed_coordination_enabled,
    reset_state_backend_adapter,
)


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
        speaker_kind: str = "oauth_client",
        authority_tier: str = "paired",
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

    async def send_text(self, payload: str) -> None:
        self.sent.append(payload)


@pytest.fixture(autouse=True)
def _clean_singletons(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", raising=False)
    monkeypatch.delenv("OPENPROGRAM_SHARED_LIMITERS", raising=False)
    reset_state_backend_adapter()
    reset_replay_buffer()
    broadcasts.uninstall_cross_worker_broadcast_bridge()
    openai_compatible.set_response_kv_adapter(None)
    openai_compatible._RESPONSE_CONVERSATIONS.clear()
    openai_compatible._CONVERSATION_OWNERS.clear()
    yield
    openai_compatible.set_response_kv_adapter(None)
    openai_compatible._RESPONSE_CONVERSATIONS.clear()
    openai_compatible._CONVERSATION_OWNERS.clear()
    broadcasts.uninstall_cross_worker_broadcast_bridge()
    reset_replay_buffer()
    reset_state_backend_adapter()


def test_distributed_queue_adapter_sqlite(tmp_path, monkeypatch) -> None:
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
            {"speaker_kind": "oauth_client", "workspace_id": "ws_alpha", "principal_id": "user_2", "scopes": ["chat:write"]},
        ) is True
        assert openai_compatible._conversation_allowed_for_actor(
            "api_conv_1",
            {"session_id": "api_conv_1", "agent_id": "main"},
            {"speaker_kind": "oauth_client", "workspace_id": "ws_beta", "principal_id": "user_3", "scopes": ["chat:write"]},
        ) is False
    finally:
        adapter.close()


def test_multiworker_scheduler_distributed_lease(tmp_path, monkeypatch) -> None:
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
    finally:
        shared_adapter.close()
