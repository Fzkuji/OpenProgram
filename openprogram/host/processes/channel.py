"""The doorbell between a command's supervisor and whoever waits on it.

``processes.db`` stays the record of everything: a command's output, its
status, the stop and stdin rows written for it. The doorbell only says
"look now", both ways:

* A writer (``control``) inserts a command row, then connects: the line it
  sends wakes the supervisor, which reads its pending commands at once.
* A waiter (``collect``, ``control`` waiting for an acknowledgement)
  connects before it reads the record; the supervisor sends it one byte
  after every write it makes (output, status, acknowledgement). The
  connection closing means the supervisor ended: the kernel closes it on
  any exit, a crash included.

Each supervisor listens on a loopback TCP port it chose itself, recorded
with a random token in its record (the database is private to the user);
a connection that does not open with the token is dropped. Loopback TCP is
the one local channel Python has on macOS, Linux and Windows alike: a Unix
socket has no ``AF_UNIX`` on Windows and a 104-byte path limit on macOS, a
FIFO is POSIX only, and a file event arrives only after the hub
gathered it. A lost or refused ring only delays a waiter to its resync.

One thing is said here and nowhere else: a value the person typed into the
protected form (:func:`type_private`). It is not written to the database, so
it goes over the connection itself, and the supervisor answers when the
terminal took it. A record whose supervisor takes one says ``private_input``.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import secrets
import select
import selectors
import socket
import threading

from .store import TERMINAL

#: What a supervisor writes on its inherited stdout once its record runs
#: (and the doorbell's address is in it), for the starter waiting on it.
READY_LINE = b"ready\n"
#: A waiter reads the record again at least this often, in case a ring was
#: lost; nothing loses one in normal operation.
RESYNC_SECONDS = 10.0

_HOST = "127.0.0.1"
#: The longest opening line accepted: the token and a mode word.
_MAX_LINE = 128
#: The opening line's mode word for a writer that only pokes and leaves.
_POKE_ONLY = b"poke"
#: The mode word of a caller that asks for one byte back: does it still run?
_ANSWER = b"answer"
#: How long that byte may take. A supervisor of an earlier version sends none
#: and keeps the connection; one closes at once on another's token.
_ANSWER_SECONDS = 1.0
#: The mode word of a caller that brings a private value, base64 after it.
_PRIVATE = b"private"
#: The longest private value in bytes. With its Enter key it is still written
#: to a pipe in one piece on every system.
PRIVATE_BYTES = 500
_MAX_PRIVATE_LINE = _MAX_LINE + 4 * PRIVATE_BYTES // 3 + 8
#: How long the terminal may take to accept it.
_PRIVATE_SECONDS = 5.0
_TAKEN, _REFUSED = b"+", b"-"


class Doorbell:
    """The supervisor's end: a listening socket, its subscribers and the ring.

    The supervisor's loop owns the selector and calls :meth:`handle` for
    every event on a socket registered here; :meth:`ring` may be called from
    any thread (the output reader rings after each chunk).
    """

    def __init__(self) -> None:
        self.token = secrets.token_hex(16)
        self._server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            # Windows: no other socket may bind this port while it is ours.
            self._server.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        self._server.bind((_HOST, 0))
        self._server.listen(16)
        self._server.setblocking(False)
        self.port = self._server.getsockname()[1]
        self._lock = threading.Lock()
        self._opening: dict[socket.socket, bytearray] = {}
        self._pokers: set[socket.socket] = set()
        self._subscribers: set[socket.socket] = set()
        self._private: list[tuple[socket.socket, str]] = []
        self._selector = None

    def register(self, selector) -> None:
        self._selector = selector
        selector.register(self._server, selectors.EVENT_READ, self)

    def owns(self, fileobj) -> bool:
        return (fileobj is self._server or fileobj in self._opening
                or fileobj in self._pokers or fileobj in self._subscribers)

    def handle(self, fileobj) -> bool:
        """Serve one readable socket; whether it asked the supervisor to look
        at its commands."""
        if fileobj is self._server:
            try:
                conn, _ = self._server.accept()
            except (BlockingIOError, InterruptedError):
                return False
            conn.setblocking(False)
            self._opening[conn] = bytearray()
            self._selector.register(conn, selectors.EVENT_READ, self)
            return False
        try:
            data = fileobj.recv(4096)
        except (BlockingIOError, InterruptedError):
            return False
        except OSError:
            data = b""
        if not data:
            self._drop(fileobj)
            return False
        if fileobj in self._pokers:
            return False  # nothing follows a poke but its end
        opening = self._opening.get(fileobj)
        if opening is None:
            return True  # a subscriber's later byte: look again
        opening.extend(data)
        if b"\n" not in opening:
            private = opening.startswith(self.token.encode("ascii") + b" " + _PRIVATE + b" ")
            if len(opening) > (_MAX_PRIVATE_LINE if private else _MAX_LINE):
                self._drop(fileobj)
            return False
        line = bytes(opening).split(b"\n", 1)[0]
        token, _, mode = line.partition(b" ")
        if not hmac.compare_digest(token, self.token.encode("ascii")):
            self._drop(fileobj)
            return False
        del self._opening[fileobj]
        mode, _, brought = mode.partition(b" ")
        if mode == _PRIVATE:
            # It closes once it was answered; its end is read as EOF.
            self._pokers.add(fileobj)
            try:
                self._private.append((fileobj, base64.b64decode(brought, validate=True).decode("utf-8")))
            except (binascii.Error, UnicodeDecodeError):
                self.answer(fileobj, False)
                return False
            return True
        if mode == _ANSWER:
            try:
                fileobj.send(b".")
            except OSError:
                pass  # it left; its end is read as EOF
        if mode in (_POKE_ONLY, _ANSWER):
            # It closes after its line; its end is read as EOF.
            self._pokers.add(fileobj)
        else:
            with self._lock:
                self._subscribers.add(fileobj)
        return True

    def private_values(self) -> list[tuple[socket.socket, str]]:
        """The private values brought since the last call, each with the
        connection that :meth:`answer` tells whether the terminal took it."""
        brought, self._private = self._private, []
        return brought

    @staticmethod
    def answer(conn, taken: bool) -> None:
        """Safe from any thread."""
        try:
            conn.send(_TAKEN if taken else _REFUSED)
        except OSError:
            pass  # the caller left

    def ring(self) -> None:
        """Tell every subscriber to look now. A subscriber with a byte still
        unread is already told; one whose connection broke is dropped by
        the loop when it reads its end."""
        # Sent under the lock, so no subscriber is closed mid-send; each
        # send is non-blocking.
        with self._lock:
            for conn in self._subscribers:
                try:
                    conn.send(b".")
                except OSError:
                    pass  # a byte is still unread (BlockingIOError), or it broke

    def _drop(self, conn) -> None:
        self._opening.pop(conn, None)
        self._pokers.discard(conn)
        if self._selector is not None:
            try:
                self._selector.unregister(conn)
            except (KeyError, ValueError):
                pass
        with self._lock:
            self._subscribers.discard(conn)
            conn.close()

    def close(self) -> None:
        for conn in [*self._opening, *self._pokers, *self._subscribers]:
            self._drop(conn)
        if self._selector is not None:
            try:
                self._selector.unregister(self._server)
            except (KeyError, ValueError):
                pass
        self._server.close()


def _open(port: int, token: str, mode: bytes) -> socket.socket:
    """A doorbell connection that said who it is and what it wants."""
    conn = socket.create_connection((_HOST, port), timeout=2)
    try:
        conn.sendall(token.encode("ascii") + b" " + mode + b"\n")
    except OSError:
        conn.close()
        raise
    return conn


def poke(record: dict | None) -> None:
    """Wake the supervisor of ``record`` to read its commands, and leave."""
    port, token = _address(record)
    if port is None:
        return
    try:
        _open(port, token, _POKE_ONLY).close()
    except OSError:
        pass  # the supervisor ended; its record says so, or the waiter's resync will


def answers(record: dict | None) -> bool | None:
    """Whether the supervisor of ``record`` answers its doorbell; ``None``
    when the record has none or the connection could not be tried."""
    port, token = _address(record)
    if port is None:
        return None
    try:
        with _open(port, token, _ANSWER) as conn:
            conn.settimeout(_ANSWER_SECONDS)
            try:
                return bool(conn.recv(1))
            except TimeoutError:
                return True
    except ConnectionError:
        return False
    except OSError:
        return None


def type_private(record: dict, value: str) -> bool:
    """Type ``value`` and the Enter key into the terminal of ``record``'s
    command without writing it to the database; whether the terminal took it."""
    port, token = _address(record)
    if port is None or not record.get("private_input"):
        return False
    brought = base64.b64encode(value.encode("utf-8"))
    try:
        with _open(port, token, _PRIVATE + b" " + brought) as conn:
            conn.settimeout(_PRIVATE_SECONDS)
            return conn.recv(1) == _TAKEN
    except OSError:
        return False


def _address(record: dict | None) -> tuple[int | None, str | None]:
    if not record:
        return None, None
    port, token = record.get("notify_port"), record.get("notify_token")
    if not isinstance(port, int) or not isinstance(token, str):
        return None, None
    return port, token


class Watch:
    """A waiter's end: rung by the supervisor of one record, or woken by
    :meth:`wake` from another thread (a cancellation).

    Connecting also wakes the supervisor to read its commands, so a writer
    that waits for its acknowledgement connects after inserting its row.
    ``ended`` turns true once the supervisor is gone: its connection
    closed, or a recorded port refused the connection. A connection that only
    took too long says it ended when its process did. A record that says its
    command ended is not connected to: nobody listens on its port, and Windows
    takes two seconds to refuse a connection.
    """

    def __init__(self, record: dict | None) -> None:
        self._wake_read, self._wake_write = socket.socketpair()
        self._wake_read.setblocking(False)
        self._wake_write.setblocking(False)
        self._conn: socket.socket | None = None
        self.ended = False
        port, token = _address(record)
        if port is None:
            return
        if record.get("status") in TERMINAL:
            self.ended = True
            return
        try:
            conn = socket.create_connection((_HOST, port), timeout=2)
            conn.sendall(token.encode("ascii") + b"\n")
            conn.setblocking(False)
        except TimeoutError:
            from openprogram.host._platform.processes import process_alive
            self.ended = not process_alive(record.get("supervisor_pid"))
            return
        except OSError:
            self.ended = True
            return
        self._conn = conn

    @property
    def connected(self) -> bool:
        return self._conn is not None

    def wake(self) -> None:
        """End the current :meth:`wait` now; safe from any thread."""
        try:
            self._wake_write.send(b"\0")
        except OSError:
            pass  # already woken, or closed

    def wait(self, timeout: float) -> bool:
        """Block until the supervisor rings, it ends, :meth:`wake` is called
        or ``timeout`` seconds pass; whether something may have changed."""
        readers = [self._wake_read] + ([self._conn] if self._conn is not None else [])
        ready = select.select(readers, [], [], max(0.0, timeout))[0]
        if not ready:
            return False
        if self._wake_read in ready:
            _drain(self._wake_read)
        if self._conn is not None and self._conn in ready:
            if not _drain(self._conn):
                self._conn.close()
                self._conn = None
                self.ended = True
        return True

    def close(self) -> None:
        for sock in (self._conn, self._wake_read, self._wake_write):
            if sock is not None:
                sock.close()
        self._conn = None

    def __enter__(self) -> "Watch":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()


def _drain(sock: socket.socket) -> bool:
    """Read what is waiting; False once the other end closed."""
    try:
        while True:
            data = sock.recv(4096)
            if not data:
                return False
            if len(data) < 4096:
                return True
    except (BlockingIOError, InterruptedError):
        return True
    except OSError:
        return False


__all__ = ["Doorbell", "PRIVATE_BYTES", "READY_LINE", "RESYNC_SECONDS", "Watch", "answers", "poke", "type_private"]
