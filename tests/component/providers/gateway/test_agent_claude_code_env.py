"""What Claude Code itself is told while it runs on the gateway, beside
Claude Desktop's Code tab and in a WSL distro, after yetone/magpie
``claude_caps_test.go``, ``claude_review_test.go``, ``claude_toolsearch_test.go``,
``claude_output_test.go``, ``claude_onboard_test.go``,
``claude_in_desktop_test.go`` and ``wsl_claude_test.go``."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

ROWS = [
    {"id": "deepseek/deepseek-chat", "name": "DeepSeek Chat", "provider": "deepseek", "context_window": 128000,
     "max_tokens": 64000, "thinking_levels": []},
    {"id": "openrouter/gpt-6", "name": "GPT-6", "provider": "openrouter", "context_window": 400000,
     "max_tokens": 128000, "thinking_levels": ["low", "medium", "high"]},
    {"id": "anthropic/claude-opus-5-5", "name": "Claude Opus 5.5", "provider": "anthropic",
     "context_window": 1000000, "max_tokens": 128000, "thinking_levels": ["low", "high", "max"]},
    {"id": "anthropic/claude-haiku-5-5", "name": "Claude Haiku 5.5", "provider": "anthropic",
     "context_window": 200000, "max_tokens": 64000, "thinking_levels": []},
]


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "home"))  # the home folder on Windows
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "home" / ".config"))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setattr("openprogram.models.gateway.address.worker_base_url",
                        lambda stable=False: "http://127.0.0.1:18100")
    monkeypatch.setattr("openprogram.models.gateway.conversion.enabled_model_refs", lambda: [dict(r) for r in ROWS])
    monkeypatch.setattr("openprogram.models.gateway.agents.base.app_bundles", lambda app: [])
    from openprogram.models.gateway import desktop
    desktop._picked.update(model="", at=0.0, **{"from": ""})
    (tmp_path / "home" / ".claude").mkdir(parents=True)
    return tmp_path / "home"


def _json(path: Path) -> dict:
    return json.loads(path.read_text())


def _on(agent: str = "claude_code", **values):
    from openprogram.models.gateway.agents import engine
    return engine.connect(agent, {"model": "deepseek/deepseek-chat", **values})


def _off(agent: str = "claude_code"):
    from openprogram.models.gateway.agents import engine
    return engine.disconnect(agent)


def test_claude_code_is_told_what_its_models_are(home) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    settings = home / ".claude" / "settings.json"
    before = {"theme": "dark", "env": {
        "ANTHROPIC_MODEL": "claude-opus-4-1", "CLAUDE_CODE_USE_VERTEX": "1", "CLAUDE_CODE_USE_BEDROCK": "0",
        "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME": "Mine", "ANTHROPIC_DEFAULT_FABLE_MODEL": "claude-fable-5"}}
    settings.write_text(json.dumps(before))
    row = _on()
    data = _json(settings)
    env = data["env"]
    # the main model on this computer's own file is said as a tier's alias
    assert data["model"] == "sonnet" and env["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "deepseek/deepseek-chat"
    # what would take Claude Code past the gateway, or name the user's own models, goes
    assert "ANTHROPIC_MODEL" not in env and "CLAUDE_CODE_USE_VERTEX" not in env
    assert env["CLAUDE_CODE_USE_BEDROCK"] == "0"  # a switch that is off stays
    assert "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME" not in env and "ANTHROPIC_DEFAULT_FABLE_MODEL" not in env
    caps = dict(part.split("=", 1) for part in env[cc.CAPS_ENV].split(";"))
    assert caps["openrouter/gpt-6"] == "effort" and "deepseek/deepseek-chat" not in caps
    assert caps["anthropic/claude-opus-5-5"] == "effort,xhigh_effort,max_effort"
    assert env[cc.REVIEW_ENV] == "0" and env[cc.SEARCH_ENV] == "true" and env[cc.OUTPUT_ENV] == "64000"
    # told its longest model's window, and to compact at 80% of half of it:
    # OpenProgram's limit of 400,000 tokens
    assert env[cc.CONTEXT_ENV] == "1000000"
    assert data["autoCompactWindow"] == 500_000 and env[cc.PCT_ENV] == "80"
    assert data["modelSettings"]["deepseek/deepseek-chat"]["autoCompactWindow"] == 128_000
    options = data[cc.PICKER]["options"]
    assert [o["model"] for o in options] == ["deepseek/deepseek-chat", "openrouter/gpt-6",
                                             "anthropic/claude-opus-5-5[1m]", "anthropic/claude-haiku-5-5"]
    assert options[0]["label"] == "DeepSeek Chat · deepseek"
    assert _json(home / ".claude.json") == {cc.ONBOARD_MARK: True}
    assert not row["config"]["drift"]

    _off()
    assert _json(settings) == before
    assert not (home / ".claude.json").exists()  # made for the mark alone: gone with it


def test_a_claude_main_on_anthropic_follows_its_haiku(home) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    _on(model="anthropic/claude-opus-5-5")
    env = _json(home / ".claude" / "settings.json")["env"]
    assert env["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "anthropic/claude-opus-5-5[1m]"
    assert env["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "anthropic/claude-haiku-5-5"
    assert cc.OUTPUT_ENV not in env  # a Claude main: Claude Code knows its reply
    assert cc.follow("fable", "anthropic/claude-fable-5") == "anthropic/claude-fable-5"


def test_the_users_own_values_stay_theirs(home) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    settings = home / ".claude" / "settings.json"
    mine = {"env": {cc.REVIEW_ENV: "1", cc.SEARCH_ENV: "", cc.CAPS_ENV: "x=effort", cc.OUTPUT_ENV: "9000"},
            cc.PICKER: {"options": [{"model": "mine"}]}}
    settings.write_text(json.dumps(mine))
    (home / ".claude.json").write_text(json.dumps({cc.ONBOARD_MARK: False}))
    _on()
    data = _json(settings)
    for key, value in mine["env"].items():
        assert data["env"][key] == value
    assert data[cc.PICKER] == mine[cc.PICKER] and _json(home / ".claude.json") == {cc.ONBOARD_MARK: False}
    _off()
    assert _json(settings) == mine


def test_the_first_run_mark_stays_once_claude_code_signed_in(home) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    _on()
    doc = _json(home / ".claude.json")
    doc["oauthAccount"] = {"emailAddress": "x"}
    (home / ".claude.json").write_text(json.dumps(doc))
    _off()
    assert _json(home / ".claude.json")[cc.ONBOARD_MARK] is True


def test_claude_code_and_desktops_code_tab_tell_one_file(home) -> None:
    """Both on: the file says both's models; either off, the other's alone (magpie desktopClaudeSync)."""
    from openprogram.models.gateway.agents import claude_code as cc
    from openprogram.models.gateway.agents import engine
    settings = home / ".claude" / "settings.json"
    settings.write_text('{"theme": "dark"}')
    (home / "Library" / "Application Support" / "Claude").mkdir(parents=True)

    def caps() -> dict:
        return dict(p.split("=", 1) for p in _json(settings)["env"][cc.CAPS_ENV].split(";"))

    _on("claude_desktop")
    desktop_only = caps()
    assert "openrouter/gpt-6" not in desktop_only and _json(settings)["env"][cc.EXPLORE_ENV] == "1"
    assert cc.REVIEW_ENV not in _json(settings)["env"]
    _on()
    both = caps()
    assert "openrouter/gpt-6" in both and set(desktop_only) <= set(both)
    assert _json(settings)["env"][cc.EXPLORE_ENV] == "1"
    assert not engine.status("claude_desktop")["config"]["drift"]
    assert not engine.status("claude_code")["config"]["drift"]
    _off()
    assert caps() == desktop_only and cc.REVIEW_ENV not in _json(settings)["env"]
    assert _json(settings)["env"].get("ANTHROPIC_BASE_URL") is None
    _on()
    _off("claude_desktop")
    assert cc.EXPLORE_ENV not in _json(settings)["env"] and "openrouter/gpt-6" in caps()
    _off()
    assert _json(settings) == {"theme": "dark"}
    # the other order: each puts back what was there before OpenProgram
    _on("claude_desktop")
    _on()
    _off()
    _off("claude_desktop")
    assert _json(settings) == {"theme": "dark"}


# WSL (wsl.go)

PROBE = ("home:/home/me\ndir:.claude\nbin:claude /home/me/.local/bin/claude\nbin:codex /mnt/c/Users/me/codex\n"
         "win:/mnt/c C:\nroute:default via 172.20.0.1 dev eth0\nnet:nat\n")


def test_a_distro_is_read_as_its_probe_says() -> None:
    from openprogram.models.gateway.agents import wsl
    distro = wsl.parse_probe("Debian", PROBE)
    assert distro is not None and distro.home == "/home/me" and distro.found(".claude")
    assert distro.found(bin="claude") and not distro.found(bin="codex")  # one on Windows' drive isn't the distro's
    assert distro.drives == {"/mnt/c": "C:"} and distro.gateway == "172.20.0.1" and distro.net == "nat"
    assert not distro.mirrored("") and distro.base("http://127.0.0.1:18100/gateway/anthropic", "") == \
        "http://172.20.0.1:18100/gateway/anthropic"
    mirrored = wsl.parse_probe("Ubuntu", "home:/root\nroute:default via 10.0.0.1 dev eth0\nnet:mirrored\n")
    assert mirrored.gateway == "" and mirrored.base("http://127.0.0.1:1/x", "") == "http://127.0.0.1:1/x"
    old = wsl.parse_probe("Old", "home:/root\nns:nameserver 172.30.0.1\n")
    assert old.gateway == "172.30.0.1" and old.mirrored("[wsl2]\nnetworkingMode = mirrored # x\n")
    assert wsl.parse_probe("Nobody", "net:nat\n") is None
    assert str(distro.where("/mnt/c/Users/me")).replace("\\", "/").endswith("C:/Users/me")
    assert 'echo dir:.claude' in wsl.probe_script({".claude"}, {"claude"})


@pytest.fixture
def distro(home, tmp_path, monkeypatch):
    from openprogram.models.gateway.agents import wsl
    root = tmp_path / "distro"
    (root / "home" / "me" / ".claude").mkdir(parents=True)
    found = wsl.parse_probe("Debian", PROBE)
    found.root = str(root)
    monkeypatch.setattr(wsl, "on", lambda: True)
    monkeypatch.setattr(wsl, "running", lambda: {"Debian": found})
    monkeypatch.setattr(wsl, "config", lambda: "")
    chmods = []
    monkeypatch.setattr(wsl.Distro, "chmod", lambda self, local: chmods.append(local))
    found.chmods = chmods
    return found


def test_claude_code_in_a_distro_is_a_row_of_its_own(distro) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    from openprogram.models.gateway.agents import find
    row = find("claude_code@wsl:Debian")
    assert row is not None and row.name == "Claude Code · WSL Debian" and row.installed()
    settings = distro.local("/home/me/.claude/settings.json")
    assert Path(row.path()) == settings
    assert "Windows' address on the WSL network" in row.notice()
    _on("claude_code@wsl:Debian")
    data = _json(settings)
    assert data["env"]["ANTHROPIC_BASE_URL"].startswith("http://172.20.0.1:18100/")
    assert data["model"] == "deepseek/deepseek-chat"  # another machine's file keeps the id
    assert _json(distro.local("/home/me/.claude.json")) == {cc.ONBOARD_MARK: True}
    assert settings in distro.chmods
    _off("claude_code@wsl:Debian")
    assert not settings.exists() and not distro.local("/home/me/.claude.json").exists()


def test_desktops_code_tab_tells_a_distros_claude_code(distro, monkeypatch) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    from openprogram.models.gateway.agents import claude_desktop as cd
    from openprogram.models.gateway.agents import desktop_dirs
    windows = SimpleNamespace(platform="win32")
    monkeypatch.setattr(cd, "sys", windows)
    monkeypatch.setattr(desktop_dirs, "sys", windows)
    monkeypatch.setattr(desktop_dirs, "store_packages", lambda: [])
    home = Path.home()
    monkeypatch.setenv("APPDATA", str(home / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "Local"))
    (home / "Local" / "AnthropicClaude").mkdir(parents=True)
    (home / "Local" / "AnthropicClaude" / "claude.exe").write_text("")
    settings = distro.local("/home/me/.claude/settings.json")
    settings.write_text('{"theme": "dark"}')
    _on("claude_desktop")
    env = _json(settings)["env"]
    assert env[cc.EXPLORE_ENV] == "1" and cc.CAPS_ENV in env and "ANTHROPIC_BASE_URL" not in env
    _off("claude_desktop")
    assert _json(settings) == {"theme": "dark"}


# Claude Desktop's subagent pick (desktop_subagent.go)

def test_a_subagent_pick_the_key_may_not_use_is_kept(home, monkeypatch) -> None:
    from openprogram.models.gateway import desktop, key_scope
    picks = {"model": "deepseek/deepseek-chat", "subagent_model": "openrouter/gpt-6", "subagent_effort": "high"}
    monkeypatch.setattr(desktop, "_picks", lambda: picks)
    monkeypatch.setattr(desktop, "subagent_of", lambda headers: "Explore")
    body = {"model": "deepseek/deepseek-chat", "max_tokens": 10, "tools": [{"name": "Bash"}],
            "messages": [{"role": "user", "content": "x"}]}
    monkeypatch.setattr(key_scope, "key_allows", lambda headers, model: "")
    moved = desktop.shape(dict(body), {})
    assert moved["model"] == "openrouter/gpt-6" and moved["output_config"]["effort"] == "high"
    monkeypatch.setattr(key_scope, "key_allows", lambda headers, model: key_scope.DISABLED)
    kept = desktop.shape(dict(body), {})
    assert kept["model"] == "deepseek/deepseek-chat" and kept["output_config"]["effort"] == "high"


# The Claude Code row's own fields (claude.go's effort, auto_mode, advisor,
# permission and status line fields, writeCompact and writePct)

def test_the_row_has_claude_codes_own_fields(home) -> None:
    from openprogram.models.gateway.agents import engine
    fields = {f["key"]: f for f in engine.status("claude_code")["fields"]}
    for key in ("effort", "compact_pct", "auto_mode", "advisor", "permission_mode", "statusline"):
        assert fields[key]["quiet"], key
    assert all(fields[k]["kept"] for k in ("effort", "compact_pct", "permission_mode", "statusline"))
    assert not fields["auto_mode"]["kept"] and not fields["advisor"]["kept"]
    assert "options" not in fields["auto_mode"] and "options" not in fields["advisor"]  # models
    assert [o["value"] for o in fields["permission_mode"]["options"]][-1] == "bypassPermissions"
    assert [o["value"] for o in fields["statusline"]["options"]] == ["on"]


def test_where_claude_code_compacts(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    monkeypatch.setattr(cc, "openprogram_percent", lambda: 85)
    settings = home / ".claude" / "settings.json"
    settings.write_text('{"theme": "dark"}')
    # each model's window told, OpenProgram's percent of it
    _on()
    env = _json(settings)["env"]
    assert env[cc.PCT_ENV] == "85" and cc.COMPACT_ENV not in env
    # the percent picked for Claude Code
    _on(compact_pct="60")
    assert _json(settings)["env"][cc.PCT_ENV] == "60"
    # a Claude main runs to its whole window
    _on(model="anthropic/claude-opus-5-5")
    assert cc.PCT_ENV not in _json(settings)["env"]
    _off()
    assert _json(settings) == {"theme": "dark"}
    # with no window told each model (the user's own), the main model's at OpenProgram's percent
    settings.write_text(json.dumps({"env": {cc.CONTEXT_ENV: "128000"}}))
    _on()
    env = _json(settings)["env"]
    assert env[cc.COMPACT_ENV] == str(128000 * 85 // 100) and cc.PCT_ENV not in env
    _off()
    # a percent of the user's own stays
    settings.write_text(json.dumps({"env": {cc.PCT_ENV: "70"}}))
    _on(compact_pct="60")
    assert _json(settings)["env"][cc.PCT_ENV] == "70"
    _off()
    assert _json(settings) == {"env": {cc.PCT_ENV: "70"}}


@pytest.mark.parametrize("stored", [{"auto_compact_token_limit": 0}, {"auto_compact_percent": 80}])
def test_claude_code_runs_to_openprograms_percent_with_no_token_limit(home, monkeypatch, stored) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    from openprogram.state import settings as state_settings
    monkeypatch.setattr(state_settings.user_config, "read_config", lambda: {"context": stored})
    _on()
    data = _json(home / ".claude" / "settings.json")
    assert data["autoCompactWindow"] == 1_000_000 and data["env"][cc.PCT_ENV] == "80"


def test_the_token_limit_leaves_the_users_own_choices(home) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    settings = home / ".claude" / "settings.json"
    # a percent picked for Claude Code, a Claude main, a window or percent of the user's own
    _on(compact_pct="60")
    assert _json(settings)["autoCompactWindow"] == 1_000_000
    _on(model="anthropic/claude-opus-5-5", compact_pct="")
    assert _json(settings)["autoCompactWindow"] == 1_000_000
    _off()
    settings.write_text(json.dumps({"autoCompactWindow": 900_000}))
    _on()
    assert _json(settings)["autoCompactWindow"] == 900_000
    _off()
    settings.write_text(json.dumps({"env": {cc.PCT_ENV: "70"}}))
    _on()
    assert _json(settings)["autoCompactWindow"] == 1_000_000
    _off()
    # with no window told, the main model's own is held to the limit
    own = cc.Own(main="x/long", tiers={})
    rows = [{"id": "x/long", "context_window": 1_000_000}, {"id": "x/short", "context_window": 200_000}]
    assert cc.compact_where(own, rows, False, False) == (400_000, 0)
    own.main = "x/short"
    assert cc.compact_where(own, rows, False, False) == (160_000, 0)


def test_auto_mode_and_advisor_models(home) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    from openprogram.models.gateway.agents.engine import AgentConfigError
    settings = home / ".claude" / "settings.json"
    settings.write_text(json.dumps({"env": {cc.ADVISOR_ENV: "0"}}))
    _on(auto_mode="openrouter/gpt-6", advisor="anthropic/claude-opus-5-5")
    data = _json(settings)
    assert data["env"][cc.AUTO_MODE_ENV] == "openrouter/gpt-6"
    assert data[cc.ADVISOR] == "anthropic/claude-opus-5-5[1m]"
    assert data["env"][cc.ADVISOR_ENV] == "0"  # the user's switch stays theirs
    _off()
    settings.write_text("{}")
    _on(advisor="openrouter/gpt-6")
    assert _json(settings)["env"][cc.ADVISOR_ENV] == "1"
    _on()  # unpicked: OpenProgram's advisor goes
    data = _json(settings)
    assert cc.ADVISOR not in data and cc.ADVISOR_ENV not in data["env"]
    _off()
    assert _json(settings) == {}
    # Claude Code won't run its classifier on these
    with pytest.raises(AgentConfigError):
        _on(auto_mode="anthropic/claude-opus-5-5")


def test_effort_is_the_users_own(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    from openprogram.models.gateway.agents import engine
    settings = home / ".claude" / "settings.json"
    settings.write_text('{"theme": "dark"}')
    _on(model="anthropic/claude-opus-5-5", effort="high")
    data = _json(settings)
    assert data["effortLevel"] == "high" and data["modelSettings"]["claude-opus-5-5"]["effortLevel"] == "high"
    assert engine.status("claude_code")["values"]["effort"] == "high"
    # max lasts a session in the file: every session asks for it in the env
    _on(model="anthropic/claude-opus-5-5", effort="max")
    assert _json(settings)["env"][cc.EFFORT_ENV] == "max"
    _on(model="anthropic/claude-opus-5-5", effort="low")
    data = _json(settings)
    assert cc.EFFORT_ENV not in data["env"] and data["modelSettings"]["claude-opus-5-5"]["effortLevel"] == "low"
    # the user's own setting: it outlives disconnecting
    _off()
    data = _json(settings)
    assert data["effortLevel"] == "low" and "env" not in data
    # Claude Code's own /effort since stands until it is picked anew
    data["effortLevel"] = "medium"
    settings.write_text(json.dumps(data))
    _on(model="anthropic/claude-opus-5-5", effort="low")
    assert _json(settings)["effortLevel"] == "medium"
    _off()
    # picked off the gateway too; none takes out what OpenProgram wrote
    engine.set_kept("claude_code", {"effort": "high"})
    assert _json(settings)["effortLevel"] == "high"
    engine.set_kept("claude_code", {"effort": ""})
    data = _json(settings)
    assert "effortLevel" not in data and "claude-opus-5-5" not in data.get("modelSettings", {})
    # max beside a level kept in the file: none takes out both
    _on(model="anthropic/claude-opus-5-5", effort="low")
    _on(model="anthropic/claude-opus-5-5", effort="max")
    _off()
    engine.set_kept("claude_code", {"effort": ""})
    data = _json(settings)
    assert "effortLevel" not in data and cc.EFFORT_ENV not in data.get("env", {})
    assert not data.get("modelSettings", {}).get("claude-opus-5-5")
    # a level the model doesn't take runs at the highest it does
    assert cc.clamp("max", cc.efforts_for("claude-opus-4-5")) == "high"
    assert cc.clamp("high", ()) == ""


def test_permission_mode_is_the_users_own(home) -> None:
    from openprogram.models.gateway.agents import claude_code as cc
    from openprogram.models.gateway.agents import engine
    settings = home / ".claude" / "settings.json"
    settings.write_text('{"permissions": {"allow": ["Bash(ls)"]}}')
    _on(permission_mode="bypassPermissions")
    data = _json(settings)
    assert data["permissions"] == {"allow": ["Bash(ls)"], "defaultMode": "bypassPermissions"}
    assert data[cc.BYPASS_CONSENT] is True
    _off()
    assert _json(settings)["permissions"]["defaultMode"] == "bypassPermissions"
    assert engine.status("claude_code")["values"]["permission_mode"] == "bypassPermissions"
    engine.set_kept("claude_code", {"permission_mode": "plan"})
    assert _json(settings)["permissions"]["defaultMode"] == "plan"
    engine.set_kept("claude_code", {"permission_mode": ""})
    assert "defaultMode" not in _json(settings)["permissions"]


def test_the_status_line(home) -> None:
    from openprogram.models.gateway.agents import claude_statusline as line
    from openprogram.models.gateway.agents import engine
    settings = home / ".claude" / "settings.json"
    settings.write_text("{}")
    _on(statusline="on")
    command = _json(settings)["statusLine"]["command"]
    assert line.ours(command) and line.MODULE in command and "--db" in command
    _off()
    assert line.ours(_json(settings)["statusLine"]["command"])  # outlives disconnecting
    assert engine.status("claude_code")["values"]["statusline"] == "on"
    engine.set_kept("claude_code", {"statusline": ""})
    assert "statusLine" not in _json(settings)
    # one of the user's own is never written over, and the switch isn't offered
    mine = {"statusLine": {"type": "command", "command": "~/.claude/hud.sh"}}
    settings.write_text(json.dumps(mine))
    engine.set_kept("claude_code", {"statusline": "on"})
    assert _json(settings) == mine
    fields = {f["key"]: f for f in engine.status("claude_code")["fields"]}
    assert "statusline" not in fields


def test_the_status_line_says_the_windows(tmp_path) -> None:
    import sqlite3

    from openprogram.models.gateway.agents import claude_statusline as line
    assert line.ours("/Apps/Open Program/python -I -m " + line.MODULE + " --db /x/usage.db")
    assert line.ours("'/Apps/Open Program/python' -I -m " + line.MODULE + " --db /x/usage.db")
    assert not line.ours("python -I -m " + line.MODULE + " && ~/more.sh")
    assert not line.ours("magpie statusline")
    assert line.command("C:\\Program Files\\OP\\python.exe", "C:\\u\\usage.db", windows=True).startswith(
        "'C:/Program Files/OP/python.exe' -I -m ")
    db = tmp_path / "usage.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE quota_snapshots (provider TEXT, account TEXT, limit_key TEXT, label TEXT, "
                 "unit TEXT, used REAL, lim REAL, remaining REAL, used_fraction REAL, window_minutes INTEGER, "
                 "resets_at REAL, source TEXT, status TEXT, fetched_at REAL)")
    rows = [("codex", "a", "primary", "5h", 0.62, 300, 9e9), ("codex", "a", "secondary", "Weekly", 0.41, 10080, 9e9),
            ("codex", "a", "rpm", "Req/min", 0.5, None, None), ("kimi", "b", "primary", "5h", 0.1, 300, 1.0)]
    conn.executemany("INSERT INTO quota_snapshots (provider, account, limit_key, label, used_fraction, "
                     "window_minutes, resets_at, unit, source, status, fetched_at) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?, 'percent', 'endpoint', 'ok', 0)", rows)
    conn.commit()
    conn.close()
    read = line._limits(db)
    # nothing served lately: every account with windows; one served: it alone, starred (magpie StatuslineCards)
    assert line.line(read, "codex/gpt-6") == "→ codex/gpt-6 | codex 5h 62% 7d 41% | kimi 5h 0%"
    assert line.line(read, "", served={("kimi", "b"): 1.0}, names={("kimi", "b"): "me@x.com"}) == "kimi me@x.com* 5h 0%"
    assert line.line(read, "", only=["kimi"]) == "kimi 5h 0%"
    assert line.session_model('{"model": {"id": "codex/gpt-6[1m]"}}') == "codex/gpt-6"


def test_client_settings_change_the_claude_cli_default_only(home):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes.settings.harness_models import register
    from openprogram.state.settings import set_setting, setting_value

    set_setting("harnesses.claude_code.model", "openrouter/gpt-6")
    app = FastAPI()
    register(app)
    client = TestClient(app)
    body = {"harness": "claude_code", "model": "deepseek/deepseek-chat"}
    result = client.put("/api/harnesses/models", json=body)
    assert result.status_code == 200, result.text
    row = result.json()
    assert row["model"] == body["model"] and row["config"]["applied"]
    assert not row["harness"]
    assert "ANTHROPIC_BASE_URL" in _json(home / ".claude" / "settings.json")["env"]
    assert setting_value("harnesses.claude_code.model") == "openrouter/gpt-6"
    result = client.put("/api/harnesses/models", json={"harness": "claude_code", "model": ""})
    assert result.status_code == 200 and not result.json()["config"]["applied"]
    assert setting_value("harnesses.claude_code.model") == "openrouter/gpt-6"


# No agent is given the gateway key; each gets one naming it

def test_no_agent_is_given_the_gateway_key(home) -> None:
    from openprogram.models.gateway.agents import all_agents, engine
    from openprogram.models.gateway.keys import agent_of_key, gateway_key
    for agent in all_agents():
        key = engine.agent_key(agent)
        assert key != gateway_key() and agent_of_key(key), agent.id


def test_claude_code_files_hold_a_key_naming_it(home) -> None:
    from openprogram.models.gateway.agents import claude_code, engine
    from openprogram.models.gateway.keys import agent_of_key, gateway_key
    engine.connect("claude_code", {"model": "deepseek/deepseek-chat"})
    settings = _json(claude_code.config_path())
    assert agent_of_key(settings["env"]["ANTHROPIC_AUTH_TOKEN"]) == "claude_code"
    launch = claude_code.launch_settings("deepseek/deepseek-chat", None, "chat-1")
    assert gateway_key() not in launch.read_text()
    assert agent_of_key(_json(launch)["env"]["ANTHROPIC_AUTH_TOKEN"]) == "claude_code"
