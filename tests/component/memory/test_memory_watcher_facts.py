"""The idle memory pass leaves out a conversation whose stored facts show no waiting turn."""
from __future__ import annotations

import atexit
import json
from types import SimpleNamespace

import pytest

SID = "idle"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A store, the Agent and settings its turns are written under, what was
    read from the logs, and how often the writer was given turns."""
    import openprogram.state.paths as paths
    from openprogram.runtime.agent_registry import manager
    from openprogram.runtime.context.session_database import SessionDB
    from openprogram.state.memory import session_watcher, set_backend, store, writing
    from openprogram.state.store.project import project_store
    from openprogram.state.store.session.files.session_log import SessionLog

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    settings: dict = {"memory": {}}
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: settings)
    db = SessionDB(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    scout = SimpleNamespace(id="scout", memory={"mode": "read_write", "read_spaces": ["self"], "write_space": "self"},
                            memory_policy_epoch=1, created_at=5.0)
    monkeypatch.setattr(manager, "get", lambda agent_id: scout if agent_id == "scout" else None)
    projects: dict = {}
    monkeypatch.setattr(project_store, "project_for_session", projects.get)
    written: list[str] = []
    monkeypatch.setattr(writing, "_counter", lambda: len)
    monkeypatch.setattr(writing, "write_session", lambda sid, _rows, **_kw: written.append(sid) and False)
    read: list[str] = []
    list_history = SessionLog.list_history
    monkeypatch.setattr(SessionLog, "list_history", lambda log: read.append(log.path.name) or list_history(log))
    store.ensure()
    set_backend(None)

    def scan() -> tuple[list[str], list[str]]:
        """(the conversations read, those the writer was given) by one pass."""
        db.release_idle(0)
        read.clear()
        written.clear()
        session_watcher._scan_locked(db, idle_minutes=0, inter_session_pause=0)
        return sorted(set(read)), sorted(set(written))

    yield SimpleNamespace(db=db, scout=scout, settings=settings, projects=projects, scan=scan,
                          repo=tmp_path / "repo", watcher=session_watcher)
    set_backend(None)
    db._flush_index()
    atexit.unregister(db._flush_index)


def _turns(env, *turns: dict, sid: str = SID) -> None:
    from openprogram.runtime.permissions.authority import local_owner_authority

    before = {}
    for place, fields in enumerate(turns):
        env.db.append_message(sid, {"id": f"m{place}", "role": "user", "content": "words", "timestamp": 100.0 + place,
                                    **local_owner_authority(), **before, **fields})
        before = {"predecessor": f"m{place}"}


def _marked(workspace: str) -> dict:
    from openprogram.state.memory.writing import WRITTEN_NODE_MARKER

    return {WRITTEN_NODE_MARKER: workspace}


def _personal() -> str:
    from openprogram.state.memory import store

    return store.workspace_id()


def _of(env) -> dict:
    """A turn of the Agent that keeps its own memory."""
    from openprogram.state.memory.policy import resolve

    return {"memory_policy": resolve("scout", env.scout).snapshot(), "agent_id": "scout"}


def _own_workspace(env) -> str:
    from openprogram.state.memory import store
    from openprogram.state.memory.policy import resolve, scope

    with scope(resolve("scout", env.scout)):
        store.ensure()
        return store.workspace_id()


def _in_a_project(env, **layers) -> None:
    env.repo.mkdir()
    env.settings["memory"]["layers"] = layers
    env.projects[SID] = SimpleNamespace(id="p1", path=str(env.repo), is_default=False)


#: What the conversation holds → whether the writer has a turn to write in it.
KINDS = {
    "written": (lambda env: _turns(env, _marked(_personal()), _marked(_personal())), False),
    "one left": (lambda env: _turns(env, _marked(_personal()), {}), True),
    "written by another memory": (lambda env: _turns(env, _marked("w-00000009")), True),
    "nothing said": (lambda env: _turns(env, {"content": "  "}, {"display": "runtime"}), False),
    "a scheduled run": (lambda env: _turns(env, {"source": "scheduler"}), False),
    "imported": (lambda env: _turns(env, {"source": "import"}), False),
    "imported, asked for": (lambda env: (
        env.settings["memory"].update(writer={"imported_sessions": True}), _turns(env, {"source": "import"})), True),
    # Outside its execution the count of these is zero; the pass writes them all the same.
    "an Agent's own memory": (lambda env: _turns(env, _of(env)), True),
    "an Agent's own memory, written": (lambda env: _turns(env, {**_of(env), **_marked(_own_workspace(env))}), False),
    "an Agent's own memory, written in the personal one": (
        lambda env: _turns(env, {**_of(env), **_marked(_personal())}), True),
    "an Agent whose memory was turned off": (lambda env: (_turns(env, _of(env)), env.scout.memory.update(mode="off")), False),
    "a project, written in the personal memory": (
        lambda env: (_in_a_project(env, project=True, project_writes=True), _turns(env, _marked(_personal()))), False),
    "a project": (lambda env: (_in_a_project(env, project=True, project_writes=True), _turns(env, {})), True),
}


@pytest.mark.parametrize("kind", KINDS)
def test_a_conversation_is_read_when_the_writer_has_a_turn_to_write(env, kind):
    build, waits = KINDS[kind]
    build(env)
    # Without its facts the conversation is read, and the writer decides.
    assert env.scan() == ([SID], [SID] if waits else [])
    env.db.conversation_facts(SID)
    env.watcher._save_processed({})
    assert env.scan() == (([SID], [SID]) if waits else ([], []))
    # Either way the pass has dealt with it.
    assert env.watcher._load_processed() == {SID: env.db.listed_session(SID)["updated_at"]}
    assert env.scan() == ([], [])


def test_a_conversation_whose_facts_do_not_hold_is_read(env):
    _turns(env, _marked(_personal()))
    env.db.conversation_facts(SID)
    env.db.append_message(SID, {"id": "late", "role": "user", "content": "one more", "predecessor": "m0",
                                "timestamp": 200.0})
    assert env.scan() == ([SID], [SID])


def test_given_up_does_not_mean_written(env):
    """``processed`` is also set after a refusal, so a turn still waits."""
    from openprogram.state.memory.runtime import writer_status

    _turns(env, {})
    env.db.conversation_facts(SID)
    assert env.scan() == ([SID], [SID])
    assert SID in env.watcher._load_processed()
    assert writer_status.pending_turn_count(env.watcher.store.root(), session_store=env.db) == (1, 0)


def test_a_retry_with_nothing_left_is_dropped(env):
    _turns(env, _marked(_personal()))
    env.db.conversation_facts(SID)
    state = env.watcher.load_state()
    state["sessions"][SID] = {"updated_at": 1.0, "attempts": 1, "next_at": 0.0}
    env.watcher._save_state(state)
    assert env.scan() == ([], [])
    kept = json.loads(env.watcher._state_path().read_text(encoding="utf-8"))
    assert kept["sessions"] == {} and SID in kept["processed"]


def test_a_skip_that_cannot_be_saved_does_not_fail_the_pass(env, monkeypatch):
    _turns(env, _marked(_personal()))
    env.db.conversation_facts(SID)

    def full(_state):
        raise OSError("disk full")

    with monkeypatch.context() as broken:
        broken.setattr(env.watcher, "_save_state", full)
        assert env.scan() == ([], [])
    assert env.watcher._load_processed() == {}
    assert env.scan() == ([], [])
    assert SID in env.watcher._load_processed()


def test_another_memory_system_is_given_every_conversation(env):
    from openprogram.state.memory import MemoryBackend, set_backend

    given = []

    class Elsewhere(MemoryBackend):
        name = "elsewhere"

        def write(self, messages=None, *, session_id="", force=False):
            given.append(session_id)

    _turns(env, _marked(_personal()))
    env.db.conversation_facts(SID)
    set_backend(Elsewhere())
    assert env.scan()[0] == [SID] and given == [SID]
