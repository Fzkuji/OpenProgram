"""Names what runs on the event loop's thread and waits for a disk or a database.

``scripts/checks/async_blocking.py`` reads the source and sees what a coroutine
does itself. A call hidden in a helper function is seen here, while the tests of
the server run: an audit hook (``sys.addaudithook``) reports each coroutine
that the server calls and that, on the thread of its running loop,

* opens, renames or removes a file (``file``) or lists a folder (``folder``);
* connects to a SQLite database or runs a statement (``database``);
* asks for a module that the Worker's start does not load (``import``), whether
  or not another test loaded it before: what is found must not depend on which
  tests ran first in the process.

``os.stat`` raises no event and is not seen. What a test itself does on a loop
is not reported, nor what a traceback or a log line reads.

Work that a process does once, such as opening the session store, is charged to
the coroutine that happens to need it first. The recording therefore ran every
test file alone and the folders in several orders.

What was found when the guard was introduced is recorded per coroutine in
``loop_guard_baseline.json`` and may only shrink. The product has no part of
this: the hook is installed by the tests.

    OPENPROGRAM_LOOP_GUARD_RECORD=<folder> python -m pytest tests/component/webui
    python -m tests.support.loop_guard <folder>          what was reached, against the baseline
    python -m tests.support.loop_guard <folder> --lower  remove what those tests no longer reach
"""
from __future__ import annotations

import asyncio
import builtins
from contextlib import contextmanager
import importlib
import importlib.util
import inspect
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Iterator

from scripts.checks import async_blocking

ROOT = Path(__file__).resolve().parents[2]
BASELINE = Path(__file__).with_name("loop_guard_baseline.json")
RECORD = "OPENPROGRAM_LOOP_GUARD_RECORD"
_PRODUCT = str(ROOT / "openprogram") + os.sep
_TESTS = str(ROOT / "tests") + os.sep
_KINDS = {
    "open": "file", "os.rename": "file", "os.remove": "file", "os.rmdir": "file",
    "os.listdir": "folder", "os.scandir": "folder",
    "sqlite3.connect": "database",
}
_COROUTINE = inspect.CO_COROUTINE | inspect.CO_ASYNC_GENERATOR
#: A turn runs on a loop in its own thread, where nobody else waits for it.
_SERVER = "openprogram/interfaces/"
_LOOP = os.path.join("asyncio", "events.py")
#: Reading source lines for a traceback, and writing the log, which is synchronous by design.
_LEFT_OUT = (os.sep + "linecache.py", os.sep + os.path.join("logging", "__init__.py"))


class Reached:
    """What was reached: ``{(file, "coroutine kind"): {what it opened or imported: where the call is}}``."""

    def __init__(self) -> None:
        self.sites: dict[tuple[str, str], dict[str, str]] = {}

    def add(self, kind: str, detail: str) -> None:
        found = _caller(sys._getframe(1))
        if found is not None:
            where, name, site = found
            self.sites.setdefault((where, f"{name} {kind}"), {}).setdefault(detail[:120], site)


def _caller(frame) -> tuple[str, str, str] | None:
    """(file, coroutine, call site) for work under a coroutine or loop callback of the server."""
    site = nearest = None
    waits = server = False
    while frame is not None:
        code = frame.f_code
        name = code.co_filename
        if name.startswith("<frozen importlib") or code.co_name == "<module>":
            # What loading a module does belongs to the statement that asked for it,
            # which is judged by itself: whether this load is the first depends on the tests before.
            return None
        elif name.startswith(_PRODUCT):
            where = name[len(str(ROOT)) + 1:].replace(os.sep, "/")
            # At the coroutine or outside it: a turn's loop also calls the server's listeners.
            server = where.startswith(_SERVER) or (waits and server)
            if not waits:
                site = site or f"{where}:{frame.f_lineno} {code.co_qualname}"
                nearest = where, code.co_qualname
                waits = bool(code.co_flags & _COROUTINE)
        elif name.endswith(_LOOP) and code.co_name == "_run":
            break  # below is who started the loop, such as the thread of a turn
        elif name.endswith(_LEFT_OUT) or (name.startswith(_TESTS) and name != __file__ and not waits):
            return None
        frame = frame.f_back
    if nearest is None or not server:
        return None
    return *nearest, site


_now: Reached | None = None
_installed = False


def _hook(event: str, arguments: tuple) -> None:
    if _now is None:
        return
    kind = _KINDS.get(event)
    if kind is None or asyncio._get_running_loop() is None:
        return
    _now.add(kind, str(arguments[0]) if arguments else "")


def _statement(text: str) -> None:
    if _now is not None and asyncio._get_running_loop() is not None:
        _now.add("database", " ".join(text.split()))


def _connect(*arguments, **named):
    connection = _real_connect(*arguments, **named)
    connection.set_trace_callback(_statement)
    return connection


def _asks(caller) -> bool:
    """Whether the product asks for a module; what a library loads by itself is its own."""
    return (_now is not None and asyncio._get_running_loop() is not None
            and caller.f_code.co_filename.startswith(_PRODUCT))


def _asked_for(module: str) -> None:
    if module.partition(".")[0] not in sys.stdlib_module_names:
        _now.add("import", module)


def _import(name, globals=None, locals=None, fromlist=(), level=0):
    module = _real_import(name, globals, locals, fromlist, level)
    if _asks(sys._getframe(1)):
        if not fromlist:
            _asked_for(name)
        else:
            base = getattr(module, "__name__", name)
            for asked in (base, *(f"{base}.{item}" for item in fromlist)):
                if asked in sys.modules:  # the rest are names inside the module
                    _asked_for(asked)
    return module


def _import_module(name, package=None):
    module = _real_import_module(name, package)
    if _asks(sys._getframe(1)):
        _asked_for(module.__name__)
    return module


_real_connect = sqlite3.connect
_real_import = builtins.__import__
_real_import_module = importlib.import_module


@contextmanager
def watching() -> Iterator[Reached]:
    """Collect what the enclosed code reaches on a loop's thread."""
    global _now, _installed
    if not _installed:
        sys.addaudithook(_hook)
        sqlite3.connect = _connect  # a statement raises no audit event
        builtins.__import__ = _import  # an audit event comes with the first load only
        importlib.import_module = _import_module
        _installed = True
    before, _now = _now, Reached()
    try:
        yield _now
    finally:
        _now = before


def load_baseline() -> async_blocking.Baseline:
    return async_blocking.load_baseline(BASELINE.read_text(encoding="utf-8") if BASELINE.is_file() else None)


_started: frozenset[str] | None = None


def _start_loads(kept: Path) -> frozenset[str]:
    """``startup_modules``, with the imports of each file kept beside the bytecode:
    parsing 600 files takes 1.7 s, and every process that runs tests of the server asks."""
    code = Path(async_blocking.__file__).stat()
    reader = f"{code.st_mtime_ns} {code.st_size}"
    try:
        with io.open(kept, encoding="utf-8") as file:
            saved = json.load(file)
        read = saved["read"] if saved["reader"] == reader else {}
    except (OSError, ValueError, KeyError, TypeError):
        read = {}
    before = {name: entry[:2] for name, entry in read.items()}
    loaded = async_blocking.startup_modules(read=read)
    if not sys.dont_write_bytecode and before != {name: entry[:2] for name, entry in read.items()}:
        own = kept.with_name(f"{kept.name}.{os.getpid()}")
        try:
            kept.parent.mkdir(parents=True, exist_ok=True)
            with io.open(own, "w", encoding="utf-8") as file:
                json.dump({"reader": reader, "read": read}, file)
            os.replace(own, kept)
        except OSError:
            own.unlink(missing_ok=True)  # it is read again by the next process
    return loaded


def _not_at_start(modules: dict[str, str]) -> dict[str, str]:
    """Reading what the start loads takes a while, so it is done when an import was found.

    Of another package only the modules named in the product's source are known,
    so one that the start uses counts as loaded with all its parts."""
    global _started
    if _started is None:
        loaded = _start_loads(Path(importlib.util.cache_from_source(__file__)).with_name("loop_guard.start.json"))
        _started = loaded | {module.partition(".")[0] for module in loaded}
    return {module: site for module, site in modules.items()
            if module not in _started
            and (module.startswith("openprogram.") or module.partition(".")[0] not in _started)}


def waits(reached: Reached, baseline: async_blocking.Baseline | None = None) -> list[tuple[str, str, str]]:
    """(file, "coroutine kind", call site) for what was reached and the baseline does not have."""
    lines = []
    for (path, name), calls in sorted(reached.sites.items()):
        if name in (baseline or {}).get(path, {}):
            continue
        if name.endswith(" import"):
            calls = _not_at_start(calls)
        lines += [(path, name, f"{site} [{detail}]") for detail, site in list(calls.items())[:1]]
    return lines


def new_in(reached: Reached, baseline: async_blocking.Baseline) -> list[str]:
    """What a test fails with. While recording, everything is written down and nothing fails."""
    folder = os.environ.get(RECORD)
    if not folder:
        return [f"{path}: {name} at {where}" for path, name, where in waits(reached, baseline)]
    Path(folder).mkdir(parents=True, exist_ok=True)
    # Not the builtin, which a test may have replaced.
    with io.open(Path(folder) / f"{os.getpid()}.jsonl", "a", encoding="utf-8") as file:
        file.writelines(json.dumps(line) + "\n" for line in waits(reached))
    return []


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="python -m tests.support.loop_guard")
    parser.add_argument("folder", type=Path, help=f"what {RECORD} named")
    parser.add_argument("--lower", action="store_true", help="remove the entries these tests did not reach")
    parser.add_argument("--record", action="store_true", help="write what was reached as the baseline")
    arguments = parser.parse_args()
    reached: async_blocking.Baseline = {}
    for file in arguments.folder.glob("*.jsonl"):
        for line in file.read_text(encoding="utf-8").splitlines():
            path, name, where = json.loads(line)
            if name not in reached.setdefault(path, {}):
                reached[path][name] = 1
                print(f"{path}: {name} at {where}")
    baseline = load_baseline()
    if arguments.record:
        BASELINE.write_text(async_blocking.format_baseline(reached), encoding="utf-8", newline="\n")
    elif arguments.lower:
        kept = async_blocking.lower(baseline, reached, baseline)
        BASELINE.write_text(async_blocking.format_baseline(kept), encoding="utf-8", newline="\n")
    raised, lowered = async_blocking.compare(reached, baseline, {*reached, *baseline})
    print(f"{len(raised)} not in the baseline, {len(lowered)} of the baseline not reached")
    return 1 if raised and not arguments.record else 0


if __name__ == "__main__":
    sys.exit(main())
