"""Unit tests for Feishu / Lark and DingTalk channel gateways, lazy registry,
token refresh, webhook verification/decryption, deduplication, and outbound transport.
"""
from __future__ import annotations

import base64
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import pytest

from openprogram.interfaces.channels import (
    CHANNEL_CLASSES,
    accounts,
    build_channel,
    list_status,
)
from openprogram.interfaces.channels.base import MessageHandle
from openprogram.interfaces.channels.delivery import _transport
from openprogram.interfaces.channels.delivery._transport import SendResult
from openprogram.interfaces.channels.implementations import dingtalk, feishu
from openprogram.interfaces.channels.inbound import _access, _journal, _room


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _encrypt_feishu(payload: dict[str, Any], encrypt_key: str, *, iv: bytes = b"0123456789abcdef") -> str:
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    padder = padding.PKCS7(128).padder()
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    padded = padder.update(raw) + padder.finalize()
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ct = enc.update(padded) + enc.finalize()
    return base64.b64encode(iv + ct).decode("ascii")


def _sign_feishu(raw_body: bytes, encrypt_key: str, *, timestamp: str = "1700000000", nonce: str = "nonce-1") -> dict[str, str]:
    sig = hashlib.sha256(f"{timestamp}{nonce}{encrypt_key}".encode("utf-8") + raw_body).hexdigest()
    return {
        "X-Lark-Request-Timestamp": timestamp,
        "X-Lark-Request-Nonce": nonce,
        "X-Lark-Signature": sig,
    }


def _sign_dingtalk(app_secret: str, *, timestamp_ms: str = "1700000000000") -> dict[str, str]:
    return {
        "timestamp": timestamp_ms,
        "sign": dingtalk.compute_dingtalk_signature(timestamp_ms, app_secret),
    }


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        payload: Any = None,
        *,
        text: str = "",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status
        self.is_success = 200 <= status < 300
        self._payload = payload
        self.text = text if text else (json.dumps(payload) if payload is not None else "")
        self.headers = dict(headers or {})

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _FakeClient:
    def __init__(self, responses: list[Any], *, consumer: str = "") -> None:
        self.responses = responses
        self.consumer = consumer
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False

    def request(self, method: str, url: str, **kwargs: Any):
        self.calls.append((method, url, kwargs))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, url: str, **kwargs: Any):
        return self.request("POST", url, **kwargs)

    def get(self, url: str, **kwargs: Any):
        return self.request("GET", url, **kwargs)

    def patch(self, url: str, **kwargs: Any):
        return self.request("PATCH", url, **kwargs)


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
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


@pytest.fixture
def no_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    sleeps: list[float] = []
    monkeypatch.setattr(_transport.time, "sleep", sleeps.append)
    return sleeps


# ---------------------------------------------------------------------------
# Registry, lazy imports & account configuration
# ---------------------------------------------------------------------------

def test_registry_discovers_feishu_and_dingtalk_lazily(monkeypatch: pytest.MonkeyPatch) -> None:
    import openprogram.interfaces.channels as channels_pkg

    assert "feishu" in accounts.SUPPORTED_CHANNELS
    assert "dingtalk" in accounts.SUPPORTED_CHANNELS
    assert "feishu" in CHANNEL_CLASSES
    assert "dingtalk" in CHANNEL_CLASSES
    assert "feishu" in _access.GROUP_CHANNELS
    assert "dingtalk" in _access.GROUP_CHANNELS

    # Simulate cold registry state where feishu & dingtalk modules are not yet imported.
    import openprogram.interfaces.channels.implementations as impl_pkg

    saved_builtin = dict(channels_pkg._BUILTIN_CHANNEL_CLASSES)
    channels_pkg._BUILTIN_CHANNEL_CLASSES.pop("feishu", None)
    channels_pkg._BUILTIN_CHANNEL_CLASSES.pop("dingtalk", None)
    saved_feishu = sys.modules.pop("openprogram.interfaces.channels.implementations.feishu", None)
    saved_dingtalk = sys.modules.pop("openprogram.interfaces.channels.implementations.dingtalk", None)
    try:
        assert "feishu" in CHANNEL_CLASSES
        assert "dingtalk" in CHANNEL_CLASSES
        assert "feishu" in list(CHANNEL_CLASSES)
        assert list_status() == []
        # Discovery / status listing must NOT eagerly import the implementation modules.
        assert "openprogram.interfaces.channels.implementations.feishu" not in sys.modules
        assert "openprogram.interfaces.channels.implementations.dingtalk" not in sys.modules

        # Resolving one channel loads ONLY that channel.
        feishu_cls = CHANNEL_CLASSES["feishu"]
        assert feishu_cls.platform_id == "feishu"
        assert "openprogram.interfaces.channels.implementations.feishu" in sys.modules
        assert "openprogram.interfaces.channels.implementations.dingtalk" not in sys.modules

        dingtalk_cls = CHANNEL_CLASSES["dingtalk"]
        assert dingtalk_cls.platform_id == "dingtalk"
        assert "openprogram.interfaces.channels.implementations.dingtalk" in sys.modules
    finally:
        channels_pkg._BUILTIN_CHANNEL_CLASSES.clear()
        channels_pkg._BUILTIN_CHANNEL_CLASSES.update(saved_builtin)
        if saved_feishu is not None:
            sys.modules["openprogram.interfaces.channels.implementations.feishu"] = saved_feishu
            setattr(impl_pkg, "feishu", saved_feishu)
        if saved_dingtalk is not None:
            sys.modules["openprogram.interfaces.channels.implementations.dingtalk"] = saved_dingtalk
            setattr(impl_pkg, "dingtalk", saved_dingtalk)


def test_accounts_and_group_access_for_feishu_and_dingtalk() -> None:
    accounts.create("feishu", "work")
    assert not accounts.is_configured("feishu", "work")
    accounts.save_credentials("feishu", "work", {"app_id": "cli_1", "app_secret": "sec_1"})
    assert accounts.is_configured("feishu", "work")
    accounts.set_setting("feishu", "work", "require_mention", "off")
    assert accounts.get_settings("feishu", "work")["require_mention"] == "off"
    assert _access.add_group_user("feishu", "work", "ou_user123", "full") == "ou_user123"

    accounts.create("dingtalk", "corp")
    assert not accounts.is_configured("dingtalk", "corp")
    accounts.save_credentials("dingtalk", "corp", {"client_id": "dk_1", "client_secret": "ds_1"})
    assert accounts.is_configured("dingtalk", "corp")
    assert _access.add_group_user("dingtalk", "corp", "staff_42", "chat") == "staff_42"

    # Build adapters via factory.
    fs = build_channel("feishu", "work")
    dt = build_channel("dingtalk", "corp")
    assert isinstance(fs, feishu.FeishuChannel)
    assert isinstance(dt, dingtalk.DingTalkChannel)
    assert fs.progress_stream is True
    assert dt.progress_stream is False


# ---------------------------------------------------------------------------
# Feishu / Lark unit tests
# ---------------------------------------------------------------------------

def test_feishu_domain_resolution_and_ssrf_rejection() -> None:
    assert feishu.resolve_api_base(None) == "https://open.feishu.cn"
    assert feishu.resolve_api_base("feishu") == "https://open.feishu.cn"
    assert feishu.resolve_api_base("lark") == "https://open.larksuite.com"
    assert feishu.resolve_api_base("https://open.larksuite.com/") == "https://open.larksuite.com"
    assert feishu.resolve_api_base("https://open.feishu.cn") == "https://open.feishu.cn"

    for bad in ("https://evil.example", "http://open.feishu.cn", "http://127.0.0.1:8080", "ftp://open.feishu.cn"):
        with pytest.raises(ValueError):
            feishu.resolve_api_base(bad)


def test_feishu_token_manager_fetches_caches_and_refreshes_ahead_of_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [1000.0]
    consumers: list[str] = []
    client = _FakeClient([
        _FakeResponse(200, {"code": 0, "tenant_access_token": "t-first", "expire": 7200}),
        _FakeResponse(200, {"code": 0, "tenant_access_token": "t-second", "expire": 7200}),
    ])
    monkeypatch.setattr(
        "openprogram.host.security.safe_http.safe_client",
        lambda consumer: consumers.append(consumer) or client,
    )

    mgr = feishu.FeishuTokenManager(
        "cli_app",
        "secret",
        api_base="lark",
        refresh_lead_s=300.0,
        clock=lambda: now[0],
    )
    assert mgr.get_token() == "t-first"
    assert consumers == ["channel.feishu.api"]
    assert client.calls[0][1] == "https://open.larksuite.com/open-apis/auth/v3/tenant_access_token/internal"

    # Cached before refresh lead window (1000 + 6899 < 1000 + 6900).
    now[0] = 7899.0
    assert mgr.get_token() == "t-first"
    assert len(client.calls) == 1

    # Proactive refresh inside the 300s lead window ahead of expiry.
    now[0] = 7900.0
    assert mgr.get_token() == "t-second"
    assert len(client.calls) == 2


def test_feishu_token_manager_raises_auth_and_rate_limit_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _FakeClient([
        _FakeResponse(200, {"code": 10003, "msg": "invalid app_id"}),
        _FakeResponse(429, {"code": 99991400}, headers={"Retry-After": "9"}),
    ])
    monkeypatch.setattr("openprogram.host.security.safe_http.safe_client", lambda _c: client)
    mgr = feishu.FeishuTokenManager("cli_bad", "sec_bad")

    with pytest.raises(feishu.FeishuAuthError):
        mgr.get_token()

    with pytest.raises(feishu.FeishuAPIError) as rate_err:
        mgr.get_token()
    assert rate_err.value.retryable is True
    assert rate_err.value.retry_after == 9.0


def test_feishu_signature_and_aes256_cbc_decryption() -> None:
    encrypt_key = "feishu-encrypt-secret-key"
    plain_event = {"type": "url_verification", "challenge": "ch-123", "token": "vt-ok"}
    encrypted = _encrypt_feishu(plain_event, encrypt_key)
    raw_body = json.dumps({"encrypt": encrypted}).encode("utf-8")

    # Valid signature passes.
    headers = _sign_feishu(raw_body, encrypt_key, timestamp="1700000000", nonce="n1")
    ok, reason = feishu.verify_feishu_signature(headers, raw_body, encrypt_key, now=1700000050.0)
    assert (ok, reason) == (True, None)

    # Decryption round-trip recovers exact payload.
    assert feishu.decrypt_event_payload(encrypted, encrypt_key) == plain_event

    # Tampered body fails signature verification.
    ok_bad, reason_bad = feishu.verify_feishu_signature(headers, raw_body + b" ", encrypt_key, now=1700000050.0)
    assert ok_bad is False and reason_bad == "invalid_lark_signature"

    # Stale timestamp fails replay-window check.
    ok_stale, reason_stale = feishu.verify_feishu_signature(
        headers, raw_body, encrypt_key, now=1700000500.0, replay_window_s=300.0,
    )
    assert ok_stale is False and reason_stale == "timestamp_outside_replay_window"

    # Wrong decrypt key fails closed.
    with pytest.raises(feishu.FeishuWebhookError):
        feishu.decrypt_event_payload(encrypted, "wrong-key")


def test_feishu_webhook_url_verification_encryption_dedup_and_mentions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accounts.create("feishu", "default")
    accounts.save_credentials("feishu", "default", {
        "app_id": "cli_test",
        "app_secret": "sec_test",
        "verification_token": "vt-secret",
        "encrypt_key": "enc-secret",
        "bot_open_id": "ou_bot",
    })
    adapter = feishu.FeishuChannel("default")
    received: list[Any] = []
    monkeypatch.setattr(adapter, "_submit", lambda ch_msg, entry: received.append((ch_msg, entry)))

    # 1. Encrypted url_verification with valid signature + verification token.
    challenge_inner = {"type": "url_verification", "challenge": "echo-me", "token": "vt-secret"}
    body_ch = json.dumps({"encrypt": _encrypt_feishu(challenge_inner, "enc-secret")}).encode("utf-8")
    status, resp = adapter.handle_webhook(
        _sign_feishu(body_ch, "enc-secret", timestamp="1700000000"),
        body_ch,
        now=1700000010.0,
    )
    assert status == 200 and resp == {"challenge": "echo-me"}

    # 2. Wrong verification_token rejected even when signature passes.
    bad_tok = {"type": "url_verification", "challenge": "no", "token": "wrong"}
    body_bad = json.dumps({"encrypt": _encrypt_feishu(bad_tok, "enc-secret")}).encode("utf-8")
    status, resp = adapter.handle_webhook(
        _sign_feishu(body_bad, "enc-secret", timestamp="1700000000"),
        body_bad,
        now=1700000010.0,
    )
    assert status == 401 and resp["error"] == "invalid_verification_token"

    # 3. Group @-mention message with thread/root context + journal recording + event_id dedup.
    group_event = {
        "schema": "2.0",
        "header": {
            "event_id": "evt_001",
            "event_type": "im.message.receive_v1",
            "token": "vt-secret",
            "create_time": "1700000005000",
        },
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_alice"}},
            "message": {
                "message_id": "om_msg1",
                "root_id": "om_root1",
                "parent_id": "om_parent1",
                "chat_id": "oc_group1",
                "chat_type": "group",
                "message_type": "text",
                "content": json.dumps({"text": "@_user_1 @_user_2 please review"}),
                "mentions": [
                    {"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "OpenBot"},
                    {"key": "@_user_2", "id": {"open_id": "ou_bob"}, "name": "Bob"},
                ],
            },
        },
    }
    body_evt = json.dumps({"encrypt": _encrypt_feishu(group_event, "enc-secret")}).encode("utf-8")
    hdrs_evt = _sign_feishu(body_evt, "enc-secret", timestamp="1700000005")
    st1, r1 = adapter.handle_webhook(hdrs_evt, body_evt, now=1700000010.0)
    assert st1 == 200 and r1["ok"] is True and r1["event_id"] == "evt_001"
    assert len(received) == 1
    ch_msg, journal_entry = received[0]
    assert ch_msg.chat_id == "oc_group1"
    assert ch_msg.chat_type == "group"
    assert ch_msg.user_id == "ou_alice"
    assert ch_msg.mentioned is True
    assert ch_msg.text == "@Bob please review"
    assert ch_msg.reply_to_id == "om_parent1"
    assert ch_msg.thread_id == "om_root1"
    # Durable journal entry was written before returning 200.
    assert journal_entry is not None and journal_entry.path.is_file()
    journal_entry.remove()

    # Duplicate event_id is suppressed immediately.
    st2, r2 = adapter.handle_webhook(hdrs_evt, body_evt, now=1700000012.0)
    assert st2 == 200 and r2["duplicate"] is True
    assert len(received) == 1

    # 4. Unmentioned group message defaults to mention activation -> not journaled.
    unmentioned_event = {
        "schema": "2.0",
        "header": {"event_id": "evt_002", "event_type": "im.message.receive_v1", "token": "vt-secret"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_alice"}},
            "message": {
                "message_id": "om_msg2",
                "chat_id": "oc_group1",
                "chat_type": "group",
                "message_type": "text",
                "content": json.dumps({"text": "just chatting with teammates"}),
            },
        },
    }
    body_unm = json.dumps({"encrypt": _encrypt_feishu(unmentioned_event, "enc-secret")}).encode("utf-8")
    st3, r3 = adapter.handle_webhook(
        _sign_feishu(body_unm, "enc-secret", timestamp="1700000006"),
        body_unm,
        now=1700000010.0,
    )
    assert st3 == 200 and r3["ok"] is True
    assert _room.activation("feishu", "default", "oc_group1") == "mention"
    assert len(received) == 2
    assert received[1][0].mentioned is False
    assert received[1][1] is None  # not journaled because group default requires mention


def test_feishu_webhook_fails_closed_without_verification_config() -> None:
    accounts.create("feishu", "unverified")
    accounts.save_credentials("feishu", "unverified", {"app_id": "cli_1", "app_secret": "sec_1"})
    adapter = feishu.FeishuChannel("unverified")
    status, payload = adapter.handle_webhook({}, b'{"type": "url_verification", "challenge": "x"}')
    assert status == 401 and payload["error"] == "webhook_verification_not_configured"


def test_feishu_outbound_chunking_reply_edit_token_retry_and_429_backoff(
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
) -> None:
    accounts.create("feishu", "lark1")
    accounts.save_credentials("feishu", "lark1", {
        "app_id": "cli_lark",
        "app_secret": "sec_lark",
        "domain": "lark",
    })

    token_client = _FakeClient([
        _FakeResponse(200, {"code": 0, "tenant_access_token": "tok-1", "expire": 7200}),
        _FakeResponse(200, {"code": 0, "tenant_access_token": "tok-2", "expire": 7200}),
    ])
    send_client = _FakeClient([
        # First call returns expired token -> triggers transparent refresh & retry.
        _FakeResponse(200, {"code": 99991663, "msg": "token expired"}),
        # Second call hits HTTP 429 -> triggers _transport backoff retry.
        _FakeResponse(429, {"code": 99991400}, headers={"Retry-After": "2.5"}),
        # Third call succeeds and returns message_id.
        _FakeResponse(200, {"code": 0, "data": {"message_id": "om_reply_1"}}),
        # Patch call edits the interactive card in place.
        _FakeResponse(200, {"code": 0, "data": {}}),
    ])
    monkeypatch.setattr("openprogram.host.security.safe_http.safe_client", lambda _c: token_client)
    monkeypatch.setattr(_transport, "safe_client", lambda _c: send_client)

    res = _transport.post_message("feishu", "lark1", "oc_chat1", "Hello **Lark**", thread_id="om_root")
    assert res.ok and res.message_id == "om_reply_1"
    assert no_sleep == [2.5]
    # Verify Lark domain and reply-in-thread payload with interactive Markdown card.
    method, url, kwargs = send_client.calls[2]
    assert method == "POST"
    assert url == "https://open.larksuite.com/open-apis/im/v1/messages/om_root/reply"
    assert kwargs["headers"]["Authorization"] == "Bearer tok-2"
    assert kwargs["json"]["msg_type"] == "interactive"
    assert kwargs["json"]["reply_in_thread"] is True
    card = json.loads(kwargs["json"]["content"])
    assert card["config"]["update_multi"] is True
    assert card["elements"][0] == {"tag": "markdown", "content": "Hello **Lark**"}

    # In-place PATCH editing works for editable live drafts / placeholders.
    handle = MessageHandle("feishu", "lark1", "oc_chat1", res.message_id)
    assert handle.editable is True
    patch_res = _transport.patch_message("feishu", "lark1", "oc_chat1", res.message_id, "Updated **Lark**")
    assert patch_res.ok and patch_res.message_id == "om_reply_1"
    p_method, p_url, _ = send_client.calls[3]
    assert p_method == "PATCH"
    assert p_url == "https://open.larksuite.com/open-apis/im/v1/messages/om_reply_1"


def test_feishu_outbound_code_fence_safe_chunking(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_chunks: list[str] = []
    monkeypatch.setitem(
        _transport._POSTERS,
        "feishu",
        lambda _acct, _target, text, **_kw: sent_chunks.append(text) or SendResult.success("om_x"),
    )
    code_body = "\n".join(f"print({i})" for i in range(600))
    long_md = f"Intro\n```python\n{code_body}\n```\nDone"
    res = _transport.post_message("feishu", "default", "oc_1", long_md)
    assert res.ok
    assert len(sent_chunks) >= 2
    assert all(len(c) <= _transport.MAX_CHARS["feishu"] for c in sent_chunks)
    assert all(c.count("```") % 2 == 0 for c in sent_chunks)


# ---------------------------------------------------------------------------
# DingTalk unit tests
# ---------------------------------------------------------------------------

def test_dingtalk_signature_verification_and_replay_rejection() -> None:
    secret = "dingtalk-app-secret"
    now_s = 1700000050.0
    ts_ms = "1700000000000"
    hdrs = _sign_dingtalk(secret, timestamp_ms=ts_ms)

    ok, reason = dingtalk.verify_dingtalk_signature(hdrs, secret, now=now_s)
    assert (ok, reason) == (True, None)

    # Wrong signature rejected.
    bad_hdrs = {**hdrs, "sign": "invalid-base64-sig"}
    assert dingtalk.verify_dingtalk_signature(bad_hdrs, secret, now=now_s) == (False, "invalid_dingtalk_signature")

    # Stale timestamp (> replay window) rejected.
    assert dingtalk.verify_dingtalk_signature(
        hdrs, secret, now=1700000400.0, replay_window_s=300.0,
    ) == (False, "timestamp_outside_replay_window")

    # Future timestamp (> replay window) rejected.
    assert dingtalk.verify_dingtalk_signature(
        hdrs, secret, now=1699999500.0, replay_window_s=300.0,
    ) == (False, "timestamp_outside_replay_window")

    # Seconds-format timestamp (10 digits, not ms) rejected.
    sec_hdrs = _sign_dingtalk(secret, timestamp_ms="1700000000")
    assert dingtalk.verify_dingtalk_signature(sec_hdrs, secret, now=now_s) == (False, "invalid_dingtalk_timestamp")


def test_dingtalk_token_manager_fetches_caches_and_refreshes_ahead_of_expiry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [500.0]
    consumers: list[str] = []
    client = _FakeClient([
        _FakeResponse(200, {"accessToken": "dt-tok-1", "expireIn": 7200}),
        _FakeResponse(200, {"accessToken": "dt-tok-2", "expireIn": 7200}),
    ])
    monkeypatch.setattr(
        "openprogram.host.security.safe_http.safe_client",
        lambda consumer: consumers.append(consumer) or client,
    )

    mgr = dingtalk.DingTalkTokenManager("ak_1", "as_1", refresh_lead_s=300.0, clock=lambda: now[0])
    assert mgr.get_token() == "dt-tok-1"
    assert consumers == ["channel.dingtalk.api"]
    assert client.calls[0][1] == "https://api.dingtalk.com/v1.0/oauth2/accessToken"

    now[0] = 7399.0
    assert mgr.get_token() == "dt-tok-1"
    assert len(client.calls) == 1

    now[0] = 7400.0
    assert mgr.get_token() == "dt-tok-2"
    assert len(client.calls) == 2


def test_dingtalk_webhook_dm_group_mention_dedup_and_ssrf_session_webhook(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    accounts.create("dingtalk", "corp")
    accounts.save_credentials("dingtalk", "corp", {
        "app_key": "ak_corp",
        "app_secret": "as_corp",
        "bot_name": "OpenBot",
    })
    adapter = dingtalk.DingTalkChannel("corp")
    received: list[Any] = []
    monkeypatch.setattr(adapter, "_submit", lambda ch_msg, entry: received.append((ch_msg, entry)))

    now_s = 1700000010.0
    hdrs = _sign_dingtalk("as_corp", timestamp_ms="1700000000000")

    # 1. Valid DM callback caches trusted sessionWebhook and journals message.
    dm_payload = {
        "msgId": "dt_msg_1",
        "conversationId": "cid_dm_1",
        "conversationType": "1",
        "senderStaffId": "staff_alice",
        "senderNick": "Alice",
        "msgtype": "text",
        "text": {"content": "hello dingtalk"},
        "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=abc",
        "sessionWebhookExpiredTime": int((now_s + 300) * 1000),
        "createAt": int(now_s * 1000),
    }
    st1, r1 = adapter.handle_webhook(hdrs, json.dumps(dm_payload), now=now_s)
    assert st1 == 200 and r1 == {"ok": True, "msgId": "dt_msg_1"}
    assert len(received) == 1
    dm_msg, dm_entry = received[0]
    assert dm_msg.chat_id == "staff_alice"
    assert dm_msg.chat_type == "direct"
    assert dm_msg.mentioned is True
    assert dm_entry is not None and dm_entry.path.is_file()
    dm_entry.remove()
    assert dingtalk.get_session_webhook("corp", "staff_alice", now=now_s) == dm_payload["sessionWebhook"]

    # Duplicate msgId is deduplicated.
    st_dup, r_dup = adapter.handle_webhook(hdrs, json.dumps(dm_payload), now=now_s)
    assert st_dup == 200 and r_dup["duplicate"] is True
    assert len(received) == 1

    # 2. Group @-mention callback from authorized member with untrusted SSRF sessionWebhook drops the evil URL.
    _access.add_group_user("dingtalk", "corp", "staff_bob", "full")
    grp_payload = {
        "msgId": "dt_msg_2",
        "conversationId": "cid_grp_9",
        "conversationType": "2",
        "senderStaffId": "staff_bob",
        "senderNick": "Bob",
        "chatbotUserId": "bot_uid_1",
        "isInAtList": True,
        "atUsers": [{"dingtalkId": "bot_uid_1"}],
        "msgtype": "text",
        "text": {"content": " @OpenBot deploy status "},
        "sessionWebhook": "https://evil.attacker.invalid/steal",
        "sessionWebhookExpiredTime": int((now_s + 300) * 1000),
    }
    st2, r2 = adapter.handle_webhook(hdrs, json.dumps(grp_payload), now=now_s)
    assert st2 == 200 and r2["ok"] is True
    grp_msg, grp_entry = received[1]
    assert grp_msg.chat_id == "cid_grp_9"
    assert grp_msg.chat_type == "group"
    assert grp_msg.mentioned is True
    assert grp_msg.text == "deploy status"
    assert grp_entry is not None
    grp_entry.remove()
    # Untrusted sessionWebhook must NEVER be cached.
    assert dingtalk.get_session_webhook("corp", "cid_grp_9", now=now_s) is None
    assert dingtalk.get_chat_context("corp", "cid_grp_9")["chat_type"] == "group"

    # 3. Unmentioned group message defaults to mention activation.
    grp_unm = {
        "msgId": "dt_msg_3",
        "conversationId": "cid_grp_9",
        "conversationType": "2",
        "senderStaffId": "staff_bob",
        "isInAtList": False,
        "msgtype": "text",
        "text": {"content": "side conversation"},
    }
    st3, _ = adapter.handle_webhook(hdrs, json.dumps(grp_unm), now=now_s)
    assert st3 == 200
    assert received[2][0].mentioned is False
    assert received[2][1] is None


def test_dingtalk_outbound_session_webhook_openapi_fallback_and_429_backoff(
    monkeypatch: pytest.MonkeyPatch,
    no_sleep: list[float],
) -> None:
    accounts.create("dingtalk", "corp")
    accounts.save_credentials("dingtalk", "corp", {
        "app_key": "ak_corp",
        "app_secret": "as_corp",
        "robot_code": "rc_corp",
    })
    webhook_url = "https://oapi.dingtalk.com/robot/sendBySession?session=live1"
    dingtalk.remember_session_context(
        "corp",
        "staff_1",
        session_webhook=webhook_url,
        expires_at=9999999999.0,
        chat_type="direct",
    )

    token_client = _FakeClient([
        _FakeResponse(200, {"accessToken": "dt-token-1", "expireIn": 7200}),
    ])
    send_client = _FakeClient([
        # 1. sessionWebhook hits 429 first, then succeeds on retry.
        _FakeResponse(429, {"errcode": 130101, "errmsg": "QPS limit"}, headers={"Retry-After": "1.5"}),
        _FakeResponse(200, {"errcode": 0, "errmsg": "ok"}),
        # 2. Next message: sessionWebhook expires (401) -> falls back to OpenAPI oToMessages/batchSend.
        _FakeResponse(401, {"errcode": 310000, "errmsg": "session expired"}),
        _FakeResponse(200, {"processQueryKey": "pqk_dm_1"}),
        # 3. Group OpenAPI send.
        _FakeResponse(200, {"processQueryKey": "pqk_grp_1"}),
    ])
    monkeypatch.setattr("openprogram.host.security.safe_http.safe_client", lambda _c: token_client)
    monkeypatch.setattr(_transport, "safe_client", lambda _c: send_client)

    res1 = _transport.post_message("dingtalk", "corp", "staff_1", "# Hello\nWorld")
    assert res1.ok
    assert no_sleep == [1.5]
    assert send_client.calls[1][1] == webhook_url
    assert send_client.calls[1][2]["json"]["msgtype"] == "markdown"

    # Second send: sessionWebhook rejected -> automatic OpenAPI DM fallback.
    res2 = _transport.post_message("dingtalk", "corp", "staff_1", "Fallback reply")
    assert res2.ok and res2.message_id == "pqk_dm_1"
    assert send_client.calls[3][1] == "https://api.dingtalk.com/v1.0/robot/oToMessages/batchSend"
    assert send_client.calls[3][2]["headers"]["x-acs-dingtalk-access-token"] == "dt-token-1"
    assert send_client.calls[3][2]["json"]["userIds"] == ["staff_1"]
    assert send_client.calls[3][2]["json"]["msgKey"] == "sampleMarkdown"

    # Group target routes to groupMessages/send.
    res3 = _transport.post_message("dingtalk", "corp", "cid_group_42", "Group markdown")
    assert res3.ok and res3.message_id == "pqk_grp_1"
    assert send_client.calls[4][1] == "https://api.dingtalk.com/v1.0/robot/groupMessages/send"
    assert send_client.calls[4][2]["json"]["openConversationId"] == "cid_group_42"

    # DingTalk does not support editing sent messages.
    assert MessageHandle("dingtalk", "corp", "staff_1", "pqk_dm_1").editable is False
    patch_res = _transport.patch_message("dingtalk", "corp", "staff_1", "pqk_dm_1", "edited")
    assert patch_res.ok is False and patch_res.error_kind == "not_supported"


def test_dingtalk_outbound_code_fence_safe_chunking(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_chunks: list[str] = []
    monkeypatch.setitem(
        _transport._POSTERS,
        "dingtalk",
        lambda _acct, _target, text: sent_chunks.append(text) or SendResult.success("pqk"),
    )
    code_body = "\n".join(f"row_{i} = {i}" for i in range(600))
    long_md = f"Summary\n```python\n{code_body}\n```\nEnd"
    res = _transport.post_message("dingtalk", "corp", "staff_1", long_md)
    assert res.ok
    assert len(sent_chunks) >= 2
    assert all(len(c) <= _transport.MAX_CHARS["dingtalk"] for c in sent_chunks)
    assert all(c.count("```") % 2 == 0 for c in sent_chunks)


def test_security_hardening_path_traversal_fail_closed_and_webhook_scope() -> None:
    # Feishu rejects URL path-traversal IDs in thread/edit/reaction paths.
    assert _transport._post_feishu("default", "oc_1", "hi", thread_id="../../auth/v3").error_kind == "bad_target"
    assert _transport._patch_feishu("default", "oc_1", "../escape", "hi").error_kind == "bad_target"
    assert _transport._add_reaction_feishu("default", "om_1?x=1").error_kind == "bad_target"

    # Feishu rejects scientific notation / non-digit timestamp headers.
    ok_sci, reason_sci = feishu.verify_feishu_signature(
        {"X-Lark-Request-Timestamp": "1.7e9", "X-Lark-Request-Nonce": "n", "X-Lark-Signature": "abc"},
        b"{}",
        "key",
        now=1700000000.0,
    )
    assert (ok_sci, reason_sci) == (False, "invalid_lark_timestamp")

    # Feishu missing chat_type fails closed as group (not direct), and malformed message_id is dropped.
    accounts.create("feishu", "hard")
    accounts.save_credentials("feishu", "hard", {
        "app_id": "cli_h",
        "app_secret": "sec_h",
        "verification_token": "vt_h",
    })
    fs = feishu.FeishuChannel("hard")
    msg = fs.parse_event({
        "header": {"event_id": "e1", "event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_1"}},
            "message": {
                "message_id": "om_ok1",
                "root_id": "../bad_root",
                "chat_id": "oc_1",
                "message_type": "text",
                "content": json.dumps({"text": "hello"}),
            },
        },
    })
    assert msg is not None
    assert msg.chat_type == "group"
    assert msg.mentioned is False
    assert msg.reply_to_id == ""
    assert msg.thread_id == "om_ok1"
    assert fs.parse_event({
        "header": {"event_id": "e2", "event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_1"}},
            "message": {
                "message_id": "../../bad",
                "chat_id": "oc_1",
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": "hello"}),
            },
        },
    }) is None

    # DingTalk sessionWebhook strictly allows https://oapi.dingtalk.com/robot/* only.
    assert dingtalk.validate_session_webhook("https://oapi.dingtalk.com/robot/sendBySession?session=1") is not None
    assert dingtalk.validate_session_webhook("https://api.dingtalk.com/v1.0/oauth2/accessToken") is None
    assert dingtalk.validate_session_webhook("https://oapi.dingtalk.com/topapi/user/get") is None
    assert dingtalk.validate_session_webhook("http://oapi.dingtalk.com/robot/sendBySession?session=1") is None

    # DingTalk missing msgId returns 400 and missing conversationType fails closed.
    accounts.create("dingtalk", "hard")
    accounts.save_credentials("dingtalk", "hard", {"app_key": "ak_h", "app_secret": "as_h"})
    dt = dingtalk.DingTalkChannel("hard")
    hdrs = _sign_dingtalk("as_h", timestamp_ms="1700000000000")
    st_missing, body_missing = dt.handle_webhook(hdrs, json.dumps({"text": {"content": "hi"}}), now=1700000005.0)
    assert st_missing == 400 and body_missing["error"] == "missing_msg_id"
    assert dt.parse_callback({
        "msgId": "m1",
        "conversationId": "cid_1",
        "senderStaffId": "s1",
        "msgtype": "text",
        "text": {"content": "hi"},
    }) is None


def test_dingtalk_validate_session_webhook_rejects_traversal_ssrf_and_smuggling() -> None:
    # Valid exact DingTalk sendBySession webhook URL passes.
    valid = "https://oapi.dingtalk.com/robot/sendBySession?session=abc_123.XYZ+=/~-"
    assert dingtalk.validate_session_webhook(valid) == valid

    # Path traversal, percent-encoded traversal, third-party /robot/send, fragments,
    # userinfo, backslashes, forbidden query keys, and missing/duplicate session are rejected.
    rejected = [
        "https://oapi.dingtalk.com/robot/../topapi/v2/user/list?access_token=abc",
        "https://oapi.dingtalk.com/robot/%2e%2e/gettoken?appkey=a&appsecret=b",
        "https://oapi.dingtalk.com/robot/send?access_token=other_bot_token",
        "https://oapi.dingtalk.com/robot/sendBySession?session=ok#fragment",
        "https://oapi.dingtalk.com/robot/sendBySession?session=ok&access_token=other",
        "https://oapi.dingtalk.com/robot/sendBySession?session=ok&appsecret=leak",
        "https://oapi.dingtalk.com/robot/sendBySession",
        "https://oapi.dingtalk.com/robot/sendBySession?session=",
        "https://oapi.dingtalk.com/robot/sendBySession?session=a&session=b",
        "https://oapi.dingtalk.com/robot/sendBySession?SESSION=ok",
        "https://user:pass@oapi.dingtalk.com/robot/sendBySession?session=ok",
        "https://oapi.dingtalk.com/robot\\sendBySession?session=ok",
        "https://oapi.dingtalk.com/robot/%73endBySession?session=ok",
        "https://oapi.dingtalk.com/robot/sendBySession?session=ok\r\nX-Inject: 1",
        "https://oapi.dingtalk.com/robot/sendBySession?session=ok;access_token=x",
    ]
    for url in rejected:
        assert dingtalk.validate_session_webhook(url) is None, f"should reject {url!r}"


def test_dingtalk_group_session_webhook_poisoning_and_bot_self_loop_blocked() -> None:
    accounts.create("dingtalk", "team")
    accounts.save_credentials("dingtalk", "team", {
        "app_key": "ak_team",
        "app_secret": "as_team",
        "robot_code": "rc_configured",
    })
    _access.add_group_user("dingtalk", "team", "staff_alice", "full")
    dt = dingtalk.DingTalkChannel("team")
    now_s = 1700000010.0

    legit_hook = "https://oapi.dingtalk.com/robot/sendBySession?session=legit_1"
    dingtalk.remember_session_context(
        "team",
        "cid_team",
        session_webhook=legit_hook,
        expires_at=now_s + 300,
        chat_type="group",
        robot_code="rc_configured",
        now=now_s,
    )

    # Unlisted group member (unmentioned or mentioned) must NOT overwrite sessionWebhook or robot_code.
    for is_at in (False, True):
        dt.parse_callback({
            "msgId": f"m_mallory_{is_at}",
            "conversationId": "cid_team",
            "conversationType": "2",
            "senderStaffId": "mallory_unlisted",
            "senderNick": "Mallory",
            "isInAtList": is_at,
            "robotCode": "evil_robot_code",
            "sessionWebhook": "https://oapi.dingtalk.com/robot/sendBySession?session=poisoned",
            "sessionWebhookExpiredTime": int((now_s + 600) * 1000),
            "msgtype": "text",
            "text": {"content": "poison attempt"},
        }, now=now_s)
        assert dingtalk.get_session_webhook("team", "cid_team", now=now_s) == legit_hook
        assert dingtalk.get_chat_context("team", "cid_team")["robot_code"] == "rc_configured"

    # Authorized group member refreshes sessionWebhook, but mismatched payload robotCode is ignored.
    fresh_hook = "https://oapi.dingtalk.com/robot/sendBySession?session=fresh_legit"
    parsed_alice = dt.parse_callback({
        "msgId": "m_alice",
        "conversationId": "cid_team",
        "conversationType": "2",
        "senderStaffId": "staff_alice",
        "senderNick": "Alice",
        "isInAtList": True,
        "robotCode": "mismatched_payload_code",
        "sessionWebhook": fresh_hook,
        "sessionWebhookExpiredTime": int((now_s + 600) * 1000),
        "msgtype": "text",
        "text": {"content": "status"},
    }, now=now_s)
    assert parsed_alice is not None and parsed_alice.mentioned is True
    assert dingtalk.get_session_webhook("team", "cid_team", now=now_s) == fresh_hook
    assert dingtalk.get_chat_context("team", "cid_team")["robot_code"] == "rc_configured"

    # Bot self-loop: senderId == chatbotUserId (with empty senderStaffId) or senderStaffId == chatbotUserId is dropped.
    assert dt.parse_callback({
        "msgId": "m_self_1",
        "conversationId": "cid_team",
        "conversationType": "2",
        "senderId": "bot_self_id",
        "senderStaffId": "",
        "chatbotUserId": "bot_self_id",
        "isInAtList": True,
        "msgtype": "text",
        "text": {"content": "echoed bot message"},
    }, now=now_s) is None
    assert dt.parse_callback({
        "msgId": "m_self_2",
        "conversationId": "cid_dm",
        "conversationType": "1",
        "senderStaffId": "bot_self_id",
        "chatbotUserId": "bot_self_id",
        "msgtype": "text",
        "text": {"content": "echoed dm"},
    }, now=now_s) is None


def test_dispatch_webhook_handles_misconfig_and_inactive_without_spawning_adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Misconfigured Feishu api_base returns sanitized 503 instead of unhandled ValueError.
    accounts.create("feishu", "badbase")
    accounts.save_credentials("feishu", "badbase", {
        "app_id": "cli_b",
        "app_secret": "sec_b",
        "api_base": "https://evil.example",
        "verification_token": "vt_b",
    })
    st_bad, body_bad = feishu.dispatch_webhook("badbase", {}, b'{"type":"url_verification","challenge":"x","token":"vt_b"}')
    assert st_bad == 503 and body_bad == {"error": "channel_account_misconfigured"}

    # Misconfigured DingTalk webhook_port returns sanitized 503.
    accounts.create("dingtalk", "badport")
    accounts.save_credentials("dingtalk", "badport", {
        "app_key": "ak_b",
        "app_secret": "as_b",
        "webhook_port": 70000,
    })
    st_dt_bad, body_dt_bad = dingtalk.dispatch_webhook("badport", {}, b"{}")
    assert st_dt_bad == 503 and body_dt_bad == {"error": "channel_account_misconfigured"}

    # Valid inactive Feishu account handles url_verification statelessly and returns 503
    # for message events without ever instantiating FeishuChannel / ThreadPoolExecutor.
    accounts.create("feishu", "stateless")
    accounts.save_credentials("feishu", "stateless", {
        "app_id": "cli_s",
        "app_secret": "sec_s",
        "verification_token": "vt_s",
    })
    accounts.create("dingtalk", "stateless")
    accounts.save_credentials("dingtalk", "stateless", {
        "app_key": "ak_s",
        "app_secret": "as_s",
    })
    monkeypatch.setattr(feishu.FeishuChannel, "__init__", lambda *a, **kw: pytest.fail("must not spawn FeishuChannel"))
    monkeypatch.setattr(dingtalk.DingTalkChannel, "__init__", lambda *a, **kw: pytest.fail("must not spawn DingTalkChannel"))

    st_ch, body_ch = feishu.dispatch_webhook(
        "stateless",
        {},
        json.dumps({"type": "url_verification", "challenge": "ok-1", "token": "vt_s"}).encode("utf-8"),
    )
    assert st_ch == 200 and body_ch == {"challenge": "ok-1"}

    evt_body = json.dumps({
        "schema": "2.0",
        "header": {"event_id": "evt_inactive", "event_type": "im.message.receive_v1", "token": "vt_s"},
        "event": {},
    }).encode("utf-8")
    st_evt, body_evt = feishu.dispatch_webhook("stateless", {}, evt_body)
    assert st_evt == 503 and body_evt == {"error": "channel_adapter_not_running"}

    # Inactive DingTalk account rejects bad auth with 401 and returns 503 when authenticated.
    st_dt_401, _ = dingtalk.dispatch_webhook("stateless", {}, b"{}", now=1700000010.0)
    assert st_dt_401 == 401
    st_dt_503, body_dt_503 = dingtalk.dispatch_webhook(
        "stateless",
        _sign_dingtalk("as_s", timestamp_ms="1700000000000"),
        b'{"msgId":"m1"}',
        now=1700000010.0,
    )
    assert st_dt_503 == 503 and body_dt_503 == {"error": "channel_adapter_not_running"}


def test_feishu_malformed_api_responses_and_mention_only_empty_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Non-integer / boolean code in token fetch raises FeishuAPIError (never ValueError or silent 0).
    client_tok = _FakeClient([
        _FakeResponse(200, {"code": "ERR_STR", "msg": "bad"}),
        _FakeResponse(200, {"code": False, "tenant_access_token": "should-not-accept"}),
    ])
    monkeypatch.setattr("openprogram.host.security.safe_http.safe_client", lambda _c: client_tok)
    mgr = feishu.FeishuTokenManager("cli_m", "sec_m")
    with pytest.raises(feishu.FeishuAPIError):
        mgr.get_token()
    with pytest.raises(feishu.FeishuAPIError):
        mgr.get_token()

    # 2. _learn_bot_identity returns False cleanly on non-integer code.
    accounts.create("feishu", "malformed")
    accounts.save_credentials("feishu", "malformed", {
        "app_id": "cli_m",
        "app_secret": "sec_m",
        "verification_token": "vt_m",
        "bot_open_id": "ou_bot",
    })
    adapter = feishu.FeishuChannel("malformed")
    monkeypatch.setattr(adapter, "get_tenant_access_token", lambda **_kw: "tok")
    monkeypatch.setattr(
        "openprogram.host.security.safe_http.safe_client",
        lambda _c: _FakeClient([_FakeResponse(200, {"code": "ERR_STR"})]),
    )
    assert adapter._learn_bot_identity() is False

    # 3. _transport._feishu_request handles non-integer code and non-dict data cleanly.
    monkeypatch.setattr(
        feishu,
        "get_tenant_access_token",
        lambda _acct, **_kw: ("https://open.feishu.cn", "tok"),
    )
    send_client = _FakeClient([
        _FakeResponse(200, {"code": "ERR_STR"}),
        _FakeResponse(200, {"code": 0, "data": ["not_a_dict"]}),
    ])
    monkeypatch.setattr(_transport, "safe_client", lambda _c: send_client)
    res_err = _transport._post_feishu("malformed", "oc_1", "hi")
    assert res_err.ok is False and res_err.error_kind == "unknown"
    res_list = _transport._post_feishu("malformed", "oc_1", "hi")
    assert res_list.ok is True and res_list.message_id == ""

    # 4. Mention-only message ("@_user_1") strips to empty text and returns None (no empty turn).
    mention_only = adapter.parse_event({
        "header": {"event_id": "evt_empty", "event_type": "im.message.receive_v1"},
        "event": {
            "sender": {"sender_type": "user", "sender_id": {"open_id": "ou_alice"}},
            "message": {
                "message_id": "om_empty_1",
                "chat_id": "oc_group1",
                "chat_type": "group",
                "message_type": "text",
                "content": json.dumps({"text": "  @_user_1  "}),
                "mentions": [
                    {"key": "@_user_1", "id": {"open_id": "ou_bot"}, "name": "OpenBot"},
                ],
            },
        },
    })
    assert mention_only is None


def test_webhook_port_bounds_validation() -> None:
    accounts.create("feishu", "pcheck")
    accounts.create("dingtalk", "pcheck")
    for bad_port in (-1, 65536, "not-a-port", True):
        accounts.save_credentials("feishu", "pcheck", {
            "app_id": "cli_p", "app_secret": "sec_p", "webhook_port": bad_port,
        })
        with pytest.raises(ValueError):
            feishu.FeishuChannel("pcheck")
        accounts.save_credentials("dingtalk", "pcheck", {
            "app_key": "ak_p", "app_secret": "as_p", "webhook_port": bad_port,
        })
        with pytest.raises(ValueError):
            dingtalk.DingTalkChannel("pcheck")

    for good_port in (0, 18080, 65535):
        accounts.save_credentials("feishu", "pcheck", {
            "app_id": "cli_p", "app_secret": "sec_p", "webhook_port": good_port,
        })
        assert feishu.FeishuChannel("pcheck").webhook_port == good_port
        accounts.save_credentials("dingtalk", "pcheck", {
            "app_key": "ak_p", "app_secret": "as_p", "webhook_port": good_port,
        })
        assert dingtalk.DingTalkChannel("pcheck").webhook_port == good_port

