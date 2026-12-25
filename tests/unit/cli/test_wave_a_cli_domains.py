"""Unit tests for Wave A CLI domains (projects, harnesses, models, scheduler) and core infra."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import patch


def _run_cli(argv: list[str], capsys):
    from openprogram.interfaces.cli import application as cli

    code = 0
    with patch.object(sys, "argv", ["openprogram", *argv]):
        try:
            cli.main()
        except SystemExit as exc:
            code = int(exc.code) if exc.code is not None else 0
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_looks_like_tui_invocation_positive_detection():
    from openprogram.interfaces.cli.application import _looks_like_tui_invocation

    assert _looks_like_tui_invocation([]) is True
    assert _looks_like_tui_invocation(["tui"]) is True
    assert _looks_like_tui_invocation(["chat"]) is True
    assert _looks_like_tui_invocation(["--resume", "local_abc"]) is True
    assert _looks_like_tui_invocation(["--profile", "projects", "chat"]) is True
    assert _looks_like_tui_invocation(["--print", "hello"]) is False
    assert _looks_like_tui_invocation(["projects", "list"]) is False
    assert _looks_like_tui_invocation(["harnesses", "list"]) is False
    assert _looks_like_tui_invocation(["models", "list"]) is False
    assert _looks_like_tui_invocation(["scheduler", "list"]) is False
    assert _looks_like_tui_invocation(["future-command", "sub"]) is False


def test_cli_projects_crud_and_settings(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    from openprogram.state.store.project import project_store as ps

    ps.clear_project_settings_cache()
    proj_dir = tmp_path / "workspace-alpha"
    proj_dir.mkdir()

    code, out, _ = _run_cli(["projects", "add", str(proj_dir), "--name", "Alpha", "--json"], capsys)
    assert code == 0
    created = json.loads(out)
    pid = created["id"]
    assert created["name"] == "Alpha"

    code, out, _ = _run_cli(["projects", "list", "--json"], capsys)
    assert code == 0
    listed = json.loads(out)["projects"]
    assert any(p["id"] == pid for p in listed)

    code, out, _ = _run_cli(["projects", "update", pid, "--name", "Alpha 2", "--description", "Demo", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["name"] == "Alpha 2"

    code, out, _ = _run_cli(
        ["projects", "settings", pid, "--set", "permission_mode=bypass", "--set", "sandbox_enabled=false", "--json"],
        capsys,
    )
    assert code == 0
    settings_payload = json.loads(out)["settings"]
    assert settings_payload["permission_mode"] == "bypass"
    assert settings_payload["sandbox_enabled"] is False

    code, out, _ = _run_cli(["projects", "hide", pid, "--json"], capsys)
    assert code == 0 and json.loads(out)["hidden"] is True
    code, out, _ = _run_cli(["projects", "list", "--json"], capsys)
    assert all(p["id"] != pid for p in json.loads(out)["projects"])
    code, out, _ = _run_cli(["projects", "restore", pid, "--json"], capsys)
    assert code == 0 and json.loads(out)["hidden"] is False

    code, out, _ = _run_cli(["projects", "show", pid, "--json"], capsys)
    assert code == 0
    assert json.loads(out)["settings"]["permission_mode"] == "bypass"


def test_cli_harnesses_commands(monkeypatch, capsys):
    from openprogram.runtime.harnesses import models as hm

    sample = {
        "id": "antigravity",
        "provider": "antigravity-harness",
        "label": "Antigravity",
        "installed": True,
        "version": "1.2.3",
        "signedIn": True,
        "permissionPreset": "turbo",
        "models": [{"id": "flash", "label": "Gemini Flash", "default": True, "efforts": ["low", "high"]}],
        "agents": [],
    }
    monkeypatch.setattr(hm, "list_harnesses", lambda refresh=False, machine=None: [sample])
    monkeypatch.setattr(hm, "read_harness", lambda hid, refresh=False, machine=None: sample)
    monkeypatch.setattr(hm, "update_harness", lambda hid: {"ok": True, "harness": sample})

    code, out, _ = _run_cli(["harnesses", "list", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["harnesses"][0]["id"] == "antigravity"

    code, out, _ = _run_cli(["harnesses", "show", "antigravity", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["permissionPreset"] == "turbo"

    code, out, _ = _run_cli(["harnesses", "models", "antigravity", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["models"][0]["id"] == "flash"

    code, out, _ = _run_cli(["harnesses", "update", "antigravity", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["ok"] is True

    code, out, _ = _run_cli(["harnesses", "show", "nonexistent", "--json"], capsys)
    assert code == 1
    assert "error" in json.loads(out)


def test_cli_models_commands(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    from openprogram.models import listing

    monkeypatch.setattr(
        listing,
        "list_enabled_models",
        lambda: [{"provider": "openai", "id": "gpt-5.4", "name": "GPT-5.4", "context_window": 128000}],
    )
    monkeypatch.setattr(
        listing,
        "toggle_model",
        lambda p, m, en: {"provider": p, "model": m, "enabled": en},
    )
    monkeypatch.setattr(listing, "fetch_models_remote", lambda p: {"models": [{"id": "gpt-5.4"}]})
    monkeypatch.setattr(listing, "test_provider", lambda p, model=None: {"ok": True, "provider": p})

    code, out, _ = _run_cli(["models", "list", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["models"][0]["id"] == "gpt-5.4"

    code, out, _ = _run_cli(["models", "enable", "openai", "gpt-5.4", "--json"], capsys)
    assert code == 0 and json.loads(out)["enabled"] is True

    code, out, _ = _run_cli(["models", "disable", "openai", "gpt-5.4", "--json"], capsys)
    assert code == 0 and json.loads(out)["enabled"] is False

    code, out, _ = _run_cli(["models", "default", "openai/gpt-5.4", "--json"], capsys)
    assert code == 0 and json.loads(out) == {"provider": "openai", "model": "gpt-5.4"}

    code, out, _ = _run_cli(["models", "default", "--json"], capsys)
    assert code == 0 and json.loads(out) == {"provider": "openai", "model": "gpt-5.4"}

    code, out, _ = _run_cli(["models", "default", "--clear", "--json"], capsys)
    assert code == 0 and json.loads(out) == {"provider": None, "model": None}


def test_cli_scheduler_crud(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))

    code, out, _ = _run_cli(
        [
            "scheduler", "add",
            "--title", "Hourly check",
            "--type", "recurring",
            "--cron", "0 * * * *",
            "--command", "echo ok",
            "--json",
        ],
        capsys,
    )
    assert code == 0
    created = json.loads(out)
    tid = created["id"]
    assert created["enabled"] is True

    code, out, _ = _run_cli(["scheduler", "list", "--json"], capsys)
    assert code == 0
    assert any(t["id"] == tid for t in json.loads(out)["tasks"])

    code, out, _ = _run_cli(["scheduler", "update", tid, "--title", "Hourly check v2", "--json"], capsys)
    assert code == 0
    assert json.loads(out)["title"] == "Hourly check v2"

    code, out, _ = _run_cli(["scheduler", "disable", tid, "--json"], capsys)
    assert code == 0 and json.loads(out)["enabled"] is False

    code, out, _ = _run_cli(["scheduler", "enable", tid, "--json"], capsys)
    assert code == 0 and json.loads(out)["enabled"] is True

    code, out, _ = _run_cli(["scheduler", "show", tid, "--json"], capsys)
    assert code == 0 and json.loads(out)["id"] == tid

    code, out, _ = _run_cli(["scheduler", "remove", tid, "--json"], capsys)
    assert code == 0 and json.loads(out)["deleted"] is True


def test_cli_completion_includes_wave_a_commands(capsys):
    code, out, _ = _run_cli(["completion", "zsh"], capsys)
    assert code == 0
    for verb in ("projects", "harnesses", "models", "scheduler"):
        assert verb in out


def test_cli_adds_changes_and_removes_an_acp_agent(monkeypatch, tmp_path: Path, capsys):
    from openprogram.runtime.harnesses.acp import agents, client

    monkeypatch.setenv("QWEN_KEY", "secret-value")
    code, out, _ = _run_cli(["harnesses", "add", "Qwen Code", '"C:\\a b\\qwen.exe" --acp', "--env", "QWEN_KEY", "--json"], capsys)
    assert code == 0 and "secret-value" not in out
    added = json.loads(out)
    assert added["id"] == "acp-qwen-code" and added["command"] == ["C:\\a b\\qwen.exe", "--acp"]
    try:
        assert dict(agents.find("acp-qwen-code").env) == {"QWEN_KEY": "secret-value"}
        code, out, _ = _run_cli(["harnesses", "add", "Qwen Code", "x", "--json"], capsys)
        assert code == 1 and "harnesses edit" in json.loads(out)["error"]
        code, out, _ = _run_cli(["harnesses", "add", "Other", "x", "--env", "NOT_SET_HERE", "--json"], capsys)
        assert code == 1 and "NOT_SET_HERE" in json.loads(out)["error"]

        code, out, _ = _run_cli(["harnesses", "edit", "acp-qwen-code", "--name", "Qwen", "--env", "MODE=fast", "--json"], capsys)
        assert code == 0 and json.loads(out)["name"] == "Qwen" and json.loads(out)["command"] == added["command"]
        assert dict(agents.find("acp-qwen-code").env) == {"QWEN_KEY": "secret-value", "MODE": "fast"}
        code, out, _ = _run_cli(["harnesses", "edit", "acp-qwen-code", "--unset", "MODE", "--json"], capsys)
        assert json.loads(out)["env"] == ["QWEN_KEY"]

        client.note_status("acp-qwen-code", state="unauthenticated", lists=False,
                           sign_in={"command": "qwen login", "then": "", "args": ["login"]})
        monkeypatch.setattr(client, "binary_path", lambda _agent: "qwen")
        code, out, _ = _run_cli(["harnesses", "show", "acp-qwen-code"], capsys)
        assert "Signed in:  no" in out and "qwen login" in out
    finally:
        code, out, _ = _run_cli(["harnesses", "remove", "acp-qwen-code"], capsys)
    assert code == 0 and agents.find("acp-qwen-code") is None and client.saved_status("acp-qwen-code") == {}
    assert _run_cli(["harnesses", "remove", "codex", "--json"], capsys)[0] == 1


def test_cli_changes_an_acp_agent_through_the_running_worker(monkeypatch, capsys):
    """The Worker makes the change, so that its open windows show it at once."""
    from openprogram.interfaces.cli.commands.conversations import sessions
    from openprogram.interfaces.server.routes.execution import harnesses as route
    from openprogram.runtime.harnesses.acp import agents, client
    asked = []

    def http(_endpoint, method, path, body=None, **_):
        asked.append((method, path))
        agent_id = path.removeprefix("/api/harnesses/acp-agents").strip("/")
        return (route.add_agent(body) if method == "POST" else
                route.update_agent(agent_id, body) if method == "PUT" else route.remove_agent(agent_id))

    monkeypatch.setattr(client, "check_later", lambda _agent_id: None)
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: object())
    monkeypatch.setattr(sessions, "_worker_http", http)
    try:
        code, out, _ = _run_cli(["harnesses", "add", "通义", "no-such-qwen --acp", "--env", "KEY=secret-value"], capsys)
        assert code == 0 and "Added 通义" in out and "was not found" in out and "secret-value" not in out
        code, _, err = _run_cli(["harnesses", "add", "通义", "x"], capsys)
        assert code == 1 and "already there" in err
        # An agent is named by its name as well as by its ID.
        assert _run_cli(["harnesses", "edit", "通义", "--name", "Qwen"], capsys)[0] == 0
        [agent] = agents.custom_agents().values()
        assert agent.label == "Qwen" and dict(agent.env) == {"KEY": "secret-value"}
        code, _, err = _run_cli(["harnesses", "check", "qwen"], capsys)
        assert code == 1 and "`no-such-qwen`, was not found" in err
    finally:
        assert _run_cli(["harnesses", "remove", "Qwen"], capsys)[0] == 0
    assert not agents.custom_agents()
    assert [method for method, _ in asked] == ["POST", "POST", "PUT", "DELETE"]
