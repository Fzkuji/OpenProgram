"""Moving a command's output into its record.

The record keeps output as rows that are written once: a flush adds bytes at
the end and touches nothing stored before, except the last row while it is
short or its line is unfinished (a progress bar redraws that line). What a
command prints therefore costs what it prints, however much was printed
before it, and a transaction on the shared database stays short.

Of a long output the first :data:`HEAD_BYTES` and the last :data:`TAIL_BYTES`
are kept; how many bytes went between them is said where they were.
"""
from __future__ import annotations

import codecs
import threading
import time
from typing import Callable, NamedTuple

HEAD_BYTES = 1024 * 1024
TAIL_BYTES = 1024 * 1024
#: The middle is deleted once per this much new output, not on every flush.
TRIM_STEP_BYTES = 256 * 1024
#: One stored row. A line longer than this is closed here: a later carriage
#: return redraws only what follows.
ROW_BYTES = 64 * 1024
#: A last row shorter than this is extended, so that a program printing one
#: line at a time does not make one row per line.
SHORT_ROW_BYTES = 8 * 1024

#: The first bytes are stored at once, later ones together at this interval
#: or when this much waits.
FLUSH_SECONDS = 0.05
FLUSH_BYTES = 256 * 1024
#: The command's pipe is read no further while this much is not stored yet.
PENDING_BYTES = 1024 * 1024
#: How long what was read may take to be stored after the command ended: the
#: database is shared, and a write waits up to 15 s for its lock.
STORE_SECONDS = 20.0
_READ_BYTES = 64 * 1024

#: What stands in the record for a value typed through the protected form.
HIDDEN = "••••".encode()
#: Output that ends in the beginning of such a value waits this long for the rest of it.
HIDDEN_WAIT_SECONDS = 0.2
#: A value of fewer bytes than this also occurs in ordinary output ("42"), so
#: it is hidden only while the terminal may still echo it.
SHORT_HIDDEN_BYTES = 4
SHORT_HIDDEN_SECONDS = 10.0


def begins_at_end(data: bytes, values) -> int:
    """How many bytes at the end of ``data`` are the beginning of one of ``values``."""
    longest = 0
    for value in values:
        for size in range(min(len(value) - 1, len(data)), longest, -1):
            if data.endswith(value[:size]):
                longest = size
                break
    return longest


def omitted(count: int) -> bytes:
    """What stands where ``count`` bytes of output are not kept."""
    return f"\n... {count} bytes omitted ...\n".encode()


def is_open(body: bytes) -> bool:
    """Whether the next output still belongs in this last row."""
    return len(body) < ROW_BYTES and (len(body) < SHORT_ROW_BYTES or not body.endswith(b"\n"))


def pieces(data: bytes) -> list[bytes]:
    """``data`` as rows; the unfinished last line has rows of its own."""
    end = data.rfind(b"\n") + 1
    return [part[at:at + ROW_BYTES] for part in (data[:end], data[end:]) if part
            for at in range(0, len(part), ROW_BYTES)]


def assemble(rows, start: int = 0) -> tuple[bytes, int, int]:
    """The output from ``start`` on, its end, and the bytes missing in it.

    ``rows`` are ``(position, bytes)`` in order; a gap between them, or
    before the first, is said where it is.
    """
    parts: list[bytes] = []
    missing = 0
    position = start
    for at, body in rows:
        if at > position:
            missing += at - position
            parts.append(omitted(at - position))
            position = at
        if at + len(body) > position:
            parts.append(body[position - at:])
            position = at + len(body)
    return b"".join(parts), position, missing


class Increment(NamedTuple):
    """The output from ``start`` on, for a reader that holds what came before.

    Later output changes nothing before ``next``: the reader keeps
    ``segments`` and asks from there again. ``open`` is what follows it, the
    unfinished line, which the next reading replaces.
    """

    start: int
    #: ``(position, end, text)`` in order; between two of them output is missing.
    segments: tuple[tuple[int, int, str], ...]
    next: int
    open: str
    end: int


def redrawn_from(at: int, body: bytes) -> int:
    """Where output that follows this last row can still change it: the start
    of its unfinished line, or its end when the next output has a row of its own."""
    return at + (body.rfind(b"\n") + 1 if is_open(body) else len(body))


def increment(rows, start: int, settled: int) -> Increment:
    """``rows`` from ``start`` on, in order, parted at ``settled``."""
    runs: list[tuple[int, bytearray]] = []
    unfinished = b""
    end = start
    for at, body in rows:
        begin = max(at, start)
        body = body[begin - at:]
        cut = max(0, min(len(body), settled - begin))
        if cut and not (runs and runs[-1][0] + len(runs[-1][1]) == begin):
            runs.append((begin, bytearray()))
        if cut:
            runs[-1][1].extend(body[:cut])
        unfinished += body[cut:]
        end = begin + len(body)
    segments = []
    for at, run in runs:
        stop = at + len(run)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        text = decoder.decode(bytes(run), final=stop != settled)
        # A character that ends in the unfinished line belongs to it whole.
        left = decoder.getstate()[0] if stop == settled else b""
        settled, unfinished = settled - len(left), left + unfinished
        if stop - len(left) > at:
            segments.append((at, stop - len(left), text))
    return Increment(start, tuple(segments), settled, unfinished.decode("utf-8", errors="replace"), end)


class OutputPump:
    """Reads a command's pipe and stores what it reads, in two threads.

    One transaction per read would be one per line for a program that prints
    without a buffer; the pump stores what arrived together, and lets the
    command wait when it prints faster than the disk takes it.
    """

    def __init__(self, read: Callable[[int], bytes], store: Callable[[bytes], None],
                 read_ended: Callable[[], None] | None = None) -> None:
        """``read_ended`` is called once nothing more is read, at the end of the
        output or after a failed read."""
        self._read = read
        self._store = store
        self._read_ended = read_ended
        self._changed = threading.Condition()
        self._pending = bytearray()
        self._ended = False
        self._reading = True
        # Values kept out of the record, each with the time until which it is hidden.
        self._hidden: dict[bytes, float] = {}
        #: The name of the exception that ended reading or storing early.
        self.error: str | None = None
        self._threads = [threading.Thread(target=work, daemon=True, name=name)
                         for name, work in (("command-output-read", self._read_all),
                                            ("command-output-store", self._store_all))]
        for thread in self._threads:
            thread.start()

    def _read_all(self) -> None:
        try:
            while chunk := self._read(_READ_BYTES):
                with self._changed:
                    while len(self._pending) >= PENDING_BYTES and self.error is None:
                        self._changed.wait()
                    if self.error is None:
                        self._pending += chunk
                    self._changed.notify_all()
        except Exception as exc:
            self.error = type(exc).__name__
        with self._changed:
            self._ended = True
            self._changed.notify_all()
        self._reading = False
        if self._read_ended is not None:
            self._read_ended()

    def reading(self) -> bool:
        """Whether more output may still arrive."""
        return self._reading

    def hide(self, value: bytes) -> None:
        """Keep ``value`` out of what is stored from now on: the terminal echoes
        what is typed unless the program turned that off. It is held in this
        process's memory only, until the command ends."""
        if value:
            with self._changed:
                self._hidden[value] = (time.monotonic() + SHORT_HIDDEN_SECONDS
                                       if len(value) < SHORT_HIDDEN_BYTES else float("inf"))

    def _without_hidden(self, chunk: bytes) -> tuple[bytes, bytes]:
        """``chunk`` as it is stored, and the end of it that may be the
        beginning of a hidden value whose rest was not read yet."""
        now = time.monotonic()
        self._hidden = {value: until for value, until in self._hidden.items() if until > now}
        values = sorted(self._hidden, key=len, reverse=True)
        for value in values:
            chunk = chunk.replace(value, HIDDEN)
        held = begins_at_end(chunk, values)
        return chunk[:len(chunk) - held], chunk[len(chunk) - held:]

    def _store_all(self) -> None:
        due = 0.0
        held = b""
        try:
            while True:
                with self._changed:
                    if held and not self._pending and not self._ended:
                        self._changed.wait(HIDDEN_WAIT_SECONDS)
                    # Nothing followed it in time, so it is ordinary output.
                    waited, held = (held, b"") if held and not self._pending else (b"", held)
                    while not waited and not self._pending and not self._ended:
                        self._changed.wait()
                    if not waited and not self._pending:
                        return
                if waited:
                    self._store(waited)
                    continue
                with self._changed:
                    while not self._ended and len(self._pending) < FLUSH_BYTES:
                        left = due - time.monotonic()
                        if left <= 0:
                            break
                        self._changed.wait(left)
                    chunk = bytes(self._pending)
                    self._pending.clear()
                    if self._hidden:
                        chunk, held = self._without_hidden(held + chunk)
                    elif held:
                        chunk, held = held + chunk, b""
                    self._changed.notify_all()
                if chunk:
                    self._store(chunk)
                due = time.monotonic() + FLUSH_SECONDS
        except Exception as exc:
            with self._changed:
                self.error = type(exc).__name__
                # Nobody stores any more; the command must not block on a full pipe.
                self._pending.clear()
                self._changed.notify_all()

    def finish(self, timeout: float) -> bool:
        """Store what was read; whether that is all the command printed.

        ``timeout`` is how long the pipe is read on: a process that left the
        group can hold it open. What was read by then is stored in any case.
        """
        reader, writer = self._threads
        reader.join(timeout)
        with self._changed:
            self._ended = True
            self._changed.notify_all()
        writer.join(STORE_SECONDS)
        return self.error is None and not reader.is_alive() and not writer.is_alive()


__all__ = ["HEAD_BYTES", "Increment", "OutputPump", "TAIL_BYTES", "assemble", "increment", "is_open", "omitted",
           "pieces", "redrawn_from"]
