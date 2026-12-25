"""What a turn's record of a file says: its operation, its line counts, its permissions and its links."""
from __future__ import annotations

import os
import stat

import pytest

from openprogram.runtime.conversation.rewinds.rewind import plan_rewind
from openprogram.state.store.snapshot import project_snapshots
from openprogram.state.store.snapshot.checkpoint import CheckpointStore, helpers
from openprogram.state.store.snapshot.project_snapshots import store as snapshot_store
from tests.component.store.file_history.test_project_snapshots import (  # noqa: F401
    _command, _files, _put, _rewind_all, project,
)
from tests.support.links import folder_link
from tests.unit.dag.test_rewind_modes import store  # noqa: F401
from tests.unit.dag.test_rewind_observed import _edit, _rewind, _turn

READ_ONLY, WRITABLE = stat.S_IREAD, stat.S_IREAD | stat.S_IWRITE


def _row(store, reply, name):  # noqa: F811
    return next(row for row in CheckpointStore(store._session_dir("s")).list_file_history(reply)
                if os.path.basename(row["path"]) == name)


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture
def writable(project):  # noqa: F811
    """Files are writable again before their folder is removed."""
    yield
    for path in project.rglob("*"):
        if path.is_file():
            os.chmod(path, WRITABLE)


def test_an_edit_after_a_command_counts_from_the_state_before_the_command(store, project):  # noqa: F811
    lines = [f"line {n}\n" for n in range(800)]
    _put(project, {"a.py": "".join(lines).encode()})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: _put(project, {"a.py": "".join(["formatted\n", *lines[1:]]).encode()}))
        path = str(project / "a.py")
        helpers.checkpoint_before_edit(path)
        _put(project, {"a.py": "".join(["formatted\n", "edited\n", *lines[2:]]).encode()})
        helpers.checkpoint_after_edit(path, "edit", after=(project / "a.py").read_bytes())
        helpers.finish_turn()
    row = _row(store, "a1", "a.py")
    assert (row["stats"]["added"], row["stats"]["removed"], row["diff_state"]) == (2, 2, "available")


def test_a_scan_after_a_snapshot_counts_from_the_first_state_too(store, project):  # noqa: F811
    _put(project, {"a.py": b"one\ntwo\n"})
    with _turn(store, "u1", "a1", "ROOT") as session_dir:
        _command(project, lambda: _put(project, {"a.py": b"one\n2\n"}))
        CheckpointStore(session_dir).record_external_mutation(
            "a1", str(project / "a.py"), before_bytes=b"one\n2\n", after_bytes=b"1\n2\n", observed=True)
    row = _row(store, "a1", "a.py")
    assert (row["stats"]["added"], row["stats"]["removed"]) == (2, 2)


def test_a_store_that_cannot_be_read_for_a_moment_does_not_cost_the_changes(store, project, monkeypatch):  # noqa: F811
    _put(project, {"a.txt": b"a"})
    read, refused = snapshot_store.ProjectSnapshots._changes, []

    def once(self, *snapshots):
        if not refused:
            refused.append(1)
            raise snapshot_store.GitFailed("fatal: bad object")
        return read(self, *snapshots)
    monkeypatch.setattr(snapshot_store.ProjectSnapshots, "_changes", once)
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, (project / "a.txt").unlink)
    assert refused and _row(store, "a1", "a.txt")["operation"] == "delete"
    assert plan_rewind("s", "u1")["shell_gaps"] == []


@pytest.mark.parametrize("scanned", [False, True])
def test_a_file_the_turn_created_stays_a_new_one_when_a_command_rewrites_it(store, project, monkeypatch, scanned):  # noqa: F811
    if scanned:
        monkeypatch.setattr(project_snapshots, "mode", lambda: project_snapshots.SCAN)
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(project / "new.py", "x=1\n")
        _command(project, lambda: _put(project, {"new.py": b"x = 1\n"}))
    row = _row(store, "a1", "new.py")
    assert (row["operation"], row["stats"]["added"], row["stats"]["removed"]) == ("create", 1, 0)
    with _turn(store, "u2", "a2", "a1"):
        _edit(project / "gone.py", "x\n")
        _command(project, (project / "gone.py").unlink)
    assert _row(store, "a2", "gone.py")["operation"] == "delete"


# --- permissions and links: what Git's trees do not say ---------------------------------

def test_a_command_that_changes_only_permissions_is_recorded_and_taken_back(store, project, writable):  # noqa: F811
    _put(project, {".env": b"secret\n", "plain.txt": b"p\n"})
    earlier = _mode(project / ".env")
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: os.chmod(project / ".env", READ_ONLY))
    row = _row(store, "a1", ".env")
    assert (row["before"]["mode"], row["after"]["mode"]) == (f"{earlier:04o}", f"{_mode(project / '.env'):04o}")
    assert (row["operation"], row["stats"]["added"], row["stats"]["removed"]) == ("modify", 0, 0)
    from openprogram.interfaces.server.websocket_actions.turn_files.diff import _render_diff

    shown = _render_diff(store._session_dir("s"), "a1", row["before"], "a1", row["after"], row["path"])
    assert (shown["diff"], shown["modes"]) == ("", [row["before"]["mode"], row["after"]["mode"]])
    [planned] = plan_rewind("s", "u1")["observed"]
    assert (os.path.basename(planned["path"]), planned["action"]) == (".env", "restore")
    _rewind_all()
    assert _mode(project / ".env") == earlier and _files(project) == {".env": b"secret\n", "plain.txt": b"p\n"}


def test_permissions_the_user_set_afterwards_stay(store, project, writable):  # noqa: F811
    _put(project, {"a.txt": b"a\n", "b.txt": b"b\n"})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: os.chmod(project / "a.txt", READ_ONLY))
    os.chmod(project / "a.txt", WRITABLE)
    assert plan_rewind("s", "u1")["observed"] == []


def test_the_permissions_of_every_file_can_change_at_once(store, project, writable):  # noqa: F811
    names = [f"d/{n}.txt" for n in range(5)]
    _put(project, {name: name.encode() for name in names})
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, lambda: [os.chmod(project / name, READ_ONLY) for name in names])
    assert len(plan_rewind("s", "u1")["observed"]) == 5
    _rewind_all()
    assert all(_mode(project / name) & stat.S_IWRITE for name in names)


def test_an_edited_file_whose_permissions_a_command_changed_goes_back_whole(store, project, writable):  # noqa: F811
    _put(project, {"a.txt": b"a\n", "b.txt": b"b\n"})
    earlier = _mode(project / "a.txt")
    project_snapshots.take(project, "s", "earlier", wait=60)  # An edit does not wait for the first copy.
    with _turn(store, "u1", "a1", "ROOT"):
        _edit(project / "a.txt", "edited\n")
        _command(project, lambda: os.chmod(project / "a.txt", READ_ONLY))
        helpers.finish_turn()
    row = _row(store, "a1", "a.txt")
    assert (row["recoverability"], row["after"]["mode"]) == ("exact", f"{_mode(project / 'a.txt'):04o}")
    _rewind("u1")
    assert _files(project)["a.txt"] == b"a\n" and _mode(project / "a.txt") == earlier


def test_an_interrupted_restore_of_permissions_alone_is_known_from_the_disk(store, project, writable):  # noqa: F811
    _put(project, {"a.txt": b"a\n"})
    path = project / "a.txt"
    journal = CheckpointStore(store._session_dir("s"))
    state = journal._inspect_state(str(path))
    action = {"path": str(path), "target": {**state, "mode": "0444" if os.name == "nt" else f"{READ_ONLY:04o}"}, "rollback": state}
    assert journal._classify_interrupted_action(action, "t") == "source"
    os.chmod(path, READ_ONLY)
    assert journal._classify_interrupted_action(action, "t") == "target"


def test_a_new_link_and_one_that_leads_elsewhere_are_named(store, project, tmp_path):  # noqa: F811
    for name in ("first", "second"):
        (tmp_path / name).mkdir()
    _put(project, {"a.txt": b"a\n"})
    folder_link(tmp_path / "first", project / "current")
    folder_link(tmp_path / "first", project / "stays")

    def change():
        os.rename(project / "current", tmp_path / "aside")
        folder_link(tmp_path / "second", project / "current")
        folder_link(tmp_path / "second", project / "new")
    with _turn(store, "u1", "a1", "ROOT"):
        _command(project, change)
    rows = {os.path.basename(row["path"]): (row["action"], row["reason"]) for row in plan_rewind("s", "u1")["observed"]}
    assert rows == {"current": ("skip", "no_backup"), "new": ("skip", "no_backup")}


def test_a_snapshot_from_before_the_targets_of_links_were_noted_names_no_link(store, project, tmp_path):  # noqa: F811
    (tmp_path / "first").mkdir()
    folder_link(tmp_path / "first", project / "current")
    snapshots = project_snapshots.open_store(project)
    before = snapshots.take(60)
    older = before._replace(id="0" * 40, notes=before.notes._replace(left_out={"current": "link"}))
    assert snapshots.changes(older, before).unsaved == []
