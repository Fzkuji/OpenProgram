"""Run part of a test as a Worker in a process of its own, which may be killed on the way.

``run(body)`` starts the process, holds the Worker's lock in it, calls ``body``
there and returns its exit code and answer. Where the system can fork, the
process is a copy of the test's. Windows cannot: there the process is the same
test once more, started from its beginning, in which the calls of ``run`` that
came before give the answers they gave and this one runs its ``body`` and ends.
Such a test keeps its files below :func:`folder`, and passes what it makes up
(an id, a time) through :func:`same`, so every process of it sees one value.
"""
from __future__ import annotations

import json
import multiprocessing
import os
import pickle
import subprocess
import sys
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, TypeVar

KILLED = 9
_LIMIT_S = 90
_VARIABLE = "OPENPROGRAM_TEST_WORKER_PROCESS"
#: In a process started for one call: the folder of the test, and which call it is.
_HERE = json.loads(os.environ.get(_VARIABLE, "null"))
T = TypeVar("T")

#: The calls and values of the test that runs now.
_calls, _values, _folder = 0, 0, Path()


def folder(tmp_path: Path) -> Path:
    """The folder of the test, the same one in each of its processes; called once, first."""
    global _calls, _values, _folder
    _calls, _values, _folder = 0, 0, Path(_HERE["folder"]) if _HERE else tmp_path
    return _folder


def is_copy() -> bool:
    """Whether this process repeats a test whose files are there already."""
    return _HERE is not None


def same(value: T) -> T:
    """``value`` as the test's first process has it."""
    global _values
    _values += 1
    kept = _folder / f"value-{_values}.pickle"
    if not _HERE:
        kept.write_bytes(pickle.dumps(value))
    return pickle.loads(kept.read_bytes())


def run(body: Callable[[], Any], *, before: Callable[[], None] | None = None) -> SimpleNamespace:
    """Run ``before`` and ``body`` in a process of their own; its exit code and answer."""
    global _calls
    _calls += 1
    if hasattr(os, "fork"):
        code, message = _forked(body, before)
    else:
        code, message = _repeated(body, before, _folder / f"call-{_calls}.pickle")
    assert "error" not in message, message.get("error")
    return SimpleNamespace(exit_code=code, answer=message.get("answer"))


def _work(body: Callable[[], Any], before: Callable[[], None] | None, tell: Callable[[dict], None]) -> None:
    from openprogram.host.worker.lock import WorkerLock

    try:
        if before is not None:
            before()
        lock = WorkerLock()  # held, like a Worker's, until the process ends
        assert lock.try_acquire(), "the previous Worker still holds the lock"
        tell({"answer": body()})
    except BaseException:  # noqa: BLE001 - the parent shows this process's failure
        tell({"error": traceback.format_exc()})
    os._exit(0)


def _forked(body, before) -> tuple[int, dict]:
    context = multiprocessing.get_context("fork")
    receive, send = context.Pipe(duplex=False)
    process = context.Process(target=_work, args=(body, before, send.send))
    process.start()
    send.close()
    process.join(_LIMIT_S)
    if process.is_alive():
        process.kill()
        process.join(10)
        raise AssertionError("the process never finished")
    try:
        message = receive.recv() if receive.poll(0) else {}
    except EOFError:  # killed before it could answer
        message = {}
    return process.exitcode, message


def _repeated(body, before, answer: Path) -> tuple[int, dict]:
    if _HERE and _calls == _HERE["call"]:
        _work(body, before, lambda message: answer.write_bytes(pickle.dumps(message)))
    if not _HERE:
        test = os.environ["PYTEST_CURRENT_TEST"].rsplit(" ", 1)[0]
        root = Path(__file__).resolve().parents[2]
        log = answer.with_suffix(".log")
        with log.open("wb") as output:
            process = subprocess.Popen(
                [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                 f"--basetemp={answer.with_suffix('')}", test],
                cwd=root, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
                env={**os.environ, _VARIABLE: json.dumps({"folder": str(_folder), "call": _calls})})
            try:
                code = process.wait(_LIMIT_S)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(10)
                raise AssertionError(f"the process never finished: {log.read_text(errors='replace')[-3000:]}") from None
        if code not in (0, KILLED) or (code == 0 and not answer.exists()):
            raise AssertionError(f"the process ended with {code}: {log.read_text(errors='replace')[-3000:]}")
        answer.with_suffix(".code").write_text(str(code))
    code = int(answer.with_suffix(".code").read_text())
    return code, pickle.loads(answer.read_bytes()) if answer.exists() else {}
