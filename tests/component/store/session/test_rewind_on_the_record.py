"""A rewind is one write of the record, and one with files is done or not begun, whenever it is killed."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import time
from contextlib import contextmanager
from pathlib import Path

import pytest

from openprogram.runtime.conversation.rewinds.rewind import plan_rewind, rewind_to
from openprogram.runtime.conversation.rewinds.rewind_marks import redo_rewind, undo_rewind
from openprogram.state.store.record.database import Database
from openprogram.state.store.session.conversation import Conversation
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
from openprogram.state.store.snapshot.checkpoint.operations import FileOperations
from openprogram.state.store.snapshot.checkpoint import store as checkpoint_store


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path / "state")
    return tmp_path / "sessions"


@contextmanager
def _opened(monkeypatch, root: Path):
    """The store as a process finds it that has read nothing yet."""
    store = SessionStore(root)
    with monkeypatch.context() as patched:
        patched.setattr("openprogram.state.store.session.session_store.shared._default_store", store, raising=False)
        yield store


def _turns(store: SessionStore, sid: str, count: int) -> None:
    store.create_session(sid, "main", title=sid)
    before = None
    for turn in range(count):
        for id, role in ((f"u{turn}", "user"), (f"a{turn}", "assistant")):
            store.append_message(sid, {"id": id, "role": role, "content": f"text of {id}", "predecessor": before})
            before = id
    store.set_head(sid, before)


def _edit(store: SessionStore, sid: str, reply: str, path: Path, text: str | None) -> None:
    journal = CheckpointStore(store._session_dir(sid))
    path.parent.mkdir(parents=True, exist_ok=True)
    journal.backup_before_edit(reply, str(path))
    path.unlink() if text is None else path.write_text(text, encoding="utf-8")
    journal.commit_after_edit(reply, str(path), operation="edit", after=None if text is None else path.read_bytes())


def _files(folder: Path) -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in folder.iterdir()}


def _with_files(store: SessionStore, sid: str, folder: Path) -> tuple[dict[str, str], dict[str, str]]:
    """Three turns; the last two changed, made and removed a file. What the folder held before them, and holds now."""
    _turns(store, sid, 3)
    folder.mkdir(parents=True)
    (folder / "changed").write_text("v0", encoding="utf-8")
    (folder / "removed").write_text("was here", encoding="utf-8")
    before = _files(folder)
    _edit(store, sid, "a1", folder / "changed", "v1")
    _edit(store, sid, "a2", folder / "changed", "v2")
    _edit(store, sid, "a1", folder / "made", "new")
    _edit(store, sid, "a2", folder / "removed", None)
    return before, _files(folder)


class Killed(BaseException):
    """The process ends here: nothing of it goes on, and nothing it did is taken back by itself."""


def _kill_at(monkeypatch, step: int) -> list[str]:
    """End the process before its ``step``-th change of a file or of the record; the steps it took."""
    steps: list[str] = []

    def before(name, original):
        def stopping(*args, **kwargs):
            if len(steps) >= step:
                raise Killed(name)
            steps.append(name)
            return original(*args, **kwargs)
        return stopping
    for name in ("rename", "link", "unlink", "replace"):
        monkeypatch.setattr(checkpoint_store.os, name, before(name, getattr(os, name)))
    for owner, name in ((FileOperations, "save"), (Conversation, "write_meta"), (Conversation, "show_line")):
        monkeypatch.setattr(owner, name, before(name, getattr(owner, name)))
    return steps


@pytest.mark.slow
def test_a_rewind_with_files_killed_at_any_step_is_done_or_not_begun(root, tmp_path, monkeypatch):
    outcomes = []
    for step in range(200):
        sid, folder = f"s{step}", tmp_path / f"work{step}"
        with _opened(monkeypatch, root) as store:
            before, after = _with_files(store, sid, folder)
            plan = plan_rewind(sid, "u1")
            request = {"idempotency_key": plan["idempotency_key"], "expected_plan_hash": plan["plan_hash"]}
            with monkeypatch.context() as patched:
                steps = _kill_at(patched, step)
                try:
                    rewind_to(sid, "u1", **request)
                    outcomes.append("ended")
                except Killed:
                    outcomes.append("killed")
        with _opened(monkeypatch, root) as store:
            shown = [message["id"] for message in store.get_branch(sid)]
            where = (step, steps[-3:])
            if shown == ["u0", "a0"]:
                assert _files(folder) == before, where
            else:
                assert shown == ["u0", "a0", "u1", "a1", "u2", "a2"], where
                assert _files(folder) == after, where
            noted = plan["idempotency_key"] in _noted(store, sid)
            first = rewind_to(sid, "u1", **request)
            assert first["replayed"] is noted, where
            assert rewind_to(sid, "u1", **request) == {**first, "replayed": True}
        if outcomes[-1] == "ended":
            break
    assert outcomes[-1] == "ended" and len(outcomes) > 15, len(outcomes)


@pytest.mark.slow
def test_putting_the_files_back_can_be_killed_at_any_step_too(root, tmp_path, monkeypatch):
    for step in range(200):
        sid, folder = f"s{step}", tmp_path / f"work{step}"
        with _opened(monkeypatch, root) as store:
            _before, after = _with_files(store, sid, folder)
            with monkeypatch.context() as patched, pytest.raises(Killed):
                patched.setattr(Conversation, "write_meta", _ends_here)     # every file is restored, the head not moved
                rewind_to(sid, "u1", idempotency_key="k")
        with _opened(monkeypatch, root) as store, monkeypatch.context() as patched:
            steps, ended = _kill_at(patched, step), False
            try:
                store.get_branch(sid)
                ended = True
            except Killed:
                pass
        with _opened(monkeypatch, root) as store:
            assert len(store.get_branch(sid)) == 6 and _files(folder) == after, (step, steps[-3:])
        if ended:
            break
    assert ended and step > 8, step


def _ends_here(*_args):
    raise Killed


def _noted(store: SessionStore, sid: str) -> set[str]:
    return {key.removeprefix("files:") for key, value in store._open(sid)[0].items("op").items()
            if value["state"] in ("committed", "rolled_back", "aborted")}


_KILLED_WORKER = """
import os, signal, sys
from pathlib import Path
from openprogram.state import paths
paths.get_state_dir = lambda: Path(sys.argv[1])
from openprogram.state.store.session.session_store import SessionStore, shared
from openprogram.state.store.snapshot.checkpoint import CheckpointStore
shared._default_store = store = SessionStore(Path(sys.argv[2]))
apply, done = CheckpointStore._apply_state, []
def killed(self, *args):
    if done:
        os.kill(os.getpid(), getattr(signal, "SIGKILL", signal.SIGTERM))   # any signal ends a process at once on Windows
    done.append(1)
    return apply(self, *args)
CheckpointStore._apply_state = killed
from openprogram.runtime.conversation.rewinds.rewind import rewind_to
rewind_to("s", "u1", idempotency_key="k")
"""


def test_the_files_of_a_killed_process_are_put_back_by_the_next_and_its_request_is_answered(root, tmp_path, monkeypatch):
    with _opened(monkeypatch, root) as store:
        _before, after = _with_files(store, "s", tmp_path / "work")
        store.close()
    ended = subprocess.run([sys.executable, "-c", textwrap.dedent(_KILLED_WORKER), str(tmp_path / "state"), str(root)],
                           timeout=60)
    assert ended.returncode == (signal.SIGTERM if os.name == "nt" else -signal.SIGKILL)
    assert _files(tmp_path / "work") != after
    with _opened(monkeypatch, root) as store:
        assert len(store.get_branch("s")) == 6 and _files(tmp_path / "work") == after
        again = rewind_to("s", "u1", idempotency_key="k")
        assert (again["status"], again["replayed"]) == ("rolled_back", True)
        assert not store._open("s")[0].items("op.open")


def test_a_rewind_of_messages_alone_is_one_write(root, monkeypatch):
    with _opened(monkeypatch, root) as store:
        _turns(store, "s", 4)
        writes, begin = [], Database.write
        monkeypatch.setattr(Database, "write", lambda self, *args, **how: writes.append(self.path) or begin(self, *args, **how))
        for act in (lambda: rewind_to("s", "u1", mode="conversation"), lambda: undo_rewind("s")):
            writes.clear()
            assert act()["status"] == "committed"
            assert len([path for path in writes if path.endswith("record.sqlite")]) == 1


def test_the_text_of_a_rewound_message_is_in_the_message_alone(root, monkeypatch):
    with _opened(monkeypatch, root) as store:
        _turns(store, "s", 3)
        assert rewind_to("s", "u1", mode="conversation")["user_text"] == "text of u1"
        conversation = store._open("s")[0]
        assert "text of u1" not in repr([conversation.items(space) for space in ("op", "field", "branch")])


def test_undo_and_redo_show_and_withdraw_the_same_messages(root, monkeypatch):
    with _opened(monkeypatch, root) as store:
        _turns(store, "s", 4)
        # a branch that leaves from the second reply, and goes on from what the rewind takes back
        store.append_message("s", {"id": "x", "role": "user", "content": "beside", "predecessor": "a1"})
        store.append_message("s", {"id": "y", "role": "assistant", "content": "beside", "predecessor": "x"})
        store.set_head("s", "a3")
        assert rewind_to("s", "u1", mode="conversation")["status"] == "committed"
        assert store.withdrawn("s") == {"u2", "a2", "u3", "a3"}     # u1 and a1 lead to the other branch
        assert [message["id"] for message in store.get_branch("s", "y")] == ["u0", "a0", "u1", "a1", "x", "y"]
        store.append_message("s", {"id": "n", "role": "user", "content": "instead", "predecessor": "a0"})
        store.append_message("s", {"id": "m", "role": "assistant", "content": "instead", "predecessor": "n"})
        store.set_head("s", "m")
        from openprogram.runtime.conversation.rewinds.rewind_marks import take_rewind_note
        take_rewind_note("s")
        assert undo_rewind("s")["status"] == "committed"
        assert store.withdrawn("s") == {"n", "m"} and store.get_session("s")["head_id"] == "a3"
        assert redo_rewind("s")["status"] == "committed"
        assert store.withdrawn("s") == {"u2", "a2", "u3", "a3"} and store.get_session("s")["head_id"] == "m"


def test_a_rewind_over_five_hundred_turns_takes_fifty_milliseconds(root, monkeypatch):
    spent = []
    with _opened(monkeypatch, root) as store:
        _long(store, "s", 510)
        for _attempt in range(3):
            rewind_to("s", "u505", mode="conversation")     # what is loaded once is loaded
            undo_rewind("s")
            began = time.thread_time()
            result = rewind_to("s", "u5", mode="conversation")
            spent.append(time.thread_time() - began)
            assert result["status"] == "committed" and len(store.withdrawn("s")) == 505 * 4
            assert undo_rewind("s")["status"] == "committed" and not store.withdrawn("s")
    assert min(spent) < (0.2 if os.name == "nt" else 0.05), spent


def _long(store: SessionStore, sid: str, turns: int) -> None:
    """Turns with two calls each, written in one transaction."""
    from openprogram.state.store.session.nodes import Call

    store.create_session(sid, "main", title=sid)
    conversation, before = store._open(sid)[0], None
    with conversation.writing():
        for turn in range(turns):
            conversation.add(Call(id=f"u{turn}", role="user", output=f"question {turn}", predecessor=before, caller="ROOT"))
            conversation.add(Call(id=f"a{turn}", role="llm", output=f"answer {turn}", predecessor=f"u{turn}"))
            for call in range(2):
                conversation.add(Call(id=f"c{turn}-{call}", role="code", name="read", input={"path": "x"}, output="y",
                                      caller=f"a{turn}"))
            before = f"a{turn}"
    store.set_head(sid, before)
