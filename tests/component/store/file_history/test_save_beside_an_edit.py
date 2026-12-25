"""A save by the user beside a tool's write: it stays, and is not taken for the agent's."""
import asyncio
import os

import pytest

from openprogram.host import sandbox
from openprogram.programs.tools.files import _post_edit_sync, apply_patch, changing
from openprogram.programs.tools.files.edit import edit
from openprogram.programs.tools.files.read import read
from openprogram.programs.tools.files.write import write
from openprogram.state.store import SessionNodeWriter, SessionStore, _current_turn_id, _store
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from openprogram.state.store.snapshot.checkpoint.paths import turn_backup_dir
from openprogram.state.store.snapshot.read_tracking import forget_session

TURN = "a1"


@pytest.fixture
def turn(tmp_path, monkeypatch):
    policy = sandbox.policy_snapshot()
    sandbox.install_policy_snapshot({"enabled": False, "policy": None})
    monkeypatch.setattr(_post_edit_sync, "sync_after_file_mutation", lambda *_args, **_options: "")
    store = SessionStore(root_path=tmp_path / "sessions")
    store.create_session("beside", agent_id="main", title="t")
    store.append_message("beside", {"id": TURN, "role": "assistant", "content": "edit", "timestamp": 1.0})
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    tokens = _store.set(SessionNodeWriter(store, "beside")), _current_turn_id.set(TURN)
    try:
        yield CheckpointStore(store._session_dir("beside"))
    finally:
        forget_session("beside")
        _current_turn_id.reset(tokens[1])
        _store.reset(tokens[0])
        store.close()
        sandbox.install_policy_snapshot(policy)


@pytest.fixture
def notes(tmp_path, turn):
    path = tmp_path / "notes.txt"
    path.write_bytes(b"a = 1\nb = 1\n")
    _call(read, file_path=str(path))
    return path


def _call(tool, **arguments):
    result = asyncio.run(tool.execute("call", arguments, None, None))
    return "".join(getattr(item, "text", "") for item in result.content)


def _patch(body):
    return apply_patch.execute(f"*** Begin Patch\n{body}\n*** End Patch")


TOOLS = {
    "edit": lambda path: _call(edit, file_path=str(path), old_string="a = 1", new_string="a = 2"),
    "write": lambda path: _call(write, file_path=str(path), content="a = 2\nb = 1\n"),
    "patch": lambda path: _patch(f"*** Update File: {path}\n@@\n-a = 1\n+a = 2"),
    "delete": lambda path: _patch(f"*** Delete File: {path}"),
    "move": lambda path: _patch(f"*** Update File: {path}\n*** Move to: {path.parent / 'new' / 'moved.txt'}"),
}


def _saved_before_the_write(monkeypatch, path, content):
    """The user saves ``path`` after the tool has read it, right before it is written."""
    write_checked = changing.write_checked

    def beside(*arguments):
        path.write_bytes(content)
        monkeypatch.setattr(changing, "write_checked", write_checked)
        return write_checked(*arguments)

    monkeypatch.setattr(changing, "write_checked", beside)


@pytest.mark.parametrize("tool", TOOLS)
def test_a_save_between_reading_and_writing_stays(turn, notes, monkeypatch, tool):
    saved = b"a = 1\nb = 1\nby the user\n"
    _saved_before_the_write(monkeypatch, notes, saved)
    answer = TOOLS[tool](notes)
    assert "File changed before writing" in answer, answer
    assert notes.read_bytes() == saved
    assert not (notes.parent / "new" / "moved.txt").exists()
    assert turn.list_file_history(TURN) == []
    assert [name for name in os.listdir(turn_backup_dir(turn.session_dir, TURN)) if "notes" in name] == []


@pytest.mark.parametrize("tool", ["edit", "write", "patch"])
def test_a_save_right_after_the_write_is_not_the_agents(turn, notes, monkeypatch, tool):
    write_checked = changing.write_checked

    def saved_after(*arguments):
        write_checked(*arguments)
        notes.write_bytes(b"by the user\n")

    monkeypatch.setattr(changing, "write_checked", saved_after)
    TOOLS[tool](notes)
    monkeypatch.setattr(changing, "write_checked", write_checked)
    recorded = turn.list_mutations(TURN)[0]["after"]
    assert recorded["size"] == len(b"a = 2\nb = 1\n")
    assert turn.plan_history_operation(TURN, "revert")["status"] == "blocked"
    assert "has changed on disk" in _call(write, file_path=str(notes), content="again\n")
    assert notes.read_bytes() == b"by the user\n"


def test_a_refused_second_edit_leaves_the_first_one_to_undo(turn, notes, monkeypatch):
    assert "Edited" in TOOLS["edit"](notes)
    first = turn.list_mutations(TURN)
    _saved_before_the_write(monkeypatch, notes, b"by the user\n")
    assert "File changed before writing" in _call(edit, file_path=str(notes), old_string="b = 1", new_string="b = 2")
    assert turn.list_mutations(TURN) == first and first[0]["recoverability"] == "exact"
    notes.write_bytes(b"a = 2\nb = 1\n")
    undone = turn.apply_history_operation(TURN, "revert", idempotency_key="undo")
    assert undone["status"] == "committed", undone
    assert notes.read_bytes() == b"a = 1\nb = 1\n"


def test_a_patch_that_stops_leaves_no_file_marked_as_unfinished(turn, notes, tmp_path, monkeypatch):
    other = tmp_path / "other.txt"
    other.write_bytes(b"x\n")
    _call(read, file_path=str(other))
    _saved_before_the_write(monkeypatch, notes, b"by the user\n")
    answer = _patch(f"*** Update File: {notes}\n@@\n-a = 1\n+a = 2\n*** Update File: {other}\n@@\n-x\n+y")
    assert answer.startswith("Error writing") and other.read_bytes() == b"x\n"
    assert turn.list_file_history(TURN) == []


def test_a_file_can_change_the_letter_case_of_its_name(turn, notes):
    target = notes.with_name("NOTES.txt")
    assert "Moved" in _patch(f"*** Update File: {notes}\n*** Move to: {target}\n@@\n-a = 1\n+a = 2")
    assert "NOTES.txt" in os.listdir(notes.parent) and "notes.txt" not in os.listdir(notes.parent)
    assert target.read_bytes() == b"a = 2\nb = 1\n"


LAST = {
    "update": lambda path: f"*** Update File: {path}\n@@\n-x\n+y",
    "delete": lambda path: f"*** Delete File: {path}",
    "move": lambda path: f"*** Update File: {path}\n*** Move to: {path.parent / 'moved.txt'}\n@@\n-x\n+y",
}


@pytest.mark.parametrize("last", LAST)
def test_a_patch_changes_all_of_its_files_or_none(turn, notes, tmp_path, monkeypatch, last):
    other, gone = tmp_path / "other.txt", tmp_path / "gone.txt"
    for path in (other, gone):
        path.write_bytes(b"x\n")
        _call(read, file_path=str(path))
    write_checked = changing.write_checked

    def beside(path, *arguments):
        if path == str(notes):
            other.write_bytes(b"x\nby the user\n")
        return write_checked(path, *arguments)

    monkeypatch.setattr(changing, "write_checked", beside)
    answer = _patch(f"*** Delete File: {gone}\n*** Add File: {tmp_path / 'new.txt'}\n+new\n"
                    f"*** Update File: {notes}\n@@\n-a = 1\n+a = 2\n{LAST[last](other)}")
    assert answer.startswith("Error writing") and "could not be put back" not in answer, answer
    assert {path.name: path.read_bytes() for path in tmp_path.glob("*.txt")} == {
        "notes.txt": b"a = 1\nb = 1\n", "other.txt": b"x\nby the user\n", "gone.txt": b"x\n"}
    assert turn.list_file_history(TURN) == []


def test_a_file_the_journal_refuses_stops_a_patch_before_its_first_write(turn, notes, tmp_path, monkeypatch):
    linked = tmp_path / "linked.txt"
    linked.write_bytes(b"x\n")
    _call(read, file_path=str(linked))
    os.link(linked, tmp_path / "second name")
    monkeypatch.setattr(changing, "write_checked", lambda *_arguments: pytest.fail("a file was written"))
    answer = _patch(f"*** Update File: {notes}\n@@\n-a = 1\n+a = 2\n{LAST['update'](linked)}")
    assert answer.startswith("Error: mutation journal preparation failed for"), answer
    assert turn.list_file_history(TURN) == []


def test_a_section_goes_on_from_what_the_ones_before_it_leave(turn, notes, tmp_path):
    second = str(notes).upper().replace("\\", "/") if os.name == "nt" else str(notes)
    moved, back = tmp_path / "moved.txt", tmp_path / "back.txt"
    answer = _patch(f"*** Update File: {notes}\n@@\n-a = 1\n+a = 2\n*** Update File: {second}\n@@\n-a = 2\n+a = 3\n"
                    f"*** Update File: {notes}\n*** Move to: {moved}\n*** Update File: {moved}\n@@\n-b = 1\n+b = 3\n"
                    f"*** Add File: {notes}\n+new\n*** Add File: {back}\n+short\n*** Delete File: {back}")
    assert [line.split()[0] for line in answer.splitlines()] == [
        "Updated", "Updated", "Moved", "Updated", "Added", "Added", "Deleted"], answer
    assert (notes.read_bytes(), moved.read_bytes(), back.exists()) == (b"new\n", b"a = 3\nb = 3\n", False)
    assert sorted(os.path.basename(row["path"]) for row in turn.list_mutations(TURN)) == ["moved.txt", "notes.txt"]


def test_a_file_that_could_not_be_put_back_can_be_undone(turn, notes, tmp_path, monkeypatch):
    other = tmp_path / "other.txt"
    other.write_bytes(b"x\n")
    _call(read, file_path=str(other))
    write_checked, written = changing.write_checked, []

    def in_use(*arguments):
        if written:
            raise PermissionError("in use")
        write_checked(*arguments)
        written.append(arguments)

    with monkeypatch.context() as patch:
        patch.setattr(changing, "write_checked", in_use)
        answer = _patch(f"*** Update File: {notes}\n@@\n-a = 1\n+a = 2\n{LAST['update'](other)}")
    assert f"{notes} was changed and could not be put back" in answer
    assert [row["path"] for row in turn.list_mutations(TURN)] == [str(notes)]
    assert turn.apply_history_operation(TURN, "revert", idempotency_key="undo")["status"] == "committed"
    assert (notes.read_bytes(), other.read_bytes()) == (b"a = 1\nb = 1\n", b"x\n")


def test_a_patch_deletes_and_moves_a_read_only_file(turn, notes, tmp_path):
    other = tmp_path / "other.txt"
    other.write_bytes(b"x\n")
    _call(read, file_path=str(other))
    for path in (notes, other):
        path.chmod(0o444)
    moved = tmp_path / "moved.txt"
    try:
        _patch(f"*** Delete File: {other}\n*** Update File: {notes}\n*** Move to: {moved}\n@@\n-a = 1\n+a = 2")
        assert (other.exists(), notes.exists(), moved.read_bytes()) == (False, False, b"a = 2\nb = 1\n")
    finally:
        for path in (notes, other, moved):
            if path.exists():
                path.chmod(0o666)
