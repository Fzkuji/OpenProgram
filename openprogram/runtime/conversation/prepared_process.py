"""A process that has loaded the runtime and waits for one Program call.

A Program runs in a process of its own (``process_runner``). Starting one costs
the interpreter and about 1,100 modules before the first line of the Program.
Once a Worker has run a Program it keeps one process that has done this
already. It takes one call, runs it and ends, as every other does; the next one
is prepared after that. So no state of one call can reach another.

The process is made of what it read while it loaded: source files, settings,
folders of Programs. It notes each with its time and size, and says so when one
of them is different at the time of the call. The Worker compares what a new
process would inherit: environment, working directory, import path. On any
difference the process is ended and the call starts one as before.

It loads code and nothing else: no database, no connection, no thread, and no
command except Git for the owner's own Program packages. Everything of the
call, permissions, sandbox, model, conversation, comes with the assignment,
through the entry a new process has too (``process_runner._child_entry``).

:func:`allow` turns this on for the Worker. There is one such process at most,
none before the first call, and none ``IDLE_SECONDS`` after the last.
"""
from __future__ import annotations

import atexit
import importlib
import logging
import multiprocessing as mp
import os
import sys
import threading
import time
from collections.abc import Sequence
from typing import Any

_log = logging.getLogger(__name__)

#: How long a prepared process waits for a call. It holds about 100 MB.
IDLE_SECONDS = 300.0
#: How long a call waits for a process that is still loading. A new one would begin later and load the same,
#: so this only ends one that hangs.
_LOADED_WITHIN = 60.0

_lock = threading.Lock()
_allowed = False
_starting = False
_waiting: "PreparedProcess | None" = None
#: The modules the last call needed, without those its Program imported (``loaded_modules``).
_modules: tuple[str, ...] = ()


# -- in the process of a call ---------------------------------------------------

_MODULES = "__op_loaded_modules__"
_before_the_program: list[str] = []


def loaded_modules(*, ended: bool = False) -> dict[str, Any]:
    """What this call has loaded, for the parent. Said when its Program begins, and when it has ended.

    What a Program imports is its own matter. At its end only the layers below
    the Programs count: those that record and show a call load while it runs.
    """
    names = [name for name in sys.modules if name not in ("__main__", "__mp_main__")]
    if not ended:
        _before_the_program.extend(names)
        return {_MODULES: names}
    if not _before_the_program:
        return {_MODULES: []}   # no Agent method began, so what its Program imported cannot be told from the rest
    before = set(_before_the_program)
    return {_MODULES: _before_the_program + [
        name for name in names if name not in before
        and name.startswith("openprogram.") and not name.startswith("openprogram.programs.")]}


# -- in the prepared process ----------------------------------------------------


class _Sources:
    """The files and folders this process was made from, as they were when it read them."""

    def __init__(self, begun: int) -> None:
        self._begun = begun
        self._stamps: dict[str, tuple[int, ...] | None] = {}
        self._noting = True
        sys.addaudithook(self._note)    # it cannot be taken out again, and does nothing once loading is over

    def _note(self, event: str, arguments: tuple[Any, ...]) -> None:
        if not self._noting:
            return
        if event == "open":
            path, _mode, flags = arguments
            if flags & (os.O_WRONLY | os.O_RDWR):
                return
        elif event in ("os.listdir", "os.scandir"):
            path = arguments[0] or "."
        else:
            return
        if isinstance(path, (str, bytes, os.PathLike)):
            self.add(path)

    def add(self, path: str | bytes | os.PathLike) -> None:
        """Count ``path`` too; it need not exist."""
        name = os.path.abspath(os.fsdecode(path))
        if name not in self._stamps:
            self._stamps[name] = _stamp(name)

    def loaded(self) -> None:
        """Loading is over. The source of a module counts too: its compiled form is what was opened."""
        self._noting = False
        for module in list(sys.modules.values()):
            source = getattr(module, "__file__", None)
            if isinstance(source, str) and source not in self._stamps:
                stamp = _stamp(source)
                # Changed while this process was starting: which of the two forms it read is not known.
                self._stamps[source] = (0,) if stamp is not None and max(stamp[:2]) >= self._begun else stamp

    def changed(self) -> str:
        """One file or folder that is not as it was, or ""."""
        return next((name for name, stamp in self._stamps.items() if _stamp(name) != stamp), "")


def _stamp(path: str) -> tuple[int, ...] | None:
    try:
        found = os.stat(path)
    except (OSError, ValueError):
        return None
    return found.st_mtime_ns, found.st_ctime_ns, found.st_size, found.st_ino


def _load(links: Sequence[str], modules: Sequence[str], begun: int) -> _Sources:
    """Import what a call needs before its Program begins, and nothing more."""
    sources = _Sources(begun)
    from openprogram.state.paths import get_config_path
    from openprogram.state.program_directory import catalog_path, programs_root

    # Loading may only ask whether these exist, which it does not open them for.
    for path in (get_config_path(), programs_root(), catalog_path()):
        sources.add(path)
    from openprogram.runtime import program_host
    from openprogram.runtime.conversation import process_runner

    program_host.host()
    process_runner._import_link_registrations(list(links))
    for name in modules:
        if name not in sys.modules:
            try:
                importlib.import_module(name)
            except Exception:  # noqa: BLE001 - one made at run time; the call makes its own
                _log.debug("%s is not loaded in advance", name, exc_info=True)
    sources.loaded()
    return sources


def _child(
    channel: Any, event_queue: Any, answer_queue: Any, stop_queue: Any, links: list[str], modules: Sequence[str],
    begun: int,
) -> None:
    """Load the runtime, answer whether it is still what a new process would load, and run one call."""
    try:
        os.setpgrp()    # from the start: whoever ends it ends the whole group
    except (AttributeError, OSError):
        _log.debug("the prepared process has no group of its own", exc_info=True)
    from openprogram.host._platform import process_launcher
    process_launcher.install()
    os.environ["OPENPROGRAM_IN_AGENTIC_SUBPROCESS"] = "1"
    sources = _load(links, modules, begun)
    from openprogram.runtime import program_host
    from openprogram.runtime.conversation import process_runner

    try:
        tool_name = channel.recv()
        reason = sources.changed()
        if not reason and program_host.host().get(tool_name) is None:
            reason = f"the Program {tool_name}"
        channel.send(reason)
        if reason:
            return
        arguments = channel.recv()
    except (EOFError, OSError):
        return      # given up, or the Worker is gone
    channel.close()
    call, parent_call_id, context = arguments
    process_runner._child_entry(*call, event_queue, parent_call_id, answer_queue, stop_queue, *context)


# -- in the Worker --------------------------------------------------------------


class PreparedProcess:
    """One process that waits, with the queues it was started with."""

    def __init__(self, modules: Sequence[str]) -> None:
        from openprogram.runtime.conversation.process_runner import _link_registration_modules

        context = mp.get_context("spawn")
        self._links = _link_registration_modules()
        self._inherited = _inherited(self._links)
        self._channel, theirs = context.Pipe()
        self.event_queue, self.answer_queue, self.stop_queue = context.Queue(), context.Queue(), context.Queue()
        self.process = context.Process(
            target=_child, name="program-prepared", daemon=False,   # a daemon could not start processes itself
            args=(theirs, self.event_queue, self.answer_queue, self.stop_queue, self._links, list(modules),
                  time.time_ns()))
        self.process.start()
        theirs.close()
        self.expiry = threading.Timer(IDLE_SECONDS, _expire, (self,))
        self.expiry.daemon = True
        self.expiry.start()

    def is_current(self, tool_name: str, cancel_event: Any = None) -> bool:
        """Whether it is what a new process would be, for this Program. Nothing has run in it yet."""
        from openprogram.runtime.conversation.process_runner import _link_registration_modules

        now = _inherited(_link_registration_modules())
        if self._inherited != now:
            _log.info("a new process for %s: %s changed since the prepared one was started", tool_name,
                      ", ".join(name for name in now if now[name] != self._inherited.get(name)))
            return False
        until = time.monotonic() + _LOADED_WITHIN
        try:
            self._channel.send(tool_name)
            while not self._channel.poll(0.05):
                if time.monotonic() > until or cancel_event is not None and cancel_event.is_set():
                    return False
            reason = self._channel.recv()
        except (EOFError, OSError):
            return False    # it ended by itself
        if reason:
            _log.info("a new process for %s: %s changed since the prepared one was loaded", tool_name, reason)
        return not reason

    def run(self, arguments: tuple[Any, ...]) -> bool:
        """Give it its call. ``False`` when it ended first; the call has then not begun."""
        try:
            self._channel.send(arguments)
        except OSError:
            return False
        self._channel.close()
        return True

    def discard(self) -> None:
        """End it before it had a call."""
        from openprogram.host._platform.processes import kill_process_tree

        self.expiry.cancel()
        self._channel.close()
        if self.process.is_alive() and not kill_process_tree(self.process.pid):
            self.process.kill()
        self.process.join(5)
        for queue in (self.event_queue, self.answer_queue, self.stop_queue):
            queue.close()


def _inherited(links: list[str]) -> dict[str, Any]:
    """What a new process gets from this one."""
    from multiprocessing.spawn import get_preparation_data

    given = get_preparation_data("")    # the import path, the arguments, the working directory, the main module
    return {name: list(value) if isinstance(value, list) else value for name, value in given.items()} | {
        "environment": dict(os.environ), "links": links}


def allow() -> None:
    """From now on keep a process ready after each Program call: this is a Worker."""
    global _allowed
    if not _allowed:
        _allowed = True
        # At the exit multiprocessing waits for every process that is left. What is registered last runs first, and it
        # registers when this module is imported.
        importlib.import_module("multiprocessing.util")
        atexit.register(stop)


def stop() -> None:
    """End the waiting process, and prepare no other."""
    global _allowed, _waiting
    with _lock:
        _allowed = False
        prepared, _waiting = _waiting, None
    if prepared is not None:
        prepared.discard()


def _expire(prepared: PreparedProcess) -> None:
    global _waiting
    with _lock:
        if _waiting is not prepared:
            return
        _waiting = None
    prepared.discard()


def take(tool_name: str, cancel_event: Any = None) -> PreparedProcess | None:
    """The waiting process, for one call of this Program, when a new one would be no different."""
    global _waiting
    with _lock:
        prepared, _waiting = _waiting, None
    if prepared is None:
        return None
    prepared.expiry.cancel()
    try:
        current = prepared.is_current(tool_name, cancel_event)
    except Exception:  # noqa: BLE001 - what cannot be compared counts as changed
        _log.warning("the prepared process could not be compared", exc_info=True)
        current = False
    if current:
        return prepared
    prepared.discard()
    return None


def note_modules(envelope: Any) -> bool:
    """Take what a call reported with ``loaded_modules``; the next process loads it in advance."""
    global _modules
    if not (isinstance(envelope, dict) and _MODULES in envelope):
        return False
    if envelope[_MODULES]:
        _modules = tuple(envelope[_MODULES])
    return True


def prepare_next() -> None:
    """After a call: have a process ready for the next one, started in a thread."""
    global _starting
    with _lock:
        if not _allowed or _starting or _waiting is not None:
            return
        _starting = True
    threading.Thread(target=_start, daemon=True, name="program-prepare").start()


def _start() -> None:
    global _starting, _waiting
    prepared = None
    try:
        prepared = PreparedProcess(_modules)
    except Exception:  # noqa: BLE001 - the next call starts its own
        _log.warning("no process prepared for the next Program call", exc_info=True)
    finally:
        with _lock:
            _starting = False
            if prepared is not None and _allowed and _waiting is None:
                _waiting, prepared = prepared, None
    if prepared is not None:
        prepared.discard()      # the Worker began to stop meanwhile


__all__ = ["IDLE_SECONDS", "PreparedProcess", "allow", "loaded_modules", "note_modules", "prepare_next", "stop", "take"]
