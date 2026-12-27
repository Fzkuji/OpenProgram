"""Each process of a run imports the test files it runs, when it gets to them.

pytest-xdist lets every process import and collect all selected files before the
first test begins, and then tells each which tests to run: with six processes
and 1,000 files the same 6,000 imports, half a minute in which nothing is
tested. Here a process is given one file at a time. It imports the file, says
which tests it holds and runs them, and then it is given the next one, in the
order of the command line unless ``--run-order`` specifies weighted shares.

What ``--dist worksteal`` does for the balance stays: when no file is left, a
process without work takes over half of the tests that the busiest one still has
to run, and imports their file for them. A process that ends is replaced, the
test it ran, or the file it imported, fails under its name, and the rest of the
file goes to another process.

It applies to ``--dist worksteal`` when every argument is a test file, as the
gate names them. For folders and single tests pytest-xdist does what it always
does. ``tests/conftest.py`` loads this file.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from functools import partial
import json
import os
from pathlib import Path
import time

import pytest

#: The name of the plugin, and the key with which the controller tells its processes to use it.
_NAME = "openprogram-files-on-demand"


# In the process that hands out the files --------------------------------------


@dataclass
class _Work:
    """What a process does now: one file, or some of its tests."""

    file: str
    #: Empty for all tests of the file.
    only: tuple[str, ...]
    #: The tests, once the process has said which there are.
    tests: list[str] | None = None
    #: Positions in ``tests`` that have not ended, in the order they run.
    pending: deque[int] = field(default_factory=deque)


class Files:
    """The scheduler of a run, as ``xdist.scheduler.protocol`` describes one."""

    #: pytest-xdist asks these to start when all processes have collected; here each starts by itself.
    collection_is_completed = has_pending = True

    def __init__(self, config: pytest.Config, files: list[str], order: dict | None = None) -> None:
        self.config = config
        self.order = order or {}
        self.initial = len(config.option.tx) if order is not None else 1
        names = dict.fromkeys(files, 1)
        self.files = len(names)
        if order is not None:
            from scripts.testing import run_order
            batches = run_order.shares(names, self.initial, order)
        else:
            batches = [names]
        self.queues = [deque(batch) for batch in batches]
        self.preferred: dict[object, int] = {}
        self.waiting: deque[tuple[str, tuple[str, ...]]] = deque()  # already collected, handed back
        self.began = time.monotonic()
        self.start_took = None
        self.coming = None
        self.leaving = None
        self.work: dict[object, _Work | None] = {}
        #: The process that was asked to give tests back and has not answered.
        self.asked: object | None = None
        self.tests = 0  # in the files that were collected whole

    @property
    def nodes(self) -> list:
        return list(self.work)

    @property
    def tests_finished(self) -> bool:
        return not self.waiting and not any(self.queues) and self.asked is None and not any(self.work.values())

    def add_node(self, node) -> None:
        self.work[node] = None
        self.preferred[node] = next((i for i in range(self.initial) if i not in self.preferred.values()), -1)
        if node is self.coming:
            self.coming = None
        if self.start_took is None and len(self.work) >= self.initial:
            self.start_took = time.monotonic() - self.began
        self.schedule()

    def add_node_collection(self, node, collection) -> None:
        work = self.work[node]
        work.tests, work.pending = list(collection), deque(range(len(collection)))
        self._count(0 if work.only else len(collection))
        if not collection:  # it could not be imported, or the options leave all its tests out
            self.work[node] = None
        self.schedule()

    def _count(self, tests: int) -> None:
        """Tell pytest how many tests there are, for the progress and because none is an error.
        Until every file was collected, those that wait are taken to have as many as the others."""
        self.tests += tests
        whole = sum(map(len, self.queues))
        whole += sum(1 for work in self.work.values() if work and work.tests is None and not work.only)
        done = max(1, self.files - whole)
        self.config.pluginmanager.getplugin("session").testscollected = self.tests * self.files // done

    def mark_test_complete(self, node, item_index: int, duration: float | None = None) -> None:
        work = self.work[node]
        work.pending.remove(item_index)
        if not work.pending:
            self.work[node] = None
        self.schedule()

    def mark_test_pending(self, item: str) -> None:
        self.waiting.appendleft((item.partition("::")[0], (item,)))
        self.schedule()

    def remove_pending_tests_from_node(self, node, indices) -> None:
        """The answer to a request: the tests it had not begun, or none of them."""
        self.asked = None
        work = self.work[node]
        if indices:
            given = set(indices)
            work.pending = deque(index for index in work.pending if index not in given)
            self.waiting.append((work.file, tuple(work.tests[index] for index in sorted(given))))
        self.schedule()

    def remove_node(self, node) -> str | None:
        """A process has ended; what it was doing when it should have gone on."""
        self.preferred.pop(node, None)
        if self.leaving is node:
            self.leaving = None
        work = self.work.pop(node)
        if self.asked is node:
            self.asked = None
        ended_in = None
        if work is not None and work.tests is None:
            ended_in = os.path.relpath(os.path.join(self.config.invocation_params.dir, work.file),
                                       self.config.rootpath).replace(os.sep, "/")
        elif work is not None:
            running, *others = work.pending
            ended_in = work.tests[running]
            if others:
                self.waiting.appendleft((work.file, tuple(work.tests[index] for index in others)))
        self.schedule()
        return ended_in

    def schedule(self) -> None:
        if self.start_took is not None and "processes" in self.order:
            self._resize()
        for node, work in self.work.items():
            if work is not None or node.shutting_down or node is self.leaving:
                continue
            if self.waiting:
                given = self.waiting[0]
            else:
                # Each process starts with its weighted share. One that has
                # finished takes a whole file before splitting another.
                slot = self.preferred[node]
                queue = self.queues[slot] if slot >= 0 and self.queues[slot] else max(self.queues, key=len)
                if not queue:
                    if self.asked is None and self.leaving is None:
                        self._ask_for_tests()
                    break
                given = (queue[0], ())
            try:
                node.sendcommand("runtests", indices=[given])
            except OSError:  # it has just ended, which is not yet known here
                continue
            if self.waiting:
                self.waiting.popleft()
            else:
                queue.popleft()
            self.work[node] = _Work(*given)

    def _resize(self) -> None:
        """Reclaim work at a safe point, or start a worker if it can help."""
        from scripts.testing import run_order

        wanted = run_order.room(self.order)
        if wanted is None:
            return
        up = [node for node in self.work if not node.shutting_down]
        if self.asked is not None:
            return
        if self.leaving is None and wanted < len(up):
            # A collecting process has not said which tests it has yet.
            ready = [node for node in up if not self.work[node] or self.work[node].tests is not None]
            if ready:
                self.leaving = min(ready, key=lambda node: len(self.work[node].pending) if self.work[node] else 0)
        if self.leaving is not None:
            node = self.leaving
            work = self.work[node]
            if work and len(work.pending) > 2:
                node.send_steal(list(work.pending)[2:])
                self.asked = node
            else:
                node.shutdown()  # after the current test and the one it has already chosen
                self.leaving = None
            return
        if wanted <= len(up) or self.coming is not None or any(self.work[node] is None for node in up):
            return
        # Do not count a test a worker has begun or already chosen.
        seconds = self.order.get("seconds", {})
        free = sum(seconds.get(file, run_order.UNKNOWN_SECONDS) for batch in self.queues for file in batch)
        for node in up:
            work = self.work[node]
            if work.tests:
                free += seconds.get(work.file, run_order.UNKNOWN_SECONDS) * max(0, len(work.pending) - 2) / len(work.tests)
        if free / (len(up) + 1) > self.start_took:
            self.coming = run_order.another_process(self.config)

    def _ask_for_tests(self) -> None:
        busiest = max((node for node, work in self.work.items() if work and not node.shutting_down),
                      key=lambda node: len(self.work[node].pending), default=None)
        if busiest is None:
            return
        pending = list(self.work[busiest].pending)
        # It runs the first and has decided on the second.
        count = min(len(pending) // 2, len(pending) - 2)
        if count > 0:
            busiest.send_steal(pending[-count:])
            self.asked = busiest


class _Controller:
    def __init__(self, config: pytest.Config) -> None:
        order_file = config.getoption("run_order", default=None)
        order = json.loads(Path(order_file).read_text(encoding="utf-8")) if order_file else None
        self.files = Files(config, list(config.args), order)

    def pytest_configure_node(self, node) -> None:
        node.workerinput[_NAME] = True

    def pytest_xdist_make_scheduler(self, config):
        # It would write how much each process collected over the progress, for every file.
        if reporter := config.pluginmanager.getplugin("terminaldistreporter"):
            reporter.setstatus = lambda *_args, **_kwargs: None
        return self.files


# In a process that runs tests --------------------------------------------------


class _OnTheWay:
    """A folder that holds nothing but the way to the file that is collected.

    pytest lists every folder above a file and makes an object for each file in
    them. Done again for every file, that cost more than the imports."""

    def collect(self):
        file = self.config.pluginmanager.getplugin(_NAME).file
        child = self.path / file.relative_to(self.path).parts[0]
        if child == file:
            yield from self.ihook.pytest_collect_file(file_path=child, parent=self)
        else:
            yield self.ihook.pytest_collect_directory(path=child, parent=self)


class _Folder(_OnTheWay, pytest.Dir):
    pass


class _Package(_OnTheWay, pytest.Package):
    pass


class _Process:
    def __init__(self) -> None:
        self.xdist = None
        self.file = Path()
        self.only: tuple[str, ...] = ()
        self.packages: dict[Path, bool] = {}

    def pytest_sessionstart(self, session) -> None:
        self.xdist = next(plugin for plugin in session.config.pluginmanager.get_plugins()
                          if type(plugin).__name__ == "WorkerInteractor")
        # The start of a session collects nothing.
        session.perform_collect = lambda *_args, **_kwargs: []

    @pytest.hookimpl(tryfirst=True)
    def pytest_collect_directory(self, path, parent):
        if path not in self.packages:
            self.packages[path] = (path / "__init__.py").is_file()
        return (_Package if self.packages[path] else _Folder).from_parent(parent, path=path)

    @pytest.hookimpl(trylast=True)
    def pytest_collection_modifyitems(self, session, config, items) -> None:
        """After the options left tests out."""
        if not self.only:
            return
        found = {item.nodeid: item for item in items}
        items[:] = [found[name] for name in self.only if name in found]
        if missing := [name for name in self.only if name not in found]:
            config.hook.pytest_collectreport(report=pytest.CollectReport(
                nodeid=missing[0].partition("::")[0], outcome="failed", result=[],
                longrepr="this file has other tests in one process than in another; not found again:\n  "
                         + "\n  ".join(missing)))

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection_finish(self, session) -> None:
        """Before pytest-xdist tells the controller, which may then ask for some of them back."""
        for index in range(len(session.items)):
            self.xdist.torun.put(index)

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtestloop(self, session) -> bool:
        queue = self.xdist.torun
        self.xdist.channel.setcallback(
            lambda command: queue.put(None) if command is None else self.xdist.handle_command(command), endmarker=None)
        last = None
        while True:
            given = queue.get()
            if isinstance(given, int):
                last = self._run(session, given)
            elif isinstance(given, tuple):
                self._collect(session, *given)
            else:  # the controller has no more, or is gone
                break
            if session.shouldfail or session.shouldstop:
                break
        if last is not None:
            self._end(session, last)
        return True

    def _collect(self, session, file: str, only: tuple[str, ...]) -> None:
        self.file, self.only = Path(os.path.abspath(session.config.invocation_params.dir / file)), only
        session.perform_collect = partial(type(session).perform_collect, session, [file])
        # The hook and not the function: what a plugin does around a collection belongs to it.
        session.config.hook.pytest_collection(session=session)

    def _run(self, session, index: int) -> pytest.Item:
        """Run a test and those of the file that follow it."""
        while True:
            item = session.items[index]
            with self.xdist.torun.lock() as waiting:
                following = waiting.popleft() if waiting and isinstance(waiting[0], int) else None
            # After the last one everything but the fixtures of the session ends, before the next file is imported.
            nextitem = session if following is None else session.items[following]
            self.xdist.item_index = index
            began = time.perf_counter()
            session.config.hook.pytest_runtest_protocol(item=item, nextitem=nextitem)
            self.xdist.sendevent("runtest_protocol_complete", item_index=index, duration=time.perf_counter() - began)
            if following is None or session.shouldfail or session.shouldstop:
                return item
            index = following

    def _end(self, session, last: pytest.Item) -> None:
        """End the fixtures of the session; the last test has the failure of one, as it always had."""
        call = pytest.CallInfo.from_call(lambda: session._setupstate.teardown_exact(None), when="teardown",
                                         reraise=(pytest.exit.Exception, KeyboardInterrupt))
        if call.excinfo is not None:
            session.items, self.xdist.item_index = [last], 0
            last.ihook.pytest_runtest_logreport(report=pytest.TestReport.from_item_and_call(last, call))


def pytest_configure(config: pytest.Config) -> None:
    given = getattr(config, "workerinput", None)
    if given is not None:
        if given.get(_NAME):
            config.pluginmanager.register(_Process(), _NAME)
        return
    if (config.pluginmanager.hasplugin("xdist") and config.option.dist == "worksteal" and config.option.tx
            and not config.option.collectonly and config.args
            and all(file.endswith(".py") and os.path.isfile(os.path.join(config.invocation_params.dir, file))
                    for file in config.args)):
        config.pluginmanager.register(_Controller(config), _NAME)
