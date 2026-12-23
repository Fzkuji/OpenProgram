"""One process start reads the same under every time zone and language, and an
identity that cannot be read is no sign that the process ended."""
from __future__ import annotations

import os
import subprocess
import sys
import time

import pytest

from openprogram.host._platform import processes
from openprogram.host.processes.store import process_identity


def _lstart(pid, **env):
    return subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, encoding="utf-8",
                          errors="replace", env={**os.environ, **env}, timeout=10).stdout.strip()


@pytest.mark.skipif(os.name != "posix", reason="Windows never recorded the text of ps")
def test_a_start_reads_the_same_in_another_zone_and_language(monkeypatch):
    before = process_identity(os.getpid()), processes.process_start_token(os.getpid())
    try:
        for zone, language in (("America/New_York", "C"), ("Asia/Kathmandu", "zh_CN.UTF-8")):
            monkeypatch.setenv("TZ", zone)
            monkeypatch.setenv("LC_ALL", language)
            time.tzset()
            assert (process_identity(os.getpid()), processes.process_start_token(os.getpid())) == before
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.skipif(sys.platform != "darwin", reason="the text macOS recorded")
def test_text_recorded_by_earlier_versions_still_names_its_process():
    token = processes.process_start_token(os.getpid())
    for zone in ("UTC", "America/New_York", "Asia/Kathmandu", "Pacific/Kiritimati"):
        for language in ("C", "zh_CN.UTF-8", "de_DE.UTF-8"):
            text = _lstart(os.getpid(), TZ=zone, LC_ALL=language)
            assert processes.same_start(text, token), (zone, language, text)
            assert processes.same_start("ps:" + text, token)


def test_text_of_another_start_is_another_process():
    # 1793491200 is Sun Nov  1 00:00:00 2026 UTC.
    token = "darwin:1793491200.250000"
    assert processes.same_start("ps:Sun Nov  1 08:00:00 2026", token)
    assert not processes.same_start("ps:Sun Nov  1 08:03:00 2026", token)
    assert not processes.same_start("ps:Mon Nov  2 00:00:00 2026", token)
    assert not processes.same_start("darwin:1793491200.250001", token)
    assert not processes.same_start("ps:no time in it", token)
    assert not processes.same_start(None, token) and not processes.same_start(token, None)


def test_an_unreadable_start_is_neither_the_same_nor_another():
    def fails(_pid):
        raise subprocess.TimeoutExpired("ps", 3)

    for identify in (fails, lambda pid: None):
        assert processes.process_started_as(os.getpid(), "darwin:1.0", identify) is None
        assert processes.process_started_as(2**22 + 12345, "darwin:1.0", identify) is False
    assert processes.process_started_as(os.getpid(), "a", lambda pid: "b") is False


def test_a_process_windows_refuses_to_read_is_another_accounts(monkeypatch):
    monkeypatch.setattr(processes, "_refused", lambda pid: pid == os.getpid())
    assert processes.process_started_as(os.getpid(), "win:1", lambda pid: None) is False


def test_every_running_process_is_in_the_table():
    rows = {pid: (parent, command) for pid, parent, command in processes.process_table()}
    parent, command = rows[os.getpid()]
    assert parent == os.getppid() and "python" in command.lower()


def test_a_migration_marker_of_this_version_or_the_one_before_is_read(tmp_path):
    import json

    from openprogram.operations.self_update.versions.store import migrating_process

    marker = tmp_path / "v1.migrating"
    token = processes.process_start_token(os.getpid())
    said = {"pid": os.getpid(), "started": None, "start_token": token}
    marker.write_text(json.dumps(said), encoding="utf-8")
    assert migrating_process(marker) == os.getpid()
    marker.write_text(json.dumps({**said, "start_token": "darwin:1.000000"}), encoding="utf-8")
    assert migrating_process(marker) is None, "another process has its pid"
    marker.write_text(json.dumps({"pid": os.getpid(), "started": token}), encoding="utf-8")
    assert migrating_process(marker) == os.getpid(), "as the version before wrote it"
