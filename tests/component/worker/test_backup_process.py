"""A backup is made by a process of its own, which never outlives the Worker."""
from __future__ import annotations

import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from openprogram.host._platform.processes import process_alive
from openprogram.operations import backup, backup_requests
from openprogram.operations.utility_host import service
from openprogram.operations.utility_host.jobs import JOBS


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "home"
    state = home / ".openprogram"
    (state / "programs").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    (state / "programs" / "a.txt").write_text("a", encoding="utf-8")
    return state


@pytest.fixture
def children(monkeypatch) -> list:
    """The processes started here; the hosts a stop of the Worker would end are this test's own."""
    monkeypatch.setenv(service.SWITCH, "on")
    monkeypatch.setattr(service, "bulk", service.UtilityHost("bulk"))
    monkeypatch.setattr(service, "follow", service._Follow())
    started, start = [], service._Child.__init__

    def counted(self, *args):
        start(self, *args)
        started.append(self.process)

    monkeypatch.setattr(service._Child, "__init__", counted)
    return started


def _until(condition, seconds=30.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def _files_left(state: Path) -> list[str]:
    return [path.name for path in (state / "backups").iterdir() if path.name.startswith(".")]


def _begin(state: Path) -> tuple[threading.Thread, list]:
    """Start a backup large enough to be ended in the middle, and wait until it writes."""
    (state / "programs" / "large.bin").write_bytes(os.urandom(1024 * 1024) * 200)
    ended: list = []

    def make() -> None:
        try:
            ended.append(backup_requests.create(label="auto"))
        except backup_requests.BackupError as exc:
            ended.append(exc.code)

    thread = threading.Thread(target=make)
    thread.start()
    assert _until(lambda: ((backup_requests.running() or {}).get("done") or 0) > 0), ended
    return thread, ended


def test_the_worker_does_not_read_the_profile_itself(state, children, monkeypatch):
    def never(*_args, **_options):
        raise AssertionError("made in the Worker")

    monkeypatch.setattr(backup, "create_backup", never)
    made = backup_requests.create()
    assert (state / "backups" / made["name"]).stat().st_size == made["size"]
    assert len(children) == 1 and children[0].pid != os.getpid()
    assert not process_alive(children[0].pid), "it ends with the backup"
    assert backup_requests.last_backup()["name"] == made["name"]


@pytest.mark.skipif(os.name != "nt", reason="only Windows gives a process a console window")
def test_the_process_opens_no_window(state, children, monkeypatch):
    flags = []

    class Seen(subprocess.Popen):
        def __init__(self, *args, creationflags=0, **options):
            flags.append(creationflags)
            super().__init__(*args, creationflags=creationflags, **options)

    monkeypatch.setattr(subprocess, "Popen", Seen)
    backup_requests.create()
    assert len(flags) == 1 and flags[0] & subprocess.CREATE_NO_WINDOW


def test_a_cancelled_backup_ends_its_process_and_leaves_nothing(state, children):
    thread, ended = _begin(state)
    assert backup_requests.cancel() is True
    thread.join(20)
    assert ended == ["cancelled"] and backup_requests.running() is None
    assert not process_alive(children[0].pid)
    assert _files_left(state) == [] and backup_requests.list_backups() == []


def test_the_end_of_the_worker_ends_the_backup(state, children):
    thread, ended = _begin(state)
    began = time.monotonic()
    service.stop()
    assert time.monotonic() - began < 5 and not process_alive(children[0].pid)
    thread.join(20)
    assert ended == ["interrupted"] and backup_requests.last_backup()["code"] == "interrupted"
    assert _files_left(state) == []
    with pytest.raises(backup_requests.BackupError, match="stopped"):
        backup_requests.create()
    assert len(children) == 1, "none is started once the Worker stops"


def test_the_failure_in_the_process_arrives_with_its_reason(state, children):
    with backup._restore_state_lock(state):
        with pytest.raises(backup_requests.BackupError) as refused:
            backup_requests.create()
    assert refused.value.code == "busy" and backup_requests.last_backup() is None
    (state / "backups").write_text("no folder", encoding="utf-8")
    with pytest.raises(backup_requests.BackupError) as gone:
        backup_requests.create()
    assert gone.value.code == "folder_missing" and str(state / "backups") in str(gone.value)


def test_no_other_job_waits_behind_a_backup():
    process = JOBS["backup.make"].process
    assert [name for name, job in JOBS.items() if job.process == process] == ["backup.make"]
