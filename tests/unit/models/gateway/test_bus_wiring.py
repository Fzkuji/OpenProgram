"""Unit tests for standalone ``openprogram-sessions`` MCP wiring (``bus_wiring.py``) and CLI."""
from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.models.gateway import keys
from openprogram.models.gateway.agents import bus_wiring
from openprogram.models.gateway.edit import ConfigUnreadable

BASE_URL = "http://127.0.0.1:18100"
EXPECTED_HTTP_URL = "http://127.0.0.1:18100/gateway/mcp/openprogram/sessions"


@pytest.fixture(autouse=True)
def isolated_gateway_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state_dir = tmp_path / "openprogram_state"
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state_dir))
    return state_dir


def test_list_targets_clean_home_reports_all_six_disabled(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()

    rows = bus_wiring.list_bus_mcp_targets(BASE_URL, home=home)
    assert [r["agent_id"] for r in rows] == [
        "claude_code",
        "codex",
        "antigravity",
        "cursor",
        "gemini_cli",
        "claude_desktop",
    ]
    for row in rows:
        assert row["label"]
        assert row["config_path"].startswith(str(home))
        assert row["installed"] is False
        assert row["enabled"] is False
        assert row["error"] == ""


def test_install_and_uninstall_all_six_formats_preserve_existing_configs_and_never_touch_gateway(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    (home / ".claude").mkdir(parents=True)
    (home / ".codex").mkdir(parents=True)
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    (home / ".cursor").mkdir(parents=True)

    # Pre-seed every target with existing user settings, comments, sibling MCP servers,
    # and custom provider/gateway settings that MUST NEVER be mutated.
    claude_path = home / ".claude.json"
    claude_path.write_text(
        json.dumps(
            {
                "hasCompletedOnboarding": True,
                "env": {"ANTHROPIC_BASE_URL": "https://custom.anthropic.example"},
                "mcpServers": {
                    "github": {"type": "http", "url": "https://mcp.github.example"},
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    codex_path = home / ".codex" / "config.toml"
    codex_path.write_text(
        '# User Codex comment\n'
        'model = "gpt-5.4"\n'
        'model_provider = "my_custom_provider"\n'
        'openai_base_url = "https://custom.openai.example/v1"\n\n'
        '[mcp_servers.existing_tool]\n'
        'url = "https://existing.example/mcp"\n',
        encoding="utf-8",
    )

    agy_path = home / ".gemini" / "antigravity" / "mcp_config.json"
    agy_path.write_text(
        "// Antigravity JSONC comment\n"
        '{\n'
        '  "mcpServers": {\n'
        '    "local-sqlite": {\n'
        '      "command": "sqlite-mcp"\n'
        '    }\n'
        '  }\n'
        '}\n',
        encoding="utf-8",
    )

    cursor_path = home / ".cursor" / "mcp.json"
    cursor_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "linear": {"url": "https://mcp.linear.app/mcp"},
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    gemini_path = home / ".gemini" / "settings.json"
    gemini_path.write_text(
        json.dumps(
            {
                "security": {"auth": {"selectedType": "oauth-personal"}},
                "mcpServers": {
                    "legacy-sse": {"url": "https://sse.example/sse"},
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    desktop_row = bus_wiring.get_bus_mcp_target("claude_desktop", BASE_URL, home=home)
    desktop_path = Path(desktop_row["config_path"])
    desktop_path.parent.mkdir(parents=True, exist_ok=True)
    desktop_path.write_text(
        json.dumps(
            {
                "deploymentMode": "1p",
                "mcpServers": {
                    "filesystem": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-filesystem"]},
                },
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    # Install across all 6 targets (also exercising hyphenated aliases).
    for alias, canonical in (
        ("claude-code", "claude_code"),
        ("codex", "codex"),
        ("agy", "antigravity"),
        ("cursor-agent", "cursor"),
        ("gemini-cli", "gemini_cli"),
        ("claude-desktop", "claude_desktop"),
    ):
        status = bus_wiring.install_bus_mcp(alias, BASE_URL, home=home)
        assert status["agent_id"] == canonical
        assert status["installed"] is True
        assert status["enabled"] is True
        assert status["error"] == ""

    # 1. Verify Claude Code schema & preserved keys
    claude_doc = json.loads(claude_path.read_text(encoding="utf-8"))
    assert claude_doc["hasCompletedOnboarding"] is True
    assert claude_doc["env"]["ANTHROPIC_BASE_URL"] == "https://custom.anthropic.example"
    assert claude_doc["mcpServers"]["github"] == {"type": "http", "url": "https://mcp.github.example"}
    cc_entry = claude_doc["mcpServers"]["openprogram-sessions"]
    assert cc_entry["type"] == "http"
    assert cc_entry["url"] == EXPECTED_HTTP_URL
    cc_token = cc_entry["headers"]["Authorization"].removeprefix("Bearer ")
    assert keys.verify_gateway_key(cc_token) and keys.agent_of_key(cc_token) == "claude_code"

    # 2. Verify Codex TOML schema, preserved comments, and zero model_provider/openai_base_url mutation
    codex_raw = codex_path.read_text(encoding="utf-8")
    assert "# User Codex comment" in codex_raw
    codex_doc = tomllib.loads(codex_raw)
    assert codex_doc["model"] == "gpt-5.4"
    assert codex_doc["model_provider"] == "my_custom_provider"
    assert codex_doc["openai_base_url"] == "https://custom.openai.example/v1"
    assert codex_doc["mcp_servers"]["existing_tool"]["url"] == "https://existing.example/mcp"
    cx_entry = codex_doc["mcp_servers"]["openprogram-sessions"]
    assert cx_entry["url"] == EXPECTED_HTTP_URL
    cx_token = cx_entry["http_headers"]["Authorization"].removeprefix("Bearer ")
    assert keys.verify_gateway_key(cx_token) and keys.agent_of_key(cx_token) == "codex"

    # 3. Verify Antigravity JSONC comment preserved + `serverUrl` key
    agy_raw = agy_path.read_text(encoding="utf-8")
    assert "// Antigravity JSONC comment" in agy_raw
    from openprogram.models.gateway.edit.jsonc import jsonc_load

    agy_doc = jsonc_load(agy_raw)
    assert agy_doc["mcpServers"]["local-sqlite"] == {"command": "sqlite-mcp"}
    ag_entry = agy_doc["mcpServers"]["openprogram-sessions"]
    assert ag_entry["serverUrl"] == EXPECTED_HTTP_URL
    assert "url" not in ag_entry
    ag_token = ag_entry["headers"]["Authorization"].removeprefix("Bearer ")
    assert keys.verify_gateway_key(ag_token) and keys.agent_of_key(ag_token) == "antigravity"

    # 4. Verify Cursor `streamable-http` + `url` + valid gateway key
    cursor_doc = json.loads(cursor_path.read_text(encoding="utf-8"))
    assert cursor_doc["mcpServers"]["linear"] == {"url": "https://mcp.linear.app/mcp"}
    cur_entry = cursor_doc["mcpServers"]["openprogram-sessions"]
    assert cur_entry["type"] == "streamable-http"
    assert cur_entry["url"] == EXPECTED_HTTP_URL
    cur_token = cur_entry["headers"]["Authorization"].removeprefix("Bearer ")
    assert keys.verify_gateway_key(cur_token)

    # 5. Verify Gemini CLI `httpUrl` (NOT `url`, which Gemini CLI reserves for SSE!)
    gemini_doc = json.loads(gemini_path.read_text(encoding="utf-8"))
    assert gemini_doc["security"]["auth"]["selectedType"] == "oauth-personal"
    assert gemini_doc["mcpServers"]["legacy-sse"] == {"url": "https://sse.example/sse"}
    gem_entry = gemini_doc["mcpServers"]["openprogram-sessions"]
    assert gem_entry["httpUrl"] == EXPECTED_HTTP_URL
    assert "url" not in gem_entry
    gem_token = gem_entry["headers"]["Authorization"].removeprefix("Bearer ")
    assert keys.verify_gateway_key(gem_token)

    # 6. Verify Claude Desktop stdio bridge (`openprogram.models.gateway.mcp.serve sessions`) + 1p untouched
    desktop_doc = json.loads(desktop_path.read_text(encoding="utf-8"))
    assert desktop_doc["deploymentMode"] == "1p"
    assert desktop_doc["mcpServers"]["filesystem"]["command"] == "npx"
    cd_entry = desktop_doc["mcpServers"]["openprogram-sessions"]
    assert cd_entry["command"] == sys.executable
    assert cd_entry["args"] == ["-m", "openprogram.models.gateway.mcp.serve", "sessions"]
    assert cd_entry["env"]["OPENPROGRAM_URL"] == BASE_URL
    assert keys.verify_gateway_key(cd_entry["env"]["OPENPROGRAM_MCP_KEY"])

    # Idempotency: re-running install produces identical contents and enabled=True.
    snapshots = {
        target_id: Path(bus_wiring.get_bus_mcp_target(target_id, BASE_URL, home=home)["config_path"]).read_text(
            encoding="utf-8"
        )
        for target_id in bus_wiring.TARGETS
    }
    for target_id in bus_wiring.TARGETS:
        again = bus_wiring.install_bus_mcp(target_id, BASE_URL, home=home)
        assert again["enabled"] is True
        cfg_file = Path(again["config_path"])
        assert cfg_file.read_text(encoding="utf-8") == snapshots[target_id]

    # Pointing at a different port marks old port disabled until updated.
    different_port = bus_wiring.list_bus_mcp_targets("http://127.0.0.1:19999", home=home)
    assert all(row["enabled"] is False for row in different_port)

    # Uninstall removes ONLY `openprogram-sessions` and is idempotent.
    for target_id in bus_wiring.TARGETS:
        removed = bus_wiring.uninstall_bus_mcp(target_id, home=home, base_url=BASE_URL)
        assert removed["enabled"] is False
        assert removed["error"] == ""
        removed_twice = bus_wiring.uninstall_bus_mcp(target_id, home=home, base_url=BASE_URL)
        assert removed_twice["enabled"] is False

    assert "openprogram-sessions" not in json.loads(claude_path.read_text(encoding="utf-8"))["mcpServers"]
    assert json.loads(claude_path.read_text(encoding="utf-8"))["mcpServers"]["github"]["url"] == "https://mcp.github.example"
    assert "openprogram-sessions" not in tomllib.loads(codex_path.read_text(encoding="utf-8"))["mcp_servers"]
    assert tomllib.loads(codex_path.read_text(encoding="utf-8"))["mcp_servers"]["existing_tool"]["url"] == "https://existing.example/mcp"
    assert "openprogram-sessions" not in jsonc_load(agy_path.read_text(encoding="utf-8"))["mcpServers"]
    assert "openprogram-sessions" not in json.loads(cursor_path.read_text(encoding="utf-8"))["mcpServers"]
    assert "openprogram-sessions" not in json.loads(gemini_path.read_text(encoding="utf-8"))["mcpServers"]
    assert "openprogram-sessions" not in json.loads(desktop_path.read_text(encoding="utf-8"))["mcpServers"]


def test_unreadable_config_reports_error_and_is_never_overwritten(tmp_path: Path) -> None:
    home = tmp_path / "home"
    bad_json = home / ".cursor" / "mcp.json"
    bad_json.parent.mkdir(parents=True)
    corrupt_text = "{invalid json: [1, 2,"
    bad_json.write_text(corrupt_text, encoding="utf-8")

    row = bus_wiring.get_bus_mcp_target("cursor", BASE_URL, home=home)
    assert row["installed"] is True
    assert row["enabled"] is False
    assert row["error"] != ""

    with pytest.raises(ConfigUnreadable):
        bus_wiring.install_bus_mcp("cursor", BASE_URL, home=home)
    assert bad_json.read_text(encoding="utf-8") == corrupt_text

    # Uninstalling a non-existent file does not create an empty file.
    missing_home = tmp_path / "empty_home"
    missing_home.mkdir()
    res = bus_wiring.uninstall_bus_mcp("antigravity", home=missing_home, base_url=BASE_URL)
    assert res["enabled"] is False
    assert not Path(res["config_path"]).exists()


def test_cli_sessions_mcp_and_from_env_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from openprogram.interfaces.cli.commands.conversations import sessions as cli_sessions
    from openprogram.interfaces.cli.parser import build_parser

    home = tmp_path / "cli_home"
    (home / ".codex").mkdir(parents=True)
    (home / ".cursor").mkdir(parents=True)
    monkeypatch.setenv("OPENPROGRAM_BUS_MCP_HOME", str(home))
    monkeypatch.setattr(cli_sessions, "_try_worker_endpoint", lambda: None)

    parser = build_parser()

    # 1. `openprogram sessions mcp enable --all --json` enables installed targets only.
    args_en = parser.parse_args(["sessions", "mcp", "enable", "--all", "--json"])
    assert cli_sessions._cmd_sessions_mcp(args_en, parser) == 0
    payload_en = json.loads(capsys.readouterr().out)
    assert {r["agent_id"] for r in payload_en["targets"]} == {"codex", "cursor"}
    assert all(r["enabled"] is True for r in payload_en["targets"])

    # 2. `openprogram sessions mcp status --json`
    args_st = parser.parse_args(["sessions", "mcp", "status", "--json"])
    assert cli_sessions._cmd_sessions_mcp(args_st, parser) == 0
    payload_st = json.loads(capsys.readouterr().out)
    by_id = {r["agent_id"]: r for r in payload_st["targets"]}
    assert by_id["codex"]["enabled"] is True
    assert by_id["cursor"]["enabled"] is True
    assert by_id["antigravity"]["enabled"] is False

    # 3. `openprogram sessions mcp disable cursor --json`
    args_dis = parser.parse_args(["sessions", "mcp", "disable", "cursor", "--json"])
    assert cli_sessions._cmd_sessions_mcp(args_dis, parser) == 0
    payload_dis = json.loads(capsys.readouterr().out)
    assert payload_dis["targets"][0]["agent_id"] == "cursor"
    assert payload_dis["targets"][0]["enabled"] is False

    # 4. `sessions send` binds `from_session` from `--from` OR `OPENPROGRAM_SESSION_ID` env fallback.
    captured: list[dict] = []
    fake_ep = SimpleNamespace(base_url=BASE_URL, authorization_header="Bearer tok", host="127.0.0.1:18100", scheme="http")
    monkeypatch.setattr(cli_sessions, "_try_worker_endpoint", lambda: fake_ep)

    def fake_session_http(_ep, _method, _path, body=None, **_kw):
        captured.append(dict(body or {}))
        return {"ok": True, "status": "delivered", "execution_id": "job_1", "target_session_id": "local_target", "reply": "ok"}

    monkeypatch.setattr(cli_sessions, "_session_http", fake_session_http)
    monkeypatch.setenv("OPENPROGRAM_SESSION_ID", "local_env_caller")

    send_args_env = parser.parse_args(["sessions", "send", "local_target", "hello from env", "--no-wait", "--json"])
    assert cli_sessions._cmd_session_send(send_args_env, parser) == 0
    assert captured[-1]["from_session"] == "local_env_caller"

    send_args_flag = parser.parse_args(
        ["sessions", "send", "local_target", "hello from flag", "--from", "local_explicit", "--no-wait", "--json"]
    )
    assert cli_sessions._cmd_session_send(send_args_flag, parser) == 0
    assert captured[-1]["from_session"] == "local_explicit"
