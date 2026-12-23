"""Torn and damaged records for ``test_damage.py`` and ``test_long.py``."""
from __future__ import annotations

import random
import shutil
from pathlib import Path

from openprogram.state.store.record import Record, Salvaged, open_record, salvage
from tests.support.conversation_record import build, call, content, reply, user

PAGE = 2048
FRAME = 24 + PAGE


class Journal:
    """A small record with some transactions in its journal, and its content after each."""

    def __init__(self, folder: Path) -> None:
        record = Record(folder, create=True)
        user(record, "u0", "x" * 300)
        record.rest()
        record = Record(folder)
        self.states = [content(record)]
        node = reply(record, "a")
        self.states.append(content(record))
        with record.write(False) as w:
            idx = w.open_part(node, "text")
            w.add_text(node, idx, "hello", 0)
        self.states.append(content(record))
        call(record, node, "c", {"command": "z" * 900})
        self.states.append(content(record))
        self.journal = Path(record._journal).read_bytes()
        self.file = Path(record.path).read_bytes()
        record.rest()
        self.folded = Path(record.path).read_bytes()

    def places(self) -> list[int]:
        """Every byte of every head, and every seventh of the pages."""
        return [at for at in range(len(self.journal) + 1) if at < 33 or (at - 32) % FRAME < 25 or at % 7 == 0]


def read_files(folder: Path, file: bytes, journal: bytes) -> dict[str, list[tuple[object, ...]]]:
    """The content of a record with these two files, as after a power failure."""
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir()
    (folder / "record.sqlite").write_bytes(file)
    (folder / "record.sqlite-wal").write_bytes(journal)
    record = Record(folder)
    try:
        return content(record)
    finally:
        record.close()


def tear_journal(journal: Journal, folder: Path, places: list[int]) -> None:
    noise = random.Random(1)
    for mode in ("cut", "zero", "noise"):
        reached = 0
        for at in places:
            rest = len(journal.journal) - at
            tail = b"" if mode == "cut" else bytes(rest) if mode == "zero" else noise.randbytes(rest)
            state = journal.states.index(read_files(folder, journal.file, journal.journal[:at] + tail))
            assert state >= reached, (mode, at)
            reached = state
        assert reached == len(journal.states) - 1


def tear_fold(journal: Journal, folder: Path, times: int) -> None:
    """Any of the pages written, one in five of the others half: the journal is still there and is right."""
    chance = random.Random(1)
    old = journal.file.ljust(len(journal.folded), b"\0")
    for i in range(times):
        torn = bytearray(old)
        for at in range(0, len(torn), PAGE):
            length = PAGE if chance.random() < .5 else chance.randrange(PAGE) if chance.random() < .2 else 0
            torn[at:at + length] = journal.folded[at:at + length]
        if i % 2:
            del torn[chance.randrange(len(journal.file), len(torn) + 1):]
        assert read_files(folder, bytes(torn), journal.journal) == journal.states[-1]


def whole_record(root: Path) -> Path:
    """A record at rest of about 4,000 pages."""
    record = open_record("whole", create=True, root=root)
    build(record, 16, calls=250)
    record.rest()
    return Path(record.path)


def damage(path: Path, target: Path, pages: list[int], chance: random.Random) -> Path:
    broken = bytearray(path.read_bytes())
    for page in pages:
        broken[page * PAGE:(page + 1) * PAGE] = chance.randbytes(PAGE)
    target.parent.mkdir(exist_ok=True)
    target.write_bytes(broken)
    return target


def rows_on(path: Path, page: int) -> int:
    """How many rows a page can hold: its cells, or for a page of a long row that one."""
    with open(path, "rb") as file:
        file.seek(page * PAGE)
        head = file.read(5)
    return int.from_bytes(head[3:5], "big") if head[0] in (2, 5, 10, 13) else 1


def lost_rows(whole: dict[str, list[tuple[object, ...]]], target: Path) -> dict[str, int]:
    """How many rows are missing; one that is there and wrong fails."""
    record = Record(target)
    found = content(record)
    record.rest()
    lost = {}
    for table, rows in whole.items():
        names = {row[1] for row in found[table]} if table == "node" else set()
        made = {row for row in found[table] if str(row[1]).startswith("lost-") or row[:2] == ("field", "id")}
        assert set(found[table]) - made <= set(rows)
        lost[table] = sum(row[1] not in names for row in rows) if table == "node" else len(rows) - len(found[table])
    return lost


def salvage_runs(whole: Path, root: Path, damaged: int, runs: int) -> dict[str, float]:
    record = Record(whole.parent)
    before = content(record)
    record.rest()
    count = whole.stat().st_size // PAGE
    chance = random.Random(damaged)
    total: dict[str, int] = {}
    for run in range(runs):
        pages = chance.sample(range(1, count), damaged)
        path = damage(whole, root / "broken" / "record.sqlite", pages, chance)
        target = root / f"saved{run}"
        report = salvage(path, target)
        assert isinstance(report, Salvaged)
        lost = lost_rows(before, target)
        # Whatever is hit, only what was on it is lost.
        assert sum(lost.values()) <= sum(rows_on(whole, page) for page in pages), (pages, lost)
        for table, rows in lost.items():
            total[table] = total.get(table, 0) + rows
        saved = Record(target)
        depths = [node.depth for node in saved.chain()]
        assert depths == list(range(1, len(depths) + 1))        # the conversation is still connected
        saved.close()
        shutil.rmtree(target)
    return {table: rows / runs for table, rows in total.items()}
