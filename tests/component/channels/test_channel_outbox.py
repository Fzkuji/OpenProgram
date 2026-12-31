"""A message whose platform cannot be reached waits and goes out later, in
order and once; one that cannot be delivered at all is shown in the App."""
from __future__ import annotations

import threading
import time

import pytest

from openprogram.interfaces.channels import _heartbeats, accounts
from openprogram.interfaces.channels.delivery import _outbox, _transport
from openprogram.interfaces.channels.delivery._transport import SendResult

CHAT = ("telegram", "bot", "42")
OFFLINE = SendResult.fail("network", "ConnectError", retryable=True, connect_failed=True)


@pytest.fixture
def platform(tmp_path, monkeypatch):
    """A Telegram account whose posts and edits answer ``platform.result``."""
    from openprogram.runtime import events

    class Platform:
        result: SendResult = SendResult.success("m")
        posted: list[str] = []
        edited: list[tuple[str, str]] = []
        files: list[str] = []
        frames: list[dict] = []

        def send(self, record, value) -> SendResult:
            if self.result.ok:
                record.append(value)
            return self.result

    world = Platform()
    world.posted, world.edited, world.files, world.frames = [], [], [], []
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    accounts.create("telegram", "bot")
    _heartbeats.clear_stop("telegram", "bot")
    monkeypatch.setattr(_transport, "_CONNECT_RETRY_ATTEMPTS", 1)
    monkeypatch.setattr(_transport, "_RETRY_ATTEMPTS", 1)
    monkeypatch.setitem(_transport._POSTERS, "telegram",
                        lambda account, target, text, **_: world.send(world.posted, text))
    monkeypatch.setitem(_transport._PATCHERS, "telegram",
                        lambda account, target, message, text: world.send(world.edited, (message, text)))
    monkeypatch.setitem(_transport._FILE_POSTERS, "telegram",
                        lambda account, target, path, caption, **_: world.send(world.files, path.name))
    monkeypatch.setattr(events, "emit_ws_frame", lambda frame: world.frames.append(frame["data"]))
    return world


def _again() -> bool:
    return _outbox.send_waiting(threading.Event())


def test_what_could_not_be_sent_goes_out_later_in_its_order(platform, tmp_path) -> None:
    platform.result = OFFLINE
    assert _outbox.deliver(*CHAT, "first").kept
    document = tmp_path / "report.txt"
    document.write_text("x")
    assert _outbox.deliver_file(*CHAT, str(document), "report.txt").kept
    assert _again() is True
    assert _outbox.state("telegram", "bot") == {"waiting": 2, "undelivered": None}

    # The platform is back, but what came earlier goes first.
    platform.result = SendResult.success("m")
    assert _outbox.deliver(*CHAT, "last").kept
    assert platform.posted == []
    assert _again() is False
    assert (platform.posted, platform.files) == (["first", "last"], ["report.txt"])
    assert _again() is False and platform.posted == ["first", "last"]
    assert platform.frames == []


def test_a_placeholder_is_replaced_when_the_platform_is_back(platform) -> None:
    platform.result = OFFLINE
    assert _outbox.deliver(*CHAT, "the answer", replaces="m1").kept
    platform.result = SendResult.success("m1")
    _again()
    assert platform.edited == [("m1", "the answer")] and platform.posted == []


def test_only_the_part_the_platform_lacks_is_sent_again(platform, monkeypatch) -> None:
    results = [SendResult.success("m"), OFFLINE]
    sent: list[str] = []

    def post(account, target, text, **_):
        result = results.pop(0) if results else SendResult.success("m")
        if result.ok:
            sent.append(text)
        return result

    monkeypatch.setitem(_transport._POSTERS, "telegram", post)
    pieces = [letter * 3900 for letter in "abc"]
    assert _outbox.deliver(*CHAT, "\n".join(pieces)).kept
    _again()
    assert sent == pieces


@pytest.mark.parametrize("result", [
    SendResult.fail("auth", "HTTP 401"),
    # The request went out: it may have arrived, so it is not repeated.
    SendResult.fail("network", "ReadTimeout", retryable=True),
])
def test_a_final_failure_is_not_kept_and_shows_until_a_message_goes_out(platform, result) -> None:
    platform.result = result
    assert not _outbox.deliver(*CHAT, "hi").ok
    state = _outbox.state("telegram", "bot")
    assert state["waiting"] == 0 and state["undelivered"]["error_kind"] == result.error_kind
    platform.result = SendResult.success("m")
    assert _outbox.deliver(*CHAT, "hi").ok
    assert _outbox.state("telegram", "bot")["undelivered"] is None


def test_what_waited_too_long_is_reported_once(platform, monkeypatch) -> None:
    platform.result = OFFLINE
    for text in ("one", "two"):
        _outbox.deliver(*CHAT, text)
    platform.result = SendResult.success("m")
    now = time.time()
    monkeypatch.setattr(_outbox.time, "time", lambda: now + _outbox.MAX_AGE_SECONDS + 1)
    assert _again() is False
    assert platform.posted == []
    assert [(frame["type"], frame["error_kind"]) for frame in platform.frames] == [
        ("channel_delivery_failed", "expired")]


def test_a_signed_out_account_keeps_its_messages(platform) -> None:
    platform.result = OFFLINE
    _outbox.deliver(*CHAT, "hi")
    _heartbeats.record_stop("telegram", "bot", _heartbeats.STOP_SIGNED_OUT)
    platform.result = SendResult.success("m")
    assert _again() is True and platform.posted == []
    _heartbeats.clear_stop("telegram", "bot")
    assert _again() is False and platform.posted == ["hi"]


def test_a_removed_account_keeps_nothing(platform) -> None:
    accounts.delete("telegram", "bot")
    platform.result = OFFLINE
    assert not _outbox.deliver(*CHAT, "hi").ok
    assert not accounts.account_meta_path("telegram", "bot").parent.exists()


def test_the_worker_sends_as_soon_as_the_platform_answers(platform, monkeypatch) -> None:
    from openprogram.interfaces.channels.base import Channel

    class Adapter(Channel):
        platform_id = "telegram"

        def run(self, stop) -> None:
            """Never started here."""

    monkeypatch.setattr(_outbox, "RETRY_FIRST_SECONDS", 3600.0)
    monkeypatch.setattr(_outbox, "RETRY_MAX_SECONDS", 3600.0)
    monkeypatch.setattr(_outbox, "POLL_SECONDS", 3600.0)
    tried = threading.Event()
    sent = threading.Event()
    result = {"value": OFFLINE}

    def post(account, target, text, **_):
        (sent if result["value"].ok else tried).set()
        return result["value"]

    monkeypatch.setitem(_transport._POSTERS, "telegram", post)
    adapter = Adapter("bot")
    adapter.disconnected()
    _outbox.deliver(*CHAT, "hi")
    tried.clear()
    stop = threading.Event()
    thread = _outbox.serve(stop)
    try:
        assert tried.wait(10)
        result["value"] = SendResult.success("m")
        adapter.connected()
        assert sent.wait(10)
    finally:
        stop.set()
        _outbox.changes.signal(_outbox.TOPIC)
        thread.join(10)
    assert not thread.is_alive()
