"""Bub, oi, PI-Desktop and Orca on the gateway, after yetone/magpie's
``bub_test.go``, ``oi_test.go``, ``pidesktop_test.go``, ``orca_test.go`` and
``along_test.go`` (MIT License, Copyright (c) yetone)."""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import tomllib
from pathlib import Path

import pytest
import yaml

GATEWAY_V1 = "http://127.0.0.1:18100/gateway/openai/v1"

MODELS = [
    {"id": "deepseek/pro", "name": "DeepSeek Pro", "provider": "deepseek", "context_window": 1048576,
     "max_tokens": 393216, "reasoning": True, "vision": True, "thinking_levels": ["low", "medium", "high"]},
    {"id": "deepseek/flash", "name": "DeepSeek Flash", "provider": "deepseek", "context_window": 1000000},
]


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home of its own, the gateway at 127.0.0.1:18100, :data:`MODELS`
    enabled, and the registry these four (and what Orca runs)."""
    user = tmp_path / "home"
    user.mkdir()
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    for name in ("BUB_HOME", "XDG_CONFIG_HOME", "PI_DESKTOP_DATA_DIR", "APPDATA", "LOCALAPPDATA"):
        monkeypatch.delenv(name, raising=False)
    from openprogram.models.gateway import address, agents, conversion
    from openprogram.models.gateway.agents import bub, oi, orca, pi_desktop
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(m) for m in MODELS])
    monkeypatch.setattr(pi_desktop, "OS", "linux")
    monkeypatch.setattr(orca, "OS", "linux")

    def registry():
        from openprogram.models.gateway.agents import claude_code, codex
        return [bub.agent(), oi.agent(), pi_desktop.agent(), orca.agent(), codex.agent(), claude_code.agent()]
    monkeypatch.setattr(agents, "all_agents", registry)
    return user


# Bub

BUB = """# my own pick
model: openrouter:qwen/qwen3-coder
providers:
  openrouter:
    type: openrouter
    api_key: sk-or-mine
max_steps: 80
"""


@pytest.fixture
def bub_home(home, monkeypatch):
    from openprogram.models.gateway.agents import bub
    monkeypatch.setattr(bub, "find_tool", lambda name: "")
    return home


def test_bub(bub_home) -> None:
    """magpie TestBub: OpenProgram's provider (the gateway type, Bub's own key)
    and the model on it; the user's provider, keys and comment stay, and
    disconnecting gives the file back byte for byte."""
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.keys import token_for
    path = bub_home / ".bub" / "config.yml"
    path.parent.mkdir()
    path.write_text(BUB)
    engine.connect("bub", {"model": "deepseek/pro"})
    doc = yaml.safe_load(path.read_text())
    assert doc["model"] == "openprogram:deepseek/pro" and doc["max_steps"] == 80
    assert doc["providers"]["openprogram"] == {"type": "magpie", "api_base": GATEWAY_V1, "api_key": token_for("bub")}
    assert doc["providers"]["openrouter"]["api_key"] == "sk-or-mine"
    assert path.read_text().startswith("# my own pick\n")
    status = engine.status("bub")
    assert status["config"]["applied"] and status["config"]["drift"] == []
    # the key changed by hand is said
    text = path.read_text()
    path.write_text(text.replace(token_for("bub"), "nope"))
    assert engine.status("bub")["config"]["drift"]
    path.write_text(text)
    engine.connect("bub", {"model": "deepseek/flash"})
    assert yaml.safe_load(path.read_text())["model"] == "openprogram:deepseek/flash"
    engine.disconnect("bub")
    assert path.read_text() == BUB


def test_bub_with_no_config(bub_home) -> None:
    from openprogram.models.gateway.agents import engine
    path = bub_home / ".bub" / "config.yml"
    engine.connect("bub", {"model": "deepseek/pro"})
    assert yaml.safe_load(path.read_text())["model"] == "openprogram:deepseek/pro"
    engine.disconnect("bub")
    assert not path.exists() or not yaml.safe_load(path.read_text())


def test_bub_model_of_its_own_stays(bub_home) -> None:
    """A model of Bub's own picked since stays; OpenProgram's provider goes."""
    from openprogram.models.gateway.agents import engine
    path = bub_home / ".bub" / "config.yml"
    path.parent.mkdir()
    path.write_text(BUB)
    engine.connect("bub", {"model": "deepseek/pro"})
    path.write_text(path.read_text().replace("openprogram:deepseek/pro", "openai:gpt-5"))
    assert engine.status("bub")["config"]["drift"] == []
    engine.disconnect("bub")
    doc = yaml.safe_load(path.read_text())
    assert doc["model"] == "openai:gpt-5" and "openprogram" not in doc["providers"]


def test_bub_keeps_their_entry_of_the_name(bub_home) -> None:
    from openprogram.models.gateway.agents import engine
    theirs = ("model: openai:gpt-5\nproviders:\n  openprogram:\n    type: openai\n    api_base: https://their.example/v1\n"
              "    api_key: theirs\n    headers:\n      X-Team: a\n")
    path = bub_home / ".bub" / "config.yml"
    path.parent.mkdir()
    path.write_text(theirs)
    engine.connect("bub", {"model": "deepseek/pro"})
    mine = yaml.safe_load(path.read_text())["providers"]["openprogram"]
    assert mine["api_base"] == GATEWAY_V1 and mine["type"] == "magpie"
    engine.disconnect("bub")
    assert path.read_text() == theirs


def test_bub_home_and_broken_file(bub_home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import bub, engine
    monkeypatch.setenv("BUB_HOME", "~/elsewhere")
    assert bub.home() == bub_home / "elsewhere" and bub.config_path() == bub_home / "elsewhere" / "config.yml"
    path = bub.config_path()
    path.parent.mkdir()
    path.write_text("model: [is not\n")
    with pytest.raises(engine.AgentConfigError):
        engine.connect("bub", {"model": "deepseek/pro"})
    assert path.read_text() == "model: [is not\n"
    monkeypatch.setenv("BUB_HOME", str(bub_home / "abs"))
    assert bub.home() == bub_home / "abs"


def test_bub_provider_type(tmp_path) -> None:
    """Bub 0.5, on any-llm, has no gateway type: its entry is openai."""
    from openprogram.models.gateway.agents.bub import provider_type

    def venv(name: str, *packages: str) -> str:
        root = tmp_path / name
        site = root / "lib" / "python3.12" / "site-packages"
        for package in packages:
            (site / package).parent.mkdir(parents=True, exist_ok=True)
            (site / package).write_text("")
        (root / "bin").mkdir(parents=True)
        (root / "bin" / "bub").write_text("")
        return str(root / "bin" / "bub")
    assert provider_type(venv("a", "republic/providers/magpie.py", "any_llm/__init__.py")) == "magpie"
    assert provider_type(venv("b", "any_llm/__init__.py")) == "openai"
    assert provider_type(venv("c")) == "magpie"
    assert provider_type("") == "magpie"


def test_bub_found_by_more_than_its_mcp_file(bub_home) -> None:
    from openprogram.models.gateway.agents import bub
    folder = bub_home / ".bub"
    folder.mkdir()
    (folder / "mcp.json").write_text("{}")
    assert not bub.agent().installed()
    (folder / "tape").mkdir()
    assert bub.agent().installed()


# oi

OI = """{
  "model": "anthropic/claude-sonnet-5-5",
  "providers": {
    "my-vllm": {"api": "openai-completions", "base_url": "http://gpu:8000/v1", "api_key": {"env": "VLLM_KEY"}, "models": {"qwen3-coder": {}}},
    "openprogram": {"base_url": "http://mine:9000/v1", "models": {"x": {}}}
  },
  "permission_mode": "auto"
}
"""


def _oi_path(home: Path) -> Path:
    return home / ".config" / "oi" / "config.json"


def test_oi(home) -> None:
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.keys import path_key, token_for
    path = _oi_path(home)
    path.parent.mkdir(parents=True)
    path.write_text(OI)
    for _ in range(2):  # twice: the user's model and entry kept once
        engine.connect("oi", {"model": "deepseek/pro"})
    doc = json.loads(path.read_text())
    mine = doc["providers"]["openprogram"]
    assert doc["providers"]["my-vllm"] == json.loads(OI)["providers"]["my-vllm"]
    assert mine["api"] == "openai-completions" and "api_key" not in mine
    assert mine["base_url"] == f"http://127.0.0.1:18100/gateway/agent/{path_key(token_for('oi'))}/openai/v1"
    assert set(mine["models"]) == {"deepseek/pro", "deepseek/flash"}
    assert doc["model"] == "openprogram/deepseek/pro" and doc["permission_mode"] == "auto"
    assert engine.status("oi")["config"]["drift"] == []
    # OpenProgram's provider pointed elsewhere is drift; a sync brings it
    # back and keeps a key the user added to the entry
    text = path.read_text()
    edited = json.loads(text)
    edited["providers"]["openprogram"]["base_url"] = "http://elsewhere/v1"
    edited["providers"]["openprogram"]["headers"] = {"X-Team": "a"}
    path.write_text(json.dumps(edited, indent=2))
    assert engine.status("oi")["config"]["drift"]
    engine.sync("oi")
    mine = json.loads(path.read_text())["providers"]["openprogram"]
    assert mine["base_url"].endswith("/openai/v1") and "elsewhere" not in mine["base_url"]
    assert mine["headers"] == {"X-Team": "a"}
    path.write_text(text)
    engine.disconnect("oi")
    assert json.loads(path.read_text()) == json.loads(OI)


def test_oi_model_of_its_own_stays(home) -> None:
    from openprogram.models.gateway.agents import engine
    path = _oi_path(home)
    path.parent.mkdir(parents=True)
    path.write_text(OI)
    engine.connect("oi", {"model": "deepseek/flash"})
    doc = json.loads(path.read_text())
    doc["model"] = "openai/gpt-6.2-sol"
    path.write_text(json.dumps(doc))
    engine.disconnect("oi")
    doc = json.loads(path.read_text())
    assert doc["model"] == "openai/gpt-6.2-sol" and doc["providers"] == json.loads(OI)["providers"]


def test_oi_made_file_goes_again(home) -> None:
    from openprogram.models.gateway.agents import engine
    path = _oi_path(home)
    engine.connect("oi", {"model": "deepseek/flash"})
    assert json.loads(path.read_text())["model"] == "openprogram/deepseek/flash"
    engine.disconnect("oi")
    assert not path.exists()


def test_oi_model_limits_and_listed(home) -> None:
    """oi reads a config model's window and reply limit from this file alone:
    each model's own is written; one that thinks or takes images says so. The
    Models field narrows the list."""
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents.model_rows import LISTED_KEY
    path = _oi_path(home)
    engine.connect("oi", {"model": "deepseek/pro"})
    models = json.loads(path.read_text())["providers"]["openprogram"]["models"]
    assert models["deepseek/pro"] == {"name": "DeepSeek Pro", "reasoning": True, "images": True,
                                      "context": 1048576, "max_output": 393216}
    assert models["deepseek/flash"] == {"name": "DeepSeek Flash", "context": 1000000}
    engine.connect("oi", {"model": "deepseek/pro", LISTED_KEY: "deepseek/pro"})
    assert list(json.loads(path.read_text())["providers"]["openprogram"]["models"]) == ["deepseek/pro"]


# PI-Desktop

SCHEMA = """
CREATE TABLE providers (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, vendor_key TEXT NOT NULL DEFAULT 'custom',
  type TEXT NOT NULL DEFAULT 'openai_compatible', protocol TEXT NOT NULL DEFAULT 'openai_compatible',
  api_style TEXT, auth_kind TEXT NOT NULL DEFAULT 'api_key_and_base_url', base_url TEXT,
  enabled INTEGER NOT NULL DEFAULT 1, secret_ref TEXT, default_model_id TEXT,
  config_json TEXT NOT NULL DEFAULT '{}', created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
  owner_plugin_id TEXT
);
CREATE TABLE models (
  provider_id TEXT NOT NULL REFERENCES providers(id) ON DELETE CASCADE, model_id TEXT NOT NULL,
  display_name TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'user', capabilities_json TEXT NOT NULL DEFAULT '[]',
  context_window INTEGER, max_output_tokens INTEGER, deprecated INTEGER NOT NULL DEFAULT 0,
  discovery_state TEXT, updated_at INTEGER NOT NULL, PRIMARY KEY (provider_id, model_id)
) WITHOUT ROWID;
CREATE TABLE secrets_meta (
  secret_ref TEXT PRIMARY KEY, owner_kind TEXT NOT NULL DEFAULT 'provider', owner_id TEXT,
  kind TEXT NOT NULL DEFAULT 'api_key', backend TEXT NOT NULL, updated_at INTEGER NOT NULL
) WITHOUT ROWID;
PRAGMA user_version = 33;
"""
USER_ROW = "5b0c1a6e-0000-4000-8000-000000000001"
#: PI-Desktop's own secrets test vector: the machine key is the bytes 0 to 31.
FIXTURE_KEY = bytes(range(32))
VECTOR = ("98c9443fcbc5c60d4da31a04e6cf07028f6144cbfbdb0fd7b86f2e19b463280d.bin",
          "CwoJCAcGBQQDAgEAU5Z0dF8QGeiN27cNAqFSeAYGwMXktbI1htFNv2eSmf0=")


def pd_make(folder: Path) -> None:
    """PI-Desktop's data folder as its first start makes it, with a provider of the user's own."""
    (folder / "secrets").mkdir(parents=True, exist_ok=True)
    (folder / "secrets" / ".machine-key").write_bytes(FIXTURE_KEY)
    with sqlite3.connect(folder / "pi.sqlite") as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.execute("INSERT INTO providers (id, name, vendor_key, type, protocol, api_style, base_url, secret_ref, "
                     "default_model_id, config_json, created_at, updated_at) VALUES (?, 'OpenAI', 'openai', "
                     "'openai_compatible', 'openai_compatible', 'responses', 'https://api.openai.com/v1', "
                     "'secret:provider:openai:api_key', 'gpt-5', '{\"models\":[{\"id\":\"gpt-5\"}]}', 1, 2)", (USER_ROW,))
        conn.execute("INSERT INTO secrets_meta VALUES ('secret:provider:openai:api_key', 'provider', ?, 'api_key', "
                     "'file_fallback', 2)", (USER_ROW,))
        conn.execute("INSERT INTO models (provider_id, model_id, display_name, updated_at) VALUES (?, 'gpt-5', 'GPT-5', 2)",
                     (USER_ROW,))
    (folder / "secrets" / VECTOR[0]).write_text(VECTOR[1])


def pd_row(folder: Path, row_id: str = "openprogram") -> dict | None:
    conn = sqlite3.connect(folder / "pi.sqlite")
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute("SELECT * FROM providers WHERE id = ?", (row_id,)).fetchone()
        return dict(found) if found else None
    finally:
        conn.close()


def pd_exec(folder: Path, sql: str, *args) -> None:
    with sqlite3.connect(folder / "pi.sqlite") as conn:
        conn.execute(sql, args)


def pd_count(folder: Path, sql: str, *args) -> int:
    conn = sqlite3.connect(folder / "pi.sqlite")
    try:
        return conn.execute(sql, args).fetchone()[0]
    finally:
        conn.close()


def test_pi_desktop_secret_is_pi_desktops(tmp_path) -> None:
    """OpenProgram's key is kept the way PI-Desktop keeps one: PI-Desktop's own
    vector reads back, and what OpenProgram writes reads back the same way."""
    from openprogram.models.gateway.agents import pi_desktop as pd
    pd_make(tmp_path)
    assert pd.read_secret(tmp_path, FIXTURE_KEY, "secret:provider:openai:api_key") == "sk-fixture-value"
    assert pd.secret_path(tmp_path, "secret:provider:openai:api_key").name == VECTOR[0]
    assert pd.put_key(tmp_path, FIXTURE_KEY, "op-key")
    path = pd.secret_path(tmp_path, pd.SECRET_REF)
    raw = path.read_bytes()
    assert len(base64.b64decode(raw)) == 12 + len("op-key") + 16
    assert pd.read_secret(tmp_path, FIXTURE_KEY, pd.SECRET_REF) == "op-key"
    if os.name == "posix":
        assert path.stat().st_mode & 0o077 == 0
    assert not pd.put_key(tmp_path, FIXTURE_KEY, "op-key")
    assert path.read_bytes() == raw
    assert not list((tmp_path / "secrets").glob(".openprogram-*"))


def test_pi_desktop_provider(home, monkeypatch) -> None:
    """magpie TestPIDesktopProvider: OpenProgram's row as PI-Desktop's Settings ›
    Providers would save one; a sync keeps the user's name, on/off and their
    headers, and writes nothing when nothing changed; off takes out the row,
    its key and its cached models, and nothing of the user's."""
    from openprogram.models.gateway import address
    from openprogram.models.gateway.agents import engine, pi_desktop as pd
    from openprogram.models.gateway.keys import token_for
    folder = home / ".pi-desktop"
    assert pd.db_path() == folder / "pi.sqlite"
    assert not pd.agent().installed()
    with pytest.raises(engine.AgentConfigError, match="open PI-Desktop once"):
        engine.connect("pi_desktop", {})
    assert not engine.status("pi_desktop")["config"]["applied"]
    pd_make(folder)
    assert pd.agent().installed() and engine.status("pi_desktop")["switch"]
    engine.connect("pi_desktop", {})
    row = pd_row(folder)
    assert row is not None
    assert (row["name"], row["vendor_key"], row["type"], row["protocol"], row["api_style"], row["auth_kind"]) == \
        ("OpenProgram", "custom", "openai_compatible", "openai_compatible", "chat_completions", "api_key_and_base_url")
    assert row["base_url"] == GATEWAY_V1 and row["enabled"] == 1 and row["owner_plugin_id"] is None
    assert row["secret_ref"] == "secret:provider:openprogram:api_key" and row["created_at"] > 0
    models = json.loads(row["config_json"])["models"]
    assert [m["id"] for m in models] == ["deepseek/pro", "deepseek/flash"] and row["default_model_id"] == "deepseek/pro"
    assert models[0] == {"id": "deepseek/pro", "alias": "DeepSeek Pro", "contextWindow": 1048576, "maxTokens": 393216,
                         "thinkingLevels": ["low", "medium", "high"], "defaultThinkingLevel": "medium",
                         "supportsImages": True}
    assert models[1] == {"id": "deepseek/flash", "alias": "DeepSeek Flash", "contextWindow": 1000000, "maxTokens": 0,
                         "thinkingLevels": ["off"], "defaultThinkingLevel": "off"}
    assert pd.read_secret(folder, FIXTURE_KEY, row["secret_ref"]) == token_for("pi_desktop")
    assert pd_count(folder, "SELECT count(*) FROM secrets_meta WHERE secret_ref = ? AND owner_kind = 'provider' AND "
                            "owner_id = 'openprogram' AND kind = 'api_key' AND backend = 'file_fallback'",
                    row["secret_ref"]) == 1
    assert engine.status("pi_desktop")["config"]["drift"] == []

    # the user renames it, turns it off, gives it a header and a limit, and
    # PI-Desktop caches its models
    pd_exec(folder, "UPDATE providers SET name = 'Mine', enabled = 0, config_json = ? WHERE id = 'openprogram'",
            '{"headers":{"User-Agent":"pi-desktop/0.23.0"},"models":[{"id":"old"}],"limits":{"rpm":5}}')
    pd_exec(folder, "INSERT INTO models (provider_id, model_id, display_name, updated_at) "
                    "VALUES ('openprogram', 'deepseek/pro', 'pro', 3)")
    engine.sync("pi_desktop")
    row = pd_row(folder)
    kept = json.loads(row["config_json"])
    assert row["name"] == "Mine" and row["enabled"] == 0
    assert kept["headers"] == {"User-Agent": "pi-desktop/0.23.0"} and kept["limits"] == {"rpm": 5}
    assert [m["id"] for m in kept["models"]] == ["deepseek/pro", "deepseek/flash"]

    # nothing changed: nothing written, the key's file neither
    secret = pd.secret_path(folder, pd.SECRET_REF)
    before = secret.read_bytes()
    engine.sync("pi_desktop")
    assert pd_row(folder) == row and secret.read_bytes() == before

    # a new gateway address moves the row
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:3999")
    engine.connect("pi_desktop", {})
    assert pd_row(folder)["base_url"] == "http://127.0.0.1:3999/gateway/openai/v1"
    assert pd_row(folder)["name"] == "Mine"

    engine.disconnect("pi_desktop")
    assert pd_row(folder) is None and not secret.exists()
    assert pd_count(folder, "SELECT count(*) FROM secrets_meta WHERE secret_ref = ?", pd.SECRET_REF) == 0
    assert pd_count(folder, "SELECT count(*) FROM models WHERE provider_id = 'openprogram'") == 0
    user = pd_row(folder, USER_ROW)
    assert user["name"] == "OpenAI" and user["updated_at"] == 2
    assert pd_count(folder, "SELECT count(*) FROM secrets_meta") + pd_count(folder, "SELECT count(*) FROM models") == 2
    assert pd.read_secret(folder, FIXTURE_KEY, "secret:provider:openai:api_key") == "sk-fixture-value"


def test_pi_desktop_listed_models(home) -> None:
    from openprogram.models.gateway.agents import engine
    from openprogram.models.gateway.agents.model_rows import LISTED_KEY
    folder = home / ".pi-desktop"
    pd_make(folder)
    engine.connect("pi_desktop", {LISTED_KEY: "deepseek/flash"})
    row = pd_row(folder)
    assert [m["id"] for m in json.loads(row["config_json"])["models"]] == ["deepseek/flash"]
    assert row["default_model_id"] == "deepseek/flash"


def test_pi_desktop_leaves_a_plugins_row(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, pi_desktop as pd
    folder = home / "pd"
    monkeypatch.setenv("PI_DESKTOP_DATA_DIR", str(folder))
    pd_make(folder)
    pd_exec(folder, "INSERT INTO providers (id, name, base_url, config_json, created_at, updated_at, owner_plugin_id) "
                    "VALUES ('openprogram', 'Plugin', 'https://p.example/v1', '{}', 1, 1, 'some-plugin')")
    assert not pd.wired(folder)
    with pytest.raises(engine.AgentConfigError, match="plugins"):
        engine.connect("pi_desktop", {})
    with pytest.raises(pd.Unknown, match="plugins"):
        pd.edit(folder, pd.unwire)
    row = pd_row(folder)
    assert row["name"] == "Plugin" and row["base_url"] == "https://p.example/v1"
    assert not pd.secret_path(folder, pd.SECRET_REF).exists()


def test_pi_desktop_unknown_is_left_alone(home, monkeypatch) -> None:
    """What can't be read is unknown, and nothing is written on it."""
    from openprogram.models.gateway.agents import engine, pi_desktop as pd
    folder = home / ".pi-desktop"
    pd_make(folder)
    engine.connect("pi_desktop", {})
    location = home / ".config" / "PI-Desktop" / "storage-location.json"
    location.parent.mkdir(parents=True)
    location.write_text('{"version":1,"roots":')
    with pytest.raises(pd.Unknown):
        pd.data_dir()
    with pytest.raises(engine.AgentConfigError):
        engine.disconnect("pi_desktop")
    assert pd_row(folder) is not None
    engine.sync("pi_desktop")  # a sync with the folder unknown does nothing
    location.unlink()

    monkeypatch.setenv("PI_DESKTOP_DATA_DIR", "rel")
    with pytest.raises(engine.AgentConfigError, match="relative"):
        engine.disconnect("pi_desktop")
    monkeypatch.delenv("PI_DESKTOP_DATA_DIR")

    key = folder / "secrets" / ".machine-key"
    key.write_bytes(b"short")
    with pytest.raises(engine.AgentConfigError):
        engine.disconnect("pi_desktop")
    key.unlink()
    with pytest.raises(engine.AgentConfigError, match="open PI-Desktop once"):
        engine.disconnect("pi_desktop")
    key.write_bytes(FIXTURE_KEY)

    pd_exec(folder, "UPDATE providers SET config_json = '[1]' WHERE id = 'openprogram'")
    with pytest.raises(engine.AgentConfigError, match="aren't JSON"):
        engine.connect("pi_desktop", {})
    assert pd_row(folder)["config_json"] == "[1]"

    pd_exec(folder, "ALTER TABLE providers DROP COLUMN api_style")
    with pytest.raises(engine.AgentConfigError, match="laid out"):
        engine.connect("pi_desktop", {})


def test_pi_desktop_folder_per_system(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import pi_desktop as pd
    moved = home / "elsewhere"
    for goos, user_data in {"darwin": home / "Library" / "Application Support" / "PI-Desktop",
                            "windows": home / "AppData" / "Roaming" / "PI-Desktop",
                            "linux": home / ".config" / "PI-Desktop"}.items():
        monkeypatch.setattr(pd, "OS", goos)
        assert pd.data_dir() == home / ".pi-desktop"
        user_data.mkdir(parents=True)
        (user_data / "storage-location.json").write_text(
            json.dumps({"version": 1, "roots": {"data": str(moved), "browser": str(moved) + "-b"}}))
        # the folder is read as goos has it, and only this system's own form is absolute there
        if (goos == "windows") == (os.name == "nt"):
            assert pd.data_dir() == moved
        (user_data / "storage-location.json").unlink()
    monkeypatch.setattr(pd, "OS", "windows")
    assert pd._absolute("windows", "C:\\Users\\me") and pd._absolute("windows", "\\\\server\\share")
    assert not pd._absolute("windows", "/x") and not pd._absolute("linux", "C:\\x")


def test_pi_desktop_restart_follows_only_openprograms_change(home, monkeypatch) -> None:
    """A running PI-Desktop lists the providers it read at start: the row says
    to restart it after OpenProgram changed its row, not after PI-Desktop's own
    write (the user renaming it) or a sync that wrote nothing new."""
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import engine, pi_desktop as pd, running
    folder = home / ".pi-desktop"
    pd_make(folder)
    monkeypatch.setattr(running, "any_running", lambda *patterns: True)
    assert pd._notice() == ""
    engine.connect("pi_desktop", {})
    assert engine.status("pi_desktop")["notice"] == pd.NOTICE
    first = stash.entry("pi_desktop")["live"]["part"]
    pd_exec(folder, "UPDATE providers SET name = 'Mine', updated_at = updated_at + 1 WHERE id = 'openprogram'")
    engine.sync("pi_desktop")
    assert stash.entry("pi_desktop")["live"]["part"] == first
    monkeypatch.setattr(running, "any_running", lambda *patterns: False)
    assert engine.status("pi_desktop")["notice"] == ""
    from openprogram.models.gateway import conversion
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(MODELS[0])])
    assert engine.sync("pi_desktop")
    assert stash.entry("pi_desktop")["live"]["part"] != first
    assert pd.APP.bundle_id == "net.aiuo.pi-desktop"
    import re
    for helper in ("/Contents/Frameworks/PI-Desktop Helper.app/Contents/MacOS/PI-Desktop Helper --type=gpu-process",
                   "/Contents/Resources/bin/pi-desktop-host-core"):
        assert not any(re.search(p, "/Applications/PI-Desktop.app" + helper) for p in pd.PROCESSES)
    assert any(re.search(p, "/Applications/PI-Desktop.app/Contents/MacOS/PI-Desktop --x") for p in pd.PROCESSES)


def test_pi_desktop_through(home, monkeypatch) -> None:
    """A local proxy's prefix before the gateway (billion-context's lane) stays
    through a sync and a port move, and ``""`` puts it on the gateway again."""
    from openprogram.models.gateway import address
    from openprogram.models.gateway.agents import engine, pi_desktop as pd
    folder = home / ".pi-desktop"
    pd_make(folder)
    lane = "http://127.0.0.1:8787/bili/"
    with pytest.raises(engine.AgentConfigError):
        pd.through(lane)
    engine.connect("pi_desktop", {})
    pd.through(lane)
    assert pd.url_of() == lane + GATEWAY_V1
    engine.sync("pi_desktop")
    assert pd.url_of() == lane + GATEWAY_V1
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:3594")
    engine.connect("pi_desktop", {})
    assert pd.url_of() == lane + "http://127.0.0.1:3594/gateway/openai/v1"
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: "http://127.0.0.1:18100")
    engine.connect("pi_desktop", {})
    pd.through("")
    assert pd.url_of() == GATEWAY_V1
    pd_exec(folder, "UPDATE providers SET base_url = 'https://example.com/v1' WHERE id = 'openprogram'")
    assert engine.status("pi_desktop")["config"]["drift"] == []
    engine.connect("pi_desktop", {})
    assert pd.url_of() == GATEWAY_V1


# Orca

@pytest.fixture
def orca_home(home, tmp_path, monkeypatch):
    """Orca's data folder, Codex and Claude Code installed and neither connected."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    (tmp_path / "codex" / "packages" / "standalone").mkdir(parents=True)
    (tmp_path / "claude").mkdir()
    (tmp_path / "codex" / "config.toml").write_text('model = "gpt-5.5"\n')
    (tmp_path / "claude" / "settings.json").write_text('{"theme": "dark"}\n')
    from openprogram.models.gateway.codex import app as codex_app
    monkeypatch.setattr(codex_app, "base_instructions", lambda _versions: "You are Codex.")
    monkeypatch.setattr(codex_app, "restart_app", lambda home_: None)
    (home / ".config" / "Orca").mkdir(parents=True)
    return tmp_path


def _wired(agent_id: str) -> bool:
    from openprogram.models.gateway.agents.along import wired
    return wired(agent_id)


def test_orca_connects_what_it_runs(orca_home) -> None:
    from openprogram.models.gateway.agents import engine, orca
    assert orca.agent().installed() and engine.status("orca")["switch"]
    assert not orca.on()
    engine.connect("orca", {})
    assert _wired("codex") and _wired("claude_code") and orca.on()
    assert tomllib.loads((orca_home / "codex" / "config.toml").read_text())["model_provider"] == "openprogram"
    assert not _wired("codex_cli")
    private_config = orca_home / "codex" / "openprogram-cli" / "config.toml"
    assert tomllib.loads(private_config.read_text()) == {"model": "gpt-5.5"}
    status = engine.status("orca")
    assert "Orca runs Codex App, Claude Code with their own settings" in status["notice"]
    assert status["config"]["drift"] == [] and not status["config"]["error"]
    engine.disconnect("orca")
    assert not _wired("codex") and not _wired("claude_code")
    assert json.loads((orca_home / "claude" / "settings.json").read_text()) == {"theme": "dark"}
    codex = tomllib.loads((orca_home / "codex" / "config.toml").read_text())
    assert codex["model"] == "gpt-5.5" and "model_provider" not in codex


def test_orca_leaves_the_users_own(orca_home) -> None:
    from openprogram.models.gateway.agents import engine
    engine.connect("codex", {"model": "deepseek/pro"})
    engine.connect("orca", {})
    assert "Orca runs Claude Code with" in engine.status("orca")["notice"]
    engine.disconnect("orca")
    assert _wired("codex") and not _wired("claude_code")


def test_orca_refuses_when_all_are_theirs(orca_home) -> None:
    from openprogram.models.gateway.agents import engine
    engine.connect("codex", {"model": "deepseek/pro"})
    engine.connect("claude_code", {"model": "deepseek/pro"})
    engine.connect("orca", {})
    with pytest.raises(engine.AgentConfigError, match="disconnect one of them. Nothing was changed"):
        engine.disconnect("orca")
    assert engine.status("orca")["config"]["applied"] and _wired("codex") and _wired("claude_code")


def test_orca_engine_taken_back_by_the_user(orca_home) -> None:
    """The user turns off the Claude Code Orca connected, then on again: it is
    theirs, and Orca says what keeps it off OpenProgram in between."""
    from openprogram.models.gateway.agents import engine
    engine.connect("orca", {})
    engine.disconnect("claude_code")
    assert "Claude Code" in engine.status("orca")["config"]["error"]
    engine.connect("claude_code", {"model": "deepseek/pro"})
    engine.disconnect("orca")
    assert _wired("claude_code") and not _wired("codex")


def test_orca_picks_the_model_its_engine_is_on(orca_home, monkeypatch) -> None:
    from openprogram.models.gateway import conversion
    from openprogram.models.gateway.agents import engine, orca
    rows = [{"id": "deepseek/pro", "name": "Pro", "provider": "deepseek"},
            {"id": "openai/gpt-5.5", "name": "GPT-5.5", "provider": "openai"},
            {"id": "anthropic/claude-sonnet-5", "name": "Sonnet", "provider": "anthropic"}]
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(r) for r in rows])
    engine.connect("orca", {})
    assert engine.status("codex")["values"]["model"] == "openai/gpt-5.5"
    assert engine.status("claude_code")["values"]["model"] == "anthropic/claude-sonnet-5"
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [])
    with pytest.raises(engine.AgentConfigError, match="add a model"):
        orca.model_for(orca.engine_of("codex"))


def test_orca_with_nothing_to_run(orca_home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import engine, orca
    monkeypatch.setattr(orca, "engine_of", lambda agent_id: None)
    with pytest.raises(engine.AgentConfigError, match="install either one"):
        engine.connect("orca", {})
    assert not engine.status("orca")["config"]["applied"]


def test_orca_found(home, monkeypatch) -> None:
    """Orca is found by its userData folder or its app on each system; never by
    an ``orca`` command or ``~/.orca``, GNOME's screen reader."""
    from openprogram.models.gateway.agents import orca
    bin_dir = home / "bin"
    bin_dir.mkdir()
    (bin_dir / "orca").write_text("#!/bin/sh\n")
    (bin_dir / "orca").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    (home / ".orca").mkdir()
    (home / ".local" / "share" / "orca").mkdir(parents=True)
    bundles: list[Path] = []
    monkeypatch.setattr(orca, "app_bundles", lambda app: list(bundles))
    linux_app = home / "opt" / "Orca" / "orca-ide"
    monkeypatch.setattr(orca, "_app_paths", lambda: [linux_app] if orca._os() == "linux"
                        else [home / "AppData" / "Local" / "Programs" / "orca" / "Orca.exe"])
    for goos, data in {"darwin": home / "Library" / "Application Support" / "Orca",
                       "windows": home / "AppData" / "Roaming" / "Orca",
                       "linux": home / ".config" / "Orca"}.items():
        monkeypatch.setattr(orca, "OS", goos)
        assert not orca.agent().installed(), goos
        data.mkdir(parents=True)
        assert orca.agent().installed() == (goos != "darwin"), goos
        if goos == "darwin":
            bundles.append(home / "Applications" / "Orca.app")
        else:
            app = linux_app if goos == "linux" else home / "AppData" / "Local" / "Programs" / "orca" / "Orca.exe"
            app.parent.mkdir(parents=True, exist_ok=True)
            app.write_text("x")
        assert orca.agent().installed(), goos
        data.rmdir()
        assert orca.has_app() and orca.agent().installed(), goos
        bundles.clear()
        for path in (linux_app, home / "AppData" / "Local" / "Programs" / "orca" / "Orca.exe"):
            path.unlink(missing_ok=True)


def test_orca_names_its_requests(home) -> None:
    from openprogram.models.gateway.agents import agent_of_ua
    assert agent_of_ua("orca_desktop/0.130.0 (Mac OS 26.2.0; arm64) iTerm.app/3.6.6 (orca_desktop; 1.4.281)") == "orca"
    assert agent_of_ua("orca_desktop/0.130.0 (Windows 10.0.26100; x86_64) unknown (orca_desktop; 1.4.281)") == "orca"
    assert agent_of_ua("codex_cli_rs/0.130.0 (Mac OS 26.2.0; arm64) iTerm.app/3.6.6") == "codex"


def test_along_says_what_switched_with_it(orca_home) -> None:
    """magpie along_test.go: switching Codex switches Orca with it, and that
    is said; Orca's disconnect takes along what it connected."""
    from openprogram.models.gateway.agents import along, engine, find
    engine.connect("orca", {})
    orca_agent, codex = find("orca"), find("codex")
    assert [a.id for a in along.along(orca_agent)] == ["codex", "claude_code"]
    assert [a.id for a in along.along(codex)] == ["orca"]
    linked = along.linked_of(codex)
    engine.disconnect("codex")
    assert linked.said() == "Orca runs Codex App on Codex App's own settings, so Orca is off OpenProgram too."
    linked = along.linked_of(codex)
    engine.connect("codex", {"model": "deepseek/pro"})
    assert linked.said() == "Orca runs Codex App on Codex App's own settings, so Orca is on OpenProgram too."
    linked = along.linked_of(orca_agent)
    engine.disconnect("orca")
    assert linked.said() == ("Orca runs Claude Code on Claude Code's own settings, so turning Orca off took "
                             "Claude Code off OpenProgram too.")
    assert along.follows_said("Orca", ["Codex"]).startswith("Orca runs Codex on Codex's own settings")
    assert "Codex and Claude Code" in along.follows_said("Orca", ["Codex", "Claude Code"])
