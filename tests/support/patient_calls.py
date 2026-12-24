"""The clocks and limited waits of test code, counted in working time.

``patient(call)`` gives the counterpart of a call that measures or limits time,
and any other object back unchanged. ``tests/support/patient_tests.py`` puts it
around such calls when pytest loads a file below ``tests/``. The product calls
the originals, and so does a test that has replaced one: what it put there is
not in the tables below.

A wait keeps its limit. When the limit passes, the time that the test's
processes had to wait for a processor meanwhile (``working_time``) is added, and
so on until nothing was lost. On an idle machine nothing is lost, and a wait
which shows that something does *not* happen takes as long as it says.
"""
from __future__ import annotations

import _queue
import _thread
import asyncio
from collections.abc import Callable
import concurrent.futures
import functools
import operator
import queue
import subprocess
import threading
import time
from types import BuiltinFunctionType, FunctionType, MethodType
from typing import Any

from tests.support.working_time import clock

# Readings of the clock -----------------------------------------------------


class Reading(float):
    """What a clock shows: its own value for the product, and the working time next to it.

    A sum with a number is again such a reading. Two readings are compared, and
    subtracted, in working time. With any other number, such as a time stamp the
    product took, the clock's own value counts."""

    __slots__ = ("working",)

    def __new__(cls, value: float, working: float) -> Reading:
        self = super().__new__(cls, value)
        self.working = working
        return self

    def __add__(self, other):
        if isinstance(other, Reading) or not isinstance(other, (int, float)):
            return float.__add__(self, other)
        return Reading(float.__add__(self, other), self.working + other)

    __radd__ = __add__

    def __sub__(self, other):
        if isinstance(other, Reading):
            return Elapsed(self.working - other.working, float.__sub__(self, other))
        if not isinstance(other, (int, float)):
            return NotImplemented
        return Reading(float.__sub__(self, other), self.working - other)

    def __lt__(self, other):
        return self.working < other.working if isinstance(other, Reading) else float.__lt__(self, other)

    def __le__(self, other):
        return self.working <= other.working if isinstance(other, Reading) else float.__le__(self, other)

    def __gt__(self, other):
        return self.working > other.working if isinstance(other, Reading) else float.__gt__(self, other)

    def __ge__(self, other):
        return self.working >= other.working if isinstance(other, Reading) else float.__ge__(self, other)

    def __reduce__(self):
        return float, (float(self),)


class Elapsed(float):
    """The working time between two readings, with the wall time next to it."""

    __slots__ = ("wall",)

    def __new__(cls, value: float, wall: float) -> Elapsed:
        self = super().__new__(cls, value)
        self.wall = wall
        return self

    def _with(self, how: Callable[[float, float], float], other):
        if not isinstance(other, (int, float)):
            return NotImplemented
        return Elapsed(how(float(self), float(other)), how(self.wall, getattr(other, "wall", float(other))))

    def __add__(self, other):
        return self._with(operator.add, other)

    __radd__ = __add__

    def __sub__(self, other):
        return self._with(operator.sub, other)

    def __mul__(self, other):
        return self._with(operator.mul, other)

    __rmul__ = __mul__

    def __truediv__(self, other):
        return self._with(operator.truediv, other)

    def __round__(self, digits=None):
        return round(float(self)) if digits is None else Elapsed(round(float(self), digits), round(self.wall, digits))

    def __reduce__(self):
        return float, (float(self),)


_ORDER = {"Lt": operator.lt, "LtE": operator.le, "Gt": operator.gt, "GtE": operator.ge}


def _on_the_wall(value):
    return value.wall if isinstance(value, Elapsed) else float(value) if isinstance(value, Reading) else value


def holds(order: str, left, right, negated: bool = False):
    """An ordering that a test asserts: at most a limit in working time, or at least one in wall time.

    A test that asserts both bounds of a wait stays correct on a busy machine.
    ``negated`` for the ordering in ``assert not …``."""
    result = _ORDER[order](left, right)
    if type(left) in (Reading, Elapsed) or type(right) in (Reading, Elapsed):
        on_the_wall = _ORDER[order](_on_the_wall(left), _on_the_wall(right))
        return (result and on_the_wall) if negated else (result or on_the_wall)
    return result


def _reading(read: Callable[[], float]) -> Callable[[], Reading]:
    def now() -> Reading:
        return Reading(read(), clock.now())

    now.__name__ = now.__qualname__ = getattr(read, "__name__", "now")
    return now


# Limits --------------------------------------------------------------------


class _Limit:
    """How much longer a wait goes on whose limit has passed."""

    __slots__ = ("_least", "_counted")

    def __init__(self, seconds: float) -> None:
        # What an idle machine loses in passing does not start another wait.
        self._least = max(0.002, seconds * 0.05)
        self._counted = clock.lost()

    def more(self) -> float:
        """The time lost since the limit was last looked at; 0 when it has passed for good."""
        lost = clock.lost(fresh=True)
        extra = lost - self._counted
        if extra <= self._least:
            return 0.0
        self._counted = lost
        return extra


def _limited(timeout: Any) -> bool:
    return isinstance(timeout, (int, float)) and timeout > 0


def _until(attempt: Callable[[float], Any], timeout: float, error: type[BaseException]):
    """``attempt`` again with what was lost for as long as it ends with ``error``."""
    limit = _Limit(timeout)
    left: float = timeout
    while True:
        try:
            return attempt(left)
        except error:
            left = limit.more()
            if not left:
                raise


def _acquired(attempt: Callable[[float], bool], timeout: float) -> bool:
    limit = _Limit(timeout)
    left: float = timeout
    while not attempt(left):
        left = limit.more()
        if not left:
            return False
    return True


def _event_wait(real):
    def wait(self, timeout=None):
        if not _limited(timeout):
            return real(self, timeout)
        return _acquired(lambda left: real(self, left), timeout)
    return wait


def _condition_wait(real):
    def wait(self, timeout=None):
        """As ``threading.Condition.wait``. It stays registered between two waits, so no notice is missed."""
        if not _limited(timeout) or not self._is_owned():
            return real(self, timeout)
        waiter = _thread.allocate_lock()
        waiter.acquire()
        self._waiters.append(waiter)
        saved = self._release_save()
        notified = False
        try:
            notified = _acquired(lambda left: waiter.acquire(True, left), timeout)
            return notified
        finally:
            self._acquire_restore(saved)
            if not notified:
                try:
                    self._waiters.remove(waiter)
                except ValueError:
                    pass
    return wait


def _condition_wait_for(real):
    def wait_for(self, predicate, timeout=None):
        if not _limited(timeout):
            return real(self, predicate, timeout)
        return _acquired(lambda left: real(self, predicate, left), timeout)
    return wait_for


def _semaphore_acquire(real):
    def acquire(self, blocking=True, timeout=None):
        if not blocking or not _limited(timeout):
            return real(self, blocking, timeout)
        return _acquired(lambda left: real(self, True, left), timeout)
    return acquire


def _lock_acquire(real, blocking=True, timeout=-1):
    if not blocking or not _limited(timeout):
        return real(blocking, timeout)
    return _acquired(lambda left: real(True, left), timeout)


def _join(real):
    def join(self, timeout=None):
        if not _limited(timeout):
            return real(self, timeout)
        _acquired(lambda left: real(self, left) or not self.is_alive(), timeout)
        return None
    return join


def _poll(real):
    def poll(self, timeout=0.0):
        if not _limited(timeout):
            return real(self, timeout)
        return _acquired(lambda left: real(self, left), timeout)
    return poll


def _queue_get(real):
    def get(self, block=True, timeout=None):
        if not block or not _limited(timeout):
            return real(self, block, timeout)
        return _until(lambda left: real(self, True, left), timeout, queue.Empty)
    return get


def _simple_queue_get(real, block=True, timeout=None):
    if not block or not _limited(timeout):
        return real(block, timeout)
    return _until(lambda left: real(True, left), timeout, queue.Empty)


def _queue_put(real):
    def put(self, item, block=True, timeout=None):
        if not block or not _limited(timeout):
            return real(self, item, block, timeout)
        return _until(lambda left: real(self, item, True, left), timeout, queue.Full)
    return put


def _future(real):
    def outcome(self, timeout=None):
        if not _limited(timeout):
            return real(self, timeout)

        def attempt(left):
            try:
                return True, real(self, left)
            except TimeoutError:
                if self.done():  # the work itself ended with this error, or has ended just now
                    return True, real(self)
                raise
        return _until(attempt, timeout, TimeoutError)[1]
    outcome.__name__ = real.__name__
    return outcome


def _receive(real):
    def recv(self, timeout=None, *arguments, **named):
        if not _limited(timeout):
            return real(self, timeout, *arguments, **named)
        return _until(lambda left: real(self, left, *arguments, **named), timeout, TimeoutError)
    return recv


def _futures_wait(fs, timeout=None, return_when=concurrent.futures.ALL_COMPLETED):
    fs = set(fs)
    if not _limited(timeout):
        return _FUTURES_WAIT(fs, timeout, return_when)
    limit = _Limit(timeout)
    left = timeout
    while True:
        result = _FUTURES_WAIT(fs, left, return_when)
        if not result.not_done or (result.done and return_when != concurrent.futures.ALL_COMPLETED):
            return result
        left = limit.more()
        if not left:
            return result


class _AnyTimer(type):
    """A test that asks for ``threading.Timer`` also means the timers of the product."""

    def __instancecheck__(cls, instance):
        return isinstance(instance, _TIMER)


class _PatientTimer(threading.Timer, metaclass=_AnyTimer):
    """What a test starts after a while comes no sooner than the work it is meant to follow."""

    def run(self):
        patient(self.finished.wait)(self.interval)
        if not self.finished.is_set():
            self.function(*self.args, **self.kwargs)
        self.finished.set()


# Processes -----------------------------------------------------------------


def _process_wait(real):
    def wait(self, timeout=None):
        if not _limited(timeout):
            return real(self, timeout)
        return _until(lambda left: real(self, left), timeout, subprocess.TimeoutExpired)
    return wait


def _process_communicate(real):
    def communicate(self, input=None, timeout=None):
        if not _limited(timeout):
            return real(self, input, timeout)
        # Asked again it goes on where it was: with what it has read, and what it still has to write.
        given = [input]
        return _until(lambda left: real(self, given.pop() if given else None, left), timeout, subprocess.TimeoutExpired)
    return communicate


def _run(*popenargs, input=None, capture_output=False, timeout=None, check=False, **kwargs):
    """``subprocess.run``, whose own code calls ``communicate`` with the limit."""
    if not _limited(timeout):
        return _RUN(*popenargs, input=input, capture_output=capture_output, timeout=timeout, check=check, **kwargs)
    if input is not None:
        if kwargs.get("stdin") is not None:
            raise ValueError("stdin and input arguments may not both be used.")
        kwargs["stdin"] = subprocess.PIPE
    if capture_output:
        if kwargs.get("stdout") is not None or kwargs.get("stderr") is not None:
            raise ValueError("stdout and stderr arguments may not be used with capture_output.")
        kwargs["stdout"] = kwargs["stderr"] = subprocess.PIPE
    with subprocess.Popen(*popenargs, **kwargs) as process:
        try:
            stdout, stderr = patient(process.communicate)(input, timeout=timeout)
        except subprocess.TimeoutExpired as expired:
            process.kill()
            if subprocess._mswindows:
                expired.stdout, expired.stderr = process.communicate()
            else:
                process.wait()
            expired.timeout = timeout
            raise
        except BaseException:
            process.kill()
            raise
        code = process.poll()
        if check and code:
            raise subprocess.CalledProcessError(code, process.args, output=stdout, stderr=stderr)
    return subprocess.CompletedProcess(process.args, code, stdout, stderr)


def _check_output(*popenargs, timeout=None, **kwargs):
    if not _limited(timeout):
        return _CHECK_OUTPUT(*popenargs, timeout=timeout, **kwargs)
    return _run(*popenargs, stdout=subprocess.PIPE, timeout=timeout, check=True, **kwargs).stdout


def _call(*popenargs, timeout=None, **kwargs):
    if not _limited(timeout):
        return _CALL(*popenargs, timeout=timeout, **kwargs)
    return _run(*popenargs, timeout=timeout, **kwargs).returncode


def _check_call(*popenargs, timeout=None, **kwargs):
    if not _limited(timeout):
        return _CHECK_CALL(*popenargs, timeout=timeout, **kwargs)
    _run(*popenargs, timeout=timeout, check=True, **kwargs)
    return 0


# Pauses and asyncio --------------------------------------------------------


def _sleep(seconds):
    if not _limited(seconds):
        return _SLEEP(seconds)
    limit = _Limit(seconds)
    _SLEEP(seconds)
    while left := limit.more():
        _SLEEP(left)


async def _async_sleep(delay, result=None):
    if not _limited(delay):
        return await _ASYNC_SLEEP(delay, result)
    limit = _Limit(delay)
    await _ASYNC_SLEEP(delay)
    while left := limit.more():
        await _ASYNC_SLEEP(left)
    return result


class _PatientTimeout(asyncio.Timeout):
    def __init__(self, when: float, seconds: float) -> None:
        super().__init__(when)
        self._patience = _Limit(seconds)

    def _on_timeout(self) -> None:
        left = self._patience.more()
        if left:
            self.reschedule(asyncio.get_running_loop().time() + left)
        else:
            super()._on_timeout()


def _timeout(delay):
    if not _limited(delay):
        return _TIMEOUT(delay)
    return _PatientTimeout(asyncio.get_running_loop().time() + delay, delay)


async def _wait_for(fut, timeout):
    if not _limited(timeout):
        return await _WAIT_FOR(fut, timeout)
    async with _timeout(timeout):
        return await fut


async def _async_wait(fs, *, timeout=None, return_when=asyncio.ALL_COMPLETED):
    if not _limited(timeout):
        return await _ASYNC_WAIT(fs, timeout=timeout, return_when=return_when)
    fs = set(fs)
    limit = _Limit(timeout)
    left = timeout
    while True:
        done, pending = await _ASYNC_WAIT(fs, timeout=left, return_when=return_when)
        if not pending or (done and return_when != asyncio.ALL_COMPLETED):
            return done, pending
        left = limit.more()
        if not left:
            return done, pending


# The tables ----------------------------------------------------------------

_SLEEP, _ASYNC_SLEEP, _TIMEOUT = time.sleep, asyncio.sleep, asyncio.timeout
_WAIT_FOR, _ASYNC_WAIT, _FUTURES_WAIT = asyncio.wait_for, asyncio.wait, concurrent.futures.wait
_RUN, _CHECK_OUTPUT = subprocess.run, subprocess.check_output
_CALL, _CHECK_CALL = subprocess.call, subprocess.check_call
_TIMER = threading.Timer

_FUNCTIONS: dict[Any, Callable] = {
    time.monotonic: _reading(time.monotonic),
    time.perf_counter: _reading(time.perf_counter),
    time.time: _reading(time.time),
    _SLEEP: _sleep,
    _ASYNC_SLEEP: _async_sleep,
    _TIMEOUT: _timeout,
    _WAIT_FOR: _wait_for,
    _ASYNC_WAIT: _async_wait,
    _FUTURES_WAIT: _futures_wait,
    _RUN: _run,
    _CHECK_OUTPUT: _check_output,
    _CALL: _call,
    _CHECK_CALL: _check_call,
}

_METHODS: dict[Any, Callable] = {
    threading.Event.wait: _event_wait(threading.Event.wait),
    threading.Condition.wait: _condition_wait(threading.Condition.wait),
    threading.Condition.wait_for: _condition_wait_for(threading.Condition.wait_for),
    threading.Semaphore.acquire: _semaphore_acquire(threading.Semaphore.acquire),
    threading.Thread.join: _join(threading.Thread.join),
    queue.Queue.get: _queue_get(queue.Queue.get),
    queue.Queue.put: _queue_put(queue.Queue.put),
    concurrent.futures.Future.result: _future(concurrent.futures.Future.result),
    concurrent.futures.Future.exception: _future(concurrent.futures.Future.exception),
    subprocess.Popen.wait: _process_wait(subprocess.Popen.wait),
    subprocess.Popen.communicate: _process_communicate(subprocess.Popen.communicate),
}

#: Of modules that are not loaded for this: found by name when a test first uses one.
_NAMED: dict[tuple[str, str], Callable[[Callable], Callable]] = {
    ("multiprocessing.process", "BaseProcess.join"): _join,
    ("multiprocessing.connection", "_ConnectionBase.poll"): _poll,
    ("multiprocessing.queues", "Queue.get"): _queue_get,
    ("websockets.sync.connection", "Connection.recv"): _receive,
}

_LOCKS: dict[tuple[type, str], Callable] = {
    (type(threading.Lock()), "acquire"): _lock_acquire,
    (type(threading.RLock()), "acquire"): _lock_acquire,
    (_queue.SimpleQueue, "get"): _simple_queue_get,
}


#: ``len``, ``lock.acquire``, and the kind of ``SimpleQueue.get``, which has no public name.
_BUILT_IN = {BuiltinFunctionType, type(_queue.SimpleQueue().get)}


def patient(call):
    kind = type(call)
    if kind is MethodType:
        function = call.__func__
        counterpart = _METHODS.get(function)
        if counterpart is None:
            if function is asyncio.BaseEventLoop.time:
                return _reading(call)
            made = _NAMED.get((getattr(function, "__module__", ""), getattr(function, "__qualname__", "")))
            if made is None:
                return call
            counterpart = _METHODS[function] = made(function)
        return MethodType(counterpart, call.__self__)
    if kind is FunctionType:
        return _FUNCTIONS.get(call, call)
    if call is _TIMER:
        return _PatientTimer
    if kind in _BUILT_IN:
        counterpart = _FUNCTIONS.get(call)
        if counterpart is not None:
            return counterpart
        counterpart = _LOCKS.get((type(call.__self__), call.__name__))
        return call if counterpart is None else functools.partial(counterpart, call)
    return call
