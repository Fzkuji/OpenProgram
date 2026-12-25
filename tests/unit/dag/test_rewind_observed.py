"""A file that changed around a shell command is listed by a rewind, not put back unasked."""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation.rewinds.revert import revert_turn
from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to
from openprogram.state.store.snapshot.checkpoint import helpers, workspace_scan
from openprogram.state.store.snapshot.checkpoint.paths import turn_manifest_path
from tests.unit.dag.test_rewind_modes import Session, _append, store  # noqa: F401


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "work"
    folder.mkdir()
    return folder


@contextmanager
def _turn(store, user, reply, before):
    """One prompt and its reply, with the tools' checkpoint calls recording for it."""
    session_dir = store._session_dir("s")
    _append(store, "s", user, "user", before)
    helpers.capture_prompt_checkpoint(store, "s", user, reply)
    token = helpers._checkpoint_owner.set((SimpleNamespace(store=store, session_id="s"), reply))
    try:
        yield session_dir
    finally:
        helpers._checkpoint_owner.reset(token)
    _append(store, "s", reply, "assistant", user)
    store.set_head("s", reply)


def _edit(path, text):
    helpers.checkpoint_before_edit(str(path))
    path.write_text(text)
    helpers.checkpoint_after_edit(str(path), "edit", after=path.read_bytes())


def _rewind(user, **options):
    plan = plan_rewind("s", user, **options)
    assert plan["status"] == "ready", plan
    result = rewind_to(
        "s", user, idempotency_key=plan["idempotency_key"],
        expected_plan_hash=plan["plan_hash"], **options,
    )
    assert result["status"] == "committed", result
    return plan


def _observed(plan):
    return {os.path.basename(row["path"]): row["action"] for row in plan["observed"]}


def test_what_the_user_saves_while_a_command_runs_survives_a_rewind(store, work):
    Session(store, "s")
    edited, script, notes = work / "edited.py", work / "script.py", work / "notes.md"
    edited.write_text("one\n")
    script.write_text("orig\n")
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(edited, "two\n")
        before = helpers.prepare_bash_checkpoint(str(work))
        script.write_text("orig\nsaved by the user\n")
        notes.write_text("written by the user\n")
        helpers.record_bash_mutations(str(work), before)
    plan = _rewind("u1")
    assert _observed(plan) == {"script.py": "restore", "notes.md": "delete"}
    assert [os.path.basename(row["path"]) for row in plan["files"]] == ["edited.py"]
    assert edited.read_text() == "one\n"
    assert script.read_text() == "orig\nsaved by the user\n"
    assert notes.read_text() == "written by the user\n"


def test_a_selected_file_goes_back_and_the_others_stay(store, work):
    Session(store, "s")
    first, second = work / "first.py", work / "second.py"
    first.write_text("v0\n")
    second.write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(work))
        first.write_text("v1\n")
        second.write_text("v1\n")
        helpers.record_bash_mutations(str(work), before)
    path = str(first.resolve())
    unselected = plan_rewind("s", "u1")
    plan = _rewind("u1", restore_observed=[path])
    assert plan["plan_hash"] != unselected["plan_hash"]
    assert (first.read_text(), second.read_text()) == ("v0\n", "v1\n")


def test_a_command_that_outlives_its_turn_charges_nothing_to_later_turns(store, work):
    Session(store, "s")
    path = work / "a.py"
    path.write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(work))
        helpers.record_bash_mutations(str(work), before, still_running=True)
    path.write_text("v1, by the user between prompts\n")
    with _turn(store, "u2", "a2", "a1"):
        pass  # The command ends here; its scan was closed in the first turn.
    assert plan_rewind("s", "u1")["shell_gaps"] == ["background"]
    _rewind("u2")
    assert path.read_text() == "v1, by the user between prompts\n"


def test_changes_the_scan_could_not_keep_are_named(store, work):
    Session(store, "s")
    big, small, deep = work / "big.txt", work / "small.py", work / "a/b/c/d/e/f.py"
    deep.parent.mkdir(parents=True)
    big.write_text("x" * 600_000)
    small.write_text("v0\n")
    deep.write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(work))
        for path in (big, small, deep):
            path.write_text("CHANGED\n")
        helpers.record_bash_mutations(str(work), before)
    plan = plan_rewind("s", "u1")
    assert _observed(plan) == {"big.txt": "skip", "small.py": "restore", "f.py": "restore"}
    assert plan["shell_gaps"] == []


def test_a_cut_scan_says_the_list_may_be_incomplete(store, work):
    Session(store, "s")
    for number in range(8):
        (work / f"{number}.py").write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(work), max_files=4)
        (work / "7.py").write_text("v1\n")
        helpers.record_bash_mutations(str(work), before)
    assert plan_rewind("s", "u1")["shell_gaps"] == ["scan_limit"]


def test_an_edit_does_not_take_over_a_change_made_since_the_last_one(store, work):
    Session(store, "s")
    path = work / "a.py"
    path.write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(path, "v1\n")
        path.write_text("v1\nby the user\n")
        _edit(path, "v2\nby the user\n")
    plan = _rewind("u1")
    assert _observed(plan) == {"a.py": "restore"}
    assert path.read_text() == "v2\nby the user\n"


def test_a_change_between_the_prompt_and_the_first_edit_is_kept(store, work):
    Session(store, "s")
    path = work / "a.py"
    path.write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(path, "v1\n")
    with _turn(store, "u2", "a2", "a1"):
        path.write_text("v1\nby the user\n")
        _edit(path, "v2\nby the user\n")
    _rewind("u2")
    assert path.read_text() == "v1\nby the user\n"


def test_an_edit_tool_running_beside_a_command_stays_exact(store, work):
    Session(store, "s")
    path = work / "a.py"
    path.write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(work.resolve()))
        _edit(path.resolve(), "v1\n")
        helpers.record_bash_mutations(str(work), before)
    plan = _rewind("u1")
    assert plan["observed"] == [] and path.read_text() == "v0\n"


def test_another_branchs_edit_during_a_command_stays_its_own(store, work):
    Session(store, "s")
    path = work.resolve() / "a.py"
    path.write_text("v0\n")
    with _turn(store, "b1", "b1_reply", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(work))
        with _turn(store, "a1", "a1_reply", "ROOT"):
            _edit(path, "v1\n")
        helpers.record_bash_mutations(str(work), before)
    assert plan_rewind("s", "b1")["observed"] == []
    store.set_head("s", "a1_reply")
    _rewind("a1")
    assert path.read_text() == "v0\n"


def test_undoing_a_turn_leaves_observed_files(store, work):
    Session(store, "s")
    edited, other = work / "edited.py", work / "other.py"
    edited.write_text("v0\n")
    other.write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(edited, "v1\n")
        before = helpers.prepare_bash_checkpoint(str(work))
        other.write_text("v1\n")
        helpers.record_bash_mutations(str(work), before)
    result = revert_turn("s", "a1")
    assert result["status"] == "committed"
    assert result["observed"] == [str(other.resolve())]
    assert (edited.read_text(), other.read_text()) == ("v0\n", "v1\n")


@pytest.mark.parametrize("named_by_an_edit", [False, True])
def test_records_from_before_provenance_was_kept(store, work, named_by_an_edit):
    """Old manifests call every change around a command exact."""
    Session(store, "s")
    changed, created = work / "changed.py", work / "created.py"
    changed.write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT") as session_dir:
        before = helpers.prepare_bash_checkpoint(str(work))
        changed.write_text("v1\n")
        created.write_text("v1\n")
        helpers.record_bash_mutations(str(work), before)
    manifest_path = turn_manifest_path(session_dir, "a1")
    value = json.loads(manifest_path.read_text())
    for entry in value["files"].values():
        entry["recoverability"] = "exact"
    manifest_path.write_text(json.dumps(value))
    calls = [("bash", {"command": "make"})]
    if named_by_an_edit:
        calls.append(("write", {"file_path": str(created), "content": "v1\n"}))
    for number, (name, arguments) in enumerate(calls):
        store.append_message("s", {
            "id": f"call{number}", "role": "tool", "content": "ok",
            "extra": {"tool_use": {"name": name, "arguments": arguments, "caller": "a1"}},
        })
    _rewind("u1")
    assert changed.read_text() == "v1\n"
    assert created.exists() is not named_by_an_edit


def test_an_older_created_file_that_an_edit_only_mentions_is_kept(store, work):
    Session(store, "s")
    notes, edited = work / "notes.md", work / "edited.py"
    edited.write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT") as session_dir:
        before = helpers.prepare_bash_checkpoint(str(work))
        notes.write_text("written by the user\n")
        helpers.record_bash_mutations(str(work), before)
    manifest_path = turn_manifest_path(session_dir, "a1")
    value = json.loads(manifest_path.read_text())
    for entry in value["files"].values():
        entry["recoverability"] = "exact"
    manifest_path.write_text(json.dumps(value))
    calls = [
        ("bash", {"command": "make"}),
        ("edit", {"file_path": str(edited), "old_string": "v0", "new_string": "see notes.md"}),
        ("apply_patch", {"patch": f"*** Begin Patch\n*** Add File: {work}/x.md\n+notes.md\n*** End Patch"}),
    ]
    for number, (name, arguments) in enumerate(calls):
        store.append_message("s", {
            "id": f"call{number}", "role": "tool", "content": "ok",
            "extra": {"tool_use": {"name": name, "arguments": arguments, "caller": "a1"}},
        })
    plan = plan_rewind("s", "u1")
    assert _observed(plan) == {"notes.md": "delete"} and plan["files"] == []


def test_the_scan_of_the_home_folder_leaves_program_folders_closed(work, monkeypatch):
    monkeypatch.setenv("HOME", str(work))
    monkeypatch.setenv("USERPROFILE", str(work))
    for name in (".codex/auth.json", "Library/Containers/app/x", "notes/a.md", "notes/.hidden/b.md", ".zshrc"):
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("v0\n")
    seen, truncated = helpers._scan_bash_workdir(work)
    names = {os.path.relpath(path, work.resolve()).replace(os.sep, "/") for path in seen}
    assert names == {"notes/a.md", "notes/.hidden/b.md", ".zshrc"} and not truncated


def test_a_selected_file_saved_again_after_the_turn_is_not_overwritten(store, work):
    Session(store, "s")
    path = work.resolve() / "a.py"
    path.write_text("v0\n")
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(work))
        path.write_text("v1\n")
        helpers.record_bash_mutations(str(work), before)
    plan = plan_rewind("s", "u1", restore_observed=[str(path)])
    path.write_text("by the user, after the plan\n")
    result = rewind_to(
        "s", "u1", idempotency_key=plan["idempotency_key"],
        expected_plan_hash=plan["plan_hash"], restore_observed=[str(path)],
    )
    assert (result["status"], result["error"]) == ("aborted", "stale_plan")
    assert plan_rewind("s", "u1", restore_observed=[str(path)])["status"] == "blocked"
    assert _observed(plan_rewind("s", "u1")) == {"a.py": "skip"}
    assert path.read_text() == "by the user, after the plan\n"


@pytest.mark.skipif(os.name == "nt", reason="file modes and unprivileged symbolic links")
def test_a_selected_file_keeps_its_bytes_mode_and_links(store, work):
    Session(store, "s")
    folder = work.resolve()
    script, target, first = folder / "run.sh", folder / "target.txt", folder / "hard1"
    link, second = folder / "link.txt", folder / "hard2"
    content = b"#!/bin/sh\r\n\xff\xfe\x0c\n"
    script.write_bytes(content)
    script.chmod(0o755)
    target.write_text("v0\n")
    link.symlink_to(target)
    first.write_text("v0\n")
    os.link(first, second)
    with _turn(store, "u1", "a1", "ROOT"):
        before = helpers.prepare_bash_checkpoint(str(work))
        for path in (script, link, first):
            path.write_text("v1\n")
        helpers.record_bash_mutations(str(work), before)
    # Replacing one name of a hard-linked file would separate the two.
    assert _observed(plan_rewind("s", "u1")) == {
        "run.sh": "restore", "target.txt": "restore", "hard1": "skip", "hard2": "skip",
    }
    _rewind("u1", restore_observed=[str(script), str(target)])
    assert (script.read_bytes(), script.stat().st_mode & 0o777) == (content, 0o755)
    assert link.is_symlink() and target.read_text() == "v0\n"
    assert first.read_text() == "v1\n" and first.samefile(second)


@pytest.mark.parametrize("mark", [
    {"st_file_attributes": 0x1000}, {"st_file_attributes": 0x400000}] if os.name == "nt" else [{"st_flags": 0x40000000}])
def test_a_file_whose_content_is_online_only_is_not_read(work, monkeypatch, mark):
    """Reading it before a command would have OneDrive or iCloud Drive download it, and the command wait."""
    from openprogram.state.store.snapshot.checkpoint import workspace_scan

    path = work / "online.txt"
    path.write_text("content")
    here = workspace_scan.seen_now(str(path))
    assert workspace_scan.read_seen(str(path), here) == b"content"
    info = os.lstat(path)
    names = ("st_mode", "st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
    online = SimpleNamespace(**mark, **{name: getattr(info, name) for name in names})
    with monkeypatch.context() as patched:  # Not until the end of the test: pytest itself uses them.
        patched.setattr(workspace_scan.os, "lstat", lambda _path, **_k: online)
        patched.setattr(workspace_scan.os, "open", lambda *_a, **_k: pytest.fail("opened"))
        assert workspace_scan.read_seen(str(path), workspace_scan.seen_now(str(path))) is None


@pytest.mark.skipif(os.name != "nt", reason="Windows file attributes")
def test_the_scan_keeps_no_content_of_an_offline_file(work):
    import ctypes
    from openprogram.state.store.snapshot.checkpoint import workspace_scan

    for name in ("offline.txt", "here.txt"):
        (work / name).write_text(name)
    assert ctypes.windll.kernel32.SetFileAttributesW(str(work / "offline.txt"), 0x1000)
    space = workspace_scan.workspace(work)
    scan = space.scan()
    space.keep_contents(scan)
    assert {os.path.basename(path): item.content for path, item in scan.files.items()} == {
        "offline.txt": None, "here.txt": b"here.txt"}
    # Once the file is downloaded, which changes neither its size nor its times, its content is kept.
    assert ctypes.windll.kernel32.SetFileAttributesW(str(work / "offline.txt"), 0x80)
    scan = space.scan()
    space.keep_contents(scan)
    assert {item.content for item in scan.files.values()} == {b"offline.txt", b"here.txt"}
