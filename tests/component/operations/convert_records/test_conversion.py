"""Where each folder is before, while and after a conversation is converted, also when the process is killed."""
from __future__ import annotations

import errno
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from openprogram.host._platform import locking
from openprogram.operations.convert_records import conversion, convert_some, waiting
from openprogram.state.store.catalog import open_catalog
from openprogram.state.store.record import Record, old_form, open_record
from tests.support.conversation_record import user
from tests.support.old_conversations import files, folder, old_files, unpack

ROOT = Path(__file__).resolve().parents[4]


def states(step: conversion.Step) -> dict[str, str]:
    return {result.id: result.state for result in step.results}


def test_the_old_folder_moves_away_complete_and_a_second_run_has_nothing_to_do(state: Path) -> None:
    before = {id: old_files(state, id) for id in ("everything", "helpers", "at-work")}
    step = convert_some(state)
    assert set(states(step).values()) == {"converted"} and not step.more
    assert {id: files(state / "conversations-before" / id) for id in before} == before
    assert not list((state / "projects/default/chats").iterdir()) or not files(state / "projects/default/chats")
    now = files(state / "conversations")
    assert convert_some(state) == ([], False)
    assert files(state / "conversations") == now and waiting(state) == []


def test_what_files_were_before_a_turn_is_linked_and_what_may_be_written_again_is_copied(state: Path) -> None:
    convert_some(state)
    before, now = state / "conversations-before/everything/.file-recovery", state / "conversations/everything/file-undo"
    assert files(before) == files(now) != {}
    assert (before / "blobs/00ff").samefile(now / "blobs/00ff")
    assert not (before / "turn-1/manifest.json").samefile(now / "turn-1/manifest.json")


def test_whatever_else_is_kept_beside_a_conversation_comes_along(state: Path) -> None:
    place = folder(state, "helpers")
    for name in ("always_on_reports.jsonl", "topics.json", "steer-images/one.png", "jobs.lock", "checkpoint/fold.json"):
        (place / name).parent.mkdir(exist_ok=True)
        (place / name).write_text(name)
    convert_some(state)
    now = state / "conversations/helpers"
    assert {path.name for path in now.iterdir()} == {
        "record.sqlite", "record.lock", "always_on_reports.jsonl", "topics.json", "steer-images"}
    assert (now / "steer-images/one.png").read_text() == "steer-images/one.png"
    assert not (now / "topics.json").samefile(state / "conversations-before/helpers/topics.json")


def test_a_conversation_with_damaged_lines_is_converted_with_what_is_left(state: Path) -> None:
    log = next(folder(state, "rewound").glob("agents/*.jsonl"))
    log.write_bytes(log.read_bytes().replace(b'"payload":{"id":"u2"', b'"payload":{"id":"2u"', 1))
    result, = convert_some(state, first=["rewound"], seconds=0).results
    assert (result.state, result.unusual["damaged line"]) == ("converted", 1)
    record = open_record("rewound", root=state / "conversations")
    after = record.node("a2")
    assert after is not None and after.attrs["unreadable_before"] and "u1" in [node.id for node in record.chain("a3b")]


def test_an_opened_conversation_is_next_and_a_list_says_which_ones_wait(state: Path) -> None:
    index = state / "projects/.chats-index.json"
    index.write_text(json.dumps({"copied": {"id": "copied", "title": "A copy", "pinned": False, "updated_at": 5}}))
    step = convert_some(state, first=["rewound"], seconds=0)
    assert states(step) == {"rewound": "converted"} and step.more
    listed = {about["id"]: about for about in waiting(state)}
    assert set(listed) == {"everything", "summarized", "at-work", "helpers", "copied"}
    assert listed["copied"] == {"id": "copied", "title": "A copy", "pinned": False, "updated_at": 5, "project_id": "default",
                                "state": "waiting"}


def test_the_newest_conversation_is_first(state: Path) -> None:
    import os
    for age, id in enumerate(("helpers", "summarized", "copied", "at-work", "rewound", "everything")):
        for log in folder(state, id).glob("agents/*.jsonl"):
            os.utime(log, (1_000_000 - age, 1_000_000 - age))
    assert [result.id for result in convert_some(state).results] == [
        "helpers", "summarized", "copied", "at-work", "rewound", "everything"]


def test_what_the_owner_deleted_does_not_come_back(state: Path) -> None:
    marks = state / "projects/.deleted"
    marks.mkdir()
    (marks / "copied").write_text(json.dumps({"deleted_at": 7.5, "session_id": "copied"}))
    ledger = state / "imports/external_sessions.json"
    ledger.parent.mkdir()
    ledger.write_text(json.dumps({"version": 5, "sources": {
        "codex:1": {"session_id": "copied", "deleted": True}, "codex:2": {"session_id": "gone", "deleted": True},
        "codex:3": {"empty": True, "turns": 0}, "codex:4": {"session_id": "helpers", "turns": 3, "path": "/p"}}}))
    with open(ledger.with_name("external_sessions.journal.jsonl"), "w") as journal:
        journal.write(json.dumps({"key": "codex:4", "entry": {"session_id": "helpers", "turns": 4, "path": "/p"}}) + "\n{\"key")
    results = states(convert_some(state))
    assert "copied" not in results and not (state / "conversations/copied").exists() and waiting(state) == []
    assert conversion.convert(state, "copied", folder(state, "copied")).state == "deleted"      # deleted meanwhile
    assert open_record("helpers", root=state / "conversations").items("source") == {"codex:4": {"turns": 4, "path": "/p"}}
    mark = json.loads((state / "conversations/.deleted/copied").read_text())
    assert (mark["id"], mark["deleted"], list(mark["sources"])) == ("copied", 7500, ["codex:1"])
    catalog = open_catalog(state / "conversations")
    catalog.compare()
    fates = {key: (source.fate, source.conversation) for key, source in catalog.sources("codex").items()}
    assert fates == {"codex:1": ("deleted", "copied"), "codex:2": ("deleted", "gone"), "codex:3": ("left_out", None),
                     "codex:4": ("followed", "helpers")}


def test_one_that_differs_stays_and_is_named_with_the_reason(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    before = old_files(state, "helpers")
    differences = conversion.comparison.differences
    monkeypatch.setattr(conversion.comparison, "differences", lambda view, record: {
        **differences(view, record), **({"head": 1} if view.session_id == "helpers" else {})})
    results = {result.id: result for result in convert_some(state).results}
    assert (results["helpers"].state, results["helpers"].differences) == ("refused", {"head": 1})
    assert old_files(state, "helpers") == before and folder(state, "helpers").is_dir()
    assert not (state / "conversations/helpers").exists() and not (state / "conversations/.converting/helpers").exists()
    assert [(about["id"], about["state"], about["reason"]) for about in waiting(state)] == [
        ("helpers", "refused", "its new form would differ")]
    # It is tried again only once its logs or the converter changed.
    assert convert_some(state).results == []
    monkeypatch.undo()
    monkeypatch.setattr(old_form, "RULE", old_form.RULE + 1)
    assert states(convert_some(state)) == {"helpers": "converted"} and waiting(state) == []


def _fails(monkeypatch: pytest.MonkeyPatch, id: str, error: Exception) -> list[str]:
    tried: list[str] = []
    make = conversion.make

    def failing(work: Path, made: str, *rest: Any) -> Any:
        tried.append(made)
        if made == id:
            raise error
        return make(work, made, *rest)
    monkeypatch.setattr(conversion, "make", failing)
    return tried


@pytest.mark.parametrize("error", [PermissionError("held"), sqlite3.OperationalError("locked"), MemoryError()], ids=lambda error: type(error).__name__)
def test_what_says_nothing_of_the_conversation_does_not_refuse_it(
        state: Path, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    tried = _fails(monkeypatch, "helpers", error)
    step = convert_some(state)
    assert states(step)["helpers"] == "failed" and not step.more
    assert [(about["id"], about["state"], about["reason"]) for about in waiting(state)] == [
        ("helpers", "waiting", type(error).__name__)]
    tried.clear()
    assert convert_some(state).results == [] and tried == []        # not again at once
    assert states(convert_some(state, first=["helpers"])) == {"helpers": "failed"}      # except when somebody opens it
    now = conversion.time.time()
    monkeypatch.setattr(conversion.time, "time", lambda: now + 500)     # the second time it waits twice as long
    assert convert_some(state).results == []
    monkeypatch.setattr(conversion.time, "time", lambda: now + 700)
    monkeypatch.setattr(conversion, "make", make_as_before)
    assert states(convert_some(state)) == {"helpers": "converted"} and waiting(state) == []


make_as_before = conversion.make


def _full() -> Exception:
    error = sqlite3.OperationalError("database or disk is full")
    error.sqlite_errorcode = sqlite3.SQLITE_FULL
    return error


@pytest.mark.parametrize("error", [OSError(errno.ENOSPC, "no space"), _full()], ids=("file", "record"))
def test_a_full_disk_ends_the_step_and_refuses_nothing(state: Path, monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    _fails(monkeypatch, "helpers", error)
    with pytest.raises(type(error)):
        convert_some(state, first=["helpers"])
    assert {about["state"] for about in waiting(state)} == {"waiting"} and len(waiting(state)) == 6
    monkeypatch.undo()
    assert set(states(convert_some(state)).values()) == {"converted"}


def test_a_record_is_in_use_while_its_old_folder_cannot_be_moved(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    put_away = conversion._put_away

    def held(state: Path, id: str, folder: Path) -> None:
        if id == "helpers":
            raise PermissionError("another program has a file open")
        put_away(state, id, folder)
    monkeypatch.setattr(conversion, "_put_away", held)
    assert states(convert_some(state))["helpers"] == "converted" and waiting(state) == []
    assert folder(state, "helpers").is_dir()
    monkeypatch.undo()
    assert states(convert_some(state)) == {"helpers": "converted"} and not folder(state, "helpers").exists()


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="a folder that may not be written keeps its files here")
def test_a_copy_with_a_read_only_folder_left_half_way_is_made_again(state: Path) -> None:
    """The Go module cache in a working folder makes such folders."""
    module = folder(state, "helpers") / "workdir/pkg/mod"
    module.mkdir(parents=True)
    (module / "go.mod").write_text("module x")
    half = state / "conversations/.converting/helpers/work/pkg/mod"
    half.mkdir(parents=True)
    (half / "go.mod").write_text("module x")
    module.chmod(0o555)
    half.chmod(0o555)
    assert states(convert_some(state, first=["helpers"], seconds=0))["helpers"] == "converted"
    copied = state / "conversations/helpers/work/pkg/mod"
    assert (copied / "go.mod").read_text() == "module x" and copied.stat().st_mode & 0o777 == 0o555


def test_of_two_places_the_recorded_one_is_in_use(state: Path) -> None:
    stale = state / "projects/another/chats/helpers"
    shutil.copytree(folder(state, "helpers"), stale)
    log = next(stale.glob("agents/*.jsonl"))
    log.write_bytes(log.read_bytes().split(b"\n")[0] + b"\n")
    locations = state / "projects/.chats-locations.json"
    for place in (folder(state, "helpers"), stale):
        locations.write_text(json.dumps({"helpers": "/before/it/was/copied/" + str(place.relative_to(state))}))
        assert conversion.places.old_conversations(state).found["helpers"] == place


def test_a_deletion_that_was_killed_is_ended_also_for_a_conversation_that_waits(state: Path) -> None:
    marks = state / "projects/.deleted"
    marks.mkdir()
    (marks / "copied").write_text(json.dumps({"deleted_at": 7.5}))
    (state / "conversations/.deleted").mkdir(parents=True)
    (state / "conversations/.deleted/everything").write_text("{}")
    assert set(states(convert_some(state))) == {"helpers", "rewound", "summarized", "at-work"}
    for id in ("copied", "everything"):
        assert old_files(state, id) == {} and not (state / "conversations-before" / id).exists(), id


def test_a_conversation_that_appeared_under_the_same_id_is_not_touched(state: Path) -> None:
    root = state / "conversations"
    user(Record(root / "helpers", create=True), "u1", "another one")
    results = {result.id: result for result in convert_some(state).results}
    assert results["helpers"].state == "refused" and "another conversation" in results["helpers"].reason
    assert open_record("helpers", root=root).node("u1") and folder(state, "helpers").is_dir()


def test_one_an_older_program_writes_waits(state: Path) -> None:
    lock = state / "projects/.locks/helpers.lock"
    lock.parent.mkdir()
    code = (f"import sys, time\nfrom openprogram.host._platform.locking import LOCK_EX, flock\nhandle = open({str(lock)!r}, 'a+b')\n"
            "flock(handle.fileno(), LOCK_EX)\nprint('held', flush=True)\nsys.stdin.read()")
    with subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as writer:
        assert writer.stdout is not None and writer.stdin is not None and writer.stdout.readline().strip() == b"held"
        step = convert_some(state)
        assert states(step)["helpers"] == "busy" and not step.more
        assert [(about["id"], about["state"]) for about in waiting(state)] == [("helpers", "waiting")]
        writer.stdin.close()
    assert states(convert_some(state)) == {"helpers": "converted"}
    with open(lock, "r+b") as handle:
        locking.flock(handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)      # given back


def test_one_whose_reading_ended_the_program_is_refused_and_the_others_go_on(state: Path) -> None:
    asked: list[Any] = []

    def starting(path: Path | None) -> bool:
        asked.append(path)
        return path is None or "helpers" not in path.parts
    results = states(convert_some(state, starting=starting))
    assert results.pop("helpers") == "refused" and set(results.values()) == {"converted"}
    assert asked[-1] is None and all(path is None or path.suffix == ".jsonl" for path in asked)


def test_messages_deleted_a_day_ago_are_gone_with_the_old_trash(state: Path) -> None:
    import os
    trash = state / "projects/.deleted-nodes/everything"
    for name, age in (("old", 25 * 3600), ("new", 3600)):
        (trash / name).mkdir(parents=True)
        (trash / name / "journal.json").write_text("{}")
        os.utime(trash / name, (os.stat(state).st_mtime - age,) * 2)
    convert_some(state)
    assert [path.name for path in trash.iterdir()] == ["new"]


def test_a_conversation_in_the_folder_of_its_project_is_found_and_that_folder_stays(state: Path, tmp_path: Path) -> None:
    place = tmp_path / "code/.openprogram/sessions/helpers"
    place.parent.mkdir(parents=True)
    folder(state, "helpers").rename(place)
    (state / "projects/.chats-locations.json").write_text(json.dumps({"helpers": str(place), "nowhere": "/gone/.openprogram/sessions/x"}))
    before = files(place)
    assert states(convert_some(state))["helpers"] == "converted"
    assert files(place) == before
    assert convert_some(state) == ([], False)


# -- killed --------------------------------------------------------------------


@pytest.fixture(scope="module")
def killed_at() -> Iterator[Callable[[Path, int], bool]]:
    """Converts in a process of its own that is killed at its ``at``-th change; whether it came that far."""
    worker = [sys.executable, "-m", "tests.support.convert_worker"]
    if not hasattr(os, "fork"):
        yield lambda state, at: subprocess.run([*worker, str(state), str(at)], cwd=ROOT, capture_output=True, timeout=60).returncode != 0
        return
    with subprocess.Popen([*worker, "--serve"], cwd=ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as serving:
        def killed(state: Path, at: int) -> bool:
            assert serving.stdin is not None and serving.stdout is not None
            print(json.dumps([str(state), at]), file=serving.stdin, flush=True)
            ended = json.loads(serving.stdout.readline())["exit"]
            assert ended in (0, -signal.SIGKILL), "the conversion failed by itself"
            return ended != 0
        yield killed


def _survives(killed_at: Callable[[Path, int], bool], place: Path, at: int, whole: dict[str, dict[str, bytes]]) -> bool:
    """Kill the conversion at its ``at``-th change; whether it came that far."""
    state = unpack(place, *whole)
    killed = killed_at(state, at)
    root = state / "conversations"
    for id, before in whole.items():
        # Nothing of the old one is lost, and what has the name of a conversation is a whole one.
        now = old_files(state, id)
        assert now == before, (at, id, set(before) ^ set(now))
        if (root / id).exists():
            record = Record(root / id)
            assert record.is_whole() and record.operation("conversion") is not None, (at, id)
            record.close()
    convert_some(state)
    assert waiting(state) == [], at
    for id, before in whole.items():
        assert (root / id / "record.sqlite").exists() and files(state / "conversations-before" / id) == before, (at, id)
    if "copied" in whole:
        assert open_record("helpers", root=root).item("fork", "copied") is not None, at
    assert open_catalog(root).compare().changed == [], at
    assert not [path for path in (root / ".converting").iterdir() if path.is_dir()], at
    return killed


@pytest.mark.parametrize("ids", [("everything",), ("helpers", "copied")], ids=lambda ids: ids[0])
@pytest.mark.parametrize("part", range(4))
def test_killed_at_any_change_it_goes_on_and_loses_nothing(killed_at, tmp_path: Path, part: int, ids: tuple[str, ...]) -> None:
    state = unpack(tmp_path / "whole", *ids)
    whole = {id: old_files(state, id) for id in ids}
    at = part + 1
    while _survives(killed_at, tmp_path / str(at), at, whole):
        at += 4
    assert at > 20
