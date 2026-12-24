"""A rewind never takes the last copy of a file off the disk, whatever moved, copied or renamed it before."""
from __future__ import annotations

import os
import shutil
import stat
import sys

import pytest

from openprogram.runtime.conversation.rewinds.revert import revert_turn
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind
from openprogram.state.store.snapshot.checkpoint import helpers
from tests.unit.dag.test_rewind_deleted_folders import (  # noqa: F401
    _command, _files, _offers, _put, _run, one_name_in_any_case, store, work,
)
from tests.unit.dag.test_rewind_modes import Session
from tests.unit.dag.test_rewind_observed import _edit, _rewind, _turn

posix = pytest.mark.skipif(os.name == "nt", reason="Windows keeps its own rule for this")


def _delete(path):
    helpers.checkpoint_before_edit(str(path))
    path.unlink()
    helpers.checkpoint_after_edit(str(path), "delete")


def _move(source, target):
    """What the patch tool does for ``Move to``."""
    for path in (source, target):
        helpers.checkpoint_before_edit(str(path))
    target.write_text(source.read_text())
    helpers.checkpoint_after_edit(str(target), "edit")
    source.unlink()
    helpers.checkpoint_after_edit(str(source), "delete")


def _restores(plan, work):
    name = lambda path: os.path.relpath(path, work)
    return {name(row["path"]): name(row["restores"]) for row in plan["observed"] if row.get("restores")}


# --- a name that comes back in another case or Unicode form -------------------

NAMES = [("a.txt", "A.txt"), ("src/caf\u00e9.txt", "src/cafe\u0301.txt")]


@pytest.fixture
def one_file(work):
    """Whether two names are one file on this disk."""
    def check(first, second):
        _put(work, {first: ""})
        same = (work / second).exists()
        (work / first).unlink()
        return same
    return check


@pytest.mark.parametrize("first,second", NAMES, ids=["case", "form"])
@pytest.mark.parametrize("turns", [1, 2])
def test_a_file_an_edit_tool_renames_by_way_of_another_name_stays(store, work, one_file, first, second, turns):
    if not one_file(first, second):
        pytest.skip("this disk tells the names apart")
    Session(store, "s")
    _put(work, {first: "text\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _move(work / first, work / "t")
        if turns == 1:
            _move(work / "t", work / second)
    if turns == 2:
        with _turn(store, "u2", "a2", "a1"):
            _move(work / "t", work / second)
    _rewind("u1")
    assert list(_files(work).values()) == ["text\n"]


@pytest.mark.parametrize("first,second", [*NAMES, ("src/a", "Src/a")], ids=["case", "form", "folder"])
@pytest.mark.parametrize("turns", [1, 2])
def test_a_file_commands_rename_by_way_of_another_name_is_not_offered(store, work, one_file, first, second, turns):
    if not one_file(first, second):
        pytest.skip("this disk tells the names apart")
    _put(work, {first: "text\n"})
    top = lambda name: work / name.split("/")[0] if name.startswith(("src/a", "Src/a")) else work / name
    Session(store, "s")
    first_move, second_move = (lambda: os.rename(top(first), work / "other")), (lambda: os.rename(work / "other", top(second)))
    with _turn(store, "u1", "a1", "ROOT"):
        _command(work, first_move)
        if turns == 1:
            _command(work, second_move)
    if turns == 2:
        _run(store, work, second_move, "u2", "a2", "a1")
    assert plan_rewind("s", "u1")["observed"] == []


@pytest.mark.parametrize("first,second", NAMES, ids=["case", "form"])
def test_undo_of_one_file_written_under_two_names(store, work, one_file, first, second):
    if not one_file(first, second):
        pytest.skip("this disk tells the names apart")
    Session(store, "s")
    _put(work, {first: "before\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / first, "after\n")
        _edit(work / second, "after\n")
    assert revert_turn("s", "a1")["status"] == "committed"
    assert list(_files(work).values()) == ["before\n"]
    assert not [path for path in work.rglob(".*")]


@pytest.mark.skipif(sys.platform != "darwin", reason="Windows asks the disk for the name")
def test_a_delete_that_would_take_the_file_it_goes_back_to_is_refused(store, work, monkeypatch, one_name_in_any_case):
    """Also when nothing says that the two names are one file, as on a disk of a kind that is not known."""
    from openprogram.state.store.snapshot.checkpoint import paths

    monkeypatch.setattr(paths, "_names_matter", lambda _path: True)
    Session(store, "s")
    _put(work, {"a": "text\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(work, lambda: os.rename(work / "a", work / "c"))
        _command(work, lambda: os.rename(work / "c", work / "A"))
    assert _offers(plan_rewind("s", "u1"), work) == {"A": "only_copy"}


def test_folders_of_one_name_in_two_cases_are_made_once(store, work, one_name_in_any_case):
    Session(store, "s")
    _put(work, {"lib/a": "a\n", "lib/b": "b\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(work, (work / "lib/a").unlink)
        _command(work, lambda: os.rename(work / "lib", work / "LIB"))
        _command(work, lambda: shutil.rmtree(work / "LIB"))
    _rewind("u1", restore_observed=[row["path"] for row in plan_rewind("s", "u1")["observed"]])
    assert sorted(_files(work).values()) == ["a\n", "b\n"]
    assert len(list(work.iterdir())) == 1


# --- which original a moved file is -------------------------------------------

def test_a_swapped_file_that_moved_on_goes_back_to_where_it_was_at_the_prompt(store, work):
    Session(store, "s")
    _put(work, {"a": "A\n", "b": "B\n"})

    def swap():
        os.rename(work / "a", work / "t")
        os.rename(work / "b", work / "a")
        os.rename(work / "t", work / "b")

    _run(store, work, swap)
    _run(store, work, lambda: os.rename(work / "b", work / "c"), "u2", "a2", "a1")
    assert _restores(plan_rewind("s", "u1"), work)["c"] == "a"
    _rewind("u1", restore_observed=[str(work / "c")])
    assert _files(work) == {"a": "A\n", "b": "B\n"}


@pytest.mark.parametrize("place_taken_by", ["a large file", "a hard link"])
def test_a_file_whose_place_an_unsaved_one_took_is_not_offered(store, work, place_taken_by):
    Session(store, "s")
    _put(work, {"a": "text\n", "z": "z\n"})

    def change():
        os.rename(work / "a", work / "a.bak")
        if place_taken_by == "a hard link":
            os.link(work / "z", work / "a")
        else:
            (work / "a").write_text("x" * 700_000)

    _run(store, work, change)
    offers = _offers(plan_rewind("s", "u1"), work)
    assert (offers["a"], offers["a.bak"]) == ("no_backup", "no_backup")


def _too_much_to_keep(work):
    """``data.csv`` is the one file whose content a scan does not keep: it is the oldest."""
    _put(work, {f"other/{letter}": letter * 300_000 for letter in "abcdefghijklmnop"} | {"data.csv": "d" * 300_000})
    os.utime(work / "data.csv", (1_600_000_000, 1_600_000_000))


@pytest.mark.parametrize("how", ["copy", "touch", "touch over another"])
def test_an_unsaved_file_that_was_copied_or_touched_before_it_moved_is_not_offered(store, work, how):
    Session(store, "s")
    _too_much_to_keep(work)
    _put(work, {"raw/there": "t\n"})
    target = work / ("raw/there" if how == "touch over another" else "raw/in.csv")

    def change():
        if how == "copy":
            shutil.copyfile(work / "data.csv", target)
            (work / "data.csv").unlink()
        else:
            (work / "data.csv").touch()
            os.replace(work / "data.csv", target)

    _run(store, work, change)
    offers = _offers(plan_rewind("s", "u1"), work)
    assert offers["data.csv"] == "no_backup"
    assert offers[target.relative_to(work).as_posix()] == ("only_copy" if how == "touch over another" else "no_backup")


@pytest.mark.parametrize("turns", [1, 2])
def test_an_unsaved_move_is_remembered_by_the_next(store, work, monkeypatch, turns):
    Session(store, "s")
    _put(work, {"a": "text\n"})
    before = helpers.prepare_bash_checkpoint
    with _turn(store, "u1", "a1", "ROOT"):
        _command(work, lambda: (work / "b").write_text("made\n"))
        _command(work, (work / "b").unlink)
        with monkeypatch.context() as patch:
            patch.setattr(helpers, "prepare_bash_checkpoint", lambda folder: before(folder, max_total_bytes=0))
            _command(work, lambda: os.rename(work / "a", work / "b"))
        if turns == 1:
            _command(work, lambda: os.rename(work / "b", work / "c"))
    if turns == 2:
        _run(store, work, lambda: os.rename(work / "b", work / "c"), "u2", "a2", "a1")
    assert _offers(plan_rewind("s", "u1"), work)["c"] in {"only_copy", "changed_since_edit"}


# --- a file that was somewhere else before ------------------------------------

@pytest.fixture
def old_download(tmp_path):
    """A file outside the project that was there long before the command."""
    path = tmp_path / "outside" / "dl.csv"
    path.parent.mkdir()
    path.write_text("downloaded\n")
    os.utime(path, (1_600_000_000, 1_600_000_000))
    return path


@posix
@pytest.mark.parametrize("then_moved", [False, True])
def test_a_file_moved_in_from_outside_is_not_offered(store, work, old_download, then_moved):
    Session(store, "s")
    _put(work, {"keep": "k\n"})
    _run(store, work, lambda: shutil.move(old_download, work / "dl.csv"))
    if then_moved:
        _run(store, work, lambda: os.rename(work / "dl.csv", work / "in.csv"), "u2", "a2", "a1")
    assert _offers(plan_rewind("s", "u1"), work) == {"in.csv" if then_moved else "dl.csv": "only_copy"}


@posix
@pytest.mark.parametrize("then", ["moved by an edit tool", "copied and written to"])
def test_a_file_moved_in_is_still_known_under_its_next_name(store, work, old_download, then):
    """Also when both steps are in one turn, whose record of a file holds only its first and last state."""
    Session(store, "s")
    _put(work, {"data.csv": "data\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(work, lambda: shutil.move(old_download, work / "dl.csv"))
        if then == "moved by an edit tool":
            _move(work / "dl.csv", work / "data.csv")
        else:
            _command(work, lambda: [shutil.copyfile(work / "dl.csv", work / "in.csv"), (work / "dl.csv").write_text("new\n")])
    plan = plan_rewind("s", "u1")
    if then == "moved by an edit tool":
        assert [(row["path"], row["reason"]) for row in plan["skipped"]] == [(str(work / "data.csv"), "only_copy")]
        assert plan["status"] == "blocked"
    else:
        assert _offers(plan, work) == {"dl.csv": "only_copy", "in.csv": "only_copy"}


@posix
def test_a_file_moved_in_and_copied_over_another_in_one_command_is_not_offered(store, work, old_download):
    Session(store, "s")
    _put(work, {"there": "t\n"})
    _run(store, work, lambda: shutil.copyfile(shutil.move(old_download, work / "dl.csv"), work / "there"))
    assert _offers(plan_rewind("s", "u1"), work)["dl.csv"] == "only_copy"


@posix
def test_a_file_moved_out_of_a_folder_that_is_not_scanned_is_not_offered(store, work):
    Session(store, "s")
    _put(work, {"build/art": "art\n"})
    os.utime(work / "build/art", (1_600_000_000, 1_600_000_000))
    _run(store, work, lambda: os.rename(work / "build/art", work / "art"))
    assert _offers(plan_rewind("s", "u1"), work) == {"art": "only_copy"}


@pytest.mark.skipif(sys.platform != "darwin", reason="needs the time a file was made")
def test_a_file_moved_in_over_another_is_not_overwritten(store, work, tmp_path):
    outside = tmp_path / "dl.csv"
    outside.write_text("downloaded\n")
    os.utime(outside, (1_600_000_000, 1_600_000_000))  # An earlier time also becomes the time it was made.
    os.utime(outside, (1_600_000_005, 1_600_000_005))
    Session(store, "s")
    _put(work, {"data.csv": "data\n"})
    _run(store, work, lambda: os.replace(outside, work / "data.csv"))
    assert _offers(plan_rewind("s", "u1"), work) == {"data.csv": "only_copy"}


def test_a_file_a_command_made_or_copied_anew_is_still_offered(store, work, old_download):
    Session(store, "s")
    _put(work, {"data.csv": "data\n", "old.csv": "old\n", "log": "log\n"})
    for name in ("old.csv", "log"):
        os.utime(work / name, (1_600_000_000, 1_600_000_000))

    def change():
        shutil.copyfile(old_download, work / "copy.csv")
        shutil.copy2(work / "old.csv", work / "old.bak")  # With the times of the original.
        (work / "new").write_text("new\n")
        (work / "log").write_text("written again\n")
        os.rename(work / "log", work / "log.1")
        (work / "saving").write_text("saved\n")
        os.replace(work / "saving", work / "data.csv")

    _run(store, work, change)
    assert _offers(plan_rewind("s", "u1"), work) == {
        "copy.csv": "delete", "old.bak": "delete", "new": "delete", "data.csv": "restore",
        "log": "restore", "log.1": "delete"}


# --- a copy an edit tool made -------------------------------------------------

@pytest.mark.parametrize("how", ["written", "moved over"])
def test_an_edit_tools_copy_of_an_overwritten_file_goes_only_when_asked(store, work, how):
    Session(store, "s")
    before = {"a": "A\n", **({"c": "C\n"} if how == "moved over" else {})}
    _put(work, before)
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / "a.bak", "A\n")
        _command(work, lambda: os.replace(work / "c", work / "a") if how == "moved over" else (work / "a").write_text("new\n"))
    after = _files(work)
    assert revert_turn("s", "a1")["status"] == "unavailable"
    assert _files(work) == after
    plan = plan_rewind("s", "u1")
    assert plan["status"] == "ready" and _restores(plan, work)["a.bak"] == "a"
    for selected in ("a", "a.bak"):
        chosen = plan_rewind("s", "u1", restore_observed=[str(work / selected)])
        assert {row["path"] for row in chosen["observed"] if row.get("selected")} >= {str(work / "a"), str(work / "a.bak")}
    _rewind("u1")
    assert _files(work) == after


def test_an_edit_tools_copy_goes_with_the_original_that_is_selected(store, work):
    Session(store, "s")
    _put(work, {"a": "A\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / "a.bak", "A\n")
        _command(work, lambda: (work / "a").write_text("new\n"))
    _rewind("u1", restore_observed=[str(work / "a")])
    assert _files(work) == {"a": "A\n"}


def test_an_edit_tools_copies_in_a_row_stay_together(store, work):
    """``b`` holds what ``a`` was and ``c`` what ``b`` was: neither goes without the next."""
    Session(store, "s")
    before = {"a": "A\n", "b": "B\n"}
    _put(work, before)
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / "c", "B\n")
        _edit(work / "b", "A\n")
        _command(work, lambda: (work / "a").write_text("new\n"))
    after = _files(work)
    _rewind("u1")
    assert _files(work) == after


def test_an_edit_tools_copies_in_a_row_go_back_together(store, work):
    Session(store, "s")
    before = {"a": "A\n", "b": "B\n"}
    _put(work, before)
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / "c", "B\n")
        _edit(work / "b", "A\n")
        _command(work, lambda: (work / "a").write_text("new\n"))
    _rewind("u1", restore_observed=[str(work / "a")])
    assert _files(work) == before


# --- the user's own edit ------------------------------------------------------

@pytest.mark.parametrize("by", ["command", "edit tool"])
def test_what_the_user_wrote_stays_protected_when_the_file_moves(store, work, by):
    Session(store, "s")
    _put(work, {"keep": "k\n"})
    _run(store, work, lambda: (work / "notes").write_text("made\n"))
    (work / "notes").write_text("by the user\n")
    (work / "docs").mkdir()
    with _turn(store, "u2", "a2", "a1"):
        if by == "command":
            _command(work, lambda: os.rename(work / "notes", work / "docs/notes"))
        else:
            _move(work / "notes", work / "docs/notes")
    if by == "edit tool":  # And once more, over a file that was there.
        with _turn(store, "u3", "a3", "a2"):
            _move(work / "docs/notes", work / "keep")
    plan = plan_rewind("s", "u1")
    rows = {os.path.relpath(row["path"], work): row["reason"] for row in plan["files"] + plan["observed"]}
    assert rows == {"keep" if by == "edit tool" else os.path.join("docs", "notes"): "changed_since_edit"}


# --- files and folders with their own access rights ---------------------------

@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs POSIX permissions that hold for this user")
def test_a_file_that_cannot_be_read_does_not_stop_a_rewind(store, work):
    Session(store, "s")
    _put(work, {"q": "one\n", "r": "one\n"})

    def change():
        (work / "q").write_text("two\n")
        (work / "r").write_text("two\n")

    _run(store, work, change)
    (work / "q").chmod(0)
    try:
        assert _offers(plan_rewind("s", "u1"), work) == {"q": "unsafe_path", "r": "restore"}
        _rewind("u1", restore_observed=[str(work / "r")])
        assert (work / "r").read_text() == "one\n"
    finally:
        (work / "q").chmod(0o600)


@posix
@pytest.mark.parametrize("by", ["command", "edit tool"])
def test_a_private_folder_comes_back_private(store, work, monkeypatch, by):
    from tests.unit.dag.test_rewind_deleted_folders import _locator

    Session(store, "s")
    _put(work, {"sec/in/key": "k\n", "open/x": "x\n"})
    modes = {"sec": 0o700, "sec/in": 0o750, "open": 0o775}
    for name, mode in modes.items():
        (work / name).chmod(mode)
    monkeypatch.setattr(helpers, "_project_locator", _locator(work))
    with _turn(store, "u1", "a1", "ROOT"):
        if by == "edit tool":
            _delete(work / "sec/in/key")
            _delete(work / "open/x")
        else:
            _command(work, lambda: [shutil.rmtree(work / name) for name in ("sec", "open")])
    for name in ("sec", "open"):
        shutil.rmtree(work / name, ignore_errors=True)
    old = os.umask(0o077)
    try:
        _rewind("u1", restore_observed=[str(work / "sec/in/key"), str(work / "open/x")])
    finally:
        os.umask(old)
    assert {name: stat.S_IMODE((work / name).stat().st_mode) for name in modes} == modes


@posix
def test_a_folder_whose_access_is_not_known_is_made_for_the_user_alone(store, work, monkeypatch):
    Session(store, "s")
    _put(work, {"src/a": "a\n"})
    monkeypatch.setattr(helpers, "_folder_modes", lambda *_args: {})
    _run(store, work, lambda: shutil.rmtree(work / "src"))
    _rewind("u1", restore_observed=[str(work / "src/a")])
    assert stat.S_IMODE((work / "src").stat().st_mode) == 0o700
