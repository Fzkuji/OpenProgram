"""Pytest plugin: seconds per test file, and each failure as soon as it happens.

``affected_tests.py --report`` loads it. Quiet output with several workers
shows an ``F`` and names nothing until the last test ended, half an hour later
in a large run. With ``OPENPROGRAM_TEST_RECORD`` unset it does nothing.
"""
from __future__ import annotations

import json
import os
from pathlib import Path


class _Record:
    def __init__(self, target: Path) -> None:
        self.target = target
        self.files: dict[str, list[float]] = {}  # path -> [seconds, tests]
        self.named: set[str] = set()
        self.terminal = None

    def pytest_sessionstart(self, session) -> None:
        self.terminal = session.config.pluginmanager.get_plugin("terminalreporter")

    def pytest_runtest_logreport(self, report) -> None:
        measured = self.files.setdefault(report.nodeid.partition("::")[0], [0.0, 0])
        measured[0] += report.duration
        measured[1] += report.when == "call"
        self._name(report)

    def pytest_collectreport(self, report) -> None:
        self._name(report)

    def _name(self, report) -> None:
        if report.failed and report.nodeid not in self.named and self.terminal is not None:
            self.named.add(report.nodeid)
            # Not in the form of the summary, which is what the gate reads.
            self.terminal.write_line(f"\nfailing now: {report.nodeid}")

    def pytest_sessionfinish(self) -> None:
        self.target.write_text(json.dumps({file: [round(seconds, 2), tests] for file, (seconds, tests)
                                           in self.files.items()}), encoding="utf-8")


def pytest_configure(config) -> None:
    target = os.environ.get("OPENPROGRAM_TEST_RECORD")
    # The controller hears of every test; a worker would write only its own.
    if target and not hasattr(config, "workerinput"):
        os.environ.pop("OPENPROGRAM_TEST_RECORD")  # a pytest that a test starts is not this run
        config.pluginmanager.register(_Record(Path(target)))
