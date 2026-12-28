"""Pytest plugin: which lines of the repository each test file executes.

``affected_tests.py --run`` loads it and ``executed_code.py`` keeps what it
writes. It uses ``sys.monitoring``: a line reports once for each test file and
is silent from then on, so a loop costs nothing. With
``OPENPROGRAM_TEST_EXECUTED`` unset it does nothing.

What a process executes only once would be credited to whichever test came
first. It is kept apart, under what ran it: the statement of a module during an
import, and a function that keeps its result (``functools.cache``, a global it
reads and sets, or a table of the module that it fills). What every test runs, the fixtures of ``tests/conftest.py``
that no test asks for, belongs to no test.

A Python process that a test starts records as well, through
``in_child/sitecustomize.py``. It writes into a mapped file, which survives a
process that is killed. A Python process that cannot record is counted, on every
level, and so leaves its test to the wider rule. This file imports next to nothing:
tests look at what a process they start has loaded.

Without ``fork``, on Windows, nothing is recorded.
"""
from __future__ import annotations

import atexit
import mmap
import opcode
import os
import sys
from _thread import RLock, get_ident

FOLDER_VARIABLE = "OPENPROGRAM_TEST_EXECUTED"
CHILD_VARIABLE = "OPENPROGRAM_TEST_EXECUTED_CHILD"
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PREFIX = ROOT + os.sep
_PREFIX_LEN = len(_PREFIX)
_IN_CHILD = os.path.join(ROOT, "scripts", "testing", "in_child")
_OWN = (os.path.join(ROOT, "scripts", "testing", "record"), _IN_CHILD)
_LEFT_OUT = ("node_modules" + os.sep, ".venv" + os.sep, ".git" + os.sep)
_NODE_MODULES = os.sep + "node_modules" + os.sep
_IS_POSIX = os.sep == "/"
_STORE_GLOBAL, _LOAD_GLOBAL, _STORE_ITEM, _EXTENDED = (
    opcode.opmap[name] for name in ("STORE_GLOBAL", "LOAD_GLOBAL", "STORE_SUBSCR", "EXTENDED_ARG"))
_FUNCTION = 0x1
_RESUMED = 0x20 | 0x80 | 0x200  # generators, coroutines and asynchronous generators
_MAPPED = 1 << 21
# Coverage has 1, the counted work 2. A recorded process can be a pytest that records for itself.
_OF_TESTS, _OF_CHILD = 4, 3

_AUDITED = frozenset(("open", "os.listdir", "os.scandir", "os.system", "os.exec", "os.posix_spawn", "subprocess.Popen"))
_OPEN_EVENTS = frozenset(("open", "os.listdir", "os.scandir"))
_READ_CACHE_LIMIT = 16384

IMPORT, KEPT, COMMON = "import", "kept", "common"
#: What a record says of a file that was read, and of a folder that was listed.
READ = 0
Owner = tuple  # ("import", path, line), ("kept", path, line) or () for the test itself


def _in_repository(filename: str) -> str | None:
    if not filename.startswith(_PREFIX) or filename.startswith(_OWN):
        return None
    path = filename[_PREFIX_LEN:]
    return None if path.startswith(_LEFT_OUT) or _NODE_MODULES in path else path


class Recorder:
    def __init__(self, tool: int) -> None:
        self.tool = tool
        self.paths: dict[int, tuple] = {}  # id of a code object -> (the object, its path or None)
        self._code_path: dict[int, str] = {}  # id of a repo code object -> its relative path
        self.filenames: dict[str, str | None] = {}  # co_filename -> relative path or None
        self.special: dict[int, str] = {}
        self._owners: dict[int, tuple[str, Owner]] = {}  # id of a special code object -> (kind, owner)
        self._read_cache: dict[str, str | None] = {}  # absolute path -> relative path or None
        self.common: set[int] = set()
        self.stacks: dict[int, list] = {}  # thread -> [(kind, frame, owner, whether the test executes this itself)]
        self.found: dict[Owner, dict[str, set[int]]] = {}
        self.own: dict[str, set[int]] = {}
        self.python_started = self.others_started = 0
        self.told: _Mapped | None = None  # where a process says at once what it does
        self.take_again = None
        self._audit_hook_code = None
        self.ended = False

    # The callbacks run for every first line; they stay flat.

    def begin(self) -> None:
        monitoring, events = sys.monitoring, sys.monitoring.events
        monitoring.use_tool_id(self.tool, "openprogram-executed")
        for event, callback in ((events.PY_START, self._start), (events.PY_RESUME, self._resume), (events.LINE, self._line),
                                (events.PY_RETURN, self._leave), (events.PY_YIELD, self._leave),
                                (events.PY_UNWIND, self._leave)):
            monitoring.register_callback(self.tool, event, callback)
        monitoring.set_events(self.tool, events.PY_START | events.PY_UNWIND)
        # Keep the audit fast-path as a closure with bound constants so the vast
        # majority of non-audited events skip attribute and global lookups.
        audited = _AUDITED
        handle = self._audit

        def _audit_hook(event, arguments, _audited=audited, _handle=handle):
            if event in _audited:
                _handle(event, arguments)

        self._audit_hook_code = _audit_hook.__code__
        sys.addaudithook(_audit_hook)
        atexit.register(self.end)

    def end(self) -> None:
        """Before the interpreter takes its modules apart, which still executes code."""
        self.ended = True
        monitoring = sys.monitoring
        monitoring.set_events(self.tool, 0)
        for event in ("PY_START", "PY_RESUME", "LINE", "PY_RETURN", "PY_YIELD", "PY_UNWIND"):
            monitoring.register_callback(self.tool, getattr(monitoring.events, event), None)

    def _start(self, code, _offset):
        code_id = id(code)
        paths = self.paths
        if code_id not in paths:
            # The body of a class runs with its module, and like it is compared as text.
            if code.co_flags & _FUNCTION or code.co_name == "<module>":
                filename = code.co_filename
                path = self.filenames.get(filename)
                if path is None and filename not in self.filenames:
                    path = self.filenames[filename] = _in_repository(filename)
            else:
                path = None
            paths[code_id] = (code, path)
            if path is None:
                return sys.monitoring.DISABLE
            self._code_path[code_id] = path
            events = sys.monitoring.events
            wanted = events.LINE
            kind = self._kind(code, sys._getframe(1))
            if kind:
                self.special[code_id] = kind
                self._owners[code_id] = (kind, (kind, path, code.co_firstlineno))
                wanted |= events.PY_RETURN | events.PY_YIELD
                if kind == COMMON:  # its own lines are nobody's, and they run around every test
                    wanted = wanted & ~events.LINE | events.PY_RESUME
            sys.monitoring.set_local_events(self.tool, code, wanted)
        entry = self._owners.get(code_id)
        if entry is None:
            return sys.monitoring.DISABLE
        self._enter(entry[0], entry[1], sys._getframe(1))

    def _resume(self, code, _offset):
        entry = self._owners.get(id(code))
        if entry is not None:
            self._enter(COMMON, entry[1], sys._getframe(1))
        else:
            path = self._code_path[id(code)]
            self._enter(COMMON, (COMMON, path, code.co_firstlineno), sys._getframe(1))

    def _enter(self, kind, owner, frame):
        tid = get_ident()
        stack = self.stacks.get(tid)
        if stack is None:
            stack = self.stacks[tid] = []
        alone = kind != KEPT or bool(stack and not stack[-1][3])
        stack.append((kind, frame, owner, not alone))

    def _leave(self, code, _offset, _value):
        if self.stacks and id(code) in self._owners:
            stack = self.stacks.get(get_ident())
            if stack and stack[-1][1].f_code is code:  # a generator that is closed was not entered
                stack.pop()

    def _line(self, code, line):
        path = self._code_path[id(code)]
        stacks = self.stacks
        if not stacks:
            own = self.own
            lines = own.get(path)
            if lines is None:
                own[path] = {line}
            else:
                lines.add(line)
            return sys.monitoring.DISABLE
        stack = stacks.get(get_ident())
        if not stack:
            own = self.own
            lines = own.get(path)
            if lines is None:
                own[path] = {line}
            else:
                lines.add(line)
            return sys.monitoring.DISABLE
        kind, frame, owner, itself = stack[-1]
        if kind == COMMON:
            return None
        if kind == IMPORT:
            if frame.f_code is code:
                return sys.monitoring.DISABLE  # its statements are compared as text
            owner = (IMPORT, owner[1], frame.f_lineno)
        self.found.setdefault(owner, {}).setdefault(path, set()).add(line)
        if not itself:
            return None
        own = self.own
        lines = own.get(path)
        if lines is None:
            own[path] = {line}
        else:
            lines.add(line)
        return sys.monitoring.DISABLE

    def _kind(self, code, frame) -> str:
        if code.co_name == "<module>":
            # A program is a module too, but the test that started it asked for all it does.
            return "" if frame.f_globals.get("__name__") == "__main__" else IMPORT
        if id(code) in self.common:
            return COMMON
        if code.co_flags & _RESUMED:
            return ""
        if _is_cached(code.co_qualname, frame.f_globals):
            return KEPT
        return KEPT if _keeps(code, frame.f_globals) else ""

    def _audit(self, event, arguments):
        if self.ended or event not in _AUDITED:
            return
        try:  # raised here it would refuse the program its file
            if self.take_again is not None:
                self.take_again()
            if event in _OPEN_EVENTS:
                self._read(event, arguments[0])
            elif event == "os.system":
                self.started("python" in os.fsdecode(arguments[0]))
            elif event != "subprocess.Popen":  # its environment is not ours to complete
                self.started(_runs_python(list(arguments[1]), [arguments[0]]))
        except Exception:  # noqa: BLE001 - see above
            return

    def started(self, python: bool) -> None:
        """A program was started; of a Python one it is then known whether it recorded."""
        if self.told is not None:
            self.told.write("started" if python else "other")
        elif python:
            self.python_started += 1
        else:
            self.others_started += 1

    def _read(self, event, path):
        if type(path) is not str:
            if not isinstance(path, os.PathLike):
                return
            path = os.fspath(path)
            if type(path) is not str:
                return
        # Fast reject absolute paths outside the repository without allocating
        # strings or inspecting the call stack.
        if _IS_POSIX:
            if path and path[0] == "/" and not path.startswith(_PREFIX) and path != ROOT:
                return
            is_abs = bool(path) and path[0] == "/"
        else:
            is_abs = os.path.isabs(path)
            if is_abs and not path.startswith(_PREFIX) and path != ROOT:
                return
        stacks = self.stacks
        stack = stacks.get(get_ident()) if stacks else None
        if stack and stack[-1][0] == COMMON:
            return
        if is_abs and "/.." not in path and not path.endswith("/.."):
            cache = self._read_cache
            if path in cache:
                relative = cache[path]
                if relative is None:
                    return
            else:
                abs_path = os.path.abspath(path)
                relative = "" if abs_path == ROOT else _in_repository(abs_path)
                if relative is not None and (relative.endswith(".pyc") or "__pycache__" in relative):
                    relative = None
                if len(cache) < _READ_CACHE_LIMIT:
                    cache[path] = relative
                if relative is None:
                    return
        else:
            abs_path = os.path.abspath(path)
            relative = "" if abs_path == ROOT else _in_repository(abs_path)
            if relative is None or relative.endswith(".pyc") or "__pycache__" in relative:
                return
        # Only inspect frames once we know the path is inside the repository.
        # Frame depth: 0=_read, 1=_audit, 2=_audit_hook, 3=caller.
        caller = sys._getframe(2)
        if caller.f_code is self._audit_hook_code:
            caller = caller.f_back
        if caller is not None and _imports_or_shows(caller, path.endswith(".py")):
            return
        if event != "open":
            relative += "/"
        if stack:
            kind, frame, owner, itself = stack[-1]
            if kind == IMPORT:
                owner = (IMPORT, owner[1], frame.f_lineno)
            self.found.setdefault(owner, {}).setdefault(relative, set()).add(READ)
            if not itself:
                return
        self.own.setdefault(relative, set()).add(READ)

    def taken(self) -> dict[Owner, dict[str, set[int]]]:
        """What was found since the last call; every line reports again after it."""
        found, self.found = self.found, {}
        found[()], self.own = self.own, {}
        running = sys._current_frames()  # a thread that ended inside an import leaves its number to another
        self.stacks = {thread: stack for thread, stack in self.stacks.items() if stack and thread in running}
        sys.monitoring.restart_events()
        return found


def _imports_or_shows(frame, source: bool) -> bool:
    """Whether a file is opened to import it, or to print a line of it in a traceback or a warning."""
    if frame.f_code.co_filename.startswith("<frozen importlib"):
        return True
    while source and frame is not None:
        name = frame.f_code.co_filename
        if name.startswith("<frozen importlib") or name.endswith(("/traceback.py", "/warnings.py")):
            return True
        if name.startswith(_PREFIX) and not name.endswith("/loop_guard.py"):
            return False
        frame = frame.f_back
    return False


def _keeps(code, space: dict) -> bool:
    """Whether a function keeps what it finds in a global: one that it reads and sets, or a table that it fills."""
    raw, names = code.co_code, code.co_names
    operations = raw[::2]
    fills = _STORE_ITEM in operations or "setdefault" in names
    if not fills and _STORE_GLOBAL not in operations:
        return False
    read, written, extended = set(), set(), 0
    for operation, argument in zip(raw[::2], raw[1::2]):
        argument |= extended
        extended = argument << 8 if operation == _EXTENDED else 0
        if operation == _STORE_GLOBAL:
            written.add(argument)
        elif operation == _LOAD_GLOBAL:
            read.add(argument >> 1)
    return bool(read & written) or fills and any(hasattr(type(space.get(names[one])), "setdefault") for one in read)


def _started(folder: str) -> _Plugin | None:
    try:
        return _Plugin(folder)
    except (ValueError, OSError):  # another tool has the place, or the folder is gone
        return None


def _is_cached(qualified: str, space: dict) -> bool:
    """Whether the name of a function stands for ``functools.cache`` around it."""
    first, *others = qualified.split(".")
    found = space.get(first)
    for name in others:
        found = getattr(found, "__dict__", {}).get(name)
    return type(found).__name__ == "_lru_cache_wrapper"


# ------------------------------------------------------- processes a test starts


def _runs_python(arguments, programs) -> bool:
    texts = [os.fsdecode(one) for one in [*programs[:1], *arguments]]
    return any("python" in text or "openprogram" in text and not text.startswith("-") and " " not in text
               and os.path.basename(text).startswith("openprogram") for text in texts)


def _script_runs_python(arguments, programs, directory) -> bool:
    """Whether a program, or the file a shell is given, is a script that names Python."""
    for one in dict.fromkeys(map(os.fsdecode, [*programs, *arguments[:2]])):
        try:
            path = os.path.join(os.fsdecode(directory or ""), one)
            if not os.path.isfile(path):
                continue  # opening a named pipe would wait for its writer
            with open(path, "rb") as file:
                if file.read(2) == b"#!" and b"python" in file.read(1 << 16):
                    return True
        except (OSError, ValueError):
            continue
    return False


def _isolated(arguments) -> bool:
    for one in arguments[1:]:
        text = os.fsdecode(one)
        if not text.startswith("-") or text in ("-c", "-m"):
            return False
        if not text.startswith("--") and set("IES") & set(text):
            return True
    return False


def take_over_starts(recorder: Recorder, folder: str, test) -> None:
    """Give the Python processes started from here the two variables that make them record."""
    import _posixsubprocess

    earlier = _posixsubprocess.fork_exec
    before = getattr(earlier, "recorder", None)
    if before is recorder or before is not None and recorder.told is not None:
        return  # its own, or that of a pytest which records in this process: what it starts is its to record

    def fork_exec(*arguments):
        given = arguments[5]
        if given is not None and any(one.startswith(CHILD_VARIABLE.encode()) for one in given):
            return earlier(*arguments)  # counted already, or it records for the pytest that runs in this process
        if _runs_python(arguments[0], arguments[1]) or _script_runs_python(arguments[0], arguments[1], arguments[4]):
            recorder.started(python=True)
            if _isolated(arguments[0]):
                return earlier(*arguments)  # reads no variables: it stays unrecorded, and so its test
            environment = [os.fsencode(k) + b"=" + os.fsencode(v) for k, v in os.environ.items()] if given is None else list(given)
            before = next((one[len(b"PYTHONPATH="):] for one in environment if one.startswith(b"PYTHONPATH=")), b"")
            environment = [one for one in environment if not one.startswith(b"PYTHONPATH=")]
            environment.append(b"PYTHONPATH=" + os.fsencode(_IN_CHILD) + (b":" + before if before else b""))
            environment.append(f"{CHILD_VARIABLE}={folder}|{test()}".encode())
            arguments = (*arguments[:5], environment, *arguments[6:])
        elif os.path.basename(os.fsdecode(arguments[1][0])) != "git":
            recorder.started(python=False)
        return earlier(*arguments)

    fork_exec.recorder = recorder
    _posixsubprocess.fork_exec = fork_exec
    # subprocess binds the function by name when it is imported.
    loaded = sys.modules.get("subprocess")
    if loaded is not None and getattr(loaded, "_fork_exec", None) is earlier:
        loaded._fork_exec = fork_exec


class _Mapped:
    """Lines of text in a file that is mapped, so that nothing is lost with the process."""

    def __init__(self, folder: str, test: str, kind: str) -> None:
        self.folder, self.test, self.kind, self.count = folder, test, kind, 0
        self.lock = RLock()  # one thread may call again: a signal is handled between two of its steps
        self._next()

    def _next(self) -> None:
        self.count += 1
        path = os.path.join(self.folder, f"child-{os.getpid()}-{self.count}")
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.ftruncate(descriptor, _MAPPED)
            self.memory = mmap.mmap(descriptor, _MAPPED)
        finally:
            os.close(descriptor)
        self.at = 0
        self.write((self.kind if self.count == 1 else "more") + "\t" + self.test)

    def write(self, text: str) -> None:
        data = text.encode("utf-8", "surrogatepass") + b"\n"
        with self.lock:
            if self.at + len(data) > _MAPPED:
                try:
                    self._next()
                except OSError:  # the run is over and its folder gone; this process is not
                    self.at = 0
            at, self.at = self.at, self.at + len(data)
            self.memory[at:at + len(data)] = data


class _Told(dict):
    """The lines of one owner; the first time one is added it is also written."""

    def __init__(self, mapped: _Mapped, owner: Owner) -> None:
        self.mapped, self.owner = mapped, owner

    def setdefault(self, path, _default=None):
        if path not in self:
            self[path] = _Lines(self.mapped, self.owner, path)
        return self[path]

    def get(self, path, _default=None):
        return self.setdefault(path)


class _Lines(set):
    def __init__(self, mapped: _Mapped, owner: Owner, path: str) -> None:
        super().__init__()
        self.mapped, self.start = mapped, "\t".join([*map(str, owner or ("own", "", "")), path])

    def add(self, line: int) -> None:
        if line not in self:
            set.add(self, line)
            self.mapped.write(f"{self.start}\t{line}")


class _Owners(dict):
    def __init__(self, mapped: _Mapped) -> None:
        self.mapped = mapped

    def setdefault(self, owner, _default=None):
        if owner not in self:
            self[owner] = _Told(self.mapped, owner)
        return self[owner]


def _tell(recorder: Recorder, folder: str, test: str, kind: str) -> None:
    """Write from here on, at once, instead of keeping it until the test has ended."""
    recorder.told = mapped = _Mapped(folder, test, kind)
    recorder.found, recorder.own = _Owners(mapped), _Told(mapped, ())


def start_in_child(value: str) -> None:
    folder, _bar, test = value.partition("|")
    recorder = Recorder(_OF_CHILD)
    recorder.begin()  # first: a Python that cannot record must not say that it does
    _tell(recorder, folder, test, "first")
    # The product puts its own function in this place (host/_platform/process_launcher.py).
    recorder.take_again = lambda: take_over_starts(recorder, folder, lambda: test)
    recorder.take_again()
    os.register_at_fork(after_in_child=lambda: _tell(recorder, folder, test, "forked"))


# ------------------------------------------------------------------ the plugin


class _Plugin:
    """In each process that runs tests: one record for every stretch of tests of one file."""

    def __init__(self, folder: str) -> None:
        self.folder = folder
        self.test = ""
        self.tests = 0
        self.recorder = Recorder(_OF_TESTS)
        self.recorder.begin()
        self.process = os.getpid()
        self.stream = open(os.path.join(folder, f"process-{self.process}"), "ab")
        atexit.register(self._write)
        os.register_at_fork(after_in_child=self._forked)

    def _forked(self) -> None:
        # Its memory is lost with it, so it writes what it executes from here on.
        self.process = 0
        try:
            _tell(self.recorder, self.folder, self.test, "forked")
        except OSError:
            return

    def _write(self) -> None:
        import pickle

        if self.process != os.getpid():
            return
        recorder = self.recorder
        found = recorder.taken()
        pickle.dump({"test": self.test, "tests": self.tests, "found": found,
                     "python": recorder.python_started, "others": recorder.others_started}, self.stream)
        self.stream.flush()
        self.tests = recorder.python_started = recorder.others_started = 0

    def pytest_sessionstart(self, session) -> None:
        self.session = session

    def pytest_collection_finish(self) -> None:
        """The fixtures of ``tests/conftest.py`` that run without being asked for."""
        manager = getattr(self.session, "_fixturemanager", None)
        named = getattr(manager, "_nodeid_autousenames", {})
        unasked = {name for place in ("", "tests") for name in named.get(place, ())}
        for name in unasked:
            for one in manager._arg2fixturedefs.get(name, ()):
                code = getattr(getattr(one, "func", None), "__code__", None)
                if code is not None and code.co_filename == os.path.join(ROOT, "tests", "conftest.py"):
                    self.recorder.common.add(id(code))

    def pytest_collectstart(self, collector) -> None:
        """Files can be imported between tests (``tests/support/files_on_demand.py``): that is no test's."""
        if collector is self.session and self.test:
            self._write()
            self.test = ""

    def pytest_runtest_logstart(self, nodeid) -> None:
        test = nodeid.partition("::")[0]
        if test != self.test:
            self._write()
            self.test = test
            if lines := sys.modules.get("linecache"):
                lines.clearcache()  # or the next test that reads a source would not open it
            take_over_starts(self.recorder, self.folder, lambda: self.test)
        self.tests += 1

    def pytest_sessionfinish(self) -> None:
        self._write()


class _Outcomes:
    """In the process that hears of every test: how many ran in each file, and how."""

    def __init__(self, folder: str) -> None:
        self.folder = folder
        self.files: dict[str, dict[str, int]] = {}

    def pytest_runtest_logreport(self, report) -> None:
        counted = self.files.setdefault(report.nodeid.partition("::")[0], {"tests": 0, "failed": 0, "skipped": 0})
        counted["tests"] += report.when == "setup"
        counted["failed"] += report.failed
        counted["skipped"] += report.skipped and not hasattr(report, "wasxfail")

    def pytest_sessionfinish(self) -> None:
        import json

        with open(os.path.join(self.folder, "outcomes.json"), "w", encoding="utf-8") as stream:
            json.dump(self.files, stream)


def pytest_configure(config) -> None:
    if _FOLDER and not hasattr(config, "workerinput"):
        config.pluginmanager.register(_Outcomes(_FOLDER))
    plugin = _PLUGIN
    if _FOLDER and plugin is None and not hasattr(config, "workerinput") and not getattr(config.option, "numprocesses", None):
        plugin = _started(_FOLDER)
    if plugin is not None:
        config.pluginmanager.register(plugin)
        # A pytest that a test starts is not this run.
        os.environ.pop(FOLDER_VARIABLE, None)


_POSSIBLE = hasattr(sys, "monitoring") and hasattr(os, "register_at_fork")
_FOLDER = os.environ.get(FOLDER_VARIABLE, "") if _POSSIBLE and __name__ != "_openprogram_record_executed" else ""
# In a process of pytest-xdist from the start, before tests/conftest.py imports the product.
_PLUGIN = _started(_FOLDER) if _FOLDER and "PYTEST_XDIST_WORKER" in os.environ else None
