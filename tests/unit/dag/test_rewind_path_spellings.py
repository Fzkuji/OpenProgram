"""A file named by several Windows paths in one turn is one file to a rewind.

Windows opens a file by either separator, any case and its 8.3 name. The
model writes paths its own way and a shell scan reports the disk's names, so
one turn records both.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import openprogram.state.store as state_store
from openprogram.programs.tools.files.apply_patch import execute as apply_patch
from openprogram.programs.tools.files.write import execute as write_file
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot import read_tracking
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from openprogram.state.store.snapshot.checkpoint.helpers import (
    capture_prompt_checkpoint,
    prepare_bash_checkpoint,
    record_bash_mutations,
)
from openprogram.state.store.snapshot.checkpoint.paths import path_basename, session_backup_root

windows = pytest.mark.skipif(os.name != "nt", reason="one file has several paths on Windows only")


@pytest.fixture
def store(tmp_path: Path, monkeypatch):
    value = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr(
        "openprogram.state.store.session.session_store.shared._default_store", value, raising=False,
    )
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(read_tracking, "check_fresh", lambda *_args, **_kwargs: read_tracking.FRESH)
    yield value
    value.close()


@pytest.fixture
def work(tmp_path: Path) -> Path:
    folder = tmp_path / "Work Folder"
    folder.mkdir()
    (folder / "a.py").write_bytes(b"original\n")
    return folder


def _message(store, sid, msg_id, role, pred, display=None):
    store.append_message(sid, {
        "id": msg_id, "role": role, "content": msg_id, "predecessor": pred,
        **({"caller": "ROOT"} if role == "user" and display != "root" else {}),
        **({"display": display} if display else {}),
    }, advance_head=False)


def _turn(store, act, sid="s", number=1):
    """One prompt whose reply ``r<number>`` runs ``act`` through the real tools."""
    previous = "ROOT" if number == 1 else f"r{number - 1}"
    if number == 1:
        store.create_session(sid, "main", title="t")
        _message(store, sid, "ROOT", "user", None, "root")
    _message(store, sid, f"u{number}", "user", previous)
    capture_prompt_checkpoint(store, sid, f"u{number}", f"r{number}")
    shim = state_store._store.set(SimpleNamespace(session_id=sid, store=store))
    turn = state_store._current_turn_id.set(f"r{number}")
    try:
        act()
    finally:
        state_store._current_turn_id.reset(turn)
        state_store._store.reset(shim)
    _message(store, sid, f"r{number}", "assistant", f"u{number}")
    store.set_head(sid, f"r{number}")


def _write(path, text):
    answer = write_file(str(path), text)
    assert "Wrote" in answer, answer


def _rewind(sid="s", target="u1", **options):
    plan = plan_rewind(sid, target, **options)
    assert plan["status"] == "ready", plan
    result = rewind_to(sid, target, idempotency_key=plan["idempotency_key"],
                       expected_plan_hash=plan["plan_hash"], **options)
    assert result["status"] == "committed", result
    return plan


def _shell(folder, command):
    before = prepare_bash_checkpoint(str(folder))
    command()
    return record_bash_mutations(str(folder), before)


def _short_name(path: Path) -> str:
    import ctypes

    buffer = ctypes.create_unicode_buffer(1024)
    ctypes.windll.kernel32.GetShortPathNameW(str(path), buffer, 1024)
    if buffer.value.casefold() == str(path).casefold():
        pytest.skip("this volume has no 8.3 names")
    return buffer.value


@windows
def test_one_reading_of_the_checkpoints_asks_for_each_file_once(work, tmp_path, monkeypatch):
    from openprogram.state.store.snapshot.checkpoint import manifest, paths
    from openprogram.state.store.snapshot.checkpoint.prompt_checkpoints import PromptCheckpoints

    names = [str(work / f"f{number}.txt") for number in range(4)]
    for name in names[:3]:
        Path(name).write_text("x", encoding="utf-8")
    checkpoints = PromptCheckpoints(tmp_path / "conversation")
    checkpoints.directory.mkdir(parents=True)
    for prompt in range(5):
        manifest.save(checkpoints._path(f"u{prompt}"), {
            "version": 1, "user_msg_id": f"u{prompt}", "sequence": prompt + 1, "created_at": 0, "turn_ids": [f"t{prompt}"],
            "files": {name: {"kind": "absent", "captured_sequence": prompt} for name in names}})
    asked, lexists = [], os.path.lexists
    monkeypatch.setattr(paths.os.path, "lexists", lambda path: asked.append(path) or lexists(path))
    rows = checkpoints.all()
    assert len(rows) == 5 and all(set(row["files"]) == set(names) for row in rows)
    assert sorted(path for path in asked if path in names) == names


@windows
@pytest.mark.parametrize("second", [
    lambda path: str(path),
    lambda path: str(path).upper(),
    lambda path: str(path).lower().replace("\\", "/"),
    lambda path: "\\\\?\\" + str(path),
    _short_name,
], ids=["separator", "upper-case", "lower-case", "extended-prefix", "8.3-name"])
def test_a_file_written_under_two_spellings_is_restored(store, work, second):
    target = work / "a.py"

    def act():
        _write(str(target).replace("\\", "/"), "v1\n")
        _write(second(target), "v2\n")

    _turn(store, act)
    plan = _rewind()
    assert [row["path"] for row in plan["files"]] == [str(target)]
    assert target.read_bytes() == b"original\n"


@windows
def test_a_shell_change_after_a_tool_write_is_one_file_that_is_restored_when_asked(store, work):
    target = work / "a.py"

    def act():
        _write(str(target).replace("\\", "/"), "v1\n")
        assert _shell(work, lambda: target.write_bytes(b"formatted by a command\n")) == [str(target)]

    _turn(store, act)
    plan = plan_rewind("s", "u1")
    assert plan["files"] == [] and [row["path"] for row in plan["observed"]] == [str(target)]
    _rewind(restore_observed=[str(target)])
    assert target.read_bytes() == b"original\n"


@windows
def test_spellings_that_differ_between_turns_are_one_file(store, work):
    target, created = work / "a.py", work / "New File.py"

    def first():
        _write(str(target).replace("\\", "/"), "v1\n")
        _write(str(created).upper(), "new\n")

    def second():
        _write(str(target).upper(), "v2\n")
        _write(str(created), "newer\n")

    _turn(store, first)
    _turn(store, second, number=2)
    assert plan_rewind("s", "u2")["status"] == "ready"
    _rewind()
    assert target.read_bytes() == b"original\n"
    assert sorted(os.listdir(work)) == ["a.py"]


@windows
def test_a_command_that_changes_only_the_case_of_a_name_leaves_the_turn_restorable(store, work):
    target = work / "a.py"

    def act():
        _write(target, "v1\n")
        assert _shell(work, lambda: os.rename(target, work / "A.py")) == []

    _turn(store, act)
    _rewind()
    assert target.read_bytes() == b"original\n"


def _patch(*lines):
    answer = apply_patch(patch="\n".join(["*** Begin Patch", *lines, "*** End Patch"]))
    assert "Error" not in answer, answer


def _rename_by_shell(source, target):
    _shell(source.parent, lambda: os.rename(source, target))


def _rename_by_patch(source, target):
    _patch(f"*** Update File: {source}", f"*** Move to: {target}")


def _delete_by_shell(path):
    assert _shell(path.parent, lambda: os.remove(path)) == [str(path)]


def _delete_by_patch(path):
    _patch(f"*** Delete File: {path}")


@windows
@pytest.mark.parametrize("delete", [_delete_by_shell, _delete_by_patch])
@pytest.mark.parametrize("rename", [_rename_by_shell, _rename_by_patch])
def test_a_file_renamed_by_case_and_deleted_in_later_turns_is_restored(store, work, rename, delete):
    """The folder lists neither name any more, so the records alone say that they are one file."""
    target, renamed = work / "a.py", work / "A.py"
    _turn(store, lambda: _write(target, "v1\n"))
    _turn(store, lambda: rename(target, renamed), number=2)
    assert os.listdir(work) == ["A.py"]
    _turn(store, lambda: delete(renamed), number=3)
    journal = CheckpointStore(store._session_dir("s"))
    folded = journal.plan_rewind_operation(["r3", "r2", "r1"])
    if delete is _delete_by_shell:  # Seen around a command, so the whole file is left until it is asked for.
        assert (folded["status"], folded["observed"], folded["actions"]) == ("unavailable", [str(target)], [])
        assert plan_rewind("s", "u1")["files"] == []
    else:
        assert (folded["status"], [action["path"] for action in folded["actions"]]) == ("ready", [str(target)])
    plan = _rewind(restore_observed=[str(target)])
    assert [(row["path"], row["action"]) for row in plan["files"]] == [(str(target), "restore")]
    assert os.listdir(work) == ["a.py"] and target.read_bytes() == b"original\n"


@windows
@pytest.mark.parametrize("delete", [_delete_by_shell, _delete_by_patch])
@pytest.mark.parametrize("rename", [_rename_by_shell, _rename_by_patch])
def test_a_file_created_renamed_by_case_and_deleted_stays_absent(store, work, rename, delete):
    created, renamed = work / "readme.md", work / "README.md"
    _turn(store, lambda: _write(created, "new\n"))
    _turn(store, lambda: rename(created, renamed), number=2)
    _turn(store, lambda: delete(renamed), number=3)
    asked = {"restore_observed": [str(created), str(renamed)]}
    assert [row["action"] for row in plan_rewind("s", "u3", **asked)["files"]] == ["restore"]
    assert _rewind(**asked)["files"] == []
    assert os.listdir(work) == ["a.py"]


@windows
def test_a_folder_renamed_by_case_and_deleted_holds_the_same_files(store, work):
    target = work / "src" / "x.py"
    target.parent.mkdir()
    target.write_bytes(b"original\n")
    _turn(store, lambda: _write(target, "v1\n"))
    _turn(store, lambda: _shell(work, lambda: os.rename(target.parent, work / "Src")), number=2)
    _turn(store, lambda: _delete_by_shell(work / "Src" / "x.py"), number=3)
    _rewind(restore_observed=[str(work / "Src" / "x.py")])
    assert target.read_bytes() == b"original\n"


@windows
def test_a_deleted_file_changed_by_another_branch_is_recognized_under_another_case(store, work):
    """The listing read between the other branch's write and this one's is the state to go back to."""
    from openprogram.state.store.snapshot.checkpoint import PromptCheckpoints

    target, renamed = work / "a.py", work / "A.py"
    _turn(store, lambda: _write(target, "v1\n"))
    checkpoints = PromptCheckpoints(store._session_dir("s"))
    [read] = [entry["captured_sequence"] for entry in checkpoints.get("u1")["files"].values()]
    target.unlink()
    beside, overwritten = checkpoints.beside_other_prompts(["u1"], {str(renamed): read + 1}, {str(renamed): read})
    assert list(beside) == [str(renamed)] and not overwritten
    # A write recorded under the other case finds the listing that is there.
    checkpoints.track(str(renamed), turn_id="r1")
    assert list(checkpoints._read_raw("u1")["files"]) == [str(target)]


@windows
def test_files_a_folder_tells_apart_by_case_stay_two_files(work, monkeypatch):
    """Such a folder lists both names; a deleted file is not taken for the one that is left."""
    from openprogram.state.store.snapshot.checkpoint import paths

    listed = {str(work / "a.py")}
    monkeypatch.setattr(paths, "on_disk_path", lambda path, seen=None: path)
    monkeypatch.setattr(paths.os.path, "lexists", lambda path: path in listed)
    lower, upper = str(work / "a.py"), str(work / "A.py")
    assert not paths.names_one_file(lower, upper)
    listed.add(upper)
    assert not paths.names_one_file(lower, upper)
    rows = [{"path": lower, "recoverability": "exact"}, {"path": upper, "recoverability": "exact"}]
    assert [row["path"] for row in paths.one_row_per_file(rows)] == [lower, upper]
    listed.clear()
    assert paths.names_one_file(lower, upper)


@windows
def test_a_change_made_afterwards_still_blocks_the_rewind(store, work):
    target = work / "a.py"

    def act():
        _write(str(target).replace("\\", "/"), "v1\n")
        _write(str(target).upper(), "v2\n")

    _turn(store, act)
    target.write_bytes(b"by hand\n")
    plan = plan_rewind("s", "u1")
    assert (plan["status"], [row["reason"] for row in plan["skipped"]]) == ("blocked", ["changed_since_edit"])
    assert target.read_bytes() == b"by hand\n"


@windows
def test_another_conversation_is_recognized_under_another_spelling(store, work):
    target = work / "a.py"
    _turn(store, lambda: _write(target, "same\n"))
    _turn(store, lambda: _write(str(target).upper().replace("\\", "/"), "same\n"), sid="other")
    plan = plan_rewind("s", "u1")
    assert [row["reason"] for row in plan["skipped"]] == ["other_session"]


@windows
def test_records_that_hold_one_file_under_two_paths_are_joined(store, work, monkeypatch):
    """Manifests and checkpoints recorded before one spelling was used."""
    target = work / "a.py"
    forward = str(target).replace("\\", "/")
    monkeypatch.setattr(CheckpointStore, "_backup_name",
                        staticmethod(lambda _manifest, path: path_basename(path)), raising=False)
    # Such records say of no write that something else came between.
    monkeypatch.setattr("openprogram.state.store.snapshot.checkpoint.manifest.mark_observed", lambda *_entry: None)

    def act():
        journal = CheckpointStore(store._session_dir("s"))
        checkpoint = session_backup_root(store._session_dir("s")) / "checkpoints" / "u1.json"
        from openprogram.state.store.snapshot.checkpoint import PromptCheckpoints
        PromptCheckpoints(store._session_dir("s")).track(str(target), turn_id="r1")
        for path, text in ((forward, b"v1\n"), (str(target), b"v2\n"), (forward, b"v3\n")):
            journal.backup_before_edit("r1", path)
            target.write_bytes(text)
            journal.commit_after_edit("r1", path, operation="edit", after=text)
        value = json.loads(checkpoint.read_text(encoding="utf-8"))
        [entry] = value["files"].values()
        later = {**entry, "captured_sequence": entry["captured_sequence"] + 2, "kind": "absent"}
        value["files"] = {str(target): later, forward: entry}
        checkpoint.write_text(json.dumps(value), encoding="utf-8")
        assert len(journal.list_file_history("r1")) == 2
        assert len(journal.list_mutations("r1")) == 1

    _turn(store, act)
    _rewind()
    assert target.read_bytes() == b"original\n"


@pytest.mark.skipif(os.name == "nt", reason="Windows records the disk's own name")
@pytest.mark.parametrize("names_matter", [True, False])
def test_a_posix_path_is_recorded_as_given(monkeypatch, names_matter):
    """macOS compares names the way the volume does; elsewhere another spelling is another file."""
    from openprogram.state.store.snapshot.checkpoint import paths
    from openprogram.state.store.snapshot.checkpoint.paths import names_one_file, path_key, recorded_path

    if sys.platform == "darwin":
        monkeypatch.setattr(paths, "_names_matter", lambda _path: names_matter)
        assert names_one_file("/work/caf\u00e9.py", "/work/cafe\u0301.py")
    if sys.platform == "darwin" and not names_matter:
        assert names_one_file("/work/a.py", "/work/A.py")
        assert recorded_path("/work/A.py") == "/work/A.py"
        assert path_key("machine://host/A.py") == "machine://host/A.py"
        return
    for path in ("/work/a.py", "/work/A.py", "/work/back\\slash", "machine://host/a.py"):
        assert recorded_path(path) == path_key(path) == path
    assert not names_one_file("/work/a.py", "/work/A.py")


@windows
def test_a_shell_scan_names_files_by_the_drive_letter_the_tools_use(work, monkeypatch):
    """Resolving links turns a mapped or substituted drive into what it stands for."""
    from openprogram.state.store.snapshot.checkpoint import helpers, workspace_scan

    monkeypatch.setattr(workspace_scan, "resolved_path", lambda _path: r"\\server.invalid\share")
    files, truncated = helpers._scan_bash_workdir(str(work).lower())
    assert list(files) == [str(work / "a.py")] and not truncated


@windows
def test_the_home_folder_on_a_substituted_drive_keeps_program_folders_closed(work, monkeypatch):
    from openprogram.state.store.snapshot.checkpoint import helpers, workspace_scan

    stands_for = r"\\server.invalid\users"
    (work / "me" / ".codex").mkdir(parents=True)
    (work / "me" / ".codex" / "auth.json").write_text("{}")
    (work / "me" / "note.md").write_text("n")
    monkeypatch.setattr(workspace_scan, "resolved_path", lambda _path: stands_for)
    monkeypatch.setattr(helpers.os.path, "realpath", lambda path, **_: (
        stands_for + r"\me" if path == os.path.expanduser("~") else path))
    files, _truncated = helpers._scan_bash_workdir(str(work))
    assert sorted(files) == [str(work / "a.py"), str(work / "me" / "note.md")]


@windows
def test_a_shell_change_past_260_characters_is_seen_and_restored(store, work):
    from openprogram.host._platform.filesystem import deep_directory

    folder = work.joinpath(*["nested-folder"] * 18)
    target = folder / "deep.py"
    native = deep_directory(folder) / "deep.py"
    assert len(str(target)) > 260
    native.parent.mkdir(parents=True)
    native.write_bytes(b"original\n")
    _turn(store, lambda: _shell(work, lambda: native.write_bytes(b"changed\n")))
    assert [row["path"] for row in plan_rewind("s", "u1")["observed"]] == [str(target)]
    _rewind(restore_observed=[str(target)])
    assert native.read_bytes() == b"original\n"


@windows
def test_an_edit_beside_a_command_is_the_turns_own_under_any_spelling(store, work):
    target = work / "a.py"

    def act():
        assert _shell(work, lambda: _write(str(target).upper().replace("\\", "/"), "v1\n")) == []

    _turn(store, act)
    assert plan_rewind("s", "u1")["observed"] == []
    _rewind()
    assert target.read_bytes() == b"original\n"


@windows
def test_an_older_record_of_a_command_is_recognized_under_another_spelling(store, work):
    target = work / "a.py"
    _turn(store, lambda: _write(target, "v1\n"))
    journal = CheckpointStore(store._session_dir("s"))
    journal.unattributed = {("r1", str(target).upper())}
    assert [row["recoverability"] for row in journal.list_mutations("r1")] == ["observed"]


@windows
@pytest.mark.parametrize("change", ["deleted", "changed"])
def test_a_rewind_restores_a_read_only_file(store, work, change):
    """Before the turn, or after it, the file has the read-only attribute."""
    target = work / "a.py"

    def delete():
        target.chmod(0o600)
        target.unlink()

    def protect():
        target.write_bytes(b"changed\n")
        target.chmod(0o444)

    try:
        if change == "deleted":
            target.chmod(0o444)
        _turn(store, lambda: _shell(work, delete if change == "deleted" else protect))
        _rewind(restore_observed=[str(target)])
        assert target.read_bytes() == b"original\n" and os.listdir(work) == ["a.py"]
        assert bool(target.stat().st_mode & 0o200) == (change == "changed")
    finally:
        for left in work.iterdir():
            left.chmod(0o600)


@windows
def test_a_rewind_restores_files_on_a_drive_without_hard_links(store, work, monkeypatch):
    """exFAT and FAT32 answer a hard link with "Incorrect function"."""
    def refuse(*_args, **_kwargs):
        raise OSError(22, "Incorrect function", None, 1)

    monkeypatch.setattr(os, "link", refuse)
    target = work / "a.py"
    _turn(store, lambda: _write(target, "changed\n"))
    _rewind()
    assert target.read_bytes() == b"original\n" and os.listdir(work) == ["a.py"]
