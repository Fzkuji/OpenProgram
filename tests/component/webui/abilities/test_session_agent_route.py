"""Switching the Agent of an existing conversation from the composer."""
import threading
from types import SimpleNamespace

from fastapi import FastAPI
from tests.support.owner_client import owner_client

from openprogram.runtime.conversation.always_on import runtime, store
from openprogram.runtime.agent_registry import manager


def _client(tmp_path, monkeypatch, *, running=False, initial_agent="main", runtime_obj=None):
    from openprogram.interfaces.server import server as _s
    from openprogram.interfaces.server.routes.execution import session_agent

    tmp_path.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(manager, "_state_root", lambda: tmp_path)
    manager.create("main", name="Default Agent", make_default=True)
    manager.create("coder", name="Code Agent", provider="openai", model_id="gpt-5")
    manager.create("watcher", name="Docs Watcher", provider="anthropic", model_id="claude-opus-5-5")
    manager.update("watcher", {"always_on": {"enabled": True, "wake_minutes": 30}})
    manager.create("butler2", name="Ops Butler", provider="openai", model_id="gpt-5")
    manager.update("butler2", {"always_on": {"enabled": True, "wake_minutes": 15}})

    class Db:
        sessions = {"c1": {"id": "c1", "agent_id": initial_agent, "source": "", "archived": False}}

        def is_created(self, sid):
            return sid in self.sessions

        def get_session(self, sid):
            return self.sessions.get(sid)

        def update_session(self, sid, **fields):
            self.sessions[sid].update(fields)

        def update_branch_config(self, sid, branch_id, values, **_guards):
            self.sessions[sid].update(values)
            return dict(self.sessions[sid])

        def _session_dir(self, sid):
            folder = tmp_path / "sessions" / sid
            folder.mkdir(parents=True, exist_ok=True)
            return folder

        def state_file(self, sid, name):
            return self._session_dir(sid) / name

    db = Db()
    pins, frames = [], []
    live = {"c1": {"id": "c1", "agent_id": initial_agent, "runtime": runtime_obj}}
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(runtime, "_db", lambda: db)
    monkeypatch.setattr(runtime, "_broadcast", lambda frame: frames.append(frame))
    monkeypatch.setattr("openprogram.runtime.conversation.session_settings.session_model.write_session_chat_model",
                        lambda sid, provider, model: pins.append((sid, provider, model)))
    monkeypatch.setattr(_s, "_sessions", live, raising=False)
    monkeypatch.setattr(_s, "_sessions_lock", threading.Lock(), raising=False)
    monkeypatch.setattr(_s, "_is_run_active", lambda sid: running, raising=False)
    monkeypatch.setattr(_s, "_is_selected_run_active", lambda sid: running, raising=False)
    monkeypatch.setattr(
        _s,
        "reserve_branches_operation",
        lambda sid, branches, mode, owner: (
            ({"error": "A turn is running on this branch.", "code": "turn_running"}, [])
            if running
            else (None, ["tok"])
        ),
        raising=False,
    )
    monkeypatch.setattr(_s, "release_branches_operation", lambda sid, owners: None, raising=False)
    monkeypatch.setattr(_s, "_broadcast", lambda msg: frames.append(msg), raising=False)
    monkeypatch.setattr(_s, "_get_provider_info", lambda sid: {}, raising=False)
    monkeypatch.setattr(session_agent, "emit_ws_frame", lambda frame: frames.append(frame))
    app = FastAPI()
    session_agent.register(app)
    return owner_client(app), db, live, pins, frames


def test_switching_is_blocked_while_running_and_allowed_when_idle(tmp_path, monkeypatch) -> None:
    closed = []
    live_rt = SimpleNamespace(close=lambda: closed.append("closed"))
    client_running, db_running, live_running, _pins, _frames = _client(
        tmp_path / "running", monkeypatch, running=True, runtime_obj=live_rt
    )
    resp_running = client_running.post("/api/sessions/c1/agent", json={"agent_id": "coder"})
    assert resp_running.status_code == 409
    assert db_running.sessions["c1"]["agent_id"] == "main"
    assert live_running["c1"]["agent_id"] == "main"
    assert closed == []

    client_idle, db_idle, live_idle, _pins2, frames2 = _client(
        tmp_path / "idle", monkeypatch, running=False, runtime_obj=live_rt
    )
    resp_idle = client_idle.post("/api/sessions/c1/agent", json={"agent_id": "coder"})
    assert resp_idle.status_code == 200
    assert resp_idle.json()["model"] == {"provider": "openai", "id": "gpt-5"}
    assert db_idle.sessions["c1"]["agent_id"] == "coder"
    assert live_idle["c1"]["agent_id"] == "coder"
    assert live_idle["c1"]["provider_name"] is None
    assert db_idle.sessions["c1"]["provider_override"] is None
    assert db_idle.sessions["c1"]["model_override"] is None
    assert closed == ["closed"]
    assert any('"agent_id": "coder"' in frame for frame in frames2 if isinstance(frame, str))


def test_always_on_agents_switch_within_always_on_mode(tmp_path, monkeypatch) -> None:
    client, db, live, _pins, frames = _client(tmp_path, monkeypatch, initial_agent="watcher")
    response = client.post("/api/sessions/c1/agent", json={"agent_id": "butler2"})
    assert response.status_code == 200
    assert response.json()["model"] == {"provider": "openai", "id": "gpt-5"}
    assert db.sessions["c1"]["agent_id"] == "butler2"
    assert live["c1"]["agent_id"] == "butler2"
    state = store.load_state("c1")
    assert state["next_wake_at"] - state["joined_at"] == 15 * 60
    assert any('"agent_id": "butler2"' in frame for frame in frames if isinstance(frame, str))


def test_switching_across_always_on_and_chat_modes_is_rejected(tmp_path, monkeypatch) -> None:
    # Regular Chat -> Always-on is rejected
    client1, db1, *_ = _client(tmp_path / "chat_to_live", monkeypatch, initial_agent="main")
    resp1 = client1.post("/api/sessions/c1/agent", json={"agent_id": "watcher"})
    assert resp1.status_code == 409
    assert resp1.json()["error"] == "always_on_mode_mismatch"
    assert db1.sessions["c1"]["agent_id"] == "main"

    # Always-on -> Regular Chat is rejected
    client2, db2, *_ = _client(tmp_path / "live_to_chat", monkeypatch, initial_agent="watcher")
    resp2 = client2.post("/api/sessions/c1/agent", json={"agent_id": "coder"})
    assert resp2.status_code == 409
    assert resp2.json()["error"] == "always_on_mode_mismatch"
    assert db2.sessions["c1"]["agent_id"] == "watcher"


def test_unknown_agent_or_conversation(tmp_path, monkeypatch) -> None:
    client, *_ = _client(tmp_path, monkeypatch)
    assert client.post("/api/sessions/c1/agent", json={"agent_id": "nope"}).status_code == 404
    assert client.post("/api/sessions/c9/agent", json={"agent_id": "main"}).status_code == 404
    assert client.post("/api/sessions/c1/agent", json={}).status_code == 400


def test_trial_agent_binding_cannot_switch(tmp_path, monkeypatch):
    client, db, live, *_ = _client(tmp_path, monkeypatch)
    db.sessions["c1"]["agent_trial"] = True
    response = client.post("/api/sessions/c1/agent", json={"agent_id": "coder"})
    assert response.status_code == 409
    assert db.sessions["c1"]["agent_id"] == "main"
    assert live["c1"]["agent_id"] == "main"
