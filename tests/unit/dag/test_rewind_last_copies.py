"""A rewind never takes the last copy of a file off the disk, whatever moved, copied or renamed it before."""
from __future__ import annotations

import json
import os
import shutil
import stat
import sys

import pytest

from openprogram.runtime.conversation.rewinds.revert import revert_turn
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind
from openprogram.state.store.snapshot.checkpoint import helpers, workspace_scan
from openprogram.state.store.snapshot.checkpoint.paths import turn_manifest_path
from tests.unit.dag.test_rewind_deleted_folders import (  # noqa: F401
    _command, _files, _offers, _put, _run, one_name_in_any_case, store, work,
)
from tests.unit.dag.test_rewind_modes import Session
from tests.unit.dag.test_rewind_observed import _edit, _rewind, _turn

posix = pytest.mark.skipif(os.name == "nt", reason="a folder has access bits on POSIX only")


def _delete(path):
    helpers.checkpoint_before_edit(str(path))
    path.unlink()
    helpers.checkpoint_after_edit(str(path), "delete", after=None)


def _move(source, target):
    """What the patch tool does for ``Move to``."""
    for path in (source, target):
        helpers.checkpoint_before_edit(str(path))
    target.write_text(source.read_text())
    helpers.checkpoint_after_edit(str(target), "edit", after=target.read_bytes())
    source.unlink()
    helpers.checkpoint_after_edit(str(source), "delete", after=None)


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


@pytest.mark.parametrize("then_moved", [False, True])
def test_a_file_moved_in_from_outside_is_not_offered(store, work, old_download, then_moved):
    Session(store, "s")
    _put(work, {"keep": "k\n"})
    _run(store, work, lambda: shutil.move(old_download, work / "dl.csv"))
    if then_moved:
        _run(store, work, lambda: os.rename(work / "dl.csv", work / "in.csv"), "u2", "a2", "a1")
    assert _offers(plan_rewind("s", "u1"), work) == {"in.csv" if then_moved else "dl.csv": "only_copy"}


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


def test_a_file_moved_in_and_copied_over_another_in_one_command_is_not_offered(store, work, old_download):
    Session(store, "s")
    _put(work, {"there": "t\n"})
    _run(store, work, lambda: shutil.copyfile(shutil.move(old_download, work / "dl.csv"), work / "there"))
    assert _offers(plan_rewind("s", "u1"), work)["dl.csv"] == "only_copy"


def test_a_file_moved_out_of_a_folder_that_is_not_scanned_is_not_offered(store, work):
    Session(store, "s")
    _put(work, {"build/art": "art\n"})
    os.utime(work / "build/art", (1_600_000_000, 1_600_000_000))
    _run(store, work, lambda: os.rename(work / "build/art", work / "art"))
    assert _offers(plan_rewind("s", "u1"), work) == {"art": "only_copy"}


def _command_later(work, change):
    """A command that starts a minute from now, so that every file is an old one."""
    before = helpers.prepare_bash_checkpoint(str(work))
    before["started_ns"] += 60 * 10**9
    change()
    helpers.record_bash_mutations(str(work), before)


def test_a_file_moved_in_over_another_is_not_overwritten(store, work, tmp_path):
    outside = tmp_path / "dl.csv"
    outside.write_text("downloaded\n")
    Session(store, "s")
    _put(work, {"data.csv": "data\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command_later(work, lambda: os.replace(outside, work / "data.csv"))
    assert _offers(plan_rewind("s", "u1"), work) == {"data.csv": "only_copy"}


NOW, DAY = 1_700_000_000_123_456_789, 86_400 * 10**9
OLD = NOW - DAY


@pytest.mark.parametrize("system,made,changed,took_a_place,older", [
    # Moved in, to a new name or over another file.
    ("linux", OLD, OLD, False, True), ("linux", OLD, OLD, True, True), ("windows", OLD, OLD, True, True),
    ("macos", OLD, OLD + DAY // 2, True, True),
    # And written to by the same command.
    ("linux", OLD, NOW + DAY, True, True), ("windows", OLD, NOW + DAY, False, True),
    # Made by the command.
    ("linux", NOW + 1, NOW + 1, False, False), ("windows", NOW + 1, NOW + 1, True, False),
    # A copy with the times of its original; from another disk a moved file is one too.
    ("linux", NOW + 1, OLD, False, True), ("linux", NOW + 1, OLD, True, False),
    ("windows", NOW + 1, OLD, False, True), ("macos", OLD, OLD, True, False),
    # The file system does not say when a file was made.
    ("linux", None, OLD, True, True), ("linux", None, NOW + 1, True, False),
    # Windows gives a new file the time of the one that had the name before.
    ("windows", "of the name", NOW + 1, False, False), ("windows", "of the name", NOW + 1, True, False),
    ("windows", "of the name", OLD, True, True),
])
def test_when_a_file_was_somewhere_else_before_the_command(
    tmp_path, monkeypatch, system, made, changed, took_a_place, older,
):
    path = tmp_path / "file"
    path.write_text("text\n")
    os.utime(path, ns=(changed, changed))
    of_the_name = OLD - DAY
    monkeypatch.setattr(workspace_scan, "made_ns", lambda _path, _info: of_the_name if made == "of the name" else made)
    monkeypatch.setattr(workspace_scan, "_MADE_FOLLOWS_CHANGE", system == "macos")
    assert workspace_scan.older_than(
        str(path), workspace_scan.seen_now(str(path)), NOW, took_a_place=took_a_place,
        names_made={of_the_name} if system == "windows" else ()) is older


@pytest.mark.skipif(os.name != "nt", reason="only Windows gives a new file the time of the one that had its name")
def test_a_scan_remembers_when_the_file_that_had_a_name_was_made(work):
    _put(work, {"a": "one\n"})
    path = str(work / "a")
    made = os.stat(path).st_birthtime_ns
    space = workspace_scan.workspace(work)
    assert space.scan().names_made(path) == {made}
    os.unlink(path)
    assert space.scan().names_made(path) == {made}
    assert space.scan().names_made(path) == {made}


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


@pytest.fixture(params=["data.csv", "large.bin"])
def unkept(work, request):
    """A file whose content a scan does not keep: one over the budget of all files, or one that is too large."""
    _too_much_to_keep(work)
    _put(work, {"large.bin": "L" * 700_000})
    return work / request.param


CHANGES = {
    "overwritten": lambda path: path.write_text("x\n"),
    "overwritten by a large file": lambda path: path.write_text("x" * 600_000),
    "deleted": lambda path: path.unlink(),
}


@pytest.mark.parametrize("how", CHANGES)
@pytest.mark.parametrize("turns", [1, 2])
def test_an_edit_tools_copy_of_an_unsaved_file_stays(store, work, unkept, how, turns):
    """The original cannot come back, so the copy is named and the rest of the turn goes back."""
    Session(store, "s")
    text = unkept.read_text()
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / "copy", text)
        _edit(work / "new", "new\n")
        if turns == 1:
            _command(work, lambda: CHANGES[how](unkept))
    if turns == 2:
        _run(store, work, lambda: CHANGES[how](unkept), "u2", "a2", "a1")
    plan = plan_rewind("s", "u1")
    assert _offers(plan, work) == {unkept.name: "no_backup", "copy": "only_copy"}
    assert [row["path"] for row in plan["files"]] == [str(work / "new")]
    assert revert_turn("s", "a1")["status"] == "unavailable"
    _rewind("u1")
    assert (work / "copy").read_text() == text and not (work / "new").exists()


def test_a_commands_copy_of_an_unsaved_file_is_not_offered(store, work):
    Session(store, "s")
    _too_much_to_keep(work)
    with _turn(store, "u1", "a1", "ROOT"):
        _command(work, lambda: shutil.copyfile(work / "data.csv", work / "copy"))
        _command(work, (work / "data.csv").unlink)
    assert _offers(plan_rewind("s", "u1"), work) == {"data.csv": "no_backup", "copy": "only_copy"}


def test_an_unsaved_file_an_edit_tool_wrote_again_stays(store, work):
    """The model had read the file, and puts back what its command had overwritten."""
    Session(store, "s")
    _too_much_to_keep(work)
    text = (work / "data.csv").read_text()
    with _turn(store, "u1", "a1", "ROOT"):
        _command(work, lambda: (work / "data.csv").write_text("x\n"))
        _edit(work / "data.csv", text)
    _rewind("u1")
    assert (work / "data.csv").read_text() == text


@pytest.mark.parametrize("why", ["another content of that size", "the original is there again"])
def test_an_edit_tools_file_beside_an_unsaved_one_goes_back(store, work, why):
    Session(store, "s")
    _too_much_to_keep(work)
    text = (work / "data.csv").read_text()
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / "made", text if why == "the original is there again" else "m" * len(text))
        _command(work, lambda: (work / "data.csv").write_text("x\n"))
    if why == "the original is there again":
        (work / "data.csv").write_text(text)
    _rewind("u1")
    assert not (work / "made").exists()


# --- when a loss counts, and for which file -----------------------------------

LENGTH = 300_000


@pytest.fixture(params=["in Git", "over the budget"])
def unread(work, request):
    """A file whose content nobody reads before a command: no file of its size was written."""
    if request.param == "in Git":
        from tests.component.store.file_history.test_shell_scan import _checkout

        _checkout(work, {"data.csv": "1" * 700_000})
    else:
        _too_much_to_keep(work)
        (work / "data.csv").write_text("1" * LENGTH)
        os.utime(work / "data.csv", (1_600_000_000, 1_600_000_000))
    return work / "data.csv"


@pytest.mark.parametrize("by", ["edit tool", "command"])
@pytest.mark.parametrize("before", ["kept", "rewound"])
def test_a_loss_before_a_prompt_holds_back_no_later_change(store, work, unread, by, before):
    """A command changed the file without changing its size; the next turn starts from what it left."""
    Session(store, "s")
    text = lambda digit: digit * unread.stat().st_size
    _run(store, work, lambda: unread.write_text(text("2")))
    if before == "rewound":
        _rewind("u1")
    with _turn(store, "u2", "a2", "a1" if before == "kept" else "ROOT"):
        if by == "edit tool":
            _edit(unread, text("3"))
        else:
            os.utime(unread, None)  # Now it is the last modified, and its content is kept.
            _command(work, lambda: unread.write_text(text("3")))
    if by == "edit tool":
        assert revert_turn("s", "a2")["status"] == "committed"
        assert unread.read_text() == text("2")
        unread.write_text(text("3"))
        _rewind("u2")
        assert unread.read_text() == text("2")
    else:
        reason = "no_backup" if unread.stat().st_size > workspace_scan.MAX_FILE_BYTES else "restore"
        assert _offers(plan_rewind("s", "u2"), work) == {"data.csv": reason}


@pytest.mark.parametrize("unread", ["in Git"], indirect=True)
def test_git_tells_that_another_content_of_the_same_size_was_written(store, work, unread):
    Session(store, "s")
    text = lambda digit: digit * unread.stat().st_size
    with _turn(store, "u1", "a1", "ROOT"):
        _command(work, lambda: unread.write_text(text("2")))
        _edit(unread, text("3"))
        _edit(work / "new", text("4"))
    _rewind("u1")
    assert unread.read_text() == text("2") and not (work / "new").exists()


@pytest.mark.parametrize("original", ["saved", "not saved"])
@pytest.mark.parametrize("then", ["changed", "changed twice", "changed before", "changed in the next turn", "moved and changed"])
def test_an_edit_tools_copy_stays_when_it_was_changed(store, work, original, then):
    """The copy is still all that is left of a file a command deleted."""
    Session(store, "s")
    _too_much_to_keep(work)
    source = work / "data.csv"
    if original == "saved":
        os.utime(source, None)
    text = source.read_text()
    copy = work / "copy"
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(copy, text)
        if then == "changed before":
            _edit(copy, text + "more\n")
        _command(work, source.unlink)
        if then == "moved and changed":
            _move(copy, work / "moved")
            copy = work / "moved"
        if then not in {"changed before", "changed in the next turn"}:
            _edit(copy, text + "more\n")
        if then == "changed twice":
            _edit(copy, text + "more\nand more\n")
    if then == "changed in the next turn":
        with _turn(store, "u2", "a2", "a1"):
            _edit(copy, text + "more\n")
    after = copy.read_text()
    assert revert_turn("s", "a1")["status"] == "unavailable"
    assert copy.read_text() == after
    plan = _rewind("u1")
    if original == "saved":  # The original comes back in its place.
        assert [row["restores"] for row in plan["files"] if row["path"] == str(copy)] == [str(source)]
        assert source.read_text() == text and not copy.exists()
    else:
        assert _offers(plan, work) == {"data.csv": "no_backup", copy.name: "only_copy"}
        assert copy.read_text() == after


def test_a_record_from_before_every_content_was_listed_is_read(store, work):
    Session(store, "s")
    _too_much_to_keep(work)
    copy = work / "copy"
    text = (work / "data.csv").read_text()
    with _turn(store, "u1", "a1", "ROOT") as session_dir:
        _edit(copy, text)
        _command(work, (work / "data.csv").unlink)
        _edit(copy, text + "more\n")
    path = turn_manifest_path(session_dir, "a1")
    record = json.loads(path.read_text())
    entry, = record["files"].values()
    entry["found"] = {key: value for key, value in entry.pop("between")[-1].items() if key != "sequence"}
    path.write_text(json.dumps(record))
    assert _offers(_rewind("u1"), work)["copy"] == "only_copy"


@pytest.mark.parametrize("how", ["a second name", "written meanwhile", "written after", "too much to read"])
def test_an_edit_tools_copy_of_a_file_nobody_read_stays(store, work, monkeypatch, how):
    Session(store, "s")
    _too_much_to_keep(work)
    source, copy = work / "data.csv", work / "copy"
    text = source.read_text()
    if how == "a second name":
        os.link(source, work / "other name")
    if how == "too much to read":
        monkeypatch.setattr(workspace_scan, "MAX_DIGEST_BYTES", 1000)

    def change():
        if how == "written meanwhile":
            _edit(copy, text)
        source.write_text("x\n")

    with _turn(store, "u1", "a1", "ROOT"):
        if how in {"a second name", "too much to read"}:
            _edit(copy, text)
        _command(work, change)
        if how == "written after":
            _edit(copy, text)
        _edit(work / "new", "new\n")
    assert revert_turn("s", "a1")["status"] == "unavailable"
    assert _offers(_rewind("u1"), work)["copy"] == "only_copy"
    assert copy.read_text() == text and not (work / "new").exists()


def test_the_size_alone_tells_nothing_of_a_file_that_was_there(store, work):
    """An edit that happens to leave a file with the size of one a command changed goes back."""
    Session(store, "s")
    _too_much_to_keep(work)
    _put(work, {"notes": "n\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(work, lambda: (work / "data.csv").write_text("x\n"))
        _edit(work / "notes", "m" * LENGTH)
        _edit(work / "new", "n")
        _edit(work / "new", "m" * LENGTH)
    _rewind("u1")
    assert (work / "notes").read_text() == "n\n" and not (work / "new").exists()


def test_an_edit_beside_a_command_goes_back(store, work):
    """What the file held is in the record of the edit, so nothing was lost although the scan did not keep it."""
    Session(store, "s")
    _too_much_to_keep(work)
    path = work / "data.csv"
    text = path.read_text()
    with _turn(store, "u1", "a1", "ROOT"):
        _command(work, lambda: _edit(path, "x" * LENGTH * 2))
        _edit(path, "y" * LENGTH)
    _rewind("u1")
    assert path.read_text() == text


def test_losses_that_the_conversation_may_have_copied_are_kept_first(store, work):
    Session(store, "s")
    row = lambda name, **known: {"path": str(work / name), "size": 5, "sequence": 1, **known}
    with _turn(store, "u1", "a1", "ROOT") as session_dir:
        checkpoints = helpers.PromptCheckpoints(session_dir)
        checkpoints.note_shell_gaps("a1", set(), [], [row("copied", digest="sha256:c"), row("same size")], {"sha256:c": 5})
        checkpoints.note_shell_gaps("a1", set(), [], [
            {**row(str(number)), "size": 7, "digest": f"sha256:{number}"} for number in range(500)], {"sha256:c": 5})
        lost = checkpoints.lost_contents(0)
    assert [os.path.basename(each["path"]) for each in lost[:2]] == ["copied", "same size"]
    assert len(lost) == 200 and checkpoints.lost_contents(1) == []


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
