"""One process that forks the supervisors of a Worker's commands.

A supervisor is a Python process, and nearly all it cost was the start of the
interpreter and the import of its modules. The host has both behind it: it is
started with the first command and forks one supervisor per command from then
on. It runs one thread, so that a fork copies no held lock, and opens nothing
a supervisor uses.

The host belongs to the process that starts the commands (:class:`CommandHost`)
and hears from it over a socket pair no other process has. It ends when that
closes: when the Worker ends, however it does, or closes it after a time
without commands. The supervisors do not end with it: each leads a session of
its own, holds its own files and reports through the database, so no Worker
restart ends a command.

A request is a length, the launch data as JSON and one descriptor, on which
the supervisor says that its command runs. Nothing is answered on the socket:
the descriptor closing without a word says that nothing runs.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

#: The Worker closes a host that started nothing for this long.
IDLE_SECONDS = 300.0

#: A host that takes no request for this long is replaced: every command of
#: the Worker waits behind it.
ANSWER_SECONDS = 10.0

#: What a host that was let go has to start the supervisors it was asked for.
END_SECONDS = 60.0

#: What the host says on the descriptor when the system refused the fork.
FORK_FAILED = b"failed\n"

_HEADER = struct.Struct("!Q")


# --- In the host -------------------------------------------------------------

def _receive(requests: socket.socket) -> tuple[dict, int] | None:
    """The next request with its descriptor, or ``None`` at the end."""
    header, descriptors = b"", []
    while len(header) < _HEADER.size:
        part, passed, _flags, _address = socket.recv_fds(requests, _HEADER.size - len(header), 1)
        descriptors += passed
        if not part:
            return None
        header += part
    body = bytearray()
    (size,) = _HEADER.unpack(header)
    while len(body) < size:
        part = requests.recv(min(size - len(body), 1 << 20))
        if not part:
            return None
        body += part
    return json.loads(body), descriptors[0]


def _become_supervisor(request: dict, ready: int) -> None:
    from .supervisor import supervise

    os.setsid()
    os.dup2(ready, 1)
    os.close(ready)
    # The host's variables are those of its own start.
    os.environ.clear()
    os.environ.update(request["env"])
    supervise(request["store"], request["id"], lambda: request["launch"])


def main() -> None:
    import gc

    # What every supervisor needs is loaded before the first fork. Two
    # questions about this process load what their answers take.
    from . import group_guard, progress, store, supervisor  # noqa: F401

    store.process_identity(os.getpid())
    group_guard._members(leader=os.getpid())

    requests = socket.socket(fileno=int(sys.argv[2]))
    # Ended supervisors are reaped by the system: nobody here waits for them.
    signal.signal(signal.SIGCHLD, signal.SIG_IGN)
    # Objects kept out of the collector are pages a supervisor does not copy.
    gc.collect()
    gc.freeze()
    while (received := _receive(requests)) is not None:
        request, ready = received
        try:
            pid = os.fork()
        except OSError:
            os.write(ready, FORK_FAILED)
        else:
            if pid == 0:
                status = 1
                try:
                    requests.close()
                    _become_supervisor(request, ready)
                    status = 0
                except BaseException:
                    import traceback

                    traceback.print_exc()
                finally:
                    # Neither the host's cleanup nor its next request is this process's.
                    os._exit(status)
        os.close(ready)
        del request, received


# --- In the Worker -----------------------------------------------------------

def _see_off(process: subprocess.Popen) -> None:
    """Reap a host that was let go. One that hangs is killed; its supervisors run on."""
    try:
        process.wait(timeout=END_SECONDS)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


class CommandHost:
    """The host of one store's commands, started when it is first needed."""

    def __init__(self, store_path: str) -> None:
        self.store_path = store_path
        self._owner = os.getpid()
        self._lock = threading.Lock()
        self._socket: socket.socket | None = None
        self._process: subprocess.Popen | None = None
        self._used = 0.0
        self._timer: threading.Timer | None = None

    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    def of_this_process(self) -> bool:
        """False in a fork of the Worker: two writers would mix their requests."""
        return self._owner == os.getpid()

    def fork_supervisor(self, process_id: str, launch: dict, ready: int) -> None:
        """Have the host fork the supervisor of ``process_id``.

        ``OSError`` says that none was started. A request that was sent whole
        is not sent again: its supervisor may run.
        """
        body = json.dumps({"store": self.store_path, "id": process_id, "launch": launch,
                           "env": dict(os.environ)}).encode()
        with self._lock:
            for attempt in (1, 2):
                if self._socket is None:
                    self._start()
                try:
                    socket.send_fds(self._socket, [_HEADER.pack(len(body))], [ready])
                    self._socket.sendall(body)
                    break
                except OSError:
                    # The host ended or hangs; without the whole request it forked nothing.
                    self._end()
                    if attempt == 2:
                        raise
            self._used = time.monotonic()
            if self._timer is None:
                self._watch_idle(IDLE_SECONDS)

    def _start(self) -> None:
        ours, theirs = socket.socketpair()
        try:
            self._process = subprocess.Popen(
                [sys.executable, "-S", "-m", "openprogram.host.processes.command_host",
                 self.store_path, str(theirs.fileno())],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                pass_fds=(theirs.fileno(),), start_new_session=True,
                cwd=Path(__file__).resolve().parents[3],
            )
        except BaseException:
            ours.close()
            raise
        finally:
            theirs.close()
        ours.settimeout(ANSWER_SECONDS)
        self._socket = ours

    def _end(self) -> None:
        held, self._socket = self._socket, None
        process, self._process = self._process, None
        if held is not None:
            held.close()
        if process is not None and process.poll() is None:
            # It ends once it has read what was sent whole.
            threading.Thread(target=_see_off, args=(process,), daemon=True, name="command-host-end").start()

    def _watch_idle(self, seconds: float) -> None:
        self._timer = threading.Timer(seconds, self._close_idle)
        self._timer.daemon = True
        self._timer.name = "command-host-idle"
        self._timer.start()

    def _close_idle(self) -> None:
        with self._lock:
            left = self._used + IDLE_SECONDS - time.monotonic()
            if left > 0:
                self._watch_idle(left)
                return
            self._timer = None
            self._end()

    def close(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._end()


_current: CommandHost | None = None
_current_lock = threading.Lock()


def host_of(store_path: str) -> CommandHost:
    """This process's host. A process has one: a store of another path (a
    test's) takes its place."""
    global _current
    with _current_lock:
        if _current is None or _current.store_path != store_path or not _current.of_this_process():
            before, _current = _current, CommandHost(store_path)
            if before is not None and before.of_this_process():
                before.close()
        return _current


__all__ = ["CommandHost", "FORK_FAILED", "IDLE_SECONDS", "host_of"]


if __name__ == "__main__":
    main()
