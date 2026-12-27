"""Pytest plugin: what a run found, written line by line while it goes on.

``affected_tests.py`` loads it for a measured run and names the file in
``OPENPROGRAM_TEST_RECORD``; without the variable it does nothing. Each line is JSON:

* ``{"failing": id, "before": [ids]}`` as soon as a test fails, with the tests that ran just
  before it in the same process;
* ``{"file": path, "seconds": s, "tests": n, "started": n, "failed": n, "skipped": n}`` when the
  last test of a file has ended. A run that is stopped has proved these files.

Quiet output with several workers shows an ``F`` and names nothing until the last test
ended, so a failure is printed as well.
"""
from __future__ import annotations

from collections import Counter
import json
import os
from pathlib import Path

import pytest

#: How far back ``before`` goes: what a test left behind shows in those that follow it, and
#: running them again costs what they took.
BEFORE_SECONDS, BEFORE_TESTS = 30.0, 200


class _Record:
    def __init__(self, target: Path) -> None:
        self.target = target
        self.files: dict[str, dict[str, float]] = {}
        self.left: Counter[str] = Counter()  # tests of each file that have not ended
        self.ran: dict[object, list[list]] = {}  # process -> [[test, seconds]], in the order they ran
        self.named: set[str] = set()
        self.terminal = None

    def _write(self, line: dict) -> None:
        # In one piece, at the end: affected_tests.py writes into the same file.
        with self.target.open("ab", buffering=0) as stream:
            stream.write(json.dumps(line).encode() + b"\n")

    def pytest_sessionstart(self, session) -> None:
        self.terminal = session.config.pluginmanager.get_plugin("terminalreporter")

    def pytest_collection_finish(self, session) -> None:
        self._count(item.nodeid for item in session.items)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, ids) -> None:
        self._count(ids)

    def _count(self, ids) -> None:
        # A collection may describe one new file, all files again, or only
        # the part another process is taking over. The first count is whole.
        for file, count in Counter(name.partition("::")[0] for name in ids).items():
            self.left.setdefault(file, count)

    def pytest_runtest_logreport(self, report) -> None:
        file = report.nodeid.partition("::")[0]
        seen = self.files.setdefault(file, dict.fromkeys(("seconds", "tests", "started", "failed", "skipped"), 0))
        seen["seconds"] += report.duration
        seen["tests"] += report.when == "call"
        seen["started"] += report.when == "setup"
        seen["failed"] += report.failed
        seen["skipped"] += report.skipped and not hasattr(report, "wasxfail")
        ran = self.ran.setdefault(getattr(report, "node", None), [])
        if not ran or ran[-1][0] != report.nodeid:
            ran.append([report.nodeid, 0.0])
        ran[-1][1] += report.duration
        self._name(report, ran)
        # pytest-xdist reports a test that ended its process once, and not as one of the three steps.
        if report.when not in ("setup", "call"):
            self.left[file] -= 1
            if not self.left[file]:
                self._write({"file": file, **seen, "seconds": round(seen["seconds"], 2)})

    def pytest_collectreport(self, report) -> None:
        self._name(report, [])

    def _name(self, report, ran: list[list]) -> None:
        if not report.failed or report.nodeid in self.named:
            return
        self.named.add(report.nodeid)
        before: list[str] = []
        seconds = 0.0
        for name, took in reversed(ran[:-1][-BEFORE_TESTS:]):
            seconds += took
            if seconds > BEFORE_SECONDS:
                break
            before.insert(0, name)
        self._write({"failing": report.nodeid, "before": before})
        if self.terminal is not None:
            # Not in the form of the summary, which is what the gate reads.
            # The full traceback is printed after the suite finishes. Give
            # the developer the location and first line while it is running.
            detail = ""
            if crash := getattr(report.longrepr, "reprcrash", None):
                first = str(crash.message).partition("\n")[0][:180]
                detail = f"  {crash.path}:{crash.lineno}  {first}"
            self.terminal.write_line(f"\nfailing now: {report.nodeid}{detail}")


def pytest_configure(config) -> None:
    target = os.environ.get("OPENPROGRAM_TEST_RECORD")
    # The controller hears of every test; a worker would write only its own.
    if target and not hasattr(config, "workerinput"):
        os.environ.pop("OPENPROGRAM_TEST_RECORD")  # a pytest that a test starts is not this run
        config.pluginmanager.register(_Record(Path(target)))
