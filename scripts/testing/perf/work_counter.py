"""Counts the work a Worker does, inside the Worker's own process.

``python -m scripts.testing.perf.work_counter <folder> worker run`` starts
``openprogram`` with these counters in place and answers the driver
(``work_paths.py``): a line on standard input asks, a file in ``<folder>`` holds
the answer. Nothing in the product knows about it.

Counted are things the code decides and the load of the machine does not:

========================  ====================================================
``files_opened``          files opened from Python (module files left out)
``bytes_read``            bytes read from them
``bytes_written``         bytes written to them
``fsyncs``                writes waited for until they are on the disk
``nodes_read``            messages, replies and calls read from a conversation's record
``sql_statements``        statements SQLite ran
``git_processes``         Git started
``other_processes``       any other program started
``modules``               modules imported
``modules_total``         those imported by all threads and requests together
``modules_on_loop``       those imported by the event loop's thread while it ran
``network``               connections asked for outside this computer (refused)
``python_calls``          Python functions entered
========================  ====================================================

Each count keeps who caused it: the innermost function of ``openprogram/``
on the stack, or for calls the function itself.
"""
from __future__ import annotations

import asyncio
import builtins
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from concurrent.futures import ThreadPoolExecutor
import faulthandler
import io
import json
import os
from pathlib import Path
import re
import signal
import socket
import sqlite3
import sys
import threading
import time

PRODUCT = str(Path(__file__).resolve().parents[3] / "openprogram") + os.sep
#: Functions counted by name. A renamed one stops the check instead of counting nothing.
WATCHED = {"nodes_read": ("openprogram.state.store.session.record_form", "call_of_row")}
#: A source checkout rebuilds its documentation when a page is newer than the site: the
#: checkout's own matter, a minute of work or none.
LEFT_OUT = ("openprogram.interfaces.server.routes.docs", "_maybe_rebuild")
_LOOPBACK = ("127.", "::1", "localhost", "0.0.0.0")


#: What the running code works for: a path the driver measures, or none.
ORIGIN: ContextVar[str | None] = ContextVar("openprogram_work_origin", default=None)

#: The counter's own threads, which are not the Worker's work.
OWN = "(the counter)"
#: What threads do that nobody waits for before the port is open. How much of
#: it falls before that moment depends on the machine, so it is counted apart.
BESIDE = "(beside the start)"
#: Asks for what every origin did together.
EVERYONE = "(everyone)"
#: The threads the port waits for: the main one and the Server's.
ON_THE_WAY = {"MainThread", "openprogram-visualizer"}
WINDOW_SECONDS = 2.0


class Counts:
    """``{origin: {metric: Counter(contributor)}}`` for what happened since the last take."""

    def __init__(self) -> None:
        self.lock = threading.RLock()  # a collection inside a count can close a file
        self.events: dict[str, dict[str, Counter]] = {}
        # Written only by the thread it belongs to, so that no call is lost
        # and none waits: {thread: {origin: {code: calls}}}.
        self.calls: dict[int, dict[str, dict]] = {}
        #: The origin of work nothing asked for: the start until the port answers, then the background.
        self.unasked = "start"
        self.changes: Counter = Counter()
        #: Requests, threads and pool jobs at work for each origin.
        self.working: Counter = Counter()
        #: What the background did in each stretch of ``WINDOW_SECONDS``.
        self.windows: list[dict] = []

    def add(self, metric: str, amount: int = 1, by: str | None = None) -> None:
        origin = ORIGIN.get() or self.unasked
        by = by or caller()
        with self.lock:
            self.changes[origin] += 1
            self.events.setdefault(origin, {}).setdefault(metric, Counter())[by] += amount

    def entered(self, code, _offset):
        if code.co_filename == __file__:
            return sys.monitoring.DISABLE  # the counting is not the Worker's work
        thread = threading.get_ident()
        origins = self.calls.get(thread)
        if origins is None:
            origins = self.calls[thread] = {}
        origin = ORIGIN.get() or self.unasked
        calls = origins.get(origin)
        if calls is None:
            calls = origins[origin] = {}
        calls[code] = calls.get(code, 0) + 1

    @contextmanager
    def at_work(self, origin: str | None):
        token = ORIGIN.set(origin)
        with self.lock:
            self.working[origin] += 1
        try:
            yield
        finally:
            with self.lock:
                self.working[origin] -= 1
            ORIGIN.reset(token)

    def seen(self, origin: str) -> tuple[int, int]:
        """Grows with everything ``origin`` does."""
        return self.changes[origin], sum(
            sum(list(origins[origin].values())) for origins in list(self.calls.values()) if origin in origins)

    def take(self, *wanted: str) -> dict[str, dict[str, int]]:
        """What was counted for the ``wanted`` origins, together."""
        events: dict[str, Counter] = {}
        with self.lock:
            for origin in wanted:
                for metric, by in self.events.get(origin, {}).items():
                    events.setdefault(metric, Counter()).update(by)
        calls: Counter = Counter()
        for origins in list(self.calls.values()):
            for origin in wanted:
                for code, count in list(origins.get(origin, {}).items()):
                    calls[code] += count
        entered: Counter = Counter()
        for code, count in calls.items():
            entered[label(code)] += count
            for metric, (module, function) in WATCHED.items():
                if code.co_name == function and code.co_filename.endswith(module.replace(".", os.sep) + ".py"):
                    events.setdefault(metric, Counter())[label(code)] += count
        events["python_calls"] = entered
        return {metric: dict(by) for metric, by in events.items()}

    def take_all(self) -> dict[str, dict[str, int]]:
        """What every origin did, each contributor with what it worked for."""
        together: dict[str, dict[str, int]] = {}
        for origin in list(self.events):
            if origin == OWN:
                continue
            for metric, by in self.take(origin).items():
                if metric != "python_calls":  # thousands of names, and waiting loops count with the time that passed
                    together.setdefault(metric, {}).update({f"{name} for {origin}": count for name, count in by.items()})
        return together


def label(code) -> str:
    name = code.co_filename
    if name.startswith(PRODUCT):
        # Spelled as in the budgets, which every system shares.
        return f"openprogram/{name[len(PRODUCT):].replace(os.sep, '/')} {code.co_qualname}"
    return f"{'/'.join(name.rsplit(os.sep, 2)[-2:])} {code.co_qualname}"


def caller() -> str:
    """The innermost function of the product on this thread's stack."""
    frame = sys._getframe(1)
    while frame is not None:
        if frame.f_code.co_filename.startswith(PRODUCT):
            return label(frame.f_code)
        frame = frame.f_back
    return "(outside openprogram)"


COUNTS = Counts()


class _CountedFile(io.FileIO):
    """A file whose bytes are counted where they leave the operating system."""

    by = ""

    def readinto(self, buffer):
        got = super().readinto(buffer)
        if got:
            COUNTS.add("bytes_read", got, self.by)
        return got

    def readall(self):
        data = super().readall()
        if data:
            COUNTS.add("bytes_read", len(data), self.by)
        return data

    def read(self, size=-1):
        data = super().read(size)
        if data:
            COUNTS.add("bytes_read", len(data), self.by)
        return data

    def write(self, data):
        wrote = super().write(data)
        if wrote:
            COUNTS.add("bytes_written", wrote, self.by)
        return wrote


def counted_open(file, mode="r", buffering=-1, encoding=None, errors=None, newline=None, closefd=True, opener=None):
    """``open`` built from the same parts, on a counted file at the bottom."""
    by = caller()
    COUNTS.add("files_opened", 1, by)
    binary = "b" in mode
    kinds = [kind for kind in "rwax" if kind in mode]
    if len(kinds) != 1 or set(mode) - set("rwaxbt+") or (binary and (encoding or errors or newline)):
        return _open(file, mode, buffering, encoding, errors, newline, closefd, opener)  # raises as it should
    if not isinstance(file, int):
        file = os.fspath(file)
    raw = _CountedFile(file, kinds[0] + ("+" if "+" in mode else ""), closefd, opener)
    raw.by = by
    try:
        if buffering == 0 and binary:
            return raw
        size = io.DEFAULT_BUFFER_SIZE if buffering in (-1, 1) else buffering
        kind = io.BufferedRandom if "+" in mode else io.BufferedReader if kinds[0] == "r" else io.BufferedWriter
        buffered = kind(raw, size)
        if binary:
            return buffered
        text = io.TextIOWrapper(buffered, encoding, errors, newline, buffering == 1)
        text.mode = mode
        return text
    except BaseException:
        raw.close()
        raise


_open = io.open


class _CountedImports:
    """First on ``sys.meta_path``: sees every module not loaded yet, and finds none."""

    def find_spec(self, name, _path=None, _target=None):
        own = name.startswith("openprogram")
        COUNTS.add("modules", 1, ".".join(name.split(".")[:3]) if own else f"libraries of {caller().partition(' ')[0]}")
        # Who imports a library first is chance; what is imported in the end is not.
        COUNTS.add("modules_total", 1, ".".join(name.split(".")[:3 if own else 1]))
        if asyncio._get_running_loop() is not None:
            COUNTS.add("modules_on_loop", 1, f"{name} (by {caller()})")
        return None


def _audit(event: str, arguments: tuple) -> None:
    if event == "subprocess.Popen":
        command = arguments[1]
        first = command if isinstance(command, str) else str(command[0])
        git = os.path.basename(first).removesuffix(".exe") == "git"
        COUNTS.add("git_processes" if git else "other_processes", 1,
                   f"{os.path.basename(first)} (by {caller()})")
    elif event in ("socket.connect", "socket.getaddrinfo"):
        host = arguments[1][0] if event == "socket.connect" and isinstance(arguments[1], tuple) else arguments[0]
        if isinstance(host, str) and not host.startswith(_LOOPBACK) and not (event == "socket.connect" and "/" in host):
            COUNTS.add("network", 1, f"{host} (by {caller()})")
            raise ConnectionRefusedError("the work counter lets nothing leave this computer")
    elif event in ("socket.bind", "socket.sendto") and arguments[0].type == socket.SOCK_DGRAM:
        # Other Workers on the local network announce themselves to each other: this one
        # neither answers to their announcements nor makes itself known to a person's own.
        if isinstance(arguments[1], tuple) and not str(arguments[1][0]).startswith(_LOOPBACK[:3]):
            raise ConnectionRefusedError("the work counter lets nothing leave this computer")


def _statement(_text: str) -> None:
    COUNTS.add("sql_statements")


def _connected(*arguments, **named):
    connection = _connect(*arguments, **named)
    connection.set_trace_callback(_statement)
    return connection


_connect = sqlite3.connect


def install() -> None:
    """Put every counter in place; before the first import of ``openprogram``."""
    if sys.version_info < (3, 12):
        raise SystemExit("the work counters need Python 3.12 (sys.monitoring)")
    io.open = builtins.open = counted_open
    real = {name: getattr(os, name) for name in ("open", "read", "pread", "write", "fsync")}

    def opened(path, flags, *rest, **named):
        COUNTS.add("files_opened")
        return real["open"](path, flags, *rest, **named)

    def reading(name):
        def read(descriptor, *rest):
            data = real[name](descriptor, *rest)
            COUNTS.add("bytes_read", len(data))
            return data
        return read

    def write(descriptor, data):
        wrote = real["write"](descriptor, data)
        COUNTS.add("bytes_written", wrote)
        return wrote

    def fsync(descriptor):
        COUNTS.add("fsyncs")
        return real["fsync"](descriptor)

    os.open, os.read, os.pread, os.write, os.fsync = opened, reading("read"), reading("pread"), write, fsync
    sqlite3.connect = sqlite3.dbapi2.connect = _connected
    sys.addaudithook(_audit)
    sys.meta_path.insert(0, _CountedImports())
    monitoring = sys.monitoring
    monitoring.use_tool_id(monitoring.PROFILER_ID, "openprogram-work")
    monitoring.register_callback(monitoring.PROFILER_ID, monitoring.events.PY_START, COUNTS.entered)
    monitoring.set_events(monitoring.PROFILER_ID, monitoring.events.PY_START)


def settle(origin: str, quiet: float, limit: float) -> bool:
    """Until ``origin`` did nothing for ``quiet`` seconds and nothing is at work for it.

    What it started for good (a watcher of the conversation just opened) goes
    on waiting under its name: with that alone left, four times ``quiet``."""
    deadline = time.monotonic() + limit
    since, seen = time.monotonic(), None
    while time.monotonic() < deadline:
        now = COUNTS.seen(origin)
        idle = time.monotonic() - since
        if now != seen:
            since, seen = time.monotonic(), now
        elif idle >= quiet and (COUNTS.working[origin] <= 0 or idle >= 4 * quiet):
            return True
        time.sleep(0.03)
    return False


def _watch_background() -> None:
    """Keep what the background did, window by window, for the driver to judge the idle Worker."""
    ORIGIN.set(OWN)
    before: dict[str, dict[str, int]] = {}
    while True:
        time.sleep(WINDOW_SECONDS)
        now = COUNTS.take("background", BESIDE)
        COUNTS.windows.append({
            metric: {name: count - before.get(metric, {}).get(name, 0) for name, count in by.items()
                     if count != before.get(metric, {}).get(name, 0)}
            for metric, by in now.items()})
        before = now


def _carry_origin() -> None:
    """Threads and pools go on working for what started them, as tasks and callbacks of asyncio do."""
    start, submit = threading.Thread.start, ThreadPoolExecutor.submit

    def started(thread):
        origin, run = ORIGIN.get(), thread.run
        if origin is None and COUNTS.unasked == "start" and thread.name not in ON_THE_WAY:
            origin = BESIDE
        if origin is not None:
            def run_for():
                with COUNTS.at_work(origin):
                    run()
            thread.run = run_for
        return start(thread)

    def submitted(pool, function, /, *arguments, **named):
        origin = ORIGIN.get()

        def run():
            with COUNTS.at_work(origin):
                return function(*arguments, **named)
        # The pool's own threads outlive what asked for the first of them.
        token = ORIGIN.set(None)
        try:
            return submit(pool, run)
        finally:
            ORIGIN.reset(token)

    threading.Thread.start, ThreadPoolExecutor.submit = started, submitted


def _name_requests() -> None:
    """Once the Server is loaded: what a request does is counted for the path the driver named in it."""
    from openprogram.interfaces.server.server_runtime import websocket_dispatch
    from openprogram.interfaces.server.ws_delivery import QueuedWebSocket
    from starlette.applications import Starlette

    served, commanded, enqueue = Starlette.__call__, websocket_dispatch._run_command, QueuedWebSocket._enqueue

    async def serve(app, scope, receive, send):
        named = dict(scope.get("headers") or ()).get(b"x-work-path")
        if named is None:
            return await served(app, scope, receive, send)

        async def sent(message):
            if message["type"] == "http.response.body" and message.get("body"):
                COUNTS.add("http_bytes", len(message["body"]), scope["path"])
            await send(message)

        if scope["type"] == "websocket":  # as long as the connection, not as the path
            ORIGIN.set(named.decode())
            return await served(app, scope, receive, send)
        with COUNTS.at_work(named.decode()):
            return await served(app, scope, receive, sent)

    async def command(ws, cmd):
        with COUNTS.at_work(cmd.pop("work_path", None)):
            return await commanded(ws, cmd)

    def enqueued(ws, payload, waiter=None, **named):
        text = payload if isinstance(payload, str) else payload.payload
        kinds = re.findall(r'"type": ?"([a-z_.]+)"', text[:400])[:2]
        kind = " ".join(kinds if kinds[:1] == ["chat_response"] else kinds[:1])
        COUNTS.add("frames", 1, kind)
        COUNTS.add("frame_bytes", len(text), kind)
        return enqueue(ws, payload, waiter, **named)

    Starlette.__call__, websocket_dispatch._run_command, QueuedWebSocket._enqueue = serve, command, enqueued


def _at_the_port() -> None:
    """Keep what the start did at the moment the port is open; the rest is background."""
    create = asyncio.base_events.BaseEventLoop.create_server

    async def created(loop, *arguments, **named):
        server = await create(loop, *arguments, **named)
        if COUNTS.unasked == "start":
            COUNTS.unasked = "background"
            _name_requests()
            check_names()
        return server

    asyncio.base_events.BaseEventLoop.create_server = created


def _own_questions():
    """The driver's pipe under another number: a child of the Worker that inherits standard
    input can change how reads of it behave (Node makes it non-blocking)."""
    questions = os.fdopen(os.dup(0), encoding="utf-8")
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)
    return questions


def _over(names: list[str], limit: float) -> bool:
    """Until none of the threads ``names`` runs any more."""
    deadline = time.monotonic() + limit
    while {thread.name for thread in threading.enumerate()} & set(names):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def _answer(questions, folder: Path) -> None:
    ORIGIN.set(OWN)
    for number, line in enumerate(questions):
        request = json.loads(line)
        settled = _over(request.get("over", ()), request["limit"])
        if settled and request.get("quiet"):
            settled = settle(request["path"], request["quiet"], request["limit"])
        # A module is loaded once, by whichever thread needs it first: only all of them together stand still.
        if request.get("apart"):
            counts = COUNTS.take_all()
        elif request["path"] == EVERYONE:
            counts = COUNTS.take(*(origin for origin in list(COUNTS.events) if origin != OWN))
        else:
            counts = COUNTS.take(request["path"])
            counts.pop("modules_total", None)
        partial = folder / f"{number}.partial"
        with _open(partial, "w", encoding="utf-8") as stream:
            json.dump({"settled": settled, "counts": counts,
                       **({"windows": COUNTS.windows} if request.get("windows") else {})}, stream)
        os.replace(partial, folder / f"{number}.json")
    os._exit(0)  # the driver is gone


def check_names() -> None:
    """A renamed function would count nothing for ever, so that ends the Worker instead."""
    for module, function in (*WATCHED.values(), LEFT_OUT):
        if not callable(getattr(sys.modules.get(module), function, None)):
            print(f"the work check needs {module}.{function}, which is gone: name its successor "
                  "in scripts/testing/perf/work_counter.py", file=sys.stderr, flush=True)
            os._exit(3)
    module, function = LEFT_OUT
    setattr(sys.modules[module], function, lambda: None)


def main() -> None:
    folder = Path(sys.argv[1])
    arguments = sys.argv[2:]
    if hasattr(signal, "SIGUSR1"):  # the driver asks where a Worker that does not answer stands
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    questions = _own_questions()
    install()
    _carry_origin()
    _at_the_port()
    threading.Thread(target=_answer, args=(questions, folder), name="work-counter", daemon=True).start()
    threading.Thread(target=_watch_background, name="work-windows", daemon=True).start()
    sys.argv = ["openprogram", *arguments]
    import runpy

    runpy.run_module("openprogram", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
