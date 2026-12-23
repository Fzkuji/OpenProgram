"""The other processes of ``tests/integration/store/record``: ``python -m tests.support.record_worker <role> <folder> ...``.

Each one prints a line once something it wrote is acknowledged, so that the
test can compare what was said with what is there.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time

from openprogram.state.store.record import OUTPUT, Deleted, Record, delete
from tests.support.conversation_record import call, result, user


def say(*words: object) -> None:
    sys.stdout.write(" ".join(map(str, words)) + "\n")
    sys.stdout.flush()


def write(record: Record, name: str, start: str) -> None:
    """Whole turns without end, with a reader beside; ``B`` also folds the journal now and then."""
    def look() -> None:
        count = "SELECT count(*), max(n) FROM node"
        while True:
            first, rows, second = record.read(lambda db: (
                db.execute(count).fetchone(), len(db.execute("SELECT n FROM node WHERE role='llm'").fetchall()),
                db.execute(count).fetchone()))
            if first != second or first[0] != (first[1] or 0):
                say("torn", first, rows, second)
    threading.Thread(target=look, daemon=True).start()
    k = int(start)
    while True:
        if name == "B" and k % 5 == 0:
            record.rest()
        k += 1
        id = f"{name}{k}"
        with record.write() as w:
            node = w.node(id, "llm", predecessor=w.head(name), status="running")
            w.advance(name, node)
            idx = w.open_part(node, "text")
        say("reply", id)
        for j in range(12):
            with record.write(False) as w:
                w.add_text(node, idx, f"<{id}.{j}>", j)
            say("delta", id, j)
        with record.write(False) as w:
            w.close_part(node, idx)
        number = call(record, node, f"{id}c", {"command": id * 300})
        result(record, number, id * 900, durable=True)
        say("call", id)
        with record.write() as w:
            w.set(node, status="done")
        say("end", id)


def hold(record: Record) -> None:
    """Die inside a write while a child made by ``fork`` lives on."""
    with record.write() as w:
        w.node("lost", "user")
        child = os.fork()
        if not child:
            time.sleep(60)
            os._exit(0)
        say("child", child)
        os.kill(os.getpid(), 9)


def fork_and_write(record: Record) -> None:
    """Four processes that share a parent write with what they inherited."""
    user(record, "p", "x")
    children = []
    for k in range(3):
        child = os.fork()
        if not child:
            try:
                for i in range(60):
                    user(record, f"k{k}.{i}", "c" * 900)
                os._exit(0)
            except BaseException as error:
                say(repr(error))
                os._exit(1)
        children.append(child)
    for i in range(60):
        user(record, f"p{i}", "d" * 900)
    say("codes", *(os.waitpid(child, 0)[1] for child in children))


def full(record: Record, limit: str) -> None:
    """Write until no file may grow, then read, then go on once it may again."""
    import resource
    import signal
    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    record.LONGEST_JOURNAL = record._fold_from = 100_000
    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    for step, allowed in (("before", hard), ("full", int(limit)), ("after", hard)):
        resource.setrlimit(resource.RLIMIT_FSIZE, (allowed, hard))
        for i in range(300):
            try:
                user(record, f"{step}{i}", os.urandom(700).hex(), durable=True)
                say("ok", f"{step}{i}")
            except Exception as error:
                say("error", step, type(error).__name__, str(error).replace("\n", " "))
        say("read", step, len(record.screen()))


def fold_under_a_reader(record: Record) -> None:
    with record.write() as w:
        w.sql("UPDATE node SET brief=printf('%600c', 'x'), changed=?", (w.stamp,))
    with record._locked():
        record._writer()
        say(record._fold("TRUNCATE"))
    for i in range(200):
        user(record, f"v{i}", "b" * 400)


def fold_as_a_read_begins(record: Record, go: str, counts: str) -> None:
    """Fold, but let a read begin between the first count and the copying; then write over the journal."""
    with record.write() as w:
        w.sql("UPDATE node SET brief=printf('%600c', 'x'), changed=?", (w.stamp,))
    real = record._count_fold
    folds: list[int] = []

    def count() -> None:
        folds.append(1)
        if len(folds) == 1 or counts == "twice":
            real()
        if len(folds) == 1:
            say("counted")
            while not os.path.exists(go):
                time.sleep(0.005)
    record._count_fold = count  # type: ignore[method-assign]
    with record._locked():
        record._writer()
        say(record._fold("PASSIVE"))
    record._count_fold = real  # type: ignore[method-assign]
    for i in range(200):
        user(record, f"v{i}", "b" * 400)
    say("written")
    time.sleep(60)      # its end would fold again


def look_and_close(record: Record, keeps_journal: str = "yes") -> None:
    Record._keeps_journal = keeps_journal == "yes"
    connection = record._connect("rw")
    say(connection.execute("SELECT count(*) FROM node").fetchone()[0])
    connection.close()


def rest(record: Record) -> None:
    say("rest", record.rest())


def remove(record: Record) -> None:
    say("deleted", delete(record))


def use_until_deleted(record: Record) -> None:
    say("ready")
    i = 0
    while True:
        i += 1
        try:
            user(record, f"w{os.getpid()}.{i}", "y" * 300)
            say("ok", i)
        except Deleted:
            say("end")
            return


def grow(record: Record) -> None:
    i = 0
    while True:
        i += 1
        with record.write(False) as w:
            number = w.node(f"g{i}", "code")
            w.body(number, OUTPUT, os.urandom(1500).hex())
        say("ok", i)


def main() -> None:
    role, folder, *values = sys.argv[1:]
    try:
        globals()[role](Record(folder), *values)
    except sqlite3.Error as error:
        say("error", repr(error))
        raise


if __name__ == "__main__":
    main()
