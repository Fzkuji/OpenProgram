"""T3 Code, after yetone/magpie's tests of the same agent
(``internal/agent/t3code_test.go``, ``t3code_codex_test.go``,
``claude_cloud_test.go``; MIT License)."""
from __future__ import annotations

import json

import pytest

GW = "http://127.0.0.1:18100"
ROWS = [
    {"id": "gateway-test/m1", "name": "M One", "provider": "gateway-test", "context_window": 64000,
     "max_tokens": 8000, "thinking_levels": ["low", "medium", "high"]},
    {"id": "gateway-test/deepseek-v4-pro", "name": "deepseek-v4-pro", "provider": "gateway-test",
     "context_window": 128000, "thinking_levels": []},
]
MODULES = ("codex", "claude_code", "t3code")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))
    monkeypatch.setenv("T3CODE_HOME", str(tmp_path / "home" / ".t3"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "home" / ".codex"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    from openprogram.models.gateway.agents import t3code
    for name in t3code.CLAUDE_PROVIDERS:
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "home").mkdir()
    from openprogram.models.gateway import address, agents, conversion
    monkeypatch.setattr(agents, "MODULES", MODULES)
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: GW)
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(row) for row in ROWS])
    from openprogram.models.gateway.codex import app as codex_app
    monkeypatch.setattr(codex_app, "base_instructions", lambda _versions: "You are Codex.")
    monkeypatch.setattr(t3code, "claude_managed", lambda: tmp_path / "managed-settings.json")
    return tmp_path / "home"


def _settings(home):
    return home / ".t3" / "userdata" / "settings.json"


def _doc(home):
    return json.loads(_settings(home).read_text())


def _error():
    from openprogram.models.gateway.agents import engine
    return engine.status("t3code")["config"]["error"] or ""


def test_t3_claude_args() -> None:
    from openprogram.models.gateway.agents.t3code import claude_args, settings_of
    gw, key = GW + "/gateway/anthropic", "opgw-k"
    for given, keep in [
        ("", ""),
        ("--add-dir /work", "--add-dir /work"),
        ('--append-system-prompt "be brief" --model x', '--append-system-prompt "be brief" --model x'),
        ('--settings "{\\"permissions\\":{\\"allow\\":[\\"Bash(ls)\\"]},\\"env\\":{\\"FOO\\":\\"it\'s\\"}}" --add-dir /w',
         "--add-dir /w"),
        ("--settings='{\"env\":{\"ANTHROPIC_BASE_URL\":\"http://127.0.0.1:9\"}}'", ""),
        ("--model x --settings '{}' --", "--model x"),
        ("--append-system-prompt --settings", "--append-system-prompt --settings"),
    ]:
        out, ok = claude_args(given, gw, key)
        assert ok and keep in out, (given, out)
        env = (settings_of(out)[3] or {}).get("env") or {}
        # only the gateway and its key: a cloud switch or API key is the user's
        assert set(env) - {"FOO"} == {"ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN"}, (given, out)
        assert env["ANTHROPIC_BASE_URL"] == gw and env["ANTHROPIC_AUTH_TOKEN"] == key, (given, out)
        if "permissions" in given:
            assert env["FOO"] == "it's" and settings_of(out)[3]["permissions"]
        assert claude_args(out, gw, key)[0] == out
    assert claude_args("--settings ./s.json", gw, key) == ("--settings ./s.json", False)


def test_t3_code_instance(home) -> None:
    from openprogram.models.gateway.agents import engine, t3code
    path = _settings(home)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({
        "providerInstances": {"claudeAgent": {"driver": "claudeAgent", "config": {"binaryPath": "/opt/claude"}},
                              "mine": {"driver": "codex", "displayName": "Mine"}},
        "theme": "dark"}, indent=2))
    status = engine.status("t3code")
    assert status["installed"] and status["switch"]
    assert [f["key"] for f in status["fields"]] == ["listed_models"]
    engine.connect("t3code", {})
    doc = _doc(home)
    ours = doc["providerInstances"]["openprogram"]
    assert ours["driver"] == "claudeAgent" and ours["displayName"] == "OpenProgram" and ours["enabled"] is True
    env = {e["name"]: e["value"] for e in ours["environment"]}
    assert env["ANTHROPIC_BASE_URL"] == GW + "/gateway/anthropic"
    # the agent's own key, never the gateway's, and readable as T3 writes it
    from openprogram.models.gateway.keys import gateway_key, token_for
    assert env["ANTHROPIC_AUTH_TOKEN"] == token_for("t3code") != gateway_key()
    assert next(e for e in ours["environment"] if e["name"] == "ANTHROPIC_AUTH_TOKEN")["sensitive"] is False
    assert gateway_key() not in json.dumps(doc)
    inline = (t3code.settings_of(ours["config"]["launchArgs"])[3] or {})["env"]
    assert inline == {"ANTHROPIC_BASE_URL": GW + "/gateway/anthropic", "ANTHROPIC_AUTH_TOKEN": token_for("t3code")}
    assert env[t3code.REVIEW_ENV] == "0" and env[t3code.SEARCH_ENV] == "true"
    slugs = [m["slug"] for m in ours["config"]["customModels"]]
    assert slugs == ["gateway-test/m1", "gateway-test/deepseek-v4-pro"]
    effort = ours["config"]["customModels"][0]["capabilities"]["optionDescriptors"]
    assert effort[0]["options"] == [{"id": "low", "label": "Low"}, {"id": "medium", "label": "Medium", "isDefault": True},
                                    {"id": "high", "label": "High"}]
    assert effort[1] == {"id": "thinking", "label": "Thinking", "type": "boolean", "currentValue": True}
    assert "capabilities" not in ours["config"]["customModels"][1]
    assert ours["config"]["binaryPath"] == "/opt/claude"
    codex = doc["providerInstances"]["openprogram-codex"]
    assert codex["driver"] == "codex" and codex["displayName"] == "OpenProgram · Codex"
    args = codex["config"]["launchArgs"]
    assert '-c "model_provider=\\"openprogram\\""' in args
    assert '-c "model_providers.openprogram.http_headers={\\"x-openai-actor-authorization\\"=\\"openprogram\\"}"' in args
    assert t3code.codex_base_of(args) == GW + "/gateway/openai/v1"
    assert json.loads((path.parent / t3code.CATALOG_NAME).read_text())["models"]
    assert doc["providerInstances"]["mine"] == {"driver": "codex", "displayName": "Mine"} and doc["theme"] == "dark"
    assert not engine.status("t3code")["config"]["drift"] and not _error()

    # the user renames it, adds a variable, a window and a key of their own:
    # all stay, and none of it is drift
    doc["providerInstances"]["openprogram"]["displayName"] = "Gateway"
    doc["providerInstances"]["openprogram"]["enabled"] = False
    doc["providerInstances"]["openprogram"]["environment"].append({"name": "FOO", "value": "1", "sensitive": False})
    doc["providerInstances"]["openprogram"]["config"]["autoCompactWindow"] = 300000
    doc["providerInstances"]["openprogram"]["accentColor"] = "#f00"
    # and removes the Codex instance in T3: not brought back while connected
    del doc["providerInstances"]["openprogram-codex"]
    path.write_text(json.dumps(doc, indent=2))
    assert not engine.status("t3code")["config"]["drift"]
    for _ in range(2):
        engine.connect("t3code", {"listed_models": "gateway-test/deepseek-v4-pro"})
        doc = _doc(home)
        ours = doc["providerInstances"]["openprogram"]
        assert ours["displayName"] == "Gateway" and ours["enabled"] is False
        assert {"name": "FOO", "value": "1", "sensitive": False} in ours["environment"]
        assert ours["config"]["autoCompactWindow"] == 300000 and ours["accentColor"] == "#f00"
        assert [m["slug"] for m in ours["config"]["customModels"]] == ["gateway-test/deepseek-v4-pro"]
        assert "openprogram-codex" not in doc["providerInstances"]

    # off takes the whole instance out, what the user added inside it too
    engine.disconnect("t3code")
    doc = _doc(home)
    assert set(doc["providerInstances"]) == {"claudeAgent", "mine"}
    assert doc["providerInstances"]["claudeAgent"] == {"driver": "claudeAgent", "config": {"binaryPath": "/opt/claude"}}
    assert not (path.parent / t3code.CATALOG_NAME).exists()

    # connecting again brings the Codex instance back
    engine.connect("t3code", {})
    assert "openprogram-codex" in _doc(home)["providerInstances"]


def test_t3_code_listed_models_and_catalog(home) -> None:
    from openprogram.models.gateway.agents import engine, t3code
    engine.connect("t3code", {"listed_models": "gateway-test/deepseek-v4-pro"})
    doc = _doc(home)
    assert [m["slug"] for m in doc["providerInstances"]["openprogram"]["config"]["customModels"]] == [
        "gateway-test/deepseek-v4-pro"]
    catalog = json.loads((_settings(home).parent / t3code.CATALOG_NAME).read_text())
    assert [m["slug"] for m in catalog["models"]] == ["gateway-test/deepseek-v4-pro"]


def test_t3_code_codex_without_catalog(home, monkeypatch) -> None:
    """Codex's base instructions not to be had: the Codex instance is written
    all the same, without a catalog of OpenProgram's."""
    from openprogram.models.gateway.codex import app as codex_app
    from openprogram.models.gateway.agents import engine, t3code
    monkeypatch.setattr(codex_app, "base_instructions", lambda _versions: None)
    engine.connect("t3code", {})
    codex = _doc(home)["providerInstances"]["openprogram-codex"]
    assert "model_catalog_json" not in codex["config"]["launchArgs"]
    assert t3code.codex_base_of(codex["config"]["launchArgs"]) == GW + "/gateway/openai/v1"
    assert not (_settings(home).parent / t3code.CATALOG_NAME).exists()


def test_t3_code_claude_spelling_and_1m(home, models) -> None:
    from openprogram.models.gateway.agents import engine
    models([
        {"id": "relay/claude-opus-4.6", "name": "Opus 4.6", "provider": "relay", "context_window": 1_000_000,
         "thinking_levels": ["low", "medium", "high", "xhigh", "max"]},
        {"id": "relay/claude-haiku-4-5", "name": "Haiku", "provider": "relay", "context_window": 200_000,
         "thinking_levels": ["low", "medium", "high"]},
        {"id": "relay/glm-4.6", "name": "GLM", "provider": "relay", "context_window": 2_000_000},
    ])
    engine.connect("t3code", {})
    custom = _doc(home)["providerInstances"]["openprogram"]["config"]["customModels"]
    assert [m["slug"] for m in custom] == ["relay/claude-opus-4-6[1m]", "relay/claude-haiku-4-5", "relay/glm-4.6[1m]"]
    opus = custom[0]["capabilities"]["optionDescriptors"][0]["options"]
    assert [o["id"] for o in opus] == ["low", "medium", "high", "max"]
    # Claude Code sends Haiku 4.5 at no level: only the Thinking switch
    assert custom[1]["capabilities"]["optionDescriptors"] == [
        {"id": "thinking", "label": "Thinking", "type": "boolean", "currentValue": True}]


def test_t3_code_efforts() -> None:
    from openprogram.models.gateway.agents.t3code import capabilities

    def pick(model, levels):
        caps = capabilities(model, levels)
        if caps is None:
            return None, False
        options, thinking = None, False
        for d in caps["optionDescriptors"]:
            if d["id"] == "effort":
                options = [(o["id"], bool(o.get("isDefault"))) for o in d["options"]]
            else:
                thinking = d == {"id": "thinking", "label": "Thinking", "type": "boolean", "currentValue": True}
        return options, thinking

    for model, levels, want, thinking in [
        ("codex/gpt-6", ["none", "minimal", "low", "medium", "high", "xhigh"],
         [("low", False), ("medium", True), ("high", False), ("xhigh", False)], True),
        ("ds/deepseek-v4", ["high", "max"], [("high", True), ("max", False)], True),
        ("claude/claude-opus-4-6", ["low", "medium", "high", "xhigh", "max"],
         [("low", False), ("medium", True), ("high", False), ("max", False)], True),
        ("claude/claude-opus-4-5-20251101", ["low", "medium", "high", "xhigh"],
         [("low", False), ("medium", True), ("high", False)], True),
        ("claude/claude-haiku-4-5", ["low", "medium", "high"], None, True),
        ("anthropic/claude-3-7-sonnet", ["low"], None, True),
        ("glm/glm-4.6", ["none", "minimal"], None, True),
        ("glm/glm-4.6", ["none"], None, False),
        ("glm/glm-4.6", [], None, False),
    ]:
        assert pick(model, levels) == (want, thinking), (model, levels)


def test_t3_code_check_foreign_base_url(home) -> None:
    """Claude Code's own settings name another router: the launch arguments
    win over it; an instance without them is mended by connecting again."""
    from openprogram.models.gateway import edit
    from openprogram.models.gateway.agents import engine, t3code
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir()
    settings.write_text('{"env":{"ANTHROPIC_BASE_URL":"http://127.0.0.1:15721","ANTHROPIC_AUTH_TOKEN":"sk-cc"}}')
    engine.connect("t3code", {})
    assert not _error()

    path = _settings(home)
    path.write_text(edit.edit("json", path.read_text(), deletes=[f"{t3code.INSTANCE}.config.launchArgs"]))
    assert "127.0.0.1:15721" in _error() and "reconnect" in _error()
    engine.connect("t3code", {})
    assert not _error()

    # the gateway itself in Claude Code's settings is OpenProgram's
    settings.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": GW + "/gateway/anthropic"}}))
    path.write_text(edit.edit("json", path.read_text(), deletes=[f"{t3code.INSTANCE}.config.launchArgs"]))
    assert not _error()

    # the launch arguments' --settings naming another address
    path.write_text(edit.edit("json", path.read_text(), sets={
        f"{t3code.INSTANCE}.config.launchArgs": "--settings '{\"env\":{\"ANTHROPIC_BASE_URL\":\"http://127.0.0.1:9\"}}'"}))
    assert "launch arguments" in _error() and "http://127.0.0.1:9" in _error()

    # the instance's own variable gone
    doc = _doc(home)
    doc["providerInstances"]["openprogram"]["environment"] = []
    path.write_text(json.dumps(doc))
    assert "is gone" in _error()


def test_t3_code_check_outside(home, tmp_path, monkeypatch) -> None:
    """What connecting again can't change is said, and stays said."""
    from openprogram.models.gateway import edit
    from openprogram.models.gateway.agents import engine, t3code
    settings = home / ".claude" / "settings.json"
    settings.parent.mkdir()
    engine.connect("t3code", {})
    managed = tmp_path / "managed-settings.json"

    managed.write_text('{"env":{"ANTHROPIC_BASE_URL":"https://corp.example"}}')
    assert "corp.example" in _error() and "managed" in _error()
    engine.connect("t3code", {})
    assert "managed" in _error()
    managed.unlink()

    settings.write_text('{"env":{"CLAUDE_CODE_USE_BEDROCK":"1"}}')
    assert "CLAUDE_CODE_USE_BEDROCK" in _error() and "Amazon Bedrock" in _error()
    # nothing of it written into T3's instance or its launch arguments
    assert "CLAUDE_CODE_USE_BEDROCK" not in _settings(home).read_text()
    settings.write_text('{"env":{"CLAUDE_CODE_USE_BEDROCK":"0"}}')
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "true")
    assert "shell" in _error() and "Google Vertex AI" in _error()
    monkeypatch.delenv("CLAUDE_CODE_USE_VERTEX")
    assert not _error()

    # the user's own --settings, a file: a foreign base URL is theirs to take out
    settings.write_text('{"env":{"ANTHROPIC_BASE_URL":"http://127.0.0.1:15721"}}')
    path = _settings(home)
    own = "--settings ~/my-claude.json --add-dir /work"
    path.write_text(edit.edit("json", path.read_text(), sets={f"{t3code.INSTANCE}.config.launchArgs": own}))
    assert "127.0.0.1:15721" in _error() and "--settings names a file" in _error()
    engine.connect("t3code", {})
    assert _doc(home)["providerInstances"]["openprogram"]["config"]["launchArgs"] == own
    settings.unlink()
    assert not _error()


def test_t3_code_check_codex(home) -> None:
    from openprogram.models.gateway import edit
    from openprogram.models.gateway.agents import engine, t3code
    engine.connect("t3code", {})
    path = _settings(home)
    path.write_text(edit.edit("json", path.read_text(), sets={
        f"{t3code.CODEX_INSTANCE}.config.launchArgs": '-c "model_provider=\\"openai\\""'}))
    assert "OpenProgram · Codex" in _error()

    # the Claude instance removed in T3 leaves T3 on the gateway in the Codex one
    engine.connect("t3code", {})
    doc = _doc(home)
    del doc["providerInstances"]["openprogram"]
    path.write_text(json.dumps(doc))
    assert not _error() and not engine.status("t3code")["config"]["drift"]
    # both removed: nothing of it is left
    del doc["providerInstances"]["openprogram-codex"]
    path.write_text(json.dumps(doc))
    assert "are gone" in _error()


def test_t3_code_claude_home(home) -> None:
    """A Claude home given the instance is where its settings are read."""
    from openprogram.models.gateway.agents import t3code
    doc = {"providerInstances": {"openprogram": {"config": {"homePath": "~/work-claude"}}}}
    assert t3code.claude_settings(doc) == home / "work-claude" / "settings.json"
    assert t3code.claude_settings({}) == home / ".claude" / "settings.json"
    assert t3code.claude_global(home / ".claude") == home / ".claude.json"
    assert t3code.claude_global(home / "work-claude") == home / "work-claude" / ".claude.json"


def test_t3_code_off_takes_only_its_own(home) -> None:
    from openprogram.models.gateway.agents import engine
    path = _settings(home)
    path.parent.mkdir(parents=True)
    path.write_text('{\n  "theme": "dark"\n}\n')
    engine.connect("t3code", {})
    engine.disconnect("t3code")
    assert json.loads(path.read_text()) == {"theme": "dark"}


def test_t3_home(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import t3code
    monkeypatch.setenv("T3CODE_HOME", "~/elsewhere")
    assert t3code.base() == home / "elsewhere"
    monkeypatch.delenv("T3CODE_HOME")
    assert t3code.config_path() == home / ".t3" / "userdata" / "settings.json"
