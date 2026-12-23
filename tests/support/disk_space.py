"""Keep room on the disk in memory that the tests write to, or move them off it.

``scripts/testing/memory_disk.py`` names the ordinary temporary folder in the
environment. In a run without such a disk the variable is missing and nothing
here does anything. A full disk would fail tests that are right, and the gate
would find the same failures again when it repeats them there.

When little is free, each process first removes the folders of tests that ended
a while ago; pytest keeps them all, and the disk goes with the run anyway. The
last ones stay, because a thread of such a test may still write. If that is not
enough, what the next tests write goes to the ordinary folder. This process's
home and the folders of a running file's fixtures stay where they are, which is
what the reserve is for.

A test marked ``much_disk`` writes to the ordinary folder from the start.
"""
from __future__ import annotations

from collections import deque
import os
from pathlib import Path
import shutil
import tempfile

import pytest

ORDINARY = "OPENPROGRAM_TEST_ORDINARY_TMPDIR"
STILL_IN_USE = 20
_ended: deque[Path] = deque()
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
        shutil.rmtree(_ended.popleft(), ignore_errors=True)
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


def pytest_runtest_teardown(item) -> None:
    folder = getattr(item, "funcargs", {}).get("tmp_path")
    if folder is not None and ORDINARY in os.environ:
        _ended.append(folder)


def _move(config, disk: str, ordinary: str) -> None:
    del os.environ[ORDINARY]  # once per process, and not for the tests it starts
    os.environ["TMPDIR"] = ordinary
    tempfile.tempdir = None
    # tmp_path is made below one base folder, chosen anew here; pytest keeps those of its last three runs.
    factory = config._tmp_path_factory
    if factory.getbasetemp().is_relative_to(disk):
        factory._given_basetemp = factory._basetemp = None
