"""Channel.run_forever — crash auto-reconnect with exponential backoff.

Crashing run() gets restarted (backoff doubling to a cap, reset after a
healthy stretch); a clean return is a permanent stop; stop event exits
promptly, including mid-backoff.
"""
from __future__ import annotations

import threading

from openprogram.interfaces.channels import _heartbeats
from openprogram.interfaces.channels.base import Channel


class _Adapter(Channel):
    platform_id = "faketg"
    RESTART_BACKOFF = 0.01
    RESTART_BACKOFF_MAX = 0.04

    def __init__(self, behaviors) -> None:
        super().__init__(account_id="a1")
        self.behaviors = list(behaviors)   # each: "crash" | "clean"
        self.runs = 0

    def run(self, stop: threading.Event) -> None:
        self.runs += 1
        action = self.behaviors.pop(0) if self.behaviors else "clean"
        if action == "crash":
            raise RuntimeError("gateway dropped")
        # "clean": permanent stop (e.g. credentials invalid)


def test_crash_restarts_then_clean_return_stops() -> None:
    ch = _Adapter(["crash", "crash", "clean"])
    stop = threading.Event()
    ch.run_forever(stop)          # returns without hanging
    assert ch.runs == 3


def test_clean_exit_never_restarts() -> None:
    ch = _Adapter(["clean"])
    ch.run_forever(threading.Event())
    assert ch.runs == 1


def test_stop_event_wins_during_backoff() -> None:
    class _CrashForever(_Adapter):
        RESTART_BACKOFF = 30.0    # long enough that only stop can end it

        def run(self, stop: threading.Event) -> None:
            self.runs += 1
            crashed.set()
            raise RuntimeError("down")

    crashed = threading.Event()
    ch = _CrashForever([])
    stop = threading.Event()
    t = threading.Thread(target=ch.run_forever, args=(stop,), daemon=True)
    t.start()
    # A stop before the first run would end the thread without any backoff.
    assert crashed.wait(10)
    stop.set()
    t.join(timeout=20)
    assert not t.is_alive()
    assert ch.runs >= 1


def test_backoff_doubles_and_caps(monkeypatch) -> None:
    waits: list[float] = []

    ch = _Adapter(["crash"] * 5 + ["clean"])
    stop = threading.Event()
    real_wait = stop.wait

    def spy_wait(timeout=None):
        waits.append(timeout)
        return real_wait(0)       # don't actually sleep

    monkeypatch.setattr(stop, "wait", spy_wait)
    # freeze time so the 60s "healthy run" reset never fires
    import openprogram.interfaces.channels.base as base_mod
    monkeypatch.setattr(base_mod.time, "time", lambda: 1000.0)

    ch.run_forever(stop)
    assert waits == [0.01, 0.02, 0.04, 0.04, 0.04]   # doubled, then capped


def test_worker_runs_adapters_via_run_forever() -> None:
    """The worker entry (_safe_run_channel) must call run_forever, not
    bare run — otherwise the reconnect loop is dead code."""
    import inspect
    from openprogram.operations.worker import runner
    src = inspect.getsource(runner._safe_run_channel)
    assert "run_forever(" in src


def test_a_crash_shows_reconnecting_until_the_platform_answers() -> None:
    _heartbeats.clear_stop("faketg", "a1")
    channel = _Adapter(["crash", "clean"])
    channel.run_forever(threading.Event())
    assert _heartbeats.is_retrying("faketg", "a1")
    channel.connected()
    assert not _heartbeats.is_retrying("faketg", "a1")


class _Answer:
    def __init__(self, status: int = 200, data: dict | None = None) -> None:
        self.status_code, self.data = status, data or {}

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            error = RuntimeError(f"HTTP {self.status_code}")
            error.response = self
            raise error

    def json(self) -> dict:
        return self.data


def _wechat_states(answers, monkeypatch, tmp_path) -> list[str]:
    """What the status shows after each of ``answers`` to the WeChat poll."""
    from openprogram.interfaces.channels import accounts
    from openprogram.interfaces.channels.implementations import wechat

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    accounts.create("wechat", "poll")
    accounts.save_credentials("wechat", "poll", {"bot_token": "t", "ilink_bot_id": "b"})
    _heartbeats.clear_stop("wechat", "poll")
    states: list[str] = []
    left = list(answers)

    def shown() -> str:
        return _heartbeats.get_stop("wechat", "poll") or (
            "reconnecting" if _heartbeats.is_retrying("wechat", "poll") else "alive")

    class _Client:
        def post(self, *_args, **_kwargs):
            if len(left) < len(answers):
                states.append(shown())
            if not left:
                stop.set()
                return _Answer()
            answer = left.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        def close(self) -> None:
            pass

    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda timeout=None: stop.is_set())
    monkeypatch.setattr(wechat, "_wechat_client", lambda base: _Client())
    wechat.WechatChannel("poll").run(stop)
    _heartbeats.clear_stop("wechat", "poll")
    return states


def test_wechat_polls_that_fail_show_reconnecting_until_one_works(monkeypatch, tmp_path) -> None:
    down = ConnectionError("offline")
    assert _wechat_states([down, down, _Answer(), down], monkeypatch, tmp_path) == [
        "alive", "reconnecting", "alive", "alive"]


def test_wechat_refusals_show_signed_out_and_the_poll_goes_on(monkeypatch, tmp_path) -> None:
    refused = _Answer(401)
    assert _wechat_states([refused, refused, refused, _Answer()], monkeypatch, tmp_path) == [
        "alive", "reconnecting", "signed_out", "alive"]
