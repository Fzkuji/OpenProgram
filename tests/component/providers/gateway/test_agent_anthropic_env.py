"""Claude Code's parity pieces, after yetone/magpie's
``internal/agent/claude_dirs_test.go``, ``claude_subagent_test.go``,
``internal/gateway/claude_subagent_test.go`` and ``claude_launch_test.go``
(MIT License)."""
from __future__ import annotations

import json

import pytest

from tests.support.private_files import assert_owner_only

GW = "http://127.0.0.1:18100"
ROWS = [
    {"id": "deepseek/pro", "name": "Pro", "provider": "deepseek", "context_window": 128000, "max_tokens": 8000,
     "vision": False, "thinking_levels": ["none", "low", "medium", "high"], "default_thinking_level": "high"},
    {"id": "deepseek/flash", "name": "Flash", "provider": "deepseek", "context_window": 64000, "max_tokens": None,
     "vision": True, "thinking_levels": [], "default_thinking_level": None},
]
MODULES = ("codex", "claude_code")


@pytest.fixture
def home(tmp_path, monkeypatch):
    user = tmp_path / "home"
    user.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("USERPROFILE", str(user))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    from openprogram.models.gateway import address, agents, conversion
    monkeypatch.setattr(agents, "MODULES", MODULES)
    monkeypatch.setattr(address, "worker_base_url", lambda stable=False: GW)
    monkeypatch.setattr(conversion, "enabled_model_refs", lambda: [dict(row) for row in ROWS])
    from openprogram.models.gateway.agents import running
    monkeypatch.setattr(running, "list_running", lambda pattern: [])
    return user


def _json(path):
    return json.loads(path.read_text())


# Claude Code: more than one config folder (claude_dirs_test.go)

def test_claude_code_in_more_than_one_folder(home, monkeypatch) -> None:
    from openprogram.models.gateway.agents import all_agents, claude_code, engine, find
    (home / ".claude").mkdir()
    (home / ".claude" / "settings.json").write_text("{}")
    work = home / ".claude-work"
    work.mkdir()
    (work / "settings.json").write_text('{"theme": "dark"}')
    (home / ".claude2" / "projects" / "p").mkdir(parents=True)
    # not Claude Code's: another tool's folder, a file, a backup, the launch file's name
    (home / ".claude-code-router").mkdir()
    (home / ".claude-code-router" / "config.json").write_text("{}")
    (home / ".claude.json").write_text("{}")
    (home / ".claude.json.backup").write_text("{}")
    (home / ".claude-launch").mkdir()
    (home / ".claude-launch" / "settings.json").write_text("{}")

    rows = {a.id: a for a in claude_code.extra_agents()}
    assert set(rows) == {"claude_code#work", "claude_code#2"}
    assert "claude_code#work" in [a.id for a in all_agents()]
    row = find("claude_code#work")
    assert row.name == "Claude Code · work" and row.installed() and not row.harness and not row.ua

    engine.connect("claude_code#work", {"model": "deepseek/pro"})
    doc = _json(work / "settings.json")
    assert doc["env"]["ANTHROPIC_BASE_URL"] == GW + "/gateway/anthropic" and doc["theme"] == "dark"
    assert "env" not in _json(home / ".claude" / "settings.json")  # the default row is untouched
    engine.disconnect("claude_code#work")
    assert _json(work / "settings.json") == {"theme": "dark"}

    # with CLAUDE_CONFIG_DIR at one of them, the others (~/.claude too) are rows
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(work))
    assert {a.id for a in claude_code.extra_agents()} == {"claude_code#default", "claude_code#2"}


# Claude Code: subagents (claude_subagent_test.go, gateway/claude_subagent_test.go)

EXPLORE = {"model": "deepseek/pro", "max_tokens": 100, "tools": [{"name": "Read"}],
           "system": [{"type": "text", "text": "You are a file search specialist for Claude Code, …"}],
           "messages": [{"role": "user", "content": "find it"}]}


def test_claude_subagent_model_and_explore_turns(home) -> None:
    from openprogram.models.gateway import claude_subagent
    from openprogram.models.gateway.agents import engine
    (home / ".claude").mkdir()
    path = home / ".claude" / "settings.json"
    path.write_text('{"env": {"CLAUDE_CODE_SUBAGENT_MODEL": "inherit"}}')
    headers = {"x-claude-code-agent-id": "a1"}

    engine.connect("claude_code", {"model": "deepseek/pro"})
    # following the main model, the variable goes
    assert "CLAUDE_CODE_SUBAGENT_MODEL" not in _json(path)["env"]
    assert claude_subagent.subagent_model() == ""
    assert claude_subagent.move(EXPLORE, headers) is EXPLORE

    engine.connect("claude_code", {"model": "deepseek/pro", "subagent": "deepseek/flash"})
    assert _json(path)["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "deepseek/flash"
    assert claude_subagent.subagent_model() == "deepseek/flash"
    assert claude_subagent.move(EXPLORE, headers)["model"] == "deepseek/flash"
    # a lead's turn, a turn with no tools, a custom agent's prompt: left as asked
    assert claude_subagent.move(EXPLORE, {}) is EXPLORE
    assert claude_subagent.move({**EXPLORE, "tools": []}, headers)["model"] == "deepseek/pro"
    custom = {**EXPLORE, "system": "You are my reviewer."}
    assert claude_subagent.move(custom, headers) is custom

    # the user's own value isn't the gateway's to read, nor settings sent elsewhere
    doc = _json(path)
    doc["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] = "inherit"
    path.write_text(json.dumps(doc))
    assert claude_subagent.subagent_model() == ""
    doc["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] = "deepseek/flash"
    doc["env"]["ANTHROPIC_BASE_URL"] = "https://api.example.com"
    path.write_text(json.dumps(doc))
    assert claude_subagent.subagent_model() == ""

    engine.connect("claude_code", {"model": "deepseek/pro"})
    engine.disconnect("claude_code")
    assert _json(path)["env"]["CLAUDE_CODE_SUBAGENT_MODEL"] == "inherit"


# Claude Code: OpenProgram's own chats on the gateway (claude_launch_test.go)

def test_claude_code_harness_runs_on_a_launch_file(home, monkeypatch) -> None:
    from types import SimpleNamespace

    from openprogram.models.gateway.agents import claude_code
    monkeypatch.setattr("openprogram.models.gateway.address.anthropic_base_url",
                        lambda stable=False: GW + "/gateway/anthropic")
    path = claude_code.launch_settings("openprogram:deepseek/pro", {"haiku": "deepseek/flash"}, "s1:main")
    doc = _json(path)
    assert doc["model"] == "deepseek/pro" and doc["env"]["ANTHROPIC_BASE_URL"] == GW + "/gateway/anthropic"
    assert doc["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "deepseek/flash"
    # what could take a request past the gateway is blanked over the user's own
    assert all(doc["env"][name] == "" for name in claude_code.LAUNCH_BLANKS)
    assert_owner_only(path)
    assert not (home / ".claude" / "settings.json").exists()
    # each chat has its own file, named by the header its requests carry
    other = claude_code.launch_settings("openprogram:deepseek/flash", {}, "s2:main")
    assert other != path and _json(path)["model"] == "deepseek/pro"
    launch = claude_code.launch_id("s1:main")
    assert doc["env"]["ANTHROPIC_CUSTOM_HEADERS"] == f"{claude_code.LAUNCH_HEADER}: {launch}"
    with pytest.raises(ValueError):
        claude_code.launch_path("../x")

    from openprogram.runtime.harnesses.claude_code import engine as cc_engine
    monkeypatch.setattr("openprogram.state.settings.setting_value", lambda key: {})
    turn = object.__new__(cc_engine.ClaudeTurn)
    turn.machine = None  # this computer
    turn.cwd = None
    turn.model_id = "openprogram:deepseek/pro"
    turn.req = SimpleNamespace(thinking_effort=None, permission_mode="bypass", session_id="s1")
    monkeypatch.setattr(turn.__class__, "_listed_efforts", lambda self: None)
    monkeypatch.setattr(turn.__class__, "_chat_key", lambda self: "s1:main")
    argv = turn._launch("claude", [], None)
    assert argv[argv.index("--settings") + 1] == str(path)
    assert argv[argv.index("--model") + 1] == "deepseek/pro"
    # another model is another process: its launch file was read at start
    marker = turn._gateway_marker()
    turn.model_id = "openprogram:deepseek/flash"
    assert turn._gateway_marker() != marker


def test_claude_launch_subagent_reads_the_chats_file(home, monkeypatch) -> None:
    from openprogram.models.gateway import claude_subagent
    from openprogram.models.gateway.agents import claude_code
    monkeypatch.setattr("openprogram.models.gateway.address.anthropic_base_url",
                        lambda stable=False: GW + "/gateway/anthropic")
    claude_code.launch_settings("openprogram:deepseek/pro", {"subagent": "deepseek/flash"}, "s1:main")
    claude_code.launch_settings("openprogram:deepseek/pro", {}, "s2:main")
    (home / ".claude").mkdir()
    # the user's own file, also on the gateway, isn't the launch chats' to follow
    (home / ".claude" / "settings.json").write_text(json.dumps({"env": {
        "ANTHROPIC_BASE_URL": GW + "/gateway/anthropic", "CLAUDE_CODE_SUBAGENT_MODEL": "deepseek/pro"}}))
    one = {"x-claude-code-agent-id": "a", claude_code.LAUNCH_HEADER: claude_code.launch_id("s1:main")}
    two = {"x-claude-code-agent-id": "a", claude_code.LAUNCH_HEADER: claude_code.launch_id("s2:main")}
    assert claude_subagent.subagent_model(one) == "deepseek/flash"
    assert claude_subagent.subagent_model(two) == ""
    assert claude_subagent.subagent_model({claude_code.LAUNCH_HEADER: "../../x"}) == ""
    assert claude_subagent.subagent_model({}) == "deepseek/pro"


# ClaudeLaunchAfter (claude_launch_test.go)

def test_claude_launch_after_restores_the_users_model(home) -> None:
    from openprogram.models.gateway.agents import claude_code
    (home / ".claude").mkdir()
    path = home / ".claude" / "settings.json"
    path.write_text(json.dumps({"model": "opus", "theme": "dark"}))
    was = claude_code.launch_before()
    # Claude Code's own 1M rewrite at start goes back
    path.write_text(json.dumps({"model": "opus[1m]", "theme": "dark"}))
    claude_code.launch_after(was)
    assert _json(path) == {"model": "opus", "theme": "dark"}
    # a /model pick of OpenProgram's goes back; a Claude model of the user's stays
    path.write_text(json.dumps({"model": "deepseek/pro", "theme": "dark"}))
    claude_code.launch_after(was)
    assert _json(path)["model"] == "opus"
    path.write_text(json.dumps({"model": "sonnet"}))
    claude_code.launch_after(was)
    assert _json(path)["model"] == "sonnet"
    # no model before: the pick is taken out
    path.write_text("{}")
    was = claude_code.launch_before()
    path.write_text(json.dumps({"model": "deepseek/flash"}))
    claude_code.launch_after(was)
    assert _json(path) == {}
    # the user's file on the gateway: a pick of its models is one plain claude runs
    path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": GW + "/gateway/anthropic"},
                                "model": "deepseek/flash"}))
    claude_code.launch_after(was)
    assert _json(path)["model"] == "deepseek/flash"


def test_gateway_asks_the_provider_to_search(home, monkeypatch) -> None:
    """Anthropic's web_search server tool asks a provider that searches to;
    a tool_choice naming it is no function's to force."""
    from openprogram.models.gateway import conversion, messages
    from openprogram.models.providers.types import Model
    model = Model(id="m", name="m", api="anthropic-messages", provider="anthropic", base_url="",
                  context_window=1000, max_tokens=100)
    monkeypatch.setattr(conversion, "lookup_model", lambda ref: model)
    body = {"model": "anthropic/m", "max_tokens": 10, "messages": [{"role": "user", "content": "news?"}],
            "tools": [{"type": "web_search_20250305", "name": "web_search", "max_uses": 5}],
            "tool_choice": {"type": "tool", "name": "web_search"}}
    monkeypatch.setattr(conversion, "searches", lambda m: True)
    _, context, options, _ = messages.parse_request(body)
    assert options.web_search is True and options.tool_choice is None and not context.tools
    monkeypatch.setattr(conversion, "searches", lambda m: False)
    assert messages.parse_request(body)[2].web_search is None
    assert messages.parse_request({**body, "tools": []})[2].tool_choice == {"type": "function", "name": "web_search"}


def test_registry_rows(home) -> None:
    from openprogram.models.gateway.agents import find
    assert [f.key for f in find("claude_code").fields][:6] == ["model", "opus", "sonnet", "haiku", "fable", "subagent"]
