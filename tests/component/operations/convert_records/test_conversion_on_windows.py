"""The conversion where Windows refuses what other systems allow: long paths, open files, a folder in the way."""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.host._platform.filesystem import deep_directory, remove_tree
from openprogram.state.store.record.old_form import any_left
from openprogram.operations.convert_records import conversion, convert_some, places, waiting
from openprogram.state.store.record import Record, close_all, old_form
from tests.support.old_conversations import unpack

ALL = {"everything", "helpers", "copied", "rewound", "summarized", "at-work"}


def states(step: conversion.Step) -> dict[str, str]:
    return {result.id: result.state for result in step.results}


@pytest.mark.parametrize("length", [160, 230])
def test_a_state_directory_with_a_long_path_is_converted(tmp_path: Path, length: int) -> None:
    """Its files lie past the 260 characters Windows allows a plain path."""
    state = Path(str(tmp_path / "d").ljust(length, "d"))
    unpack(deep_directory(state))
    try:
        assert states(convert_some(state)) == dict.fromkeys(ALL, "converted")
        assert waiting(deep_directory(state)) == [] and places.old_conversations(deep_directory(state)).found == {}
        record = Record(deep_directory(state) / "conversations/everything")
        named = [part.attrs["path"] for message in record.walk() for part in message.parts if part.type == "file"]
        assert named and not [path for path in named if path.startswith("\\\\?\\")]     # as the texts name them
    finally:
        close_all()
        remove_tree(state)


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to delete an open file")
def test_what_a_killed_conversion_left_open_keeps_no_other_one_waiting(state: Path) -> None:
    left = state / "conversations/.converting/helpers/files/one"
    left.parent.mkdir(parents=True)
    left.write_text("half")
    with subprocess.Popen([sys.executable, "-c", "import sys; one = open(sys.argv[1], 'rb'); print('open', flush=True); sys.stdin.read()",
                           str(left)], stdin=subprocess.PIPE, stdout=subprocess.PIPE) as other:
        assert other.stdout is not None and other.stdin is not None and other.stdout.readline().strip() == b"open"
        assert states(convert_some(state)) == {**dict.fromkeys(ALL, "converted"), "helpers": "failed"}
        assert [(about["id"], about["state"]) for about in waiting(state)] == [("helpers", "waiting")]
        other.stdin.close()
    assert states(convert_some(state, first=["helpers"])) == {"helpers": "converted"}


def test_an_empty_folder_in_the_place_of_a_conversation_is_not_another_one(state: Path) -> None:
    (state / "conversations/helpers").mkdir(parents=True)
    assert states(convert_some(state)) == dict.fromkeys(ALL, "converted")


def test_the_time_of_a_step_goes_to_conversations_and_not_to_finding_them(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """To list thousands of conversations takes Windows seconds: longer than a step."""
    clock = [0.0]
    find = places.old_conversations

    def slow(state: Path) -> old_form.Look:
        clock[0] += 100
        return find(state)
    monkeypatch.setattr(conversion, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time, process_time=time.process_time))
    monkeypatch.setattr(places, "old_conversations", slow)
    step = convert_some(state, seconds=50)
    assert set(states(step)) == ALL and not step.more


def test_a_list_that_cannot_be_read_does_not_say_that_nothing_is_left(state: Path) -> None:
    """What old conversations name in the shared folder is kept until none is left."""
    root = state / "conversations"
    assert waiting(state) and any_left(root)         # before the first step
    convert_some(state, seconds=0)
    (root / ".converting/list.json").write_bytes(b"")
    assert waiting(state) and any_left(root)
    convert_some(state)
    assert not waiting(state) and not any_left(root)


def test_an_error_of_the_database_ends_the_step_of_that_conversation_only(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also one that names itself as its cause: whoever looks for the cause comes to an end."""
    connect = Record._connect

    def refused(self: Record, mode: str) -> sqlite3.Connection:
        if Path(self.folder).name == "helpers" and Path(self.path).exists():
            error = sqlite3.OperationalError("disk I/O error")
            raise error from error
        return connect(self, mode)
    monkeypatch.setattr(Record, "_connect", refused)
    assert states(convert_some(state)) == {**dict.fromkeys(ALL, "converted"), "helpers": "failed"}
