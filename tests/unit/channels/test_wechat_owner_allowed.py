"""The WeChat user who scans a bot's QR code can talk to it right away."""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.interfaces.channels.inbound import _access
from openprogram.interfaces.channels import accounts as _accounts
from openprogram.interfaces.channels.implementations import wechat


@pytest.fixture(autouse=True)
def state_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    return state


CREDS = {
    "bot_token": "token",
    "ilink_bot_id": "bot@im.bot",
    "baseurl": "https://example.invalid",
    "ilink_user_id": "owner@im.wechat",
}


def test_the_scanning_owner_is_allowed_and_others_still_pair(monkeypatch) -> None:
    _accounts.create("wechat", "baba")
    monkeypatch.setattr(wechat, "_qr_login", lambda: dict(CREDS))
    assert wechat.login_account("baba") == CREDS
    assert _accounts.load_credentials("wechat", "baba")["bot_token"] == "token"
    assert _access.decide_inbound_sender("wechat", "baba", "owner@im.wechat").allowed
    stranger = _access.decide_inbound_sender("wechat", "baba", "someone@im.wechat")
    assert not stranger.allowed


def test_a_login_without_an_owner_id_allows_no_one(monkeypatch) -> None:
    _accounts.create("wechat", "baba")
    monkeypatch.setattr(wechat, "_qr_login", lambda: {**CREDS, "ilink_user_id": ""})
    wechat.login_account("baba")
    assert not _access.decide_inbound_sender("wechat", "baba", "owner@im.wechat").allowed


def test_qr_login_sleeps_on_unexpected_status_reuses_client_and_times_out(monkeypatch) -> None:
    sleeps: list[float] = []
    created = 0
    closed = 0
    clock = [0.0]

    class _FakeResp:
        def __init__(self, payload: dict) -> None:
            self._payload = payload

        def raise_for_status(self) -> None:
            pass

        def json(self) -> dict:
            return self._payload

    class _FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

        def close(self) -> None:
            nonlocal closed
            closed += 1

        def get(self, url: str, timeout: int = 15):
            if "get_bot_qrcode" in url:
                return _FakeResp({"qrcode": "tok", "qrcode_img_content": "https://example.invalid/qr"})
            return _FakeResp({"status": "mystery"})

    def _make_client(_base: str):
        nonlocal created
        created += 1
        return _FakeClient()

    def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        clock[0] += delay

    monkeypatch.setattr(wechat, "_wechat_client", _make_client)
    monkeypatch.setattr(wechat, "print_qr", lambda _url: True)
    monkeypatch.setattr(wechat.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(wechat.time, "sleep", _fake_sleep)

    assert wechat._qr_login(timeout_s=5.0) is None
    # One client for get_bot_qrcode, one reused client for all status polls.
    assert created == 2 and closed == 2
    assert sleeps and sleeps[0] == 2.0 and sum(sleeps) >= 5.0
