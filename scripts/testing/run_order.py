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

``processes`` in that file names another one, which holds how many processes there is room for
now (processors.py). When it says fewer, one hands back what it has not begun and ends after its
next test. When it says more, another one starts, unless it would come too late to help.
"""
from __future__ import annotations

import json
from pathlib import Path
import time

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


def room(order: dict) -> int | None:
    """How many workers to keep now, or None for a fixed process count."""
    try:
        return max(1, int(Path(order["processes"]).read_text(encoding="ascii")))
    except (KeyError, FileNotFoundError):
        return None


def pytest_addoption(parser) -> None:
    group = parser.getgroup("run order")
    group.addoption("--slow-only-in", metavar="FILES", default=None, help="leave out slow tests, except in these test files")
    group.addoption("--run-order", metavar="FILE", default=None, help="JSON: what runs first, and how long files take")


def pytest_collection_modifyitems(config, items) -> None:
    if (whole := config.getoption("--slow-only-in")) is None:
        return
    whole = set(whole.split(","))
    kept, left = [], []
    for item in items:
        slow = item.get_closest_marker("slow") and item.nodeid.partition("::")[0] not in whole
        (left if slow else kept).append(item)
    if left:
        config.hook.pytest_deselected(items=left)
        items[:] = kept


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_make_scheduler(config, log):
    if config.getoption("--run-order") is None or config.getvalue("dist") != "worksteal":
        return None
    if config.pluginmanager.hasplugin("openprogram-files-on-demand"):
        return None  # that scheduler uses the same shares and process budget
    from xdist.scheduler import WorkStealingScheduling
    from xdist.scheduler.worksteal import MIN_PENDING

    order = json.loads(Path(config.getoption("--run-order")).read_text(encoding="utf-8"))

    class LongestFirst(WorkStealingScheduling):
        def __init__(self, config, log) -> None:
            super().__init__(config, log)
            self.began, self.start_took = time.monotonic(), 0.0
            self.handed_out = False
            self.coming: list = []  # processes started later that have not said that they are there
            self.leaving = None
            self.too_late = False

        def check_schedule(self) -> None:
            if not self.handed_out and self.collection:
                self.handed_out = True
                self.start_took = time.monotonic() - self.began
                files: dict[str, list[int]] = {}
                for index in self.pending:
                    files.setdefault(self.collection[index].partition("::")[0], []).append(index)
                self.seconds = {index: order.get("seconds", {}).get(name, UNKNOWN_SECONDS) / len(found)
                                for name, found in files.items() for index in found}
                for node, names in zip(self.nodes, shares({name: len(found) for name, found in files.items()},
                                                          len(self.nodes), order)):
                    tests = [index for name in names for index in files[name]]
                    taken = set(tests)
                    self.pending[:] = tests + [index for index in self.pending if index not in taken]
                    self._send_tests(node, len(tests))
            wanted = room(order) if self.handed_out else None
            if wanted is None:  # nothing is handed out yet, or their number is fixed
                super().check_schedule()
                return
            up = self._up()
            if self.leaving is None and wanted < len(up):
                self.leaving = min(up, key=lambda node: len(self.node2pending[node]))
            if self.leaving is not None:
                self._send_away(self.leaving)
            super().check_schedule()
            if self.leaving is None:
                self._start_up_to(wanted)

        def _up(self) -> list:
            return [node for node in self.nodes if not node.shutting_down]

        def _start_up_to(self, wanted: int) -> None:
            """Start one more when there is room and it will find enough to do."""
            up = self._up()
            self.coming = [node for node in self.coming if node not in self.nodes and not node.shutting_down]
            if self.too_late or wanted <= len(up) + len(self.coming) or self.steal_requested_from_node is not None:
                return  # also while tests are on their way from one process to another
            # Every process keeps its next MIN_PENDING tests; a new one can get the others only.
            free = [self.pending, *(self.node2pending[node][MIN_PENDING:] for node in up)]
            if sum(self.seconds[index] for tests in free for index in tests) / (len(up) + 1) > self.start_took:
                self.coming.append(another_process(config))
            else:
                self.too_late = True

        def _send_away(self, node) -> None:
            has = self.node2pending[node]
            if len(has) <= MIN_PENDING:
                node.shutdown()
                self.leaving, self.too_late = None, False
            elif self.steal_requested_from_node is None:
                # It hands back all of them or, when it has begun one meanwhile, none: half of what is left each time.
                node.send_steal(has[max(MIN_PENDING, len(has) // 2):])
                self.steal_requested_from_node = node

        def remove_node(self, node):
            if node is self.leaving:
                self.leaving = None
            return super().remove_node(node)

    return LongestFirst(config, log)


def another_process(config):
    """Start one more, as pytest-xdist itself does in the place of one that crashed."""
    import execnet

    session = config.pluginmanager.getplugin("dsession")
    spec = execnet.XSpec("execmodel=main_thread_only//popen")
    session.nodemanager.group.allocate_id(spec)
    node = session.nodemanager.setup_node(spec, session.queue.put)
    session._active_nodes.add(node)
    return node
