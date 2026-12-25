"""What a command prints is stored once, in full up to the kept size, and in
transactions short enough for the other conversations sharing the database."""
from __future__ import annotations

import io
import sqlite3
import threading
import time

import pytest

from openprogram.host.processes import output, progress
from openprogram.host.processes.store import ProcessStore

MIB = 1024 * 1024


@pytest.fixture
def store(tmp_path):
    return ProcessStore(tmp_path / "processes.db")


@pytest.fixture
def record(store):
    return store.create(session_id="conversation", execution_id=None, tool_call_id=None,
                        command="make", cwd="/work", backend_id="local")


def _numbers(count):
    return b"".join(b"%07d\n" % number for number in range(count))


def _rows(store):
    with sqlite3.connect(store.path) as db:
        return db.execute("SELECT position,length(body) FROM process_output ORDER BY position").fetchall()


def test_an_output_of_two_mebibytes_is_kept_whole(store, record):
    printed = _numbers(2 * MIB // 8)
    for at in range(0, len(printed), 100_000):
        assert store.append_output(record["id"], printed[at:at + 100_000])
    read, missing = store.take(record["id"])
    assert (read, missing) == (printed, 0)
    assert store.take(record["id"]) == (b"", 0)
    assert store.output(record["id"]) == printed.decode()
    assert store.output(record["id"], last=16) == printed[-16:].decode()
    assert not store.get(record["id"])["truncated"]


def test_a_longer_output_keeps_both_ends_and_says_what_is_missing(store, record):
    printed = _numbers(5 * MIB // 8)
    for at in range(0, len(printed), 200_000):
        store.append_output(record["id"], printed[at:at + 200_000])
    read, missing = store.take(record["id"])
    head, tail = read.split(output.omitted(missing))
    assert printed.startswith(head) and len(head) >= output.HEAD_BYTES
    assert printed.endswith(tail) and len(tail) >= output.TAIL_BYTES
    assert len(head) + missing + len(tail) == len(printed)
    assert store.get(record["id"])["truncated"]
    kept = sum(length for _, length in _rows(store))
    assert kept <= output.HEAD_BYTES + output.TAIL_BYTES + output.TRIM_STEP_BYTES + 2 * output.ROW_BYTES


def test_more_output_does_not_rewrite_what_is_stored(store, record):
    """The cost of a flush may not grow with what was printed before it."""
    store.append_output(record["id"], _numbers(MIB // 8))
    written = []
    connect = sqlite3.connect

    class Counted(sqlite3.Connection):
        def execute(self, sql, params=()):
            written.append(sum(len(value) for value in params if isinstance(value, bytes)))
            return super().execute(sql, params)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *args, **kw: connect(*args, factory=Counted, **kw))
        for _ in range(20):
            store.append_output(record["id"], b"one more line\n")
    assert sum(written) <= 20 * (output.SHORT_ROW_BYTES + 100)


def test_twenty_mebibytes_cost_little_processor_time(store, record):
    chunk = _numbers(output.FLUSH_BYTES // 8)
    started = time.thread_time()
    for _ in range(20 * MIB // len(chunk)):
        store.append_output(record["id"], chunk)
    # 0.2 s here; storing every chunk by rewriting the kept output took 25 s.
    assert time.thread_time() - started < 2.5


def test_the_middle_is_not_looked_at_on_every_flush(store, record):
    store.append_output(record["id"], _numbers(3 * MIB // 8))
    deletions = []
    connect = sqlite3.connect

    class Counted(sqlite3.Connection):
        def execute(self, sql, params=()):
            deletions.append("position>=" in sql)
            return super().execute(sql, params)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(sqlite3, "connect", lambda *args, **kw: connect(*args, factory=Counted, **kw))
        for _ in range(40):
            store.append_output(record["id"], _numbers(output.TRIM_STEP_BYTES // 8 // 20))
    assert 1 <= sum(deletions) <= 3


def test_one_line_without_an_end_is_stored_in_rows(store, record):
    for _ in range(12):
        store.append_output(record["id"], b"x" * output.FLUSH_BYTES)
    assert max(length for _, length in _rows(store)) <= output.ROW_BYTES
    read, missing = store.take(record["id"])
    assert len(read.replace(output.omitted(missing), b"")) + missing == 12 * output.FLUSH_BYTES


def test_output_of_a_supervisor_of_an_earlier_version_is_still_read(store, record):
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE processes SET output=?,output_start=5,poll_offset=8", (b"earlier\n",))
    assert store.output(record["id"]) == output.omitted(5).decode() + "earlier\n"
    assert store.take(record["id"]) == (b"lier\n", 0)


def test_deleting_the_record_deletes_its_output(store, record):
    store.append_output(record["id"], b"text\n")
    store.update(record["id"], status="exited")
    store.remove(record["id"])
    assert _rows(store) == []
    assert store.append_output(record["id"], b"more") is False


def test_a_marker_followed_by_much_output_is_still_found():
    noise = b"compiling something\n" * 5000
    found = progress.latest(b"##progress 45/100 samples\n" + noise)
    assert (found["source"], found["current"]) == ("marker", 45)
    assert progress.latest(b"\x1b]9;4;1;62\x07" + noise)["current"] == 62
    assert progress.latest(noise + b"Epoch 3/10\n")["label"] == "epochs"


def test_the_pump_stores_lines_that_arrive_together_at_once():
    source = io.BytesIO(b"line\n" * 100_000)
    stored = []
    pump = output.OutputPump(lambda _size: source.read(5), stored.append)
    assert pump.finish(20)
    assert b"".join(stored) == b"line\n" * 100_000
    # 100,000 reads of one line each.
    assert len(stored) <= 200, len(stored)


def test_a_command_waits_while_its_output_is_not_stored():
    may_store = threading.Event()
    read = []

    def source(size):
        if len(read) == 100:
            return b""
        read.append(size)
        return b"x" * size

    pump = output.OutputPump(source, lambda _chunk: may_store.wait(10))
    with pump._changed:
        assert pump._changed.wait_for(lambda: len(pump._pending) >= output.PENDING_BYTES, 10)
        waiting = len(read)
    may_store.set()
    assert pump.finish(10) and len(read) == 100
    assert waiting * 64 * 1024 <= 2 * output.PENDING_BYTES + output.FLUSH_BYTES


def test_a_failed_write_does_not_hold_the_command():
    source = io.BytesIO(b"x" * (4 * MIB))

    def store_nothing(_chunk):
        raise OSError("disk full")

    pump = output.OutputPump(source.read, store_nothing)
    assert pump.finish(10) is False and pump.error == "OSError"
    assert source.read() == b"", "the pipe is read to its end"


def test_output_nobody_can_store_is_not_kept_in_memory():
    left = iter([b"x" * MIB] * 20)

    def store_nothing(_chunk):
        raise OSError("disk full")

    pump = output.OutputPump(lambda _size: next(left, b""), store_nothing)
    assert pump.finish(10) is False
    assert len(pump._pending) <= 2 * output.PENDING_BYTES


def test_what_was_read_is_stored_though_the_disk_is_slow_and_the_pipe_stays_open():
    """The command ended; a process that left its group still holds the pipe."""
    released, made, writing = threading.Event(), threading.Event(), threading.Event()
    parts = iter([b"last words"])
    stored = []

    def store_slowly(chunk):
        writing.set()
        made.wait(10)
        with pump._changed:  # not before the time for reading is over
            assert pump._changed.wait_for(lambda: pump._ended, 10)
        stored.append(chunk)

    pump = output.OutputPump(lambda _size: next(parts, None) or (released.wait(10), b"")[1], store_slowly)
    made.set()
    try:
        assert writing.wait(10)
        assert pump.finish(0.1) is False, "more could have come"
        assert stored == [b"last words"]
    finally:
        released.set()


class _Reader:
    """Keeps an output as the web page does: settled text is only added to,
    the unfinished line is replaced by each reading."""

    def __init__(self, store, process_id):
        self.store, self.id = store, process_id
        self.next, self.settled, self.open, self.received = 0, "", "", 0

    def read(self):
        part = self.store.output_since(self.id, self.next)
        assert part.start == self.next
        at = part.start
        for begin, end, text in part.segments:
            self.settled += output.omitted(begin - at).decode() if begin > at else ""
            self.settled += text
            at = end
        self.next, self.open = part.next, part.open
        self.received += sum(len(text) for _, _, text in part.segments) + len(part.open)
        return self.settled + self.open


@pytest.mark.parametrize("step", (1, 7, 4096))
def test_the_increments_add_up_to_the_whole_output(store, record, step):
    printed = ("compiling é 漢字 🙂\n" * 40 + "10%\r20%\r30% 漢\n" + "last line 漢字").encode()
    printed = printed if step > 1 else printed[-120:]
    reader = _Reader(store, record["id"])
    for at in range(0, len(printed), step):
        store.append_output(record["id"], printed[at:at + step])
        assert reader.read() == store.output(record["id"])
    assert reader.settled.count("\ufffd") == 0


def test_an_increment_does_not_repeat_what_the_reader_holds(store, record):
    store.append_output(record["id"], _numbers(2 * MIB // 8))
    reader = _Reader(store, record["id"])
    reader.read()
    reader.received = 0
    for _ in range(8):
        store.append_output(record["id"], b"x" * 127 + b"\n")
        assert reader.read().endswith("x" * 127 + "\n")
    assert reader.received == 1024
    assert reader.read() == store.output(record["id"]) and reader.received == 1024


def test_a_line_drawn_again_replaces_the_unfinished_line(store, record):
    reader = _Reader(store, record["id"])
    for shown in (b"start\n 10%", b"\r 20%", b"\r100%"):
        store.append_output(record["id"], shown)
        reader.read()
        assert reader.settled == "start\n"
    assert reader.open == "100%"
    store.append_output(record["id"], b"\ndone\n")
    assert reader.read() == "start\n100%\ndone\n"


def test_an_increment_says_where_the_middle_is_missing(store, record):
    reader = _Reader(store, record["id"])
    store.append_output(record["id"], _numbers(MIB // 8))
    reader.read()
    printed = _numbers(5 * MIB // 8)
    store.append_output(record["id"], printed[MIB:])
    assert reader.read() == store.output(record["id"])


def test_a_place_this_output_does_not_have_is_answered_from_the_beginning(store, record):
    store.append_output(record["id"], b"one\ntwo\n")
    for start in (-1, 9, 10**12):
        part = store.output_since(record["id"], start)
        assert (part.start, part.segments) == (0, ((0, 8, "one\ntwo\n"),))


def test_increments_of_a_supervisor_of_an_earlier_version(store, record):
    with sqlite3.connect(store.path) as db:
        db.execute("UPDATE processes SET output=?,output_start=5", (b"line\n 10%",))
    part = store.output_since(record["id"], 0)
    assert part.segments == ((5, 10, "line\n"),) and (part.next, part.open, part.end) == (10, " 10%", 14)


def test_a_hidden_value_is_left_out_also_when_it_arrives_in_pieces():
    """What the person typed through the protected form is echoed by a terminal."""
    secret = "hunter2 密码".encode()
    printed = b"Password: " + secret + b"\r\ngot:" + secret + b"!\r\nhunter is no secret\r\n"
    for size in (1, 3, 7, 1000):
        source, stored, ready = io.BytesIO(printed), [], threading.Event()
        pump = output.OutputPump(lambda _size: (ready.wait(10), source.read(size))[1], stored.append)
        pump.hide(secret)
        ready.set()
        assert pump.finish(20)
        assert b"".join(stored) == printed.replace(secret, output.HIDDEN), size


def test_output_that_only_begins_like_a_hidden_value_is_kept():
    source, stored, ready = io.BytesIO(b"hunt"), [], threading.Event()
    pump = output.OutputPump(lambda size: (ready.wait(10), source.read(size))[1], stored.append)
    pump.hide(b"hunter2")
    ready.set()
    assert pump.finish(20) and b"".join(stored) == b"hunt"
    assert output.begins_at_end(b"a hun", [b"hunter2", b"unit"]) == 3
    assert output.begins_at_end(b"hunter2", [b"hunter2"]) == 0


def test_a_short_hidden_value_is_hidden_only_while_it_may_be_echoed(monkeypatch):
    now = [100.0]
    pump = output.OutputPump(lambda _size: b"", lambda _chunk: None)
    assert pump.finish(20)
    monkeypatch.setattr(output.time, "monotonic", lambda: now[0])
    pump.hide(b"42")
    assert pump._without_hidden(b"PIN 42 ok") == (b"PIN " + output.HIDDEN + b" ok", b"")
    now[0] += output.SHORT_HIDDEN_SECONDS + 1
    assert pump._without_hidden(b"42 files") == (b"42 files", b"")
