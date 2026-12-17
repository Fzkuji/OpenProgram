"""The settings route treats Codex App and CLI as independent clients."""
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_codex_rows_use_client_values_without_changing_conversation_defaults(monkeypatch):
    from openprogram.interfaces.server.routes.settings import harness_models
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import engine
    from openprogram.state import settings

    clients = {name: SimpleNamespace(id=name, name=name, harness=False, fields=[], link=None,
                                      switch=False, gateway=True, installed=lambda: False)
               for name in ("codex", "codex_cli")}
    state = {name: {"model": "", "applied": False} for name in clients}
    actions = []

    def status(name):
        current = state[name]
        return {"id": name, "label": name, "icon": "openai", "harness": False,
                "fields": [], "values": {"model": current["model"]},
                "config": {"applied": current["applied"], "drift": [], "error": None}}

    def connect(name, values, **_kwargs):
        actions.append((name, values["model"]))
        state[name] = {"model": values["model"], "applied": True}

    def disconnect(name, **_kwargs):
        actions.append((name, ""))
        state[name] = {"model": "", "applied": False}

    monkeypatch.setattr(harness_models, "_agents", lambda: list(clients.values()))
    monkeypatch.setattr(harness_models, "_listed", lambda _agent: True)
    monkeypatch.setattr(agents, "find", lambda name: clients.get(name))
    monkeypatch.setattr(engine, "status", status)
    monkeypatch.setattr(engine, "connect", connect)
    monkeypatch.setattr(engine, "disconnect", disconnect)
    monkeypatch.setattr(settings, "set_setting", lambda *_args: (_ for _ in ()).throw(AssertionError("conversation default changed")))
    app = FastAPI()
    harness_models.register(app)
    client = TestClient(app)

    assert client.put("/api/harnesses/models", json={"harness": "codex", "model": "p/app"}).status_code == 200
    assert client.put("/api/harnesses/models", json={"harness": "codex_cli", "model": "p/cli"}).status_code == 200
    rows = {row["id"]: row for row in client.get("/api/harnesses/models").json()["harnesses"]}
    assert (rows["codex"]["model"], rows["codex_cli"]["model"]) == ("p/app", "p/cli")
    assert client.put("/api/harnesses/models", json={"harness": "codex", "model": ""}).status_code == 200
    assert state["codex_cli"] == {"model": "p/cli", "applied": True}
    assert actions == [("codex", "p/app"), ("codex_cli", "p/cli"), ("codex", "")]


def test_registry_exposes_codex_clients_independent_of_conversation_settings():
    from openprogram.models.gateway.agents import find

    app, cli = find("codex"), find("codex_cli")
    assert app is not None and cli is not None
    assert app.name == "Codex App" and cli.name == "Codex CLI"
    assert not app.harness and not cli.harness
    assert "scope" not in {field.key for field in app.fields}


def test_claude_code_settings_api_edits_client_not_conversation_default(monkeypatch):
    from openprogram.interfaces.server.routes.settings import harness_models
    from openprogram.models.gateway.agents import cli_follow, engine, find
    from openprogram.state import settings

    agent = find("claude_code")
    assert agent is not None
    state = {"model": "client/old"}
    monkeypatch.setattr(harness_models, "_agents", lambda: [agent])
    monkeypatch.setattr(harness_models, "_listed", lambda _agent: True)
    monkeypatch.setattr(engine, "status", lambda _id: {
        "id": "claude_code", "label": "Claude Code", "harness": True,
        "values": dict(state), "config": {"applied": True, "drift": [], "error": None},
    })
    monkeypatch.setattr(engine, "connect", lambda _id, values, **_kwargs: state.update(model=values["model"]))
    monkeypatch.setattr(cli_follow, "row_fields", lambda _id: {})
    monkeypatch.setattr(cli_follow, "sync_source", lambda _id: None)
    monkeypatch.setattr(settings, "set_setting", lambda *_args: (_ for _ in ()).throw(AssertionError("conversation default changed")))
    app = FastAPI()
    harness_models.register(app)
    client = TestClient(app)

    row = client.get("/api/harnesses/models").json()["harnesses"][0]
    assert row["harness"] is False and row["model"] == "client/old"
    response = client.put("/api/harnesses/models", json={"harness": "claude_code", "model": "client/new"})
    assert response.status_code == 200 and response.json()["model"] == "client/new"
