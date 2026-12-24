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
