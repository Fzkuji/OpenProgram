"""Makes the tests count time in working time (``tests/support/working_time.py``).

Two parts, installed once by ``tests/conftest.py``:

* **Calls.** pytest compiles every test file itself, to report what an
  assertion compared. The same step puts ``patient(…)`` around the calls that
  read a clock or wait with a limit (``tests/support/patient_calls.py``). Only
  files below ``tests/`` are compiled this way, so the product keeps the real
  clock and has nothing added to it. Programs that a test starts are not
  compiled by pytest either and keep the real clock.
* **The limit of a test.** ``timeout`` in ``pyproject.toml``, the marker and
  ``--timeout`` count in working time. A test ends when it has had that much, or
  before it when it is stuck: no process of the test used the processor, or was
  ready to, for half of that time, and for a minute at least.
"""
from __future__ import annotations

import ast
import builtins
import hashlib
import os
from pathlib import Path
import sys
import traceback

import pytest

from tests.support import patient_calls
from tests.support.working_time import WorkingTime, clock

TESTS = Path(__file__).resolve().parents[1]
#: These stand between the tests and the originals and must reach the originals.
_LEFT_OUT = {TESTS / "support" / name for name in (
    "working_time.py", "patient_calls.py", "patient_tests.py", "host_guard.py", "loop_guard.py", "patched_imports.py",
    "around_tests.py", "files_on_demand.py")}

# Calls ---------------------------------------------------------------------

_CLOCKS = {"monotonic", "perf_counter"}
_WAITS = {"wait", "wait_for", "join", "result", "exception", "acquire", "sleep", "timeout", "Timer"}
#: Common names of other things: looked at when a limit is given.
_WITH_LIMIT = {"get", "put", "run", "call", "check_call", "check_output", "communicate", "poll", "recv"}
_NAMES = _CLOCKS | _WAITS | _WITH_LIMIT | {"time"}
_ORDERS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)
#: ``time.time()`` is mostly data that the product stores, and the product accepts nothing but a
#: plain number there. It is a clock where it is compared, and under these names in a function
#: that does nothing with the name but compare it and measure from it.
_MOMENTS = {"deadline", "limit", "end", "started", "start", "began", "t0"}


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        # "-".join(…) puts text together.
        return "" if isinstance(node.value, (ast.Constant, ast.JoinedStr)) else node.attr
    return node.id if isinstance(node, ast.Name) and node.id != "time" else ""


def _has_limit(call: ast.Call, name: str) -> bool:
    if name in _CLOCKS:
        return True
    if name in _WAITS:
        return bool(call.args or call.keywords)
    named = {keyword.arg for keyword in call.keywords}
    if named & {"timeout", None}:
        return True
    # queue.get(True, 5), and not mapping.get(key, 5).
    blocking = call.args[{"get": 0, "put": 1}[name]:][:1] if name in {"get", "put"} else []
    return bool(blocking) and isinstance(blocking[0], ast.Constant) and blocking[0].value is True


def _patient(node: ast.expr) -> ast.expr:
    return ast.copy_location(ast.Call(ast.copy_location(ast.Name("@patient", ast.Load()), node), [node], []), node)


def _is_wall_clock(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and not node.args and _name(node.func) == "time"


def wall_clocks(tree: ast.Module) -> set[tuple[int, int]]:
    """Where ``time.time`` measures or limits and does not make data. For the file as it is written."""
    parents: dict[ast.AST, ast.AST] = {}
    scopes: dict[ast.AST, ast.AST] = {}  # each node's outermost function
    for node in ast.walk(tree):  # parents come before what is in them
        for child in ast.iter_child_nodes(node):
            parents[child] = node
            function = isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
            scopes[child] = child if function and scopes.get(node, tree) is tree else scopes.get(node, tree)

    def used(node: ast.AST) -> tuple[ast.AST, ast.AST | None]:
        """What takes the value, a number added or not; and in a difference of two moments the other one."""
        while isinstance(parent := parents[node], ast.BinOp) and isinstance(parent.op, (ast.Add, ast.Sub)):
            other = parent.right if parent.left is node else parent.left
            if isinstance(parent.op, ast.Sub) and (
                    _is_wall_clock(other) or isinstance(other, ast.Name) and other.id in _MOMENTS):
                return parent, other
            node = parent
        return parent, None

    calls = [node for node in parents if _is_wall_clock(node)]
    if not calls:
        return set()
    names: dict[tuple[ast.AST, str], bool] = {}
    for node in parents:
        if isinstance(node, ast.Name) and node.id in _MOMENTS and isinstance(node.ctx, ast.Load):
            user, other = used(node)
            key = scopes[node], node.id
            names[key] = names.get(key, True) and (other is not None or isinstance(user, ast.Compare))

    def is_a_moment(node: ast.AST) -> bool:
        return _is_wall_clock(node) or names.get((scopes[node], node.id), False)

    found = set()
    for call in calls:
        user, other = used(call)
        if (is_a_moment(other) if other is not None else isinstance(user, ast.Compare) or (
                isinstance(user, ast.Assign) and isinstance(user.targets[0], ast.Name)
                and names.get((scopes[user], user.targets[0].id), False))):
            found.add((call.func.lineno, call.func.col_offset))
    return found


def _of_an_assertion(target: ast.AST) -> bool:
    """Names in which pytest keeps the parts of an assertion."""
    return isinstance(target, ast.Name) and target.id.startswith("@py_")


def count_in_working_time(tree: ast.Module, clocks: set[tuple[int, int]]) -> None:
    """Put the counterparts into a file that pytest has prepared for its assertions."""

    def is_a_clock(function: ast.AST) -> bool:
        return isinstance(function, ast.Attribute) and (function.lineno, function.col_offset) in clocks

    orderings: dict[tuple[str, int], ast.Call] = {}
    negated: list[tuple[str, int]] = []
    for node in list(ast.walk(tree)):
        if isinstance(node, ast.Call):
            name = _name(node.func)
            if is_a_clock(node.func) if name == "time" else name in _NAMES and _has_limit(node, name):
                node.func = _patient(node.func)
            # to_thread(done.wait, 5), Thread(target=worker.join)
            node.args = [_patient(value) if isinstance(value, ast.Attribute) and _name(value) in _WAITS | {"get"}
                         else value for value in node.args]
            for keyword in node.keywords:
                if keyword.arg == "target" and isinstance(keyword.value, ast.Attribute) and _name(keyword.value) in _WAITS:
                    keyword.value = _patient(keyword.value)
        elif isinstance(node, ast.Assign):
            target = node.targets[0]
            if _of_an_assertion(target):
                value = node.value
                if isinstance(value, ast.Attribute) and (
                        is_a_clock(value) if _name(value) == "time" else _name(value) in _NAMES):
                    node.value = _patient(value)
                elif isinstance(value, ast.Compare) and len(value.ops) == 1 and isinstance(value.ops[0], _ORDERS):
                    node.value = ast.copy_location(ast.Call(
                        ast.copy_location(ast.Name("@holds", ast.Load()), value),
                        [ast.copy_location(ast.Constant(type(value.ops[0]).__name__), value), value.left,
                         value.comparators[0]], []), value)
                    orderings[target.id, node.lineno] = node.value
                elif isinstance(value, ast.UnaryOp) and isinstance(value.op, ast.Not) and isinstance(value.operand, ast.Name):
                    negated.append((value.operand.id, node.lineno))
    for key in negated:
        if key in orderings:
            orderings[key].args.append(ast.copy_location(ast.Constant(True), orderings[key]))


def install() -> None:
    """Join pytest's step, for the files loaded from now on, and start the clock."""
    from _pytest.assertion import rewrite

    if hasattr(rewrite, "_openprogram_prepare"):
        return
    # Among the built-in names, not among those of each file: the product keeps a function that can
    # be resumed together with the names of its module that it uses, and refuses these.
    vars(builtins).update({"@patient": patient_calls.patient, "@holds": patient_calls.holds})
    prepare = rewrite._openprogram_prepare = rewrite.rewrite_asserts

    def prepare_patiently(tree, source, module_path=None, config=None):
        path = Path(module_path).resolve() if module_path else None
        if path is None or not path.is_relative_to(TESTS) or path in _LEFT_OUT:
            prepare(tree, source, module_path, config)
            return
        clocks = wall_clocks(tree)
        prepare(tree, source, module_path, config)
        count_in_working_time(tree, clocks)

    rewrite.rewrite_asserts = prepare_patiently
    # The compiled files are kept beside pytest's own, and made again when this file changes.
    version = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:8]
    rewrite.PYC_TAIL = rewrite.PYC_TAIL.replace(".pyc", f"-patient-{version}.pyc")
    # Shared code of the tests is prepared like a test file, also when its name does not begin with test_.
    folders = [f"tests.{path.name}" for path in sorted(TESTS.iterdir()) if path.is_dir() and path.name.isidentifier()]
    shared = [f"tests.support.{path.stem}" for path in sorted((TESTS / "support").iterdir()) if path.stem.isidentifier()]
    pytest.register_assert_rewrite(*(name for name in folders + shared if name not in sys.modules))
    clock.start()
    clock.watch(_check)


# The limit of a test -------------------------------------------------------

#: Less than this share of one processor is what waiting threads use to look again.
_IDLE_SHARE = 0.02
_LOOK = 2.0
#: A test is not taken for stuck before this many seconds: it can wait for something outside its processes.
STUCK = 60.0


class TestLimit:
    """Decides when a test ends, from the clock alone."""

    __test__ = False

    def __init__(self, seconds: float, time: WorkingTime = clock) -> None:
        self.seconds = seconds
        self.stuck_after = min(seconds, max(STUCK, seconds / 2))
        self._time = time
        self._began = self._active = self._looked = time.now()
        self._lost = time.lost()
        self._ran = time.ran()
        self._waited = self._lost

    def verdict(self) -> str:
        """Why the test ends now, or nothing."""
        now = self._time.now()
        if now - self._looked >= _LOOK:
            ran = self._time.ran()
            # Whoever waits for a processor is not stuck, however little of it there is.
            worked = ran - self._ran + self._time.lost() - self._waited
            if worked > _IDLE_SHARE * (now - self._looked) or not self._time.recorded:
                self._active = now
            self._looked, self._ran, self._waited = now, ran, self._time.lost()
        had = now - self._began
        lost = self._time.lost() - self._lost
        waited = f" It waited another {lost:.0f} s for a processor." if lost >= 1 else ""
        if now - self._active >= self.stuck_after:
            return (f"stuck: no process of this test has used the processor, or waited for one, for {now - self._active:.0f} s."
                    f" It ran for {had:.0f} s.{waited}")
        if had >= self.seconds:
            return f"not finished in the {self.seconds:g} s of working time it may take.{waited}"
        return ""


_current: tuple[pytest.Item, object, TestLimit] | None = None


@pytest.hookimpl(optionalhook=True)
def pytest_timeout_set_timer(item, settings):
    """In place of the timer of pytest-timeout, which still reads the option, the marker and the file."""
    global _current
    if settings.method != "thread":
        return None
    _current = item, settings, TestLimit(settings.timeout)
    return True


@pytest.hookimpl(optionalhook=True)
def pytest_timeout_cancel_timer(item):
    global _current
    _current = None


def _check() -> None:
    global _current
    current = _current
    if current is None:
        return
    item, settings, limit = current
    reason = limit.verdict()
    if reason and _current is current:
        _current = None
        _end(item, settings, reason)


def _end(item, settings, reason: str) -> None:
    """Name the test, the reason and what every thread is doing, and end this process.

    As pytest-timeout ends a test on a thread; pytest-xdist reports the test as
    failed and goes on in a new process."""
    from _pytest.config import create_terminal_writer
    import pytest_timeout

    if not settings.disable_debugger_detection and pytest_timeout.is_debugging():
        return
    terminal = item.config.get_terminal_writer()
    try:
        capture = item.config.pluginmanager.getplugin("capturemanager")
        texts = ("", "")
        if capture:
            capture.suspend(in_=True)
            texts = capture.read_global_capture()
        if hasattr(item.config, "workerinput"):  # the output of a worker of pytest-xdist goes nowhere, its errors to the run's
            errors = sys.__stderr__
            if os.name == "nt":  # there execnet leads descriptor 2 of a worker nowhere and keeps a copy of it in sys.stderr
                errors = sys.stderr
                errors.reconfigure(errors="backslashreplace")
            terminal = create_terminal_writer(item.config, errors)
        terminal.sep("+", title="Timeout")
        terminal.line(f"{item.nodeid}: {reason}")
        for title, text in zip(("Captured stdout", "Captured stderr"), texts):
            if text:
                terminal.sep("~", title=title)
                terminal.write(text)
        pytest_timeout.dump_stacks(terminal)
        terminal.line(f"{item.nodeid}: {reason}")
        terminal.sep("+", title="Timeout")
    except Exception:
        traceback.print_exc()
    finally:
        terminal.flush()
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(1)
