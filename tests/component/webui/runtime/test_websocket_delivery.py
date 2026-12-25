from __future__ import annotations

import asyncio
import json

import pytest
from starlette.websockets import WebSocketDisconnect

from openprogram.interfaces.server import server, ws_delivery
from openprogram.interfaces.server.ws_delivery import MAX_QUEUE_FRAMES, QueuedWebSocket
from tests.support.owner_client import OWNER_SCOPE


class _SlowWebSocket:
    scope = OWNER_SCOPE

    def __init__(self) -> None:
        self.accepted = asyncio.Event()
        self.blocked = asyncio.Event()
        self.release = asyncio.Event()
        self.disconnect = asyncio.Event()
        self.sent: list[dict] = []
        self.inflight = 0
        self.max_inflight = 0
        self.closed: tuple[int, str] | None = None

    async def accept(self) -> None:
        self.accepted.set()

    async def send_text(self, payload: str) -> None:
        self.inflight += 1
        self.max_inflight = max(self.max_inflight, self.inflight)
        try:
            if len(self.sent) >= 2:
                self.blocked.set()
                await self.release.wait()
            self.sent.append(json.loads(payload))
        finally:
            self.inflight -= 1

    async def receive_text(self) -> str:
        await self.disconnect.wait()
        raise WebSocketDisconnect(1000)

    async def close(self, code: int, reason: str) -> None:
        self.closed = (code, reason)
        self.release.set()
        self.disconnect.set()


class _FailingWebSocket(_SlowWebSocket):
    async def send_text(self, payload: str) -> None:
        if len(self.sent) >= 2:
            raise RuntimeError("transport failed")
        self.sent.append(json.loads(payload))


class _BlockedTransport:
    def __init__(self) -> None:
        self.started = asyncio.Event()

    async def send_text(self, _payload: str) -> None:
        self.started.set()
        await asyncio.Event().wait()


class _GateTransport:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.sent: list[dict] = []
        self.closed: tuple[int, str] | None = None

    async def send_text(self, payload: str) -> None:
        self.started.set()
        await self.release.wait()
        self.sent.append(json.loads(payload))

    async def close(self, code: int, reason: str) -> None:
        self.closed = (code, reason)
        self.release.set()


class _FailedTransport:
    def __init__(self) -> None:
        self.closed: tuple[int, str] | None = None

    async def send_text(self, _payload: str) -> None:
        raise RuntimeError("transport failed")

    async def close(self, code: int, reason: str) -> None:
        self.closed = (code, reason)


@pytest.fixture(autouse=True)
def _isolated_server_state(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(server, "_ws_connections", [])
    monkeypatch.setattr(server, "_loop", None)
    monkeypatch.setattr(server, "_discover_functions", lambda: [])
    monkeypatch.setattr(server, "_get_provider_info", lambda: {})


def test_slow_client_has_one_sender_for_threadsafe_broadcasts() -> None:
    async def scenario() -> None:
        server._loop = asyncio.get_running_loop()
        ws = _SlowWebSocket()
        handler = asyncio.create_task(server._websocket_handler(ws))
        await asyncio.wait_for(ws.accepted.wait(), 30)

        # Let the two connection bootstrap frames finish, then block the
        # transport while a worker-style producer broadcasts many updates.
        while len(ws.sent) < 2:
            await asyncio.sleep(0)
        def produce() -> None:
            for revision in range(400):
                server._broadcast(json.dumps({
                    "type": "context_stats",
                    "data": {
                        "session_id": "s1",
                        "msg_id": "m1",
                        "revision": revision,
                    },
                }))

        await asyncio.to_thread(produce)
        await asyncio.wait_for(ws.blocked.wait(), 30)
        await asyncio.sleep(0)

        managed_ws = server._ws_connections[0]
        metrics = managed_ws.delivery_metrics
        assert metrics["queue_frames"] <= 256
        assert metrics["queue_bytes"] <= 4 * 1024 * 1024
        assert metrics["coalesced"] >= 398

        for _ in range(100):
            server._broadcast(json.dumps({
                "type": "chat_response",
                "data": {
                    "type": "stream_event",
                    "session_id": "s1",
                    "msg_id": "m1",
                    "event": {"type": "text", "text": "x"},
                },
            }))
        server._broadcast(json.dumps({
            "type": "chat_response",
            "data": {
                "type": "result",
                "session_id": "s1",
                "msg_id": "m1",
                "content": "done",
            },
        }))
        await asyncio.sleep(0)

        try:
            assert ws.max_inflight == 1
            ws.release.set()
            for _ in range(100):
                if any(
                    frame.get("type") == "chat_response"
                    and frame.get("data", {}).get("type") == "result"
                    for frame in ws.sent
                ):
                    break
                await asyncio.sleep(0)
            assert any(
                frame.get("type") == "chat_response"
                and frame.get("data", {}).get("type") == "result"
                for frame in ws.sent
            )
            merged_text = "".join(
                frame.get("data", {}).get("event", {}).get("text", "")
                for frame in ws.sent
                if frame.get("type") == "chat_response"
                and frame.get("data", {}).get("type") == "stream_event"
            )
            assert merged_text == "x" * 100
            terminal_index = next(
                index
                for index, frame in enumerate(ws.sent)
                if frame.get("type") == "chat_response"
                and frame.get("data", {}).get("type") == "result"
            )
            assert all(
                frame.get("type") != "context_stats"
                for frame in ws.sent[terminal_index + 1:]
            )
        finally:
            ws.disconnect.set()
            await asyncio.wait_for(handler, 30)

    asyncio.run(scenario())


def test_send_failure_closes_and_records_recovery() -> None:
    async def scenario() -> None:
        server._loop = asyncio.get_running_loop()
        ws = _FailingWebSocket()
        handler = asyncio.create_task(server._websocket_handler(ws))
        await asyncio.wait_for(ws.accepted.wait(), 30)
        while len(ws.sent) < 2:
            await asyncio.sleep(0)
        managed_ws = server._ws_connections[0]

        server._broadcast(json.dumps({
            "type": "context_stats",
            "data": {"session_id": "s1", "msg_id": "m1"},
        }))
        for _ in range(100):
            if ws.closed is not None:
                break
            await asyncio.sleep(0)

        assert ws.closed == (1011, "state_recovery_required")
        assert managed_ws.delivery_metrics["send_failures"] == 1
        assert managed_ws.delivery_metrics["recovery_mode"] == "state_recovery_required"
        await asyncio.wait_for(handler, 30)

    asyncio.run(scenario())


def test_stop_releases_inflight_send_waiter() -> None:
    async def scenario() -> None:
        raw = _BlockedTransport()
        managed = QueuedWebSocket(raw, asyncio.get_running_loop())
        managed.start()
        send = asyncio.create_task(managed.send_text(json.dumps({
            "type": "chat_ack",
            "data": {"session_id": "s1", "msg_id": "m1"},
        })))
        await asyncio.wait_for(raw.started.wait(), 30)

        await managed.stop()

        assert send.done()
        with pytest.raises(WebSocketDisconnect):
            await send

    asyncio.run(scenario())


def test_awaited_send_surfaces_transport_failure() -> None:
    async def scenario() -> None:
        raw = _FailedTransport()
        managed = QueuedWebSocket(raw, asyncio.get_running_loop())
        managed.start()

        with pytest.raises(WebSocketDisconnect) as exc_info:
            await managed.send_text(json.dumps({
                "type": "chat_ack",
                "data": {"session_id": "s1", "msg_id": "m1"},
            }))

        assert exc_info.value.code == 1011
        assert raw.closed == (1011, "state_recovery_required")
        assert managed.delivery_metrics["send_failures"] == 1
        await managed.stop()

    asyncio.run(scenario())


def test_terminal_updates_use_critical_reserve() -> None:
    async def scenario() -> None:
        raw = _GateTransport()
        managed = QueuedWebSocket(raw, asyncio.get_running_loop())
        managed.start()

        for execution_id in range(184):
            managed.enqueue_text_threadsafe(json.dumps({
                "type": "execution.updated",
                "execution": {
                    "execution_id": f"running-{execution_id}",
                    "session_id": "s1",
                    "status": "running",
                },
            }))
        await asyncio.wait_for(raw.started.wait(), 30)
        await asyncio.sleep(0)
        assert managed.delivery_metrics["queue_frames"] == 184

        managed.enqueue_text_threadsafe(json.dumps({
            "type": "execution.updated",
            "execution": {
                "execution_id": "terminal-execution",
                "session_id": "s1",
                "status": "cancelled",
            },
        }))
        managed.enqueue_text_threadsafe(json.dumps({
            "type": "chat_response",
            "data": {
                "type": "tree_update",
                "session_id": "s1",
                "msg_id": "terminal-tree",
                "tree": {"status": "completed"},
            },
        }))
        await asyncio.sleep(0)

        assert managed.delivery_metrics["queue_frames"] == 186
        assert managed.delivery_metrics["recovery_mode"] is None
        raw.release.set()
        for _ in range(300):
            if len(raw.sent) == 186:
                break
            await asyncio.sleep(0)
        assert any(
            frame.get("execution", {}).get("status") == "cancelled"
            for frame in raw.sent
        )
        assert any(
            frame.get("data", {}).get("tree", {}).get("status") == "completed"
            for frame in raw.sent
        )
        await managed.stop()

    asyncio.run(scenario())


def test_inflight_frame_counts_toward_byte_budget() -> None:
    async def scenario() -> None:
        raw = _GateTransport()
        managed = QueuedWebSocket(raw, asyncio.get_running_loop())
        managed.start()
        payload = json.dumps({
            "type": "chat_ack",
            "data": {
                "session_id": "s1",
                "msg_id": "large-1",
                "content": "x" * (3 * 1024 * 1024),
            },
        })
        first = asyncio.create_task(managed.send_text(payload))
        await asyncio.wait_for(raw.started.wait(), 30)

        assert managed.delivery_metrics["queue_frames"] == 1
        assert managed.delivery_metrics["queue_bytes"] == len(payload.encode("utf-8"))

        second = asyncio.create_task(managed.send_text(json.dumps({
            "type": "chat_ack",
            "data": {
                "session_id": "s1",
                "msg_id": "large-2",
                "content": "y" * (2 * 1024 * 1024),
            },
        })))
        for _ in range(100):
            if managed.delivery_metrics["recovery_mode"] is not None:
                break
            await asyncio.sleep(0)

        assert managed.delivery_metrics["recovery_mode"] == "state_recovery_required"
        for _ in range(100):
            if raw.closed is not None:
                break
            await asyncio.sleep(0)
        assert raw.closed == (1013, "state_recovery_required")
        with pytest.raises(WebSocketDisconnect):
            await first
        with pytest.raises(WebSocketDisconnect):
            await second
        await managed.stop()

    asyncio.run(scenario())


def test_critical_overflow_closes_with_recovery_required() -> None:
    async def scenario() -> None:
        server._loop = asyncio.get_running_loop()
        ws = _SlowWebSocket()
        handler = asyncio.create_task(server._websocket_handler(ws))
        await asyncio.wait_for(ws.accepted.wait(), 30)
        while len(ws.sent) < 2:
            await asyncio.sleep(0)

        server._broadcast(json.dumps({
            "type": "chat_ack",
            "data": {"session_id": "s1", "msg_id": "m0"},
        }))
        await asyncio.wait_for(ws.blocked.wait(), 30)
        for request in range(1, 300):
            server._broadcast(json.dumps({
                "type": "chat_ack",
                "data": {
                    "session_id": "s1",
                    "msg_id": f"m{request}",
                },
            }))
        for _ in range(100):
            if ws.closed is not None:
                break
            await asyncio.sleep(0)

        assert ws.closed == (1013, "state_recovery_required")
        await asyncio.wait_for(handler, 30)

    asyncio.run(scenario())


def test_oversized_critical_frame_closes_with_recovery_required() -> None:
    async def scenario() -> None:
        server._loop = asyncio.get_running_loop()
        ws = _SlowWebSocket()
        handler = asyncio.create_task(server._websocket_handler(ws))
        await asyncio.wait_for(ws.accepted.wait(), 30)
        while len(ws.sent) < 2:
            await asyncio.sleep(0)

        # A frame the client has not taken yet: it may not be reading.
        server._broadcast(json.dumps({"type": "chat_ack", "data": {"session_id": "s1", "msg_id": "waiting"}}))
        await asyncio.wait_for(ws.blocked.wait(), 30)
        server._broadcast(json.dumps({
            "type": "chat_ack",
            "data": {
                "session_id": "s1",
                "msg_id": "oversized",
                "content": "x" * (4 * 1024 * 1024),
            },
        }))
        for _ in range(100):
            if ws.closed is not None:
                break
            await asyncio.sleep(0)

        assert ws.closed == (1013, "state_recovery_required")
        await asyncio.wait_for(handler, 30)

    asyncio.run(scenario())


def test_web_delivery_sends_the_graph_only_to_the_open_dag_panel():
    async def scenario():
        raw=_SlowWebSocket();raw.release.set()
        ws=QueuedWebSocket(raw,asyncio.get_running_loop());ws._history_protocol=3
        ws.start()
        payload=json.dumps({'type':'branches_list','data':{'session_id':'s','graph':[{'id':'m'}]}})
        try:
            await ws.send_text(payload)
            assert 'graph' not in raw.sent[-1]['data']
            ws._history_graph_session='s'
            await ws.send_text(payload)
            assert raw.sent[-1]['data']['graph']==[{'id':'m'}]
        finally:
            await ws.stop()
    asyncio.run(scenario())


def _probe(seq: int = 17, **changes) -> dict:
    return {"type": "run_state", "data": {
        "session_id": "s", "run_active": False, "run_task": None,
        "running_branches": [], "run_seq": seq, **changes,
    }}


async def _deliver_blocked(*frames: dict, protocol: int = 3):
    """Keep a write in flight until the entire burst has entered the real queue."""
    raw = _GateTransport()
    ws = QueuedWebSocket(raw, asyncio.get_running_loop())
    ws._history_protocol = protocol
    ws.start()
    try:
        ws.enqueue_text_threadsafe('{"type":"first"}')
        await asyncio.wait_for(raw.started.wait(), 5)
        for frame in frames:
            assert ws.enqueue_text_threadsafe(json.dumps(frame))
        await asyncio.sleep(0)
        raw.release.set()
        await ws.send_text('{"type":"last"}')
        assert raw.sent[0] == {"type": "first"}
        assert raw.sent[-1] == {"type": "last"}
        return raw.sent[1:-1], ws.delivery_metrics
    finally:
        await ws.stop()


def test_slow_socket_allows_heartbeat_and_numbered_run_probe_ahead_of_progress() -> None:
    progress = [{"type": "progress", "data": {"session_id": "s", "msg_id": str(i)}} for i in range(40)]
    progress += [
        {"type": "chat_response", "data": {"session_id": "s", "type": "context_stats"}},
        {"type": "history_fragment", "data": {"id": "a", "index": 0, "text": "A", "final": False}},
    ]
    active = _probe(16, run_active=True, run_task={"execution_id": "e", "msg_id": "m", "status_version": 4})
    idle, pong = _probe(), {"type": "pong"}
    sent, metrics = asyncio.run(_deliver_blocked(*progress, active, idle, pong))
    assert sent == [pong, active, idle, *progress]
    assert metrics["priority_deliveries"] == 3
    assert metrics["max_queue_wait_s"] > 0
    assert metrics["max_send_s"] > 0
    assert metrics["queue_bytes"] == metrics["dropped"] == 0


@pytest.mark.parametrize("barrier", [
    {"type": "chat_ack", "data": {"session_id": "s", "msg_id": "m"}},
    {"type": "user_message", "data": {"session_id": "s", "msg_id": "m"}},
    {"type": "transcript_update", "data": {"session_id": "s", "changes": []}},
    {"type": "execution.updated", "execution": {"session_id": "s", "id": "e", "status": "running"}},
    {"type": "running_task", "data": {"session_id": "s", "execution_id": "e", "run_seq": 15}},
    {"type": "running_task_clear", "data": {"session_id": "s", "execution_id": "e", "run_seq": 16}},
    {"type": "chat_response", "data": {"session_id": "s", "type": "result"}},
    {"type": "context_stats", "data": {"session_id": "s", "request_id": "request"}},
])
def test_numbered_probes_never_pass_causal_notifications(barrier) -> None:
    head = {"type": "progress", "data": {"session_id": "s", "msg_id": "m"}}
    tail = {"type": "context_stats", "data": {"session_id": "s", "msg_id": "m"}}
    probe = _probe()
    sent, _metrics = asyncio.run(_deliver_blocked(head, barrier, tail, probe))
    assert sent == [head, barrier, probe, tail]


@pytest.mark.parametrize("probe", [
    _probe(0), _probe(-1), _probe(2**53), _probe(False), _probe(1.5),
    _probe(session_id=""), _probe(run_active="bad"), _probe(request_id="r"),
    _probe(run_active=True), _probe(run_task={"msg_id": "stale"}),
    _probe(run_active=True, run_task={}), _probe(run_active=True, run_task={"msg_id": ""}),
    {"type": "run_state", "data": {"session_id": "s", "run_active": False}},
])
def test_invalid_unnumbered_and_correlated_probes_stay_ordered(probe) -> None:
    progress = {"type": "progress", "data": {"session_id": "s"}}
    sent, _metrics = asyncio.run(_deliver_blocked(progress, probe))
    assert sent == [progress, probe]


def test_legacy_run_probe_does_not_move_ahead_of_user_message() -> None:
    user = {"type": "chat_response", "data": {"session_id": "s", "type": "user_message", "msg_id": "m"}}
    progress = {"type": "progress", "data": {"session_id": "s"}}
    sent, _metrics = asyncio.run(_deliver_blocked(user, progress, _probe(), protocol=2))
    assert sent == [user, progress, _probe()]


def test_execution_updates_are_not_replaced_across_a_pending_numbered_probe() -> None:
    def update(version):
        return {"type": "execution.updated", "execution": {
            "session_id": "s", "execution_id": "e", "status": "running", "status_version": version,
        }}

    probe = _probe(19, run_active=True, run_task={"execution_id": "e", "msg_id": "m"})
    sent, _metrics = asyncio.run(_deliver_blocked(update(1), update(2), probe, update(3), update(4)))
    assert sent == [update(2), probe, update(4)]


def test_real_get_run_state_handler_can_answer_between_history_fragments(monkeypatch) -> None:
    from openprogram.interfaces.server.server_runtime import run_slots
    from openprogram.interfaces.server.websocket_actions.session.run_state import handle_get_run_state

    task = {"execution_id": "e", "msg_id": "m", "status_version": 9, "op_kind": "reply"}
    monkeypatch.setattr(run_slots, "_cluster_slot_sync_enabled", lambda: False)
    monkeypatch.setattr(server, "_is_selected_run_active", lambda _sid: True)
    monkeypatch.setattr(server, "_run_identity", lambda _sid: task)
    monkeypatch.setattr(server, "_running_branches", lambda _sid: [])

    async def scenario():
        raw = _GateTransport()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop())
        ws._history_protocol = 3
        ws.start()
        payload = json.dumps({"type": "session_loaded", "data": {"id": "s", "messages": ["x" * 180000]}})
        read = asyncio.create_task(ws.send_text(payload))
        try:
            await asyncio.wait_for(raw.started.wait(), 5)
            ws.enqueue_text_threadsafe('{"type":"progress","data":{"session_id":"s"}}')
            probe = asyncio.create_task(handle_get_run_state(ws, {"action": "get_run_state", "session_id": "s"}))
            async with asyncio.timeout(5):
                while ws.delivery_metrics["queue_frames"] < 3:
                    if probe.done():
                        await probe
                        pytest.fail("probe did not queue a response")
                    await asyncio.sleep(0)
            raw.release.set()
            await asyncio.gather(read, probe)
            assert [msg["type"] for msg in raw.sent[:3]] == ["history_fragment", "run_state", "progress"]
            state = raw.sent[1]["data"]
            assert 0 < state["run_seq"] < 2**53
            assert state["run_active"] and state["run_task"] == task
            assert "".join(msg["data"]["text"] for msg in raw.sent if msg["type"] == "history_fragment") == payload
        finally:
            raw.release.set()
            await ws.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(("size", "batches"), [(500_000, 4), (6_000_000, 46)])
def test_large_reply_awaits_few_batches_with_bounded_wire_frames(size: int, batches: int, monkeypatch) -> None:
    """Count producer waits independently from the frames accepted by the transport."""
    waits = []
    sizes = []
    enqueue = QueuedWebSocket._enqueue
    original_dumps = ws_delivery._json_dumps
    original_loads = ws_delivery._json_loads
    parses = []

    def counted_enqueue(ws, frame, waiter=None, **kwargs):
        assert waiter is not None
        if asyncio.current_task() is ws._sender_task:
            assert waiter is waits[-1] and not waiter.done()
        else:
            assert not waits or waits[-1].done()
            waits.append(waiter)
        return enqueue(ws, frame, waiter, **kwargs)

    def counted_dumps(value):
        wire = original_dumps(value)
        sizes.append(len(wire.encode("utf-8")))
        return wire

    def counted_loads(value):
        parses.append(len(value))
        return original_loads(value)

    monkeypatch.setattr(QueuedWebSocket, "_enqueue", counted_enqueue)
    monkeypatch.setattr(ws_delivery, "_json_dumps", counted_dumps)
    monkeypatch.setattr(ws_delivery, "_json_loads", counted_loads)

    async def scenario() -> None:
        transport = _GateTransport()
        transport.release.set()
        ws = QueuedWebSocket(transport, asyncio.get_running_loop())
        ws._history_protocol = 3
        ws.start()
        reply = json.dumps({"type": "session_history_page", "data": {"id": "s", "text": "中x" * (size // 2)}},
                           ensure_ascii=False)
        try:
            await ws.send_text(reply)
            parts = [frame["data"] for frame in transport.sent]
            assert len(waits) == batches and all(waiter.done() for waiter in waits)
            assert parses == [len(reply)]
            assert len(sizes) == len(parts)
            assert max(sizes) <= 16 * 1024
            assert "".join(part["text"] for part in parts) == reply
            assert len({part["id"] for part in parts}) == 1
            assert [part["index"] for part in parts] == list(range(len(parts)))
            assert [part["final"] for part in parts] == [False] * (len(parts) - 1) + [True]
            assert transport.closed is None
        finally:
            await ws.stop()

    asyncio.run(scenario())


def _post_burst(ws: QueuedWebSocket, count: int, first: int = 0) -> None:
    for number in range(first, first + count):
        ws.enqueue_text_threadsafe(json.dumps({"type": "session_updated", "data": {"id": f"s{number}"}}))


def test_a_burst_queued_in_one_loop_turn_reaches_a_peer_that_reads() -> None:
    """Broadcasts made while the event loop was held are all queued before
    the sender runs; their number is not a peer that falls behind."""
    async def scenario() -> None:
        transport = _GateTransport()
        ws = QueuedWebSocket(transport, asyncio.get_running_loop())
        ws.start()
        await asyncio.sleep(0)
        _post_burst(ws, 300)
        await asyncio.wait_for(transport.started.wait(), 5)
        # While the peer takes the first of them, more broadcasts and the
        # answer to a ping are queued behind the rest.
        _post_burst(ws, 20, first=300)
        pong = asyncio.create_task(ws.send_text(json.dumps({"type": "pong"})))
        await asyncio.sleep(0.01)
        assert ws.delivery_metrics["queue_frames"] == 321
        transport.release.set()
        await asyncio.wait_for(pong, 5)
        async with asyncio.timeout(5):
            while ws.delivery_metrics["queue_frames"]:
                await asyncio.sleep(0)
        assert transport.sent[1] == {"type": "pong"}
        assert [frame["data"]["id"] for frame in transport.sent if frame["type"] != "pong"] == [
            f"s{number}" for number in range(320)
        ]
        assert ws.priority_deliveries == 1
        assert transport.closed is None and ws.disconnect_reason is None
        assert ws._burst_frames == 0
        await ws.stop()

    asyncio.run(scenario())


def test_frames_a_slow_peer_leaves_behind_a_burst_are_still_limited() -> None:
    async def scenario() -> None:
        transport = _GateTransport()
        ws = QueuedWebSocket(transport, asyncio.get_running_loop())
        ws.start()
        await asyncio.sleep(0)
        _post_burst(ws, 300)
        await asyncio.wait_for(transport.started.wait(), 5)
        _post_burst(ws, MAX_QUEUE_FRAMES + 1, first=300)
        await asyncio.wait_for(transport.release.wait(), 5)
        assert ws.disconnect_reason == "queue_overflow"
        assert transport.closed == (1013, "state_recovery_required")
        await ws.stop()

    asyncio.run(scenario())


def test_a_burst_to_a_peer_that_never_reads_ends_at_the_send_timeout() -> None:
    async def scenario() -> None:
        transport = _GateTransport()
        ws = QueuedWebSocket(transport, asyncio.get_running_loop(), send_timeout_s=0.05)
        ws.start()
        await asyncio.sleep(0)
        _post_burst(ws, 300)
        await asyncio.wait_for(transport.release.wait(), 5)
        assert transport.closed == (1011, "state_recovery_required")
        assert ws.delivery_metrics["queue_frames"] == 0
        assert ws._burst_frames == ws._waiting_frames() == ws.delivery_metrics["queue_bytes"] == 0
        await ws.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("finish", ["cancel", "stop", "timeout"])
def test_backpressured_history_keeps_one_fragment_and_stops_refilling(monkeypatch, finish) -> None:
    encoded = []
    original = ws_delivery._json_dumps

    def count(value):
        wire = original(value)
        if value["type"] == "history_fragment":
            encoded.append(len(wire.encode("utf-8")))
        return wire

    monkeypatch.setattr(ws_delivery, "_json_dumps", count)

    async def scenario():
        raw = _GateTransport()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop(), send_timeout_s=0.05 if finish == "timeout" else 5)
        ws._history_protocol = 3
        ws.start()
        payload = json.dumps({"type": "full_tool_output", "data": {"text": "中🙂" * 250_000}}, ensure_ascii=False)
        read = asyncio.create_task(ws.send_text(payload))
        try:
            await asyncio.wait_for(raw.started.wait(), 5)
            assert len(encoded) == 1
            assert ws.delivery_metrics["queue_frames"] == 1
            assert ws.delivery_metrics["queue_bytes"] == encoded[0] <= 16 * 1024
            if finish == "cancel":
                read.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await read
                raw.release.set()
                await ws.send_text('{"type":"end"}')
                assert [frame["type"] for frame in raw.sent] == ["history_fragment", "end"]
                assert raw.closed is None
            else:
                if finish == "stop":
                    await ws.stop()
                with pytest.raises(WebSocketDisconnect) as exc:
                    await asyncio.wait_for(read, 5)
                assert exc.value.code == (1001 if finish == "stop" else 1011)
                if finish == "timeout":
                    assert raw.closed == (1011, "state_recovery_required")
            assert len(encoded) == 1
            assert ws._burst_frames == ws._waiting_frames() == ws.delivery_metrics["queue_bytes"] == 0
        finally:
            raw.release.set()
            await ws.stop()
            await asyncio.gather(read, return_exceptions=True)

    asyncio.run(scenario())


def test_stopped_burst_clears_parked_rows_gaps_and_control_replacements() -> None:
    async def scenario():
        raw = _GateTransport()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop())
        ws._history_protocol = 3
        ws.start()
        _post_burst(ws, 300)
        await asyncio.wait_for(raw.started.wait(), 5)
        end = ws.park_read("s")
        assert ws._enqueue('{"type":"transcript_update","data":{"session_id":"s"}}')
        assert ws._enqueue('{"type":"transcript_gap","data":{"session_id":"s"}}')
        end()
        assert ws._enqueue('{"type":"transcript_gap","data":{"session_id":"s"}}')
        for number in range(3):
            assert ws._enqueue(json.dumps({"type": "pong", "data": {"id": number}}))
        assert ws._burst_frames == 299
        assert ws._waiting_frames() == 3  # in-flight frame, one gap, one pong
        assert ws.delivery_metrics["queue_frames"] == 302
        assert ws._queue_bytes == sum(frame.size for frame in ws._queue)
        await ws.stop()
        assert not ws._transcript_gaps
        assert ws._burst_frames == ws._waiting_frames() == ws.delivery_metrics["queue_bytes"] == 0

    asyncio.run(scenario())


def test_tiny_critical_burst_cannot_bypass_all_limits() -> None:
    async def scenario():
        raw = _GateTransport()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop())
        tiny = ws_delivery.prepare_frame("")
        for _ in range(ws_delivery.MAX_BURST_FRAMES + MAX_QUEUE_FRAMES):
            assert ws._enqueue(tiny)
        assert ws._burst_frames == ws_delivery.MAX_BURST_FRAMES
        assert ws._waiting_frames() == MAX_QUEUE_FRAMES
        assert not ws._enqueue(tiny)
        await ws.stop()
        assert raw.closed == (1013, "state_recovery_required")
        assert ws._burst_frames == ws._waiting_frames() == ws.delivery_metrics["queue_bytes"] == 0

    asyncio.run(scenario())


def test_overflow_while_replacing_transcript_with_gap_does_not_refill_closed_queue() -> None:
    async def scenario():
        raw = _GateTransport()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop())
        row = '{"type":"transcript_update","session_id":"s"}'
        assert ws._enqueue(row)
        assert ws._enqueue('{"type":"chat_ack"}'.ljust(ws_delivery.MAX_QUEUE_BYTES - len(row)))
        assert not ws._enqueue('{"type":"chat_ack"}')
        await ws.stop()
        assert raw.closed == (1013, "state_recovery_required")
        assert not ws._transcript_gaps
        assert ws._burst_frames == ws._waiting_frames() == ws.delivery_metrics["queue_bytes"] == 0

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [True, False])
def test_history_refill_behind_an_ack_allows_priority_without_reordering_acks(cancel) -> None:
    class AckGate(_GateTransport):
        def __init__(self):
            super().__init__()
            self.ack_started = asyncio.Event()
            self.allow_ack = asyncio.Event()

        async def send_text(self, wire):
            if json.loads(wire)["type"] == "chat_ack":
                self.ack_started.set()
                await self.allow_ack.wait()
            await super().send_text(wire)

    async def scenario():
        raw = AckGate()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop())
        ws._history_protocol = 3
        ws.start()
        payload = json.dumps({"type": "session_loaded", "data": {"text": "中" * 150_000}}, ensure_ascii=False)
        read = asyncio.create_task(ws.send_text(payload))
        first, second = [{"type": "chat_ack", "data": {"msg_id": str(i)}} for i in range(2)]
        progress, probe, pong = {"type": "progress"}, _probe(), {"type": "pong"}
        try:
            await asyncio.wait_for(raw.started.wait(), 5)
            for message in (first, second, progress):
                assert ws._enqueue(json.dumps(message))
            raw.release.set()
            await asyncio.wait_for(raw.ack_started.wait(), 5)
            assert [frame.key[0] for frame in ws._queue] == ["chat_ack", "progress", "history_fragment"]
            assert ws._burst_frames == 0  # the sender refilled a batch, no new producer burst
            assert ws._enqueue(json.dumps(probe))
            assert ws._enqueue(json.dumps(pong))
            if cancel:
                read.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await read
                assert all(frame.key[0] != "history_fragment" for frame in ws._queue)
                assert ws._waiting_frames() == 5
                assert ws._queue_bytes == sum(frame.size for frame in ws._queue)
            raw.allow_ack.set()
            if not cancel:
                await asyncio.wait_for(read, 5)
            await ws.send_text('{"type":"end"}')
            assert raw.sent[1:6] == [first, pong, second, probe, progress]
            assert raw.sent[-1] == {"type": "end"}
            fragments = [frame["data"]["text"] for frame in raw.sent if frame["type"] == "history_fragment"]
            if cancel:
                assert len(fragments) == 1
            else:
                assert "".join(fragments) == payload
            assert ws._burst_frames == ws._waiting_frames() == ws.delivery_metrics["queue_bytes"] == 0
        finally:
            raw.release.set()
            raw.allow_ack.set()
            await ws.stop()
            await asyncio.gather(read, return_exceptions=True)

    asyncio.run(scenario())


_LARGE = json.dumps({"type": "session_loaded", "data": {"session_id": "s1", "text": "x" * 4_500_000}})


@pytest.mark.parametrize("kind", ["session_loaded", "sessions_list"])
def test_a_reply_over_the_limit_reaches_a_client_that_reads(kind) -> None:
    """Closed at once before, so a long conversation in the terminal was loaded again and again."""
    async def scenario() -> None:
        raw = _GateTransport()
        raw.release.set()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop())
        ws.start()
        # Smaller frames queued before it are sent first, then it goes.
        for number in range(3):
            assert ws._enqueue(json.dumps({"type": "chat_ack", "data": {"id": str(number)}}))
        await asyncio.wait_for(ws.send_text(_LARGE.replace("session_loaded", kind)), 10)
        await asyncio.wait_for(ws.send_text(_LARGE.replace("session_loaded", kind)), 10)
        assert [frame["type"] for frame in raw.sent] == ["chat_ack"] * 3 + [kind] * 2
        assert raw.closed is None and ws._lone is None
        assert ws.delivery_metrics["queue_bytes"] == ws._counted_bytes() == 0
        await ws.stop()

    asyncio.run(scenario())


def test_large_replies_asked_for_at_once_go_one_after_another() -> None:
    """Commands of one connection are answered side by side; the second reply closed the connection."""
    async def scenario() -> None:
        raw = _GateTransport()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop())
        ws.start()
        assert ws._enqueue(json.dumps({"type": "chat_ack", "data": {"id": "first"}}))
        replies = [asyncio.create_task(ws.send_text(_LARGE)) for _ in range(3)]
        await asyncio.wait_for(raw.started.wait(), 5)
        await asyncio.sleep(0.02)
        raw.release.set()
        await asyncio.wait_for(asyncio.gather(*replies), 30)
        assert [frame["type"] for frame in raw.sent] == ["chat_ack"] + ["session_loaded"] * 3
        assert raw.closed is None and ws._lone is None
        await ws.stop()

    asyncio.run(scenario())


def test_frames_behind_a_reply_over_the_limit_are_not_refused_for_it() -> None:
    async def scenario() -> None:
        raw = _GateTransport()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop())
        ws.start()
        assert ws._enqueue(_LARGE)
        assert not ws._enqueue(_LARGE.replace("session_loaded", "sessions_list")), "one at a time"
        await asyncio.wait_for(raw.started.wait(), 5)
        assert ws._enqueue(json.dumps({"type": "chat_ack", "data": {"id": "after"}}))
        assert ws.delivery_metrics["queue_bytes"] > ws_delivery.MAX_QUEUE_BYTES
        assert ws._counted_bytes() < 100
        raw.release.set()
        async with asyncio.timeout(5):
            while len(raw.sent) < 2:
                await asyncio.sleep(0)
        assert [frame["type"] for frame in raw.sent] == ["session_loaded", "chat_ack"]
        assert raw.closed is None
        await ws.stop()

    asyncio.run(scenario())


def test_a_client_that_does_not_read_a_large_reply_is_closed_at_the_send_timeout() -> None:
    async def scenario() -> None:
        raw = _GateTransport()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop(), send_timeout_s=0.05)
        ws.start()
        first = asyncio.create_task(ws.send_text(_LARGE))
        await asyncio.wait_for(raw.started.wait(), 5)
        second = asyncio.create_task(ws.send_text(_LARGE))
        for reply in (first, second):
            with pytest.raises(WebSocketDisconnect):
                await asyncio.wait_for(reply, 5)
        assert raw.closed == (1011, "state_recovery_required")
        assert ws._lone is None and ws.delivery_metrics["queue_bytes"] == 0
        await ws.stop()

    asyncio.run(scenario())


def test_a_refused_frame_is_named_in_the_log_without_its_content(caplog) -> None:
    async def scenario() -> None:
        raw = _GateTransport()
        ws = QueuedWebSocket(raw, asyncio.get_running_loop())
        too_large = _LARGE.replace("x" * 4_500_000, "private" * (ws_delivery.MAX_LONE_FRAME_BYTES // 7 + 1))
        assert not ws._enqueue(too_large)
        await ws.stop()
        assert raw.closed == (1013, "state_recovery_required")

    with caplog.at_level("WARNING", logger=ws_delivery.__name__):
        asyncio.run(scenario())
    [line] = [record.getMessage() for record in caplog.records if record.name == ws_delivery.__name__]
    assert "session_loaded" in line and "private" not in line


def test_a_slow_socket_gets_the_latest_progress_of_each_call() -> None:
    async def scenario() -> list[dict]:
        transport = _GateTransport()
        socket = QueuedWebSocket(transport, asyncio.get_running_loop())
        socket.start()
        socket.enqueue_text_threadsafe(json.dumps({"type": "first"}))
        await asyncio.wait_for(transport.started.wait(), 30)
        for step in range(1000):
            for call in ("a", "b"):
                socket.enqueue_text_threadsafe(json.dumps({"type": "chat_response", "data": {
                    "type": "stream_event", "session_id": "s1", "msg_id": "m1",
                    "event": {"type": "tool_progress", "tool_call_id": call, "text": f"{step}/1000"}}}))
        await asyncio.sleep(0)
        assert socket.delivery_metrics["queue_frames"] <= 3
        transport.release.set()
        while len(transport.sent) < 3:
            await asyncio.sleep(0)
        await socket.stop()
        return transport.sent[1:]

    told = [frame["data"]["event"] for frame in asyncio.run(scenario())]
    assert [(event["tool_call_id"], event["text"]) for event in told] == [("a", "999/1000"), ("b", "999/1000")]
