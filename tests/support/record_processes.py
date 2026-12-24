"""Records under other processes, for ``tests/integration/store/record``."""
from __future__ import annotations

import os
import random
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from openprogram.state.store.record import Deleted, Record, visit
from tests.support.conversation_record import ROOT, content, user


def new_record(folder: Path) -> Record:
    return Record(folder, create=True)


class Process:
    def __init__(self, home: Path, *arguments: object) -> None:
        self.lines = home / f"lines-{uuid.uuid4().hex}"  # two may begin within one tick of a clock
        with open(self.lines, "wb") as out:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "tests.support.record_worker", *map(str, arguments)], cwd=ROOT,
                env={**os.environ, "HOME": str(home / "home"), "PYTHONPATH": str(ROOT)}, stdout=out, stderr=out)

    def said(self) -> list[str]:
        # A line that was cut by the kill was not acknowledged.
        return self.lines.read_text(encoding="utf-8").split("\n")[:-1]

    def wait_for(self, count: int, timeout: float = 60) -> None:
        end = time.monotonic() + timeout
        while len(self.said()) < count:
            assert time.monotonic() < end and self.process.poll() is None, self.said()[-5:]
            time.sleep(0.01)

    def end(self, timeout: float = 60) -> list[str]:
        self.process.wait(timeout)
        return self.said()

    def kill(self) -> list[str]:
        self.process.kill()
        return self.end()


def missing_writes(folder: Path, said: list[str]) -> list[str]:
    record = Record(folder)
    found = {row[1]: row for row in content(record)["node"]}
    missing = []
    for line in said:
        kind, id, *more = line.split()
        good = id in found
        if good and kind == "delta":
            good = f"<{id}.{more[0]}>" in record.parts(id)[0].text
        elif good and kind == "call":
            node = record.node(f"{id}c")
            good = node is not None and node.output == id * 900 and node.input == {"command": id * 300}
        elif good and kind == "end":
            good = record.node(id).status == "done"
        if not good:
            missing.append(line)
    record.rest()
    return missing


def kill_writers(home: Path, kills: int) -> None:
    """Two processes write; ``kills`` times one of them is killed somewhere in its writing and another begins."""
    folder = home / "record"
    new_record(folder).rest()
    chance = random.Random()
    start = {"A": 0, "B": 0}
    running: dict[str, Process] = {}
    said: list[str] = []

    def begin(name: str) -> None:
        start[name] += 100_000
        running[name] = Process(home, "write", folder, name, start[name])
    begin("A")
    begin("B")
    for _ in range(kills):
        name = chance.choice("AB")
        began, lines = time.monotonic(), chance.randint(30, 90)
        running[name].wait_for(lines)
        time.sleep(chance.uniform(0, min(.05, 2 * (time.monotonic() - began) / lines)))     # between two of its lines
        said += running[name].kill()
        begin(name)
    for name in "AB":
        running[name].wait_for(1)
        said += running[name].kill()
    assert [line for line in said if line.split()[0] not in ("reply", "delta", "call", "end")] == []
    assert len(said) > 20 * kills
    assert missing_writes(folder, said) == []


def delete_beside_users(home: Path, times: int) -> None:
    for i in range(times):
        record = new_record(home / "all" / "record")
        user(record, "a", "x")
        writer = Process(home, "use_until_deleted", record.folder)
        ends: list[object] = []

        def read(record: Record = record, ends: list[object] = ends) -> None:
            while True:
                try:
                    record.screen()
                    if os.name == "nt" and record.item("field", "removed"):
                        record.close()      # Windows moves no folder while somebody has a file of it open
                        raise Deleted
                except Deleted:
                    ends.append("end")
                    return
                except Exception as error:
                    ends.append(error)
                    return
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        writer.wait_for(3)
        remover = Process(home, "remove", record.folder)
        assert remover.end()[0].startswith("deleted")
        assert writer.end()[-1] == "end"
        reader.join(30)
        assert ends == ["end"]
        record.close()
        if os.name == "nt":
            from openprogram.state.store.record import finish_deletions
            assert finish_deletions(home / "all") == 0
        assert not Path(record.folder).exists()
        assert list((home / "all" / ".trash").iterdir()) == []
        # The mark of the deletion is what refuses the next one of this name.
        (home / "all" / ".deleted" / "record").unlink()


def visit_many(home: Path, count: int) -> None:
    record = new_record(home / "seed")
    user(record, "a", "x")
    record.rest()
    for i in range(count):
        shutil.copytree(home / "seed", home / "many" / str(i))
    began = time.process_time()
    for i in range(count):
        assert visit(home / "many" / str(i), lambda db: db.execute("SELECT max(changed) FROM node").fetchone()[0])
    used = time.process_time() - began
    assert {tuple(sorted(os.listdir(home / "many" / str(i)))) for i in range(count)} == {("record.lock", "record.sqlite")}
    assert used < 0.003 * count, used
