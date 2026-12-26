"""An old conversation whose id another conversation has: it comes in under a new one, once, and those that name it find it."""
from __future__ import annotations

import json
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from openprogram.operations.convert_records import conversion, convert_some, waiting
from openprogram.state.store.catalog import open_catalog
from openprogram.state.store.record import (
    Record, close_all, delete, finish_deletions, fork, is_deleted, old_form, old_ids, old_imports, open_record)
from tests.support.conversation_record import user
from tests.support.old_conversations import files, folder, old_files, signed, unpack, write_long

HELPERS = old_ids.next_id("helpers")


def states(step: conversion.Step) -> dict[str, str]:
    return {result.id: result.state for result in step.results}


def take(state: Path, id: str) -> None:
    """Somebody made another conversation with this id, and used it."""
    record = Record(state / "conversations" / id, session_id=id, create=True)
    user(record, "another", "another one")
    open_catalog(state / "conversations").update(record)
    record.close()


def ids(state: Path) -> set[str]:
    return {path.name for path in (state / "conversations").iterdir() if (path / "record.sqlite").exists()}


def test_it_comes_in_under_a_new_id_and_the_other_one_is_not_touched(state: Path) -> None:
    root, before = state / "conversations", old_files(state, "helpers")
    take(state, "helpers")
    results = {result.id: result for result in convert_some(state).results}
    assert (results["helpers"].state, results["helpers"].now) == ("converted", HELPERS)
    other, record = open_record("helpers", root=root), open_record(HELPERS, root=root)
    assert other.node("another") and other.node("u1") is None and record.node("u1") and record.node("another") is None
    assert record.item("field", "title") == "About helpers"
    assert files(state / "conversations-before" / HELPERS) == before and not folder(state, "helpers").exists()
    assert waiting(state) == [] and not old_form.needs_a_pass(root)
    now = ids(state)
    assert convert_some(state) == ([], False) and ids(state) == now
    assert open_catalog(root).compare().changed == []


@pytest.mark.parametrize("copied_first", [True, False], ids=["the copy first", "the copy last"])
def test_what_names_it_names_the_new_one(state: Path, copied_first: bool) -> None:
    root = state / "conversations"
    card = json.dumps({"function": "attach", "attach": {"session_id": "helpers", "head_id": "h2", "prompt": "session helpers"}})
    log = next(folder(state, "copied").glob("agents/*.jsonl"))
    whole = log.read_text(encoding="utf-8")
    assert '"metadata":{"source":"web","display":"normal"}' in whole
    log.write_text("\n".join(_with_a_card(line, card) for line in whole.splitlines()) + "\n", encoding="utf-8", newline="\n")
    take(state, "helpers")
    first = "copied" if copied_first else "helpers"
    assert states(convert_some(state, first=[first], seconds=0)) == {first: "converted"}
    assert set(states(convert_some(state)).values()) == {"converted"}
    copied, record, other = (open_record(id, root=root) for id in ("copied", HELPERS, "helpers"))
    assert copied.item("field", "forked_from") == {"conversation": HELPERS, "node": "a1"}
    assert record.item("fork", "copied")["node"] == "a1" and other.items("fork") == {}
    assert copied.node("k1").attrs["attach"] == {"session_id": HELPERS, "head_id": "h2", "prompt": "session helpers"}
    assert record.node("card").attrs["attach"]["session_id"] == HELPERS        # and it names itself so
    assert convert_some(state) == ([], False)


def _with_a_card(line: str, card: str) -> str:
    if '"id":"k1"' not in line or '"node.put"' not in line:
        return line
    held = json.loads(line)
    held.pop("crc")
    held["data"]["payload"]["metadata"].update(json.loads(card))
    return signed(held)


def test_one_that_cannot_be_told_now_is_told_later_and_the_others_at_once(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, rename_in, told = state / "conversations", conversion.links.rename_in, []
    convert_some(state, first=["copied", "at-work", "rewound"], seconds=0)
    take(state, "helpers")

    def failing(record: Record, ids: Any) -> bool:
        if record.session_id == "at-work":
            raise PermissionError("held")
        told.append(record.session_id)
        return rename_in(record, ids)
    monkeypatch.setattr(conversion.links, "rename_in", failing)
    convert_some(state)
    assert {"copied", "rewound"} <= set(told) and old_form.needs_a_pass(root)
    monkeypatch.undo()
    convert_some(state)
    assert not old_form.needs_a_pass(root) and open_record("copied", root=root).item("field", "forked_from")["conversation"] == HELPERS


def test_what_was_copied_from_the_other_one_stays_its_copy(state: Path) -> None:
    root = state / "conversations"
    take(state, "helpers")
    fork(open_record("helpers", root=root), "another", "a copy of today")
    convert_some(state)
    assert set(open_record("helpers", root=root).items("fork")) == {"a copy of today"}
    assert open_record("a copy of today", root=root).item("field", "forked_from")["conversation"] == "helpers"
    assert set(open_record(HELPERS, root=root).items("fork")) == {"copied"}


def test_its_runs_and_its_journals_are_its_own(state: Path) -> None:
    take(state, "at-work")
    take(state, "everything")
    assert set(states(convert_some(state)).values()) == {"converted"}
    for id in ("at-work", "everything"):
        record = open_record(old_ids.next_id(id), root=state / "conversations")
        held = record.read(lambda db: [conversion.reading.json_cell(cell) for cell, in db.execute(
            "SELECT value FROM item WHERE value IS NOT NULL AND space LIKE 'run.%'")])
        assert held and id not in {row.get("session_id") for row in held if isinstance(row, dict)}


def test_a_source_of_another_app_goes_on_in_one_of_them(state: Path) -> None:
    root = state / "conversations"
    take(state, "helpers")
    with open_record("helpers", root=root).write() as w:
        w.put("source", "codex:4", {"turns": 2})
    open_catalog(root).compare()
    ledger = state / "imports/external_sessions.json"
    ledger.parent.mkdir()
    ledger.write_text(json.dumps({"version": 5, "sources": {
        key: {"session_id": "helpers", "turns": 1, "path": "/p"} for key in ("codex:4", "codex:5")}}))
    convert_some(state)
    assert set(open_record("helpers", root=root).items("source")) == {"codex:4"}
    assert set(open_record(HELPERS, root=root).items("source")) == {"codex:5"}
    assert open_catalog(root).source("codex:5").conversation == HELPERS


def test_the_next_id_can_be_taken_too(state: Path) -> None:
    take(state, "helpers")
    take(state, HELPERS)
    convert_some(state)
    now = old_ids.next_id(HELPERS)
    assert open_record(now, root=state / "conversations").node("u1") and convert_some(state) == ([], False)


def test_somebody_takes_the_id_while_it_is_converted(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    make = conversion.make

    def taken_meanwhile(work: Path, id: str, *rest: Any) -> Any:
        found = make(work, id, *rest)
        if id == "helpers":
            take(state, id)
        return found
    monkeypatch.setattr(conversion, "make", taken_meanwhile)
    assert states(convert_some(state))["helpers"] == "converted"
    assert open_record(HELPERS, root=state / "conversations").node("u1")
    assert open_record("copied", root=state / "conversations").item("field", "forked_from")["conversation"] == HELPERS


def test_in_the_folder_of_its_project_it_comes_in_once_and_stays_deleted(state: Path, tmp_path: Path) -> None:
    root, place = state / "conversations", tmp_path / "code/.openprogram/sessions/helpers"
    place.parent.mkdir(parents=True)
    folder(state, "helpers").rename(place)
    (state / "projects/.chats-locations.json").write_text(json.dumps({"helpers": str(place)}))
    before = files(place)
    take(state, "helpers")
    assert old_form.any_waits(root) and old_form.due(root) == 0
    assert states(convert_some(state))["helpers"] == "converted" and files(place) == before
    old_ids._through.clear()        # as in another process
    assert not old_form.any_waits(root) and not old_form.needs_a_pass(root) and convert_some(state) == ([], False)
    delete(open_record(HELPERS, root=root))
    old_ids._through.clear()
    assert convert_some(state) == ([], False) and ids(state) >= {"helpers"} and HELPERS not in ids(state)


@pytest.mark.parametrize("step", ["before", "after"])
def test_that_the_other_one_was_deleted_does_not_delete_it(state: Path, step: str) -> None:
    root = state / "conversations"
    take(state, "helpers")
    if step == "after":
        convert_some(state)
    delete(open_record("helpers", root=root))
    finish_deletions(root)
    convert_some(state)
    assert is_deleted(root, "helpers") and open_record(HELPERS, root=root).node("u1")
    assert (state / "conversations-before" / HELPERS).is_dir()


def test_a_deleted_one_does_not_come_back(state: Path) -> None:
    root = state / "conversations"
    take(state, "helpers")
    unpack(state.with_name("again"), "helpers")
    convert_some(state)
    delete(open_record(HELPERS, root=root))
    assert not (state / "conversations-before" / HELPERS).exists()
    shutil.move(folder(state.with_name("again"), "helpers"), folder(state, "helpers"))      # a backup of the old folder
    convert_some(state)
    assert HELPERS not in ids(state) and not folder(state, "helpers").exists() and open_record("helpers", root=root).node("another")


@pytest.mark.parametrize("other", ["is there", "was deleted too"])
def test_one_the_former_program_deleted_does_not_come_back(state: Path, other: str) -> None:
    """That program marked it, and was killed before its folder was gone."""
    root, mark = state / "conversations", state / "projects/.deleted/helpers"
    take(state, "helpers")
    if other == "was deleted too":
        delete(open_record("helpers", root=root))
    mark.parent.mkdir()
    mark.write_text(json.dumps({"deleted_at": 1_700_000_000.0}))
    ledger = state / "imports/external_sessions.json"
    ledger.parent.mkdir()
    ledger.write_text(json.dumps({"version": 5, "sources": {"codex:4": {"session_id": "helpers", "path": "/p"}}}))
    assert old_imports.follower_of(root, "codex:4") == "helpers" and not old_form.is_taken(root, "helpers")
    assert convert_some(state, first=["helpers"], seconds=0).results[0].state == "deleted" and old_form.needs_a_pass(root)
    for _ in range(2):
        assert "helpers" not in states(convert_some(state)) and HELPERS not in ids(state)
        assert not folder(state, "helpers").exists() and not (state / "conversations-before" / HELPERS).exists()
        assert is_deleted(root, HELPERS) and not old_form.needs_a_pass(root)
        assert open_catalog(root).source("codex:4").fate == "deleted"      # its app does not bring it back either
    if other == "is there":
        assert open_record("helpers", root=root).node("another") and not is_deleted(root, "helpers")


def test_a_converted_one_the_former_program_deleted_later_keeps_its_record(state: Path, tmp_path: Path) -> None:
    root, place = state / "conversations", tmp_path / "code/.openprogram/sessions/helpers"
    place.parent.mkdir(parents=True)
    folder(state, "helpers").rename(place)
    (state / "projects/.chats-locations.json").write_text(json.dumps({"helpers": str(place)}))
    convert_some(state)
    (state / "projects/.deleted").mkdir()
    (state / "projects/.deleted/helpers").write_text("{}")
    convert_some(state)
    assert open_record("helpers", root=root).node("u1") and not is_deleted(root, HELPERS) and not old_form.needs_a_pass(root)


@pytest.mark.parametrize("left", ["a part", "its first line"])
@pytest.mark.parametrize("taken", [False, True], ids=["under its id", "under a new id"])
def test_what_a_move_left_in_another_project_is_no_second_conversation(state: Path, left: str, taken: bool) -> None:
    root, other = state / "conversations", state / "projects/other/chats/helpers"
    shutil.copytree(folder(state, "helpers"), other)
    (state / "projects/.chats-locations.json").write_text(json.dumps({"helpers": str(other)}))
    for log in old_form.log_files(folder(state, "helpers")):
        lines = log.read_bytes().splitlines(keepends=True)
        log.write_bytes(b"".join(lines[:len(lines) // 2 if left == "a part" else 1]))
    if taken:
        take(state, "helpers")
    own = HELPERS if taken else "helpers"
    assert states(convert_some(state))["helpers"] == "converted" and open_record(own, root=root).node("h2")
    now = ids(state)
    result, = convert_some(state).results
    assert (result.id, result.state, ids(state)) == ("helpers", "refused", now) and "what was left" in result.reason
    assert folder(state, "helpers").is_dir() and not old_form.any_waits(root) and not old_form.needs_a_pass(root)


def test_another_old_conversation_with_the_id_of_a_converted_one_comes_in(state: Path, tmp_path: Path) -> None:
    """Both are of the old form, and share no message."""
    root = state / "conversations"
    convert_some(state, first=["helpers"], seconds=0)
    write_long(state, "helpers", 1)
    assert states(convert_some(state))["helpers"] == "converted" and open_record(HELPERS, root=root).node("a0")


def test_one_that_was_refused_because_of_its_id_is_tried_again(state: Path) -> None:
    take(state, "helpers")
    noted = state / "conversations/.converting/list.json"
    noted.parent.mkdir()
    noted.write_text(json.dumps({"failed": {}, "refused": {"helpers": {
        "rule": 1, "logs": old_form.logs_of(folder(state, "helpers")), "reason": "there is another conversation with this id"}}}))
    assert old_form.needs_a_pass(state / "conversations")
    assert states(convert_some(state))["helpers"] == "converted" and json.loads(noted.read_text())["refused"] == {}


def test_one_an_older_program_went_on_in_stays_and_is_not_doubled(state: Path, tmp_path: Path) -> None:
    place = tmp_path / "code/.openprogram/sessions/helpers"
    place.parent.mkdir(parents=True)
    folder(state, "helpers").rename(place)
    (state / "projects/.chats-locations.json").write_text(json.dumps({"helpers": str(place)}))
    convert_some(state)
    log = next(place.glob("agents/*.jsonl"))
    log.write_text(log.read_text(encoding="utf-8") + "{}\n", encoding="utf-8")
    now = ids(state)
    result, = convert_some(state).results
    assert (result.state, ids(state)) == ("refused", now) and "went on" in result.reason
    assert not old_form.any_waits(state / "conversations")


# -- killed --------------------------------------------------------------------


@pytest.mark.parametrize("part", range(4))
@pytest.mark.parametrize("where", ["in the state directory", "in its project"])
def test_killed_at_any_change_it_comes_in_once(killed_at: Callable[[Path, int], bool], tmp_path: Path, part: int, where: str) -> None:
    at = part + 1
    while _survives(killed_at, tmp_path / str(at), at, where == "in its project"):
        at += 4
    assert at > 40


def _survives(killed_at: Callable[[Path, int], bool], place: Path, at: int, in_its_project: bool) -> bool:
    state = unpack(place / "state", "helpers", "copied")
    root, before = state / "conversations", old_files(state, "helpers")
    if in_its_project:
        old = place / "code/.openprogram/sessions/helpers"
        old.parent.mkdir(parents=True)
        folder(state, "helpers").rename(old)
        (state / "projects/.chats-locations.json").write_text(json.dumps({"helpers": str(old)}))
    take(state, "helpers")
    close_all()
    killed = killed_at(state, at)
    old_ids._through.clear()
    if (root / HELPERS).exists():
        assert Record(root / HELPERS).is_whole(), at
    convert_some(state)
    assert ids(state) == {"helpers", "copied", HELPERS} and waiting(state) == [], at
    assert files(old if in_its_project else state / "conversations-before" / HELPERS) == before, at
    copied, record, other = (open_record(id, root=root) for id in ("copied", HELPERS, "helpers"))
    assert copied.item("field", "forked_from") == {"conversation": HELPERS, "node": "a1"}, at
    assert record.item("fork", "copied") is not None and other.items("fork") == {} and other.node("another") is not None, at
    assert record.node("card").attrs["attach"]["session_id"] == HELPERS, at
    assert not old_form.needs_a_pass(root) and convert_some(state) == ([], False), at
    assert open_catalog(root).compare().changed == [], at
    close_all()
    return killed
