"""The Codex app's watcher runs while a Codex is connected and sleeps until something is written or ends."""
from __future__ import annotations

import threading
import time

import pytest

from openprogram.host._platform import changes
from openprogram.models.gateway import stash
from openprogram.models.gateway.agents import lifecycle
from openprogram.models.gateway.codex import app as codex_app, projects


@pytest.fixture
def codex(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    home.mkdir()
    (home / "config.toml").write_text("")
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(codex_app, "_watch", codex_app._Watch())
    monkeypatch.setattr(codex_app, "_watching", {})
    monkeypatch.setattr(codex_app, "_port_at", {})
    monkeypatch.setattr(codex_app.atexit, "register", lambda *_a: None)
    monkeypatch.setattr(projects, "_state", {"last": None, "open": None, "tried": 0.0, "owner": "", "short": False})
    # Files are announced by the test: no thread receives events here.
    monkeypatch.setattr(changes, "file_events_available", lambda: True)
    monkeypatch.setattr(codex_app, "app_open", lambda: (False, True))
    monkeypatch.setattr(codex_app, "app_servers", lambda _home: [])
    monkeypatch.setattr(lifecycle, "KEEP_EVERY", 0.05)
    yield home
    stash.forget("codex")
    changes.signal(codex_app.TOPIC)
    until(lambda: not watchers())


def until(done, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not done():
        assert time.monotonic() < deadline
        time.sleep(0.01)


def watchers():
    return [t for t in threading.enumerate() if t.name == "codex-app-watch"]


def connect():
    stash.put("codex", {"files": {}, "values": {}})


@pytest.fixture
def looks(monkeypatch):
    seen = []
    step = codex_app.step
    monkeypatch.setattr(codex_app, "step", lambda home, **how: (seen.append(time.monotonic()), step(home, **how))[1])
    return seen


@pytest.fixture
def keeper():
    stop = threading.Event()
    threads = []

    def start():
        threads.append(threading.Thread(target=lifecycle.keep_running, args=(stop,), daemon=True))
        threads[0].start()

    yield start
    stop.set()
    lifecycle.wake_keeper()
    for thread in threads:
        thread.join(5)
        assert not thread.is_alive()


def test_no_watcher_and_no_round_of_the_keeper_without_a_connected_agent(codex, keeper, monkeypatch):
    rounds = []
    keep_once = lifecycle.keep_once
    monkeypatch.setattr(lifecycle, "keep_once", lambda: (rounds.append(1), keep_once())[1])
    keeper()
    until(lambda: rounds)
    time.sleep(0.5)
    assert len(rounds) == 1 and watchers() == []

    connect()  # wakes the keeper, whose round starts the watcher
    until(watchers)
    stash.forget("codex")
    changes.signal(codex_app.TOPIC)
    until(lambda: not watchers())


def test_the_watcher_sleeps_and_ends_the_app_servers_once_the_config_changed(codex, looks, monkeypatch):
    """Magpie looks every three seconds; a notice of the written file does the same at once."""
    connect()
    codex_app.ensure_watching(codex)
    until(lambda: looks)
    time.sleep(0.5)
    assert len(looks) == 1

    ended = []
    monkeypatch.setattr(codex_app, "EVERY", 0.05)
    monkeypatch.setattr(codex_app, "IDLE", 0.0)
    monkeypatch.setattr(codex_app, "app_servers", lambda _home: [101] if not ended else [102])
    monkeypatch.setattr(codex_app, "servers_since", lambda _pids: 0.0)
    monkeypatch.setattr(codex_app, "end_server", ended.append)
    monkeypatch.setattr(codex_app, "app_crashed", lambda _since: (None, True))
    monkeypatch.setattr(codex_app, "CRASH_WAIT", 0.2)
    written = time.monotonic()
    (codex / "config.toml").write_text('model_provider = "elsewhere"\n')
    changes.signal(codex_app.TOPIC)
    until(lambda: ended)
    assert ended == [101] and time.monotonic() - written < 5
    until(lambda: not codex_app._unsettled())
    time.sleep(0.2)
    settled = len(looks)
    time.sleep(0.4)
    assert len(looks) == settled, "nothing is waited for, so nothing is looked at"


def test_a_disconnect_is_carried_out_before_the_watcher_ends(codex, monkeypatch):
    ended = []
    monkeypatch.setattr(codex_app, "EVERY", 0.05)
    monkeypatch.setattr(codex_app, "IDLE", 0.0)
    monkeypatch.setattr(codex_app, "app_servers", lambda _home: [101] if not ended else [102])
    monkeypatch.setattr(codex_app, "servers_since", lambda _pids: 0.0)
    monkeypatch.setattr(codex_app, "end_server", ended.append)
    monkeypatch.setattr(codex_app, "app_crashed", lambda _since: (None, True))
    monkeypatch.setattr(codex_app, "CRASH_WAIT", 0.1)
    codex_app.note_change(codex)  # no Codex is connected any more
    until(lambda: ended)
    until(lambda: not watchers())


def test_an_open_app_is_asked_for_once_and_shared_as_it_ends(codex, monkeypatch):
    asked, shared, watched = [], [], []
    open_ = [True]
    monkeypatch.setattr(codex_app, "app_open", lambda: (asked.append(1), (open_[0], True))[1])
    monkeypatch.setattr(codex_app, "app_servers", lambda _home: [101])
    monkeypatch.setattr(codex_app, "_tell_when_ended", lambda pids: bool(watched.append(list(pids))) or True)
    monkeypatch.setattr(projects, "EVERY", 0.05)
    monkeypatch.setattr(projects, "share", lambda home: shared.append(home) or 0)
    projects.state_path(codex).write_text("{}")
    connect()
    codex_app.ensure_watching(codex)
    until(lambda: watched)
    time.sleep(0.4)
    assert (len(asked), shared) == (1, [])
    open_[0] = False
    changes.signal(codex_app.TOPIC, codex_app._ENDED)
    until(lambda: shared)
    assert len(asked) == 2


def test_rollouts_stay_portable_while_no_codex_is_connected(codex, monkeypatch):
    written = []
    monkeypatch.setattr(codex_app, "leave", written.append)
    on_gateway = [False]
    monkeypatch.setattr(codex_app, "routed", lambda _home: on_gateway[0])
    assert codex_app.keep_portable(codex, 1000.0) == 1000.0 + codex_app.PORT_AFTER
    assert written == []
    assert codex_app.keep_portable(codex, 1120.0) == 1120.0 + codex_app.PORT_EVERY
    codex_app.keep_portable(codex, 1500.0)
    assert written == [codex]
    on_gateway[0] = True
    codex_app.keep_portable(codex, 1800.0)
    assert written == [codex]
