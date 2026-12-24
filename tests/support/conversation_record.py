"""Conversations for the tests of ``openprogram.state.store.record``."""
from __future__ import annotations

import os
import random
import sqlite3
from pathlib import Path
from typing import Any

from openprogram.state.store.record import INPUT, OUTPUT, Record, brief_of
from openprogram.state.store.record.packing import dumps, pack

ROOT = Path(__file__).resolve().parents[2]


def user(record: Record, id: str, text: str, *, branch: str = "main", durable: bool = False) -> int:
    with record.write(durable) as w:
        node = w.node(id, "user", predecessor=w.head(branch))
        w.part(node, "text", text)
        w.advance(branch, node)
    return node


def reply(record: Record, id: str, *, branch: str = "main", status: str = "running") -> int:
    with record.write(False) as w:
        node = w.node(id, "llm", name="model", predecessor=w.head(branch), status=status)
        w.advance(branch, node)
    return node


def call(record: Record, node: int, id: str, value: Any, *, durable: bool = False) -> int:
    with record.write(durable) as w:
        number = w.node(id, "code", name="bash", caller=node, status="running", brief=brief_of(value))
        w.body(number, INPUT, value)
        w.part(node, "call", ref=number)
    return number


def result(record: Record, number: int, value: Any, *, durable: bool = False) -> None:
    with record.write(durable) as w:
        w.body(number, OUTPUT, value)
        w.set(number, status="done")


def summary(record: Record, id: str, first: int, last: int, text: str) -> int:
    with record.write(False) as w:
        node = w.node(id, "llm", kind="summary", attrs={"first": first, "last": last})
        w.part(node, "text", text)
    return node


def texts(record: Record, at: str = "main") -> list[str]:
    """What each message of the next request says."""
    return [message.text for message in record.request(at)]


def raw(folder: str | os.PathLike[str]) -> bytes:
    """Every byte of every file of a record."""
    return b"".join(path.read_bytes() for path in sorted(Path(folder).rglob("*")) if path.is_file())


def content(record: Record) -> dict[str, list[tuple[Any, ...]]]:
    """All rows of all tables, after SQLite has checked the file."""
    from openprogram.state.store.record.schema import COLUMNS

    def rows(db: sqlite3.Connection) -> dict[str, list[tuple[Any, ...]]]:
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return {table: db.execute(f"SELECT {','.join(columns)} FROM {table} ORDER BY 1, 2").fetchall()
                for table, columns in COLUMNS.items()}
    return record.read(rows, long=True)


_corpus: str | None = None


def corpus() -> str:
    """Text as it is in real conversations: the source of this project, shuffled the same way each time."""
    global _corpus
    if _corpus is None:
        files = sorted(path for path in (ROOT / "openprogram").rglob("*.py"))[:1500]
        random.Random(5).shuffle(files)
        _corpus = "".join(path.read_text(encoding="utf-8") for path in files)
    return _corpus


# Measured percentiles, in characters, of the outputs and inputs of calls in 12 real conversations.
_OUTPUT = [(0, 10), (.1, 19), (.5, 549), (.75, 3286), (.9, 9479), (.99, 31858), (.999, 47496), (1, 200000)]
_INPUT = [(0, 20), (.1, 77), (.5, 317), (.75, 698), (.9, 2213), (.99, 22979), (.999, 41139), (1, 115000)]


def _draw(chance: random.Random, percentiles: list[tuple[float, int]]) -> int:
    x = chance.random()
    for (a, low), (b, high) in zip(percentiles, percentiles[1:]):
        if x <= b:
            return int(low * (high / low) ** ((x - a) / (b - a)))
    raise AssertionError


#: Millions of characters that ``build`` makes and packs; a longer conversation says them again under new ids.
_DIFFERENT = 60


def build(record: Record, megabytes: float, *, calls: int = 1200, seed: int = 1) -> int:
    """Fill a record with turns of about ``calls`` calls and the measured sizes; the characters put in."""
    chance = random.Random(seed)
    source = corpus()

    def cut(length: int) -> str:
        at = chance.randrange(len(source) - length - 1)
        return source[at:at + length]

    def put(nodes: list[tuple[Any, ...]], parts: list[tuple[Any, ...]], bodies: list[tuple[Any, ...]], answer: int) -> None:
        with record.write(False) as w:
            w.rows("node", nodes)
            w.rows("part", parts)
            w.rows("body", bodies)
            w.advance("main", answer)

    total, n, depth, before, turn = 0, 0, 0, None, 0
    made: list[tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[Any, ...]], int]] = []
    while total < megabytes * 1e6:
        if total >= _DIFFERENT * 1e6:
            nodes, parts, bodies, length = made[turn % len(made)]
            shift, deeper = n + 1 - nodes[0][0], depth + 1 - nodes[0][7]
            n, answer = n + len(nodes), n + 2
            put([(number + shift, f"{id[0]}{turn}{id[id.index('.'):] if '.' in id else ''}", role, kind, name,
                  before if role == "user" else answer - 1 if role == "llm" else None, caller and answer,
                  1 if caller else level + deeper, number + shift, number + shift, "done", None, number + shift, brief, None)
                 for number, id, role, kind, name, _, caller, level, *_when, brief, _attrs in nodes],
                [(node + shift, idx, type, form, ref and ref + shift, *rest) for node, idx, type, form, ref, *rest in parts],
                [(id + 16 * shift, *rest) for id, *rest in bodies], answer)
            total, depth, before, turn = total + length, depth + 2, answer, turn + 1
            continue
        started = total
        nodes, parts, bodies = [], [], []

        def add(id: str, role: str, name: str | None, predecessor: int | None, caller: int | None, depth: int,
                brief: str | None = None) -> int:
            nonlocal n
            n += 1
            nodes.append((n, id, role, None, name, predecessor, caller, depth, n, n, "done", None, n, brief, None))  # noqa: B023
            return n

        def say(node: int, idx: int, type: str, length: int) -> None:
            nonlocal total
            parts.append((node, idx, type, "text", None, pack(cut(length)), None))  # noqa: B023
            total += length

        asked = add(f"u{turn}", "user", None, before, None, depth + 1)
        say(asked, 0, "text", chance.randint(40, 700))
        answer = add(f"a{turn}", "llm", "model", asked, None, depth + 2)
        idx = 0
        for i in range(calls):
            for type, longest in (("thinking", 700), ("text", 1000)):
                if chance.random() < .17:
                    say(answer, idx, type, chance.randint(50, longest))
                    idx += 1
            value = {"command": cut(_draw(chance, _INPUT)), "description": cut(30)}
            output = cut(_draw(chance, _OUTPUT))
            number = add(f"c{turn}.{i}", "code", "bash", None, answer, 1, brief_of(value))
            written = dumps(value)
            bodies += [(number * 16, "json", len(written), pack(written)),
                       (number * 16 + 1, "text", len(output), pack(output))]
            total += len(written) + len(output)
            parts.append((answer, idx, "call", None, number, None, None))
            idx += 1
        say(answer, idx, "text", 1500)
        put(nodes, parts, bodies, answer)
        if megabytes > _DIFFERENT:
            made.append((nodes, parts, bodies, total - started))
        depth, before, turn = depth + 2, answer, turn + 1
    return total
