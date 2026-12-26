"""A rewind brings back the files of a folder a command deleted or renamed, and never deletes the only copy of one."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from openprogram.host._platform.filesystem import link_directory
from openprogram.runtime.conversation.rewinds.revert import reapply_turn, revert_turn
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint import CheckpointStore, helpers
from openprogram.state.store.snapshot.checkpoint.paths import turn_manifest_path
from tests.unit.dag.test_rewind_modes import Session, store  # noqa: F401
from tests.unit.dag.test_rewind_observed import _edit, _rewind, _turn


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    return folder.resolve()


def _put(work, files):
    for name, text in files.items():
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def _command(work, change):
    before = helpers.prepare_bash_checkpoint(str(work))
    change()
    helpers.record_bash_mutations(str(work), before)


def _run(store, work, change, user="u1", reply="a1", before="ROOT"):
    with _turn(store, user, reply, before):
        _command(work, change)


def _files(work):
    return {path.relative_to(work).as_posix(): path.read_text() for path in work.rglob("*") if path.is_file()}


def _offers(plan, work):
    """What the dialog lists: each path with its action, or the reason it cannot be selected."""
    return {Path(row["path"]).relative_to(work).as_posix(): row["reason"] or row["action"] for row in plan["observed"]}


def _apply(plan, **options):
    return rewind_to("s", "u1", idempotency_key=plan["idempotency_key"], expected_plan_hash=plan["plan_hash"], **options)


# --- a deleted folder ---------------------------------------------------------

def test_the_files_of_a_deleted_folder_come_back(store, work):
    Session(store, "s")
    files = {"src/a.py": "a\n", "src/deep/er/b.py": "b\n", "keep.txt": "k\n"}
    _put(work, files)
    _run(store, work, lambda: shutil.rmtree(work / "src"))
    assert _offers(plan_rewind("s", "u1"), work) == {"src/a.py": "restore", "src/deep/er/b.py": "restore"}
    _rewind("u1", restore_observed=[str(work / "src/a.py"), str(work / "src/deep/er/b.py")])
    assert _files(work) == files


def test_undo_of_a_turn_makes_the_folder_of_a_file_its_patch_deleted(store, work, monkeypatch):
    Session(store, "s")
    _put(work, {"src/a.py": "a\n"})
    path = work / "src/a.py"
    monkeypatch.setattr(helpers, "_project_locator", _locator(work))
    with _turn(store, "u1", "a1", "ROOT"):
        helpers.checkpoint_before_edit(str(path))
        path.unlink()
        helpers.checkpoint_after_edit(str(path), "delete", after=None)
    (work / "src").rmdir()
    assert revert_turn("s", "a1")["status"] == "committed"
    assert _files(work) == {"src/a.py": "a\n"}


def _locator(root):
    return lambda _shim, path: {
        "project_id": "p", "path": Path(path).relative_to(root).as_posix(), "recorded_root": str(root),
        "directory_identity": "", "location_revision": 0,
    }


@pytest.mark.parametrize("in_a_project", [False, True])
def test_no_folder_is_made_where_the_project_was(store, work, monkeypatch, in_a_project):
    """A project that was moved or deleted is not built again at its old place."""
    Session(store, "s")
    if in_a_project:
        monkeypatch.setattr(helpers, "_project_locator", _locator(work))
    _put(work, {"src/a.py": "a\n"})
    _run(store, work, lambda: shutil.rmtree(work / "src"))
    work.rename(work.with_name("moved"))
    path = str(work / "src/a.py")
    assert [row["reason"] for row in plan_rewind("s", "u1")["observed"]] == ["parent_missing"]
    assert plan_rewind("s", "u1", restore_observed=[path])["status"] == "blocked"
    assert not work.exists()


def test_a_folder_outside_the_project_is_not_made(work):
    for path in (work / "gone" / ".." / ".." / "out" / "a.py", work.parent / "out" / "a.py"):
        with pytest.raises(OSError):
            CheckpointStore._capture_parent_chain(str(path), make_below=str(work))
    chain = CheckpointStore._capture_parent_chain(str(work / "gone/deep/a.py"), make_below=str(work))
    assert chain["missing"] == ["gone", "deep"]


@pytest.mark.parametrize("moment", ["after_the_plan", "before_the_folder", "after_the_folder"])
def test_a_link_in_place_of_the_folder_is_not_followed(store, work, tmp_path, monkeypatch, moment):
    Session(store, "s")
    outside = tmp_path / "outside"
    outside.mkdir()
    _put(work, {"src/deep/a.py": "a\n"})
    _run(store, work, lambda: shutil.rmtree(work / "src"))
    selected = {"restore_observed": [str(work / "src/deep/a.py")]}
    plan = plan_rewind("s", "u1", **selected)
    assert plan["status"] == "ready"
    make = CheckpointStore._make_folder

    def swapped(path, chain):
        first = os.path.basename(path) == "src"
        if first and moment == "before_the_folder":
            link_directory(outside, path)
        made = make(path, chain)
        if first and moment == "after_the_folder":
            os.rmdir(path)
            link_directory(outside, path)
        return made

    monkeypatch.setattr(CheckpointStore, "_make_folder", staticmethod(swapped))
    if moment == "after_the_plan":
        link_directory(outside, work / "src")
    result = _apply(plan, **selected)
    assert result["status"] in {"aborted", "rolled_back"}, result
    assert list(outside.iterdir()) == []
    assert os.path.lexists(work / "src")  # The link is not this restore's to remove.


@pytest.mark.parametrize("kept", [False, True])
def test_a_restore_that_fails_takes_its_folders_away(store, work, monkeypatch, kept):
    Session(store, "s")
    _put(work, {"src/deep/a.py": "a\n", "src/b.py": "b\n"})
    _run(store, work, lambda: shutil.rmtree(work / "src"))
    selected = {"restore_observed": [str(work / "src/deep/a.py"), str(work / "src/b.py")]}
    plan = plan_rewind("s", "u1", **selected)
    apply_state = CheckpointStore._apply_state

    def fails(self, path, state, *args, **kwargs):
        if path.endswith("a.py") and state["kind"] == "regular":
            if kept:
                (work / "src/by the user.txt").write_text("mine")
            raise OSError("injected")
        return apply_state(self, path, state, *args, **kwargs)

    monkeypatch.setattr(CheckpointStore, "_apply_state", fails)
    assert _apply(plan, **selected)["status"] == "rolled_back"
    assert [path.name for path in work.rglob("*")] == (["src", "by the user.txt"] if kept else [])


def test_the_folders_of_a_killed_restore_go_when_it_is_taken_back(store, work, monkeypatch, tmp_path):
    Session(store, "s")
    _put(work, {"src/deep/a.py": "a\n"})
    _run(store, work, lambda: shutil.rmtree(work / "src"))
    selected = {"restore_observed": [str(work / "src/deep/a.py")]}
    plan = plan_rewind("s", "u1", **selected)

    class Killed(BaseException):
        pass

    def killed(*_args, **_kwargs):
        raise Killed

    with monkeypatch.context() as patch:
        patch.setattr(CheckpointStore, "_apply_state", killed)
        with pytest.raises(Killed):
            _apply(plan, **selected)
    assert (work / "src/deep").is_dir()
    store.close()
    SessionStore(tmp_path / "sessions").get_session("s")
    assert list(work.iterdir()) == []


# --- a renamed folder or file -------------------------------------------------

def test_deleting_the_new_name_puts_the_old_one_back(store, work):
    Session(store, "s")
    _put(work, {"src/a.py": "a\n", "src/b.py": "b\n", "src/__init__.py": "", "src/sub/__init__.py": ""})
    before = _files(work)
    _run(store, work, lambda: os.rename(work / "src", work / "lib"))
    plan = plan_rewind("s", "u1")
    assert _offers(plan, work) == {
        **{name: "restore" for name in before}, **{name.replace("src", "lib"): "delete" for name in before}}
    assert {Path(row["path"]).relative_to(work).as_posix(): Path(row["restores"]).relative_to(work).as_posix()
            for row in plan["observed"] if row["action"] == "delete"} == {
        name.replace("src", "lib"): name for name in before}
    assert not any(row.get("selected") for row in plan["observed"])
    plan = _rewind("u1", restore_observed=[str(work / name.replace("src", "lib")) for name in before])
    assert all(row["selected"] for row in plan["observed"])
    assert _files(work) == before


def test_a_renamed_folder_with_more_files_than_are_recorded_loses_none(store, work):
    Session(store, "s")
    _put(work, {f"src/{number:03}.py": f"{number}\n" for number in range(100)})
    _run(store, work, lambda: os.rename(work / "src", work / "lib"))
    offers = _offers(plan_rewind("s", "u1"), work)
    assert "delete" not in offers.values()
    assert sum(offer == "restore" for offer in offers.values()) == 64


def test_a_file_edited_and_renamed_in_one_turn_is_linked_to_its_old_name(store, work):
    Session(store, "s")
    _put(work, {"a.py": "one\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / "a.py", "two\n")
        _command(work, lambda: os.rename(work / "a.py", work / "b.py"))
        _command(work, lambda: os.rename(work / "b.py", work / "c.py"))
        _edit(work / "c.py", "three\n")
    _rewind("u1", restore_observed=[str(work / "c.py")])
    assert _files(work) == {"a.py": "one\n"}


def test_a_new_name_is_not_offered_when_the_old_one_cannot_come_back(store, work):
    Session(store, "s")
    _put(work, {"src/a.py": "a\n"})
    _run(store, work, lambda: os.rename(work / "src", work / "lib"))
    (work / "src").write_text("a file of the user in the place of the folder")
    plan = plan_rewind("s", "u1")
    assert _offers(plan, work) == {"src/a.py": "in_the_way", "lib/a.py": "only_copy"}
    assert plan_rewind("s", "u1", restore_observed=[str(work / "lib/a.py")])["status"] == "blocked"


def test_a_file_the_command_really_made_is_deleted_alone(store, work):
    Session(store, "s")
    _put(work, {"old.py": "old\n"})

    def change():
        (work / "old.py").unlink()
        (work / "new.py").write_text("new\n")

    _run(store, work, change)
    _rewind("u1", restore_observed=[str(work / "new.py")])
    assert _files(work) == {}


def test_records_without_the_old_name_are_linked_by_content(store, work):
    Session(store, "s")
    _put(work, {"src/a.py": "a\n"})
    _run(store, work, lambda: os.rename(work / "src", work / "lib"))
    manifest = turn_manifest_path(store._session_dir("s"), "a1")
    value = json.loads(manifest.read_text())
    for entry in value["files"].values():
        entry.pop("moved_from", None)
    manifest.write_text(json.dumps(value))
    _rewind("u1", restore_observed=[str(work / "lib/a.py")])
    assert _files(work) == {"src/a.py": "a\n"}


def test_undo_deletes_a_copy_once_the_original_is_there_again(store, work):
    Session(store, "s")
    _put(work, {"a.py": "a\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / "b.py", "a\n")
        _command(work, (work / "a.py").unlink)
    _put(work, {"a.py": "a\n"})
    assert revert_turn("s", "a1")["status"] == "committed"
    assert _files(work) == {"a.py": "a\n"}


def test_what_an_edit_tool_copied_goes_only_with_the_original_put_back(store, work):
    """The copy goes without being asked, so the deleted original comes back without being asked."""
    Session(store, "s")
    _put(work, {"a.py": "a\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / "b.py", "a\n")
        _command(work, (work / "a.py").unlink)
    assert revert_turn("s", "a1")["status"] == "unavailable"
    assert _files(work) == {"b.py": "a\n"}
    plan = _rewind("u1")
    assert [(Path(row["path"]).name, row["selected"]) for row in plan["observed"]] == [("a.py", True)]
    assert _files(work) == {"a.py": "a\n"}


# --- one file under another spelling of its name ------------------------------

@pytest.fixture
def one_name_in_any_case(work):
    (work / "probe").write_text("")
    if not (work / "PROBE").exists():
        pytest.skip("this disk tells names apart by case")
    (work / "probe").unlink()



def test_a_file_renamed_in_case_and_saved_again_is_recorded_once(store, work, monkeypatch, one_name_in_any_case):
    """On macOS nothing joins two records of one file later, and the second would offer its deletion."""
    monkeypatch.setattr(helpers, "_paired_by_file", lambda before, _after: before)
    Session(store, "s")
    _put(work, {"todo.txt": "old\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(work))
        os.rename(work / "todo.txt", work / "Todo.txt")
        (work / "saving").write_text("new\n")
        os.replace(work / "saving", work / "Todo.txt")
        assert [Path(path).name for path in helpers.record_bash_mutations(str(work), before)] == ["Todo.txt"]
    _rewind("u1", restore_observed=[str(work / "Todo.txt")])
    assert _files(work) == {"Todo.txt": "old\n"}


@pytest.mark.parametrize("paired", [True, False], ids=["as-is", "without-the-pairing-of-paths"])
def test_a_name_changed_only_in_case_is_not_offered_for_deletion(store, work, monkeypatch, one_name_in_any_case, paired):
    """macOS, and a scan of a Windows folder that tells names apart by case, do not pair the paths beforehand."""
    if not paired:
        monkeypatch.setattr(helpers, "_paired_by_file", lambda before, _after: before)
    Session(store, "s")
    _put(work, {"readme.txt": "r\n", "Src/a.py": "a\n", "notes.txt": "one\n", "todo.txt": "old\n"})

    def change():
        os.rename(work / "readme.txt", work / "README.txt")
        os.rename(work / "Src", work / "src")
        os.rename(work / "notes.txt", work / "Notes.txt")
        (work / "Notes.txt").write_text("two\n")
        # Saved the way ``sed -i`` and most editors do: another file takes the name.
        (work / "todo.txt").rename(work / "Todo.txt")
        (work / "saving").write_text("new\n")
        os.replace(work / "saving", work / "Todo.txt")

    _run(store, work, change)
    plan = plan_rewind("s", "u1")
    assert {name.casefold(): offer for name, offer in _offers(plan, work).items()} == {
        "notes.txt": "restore", "todo.txt": "restore"}
    _rewind("u1", restore_observed=[row["path"] for row in plan["observed"]])
    assert sorted(_files(work).values()) == ["a\n", "old\n", "one\n", "r\n"]


# --- a file whose place another one took --------------------------------------

def _chain(work):
    """``lib`` makes room as ``old``, and ``src`` becomes ``lib``."""
    os.rename(work / "lib", work / "old")
    os.rename(work / "src", work / "lib")


@pytest.mark.parametrize("commands", [1, 2])
@pytest.mark.parametrize("selected", ["old/a.py", "lib/a.py"])
def test_two_folders_renamed_in_a_chain_lose_no_file(store, work, commands, selected):
    """The file in the middle is overwritten when it goes back, so the one it holds goes back too."""
    Session(store, "s")
    before = {"lib/a.py": "library\n", "src/a.py": "source\n"}
    _put(work, before)
    with _turn(store, "u1", "a1", "ROOT"):
        if commands == 1:
            _command(work, lambda: _chain(work))
        else:
            _command(work, lambda: os.rename(work / "lib", work / "old"))
            _command(work, lambda: os.rename(work / "src", work / "lib"))
    _rewind("u1", restore_observed=[str(work / selected)])
    assert set(before.values()) <= set(_files(work).values()), _files(work)
    if selected.startswith("old"):
        assert _files(work) == before


def test_two_files_that_changed_places_go_back_together(store, work):
    Session(store, "s")
    before = {"a.py": "a\n", "b.py": "b\n"}
    _put(work, before)

    def change():
        os.rename(work / "a.py", work / "tmp")
        os.rename(work / "b.py", work / "a.py")
        os.rename(work / "tmp", work / "b.py")

    _run(store, work, change)
    _rewind("u1", restore_observed=[str(work / "a.py")])
    assert _files(work) == before


def test_a_file_moved_over_another_comes_back_with_it(store, work):
    Session(store, "s")
    before = {"a.py": "a\n", "b.py": "b\n"}
    _put(work, before)
    _run(store, work, lambda: os.replace(work / "a.py", work / "b.py"))
    _rewind("u1", restore_observed=[str(work / "b.py")])
    assert _files(work) == before


def test_what_an_edit_tool_wrote_over_a_file_is_not_the_last_copy_to_go(store, work):
    Session(store, "s")
    before = {"a.py": "a\n", "b.py": "b\n"}
    _put(work, before)
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(work / "b.py", "a\n")
        _command(work, (work / "a.py").unlink)
    assert revert_turn("s", "a1")["status"] == "unavailable"
    assert _files(work) == {"b.py": "a\n"}
    _rewind("u1")
    assert _files(work) == before


def test_a_backup_a_command_made_goes_only_with_the_original_put_back(store, work):
    Session(store, "s")
    _put(work, {"a.py": "one\n"})

    def change():
        os.rename(work / "a.py", work / "a.py.bak")
        (work / "a.py").write_text("two\n")

    _run(store, work, change)
    _rewind("u1", restore_observed=[str(work / "a.py.bak")])
    assert _files(work) == {"a.py": "one\n"}


def test_a_chain_whose_end_cannot_come_back_is_not_offered(store, work):
    Session(store, "s")
    _put(work, {"lib/a.py": "library\n", "src/a.py": "source\n"})
    _run(store, work, lambda: _chain(work))
    (work / "src").write_text("a file of the user in the place of the folder")
    assert _offers(plan_rewind("s", "u1"), work) == {
        "src/a.py": "in_the_way", "lib/a.py": "only_copy", "old/a.py": "only_copy"}


def test_records_that_hold_only_new_names_offer_no_deletion(store, work):
    """An earlier version filled its limit with the new names and named the old ones as not saved."""
    Session(store, "s")
    _put(work, {"lib/a.py": "a\n"})
    with _turn(store, "u1", "a1", "ROOT") as session_dir:
        before = helpers.prepare_bash_checkpoint(str(work))
        _put(work, {"new/b.py": "b\n"})
        helpers.record_bash_mutations(str(work), before)
        helpers.PromptCheckpoints(session_dir).note_shell_gaps("a1", set(), [str(work / "old/b.py")])
    assert _offers(plan_rewind("s", "u1"), work) == {"new/b.py": "only_copy", "old/b.py": "no_backup"}


# --- other ways to lose a file ------------------------------------------------

def test_a_folder_made_again_with_other_content_keeps_what_the_user_wrote(store, work):
    Session(store, "s")
    _put(work, {"src/a.py": "a\n", "src/b.py": "b\n"})
    _run(store, work, lambda: shutil.rmtree(work / "src"))
    _put(work, {"src/a.py": "by the user\n", "src/c.py": "c\n"})
    assert _offers(plan_rewind("s", "u1"), work) == {"src/a.py": "changed_since_edit", "src/b.py": "restore"}
    _rewind("u1", restore_observed=[str(work / "src/b.py")])
    assert _files(work) == {"src/a.py": "by the user\n", "src/b.py": "b\n", "src/c.py": "c\n"}


def test_a_folder_replaced_by_a_link_to_another_is_left_alone(store, work, tmp_path):
    Session(store, "s")
    outside = tmp_path / "outside"
    _put(outside, {"a.py": "another\n"})
    _put(work, {"src/a.py": "a\n", "src/b.py": "b\n"})

    def change():
        shutil.rmtree(work / "src")
        link_directory(outside, work / "src")

    _run(store, work, change)
    assert set(_offers(plan_rewind("s", "u1"), work).values()) <= {"in_the_way"}
    assert _files(outside) == {"a.py": "another\n"}


def test_undo_redo_and_undo_again_of_a_deleted_folder(store, work, monkeypatch):
    Session(store, "s")
    _put(work, {"src/a.py": "a\n"})
    path = work / "src/a.py"
    monkeypatch.setattr(helpers, "_project_locator", _locator(work))
    with _turn(store, "u1", "a1", "ROOT"):
        helpers.checkpoint_before_edit(str(path))
        path.unlink()
        helpers.checkpoint_after_edit(str(path), "delete", after=None)
        _edit(work / "new.py", "new\n")
    (work / "src").rmdir()
    for _ in range(2):
        assert revert_turn("s", "a1", idempotency_key=f"undo{_}")["status"] == "committed"
        assert _files(work) == {"src/a.py": "a\n"}
        assert reapply_turn("s", "a1", idempotency_key=f"redo{_}")["status"] == "committed"
        assert _files(work) == {"new.py": "new\n"}
        (work / "src").rmdir()


@pytest.mark.skipif(os.name != "nt", reason="an open file can be moved on POSIX")
def test_a_file_held_open_by_another_program_leaves_every_file_as_it_was(store, work):
    Session(store, "s")
    _put(work, {"src/a.py": "a\n", "src/b.py": "b\n"})
    _run(store, work, lambda: os.rename(work / "src", work / "lib"))
    selected = {"restore_observed": [str(work / "lib/a.py"), str(work / "lib/b.py")]}
    plan = plan_rewind("s", "u1", **selected)
    with (work / "lib/b.py").open():
        assert _apply(plan, **selected)["status"] == "rolled_back"
        assert _files(work) == {"lib/a.py": "a\n", "lib/b.py": "b\n"}
        assert not (work / "src").exists()
    _rewind("u1", **selected)
    assert _files(work) == {"src/a.py": "a\n", "src/b.py": "b\n"}


def test_a_restore_killed_at_any_step_leaves_every_file_or_none(store, work, monkeypatch, tmp_path):
    """Killed before and after each change of the disk; the next start puts back what was half done."""
    import openprogram.state.store.snapshot.checkpoint.store as journal
    from openprogram.state.store.snapshot.checkpoint.operations import FileOperations

    Session(store, "s")
    before = {"lib/a.py": "library\n", "src/deep/a.py": "source\n"}
    _put(work, before)

    def change():
        os.rename(work / "lib", work / "old")
        os.rename(work / "src/deep", work / "lib")
        (work / "src").rmdir()

    _run(store, work, change)
    after = _files(work)
    selected = {"restore_observed": [row["path"] for row in plan_rewind("s", "u1")["observed"]]}

    class Killed(BaseException):
        pass

    steps = [(CheckpointStore, "_make_folder"), (CheckpointStore, "_apply_state"), (CheckpointStore, "_verify_parent_path"),
             (journal, "publish_new_file"), (journal, "remove_file"), (journal, "sync_directory"), (FileOperations, "save")]
    current, at = store, 0
    while True:
        count = 0

        def killing(real):
            def step(*args, **kwargs):
                nonlocal count
                count += 1
                if count == at:
                    raise Killed
                result = real(*args, **kwargs)
                count += 1
                if count == at:
                    raise Killed
                return result
            return step

        plan = plan_rewind("s", "u1", **selected)
        assert plan["status"] == "ready", (at, plan)
        with monkeypatch.context() as patch:
            for owner, name in steps:
                if hasattr(owner, name):
                    real = killing(getattr(owner, name))
                    static = isinstance(vars(owner).get(name), staticmethod)
                    patch.setattr(owner, name, staticmethod(real) if static else real)
            at += 1
            try:
                assert _apply(plan, **selected)["status"] == "committed"
                killed = False
            except Killed:
                killed = True
        current.close()
        current = SessionStore(tmp_path / "sessions")
        monkeypatch.setattr("openprogram.state.store.session.session_store.shared._default_store", current, raising=False)
        current.get_session("s")
        left = _files(work)
        assert left in (after, before), (at, left)
        if left == before:
            break
        assert killed
        for folder in ("src/deep", "src"):  # Made, but not noted yet when the restore was killed.
            if (work / folder).exists():
                (work / folder).rmdir()
    assert at > 20
    current.close()
