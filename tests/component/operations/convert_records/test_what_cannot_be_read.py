"""A drive that is not there now, a folder nobody may list and a file nobody may read: nothing counts as gone or as empty."""
from __future__ import annotations

import errno
import json
import math
import os
import shutil
import socket
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from openprogram.operations.convert_records import beside, conversion, convert_here, convert_some
from openprogram.state.store.catalog import open_catalog
from openprogram.state.store.project import project_store
from openprogram.state.store.project.project_store import ProjectStoreError
from openprogram.state.store.record import Record, delete, finish_deletions, is_deleted, old_form, old_imports, open_record
from openprogram.state.store.record.old_form import StillOld
from openprogram.state.store.session.session_store import SessionStore
from tests.support.conversations import use_state
from tests.support.old_conversations import files, folder, old_files, unpack, write_long

posix = pytest.mark.skipif(os.name == "nt" or not os.name == "nt" and os.geteuid() == 0, reason="needs permissions that hold")


def states(step: conversion.Step) -> dict[str, str]:
    return {result.id: result.state for result in step.results}


@pytest.fixture
def closed() -> Iterator[Callable[[Path], None]]:
    """Take every permission from a path, until the test ends or :func:`opened`."""
    were: list[Path] = []

    def close(path: Path) -> None:
        were.append(path)
        path.chmod(0)
    yield close
    for path in were:
        if path.exists():
            path.chmod(0o700)


@pytest.fixture
def store(state: Path, monkeypatch: pytest.MonkeyPatch) -> SessionStore:
    return use_state(monkeypatch, state)


def in_a_project(state: Path, drive: Path, id: str) -> Path:
    """Move a conversation into the folder of a project on ``drive``, as the former program kept it there."""
    place = drive / "code/.openprogram/sessions" / id
    place.parent.mkdir(parents=True)
    folder(state, id).rename(place)
    (state / "projects/.chats-locations.json").write_text(json.dumps({id: str(place)}))
    return place


def imported(state: Path, **sources: dict[str, Any]) -> None:
    ledger = state / "imports/external_sessions.json"
    ledger.parent.mkdir(exist_ok=True)
    ledger.write_text(json.dumps({"version": 5, "sources": {key.replace("_", ":"): entry for key, entry in sources.items()}}))


def reason_of(state: Path, id: str) -> str:
    told = old_form.noted(state / "conversations")
    return str((told["failed"].get(id) or told["refused"].get(id) or {}).get("reason"))


# -- one that is out of sight for a while ------------------------------------------


def test_one_on_a_drive_that_is_not_there_is_not_deleted(state: Path, tmp_path: Path, store: SessionStore) -> None:
    drive = tmp_path / "drive"
    place = in_a_project(state, drive, "helpers")
    imported(state, codex_4={"session_id": "helpers", "deleted": True, "path": "/p"})
    drive.rename(tmp_path / "taken out")
    convert_some(state)
    assert not (state / "conversations/.deleted/helpers").exists()
    row, = [row for row in store.list_sessions(limit=None, include_archived=True) if row["id"] == "helpers"]
    assert row["old_form_reason"] == old_form.AWAY
    for asked in (lambda: store.get_session("helpers"), lambda: store.create_session("helpers", "main")):
        with pytest.raises(StillOld, match=old_form.AWAY):
            asked()
    assert old_imports.follower_of(state / "conversations", "codex:4") == "helpers"
    assert not old_form.any_waits(state / "conversations")      # other sources are brought in all the same
    (tmp_path / "taken out").rename(drive)
    assert states(convert_some(state)) == {"helpers": "converted"} and place.is_dir()
    assert store.get_messages("helpers")


@posix
def test_while_a_folder_cannot_be_listed_nothing_counts_as_deleted(state: Path, closed: Callable[[Path], None]) -> None:
    root, chats = state / "conversations", state / "projects/default/chats"
    unpack(state / "other", "helpers")
    (state / "projects/other/chats").mkdir(parents=True)
    folder(state / "other", "helpers").rename(state / "projects/other/chats/helpers")
    shutil.rmtree(folder(state, "helpers"))
    imported(state, codex_4={"session_id": "helpers", "deleted": True}, codex_5={"session_id": "nowhere", "deleted": True})
    closed(state / "projects/other/chats")
    assert states(convert_some(state))["rewound"] == "converted" and chats.is_dir()
    assert not is_deleted(root, "helpers") and not is_deleted(root, "nowhere")
    assert old_form.out_of_sight(root) == math.inf and not old_form.any_waits(root)     # no list says what is in it
    with pytest.raises(OSError):
        old_form.bring(root, "helpers")
    (state / "projects/other/chats").chmod(0o700)
    assert states(convert_some(state)) == {"helpers": "converted"}
    assert is_deleted(root, "nowhere") and not is_deleted(root, "helpers")


def test_one_that_only_the_list_of_imports_calls_deleted_comes_back_when_it_is_found(state: Path, tmp_path: Path) -> None:
    root, away = state / "conversations", tmp_path / "away"
    imported(state, codex_4={"session_id": "helpers", "deleted": True}, codex_5={"session_id": "rewound", "deleted": True})
    for id in ("helpers", "rewound"):
        folder(state, id).rename(away.with_name(id))
    convert_some(state)
    assert is_deleted(root, "helpers") and is_deleted(root, "rewound")
    for id in ("helpers", "rewound"):
        away.with_name(id).rename(folder(state, id))
    finish_deletions(root)
    assert folder(state, "helpers").is_dir()        # nothing is removed because of such a mark
    assert convert_here(root, "rewound") and not is_deleted(root, "rewound")
    assert states(convert_some(state)) == {"helpers": "converted"} and not is_deleted(root, "helpers")


# -- lists and logs --------------------------------------------------------------


@posix
def test_a_list_of_projects_that_cannot_be_read_stays_and_no_project_is_lost(
        state: Path, store: SessionStore, closed: Callable[[Path], None]) -> None:
    listed = state / "projects/projects.json"
    listed.write_text(json.dumps({"p1": {"id": "p1", "name": "Notes", "path": "/x", "session_ids": ["helpers"], "created_at": 1}}))
    closed(listed)
    with pytest.raises(ProjectStoreError):
        project_store.list_projects()
    with pytest.raises(OSError):
        convert_some(state)
    assert listed.exists() and not (state / "conversations-before/projects.json").exists()
    listed.chmod(0o600)
    convert_some(state)
    assert "Notes" in {project.name for project in project_store.list_projects()}
    assert store.get_session("helpers")["project_id"] == "p1"


@posix
@pytest.mark.parametrize("part", ["agents", "functions", "media", "large_nodes", "tool_results", "context/commits"])
def test_a_conversation_is_not_converted_without_what_cannot_be_listed(
        state: Path, part: str, closed: Callable[[Path], None]) -> None:
    before = old_files(state, "everything")
    (folder(state, "everything") / part).mkdir(parents=True, exist_ok=True)
    closed(folder(state, "everything") / part)
    assert states(convert_some(state, first=["everything"], seconds=0)) == {"everything": "failed"}
    assert reason_of(state, "everything") == f"PermissionError: {Path(part).name}"
    assert not (state / "conversations/everything").exists()
    (folder(state, "everything") / part).chmod(0o700)
    assert old_files(state, "everything") == before
    assert states(convert_some(state, first=["everything"], seconds=0)) == {"everything": "converted"}


# -- an empty one in its place ------------------------------------------------------


@posix
@pytest.mark.parametrize("closes", ["projects", "projects/default/chats", "projects/.chats-locations.json"])
def test_none_is_made_in_the_place_of_one_that_cannot_be_looked_for(
        state: Path, tmp_path: Path, store: SessionStore, closed: Callable[[Path], None], closes: str) -> None:
    if closes.endswith(".json"):
        in_a_project(state, tmp_path / "drive", "helpers")
    closed(state / closes)
    with pytest.raises(OSError):
        store.create_session("helpers", "main")
    assert not (state / "conversations/helpers").exists()
    (state / closes).chmod(0o700)
    assert store.get_messages("helpers")


def test_an_empty_one_that_was_made_in_its_place_gives_way(state: Path) -> None:
    with Record(state / "conversations/helpers", create=True).write() as w:
        w.put("field", "title", "New")
    assert states(convert_some(state))["helpers"] == "converted"
    found = open_record("helpers", root=state / "conversations")
    assert found.item("field", "title") != "New" and found.operation("conversion") is not None
    assert (state / "conversations-before/helpers").is_dir()


# -- what stands beside the logs -------------------------------------------------------


@posix
def test_what_nobody_can_copy_is_left_out_and_named(state: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                    closed: Callable[[Path], None]) -> None:
    old = folder(state, "helpers")
    work = old / "workdir/inner"
    work.mkdir(parents=True)
    (work / "kept.txt").write_text("kept")
    (work / "secret.txt").write_text("secret")
    (work / "secrets").mkdir()
    os.mkfifo(work / "pipe")
    monkeypatch.chdir(work)
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind("server.sock")
        closed(work / "secret.txt")
        closed(work / "secrets")
        (work / "nowhere").symlink_to(tmp_path / "nothing")
        assert states(convert_some(state, first=["helpers"], seconds=0)) == {"helpers": "converted"}
    now = state / "conversations/helpers"
    assert files(now / "work") == {"inner/kept.txt": b"kept"} and (now / "work/inner/nowhere").is_symlink()
    note = open_record("helpers", root=state / "conversations").operation("conversion")
    assert note is not None and note.facts["left_out"] == [
        f"workdir/inner/{name}" for name in ("pipe", "secret.txt", "secrets", "server.sock")]
    monkeypatch.chdir(tmp_path)
    work = state / "conversations-before/helpers/workdir/inner"
    assert (work / "secrets").exists()      # the old folder keeps them
    (work / "secrets").chmod(0o700)


@posix
def test_a_working_folder_nobody_can_list_does_not_keep_its_conversation_waiting(state: Path, closed: Callable[[Path], None]) -> None:
    (folder(state, "helpers") / "workdir").mkdir(exist_ok=True)
    closed(folder(state, "helpers") / "workdir")
    assert states(convert_some(state, first=["helpers"], seconds=0)) == {"helpers": "converted"}
    (state / "conversations-before/helpers/workdir").chmod(0o700)


@pytest.mark.parametrize("number", [errno.EIO, errno.EMFILE, errno.ENOSPC])
def test_an_error_that_says_nothing_of_a_file_ends_the_copy_and_nothing_is_left_out(
        state: Path, monkeypatch: pytest.MonkeyPatch, number: int) -> None:
    (folder(state, "helpers") / "workdir").mkdir(exist_ok=True)
    (folder(state, "helpers") / "workdir/kept.txt").write_text("kept")
    copy = shutil.copy2

    def failing(source: Any, target: Any, **options: Any) -> Any:
        if str(source).endswith("kept.txt"):
            raise OSError(number, os.strerror(number), str(source))
        return copy(source, target, **options)
    monkeypatch.setattr(beside.shutil, "copy2", failing)
    if number == errno.ENOSPC:
        with pytest.raises(OSError) as raised:
            convert_some(state, first=["helpers"], seconds=0)
        assert raised.value.errno == number         # the whole step ends: the others would fail the same way
    else:
        assert states(convert_some(state, first=["helpers"], seconds=0)) == {"helpers": "failed"}
        assert reason_of(state, "helpers") == "OSError: kept.txt"
    assert not (state / "conversations/helpers").exists() and folder(state, "helpers").is_dir()


# -- what is brought in from other apps ------------------------------------------------


def test_the_source_of_one_that_stays_old_is_not_brought_in_again(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = state / "conversations"
    imported(state, codex_4={"session_id": "helpers", "path": "/p"}, codex_5={"session_id": "rewound", "path": "/q"})
    copy = beside.Beside.copy

    def failing(self: beside.Beside, *args: Any) -> list[str]:
        if self.folder.name in ("helpers", "rewound"):
            raise OSError(errno.EIO, "drive") if self.folder.name == "helpers" else ValueError("nobody foresaw it")
        return copy(self, *args)
    monkeypatch.setattr(beside.Beside, "copy", failing)
    found = states(convert_some(state))
    assert (found["helpers"], found["rewound"]) == ("failed", "refused")
    (state / "imports/external_sessions.json").unlink()     # it stands in what the conversion noted as well
    assert old_imports.follower_of(root, "codex:4") == "helpers" and old_imports.follower_of(root, "codex:5") == "rewound"
    assert old_imports.follower_of(root, "codex:6") is None and not old_form.any_waits(root)


def test_one_that_could_not_be_read_yet_holds_back_what_it_may_follow_for_a_while(state: Path) -> None:
    root, work = state / "conversations", state / "conversations/.converting"
    convert_some(state)
    unpack(state / "again", "helpers")
    folder(state, "late").parent.mkdir(parents=True, exist_ok=True)
    folder(state / "again", "helpers").rename(folder(state, "late"))
    for times, waits in ((1, True), (3, False)):
        (work / "list.json").write_text(json.dumps({"refused": {}, "failed": {"late": {"times": times, "again": time.time() + 60}}}))
        assert old_form.any_waits(root) is waits


# -- deleted ones ------------------------------------------------------------------------


@posix
def test_a_deleted_one_leaves_nothing_behind(state: Path, store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever kept its old folder from going: a killed program, a folder nobody may write to, a deletion meanwhile."""
    root = state / "conversations"
    for id in ("helpers", "rewound", "summarized"):
        locked = folder(state, id) / "workdir/modules"
        locked.mkdir(parents=True)
        (locked / "code.py").write_text("words of the owner")
        locked.chmod(0o500)
    store.delete_session("helpers")                 # before it was converted
    assert not folder(state, "helpers").exists()
    put_away = conversion._put_away

    def deleted_first(state: Path, id: str, place: Path) -> None:
        if id == "summarized":
            delete(open_record(id, root=root))
        put_away(state, id, place)
    monkeypatch.setattr(conversion, "_put_away", deleted_first)
    convert_some(state)
    assert not (state / "conversations-before/summarized").exists() and not folder(state, "summarized").exists()
    delete(open_record("rewound", root=root))
    assert not (state / "conversations-before/rewound").exists()
    # Killed after the mark was written, and before the old folder went.
    delete(open_record("everything", root=root))
    left = state / "conversations-before/everything/workdir"
    left.mkdir(parents=True)
    (left / "words.txt").write_text("words of the owner")
    unpack(state, "helpers")
    (folder(state, "helpers") / "main.jsonl").unlink(missing_ok=True)      # what a removal that was killed can leave
    shutil.rmtree(folder(state, "helpers") / "agents", ignore_errors=True)
    folder(state, "helpers").mkdir(parents=True, exist_ok=True)
    assert finish_deletions(root) == 0
    assert not (state / "conversations-before/everything").exists() and not folder(state, "helpers").exists()
    assert (state / "conversations-before/at-work").is_dir()


# -- the forks and the locks ----------------------------------------------------------------


@posix
def test_a_list_of_copies_that_cannot_be_read_does_not_count_as_empty(state: Path, closed: Callable[[Path], None]) -> None:
    root = state / "conversations"
    forks = root / ".converting/forks.json"
    forks.parent.mkdir(parents=True)
    forks.write_text(json.dumps({"rewound": {"earlier copy": None}}))
    closed(forks)
    convert_some(state, first=["copied"], seconds=0)
    assert folder(state, "copied").is_dir()         # it is not finished, so it is done again
    forks.chmod(0o600)
    assert "earlier copy" in json.loads(forks.read_text())["rewound"]
    convert_some(state)
    assert not folder(state, "copied").exists() and len(json.loads(forks.read_text())) == 2


def test_the_list_of_copies_is_on_the_disk_before_the_old_folder_of_the_copy_moves(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    write, put_away = conversion.write_json_atomic, conversion._put_away
    monkeypatch.setattr(conversion, "write_json_atomic", lambda path, value, **how: (
        order.append(f"{Path(path).name} {how.get('durable', False)}"), write(path, value, **how))[1])
    monkeypatch.setattr(conversion, "_put_away", lambda state, id, place: (order.append(id), put_away(state, id, place))[1])
    convert_some(state, first=["copied"], seconds=0)
    assert order == ["forks.json True", "copied"]


def test_nobody_waits_for_a_long_one_with_another_one_in_hand(state: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The conversation is claimed only after its turn among the long ones came: until then somebody may open it."""
    from openprogram.host._platform import locking

    write_long(state, "long", 3)
    monkeypatch.setattr(conversion, "_LARGE", 0)
    claimed: list[str] = []
    claim = conversion._claimed
    monkeypatch.setattr(conversion, "_claimed", lambda state, name, **how: (claimed.append(name), claim(state, name, **how))[1])
    work = state / "conversations/.converting"
    work.mkdir(parents=True)
    with open(work / ".large.lock", "a+b") as large:
        locking.flock(large.fileno(), locking.LOCK_EX)
        assert convert_some(state) == ([], False) and claimed == []
        assert states(convert_some(state, first=["long"], seconds=0)) == {"long": "converted"}
    assert set(states(convert_some(state)).values()) == {"converted"}


# -- rows of the list -------------------------------------------------------------------------


def test_the_row_of_one_whose_folder_went_goes_too(state: Path, store: SessionStore) -> None:
    (state / "projects/.chats-index.json").write_text(json.dumps({"helpers": {"id": "helpers", "title": "Helpers", "created_at": 1.0}}))
    catalog = open_catalog(state / "conversations")
    assert catalog.conversation("helpers") is not None
    shutil.rmtree(folder(state, "helpers"))
    assert store.get_session("helpers") is None         # whoever opens it sees at once that it is gone
    assert catalog.conversation("helpers") is None


def test_without_the_former_list_they_are_listed_by_their_id(state: Path, store: SessionStore) -> None:
    assert not (state / "projects/.chats-index.json").exists()
    rows = {row["id"]: row for row in store.list_sessions(limit=None, include_archived=True)}
    assert set(rows) == {"everything", "helpers", "copied", "rewound", "summarized", "at-work"}
    assert rows["helpers"]["title"] == "helpers" and rows["helpers"]["updated_at"] > 0


def test_one_the_former_list_did_not_have_is_listed_once_it_is_refused(
        state: Path, store: SessionStore, monkeypatch: pytest.MonkeyPatch) -> None:
    (state / "projects/.chats-index.json").write_text("{}")
    assert store.list_sessions(limit=None, include_archived=True) == []
    monkeypatch.setattr(conversion.comparison, "differences", lambda view, _record: {"head": 1} if view.session_id == "helpers" else {})
    convert_some(state)
    row, = [row for row in store.list_sessions(limit=None, include_archived=True) if row.get("old_form")]
    assert (row["id"], row["title"], row["old_form"]) == ("helpers", "helpers", "refused")
