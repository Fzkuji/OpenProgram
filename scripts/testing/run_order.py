"""Pytest plugin: which slow tests run, and in what order the processes take the files.

``--slow-only-in=FILE,FILE`` leaves out the tests marked ``slow`` everywhere else, so that one
run holds the changed test files, which run whole, and all others.

``--run-order=FILE`` names a JSON file with ``soon`` and ``first`` (test files) and ``seconds``
(what files took before). pytest-xdist's ``worksteal`` hands every process an equal number of
tests in alphabetical order; a file of two minutes then may be the last one to start, and the
others wait for it. Here every process gets files of about the same total time and begins with
those of ``first``. Within that the order stays alphabetical: what a test leaves in its
process then meets the same tests as in a run without this file. A process that has finished
still takes over what waits last at another.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

#: For a file that no run has measured.
UNKNOWN_SECONDS = 1.0


def shares(files: dict[str, int], processes: int, order: dict) -> list[list[str]]:
    """The files each process begins with, in the order it runs them; every file once."""
    soon, first, seconds = set(order.get("soon", ())), set(order.get("first", ())), order.get("seconds", {})
    given: list[list[str]] = [[] for _ in range(processes)]
    load = [0.0] * processes
    takes = {file: seconds.get(file, UNKNOWN_SECONDS) for file in files}
    stage = {file: 0 if file in soon else 1 if file in first else 2 for file in files}
    for file in sorted(files, key=lambda file: (stage[file], -takes[file], file)):
        least = load.index(min(load))
        given[least].append(file)
        load[least] += takes[file]
    return [sorted(own, key=lambda file: (stage[file], file)) for own in given]


def pytest_addoption(parser) -> None:
    group = parser.getgroup("run order")
    group.addoption("--slow-only-in", metavar="FILES", default=None, help="leave out slow tests, except in these test files")
    group.addoption("--run-order", metavar="FILE", default=None, help="JSON: what runs first, and how long files take")


def pytest_collection_modifyitems(config, items) -> None:
    if (whole := config.getoption("--slow-only-in")) is None:
        return
    kept, left = [], []
    for item in items:
        slow = item.get_closest_marker("slow") and item.nodeid.partition("::")[0] not in whole.split(",")
        (left if slow else kept).append(item)
    if left:
        config.hook.pytest_deselected(items=left)
        items[:] = kept


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    if config.getoption("--run-order") is None or config.getvalue("dist") != "worksteal":
        return None
    from xdist.scheduler import WorkStealingScheduling

    order = json.loads(Path(config.getoption("--run-order")).read_text(encoding="utf-8"))

    class LongestFirst(WorkStealingScheduling):
        handed_out = False

        def check_schedule(self) -> None:
            if not self.handed_out and self.collection:
                self.handed_out = True
                files: dict[str, list[int]] = {}
                for index in self.pending:
                    files.setdefault(self.collection[index].partition("::")[0], []).append(index)
                for node, names in zip(self.nodes, shares({name: len(found) for name, found in files.items()},
                                                          len(self.nodes), order)):
                    tests = [index for name in names for index in files[name]]
                    taken = set(tests)
                    self.pending[:] = tests + [index for index in self.pending if index not in taken]
                    self._send_tests(node, len(tests))
            super().check_schedule()

    return LongestFirst(config, log)
