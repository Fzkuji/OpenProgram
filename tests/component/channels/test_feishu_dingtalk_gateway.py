"""Component tests for Feishu / Lark & DingTalk gateways: FastAPI webhook ingress,
owner_auth exemption + fail-closed signature verification, concurrent token coalescing,
durable _journal recording, and adapter lifecycle.
"""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import socket
import threading
import time
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.interfaces.channels import accounts
from openprogram.interfaces.channels.implementations import dingtalk, feishu
from openprogram.interfaces.channels.inbound import _access, _journal, _room
from openprogram.interfaces.server.routes.settings import channels as channels_routes


def _encrypt_feishu(payload: dict[str, Any], encrypt_key: str) -> str:
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    iv = b"fedcba9876543210"
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    padder = padding.PKCS7(128).padder()
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    padded = padder.update(raw) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = enc.update(padded) + enc.finalize()
    return base64.b64encode(iv + ct).decode("ascii")


def _feishu_headers(raw_body: bytes, encrypt_key: str, *, ts: int | None = None, nonce: str = "n1") -> dict[str, str]:
    timestamp = str(int(time.time()) if ts is None else ts)
    sig = hashlib.sha256(f"{timestamp}{nonce}{encrypt_key}".encode("utf-8") + raw_body).hexdigest()
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": sig,
        "Content-Type": "application/json",
    }


def _dingtalk_headers(app_secret: str, *, ts_ms: int | None = None) -> dict[str, str]:
    timestamp = str(int(time.time() * 1000) if ts_ms is None else ts_ms)
    return {
        "timestamp": timestamp,
        "sign": dingtalk.compute_dingtalk_signature(timestamp, app_secret),
        "Content-Type": "application/json",
    }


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


def test_server_webhook_routes_feishu_and_dingtalk_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accounts.create("feishu", "default")
    accounts.save_credentials("feishu", "default", {
        "app_id": "cli_fs",
        "app_secret": "sec_fs",
        "verification_token": "vt_fs",
        "encrypt_key": "enc_fs",
        "bot_open_id": "ou_bot",
    })
    accounts.create("dingtalk", "default")
    accounts.save_credentials("dingtalk", "default", {
        "app_key": "ak_dt",
        "app_secret": "as_dt",
    })

    dispatched: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "openprogram.interfaces.channels.inbound._conversation.dispatch_inbound",
        lambda **kw: dispatched.append((kw["channel"], kw["peer_id"], kw["user_text"])) or None,
    )
    _access.approve_user("feishu", "default", "ou_owner")
    _access.approve_user("dingtalk", "default", "staff_owner")

    app = FastAPI()
    channels_routes.register(app)
    client = TestClient(app)

    # Unknown platform or unconfigured account returns 404.
    assert client.post("/hooks/channels/telegram/default", json={}).status_code == 404
    assert client.post("/hooks/channels/feishu/missing", json={}).status_code == 404

    # Feishu url_verification through FastAPI route.
    challenge_body = json.dumps({
        "encrypt": _encrypt_feishu({"type": "url_verification", "challenge": "ok-ch", "token": "vt_fs"}, "enc_fs"),
    }).encode("utf-8")
    r_ch = client.post(
        "/hooks/channels/feishu/default",
        content=challenge_body,
        headers=_feishu_headers(challenge_body, "enc_fs"),
    )
    assert r_ch.status_code == 200
    assert r_ch.json() == {"challenge": "ok-ch"}

    # Feishu invalid signature rejected with 401.
    bad_hdrs = _feishu_headers(challenge_body, "wrong_key")
    assert client.post("/hooks/channels/feishu/default", content=challenge_body, headers=bad_hdrs).status_code == 401

    # Feishu DM event dispatched through live active adapter -> _journal -> dispatch_inbound.
    fs_adapter = feishu.FeishuChannel("default")
    with feishu._ACTIVE_LOCK:
        feishu._ACTIVE_ADAPTERS["default"] = fs_adapter
    try:
        msg_body = json.dumps({
            "encrypt": _encrypt_feishu({
                "schema": "2.0",
                "header": {"event_id": "evt_comp_1", "event_type": "im.message.receive_v1", "token": "vt_fs"},
                "event": {
                    "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_owner"}},
                    "message": {
                        "message_id": "om_comp_1",
                        "chat_id": "oc_dm_owner",
                        "chat_type": "p2p",
                        "message_type": "text",
                        "content": json.dumps({"text": "ping from feishu"}),
                    },
                },
            }, "enc_fs"),
        }).encode("utf-8")
        r_fs = client.post(
            "/hooks/channels/feishu/default",
            content=msg_body,
            headers=_feishu_headers(msg_body, "enc_fs"),
        )
        assert r_fs.status_code == 200 and r_fs.json()["ok"] is True
        fs_adapter.shutdown_executor(wait=True)
    finally:
        with feishu._ACTIVE_LOCK:
            feishu._ACTIVE_ADAPTERS.pop("default", None)

    # DingTalk DM callback through FastAPI route -> _journal -> dispatch_inbound.
    dt_adapter = dingtalk.DingTalkChannel("default")
    with dingtalk._ACTIVE_LOCK:
        dingtalk._ACTIVE_ADAPTERS["default"] = dt_adapter
    try:
        dt_payload = {
            "msgId": "dt_comp_1",
            "conversationId": "cid_dm",
            "conversationType": "1",
            "senderStaffId": "staff_owner",
            "senderNick": "Owner",
            "msgtype": "text",
            "text": {"content": "ping from dingtalk"},
            "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=comp",
            "sessionWebhookExpiredTime": int((time.time() + 120) * 1000),
        }
        dt_body = json.dumps(dt_payload).encode("utf-8")
        r_dt = client.post(
            "/hooks/channels/dingtalk/default",
            content=dt_body,
            headers=_dingtalk_headers("as_dt"),
        )
        assert r_dt.status_code == 200 and r_dt.json()["ok"] is True

        # Replay with stale timestamp rejected with 401.
        r_stale = client.post(
            "/hooks/channels/dingtalk/default",
            content=dt_body,
            headers=_dingtalk_headers("as_dt", ts_ms=int((time.time() - 600) * 1000)),
        )
        assert r_stale.status_code == 401
        dt_adapter.shutdown_executor(wait=True)
    finally:
        with dingtalk._ACTIVE_LOCK:
            dingtalk._ACTIVE_ADAPTERS.pop("default", None)

    assert ("feishu", "oc_dm_owner", "ping from feishu") in dispatched
    assert ("dingtalk", "staff_owner", "ping from dingtalk") in dispatched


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


def test_adapter_run_registers_active_receiver_and_stops_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    accounts.create("feishu", "svc")
    accounts.save_credentials("feishu", "svc", {
        "app_id": "cli_svc",
        "app_secret": "sec_svc",
        "verification_token": "vt_svc",
    })
    accounts.create("dingtalk", "svc")
    accounts.save_credentials("dingtalk", "svc", {
        "app_key": "ak_svc",
        "app_secret": "as_svc",
    })

    class _RunClient:
        def __init__(self, consumer: str) -> None:
            self.consumer = consumer

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> bool:
            return False

        def post(self, url: str, **kwargs: Any):
            if self.consumer == "channel.feishu.api":
                return _FakeResponse(200, {"code": 0, "tenant_access_token": "t-ok", "expire": 7200})
            return _FakeResponse(200, {"accessToken": "d-ok", "expireIn": 7200})

        def get(self, url: str, **kwargs: Any):
            return _FakeResponse(200, {"code": 0, "bot": {"open_id": "ou_svc_bot", "app_name": "SvcBot"}})

    monkeypatch.setattr("openprogram.host.security.safe_http.safe_client", _RunClient)

    fs = feishu.FeishuChannel("svc")
    dt = dingtalk.DingTalkChannel("svc")
    stop = threading.Event()
    t_fs = threading.Thread(target=fs.run, args=(stop,), daemon=True)
    t_dt = threading.Thread(target=dt.run, args=(stop,), daemon=True)
    t_fs.start()
    t_dt.start()

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if feishu.get_active_adapter("svc") is fs and dingtalk.get_active_adapter("svc") is dt:
            break
        time.sleep(0.01)

    assert feishu.get_active_adapter("svc") is fs
    assert fs.bot_open_id == "ou_svc_bot"
    assert dingtalk.get_active_adapter("svc") is dt
    assert fs.awaiting_platform is True
    assert dt.awaiting_platform is True

    stop.set()
    t_fs.join(timeout=5.0)
    t_dt.join(timeout=5.0)
    assert not t_fs.is_alive()
    assert not t_dt.is_alive()
    assert feishu.get_active_adapter("svc") is None
    assert dingtalk.get_active_adapter("svc") is None


def test_owner_auth_middleware_allows_only_channel_webhook_posts_and_enforces_size_limit() -> None:
    from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState

    accounts.create("feishu", "auth1")
    accounts.save_credentials("feishu", "auth1", {
        "app_id": "cli_a",
        "app_secret": "sec_a",
        "verification_token": "vt_a",
    })
    app = FastAPI()
    channels_routes.register(app)
    auth_state = OwnerAuthState.from_raw_token(
        b"z" * 32,
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=("http://127.0.0.1:18100",),
    )
    wrapped = OwnerAuthMiddleware(app, auth_state)
    client = TestClient(wrapped, base_url="http://127.0.0.1:18100")

    # POST /hooks/channels/feishu/auth1 bypasses owner token and runs Feishu verification.
    ok_res = client.post(
        "/hooks/channels/feishu/auth1",
        json={"type": "url_verification", "challenge": "ch-ok", "token": "vt_a"},
    )
    assert ok_res.status_code == 200 and ok_res.json() == {"challenge": "ch-ok"}

    # Bad verification token fails closed with 401.
    bad_res = client.post(
        "/hooks/channels/feishu/auth1",
        json={"type": "url_verification", "challenge": "ch-bad", "token": "wrong"},
    )
    assert bad_res.status_code == 401

    # Oversized body (>256 KiB) rejected with 413.
    big_res = client.post(
        "/hooks/channels/feishu/auth1",
        content=b"x" * (256 * 1024 + 1),
        headers={"Content-Type": "application/json"},
    )
    assert big_res.status_code == 413

    # Non-POST or extra path depth still blocked by OwnerAuthMiddleware.
    assert client.get("/hooks/channels/feishu/auth1").status_code == 401
    assert client.post("/hooks/channels/feishu/auth1/extra", json={}).status_code == 401


def test_server_webhook_route_sanitizes_misconfigured_account_and_requires_active_adapter() -> None:
    accounts.create("feishu", "badcfg")
    accounts.save_credentials("feishu", "badcfg", {
        "app_id": "cli_bad",
        "app_secret": "sec_bad",
        "api_base": "https://evil.example",
        "verification_token": "vt_bad",
    })
    accounts.create("feishu", "idle")
    accounts.save_credentials("feishu", "idle", {
        "app_id": "cli_idle",
        "app_secret": "sec_idle",
        "verification_token": "vt_idle",
    })
    accounts.create("dingtalk", "idle")
    accounts.save_credentials("dingtalk", "idle", {
        "app_key": "ak_idle",
        "app_secret": "as_idle",
    })

    app = FastAPI()
    channels_routes.register(app)
    client = TestClient(app)

    # Misconfigured api_base returns sanitized 503 JSON (never raw HTTP 500).
    r_bad = client.post(
        "/hooks/channels/feishu/badcfg",
        json={"type": "url_verification", "challenge": "x", "token": "vt_bad"},
    )
    assert r_bad.status_code == 503
    assert r_bad.json() == {"error": "channel_account_misconfigured"}

    # Inactive Feishu account accepts url_verification statelessly, returns 503 for events.
    r_ch = client.post(
        "/hooks/channels/feishu/idle",
        json={"type": "url_verification", "challenge": "ok", "token": "vt_idle"},
    )
    assert r_ch.status_code == 200 and r_ch.json() == {"challenge": "ok"}

    r_evt = client.post(
        "/hooks/channels/feishu/idle",
        json={
            "schema": "2.0",
            "header": {"event_id": "e_idle", "event_type": "im.message.receive_v1", "token": "vt_idle"},
            "event": {},
        },
    )
    assert r_evt.status_code == 503
    assert r_evt.json() == {"error": "channel_adapter_not_running"}

    # Inactive DingTalk account enforces signature first (401), then returns 503 when authenticated.
    r_dt_unauth = client.post("/hooks/channels/dingtalk/idle", json={"msgId": "m1"})
    assert r_dt_unauth.status_code == 401
    r_dt_auth = client.post(
        "/hooks/channels/dingtalk/idle",
        content=b'{"msgId":"m1"}',
        headers=_dingtalk_headers("as_idle"),
    )
    assert r_dt_auth.status_code == 503
    assert r_dt_auth.json() == {"error": "channel_adapter_not_running"}


def _raw_http_post(port: int, raw_request: bytes) -> tuple[int, dict[str, Any]]:
    with socket.create_connection(("127.0.0.1", port), timeout=5.0) as sock:
        sock.sendall(raw_request)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(4096)
            if not data:
                break
            chunks.append(data)
    raw_resp = b"".join(chunks)
    head, _, body = raw_resp.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("ascii")
    status = int(status_line.split(" ", 2)[1])
    return status, json.loads(body.decode("utf-8"))


def test_local_webhook_servers_enforce_socket_timeout_and_reject_chunked_encoding() -> None:
    accounts.create("feishu", "local")
    accounts.save_credentials("feishu", "local", {
        "app_id": "cli_l",
        "app_secret": "sec_l",
        "verification_token": "vt_local",
        "webhook_host": "127.0.0.1",
        "webhook_port": 0,
    })
    accounts.create("dingtalk", "local")
    accounts.save_credentials("dingtalk", "local", {
        "app_key": "ak_l",
        "app_secret": "as_l",
        "webhook_host": "127.0.0.1",
        "webhook_port": 0,
    })

    fs = feishu.FeishuChannel("local")
    dt = dingtalk.DingTalkChannel("local")
    fs_srv, fs_thread = fs._start_local_webhook_server()
    dt_srv, dt_thread = dt._start_local_webhook_server()
    try:
        for srv in (fs_srv, dt_srv):
            assert srv.daemon_threads is True
            assert srv.RequestHandlerClass.timeout == 10.0

        fs_port = fs_srv.server_address[1]
        dt_port = dt_srv.server_address[1]

        chunked_req = (
            b"POST / HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Transfer-Encoding: chunked\r\n"
            b"Connection: close\r\n\r\n"
            b"0\r\n\r\n"
        )
        missing_len_req = (
            b"POST / HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Connection: close\r\n\r\n"
        )
        for port in (fs_port, dt_port):
            st_chunk, body_chunk = _raw_http_post(port, chunked_req)
            assert st_chunk == 411 and body_chunk == {"error": "length_required"}
            st_nolen, body_nolen = _raw_http_post(port, missing_len_req)
            assert st_nolen == 411 and body_nolen == {"error": "length_required"}

        # Valid Content-Length request succeeds normally.
        ok_body = json.dumps({"type": "url_verification", "challenge": "local-ok", "token": "vt_local"}).encode("utf-8")
        ok_req = (
            b"POST / HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Content-Type: application/json\r\n"
            + f"Content-Length: {len(ok_body)}\r\n".encode("ascii")
            + b"Connection: close\r\n\r\n"
            + ok_body
        )
        st_ok, body_ok = _raw_http_post(fs_port, ok_req)
        assert st_ok == 200 and body_ok == {"challenge": "local-ok"}
    finally:
        for srv, thr in ((fs_srv, fs_thread), (dt_srv, dt_thread)):
            srv.shutdown()
            srv.server_close()
            thr.join(timeout=2.0)

