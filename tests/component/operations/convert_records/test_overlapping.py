"""Several processes convert at once: each conversation in one of them, an opened one behind none, and a kill harms nothing."""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import ExitStack
from pathlib import Path
from typing import Any

import pytest

from openprogram.host._platform import locking
from openprogram.operations.convert_records import conversion, convert_some, waiting
from openprogram.state.store.catalog import open_catalog
from openprogram.state.store.record import Record, open_record
from openprogram.state.store.record import database as database_module
from openprogram.state.store.record.record import folder_name
from tests.support.old_conversations import files, old_files, write_long

ROOT = Path(__file__).resolve().parents[4]
IDS = ("everything", "rewound", "summarized", "at-work", "helpers", "copied")


def states(step: conversion.Step) -> dict[str, str]:
    return {result.id: result.state for result in step.results}


def _process(state: Path, *at: int) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-m", "tests.support.convert_worker", str(state), *map(str, at)], cwd=ROOT,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)


@pytest.fixture
def others(state: Path) -> Iterator[Any]:
    """Another process: ``others(id, ...)`` has it hold what a process holds that converts these."""
    with ExitStack() as held:
        def hold(*ids: str) -> threading.Event:
            taken, release = threading.Event(), threading.Event()

            def run() -> None:
                with ExitStack() as locks:
                    for id in ids:
                        assert locks.enter_context(conversion._claimed(state, folder_name(id)))
                    taken.set()
                    release.wait(30)
            thread = threading.Thread(target=run)
            thread.start()
            held.callback(thread.join)
            held.callback(release.set)
            assert taken.wait(10)
            return release
        yield hold


@pytest.mark.parametrize("at", [2, 12, 25, 45, 60])
def test_one_of_two_processes_is_killed_and_nothing_is_lost(state: Path, at: int) -> None:
    for number in range(10):
        write_long(state, f"long{number}", 10)
    ids = (*IDS, *(f"long{number}" for number in range(10)))
    whole = {id: old_files(state, id) for id in ids}
    killed, other = _process(state, at), _process(state)
    for process in (killed, other):
        process.communicate(timeout=60)
    assert killed.returncode != 0 and other.returncode == 0
    root = state / "conversations"
    for id, before in whole.items():
        assert old_files(state, id) == before, id
        if (root / id).exists():
            record = Record(root / id)
            assert record.is_whole() and record.operation("conversion") is not None, id
            record.close()
    convert_some(state)
    assert waiting(state) == []
    for id, before in whole.items():
        assert files(state / "conversations-before" / id) == before and open_record(id, root=root).is_whole(), id
    assert open_record("helpers", root=root).item("fork", "copied") is not None
    assert open_catalog(root).compare().changed == []
    assert not [path for path in (root / ".converting").iterdir() if path.is_dir() or path.stem in ids]


def test_two_processes_share_the_work(state: Path) -> None:
    for at in range(12):
        write_long(state, f"long{at}", 30)
    both = [_process(state), _process(state)]
    for process in both:
        assert process.communicate(timeout=60) and process.returncode == 0
    assert waiting(state) == [] and convert_some(state) == ([], False)
    noted = [open_record(path.name, root=path.parent).operation("conversion") for path in (state / "conversations").iterdir()
             if path.name[0] != "."]
    assert len(noted) == 18 and all(noted)
    assert open_record("helpers", root=state / "conversations").item("fork", "copied") is not None


def test_an_opened_one_waits_for_no_other(state: Path, others: Any) -> None:
    others(*(id for id in IDS if id != "rewound"))
    work = state / "conversations/.converting"
    with open(work / ".large.lock", "a+b") as large:
        locking.flock(large.fileno(), locking.LOCK_EX)      # a very long one is being converted
        began = time.monotonic()
        assert states(convert_some(state, first=["rewound"], seconds=0)) == {"rewound": "converted"}
        assert time.monotonic() - began < 10
    # The background leaves those alone that others are at, and does not come back for them at once.
    assert convert_some(state) == ([], False)


def test_one_that_is_opened_while_it_is_converted_is_waited_for(state: Path, others: Any) -> None:
    release = others("rewound")
    done: list[Any] = []
    opening = threading.Thread(target=lambda: done.append(convert_some(state, first=["rewound"], seconds=0)))
    opening.start()
    opening.join(0.3)
    assert opening.is_alive() and not (state / "conversations/rewound").exists()
    release.set()
    opening.join(30)
    assert states(done[0]) == {"rewound": "converted"}
    assert convert_some(state, first=["rewound"], seconds=0).results == []       # another one had done it


def test_the_drive_is_flushed_once_and_all_are_looked_at_once(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: Counter[str] = Counter()

    def counted(name: str, real: Any) -> Any:
        return lambda *args, **kwargs: (seen.update([name]), real(*args, **kwargs))[1]
    for at in range(6):
        write_long(state, f"long{at}", 3)
    open_catalog(state / "conversations")
    monkeypatch.setattr(database_module, "FLUSH_WITHIN", 3600.0)      # on a busy machine the lists come due during this
    flush = counted("flush", database_module.flush_file)
    monkeypatch.setattr(conversion, "flush_file", flush)
    monkeypatch.setattr(database_module, "flush_file", flush)
    monkeypatch.setattr("openprogram.state.store.record.files.flush_file", flush)
    for module, name in ((conversion.places, "old_conversations"), (conversion.places, "sources"), (conversion, "_write_noted"),
                         (conversion.old_form, "look"), (conversion.old_form, "named")):
        monkeypatch.setattr(module, name, counted(name, getattr(module, name)))
    converted = len(convert_some(state).results)
    assert converted == 12
    # One each before it takes its name, and one for the conversation that learns of its copy.
    assert converted <= seen.pop("flush") <= converted + 2
    assert seen.pop("named") == 2       # for the conversations, and for the rows of the list
    assert set(seen.values()) == {1}, seen


def test_it_pauses_for_the_processor_time_it_used_and_not_for_the_time_it_waited(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    clock, cpu, pauses = [0.0], [0.0], list[float]()
    waited = iter((0.0, 9.0, 0.1, 0.0, 0.0, 0.0))
    real = conversion._one

    def one(*args: Any, **kwargs: Any) -> Any:
        cpu[0] += 1.0
        clock[0] += 1.0 + next(waited)
        return real(*args, **kwargs)
    monkeypatch.setattr(conversion, "_one", one)
    monkeypatch.setattr(conversion.time, "process_time", lambda: cpu[0])
    monkeypatch.setattr(conversion.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(conversion.time, "sleep", lambda seconds: pauses.append(round(seconds, 6)))
    convert_some(state, rest=0.25)
    assert pauses == [0.25, 0.0, 0.15, 0.25, 0.25]      # nothing after the last one
