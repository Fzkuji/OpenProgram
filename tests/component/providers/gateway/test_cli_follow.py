import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture
def follow(monkeypatch):
    from openprogram.models.gateway.agents import cli_follow, engine, lifecycle

    flags = {"codex": False, "claude_desktop": False, "antigravity": False}
    backups = {}
    state = {
        "codex": {"model": "provider/independent", "applied": True, "values": {"model": "provider/independent", "effort": "high"}},
        "codex_cli": {"model": "provider/cli", "applied": True, "values": {"model": "provider/cli"}},
    }
    actions = []

    def status(name):
        row = state[name]
        return {"id": name, "label": name, "values": dict(row["values"]),
                "config": {"applied": row["applied"], "error": None}}

    def connect(name, values, **_kwargs):
        actions.append(("connect", name, dict(values)))
        state[name] = {"model": values.get("model", ""), "applied": True, "values": dict(values)}

    def disconnect(name):
        actions.append(("disconnect", name))
        state[name] = {"model": "", "applied": False, "values": {"model": "native/default", "effort": "high"}}

    monkeypatch.setattr(cli_follow, "_available", lambda _source: True)
    monkeypatch.setattr(cli_follow, "_backup", lambda desktop: backups.get(desktop))
    monkeypatch.setattr(cli_follow, "_save_backup", lambda desktop, value: backups.__setitem__(desktop, value) if value else backups.pop(desktop, None))
    monkeypatch.setattr(cli_follow, "_setting", lambda desktop: flags[desktop])
    monkeypatch.setattr(cli_follow, "_set_setting", lambda desktop, enabled: flags.__setitem__(desktop, enabled))
    monkeypatch.setattr(engine, "status", status)
    monkeypatch.setattr(engine, "connect", connect)
    monkeypatch.setattr(engine, "disconnect", disconnect)
    monkeypatch.setattr(lifecycle, "options_for", lambda _name: {})
    monkeypatch.setattr(cli_follow, "_source_model", lambda source, **_kwargs: state[source]["model"] if state[source]["applied"] else "")
    return cli_follow, state, flags, backups, actions


def test_follow_replaces_only_model_and_unlink_restores_prior_gateway_model(follow):
    cli_follow, state, flags, backups, actions = follow

    cli_follow.set_follow("codex", True)
    assert flags["codex"] is True
    assert backups["codex"] == {
        "source": "openprogram", "model": "provider/independent",
        "values": {"model": "provider/independent", "effort": "high"},
    }
    assert state["codex"]["values"] == {"model": "provider/cli", "effort": "high"}

    cli_follow.set_follow("codex", False)
    assert flags["codex"] is False
    assert "codex" not in backups
    assert state["codex"]["values"] == {"model": "provider/independent", "effort": "high"}
    assert [action[0] for action in actions] == ["connect", "connect"]


def test_disabling_an_already_off_follow_does_not_disconnect_independent_setup(follow):
    cli_follow, state, _flags, backups, actions = follow
    cli_follow.set_follow("codex", False)
    assert state["codex"]["values"]["model"] == "provider/independent"
    assert not backups
    assert not actions


def test_native_source_is_idempotent_and_keeps_independent_advanced_values(follow, monkeypatch):
    cli_follow, state, flags, backups, actions = follow
    state["codex_cli"].update(model="", applied=False)
    state["codex"].update(model="", applied=False, values={"model": "native/default", "effort": "high"})
    flags["codex"] = True
    backups["codex"] = {"source": "native"}

    cli_follow.reconcile()
    cli_follow.reconcile()
    assert not actions
    assert state["codex"]["values"]["effort"] == "high"


def test_switching_followed_cli_back_to_native_and_unlink_restores_native_desktop(follow, monkeypatch):
    cli_follow, state, flags, backups, actions = follow
    state["codex"].update(model="native/default", applied=False,
                           values={"model": "native/default", "effort": "high"})
    state["codex_cli"].update(model="provider/cli", applied=True)
    from openprogram.models.gateway.agents import engine

    def restore_native(name):
        actions.append(("disconnect", name))
        state[name] = {"model": "native/default", "applied": False,
                       "values": {"model": "native/default", "effort": "high"}}

    monkeypatch.setattr(engine, "disconnect", restore_native)

    cli_follow.set_follow("codex", True)
    assert state["codex"]["model"] == "provider/cli"
    state["codex_cli"].update(model="", applied=False)
    cli_follow.sync_source("codex_cli")
    assert state["codex"]["applied"] is False
    assert flags["codex"] is True
    assert backups["codex"]["source"] == "native"

    cli_follow.set_follow("codex", False)
    assert flags["codex"] is False
    assert "codex" not in backups
    assert state["codex"]["model"] == "native/default"
    assert state["codex"]["values"]["effort"] == "high"
    assert [action[0] for action in actions] == ["connect", "disconnect"]


def test_failed_enable_clears_new_backup_and_flag(follow, monkeypatch):
    cli_follow, _state, flags, backups, _actions = follow
    monkeypatch.setattr(cli_follow, "_source_model", lambda *_args, **_kwargs: (_ for _ in ()).throw(ValueError("unsupported CLI source")))
    with pytest.raises(ValueError, match="unsupported CLI source"):
        cli_follow.set_follow("codex", True)
    assert flags["codex"] is False
    assert "codex" not in backups


def test_enabled_follow_remains_unlinkable_when_cli_disappears(follow, monkeypatch):
    cli_follow, _state, flags, _backups, _actions = follow
    flags["codex"] = True
    monkeypatch.setattr(cli_follow, "_available", lambda _source: False)
    row = cli_follow.row_fields("codex")
    assert row["follow_cli_enabled"] is True
    assert row["follow_cli_source"] == "codex_cli"
    assert "not installed" in row["follow_cli_error"]


def test_settings_route_persists_follow_and_tracks_later_cli_model_changes(monkeypatch):
    from openprogram.interfaces.server.routes.settings import harness_models
    from openprogram.models.gateway import agents
    from openprogram.models.gateway.agents import cli_follow, engine, lifecycle
    from openprogram.state import settings

    app_agent = SimpleNamespace(id="codex", name="Codex App", icon="openai", kind="app", harness=False,
                                fields=[], link=None, switch=False, gateway=True)
    cli_agent = SimpleNamespace(id="codex_cli", name="Codex CLI", icon="openai", kind="cli", harness=False,
                                fields=[], link=None, switch=False, gateway=True)
    clients = {agent.id: agent for agent in (app_agent, cli_agent)}
    state = {"codex": {"model": "provider/own", "applied": True},
             "codex_cli": {"model": "provider/cli", "applied": True}}
    flags = {"codex": False}
    backups = {}

    def status(name):
        row = state[name]
        return {"id": name, "label": clients[name].name, "icon": "openai", "harness": False,
                "fields": [], "values": {"model": row["model"], "effort": "high"},
                "config": {"applied": row["applied"], "drift": [], "error": None}}

    def connect(name, values, **_kwargs):
        state[name] = {"model": values["model"], "applied": True}

    def disconnect(name):
        state[name] = {"model": "native/default", "applied": False}

    def setting_value(key):
        return flags.get(key.rsplit(".", 1)[0], False)

    def set_setting(key, value):
        flags[key.rsplit(".", 1)[0]] = value
        return {"applied": "live", "value": value}

    monkeypatch.setattr(harness_models, "_agents", lambda: list(clients.values()))
    monkeypatch.setattr(harness_models, "_listed", lambda _agent: True)
    monkeypatch.setattr(agents, "find", lambda name: clients.get(name))
    monkeypatch.setattr(engine, "status", status)
    monkeypatch.setattr(engine, "connect", connect)
    monkeypatch.setattr(engine, "disconnect", disconnect)
    monkeypatch.setattr(lifecycle, "options_for", lambda _name: {})
    monkeypatch.setattr(cli_follow, "_available", lambda _source: True)
    monkeypatch.setattr(cli_follow, "_backup", lambda desktop: backups.get(desktop))
    monkeypatch.setattr(cli_follow, "_save_backup", lambda desktop, value: backups.__setitem__(desktop, value) if value else backups.pop(desktop, None))
    monkeypatch.setattr(cli_follow, "_setting", lambda desktop: flags.get(f"harnesses.{desktop}", False))
    monkeypatch.setattr(cli_follow, "_set_setting", lambda desktop, enabled: flags.__setitem__(f"harnesses.{desktop}", enabled))
    monkeypatch.setattr(cli_follow, "_source_model", lambda source, **_kwargs: state[source]["model"])
    monkeypatch.setattr(settings, "setting_value", setting_value)
    monkeypatch.setattr(settings, "set_setting", set_setting)

    app = FastAPI()
    harness_models.register(app)
    client = TestClient(app)

    listed = {row["id"]: row for row in client.get("/api/harnesses/models").json()["harnesses"]}
    assert listed["codex"]["follow_cli_enabled"] is False
    assert listed["codex"]["follow_cli_source"] == "codex_cli"

    enabled = client.put("/api/harnesses/models", json={"harness": "codex", "follow_cli_enabled": True})
    assert enabled.status_code == 200
    assert enabled.json()["follow_cli_enabled"] is True
    assert state["codex"]["model"] == "provider/cli"

    assert client.put("/api/harnesses/models", json={"harness": "codex_cli", "model": "provider/next"}).status_code == 200
    assert state["codex"]["model"] == "provider/next"

    unlinked = client.put("/api/harnesses/models", json={"harness": "codex", "follow_cli_enabled": False})
    assert unlinked.status_code == 200
    assert unlinked.json()["follow_cli_enabled"] is False
    assert state["codex"]["model"] == "provider/own"


@pytest.fixture
def agy_command(agent_home, monkeypatch):
    """Where agy's command goes, in a home that has none."""
    from openprogram.models.gateway.agents import antigravity, base, shellfn

    folder = agent_home / ".local" / "bin"
    folder.mkdir(parents=True)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(base, "_tool_dirs", lambda: [folder])
    monkeypatch.setattr(shellfn, "shell_profiles",
                        lambda: [shellfn.Profile("posix", agent_home / ".zshrc", True)])
    monkeypatch.setattr(antigravity, "admin_path", lambda: agent_home / "no-admin.json")
    monkeypatch.delenv("AGY_LLM_GATEWAY_URL", raising=False)
    return folder / ("agy.cmd" if sys.platform == "win32" else "agy")


def test_antigravity_follows_agy_while_its_command_is_here(agent_home, agy_command):
    """The settings page's own requests, with no part of the follow stubbed."""
    from openprogram.interfaces.server.routes.settings import harness_models
    from openprogram.models.gateway.agents import engine

    app = FastAPI()
    harness_models.register(app)
    client = TestClient(app)

    def put(**body):
        response = client.put("/api/harnesses/models", json=body)
        row = response.json()
        return response.status_code, row, {key: row[key] for key in row if key.startswith("follow_cli")}

    def desktop_model():
        return engine.status("antigravity")["values"].get("model")

    # A removed agy leaves its settings folder behind: no CLI to follow.
    settings = agent_home / ".gemini" / "antigravity-cli" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{}")
    code, row, offered = put(harness="antigravity", follow_cli_enabled=True)
    assert (code, row["error"], offered) == (409, "agy is not installed", {})

    agy_command.write_text("#!/bin/sh\n")
    agy_command.chmod(0o755)
    code, _row, offered = put(harness="antigravity", follow_cli_enabled=True)
    assert (code, offered) == (200, {"follow_cli_enabled": True, "follow_cli_source": "agy"})
    assert desktop_model() is None  # agy is on Google's own models
    assert put(harness="agy", model="openai/gpt-5")[0] == 200
    assert desktop_model() == "openai/gpt-5"

    code, _row, offered = put(harness="antigravity", follow_cli_enabled=False)
    assert (code, offered) == (200, {"follow_cli_enabled": False, "follow_cli_source": "agy"})
    assert desktop_model() is None
