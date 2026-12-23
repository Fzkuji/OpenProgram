"""What the configuration watcher does each round: nothing until the file changes."""
from __future__ import annotations

import json
import os
import threading
import time

import pytest

from openprogram.operations.worker.config_reloader import ConfigReloader
from openprogram.state.user import config as user_config


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    """Writes ``config.json``, as it is a minute after it was written unless told otherwise."""
    path = tmp_path / "config.json"
    monkeypatch.setattr(user_config, "get_config_path", lambda: path)
    user_config.clear_config_cache()
    ages = iter(range(60, 0, -2))

    def write(document, *, age=None):
        path.write_text(json.dumps(document), encoding="utf-8")
        at = time.time() - (next(ages) if age is None else age)
        os.utime(path, (at, at))

    yield write
    user_config.clear_config_cache()


@pytest.fixture
def reads(monkeypatch):
    """How often the configuration is read."""
    seen: list[int] = []
    read = user_config.read_config
    monkeypatch.setattr(user_config, "read_config", lambda: (seen.append(1), read())[1])
    return seen


def test_a_round_reads_and_tells_nothing_while_the_file_is_the_same(config_file, reads):
    config_file({"spend": {"global_cap_usd": 1}})
    told: list[tuple] = []
    reloader = ConfigReloader()
    reloader.register_hook("hook", lambda cfg, changed: told.append((cfg["spend"]["global_cap_usd"], changed)))

    assert reloader.check().changed_keys == ("spend",)
    for _ in range(5):
        assert reloader.check() is None
    assert len(reads) == 1 and told == [(1, ("spend",))]

    config_file({"spend": {"global_cap_usd": 2}})  # the same size
    assert reloader.check().changed_keys == ("spend.global_cap_usd",)
    assert reloader.check() is None
    assert told[1:] == [(2, ("spend.global_cap_usd",))]


def test_a_file_written_just_now_is_read_again(config_file, reads):
    """Another write in the same instant may leave its time and size as they are."""
    config_file({"a": 1}, age=0)
    reloader = ConfigReloader()
    reloader.check()
    reloader.check()
    assert len(reads) == 2


def test_a_missing_file_costs_no_read_until_it_is_there(config_file, reads):
    reloader = ConfigReloader()
    reloader.check()
    assert reloader.check() is None and len(reads) == 1
    config_file({"a": 1})
    assert reloader.check().changed_keys == ("a",)


def test_a_hook_that_comes_later_is_told_at_the_next_round(config_file):
    """The server registers its own after the watcher has started."""
    config_file({"rate_limit": {"rpm": 5}})
    reloader = ConfigReloader()
    reloader.check()
    told: list[dict] = []
    reloader.register_hook("late", lambda cfg, changed: told.append(cfg))
    reloader.check()
    assert told == [{"rate_limit": {"rpm": 5}}]
    assert reloader.check() is None


def test_a_hook_that_failed_is_tried_again(config_file):
    config_file({"a": 1})
    attempts: list[int] = []

    def fails_once(cfg, changed):
        attempts.append(1)
        if len(attempts) == 1:
            raise OSError("not yet")

    reloader = ConfigReloader()
    reloader.register_hook("hook", fails_once)
    assert reloader.check().errors
    assert not reloader.check().errors
    assert reloader.check() is None and len(attempts) == 2


def test_the_file_applies_again_after_an_override(config_file):
    config_file({"a": 1})
    told: list[dict] = []
    reloader = ConfigReloader()
    reloader.register_hook("hook", lambda cfg, changed: told.append(cfg))
    reloader.check()
    reloader.reload(override_config={"a": 2})
    reloader.check()
    assert told == [{"a": 1}, {"a": 2}, {"a": 1}]


def test_a_hook_that_changes_its_copy_changes_nobody_elses(config_file):
    config_file({"a": {"b": 1}})
    told: list[dict] = []
    reloader = ConfigReloader()
    reloader.register_hook("careless", lambda cfg, changed: cfg["a"].clear())
    reloader.register_hook("next", lambda cfg, changed: told.append(cfg))
    reloader.reload()
    assert told == [{"a": {"b": 1}}]
    assert reloader.reload().changed_keys == ()


def test_the_watcher_sleeps_until_the_configuration_is_written(config_file, monkeypatch):
    from openprogram.host._platform import changes
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_config_path", user_config.get_config_path)
    monkeypatch.setattr(changes, "file_events_available", lambda: True)
    config_file({"spend": {"global_cap_usd": 1}})
    looked, told = threading.Event(), threading.Event()
    reloader = ConfigReloader()
    reloader.register_hook("hook", lambda cfg, _changed: cfg["spend"]["global_cap_usd"] == 2 and told.set())
    reloader.check()
    check = reloader.check
    monkeypatch.setattr(reloader, "check", lambda: (looked.set(), check())[1])
    reloader.start_watcher(interval_s=0.05)
    try:
        assert not looked.wait(0.4), "nothing was written, so nothing is looked at"
        written = time.monotonic()
        user_config.update_config(lambda cfg: cfg["spend"].update(global_cap_usd=2))
        assert told.wait(5) and time.monotonic() - written < 0.2
    finally:
        reloader.stop_watcher()
