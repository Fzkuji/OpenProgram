"""Feishu / Lark and DingTalk against a local platform: the connection each opens,
the message that arrives on it, the answer it gets, and the next connection.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import queue
import threading
import time
from typing import Any

import pytest
from websockets.sync.server import serve

from openprogram.interfaces.channels import _heartbeats, accounts, build_channel
from openprogram.interfaces.channels.implementations import dingtalk, feishu
from openprogram.interfaces.channels.implementations._feishu_frames import DATA, Frame
from openprogram.interfaces.channels.inbound import _journal, _room


class _FakeResponse:
    def __init__(self, status: int = 200, payload: Any = None) -> None:
        self.status_code = status
        self.is_success = 200 <= status < 300
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ""
        self.headers: dict[str, str] = {}

    def json(self) -> Any:
        return self._payload


@pytest.fixture(autouse=True)
def _tmp_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    feishu.clear_token_cache()
    dingtalk.clear_state()
    _room.reset_state()
    _journal.reset_state()
    yield state
    feishu.clear_token_cache()
    dingtalk.clear_state()
    _room.reset_state()
    _journal.reset_state()


def test_token_managers_coalesce_concurrent_fetches(monkeypatch: pytest.MonkeyPatch) -> None:
    feishu_fetches = 0
    dingtalk_fetches = 0
    fetch_lock = threading.Lock()
    barrier = threading.Barrier(6)

    class _CoalesceClient:
        def __init__(self, consumer: str) -> None:
            self.consumer = consumer

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> bool:
            return False

        def post(self, url: str, **kwargs: Any):
            nonlocal feishu_fetches, dingtalk_fetches
            time.sleep(0.02)
            with fetch_lock:
                if self.consumer == "channel.feishu.api":
                    feishu_fetches += 1
                    return _FakeResponse(200, {"code": 0, "tenant_access_token": f"fs-{feishu_fetches}", "expire": 7200})
                dingtalk_fetches += 1
                return _FakeResponse(200, {"accessToken": f"dt-{dingtalk_fetches}", "expireIn": 7200})

    monkeypatch.setattr("openprogram.host.security.safe_http.safe_client", _CoalesceClient)

    fs_mgr = feishu.FeishuTokenManager("cli_c", "sec_c")
    dt_mgr = dingtalk.DingTalkTokenManager("ak_c", "as_c")

    def _call_fs(_: int) -> str:
        barrier.wait()
        return fs_mgr.get_token()

    def _call_dt(_: int) -> str:
        barrier.wait()
        return dt_mgr.get_token()

    with ThreadPoolExecutor(max_workers=6) as pool:
        fs_results = list(pool.map(_call_fs, range(6)))
        dt_results = list(pool.map(_call_dt, range(6)))

    assert fs_results == ["fs-1"] * 6
    assert dt_results == ["dt-1"] * 6
    assert feishu_fetches == 1
    assert dingtalk_fetches == 1


def _feishu_messages() -> tuple[bytes, bytes]:
    def frame(event_id: str, text: str) -> bytes:
        event = {
            "header": {"event_id": event_id, "event_type": "im.message.receive_v1"},
            "event": {"sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
                      "message": {"message_id": f"om_{event_id}", "chat_id": "oc_dm", "chat_type": "p2p",
                                  "message_type": "text", "content": json.dumps({"text": text})}},
        }
        return Frame(service=5, method=DATA, headers=(("type", "event"), ("message_id", event_id), ("sum", "1")),
                     payload=json.dumps(event).encode()).encode()
    return frame("e1", "one"), frame("e2", "two")


def _dingtalk_messages() -> tuple[str, str]:
    def frame(message_id: str, text: str) -> str:
        return json.dumps({
            "type": "CALLBACK", "headers": {"topic": dingtalk.MESSAGES_TOPIC, "messageId": message_id},
            "data": json.dumps({"msgId": message_id, "conversationId": "cid", "conversationType": "1",
                                "senderStaffId": "staff_owner", "msgtype": "text", "text": {"content": text}}),
        })
    return frame("e1", "one"), frame("e2", "two")


@pytest.mark.parametrize("platform", ["feishu", "dingtalk"])
def test_messages_arrive_on_a_connection_opened_from_here(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    """Two fields are enough: no public address, no port, no verification key.
    A platform that ends the connection is dialed again at once."""
    accounts.create(platform, "svc")
    accounts.save_credentials(platform, "svc", {"app_id": "id", "app_key": "id", "app_secret": "secret"})
    first, second = _feishu_messages() if platform == "feishu" else _dingtalk_messages()
    asked: list[tuple[str, Any]] = []
    answers: queue.Queue = queue.Queue()
    paths: list[str] = []

    def platform_side(socket) -> None:
        paths.append(socket.request.path)
        if len(paths) == 1:
            socket.send(first)
            answers.put(next(raw for raw in socket if platform == "dingtalk" or Frame.decode(raw).method == DATA))
            if platform == "dingtalk":
                socket.send(json.dumps({"type": "SYSTEM", "headers": {"topic": "ping", "messageId": "p"},
                                        "data": '{"opaque": "x"}'}))
                assert json.loads(socket.recv())["data"] == '{"opaque": "x"}'
                socket.send(json.dumps({"type": "SYSTEM", "headers": {"topic": "disconnect"}, "data": "{}"}))
            for _raw in socket:
                pass
            return
        socket.send(second)
        for raw in socket:
            answers.put(raw)

    with serve(platform_side, "127.0.0.1", 0) as server:
        address = f"ws://127.0.0.1:{server.socket.getsockname()[1]}/stream"
        threading.Thread(target=server.serve_forever, daemon=True).start()

        class _Client:
            def __init__(self, consumer: str) -> None:
                assert consumer == f"channel.{platform}.api"

            def __enter__(self):
                return self

            def __exit__(self, *exc) -> bool:
                return False

            def post(self, url: str, **kwargs: Any):
                asked.append((url, kwargs.get("json")))
                if url.endswith("/callback/ws/endpoint"):
                    return _FakeResponse(200, {"code": 0, "data": {
                        "URL": f"{address}?device_id=d&service_id=5", "ClientConfig": {"PingInterval": 120}}})
                if url.endswith("/connections/open"):
                    return _FakeResponse(200, {"endpoint": address, "ticket": "t/1+"})
                return _FakeResponse(200, {"code": 0, "tenant_access_token": "t", "expire": 7200,
                                           "accessToken": "d", "expireIn": 7200})

            def get(self, url: str, **kwargs: Any):
                return _FakeResponse(200, {"code": 0, "bot": {"open_id": "ou_bot", "app_name": "Bot"}})

        monkeypatch.setattr("openprogram.host.security.safe_http.safe_client", _Client)
        channel = build_channel(platform, "svc")
        texts: queue.Queue = queue.Queue()
        monkeypatch.setattr(channel, "_submit", lambda message, entry: texts.put((message.text, entry.path.is_file())))
        _heartbeats.record_retry(platform, "svc")
        stop = threading.Event()
        running = threading.Thread(target=channel.run, args=(stop,), daemon=True)
        running.start()
        try:
            assert texts.get(timeout=20) == ("one", True)
            assert not _heartbeats.is_retrying(platform, "svc")
            answer = answers.get(timeout=20)
            payload = json.loads(Frame.decode(answer).payload if platform == "feishu" else answer)
            assert payload["code"] == 200
            if platform == "dingtalk":
                assert texts.get(timeout=20) == ("two", True)
                assert len(paths) == 2 and paths[0] == "/stream?ticket=t%2F1%2B"
            else:
                assert "service_id=5" in paths[0]
        finally:
            stop.set()
            running.join(timeout=20)
            server.shutdown()
    assert not running.is_alive()


def test_a_connection_that_ends_at_once_is_not_dialed_in_a_tight_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts.create("dingtalk", "svc")
    accounts.save_credentials("dingtalk", "svc", {"app_key": "id", "app_secret": "secret"})
    channel = build_channel("dingtalk", "svc")
    monkeypatch.setattr(channel, "get_access_token", lambda: "d")
    with serve(lambda socket: None, "127.0.0.1", 0) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setattr(channel, "_address", lambda: f"ws://127.0.0.1:{server.socket.getsockname()[1]}")
        try:
            # run_forever waits and marks the account reconnecting.
            with pytest.raises(ConnectionError):
                channel.run(threading.Event())
        finally:
            server.shutdown()
