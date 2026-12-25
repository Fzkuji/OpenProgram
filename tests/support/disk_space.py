"""Remove what ended tests wrote, and keep room on the disk in memory.

pytest keeps the folder of every test of its last three runs, 10 GB and more
for one run of this suite. Here the folder of a test that passed is removed
when :data:`STILL_IN_USE` more tests have ended in the process, or at its end.
The last ones wait, because a thread of such a test may still write. The folder
of a failed test stays, and pytest removes it after three more runs.
:func:`remove_folders_of_ended_runs` takes away what a run left that was killed.

``scripts/testing/memory_disk.py`` names the ordinary temporary folder in the
environment when the run writes to a disk in memory, which goes with the run. A
full one would fail tests that are right, and the gate would find the same
failures again when it repeats them there. When little is free, each process
first removes the folders of the ended tests, also of those that failed. If that
is not enough, what the next tests write goes to the ordinary folder. This
process's home and the folders of a running file's fixtures stay where they are,
which is what the reserve is for.

A test marked ``much_disk`` writes to the ordinary folder from the start.
"""
from __future__ import annotations

from collections import deque
import contextlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import uuid

import pytest
from _pytest.pathlib import rm_rf
from _pytest.tmpdir import tmppath_result_key

ORDINARY = "OPENPROGRAM_TEST_ORDINARY_TMPDIR"
STILL_IN_USE = 20
_ended: deque[tuple[Path, bool]] = deque()  # the folder of an ended test, and whether the test passed
_away: dict = {}     # the test that writes to the ordinary folder now, and what it was before


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item) -> None:
    ordinary = os.environ.get(ORDINARY)
    if not ordinary:
        return
    from scripts.testing.memory_disk import LEFT_MARK, nearly_full

    disk = os.environ["TMPDIR"]
    if item.get_closest_marker("much_disk"):
        _away[item] = disk, ordinary, item.config._tmp_path_factory._basetemp
        _move(item.config, disk, ordinary)
        return
    if not nearly_full(disk):
        return
    while len(_ended) > STILL_IN_USE:
        shutil.rmtree(_ended.popleft()[0], ignore_errors=True)
    if nearly_full(disk):
        _move(item.config, disk, ordinary)
        (Path(disk) / LEFT_MARK).touch()


@pytest.hookimpl(trylast=True)
def pytest_runtest_logfinish(nodeid) -> None:
    for item in [item for item in _away if item.nodeid == nodeid]:
        disk, ordinary, base = _away.pop(item)
        os.environ.update({"TMPDIR": disk, ORDINARY: ordinary})
        tempfile.tempdir = None
        item.config._tmp_path_factory._basetemp = base


@pytest.hookimpl(wrapper=True)
def pytest_runtest_teardown(item):
    # Read before the fixtures end, since that forgets the result, and used after, since until then ``os.open``
    # and others can be the replacement of the test.
    folder = getattr(item, "funcargs", {}).get("tmp_path")
    passed = item.stash.get(tmppath_result_key, {}).get("call", True)
    try:
        return (yield)
    except BaseException:
        passed = False
        raise
    finally:
        if folder is not None:
            _ended.append((folder, passed))
        # A disk in memory goes with the run, so nothing is removed there before it is nearly full.
        if ORDINARY not in os.environ:
            _remove_passed(STILL_IN_USE)


def pytest_sessionfinish() -> None:
    if ORDINARY not in os.environ:
        _remove_passed(0)


def _remove_passed(but: int) -> None:
    while len(_ended) > but:
        folder, passed = _ended.popleft()
        if passed and folder.exists():
            # Also what a test made read-only. A file that a store of this process has open stays on Windows, with
            # its folder: that must not fail a test, or a run, that passed.
            with contextlib.suppress(PermissionError):
                rm_rf(folder)


def _move(config, disk: str, ordinary: str) -> None:
    del os.environ[ORDINARY]  # once per process, and not for the tests it starts
    os.environ["TMPDIR"] = ordinary
    tempfile.tempdir = None
    # tmp_path is made below one base folder, chosen anew here; pytest keeps those of its last three runs.
    factory = config._tmp_path_factory
    if factory.getbasetemp().is_relative_to(disk):
        factory._given_basetemp = factory._basetemp = None


def remove_folders_of_ended_runs(folder: Path) -> None:
    """Remove what killed runs left below the temporary ``folder``.

    pytest writes the number of its process into ``.lock`` of the run's folder and
    removes that file when it exits by itself. For a run that was killed it waits
    three days. Here such a folder goes when its process is gone. Another process
    does the work, since one folder can hold gigabytes.
    """
    away = list(folder.glob("pytest-of-*/ended-*"))  # of a removal that was cut off
    for lock in folder.glob("pytest-of-*/pytest-*/.lock"):
        try:
            process, written = int(lock.read_text(encoding="ascii")), lock.stat().st_mtime
        except (OSError, ValueError):
            continue    # it ends just now, or its process has not written the number yet
        if not _runs_since(process, written):
            target = lock.parent.with_name(f"ended-{uuid.uuid4()}")
            try:
                lock.parent.rename(target)  # the next run may take the number again
            except OSError:
                continue
            away.append(target)
    if away:
        # rm alone leaves what lies in a folder without write permission.
        remove = 'find "$@" -type d ! -perm -u=rwx -exec chmod u+rwx {} \\; ; rm -rf "$@"'
        subprocess.Popen(["/bin/sh", "-c", remove, "sh", *map(str, away)], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _runs_since(process: int, moment: float) -> bool:
    """Whether the process with this number ran at ``moment`` and still does: numbers are given out again."""
    try:
        os.kill(process, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    told = subprocess.run(["ps", "-o", "etime=", "-p", str(process)], capture_output=True, text=True).stdout.strip()
    if not told:
        return False
    days, _, clock = told.rpartition("-")
    seconds = 0
    for part in clock.split(":"):
        seconds = seconds * 60 + int(part)
    return time.time() - seconds - int(days or 0) * 86400 <= moment + 2  # ps tells whole seconds
