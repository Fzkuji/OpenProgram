"""The conversation registry with two processes on one store.

This process is one of them; the other is a spawned Python process with a
store of its own, told what to call over a pipe. Each keeps its rows in
memory and writes ``.chats-index.json``; the conversations' logs decide what
a row says. docs/reference/design/runtime/session/storage-consistency.html.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import time
import traceback
from pathlib import Path

import pytest

from openprogram.host._platform import changes
from openprogram.state.store.session.files.session_log import SessionLog
from openprogram.state.store.session.session_store import SessionStore
from openprogram.state.store.session.session_store.index import ROWS_TOPIC

WATCHDOG = 60.0


def _serve(root: str, pipe) -> None:
    import openprogram.state.paths as paths
    paths.get_state_dir = lambda: Path(root).parent
    store = SessionStore(Path(root))
    pipe.send(("ok", None))
    while True:
        try:
            method, args, kwargs = pipe.recv()
        except EOFError:
            os._exit(0)
        if method == "die before the registry is written":
            store._save_index = store._schedule_index_flush = lambda: os._exit(9)
            continue
        try:
            pipe.send(("ok", getattr(store, method)(*args, **kwargs)))
        except BaseException:  # noqa: BLE001 - reported to the test
            pipe.send(("error", traceback.format_exc()))


class OtherProcess:
    def __init__(self, root: Path) -> None:
        context = mp.get_context("spawn")
        self._pipe, theirs = context.Pipe()
        self.process = context.Process(target=_serve, args=(str(root), theirs), daemon=True)
        self.process.start()
        theirs.close()
        self._answer()

    def _answer(self):
        assert self._pipe.poll(WATCHDOG), "the other process does not answer"
        outcome, value = self._pipe.recv()
        assert outcome == "ok", value
        return value

    def __getattr__(self, method: str):
        def call(*args, **kwargs):
            self._pipe.send((method, args, kwargs))
            return self._answer()
        return call

    def dies_writing(self, method: str, *args) -> None:
        """It is killed after its log line and before its registry write."""
        self._pipe.send(("die before the registry is written", (), {}))
        self._pipe.send((method, args, {}))
        self.process.join(WATCHDOG)
        assert self.process.exitcode == 9

    def stop(self) -> None:
        self._pipe.close()
        self.process.join(5)
        if self.process.is_alive():
            self.process.kill()
            self.process.join(5)


@pytest.fixture
def root(tmp_path, monkeypatch) -> Path:
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: tmp_path)
    return tmp_path / "projects"


@pytest.fixture
def ours(root):
    store = SessionStore(root)
    yield store
    store.close()


@pytest.fixture
def other(root, ours):
    ours.create_session("shared", "main", title="first title")
    process = OtherProcess(root)
    yield process
    process.stop()


def _rows(store) -> dict[str, dict]:
    return {row["id"]: row for row in store.list_sessions(limit=None, include_archived=True)}


def _filed(root: Path) -> dict[str, dict]:
    return json.loads((root / ".chats-index.json").read_text(encoding="utf-8"))


def _soon(condition):
    """Without a restart. A list looks at the file at most once a second and reads it on a
    thread, so the condition has to ask for a list each time."""
    deadline = time.monotonic() + WATCHDOG
    while not (found := condition()) and time.monotonic() < deadline:
        time.sleep(0.05)
    return found


def test_another_process_s_conversations_and_titles_are_listed(root, ours, other):
    announced: list[str] = []
    stop = changes.subscribe(ROWS_TOPIC, lambda ids: announced.extend(ids))
    try:
        ours.list_sessions()
        other.create_session("theirs", "main", title="made there")
        assert _soon(lambda: _rows(ours).get("theirs", {}).get("title") == "made there")
        other.update_session("shared", title="second title")
        assert _soon(lambda: _rows(ours)["shared"]["title"] == "second title")
        assert _soon(lambda: {"theirs", "shared"} <= set(announced))
    finally:
        stop()


@pytest.mark.parametrize("write", [
    lambda store: store.update_session("ours only", title="anything"),
    lambda store: store.update_session("shared", pinned=True),
    lambda store: (store.append_message("shared", {"id": "m1", "role": "user", "content": "hi"}),
                   store._flush_index()),
], ids=["another conversation", "the same conversation", "a message, written later"])
def test_a_write_puts_no_old_title_back(root, ours, other, write):
    ours.create_session("ours only", "main", title="ours")
    other.create_session("theirs", "main", title="made there")
    other.update_session("shared", title="second title")
    # This store has not listed anything since, so its memory has the old title.
    write(ours)
    filed = _filed(root)
    assert filed["shared"]["title"] == "second title"
    assert filed["theirs"]["title"] == "made there"
    reopened = SessionStore(root)
    assert _rows(reopened)["shared"]["title"] == "second title"
    reopened.close()


def test_a_deferred_flush_puts_no_old_title_back(root, ours, other):
    ours.append_message("shared", {"id": "m1", "role": "user", "content": "the question"})
    other.update_session("shared", title="second title")
    ours._flush_index()  # the row was made before the other process renamed it
    assert _filed(root)["shared"]["title"] == "second title"
    assert _filed(root)["shared"]["preview"] == "the question"
    assert _rows(ours)["shared"]["title"] == "second title"


def test_the_preview_of_the_process_that_wrote_the_question_stays(root, ours, other):
    other.append_message("shared", {"id": "m1", "role": "user", "content": "asked there"})
    other._flush_index()
    ours.update_session("shared", pinned=True)
    assert _filed(root)["shared"]["preview"] == "asked there"


def test_opening_the_store_leaves_a_running_row_alone(root, ours):
    ours.create_session("shared", "main", title="first title")
    ours.create_session("beside", "main", title="beside")
    ours.update_session("shared", status="running")
    other = OtherProcess(root)
    try:
        other.update_session("beside", title="written there")
        assert _filed(root)["shared"]["status"] == "running"
        assert _rows(ours)["shared"]["status"] == "running"
        # It runs nothing: the value may be left over from a process that died.
        assert {row["id"]: row["status"] for row in other.list_sessions()} == {"shared": "idle", "beside": "idle"}
        other.update_session("shared", title="renamed while it runs")
        assert _filed(root)["shared"]["status"] == "running"
        assert _soon(lambda: _rows(ours)["shared"]["title"] == "renamed while it runs")
        assert _rows(ours)["shared"]["status"] == "running"
        ours.update_session("shared", status="idle")
        assert _filed(root)["shared"]["status"] == _rows(ours)["shared"]["status"] == "idle"
    finally:
        other.stop()


def test_a_conversation_of_a_killed_process_is_listed_after_the_next_sweep(root, ours, other):
    ours.reconcile_index()
    other.dies_writing("create_session", "lost", "main")
    assert SessionLog(root / "default" / "chats" / "lost").read_meta()["id"] == "lost"
    assert "lost" not in _filed(root) and "lost" not in _rows(ours)
    assert ours.reconcile_index() == {"lost"}
    assert "lost" in _rows(ours) and "lost" in _filed(root)


def test_a_message_of_a_killed_process_is_shown_after_the_next_sweep(root, ours, other):
    before = _rows(ours)["shared"]["updated_at"]
    ours.reconcile_index()
    other.dies_writing("append_message", "shared", {"id": "m1", "role": "user", "content": "hi"})
    assert ours.reconcile_index() == {"shared"}
    assert _rows(ours)["shared"]["updated_at"] > before


def test_a_conversation_deleted_elsewhere_leaves_the_list(root, ours, other):
    ours.list_sessions()
    other.delete_session("shared")
    assert _soon(lambda: "shared" not in _rows(ours))
    ours.create_session("after", "main", title="after")
    assert set(_filed(root)) == {"after"}


def test_a_registry_removed_while_two_processes_run_is_written_again(root, ours, other):
    other.create_session("theirs", "main", title="made there")
    assert _soon(lambda: "theirs" in _rows(ours))
    (root / ".chats-index.json").unlink()
    ours.create_session("after", "main", title="after")
    assert set(_filed(root)) == {"shared", "theirs", "after"}


@pytest.fixture
def announced():
    ids: list[str] = []
    stop = changes.subscribe(ROWS_TOPIC, lambda changed: ids.extend(changed))
    yield ids
    stop()


@pytest.mark.parametrize("rename_first", [True, False], ids=["before the message", "before its save"])
def test_a_change_this_process_wrote_over_is_still_announced(root, ours, other, announced, rename_first):
    """The row made for the message holds the new title already: no difference is left to find."""
    if rename_first:
        other.update_session("shared", title="second title")
    ours.append_message("shared", {"id": "m1", "role": "user", "content": "hi"})
    if not rename_first:
        other.update_session("shared", title="second title")
    ours._flush_index()
    assert _soon(lambda: _rows(ours)["shared"]["title"] == "second title")
    ours.reconcile_index()
    assert "shared" in announced


def test_a_row_waiting_for_its_save_shows_the_new_title(root, ours, other, announced):
    ours.append_message("shared", {"id": "m1", "role": "user", "content": "hi"})
    other.update_session("shared", title="second title")
    assert _soon(lambda: _rows(ours)["shared"]["title"] == "second title")
    assert _soon(lambda: "shared" in announced)


def test_a_conversation_deleted_before_a_waiting_save_leaves_the_list(root, ours, other, announced):
    ours._flush_index()
    ours.append_message("shared", {"id": "m1", "role": "user", "content": "hi"})
    other.delete_session("shared")
    ours._take_in_file()  # a list asked for it before the deferred save ran
    ours._flush_index()
    ours.reconcile_index()
    assert _rows(ours) == {} and _filed(root) == {}
    assert "shared" in announced


def test_putting_a_field_back_to_what_memory_has_reaches_the_file(root, ours, other):
    other.update_session("shared", title="second title")
    ours.update_session("shared", title="first title")
    assert _filed(root)["shared"]["title"] == "first title"


@pytest.mark.parametrize("damage", [
    lambda path: path.unlink(), lambda path: path.write_text("{", encoding="utf-8"),
], ids=["missing", "damaged"])
def test_a_list_restores_a_lost_registry_without_another_write(root, ours, damage):
    ours.create_session("shared", "main", title="first title")
    ours.list_sessions()
    ours._flush_index()
    damage(root / ".chats-index.json")

    def restored():
        ours.list_sessions()
        try:
            return set(_filed(root)) == {"shared"}
        except (OSError, ValueError):
            return False
    assert _soon(restored)


def test_a_row_the_previous_version_put_back_is_corrected(root, ours, other):
    """It writes every row it has in memory, with null for an absent field."""
    ours.update_session("shared", title="second title", channel="telegram")
    ours.clear_session_field("shared", "channel", when=lambda _meta: True)
    ours._flush_index()
    rows = _filed(root)
    rows["shared"].update(title="first title", channel=None, peer_id=None)
    rows["from it"] = {**rows["shared"], "id": "from it", "title": "its own"}
    (root / ".chats-index.json").write_text(json.dumps(rows), encoding="utf-8")

    assert _soon(lambda: "from it" in _rows(ours))
    assert _rows(ours)["shared"]["title"] == "second title"
    ours._flush_index()
    assert _filed(root)["shared"]["title"] == "second title"
    assert _filed(root)["from it"]["title"] == "its own"


def test_the_clients_are_told(root, ours, other, monkeypatch):
    from openprogram.interfaces.server import server
    from openprogram.interfaces.server.websocket_actions.session import listing
    from openprogram.runtime.context import session_database

    frames: list[dict] = []
    monkeypatch.setattr(server, "_broadcast", lambda frame: frames.append(json.loads(frame)))
    monkeypatch.setattr(session_database, "default_db", lambda: ours)
    monkeypatch.setattr(listing, "_project_names", lambda: lambda _sid: "Home")
    stop = changes.subscribe(ROWS_TOPIC, listing._registry_rows_changed)
    try:
        other.update_session("shared", title="second title")
        assert _soon(lambda: (ours.list_sessions(), [frame["data"]["title"] for frame in frames])[1] == ["second title"])
        assert frames[0]["type"] == "session_updated"
        frames.clear()
        other.delete_session("shared")
        assert _soon(lambda: (ours.list_sessions(), frames)[1])
        assert frames == [{"type": "session_deleted", "session_id": "shared"}]
    finally:
        stop()


def test_the_sweep_waits_for_the_first_list_and_runs_once_a_minute(monkeypatch):
    from openprogram.runtime.jobs.runner import recovery
    from openprogram.state.store import session as session_package
    from openprogram.state.store.session.session_store import index

    swept: list[float] = []
    clock = [1000.0]
    store = type("Store", (), {"reconcile_index": lambda self: swept.append(clock[0])})()
    monkeypatch.setattr(session_package, "default_store", lambda: store)
    monkeypatch.setattr(recovery.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(index, "first_list_served", index.shared.threading.Event())
    served, unserved = recovery.RecoveryOperations(), recovery.RecoveryOperations()

    served._sweep_registry()
    assert swept == []
    index.first_list_served.set()
    for clock[0] in (1005.0, 1010.0, 1064.0, 1065.0):
        served._sweep_registry()
    assert swept == [1005.0, 1065.0]

    index.first_list_served.clear()
    swept.clear()
    for clock[0] in (2000.0, 2059.0, 2060.0):  # nobody opens the app
        unserved._sweep_registry()
    assert swept == [2060.0]
