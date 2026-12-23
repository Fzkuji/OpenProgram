"""Unit tests for Wave 7B: SSE /api/events/stream, WS cursor replay/filter, and SDK reconnect cursor."""
from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
import pytest

from openprogram.interfaces.sdk.connection import Connection, Endpoint
from openprogram.interfaces.server.replay_buffer import get_replay_buffer, reset_replay_buffer
from openprogram.interfaces.server.routes.execution import events_stream
from openprogram.interfaces.server.websocket_actions.runtime import (
    ACTIONS,
    handle_replay_frames,
    handle_subscribe_sessions,
)
from openprogram.interfaces.server.ws_errors import OperationError


async def _run_asgi_get(
    app: FastAPI,
    path: str,
    *,
    query: str = "",
    headers: list[tuple[bytes, bytes]] = (),
    authority: dict | None = None,
    bound_session: str | None = None,
    device_id: str | None = None,
) -> tuple[int, dict[bytes, bytes], str]:
    sent: list[dict] = []
    state: dict = {}
    if authority is not None:
        state["authority"] = authority
    if bound_session is not None:
        state["session_id"] = bound_session
    if device_id is not None:
        state["device_id"] = device_id
    recv_calls = 0

    async def _recv():
        nonlocal recv_calls
        recv_calls += 1
        if recv_calls == 1:
            return {"type": "http.request", "body": b"", "more_body": False}
        await asyncio.get_running_loop().create_future()
        return {"type": "http.disconnect"}

    async def _send(msg: dict) -> None:
        sent.append(msg)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": query.encode("ascii"),
            "headers": list(headers),
            "state": state,
            "client": ("127.0.0.1", 18100),
            "server": ("127.0.0.1", 18100),
        },
        _recv,
        _send,
    )
    status = sent[0]["status"]
    resp_hdrs = {k.lower(): v for k, v in sent[0].get("headers", [])}
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    return status, resp_hdrs, body


def test_sse_events_stream_catchup_truncation_and_live_subscribe():
    from types import SimpleNamespace
    from openprogram.runtime.permissions.authority import owner_authority

    reset_replay_buffer()
    app = FastAPI()
    events_stream.register(app)
    buf = get_replay_buffer()
    owner1 = "owner/install/0123456789abcdef"
    owner1_auth = owner_authority(owner1)

    async def _scenario():
        # Unauthenticated & incomplete/forged authority rejected cleanly.
        st_unauth, _, _ = await _run_asgi_get(app, "/api/events/stream", query="once=true")
        assert st_unauth == 401
        st_forged, _, _ = await _run_asgi_get(
            app, "/api/events/stream", query="once=true", authority={"principal_id": owner1},
        )
        assert st_forged == 401

        s1 = buf.record(json.dumps({"type": "turn_delta", "session_id": "s1", "n": 1}), principal_id=owner1)
        buf.record(json.dumps({"type": "turn_delta", "session_id": "s2", "n": 2}), principal_id=owner1)
        buf.record(json.dumps({"type": "turn_delta", "session_id": "s1", "n": 3}), principal_id="owner/install/fedcba9876543210")

        st, hdrs, body = await _run_asgi_get(
            app,
            "/api/events/stream",
            query="session_id=s1&once=true",
            headers=[(b"last-event-id", str(s1).encode("ascii"))],
            authority=owner1_auth,
        )
        assert st == 200
        assert b"text/event-stream" in hdrs[b"content-type"]
        assert "turn_delta" not in body  # s1 was <= cursor, s2 filtered by session, s3 filtered by owner!

        # Without cursor and filtering s1, receives s1 only.
        st2, _, body2 = await _run_asgi_get(
            app,
            "/api/events/stream",
            query="session_id=s1&once=true",
            authority=owner1_auth,
        )
        assert st2 == 200
        assert f"id: {s1}\n" in body2
        assert '"n": 2' not in body2
        assert '"n": 3' not in body2

        # Bound-session restriction blocks cross-session query & narrows wildcard.
        st_403, _, _ = await _run_asgi_get(
            app, "/api/events/stream", query="session_id=s2&once=true",
            authority=owner1_auth, bound_session="s1",
        )
        assert st_403 == 403
        st_scoped, _, body_scoped = await _run_asgi_get(
            app, "/api/events/stream", query="once=true",
            authority=owner1_auth, bound_session="s1",
        )
        assert st_scoped == 200 and '"n": 1' in body_scoped and '"n": 2' not in body_scoped

        # Epoch-reset (after_seq > latest_seq) emits sync_required and resets cursor on live tail.
        class _RevokeWatchers:
            def __init__(self):
                self._cb = None

            def watch(self, device_id: str, notify):
                self._cb = notify
                return lambda: None

            def trigger(self):
                if self._cb:
                    self._cb()

        watchers = _RevokeWatchers()
        app.state.owner_auth = SimpleNamespace(devices=watchers)
        sent_live: list[bytes] = []

        recv_live_calls = 0

        async def _recv_live():
            nonlocal recv_live_calls
            recv_live_calls += 1
            if recv_live_calls == 1:
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.get_running_loop().create_future()
            return {"type": "http.disconnect"}

        async def _send_live(msg):
            if msg["type"] == "http.response.body":
                chunk = msg.get("body", b"")
                sent_live.append(chunk)
                if b"sync_required" in chunk:
                    seq_after_reset = buf.record(
                        json.dumps({"type": "after_reset", "session_id": "s1"}),
                        principal_id=owner1,
                    )
                    assert seq_after_reset > s1
                elif b"after_reset" in chunk:
                    watchers.trigger()

        await app(
            {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/api/events/stream",
                "raw_path": b"/api/events/stream",
                "query_string": b"session_id=s1&after_seq=999999",
                "headers": [],
                "state": {"authority": owner1_auth, "device_id": "dev-1"},
                "client": ("127.0.0.1", 18100),
                "server": ("127.0.0.1", 18100),
            },
            _recv_live,
            _send_live,
        )
        streamed_text = b"".join(sent_live).decode("utf-8")
        assert "event: sync_required" in streamed_text
        assert "after_reset" in streamed_text

        # Live subscription fan-out + oversized frame live notification + limit truncation.
        q, unsub = buf.subscribe(session_ids="s1", principal_id=owner1)
        try:
            seq_live = buf.record(json.dumps({"type": "done", "session_id": "s1"}), principal_id=owner1)
            item = await asyncio.wait_for(q.get(), timeout=1.0)
            assert item.seq == seq_live
        finally:
            unsub()

        from openprogram.interfaces.server.replay_buffer import FrameReplayBuffer

        small_buf = FrameReplayBuffer(max_frames=10, max_bytes=40)
        sq, sunsub = small_buf.subscribe(include_all_principals=True)
        try:
            big_seq = small_buf.record(json.dumps({"type": "big", "session_id": "s1", "pad": "x" * 80}))
            big_item = await asyncio.wait_for(sq.get(), timeout=1.0)
            assert big_item.seq == big_seq
        finally:
            sunsub()
        small_buf.record(json.dumps({"type": "a", "session_id": "s1"}))
        small_buf.record(json.dumps({"type": "b", "session_id": "s1"}))
        sliced = small_buf.replay_since(0, limit=1, include_all_principals=True)
        assert sliced.truncated is True and len(sliced.entries) == 1

    asyncio.run(_scenario())
    reset_replay_buffer()


def test_ws_subscribe_sessions_and_replay_frames_actions_and_broadcast_seq():
    import openprogram.interfaces.server.server  # noqa: F401 — break circular import before server_runtime
    from openprogram.interfaces.server.ws_delivery import QueuedWebSocket
    from openprogram.interfaces.server.server_runtime.broadcasts import _prepare_and_record

    reset_replay_buffer()
    assert "subscribe_sessions" in ACTIONS
    assert "replay_frames" in ACTIONS
    owner_pid = "owner/install/0123456789abcdef"
    buf = get_replay_buffer()
    buf.record(json.dumps({"type": "ev", "session_id": "sa", "v": 1}), principal_id=owner_pid)
    buf.record(json.dumps({"type": "ev", "session_id": "sb", "v": 2}), principal_id=owner_pid)
    buf.record(json.dumps({"type": "ev", "session_id": "sa", "v": 3}), principal_id="owner/install/fedcba9876543210")

    class _RawWS:
        def __init__(self, principal_id: str | None, *, bound_session: str | None = None) -> None:
            from openprogram.runtime.permissions.authority import owner_authority

            state = {"authority": owner_authority(principal_id)} if principal_id else {}
            if bound_session:
                state["session_id"] = bound_session
            self.scope = {"state": state}
            self.sent: list[dict] = []

        async def send_text(self, text: str) -> None:
            self.sent.append(json.loads(text))

        async def close(self, code: int = 1000, reason: str = "") -> None:
            pass

    async def _run():
        qws = QueuedWebSocket(_RawWS(owner_pid), asyncio.get_running_loop())
        qws.start()
        try:
            # Invalid bare string session_ids rejected gracefully.
            await handle_subscribe_sessions(qws, {"action": "subscribe_sessions", "session_ids": "sa"})
            assert qws._raw_websocket.sent[-1]["type"] == "error"

            await handle_subscribe_sessions(qws, {"action": "subscribe_sessions", "session_ids": ["sa"]})
            assert qws.text_sessions == frozenset({"sa"})
            assert qws._raw_websocket.sent[-1] == {"type": "sessions_subscribed", "data": {"session_ids": ["sa"]}}

            await handle_replay_frames(qws, {"action": "replay_frames", "after_seq": 0, "session_ids": ["sa"]})
            replayed = qws._raw_websocket.sent[-1]
            assert replayed["type"] == "frames_replayed"
            payloads = [json.loads(f["payload"]) for f in replayed["data"]["frames"]]
            assert [p["v"] for p in payloads] == [1]

            bad_ws = _RawWS(None)
            with pytest.raises(OperationError) as exc_info:
                await handle_replay_frames(bad_ws, {"action": "replay_frames", "after_seq": 0})
            assert exc_info.value.scope == "transport"

            with pytest.raises(OperationError) as bad_req:
                await handle_replay_frames(_RawWS(owner_pid), {"action": "replay_frames", "session_ids": "sa"})
            assert bad_req.value.code == "invalid_request"

            scoped_ws = _RawWS(owner_pid, bound_session="sa")
            with pytest.raises(OperationError) as scope_err:
                await handle_subscribe_sessions(scoped_ws, {"action": "subscribe_sessions", "session_ids": ["sb"]})
            assert scope_err.value.code == "unauthorized"
        finally:
            await qws.close()

    asyncio.run(_run())

    prepared, sid, _ws_id = _prepare_and_record(json.dumps({"type": "hello", "session_id": "sa"}))
    assert sid == "sa"
    assert isinstance(json.loads(prepared.payload)["seq"], int)
    reset_replay_buffer()


def test_sdk_connection_tracks_seq_and_requests_replay_on_reconnect():
    ep = Endpoint(origin="http://127.0.0.1:18100", token="tok")
    conn = Connection(ep, auto_reconnect=True, max_reconnect_attempts=1, reconnect_base_delay_s=0.0)
    conn._track_seq({"type": "ev", "seq": 17})
    assert conn.last_seq == 17
    conn._track_seq({"type": "frames_replayed", "data": {"latest_seq": 4, "truncated": True}})
    assert conn.last_seq == 4
    conn._track_seq({"type": "ev", "seq": 17})
    assert conn.last_seq == 17

    sent_frames: list[dict] = []

    class _FakeWebSocket:
        def __init__(self) -> None:
            self._msgs = iter([json.dumps({"type": "worker_capabilities", "data": {}, "server": {"capabilities": []}})])

        def __aiter__(self):
            return self

        async def __anext__(self):
            try:
                return next(self._msgs)
            except StopIteration as exc:
                raise StopAsyncIteration from exc

        async def send(self, text: str) -> None:
            sent_frames.append(json.loads(text))

        async def close(self) -> None:
            pass

    async def _open():
        return _FakeWebSocket()

    conn._open_ws = _open  # type: ignore[method-assign]
    assert asyncio.run(conn._reconnect()) is True
    assert sent_frames == [{"action": "replay_frames", "after_seq": 17}]
