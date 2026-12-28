"""Updates, undo, previews, and the kinds that are more than one file: hooks, plugins, rules, projects, models."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from openprogram.operations import app_import
from openprogram.operations.app_import import models
from openprogram.operations.app_import.rules import claude_rule, codex_rules
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.policy import match_rule

from tests.support.app_setup import KEY, _claude, _digests, _items, _statuses, _write, home, state  # noqa: F401


def _config(state: Path) -> dict:
    path = state / "config.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def _servers(state: Path) -> dict:
    return json.loads((state / "mcp_servers.json").read_text(encoding="utf-8"))["servers"]


# --- permission rules ---------------------------------------------------------

def test_claude_codes_rules_mean_the_same_here(home):  # noqa: F811
    claude = home / ".claude"
    assert claude_rule("Bash(git push:*)") == ["bash(git push:*)"]
    assert claude_rule("mcp__github__delete") == ["github__delete"] and claude_rule("mcp__github") == ["github__*"]
    assert claude_rule("WebFetch(domain:example.com)") == ["web_fetch(domain:example.com)"]
    assert claude_rule("WebSearch") == ["web_search"] and claude_rule("Edit") == ["edit", "write", "apply_patch"]
    deny = PermissionRules(deny=[*claude_rule("Read(~/.ssh/**)"), *claude_rule("Read(.env)"),
                                 *claude_rule("Edit(/locked)", "deny", claude)])
    denied = lambda tool, path: match_rule(deny, tool, {"path": str(path), "file_path": str(path)})[0]  # noqa: E731
    assert denied("read", home / ".ssh" / "id_rsa") == "deny" and denied("read", home / "work" / ".env") == "deny"
    assert denied("write", claude / "locked" / "x.txt") == "deny" and denied("read", home / "work" / "a.txt") is None
    allow = PermissionRules(allow=claude_rule("Read(~/work/**)", "allow"))
    (home / "work").mkdir()
    assert match_rule(allow, "read", {"path": str(home / "work" / "a.txt"), "file_path": str(home / "work" / "a.txt")})[0] == "allow"


def test_a_rule_that_would_allow_more_here_is_left_out():
    for rule in ("Read(src/**)", "Edit(~/a/*.txt)", "Skill(deploy)", "Agent(x)", 3, "Unknown", "Write(x)"):
        assert claude_rule(rule, "allow") == []


def test_codexs_rules_are_read_and_never_run():
    text = ('import os\nprefix_rule(\n    pattern = ["git", ["push", "fetch"]],\n    decision = "prompt",\n'
            '    match = ["git push"],\n)\nprefix_rule(pattern=["rm", "-rf"], decision="forbidden")\n'
            'prefix_rule(pattern=["echo", "a b"])\nprefix_rule(pattern=[os.name])\nprefix_rule(pattern=["ls"])\n')
    assert codex_rules(text) == ({"deny": ["bash(rm -rf:*)"], "ask": ["bash(git push:*)", "bash(git fetch:*)"],
                                  "allow": ["bash(ls:*)"]}, 2)


# --- hooks ----------------------------------------------------------------------

def test_hooks_are_copied_with_their_tools_and_taken_back(home, state):  # noqa: F811
    _write(home / ".claude" / "settings.json", json.dumps({"hooks": {
        "PreToolUse": [{"matcher": "Bash|Edit", "hooks": [
            {"type": "command", "command": "~/check.sh", "timeout": 5},
            {"type": "command", "command": "x", "if": "Bash(git *)"}, {"type": "agent", "prompt": "p"}]}],
        "Stop": [{"hooks": [{"type": "http", "url": "https://a.example/h", "headers": {"Authorization": f"Bearer {KEY}"}}]}],
        "WorktreeCreate": [{"hooks": [{"command": "y"}]}]}}))
    mine = {"command": "mine"}
    from openprogram.state.settings import set_setting
    assert not set_setting("hooks", {"tool.before": [mine]}).get("error")
    scan = app_import.scan()
    found = {i["name"]: i for i in scan["items"]}
    assert set(found) == {"~/check.sh", "x", "https://a.example/h"} and not found["~/check.sh"]["suggested"]
    assert found["x"]["detail"] == "PreToolUse · Bash|Edit · Bash(git *)"
    assert scan["left_out"] == [
        {"app": "claude-code", "app_label": "Claude Code", "kind": "hook", "count": 2, "reason": "hook_kind"}]
    assert found["https://a.example/h"]["secrets"] and KEY not in json.dumps(scan)
    ids = [i["id"] for i in found.values() if i["name"] != "x"]
    outcome = app_import.bring(ids)
    assert next(r for r in outcome["results"] if r["status"] == "failed")["code"] == "hook_secret"
    assert sorted(_statuses(outcome).values()) == ["added", "failed"]
    assert _config(state)["hooks"]["tool.before"] == [
        mine, {"command": "~/check.sh", "matcher": "Bash|Edit", "timeout": 5}]
    app_import.bring(ids, ids)
    assert _config(state)["hooks"]["turn.stop"][0]["headers"]["Authorization"] == f"Bearer {KEY}"
    assert {i["state"] for i in _items().values() if i["name"] != "x"} == {"present"}
    app_import.undo()
    assert app_import.undo(outcome["run"])["results"][0]["status"] == "undone"
    assert _config(state)["hooks"] == {"tool.before": [mine]}


def _one_hook(home: Path, command: str) -> dict:  # noqa: F811
    _write(home / ".claude" / "settings.json", json.dumps({"hooks": {
        "PreToolUse": [{"matcher": "Bash", "hooks": [{"command": command}]}]}}))
    [item] = _items().values()
    return item


def test_a_hook_that_changed_there_takes_the_place_of_its_copy(home, state):  # noqa: F811
    app_import.bring([_one_hook(home, "check --old")["id"]])
    from openprogram.state.settings import set_setting
    kept = _config(state)["hooks"]["tool.before"][0]
    # Switched off here: still the same hook, and the update stays off.
    set_setting("hooks", {"tool.before": [{**kept, "enabled": False}, {"command": "mine"}]})
    assert _one_hook(home, "check --old")["state"] == "present"
    item = _one_hook(home, "check --new")
    assert item["state"] == "update" and not item["suggested"]
    assert "-  \"command\": \"check --old\"" in app_import.preview(item["id"])["parts"][0]["diff"]
    assert _statuses(app_import.bring([item["id"]])) == {item["id"]: "updated"}
    entries = _config(state)["hooks"]["tool.before"]
    assert [(e["command"], e.get("enabled", True)) for e in entries] == [("check --new", False), ("mine", True)]
    app_import.undo()
    entries = _config(state)["hooks"]["tool.before"]
    assert [(e["command"], e.get("enabled", True)) for e in entries] == [("check --old", False), ("mine", True)]


def test_a_skill_of_a_plugin_is_no_copy_of_an_import(home, state, monkeypatch):  # noqa: F811
    from types import SimpleNamespace

    from openprogram.extensions.skills import loader

    text = "---\nname: docx\ndescription: Word files.\n---\nOne.\n"
    plugin = _write(state / "plugins" / "office" / "skills" / "docx" / "SKILL.md", text)
    monkeypatch.setattr(loader, "all_skills", lambda: [SimpleNamespace(name="docx", path=str(plugin))])
    source = _write(home / ".claude" / "skills" / "docx" / "SKILL.md", text)
    _write(home / ".claude" / "CLAUDE.md", "Use tabs.\n")
    assert _items()["claude-code/skill/docx"]["state"] == "present"
    app_import.bring(["claude-code/instructions/CLAUDE.md", "claude-code/skill/docx"])

    source.write_text(text.replace("One.", "Two."), encoding="utf-8")
    item = _items()["claude-code/skill/docx"]
    assert (item["state"], item["target"], item["suggested"]) == ("taken", "docx-claude-code", False)
    assert _statuses(app_import.bring([item["id"]])) == {item["id"]: "added"}
    assert "Two." in (state / "skills" / "docx-claude-code" / "SKILL.md").read_text(encoding="utf-8")
    assert "One." in plugin.read_text(encoding="utf-8")


def test_records_saved_before_a_failure_can_be_taken_back(home, state, monkeypatch):  # noqa: F811
    from openprogram.models.gateway.mcp import memory
    from openprogram.state.memory import store

    _write(home / ".codex" / "memories" / "MEMORY.md", "\n\n".join(f"# H{n}\n\nFact {n}." for n in range(3)))
    monkeypatch.setattr(memory, "RECORDS_AT_ONCE", 2)
    save, calls = memory.save_records, []

    def second_fails(caller, texts, kind):
        calls.append(texts)
        if len(calls) == 2:
            raise OSError("another writer holds the memory")
        return save(caller, texts, kind)

    monkeypatch.setattr(memory, "save_records", second_fails)
    ident = "codex/memory/memories"
    outcome = app_import.bring([ident])
    [row] = outcome["results"]
    assert (row["status"], row["code"]) == ("failed", "memory_partly")
    assert (row["values"]["saved"], row["values"]["records"]) == ("2", "3") and "another writer" in row["error"]
    assert _items()[ident]["detail"] == "1", "the rest is offered again"
    facts = store.ensure() / "topics" / memory.KIND_TOPICS[memory.FACT]
    assert "Fact 0" in facts.read_text(encoding="utf-8")

    assert _statuses(app_import.undo(outcome["run"])) == {ident: "undone"}
    assert not facts.exists() or "Fact" not in facts.read_text(encoding="utf-8")
    assert _items()[ident]["detail"] == "3"


def test_cursors_hooks_keep_their_event_and_their_folder(home, state):  # noqa: F811
    _write(home / ".cursor" / "hooks.json", json.dumps({"version": 1, "hooks": {
        "beforeShellExecution": [{"command": "./guard.sh", "matcher": "curl|wget", "failClosed": True}],
        "stop": [{"command": "./again.sh", "loop_limit": None}],
        "afterAgentThought": [{"command": "./no.sh"}]}}))
    scan = app_import.scan()
    assert scan["left_out"] == [
        {"app": "cursor", "app_label": "Cursor", "kind": "hook", "count": 1, "reason": "hook_kind"}]
    assert not [i for i in scan["items"] if i["suggested"]]
    app_import.bring([i["id"] for i in scan["items"]])
    folder = str(home / ".cursor")
    assert _config(state)["hooks"] == {
        "tool.before": [{"command": "./guard.sh", "cursor_event": "beforeShellExecution", "cwd": folder,
                         "matcher": "curl|wget", "fail_closed": True}],
        "turn.stop": [{"command": "./again.sh", "cursor_event": "stop", "cwd": folder, "loop_limit": None}]}
    assert {i["state"] for i in _items().values()} == {"present"}


def test_an_import_cut_off_in_the_middle_is_listed_and_can_be_undone(home, state, monkeypatch):  # noqa: F811
    from openprogram.operations.app_import import writers
    for name in ("one", "two"):
        _write(home / ".claude" / "skills" / name / "SKILL.md", f"---\nname: {name}\ndescription: d\n---\nText.\n")
    put, made = writers.Skills.put, []

    def dies_at_the_second(self, *given):
        if made:
            raise KeyboardInterrupt  # As the end of the process: nothing after it runs.
        made.append(1)
        return put(self, *given)

    monkeypatch.setattr(writers.Skills, "put", dies_at_the_second)
    with pytest.raises(KeyboardInterrupt):
        app_import.bring(list(_items()))
    monkeypatch.setattr(writers.Skills, "put", put)
    [run] = app_import.history()
    assert [item["name"] for item in run["items"]] == ["one"]
    assert {i["name"]: i["state"] for i in _items().values()} == {"one": "present", "two": "new"}
    app_import.undo()
    assert not (state / "skills" / "one").exists()


def test_a_skill_with_a_repository_of_ones_own_is_not_removed(home, state):  # noqa: F811
    for name in ("one", "two"):
        _write(home / ".claude" / "skills" / name / "SKILL.md", f"---\nname: {name}\ndescription: d\n---\nText.\n")
    app_import.bring(list(_items()))
    history = _write(state / "skills" / "one" / ".git" / "HEAD", "ref: refs/heads/main\n")
    _write(state / "skills" / "two" / "__pycache__" / "run.pyc", "")
    outcome = app_import.undo()
    assert {row["name"]: row["status"] for row in outcome["results"]} == {"one": "kept", "two": "undone"}
    assert history.is_file() and not (state / "skills" / "two").exists()


# --- plugins --------------------------------------------------------------------

@pytest.fixture
def plugins(state, monkeypatch):  # noqa: F811
    from openprogram.extensions.plugins import loader
    monkeypatch.setattr(loader, "_plugins", {})
    yield loader
    for plugin in list(loader._plugins.values()):
        if plugin.loaded:
            loader._deactivate(plugin)


def _installed(home: Path, version: str, body: str) -> Path:  # noqa: F811
    root = home / ".claude" / "plugins"
    folder = root / "cache" / "market" / "tidy-tools" / version
    _write(folder / "skills" / "tidy" / "SKILL.md", f"---\nname: tidy\ndescription: Tidies.\n---\n{body}\n")
    _write(root / "installed_plugins.json", json.dumps({"version": 2, "plugins": {"tidy-tools@market": [
        {"scope": "user", "installPath": str(folder), "version": version}]}}))
    _write(home / ".claude" / "settings.json", json.dumps({
        "enabledPlugins": {"tidy-tools@market": True},
        "pluginConfigs": {"tidy-tools@market": {"options": {"site": "eu"}}}}))
    return folder


def test_a_plugin_is_copied_updated_and_taken_back(home, state, plugins):  # noqa: F811
    folder = _installed(home, "1.0.0", "One.")
    ident = "claude-code/plugin/tidy-tools@market"
    item = _items()[ident]
    assert item["name"] == "tidy-tools" and item["detail"] == "skills" and item["suggested"]
    before = _digests(home)
    assert _statuses(app_import.bring([ident])) == {ident: "added"} and _digests(home) == before
    copy = state / "plugins" / "tidy-tools"
    plugins.rescan()
    assert plugins.get_plugin("tidy-tools").enabled
    plugins.load_enabled()
    from openprogram.extensions.skills.loader import all_skills
    assert "One." in Path(next(s.path for s in all_skills() if s.name == "tidy")).read_text(encoding="utf-8")
    assert json.loads((state / "plugin-options" / "tidy-tools.json").read_text(encoding="utf-8")) == {"site": "eu"}
    assert _items()[ident]["state"] == "present"

    _installed(home, "1.1.0", "Two.")
    item = _items()[ident]
    assert item["state"] == "update" and item["suggested"]
    second = app_import.bring([ident])
    assert _statuses(second) == {ident: "updated"}
    assert "Two." in (copy / "skills" / "tidy" / "SKILL.md").read_text(encoding="utf-8")
    assert app_import.undo()["results"][0]["status"] == "undone"
    assert "One." in (copy / "skills" / "tidy" / "SKILL.md").read_text(encoding="utf-8")
    assert app_import.undo()["results"][0]["status"] == "undone"
    assert not copy.exists() and folder.is_dir()
    plugins.rescan()
    assert plugins.get_plugin("tidy-tools") is None


def test_a_plugin_with_a_repository_of_ones_own_is_not_removed(home, state, plugins):  # noqa: F811
    _installed(home, "1.0.0", "One.")
    app_import.bring(["claude-code/plugin/tidy-tools@market"])
    history = _write(state / "plugins" / "tidy-tools" / ".git" / "HEAD", "ref: refs/heads/main\n")
    assert app_import.undo()["results"][0]["status"] == "kept" and history.is_file()


def test_a_plugin_whose_parts_the_marketplace_names_and_one_from_codex(home, plugins):  # noqa: F811
    root = home / ".claude" / "plugins"
    folder = root / "cache" / "market" / "docs" / "1"
    _write(folder / "documents" / "xlsx" / "SKILL.md", "---\nname: xlsx\ndescription: x\n---\nX\n")
    _write(root / "installed_plugins.json", json.dumps({"plugins": {"docs@market": [{"installPath": str(folder)}]}}))
    _write(root / "marketplaces" / "market" / ".claude-plugin" / "marketplace.json", json.dumps({"plugins": [
        {"name": "docs", "strict": False, "source": "./", "skills": ["./documents/xlsx"]}]}))
    _write(home / ".codex" / "config.toml", '[plugins."sites@openai"]\nenabled = true\n')
    codex = home / ".codex" / "plugins" / "cache" / "openai" / "sites" / "2.0"
    _write(codex / "plugin.json", json.dumps({"name": "sites", "version": "2.0"}))
    _write(codex / "mcp.json", json.dumps({"mcpServers": {"sites": {"command": "node"}}}))
    items = _items()
    # Switched off in Claude Code: offered, not ticked, and not switched on here.
    assert not items["claude-code/plugin/docs@market"]["suggested"]
    assert items["codex/plugin/sites@openai"]["detail"] == "MCP servers"
    assert not items["codex/plugin/sites@openai"]["suggested"]
    app_import.bring(["claude-code/plugin/docs@market", "codex/plugin/sites@openai"])
    plugins.rescan()
    assert not plugins.get_plugin("docs").enabled and plugins.get_plugin("sites").enabled
    assert plugins.get_plugin("docs").manifest.entrypoints["skills"] == ["./documents/xlsx"]
    assert plugins.get_plugin("sites").manifest.entrypoints["mcpServers"] == "./mcp.json"


def test_another_plugin_of_the_name_stays(home, state, plugins):  # noqa: F811
    _installed(home, "1.0.0", "One.")
    mine = _write(state / "plugins" / "tidy-tools" / "plugin.json", '{"name": "tidy-tools", "skills": "./s"}')
    ident = "claude-code/plugin/tidy-tools@market"
    assert _items()[ident]["state"] == "taken"
    assert _statuses(app_import.bring([ident])) == {ident: "failed"} and mine.is_file()


# --- what is for one project -----------------------------------------------------

def test_a_projects_servers_and_rules_are_for_that_project_only(home, state):  # noqa: F811
    from openprogram.extensions.mcp.config import load_configs
    from openprogram.runtime.context.prompt_assembly import project_rules
    from openprogram.state.store.project import project_store

    work = home / "work"
    _write(work / ".mcp.json", json.dumps({"mcpServers": {"db": {"command": "db", "args": ["--ro"]}}}))
    _write(work / ".cursor" / "rules" / "style.mdc", "---\nglobs: *.ts\nalwaysApply: false\n---\nUse tabs.\n")
    _write(work / "AGENTS.md", "Read already.\n")
    _write(home / ".claude.json", json.dumps({"mcpServers": {"db": {"command": "other"}}, "projects": {
        work.as_posix(): {"mcpServers": {"local": {"command": "run", "cwd": "tools"}}}}}))
    items = _items()
    server = f"projects/mcp/.mcp.json/db@{work.resolve()}"
    rule = f"projects/rule_file/.cursor/rules/style.mdc@{work.resolve()}"
    local = f"claude-code/mcp/local@{work.as_posix()}"
    assert {server, rule, local} <= items.keys()
    assert not any(items[i]["suggested"] for i in (server, rule, local))
    assert items[rule]["notes"] == [{"code": "rule_files"}] and items[rule]["folder"] == str(work.resolve())
    outcome = app_import.bring(["claude-code/mcp/db", server, rule, local])
    assert set(_statuses(outcome).values()) == {"added"}
    project = next(p for p in project_store.list_projects() if Path(p.path) == work.resolve())
    configs = {c.name: c for c in load_configs()}
    assert configs["db"].projects == [] and configs["db-work"].projects == [project.id]
    assert configs["db-work"].cwd == str(work.resolve())
    assert configs["local"].projects == [project.id] and Path(configs["local"].cwd) == work / "tools"
    assert project_rules.chosen_paths(project.id) == [".cursor/rules/style.mdc"]
    assert {i["state"] for i in _items().values()} == {"present"}
    assert {r["status"] for r in app_import.undo()["results"]} == {"undone"}
    assert load_configs() == [] and project_rules.chosen_paths(project.id) == []


# --- servers --------------------------------------------------------------------

def test_claude_desktops_servers_and_one_that_needs_a_sign_in(home, state):  # noqa: F811
    from openprogram.models.gateway.agents import desktop_dirs
    folder = desktop_dirs.find().data
    assert str(folder).startswith(str(home))
    _write(folder / "claude_desktop_config.json", json.dumps({"mcpServers": {
        "files": {"command": "npx", "args": ["files"]}, "openprogram": {"command": "openprogram"}}}))
    _write(home / ".cursor" / "mcp.json", json.dumps({"mcpServers": {
        "notes": {"url": "https://notes.example/mcp"}, "keyed": {"url": "https://k.example/mcp", "headers": {"X-Key": "a"}}}}))
    items = _items()
    assert "claude-desktop/mcp/files" in items and "claude-desktop/mcp/openprogram" not in items
    assert items["cursor/mcp/notes"]["notes"] == [{"code": "sign_in"}] and items["cursor/mcp/keyed"]["notes"] == []
    app_import.bring(items)
    assert _servers(state)["notes"]["auth"]["kind"] == "oauth" and _servers(state)["keyed"]["auth"] == {"kind": "none"}


def test_a_changed_server_keeps_what_was_set_for_it_here(home, state):  # noqa: F811
    source = home / ".claude.json"
    server = {"command": "npx", "args": ["github@1"], "env": {"GITHUB_TOKEN": KEY}}
    _write(source, json.dumps({"mcpServers": {"github": server}}))
    ident = "claude-code/mcp/github"
    app_import.bring([ident])
    path = state / "mcp_servers.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["servers"]["github"].update(env={"GITHUB_TOKEN": "typed-here"}, enabled=True)
    path.write_text(json.dumps(stored), encoding="utf-8")
    assert _items()[ident]["state"] == "present"
    _write(source, json.dumps({"mcpServers": {"github": {**server, "args": ["github@2"]}}}))
    item = _items()[ident]
    assert item["state"] == "update" and item["suggested"] and not any(n["code"] == "edited" for n in item["notes"])
    preview = app_import.preview(ident)
    assert "+    \"github@2\"" in preview["parts"][0]["diff"]
    assert KEY not in json.dumps(preview) and "typed-here" not in json.dumps(preview)
    outcome = app_import.bring([ident])
    assert _statuses(outcome) == {ident: "updated"} and outcome["servers"] == ["github"]
    now = _servers(state)["github"]
    assert now["command"] == ["npx", "github@2"] and now["env"] == {"GITHUB_TOKEN": "typed-here"} and now["enabled"]
    assert app_import.undo()["servers"] == ["github"]
    assert _servers(state)["github"]["command"] == ["npx", "github@1"]


# --- updates and undo ----------------------------------------------------------------

def test_a_skill_that_changed_there_is_an_update_and_one_edited_here_is_not_ticked(home, state):  # noqa: F811
    _claude(home)
    ident = "claude-code/skill/tidy"
    app_import.bring([ident])
    source = home / ".claude" / "skills" / "tidy" / "SKILL.md"
    copy = state / "skills" / "tidy" / "SKILL.md"
    source.write_text("---\nname: tidy\ndescription: Tidies.\n---\nTidy well.\n", encoding="utf-8")
    item = _items()[ident]
    assert (item["state"], item["target"], item["suggested"]) == ("update", "tidy", True)
    assert "+Tidy well." in app_import.preview(ident)["parts"][0]["diff"]
    app_import.bring([ident])
    assert "Tidy well." in copy.read_text(encoding="utf-8") and not (state / "skills" / "tidy-claude-code").exists()
    assert app_import.undo()["results"][0]["status"] == "undone"
    assert copy.read_text(encoding="utf-8").endswith("Tidy.\n") and (copy.parent / "run.sh").is_file()

    copy.write_text("---\nname: tidy\n---\nMine now.\n", encoding="utf-8")
    item = _items()[ident]
    assert item["state"] == "update" and {"code": "edited"} in item["notes"] and not item["suggested"]
    assert app_import.undo()["results"][0]["status"] == "kept" and "Mine now." in copy.read_text(encoding="utf-8")


def test_a_copy_from_before_the_record_is_updated_and_not_doubled(home, state):  # noqa: F811
    _claude(home)
    app_import.bring(["claude-code/skill/tidy"])
    (state / "imports" / "app-setup.json").unlink()
    app_import.bring(["claude-code/command/git/commit.md"])
    source = home / ".claude" / "skills" / "tidy" / "SKILL.md"
    source.write_text(source.read_text(encoding="utf-8") + "More.\n", encoding="utf-8")
    item = _items()["claude-code/skill/tidy"]
    assert (item["state"], item["target"]) == ("update", "tidy")


def test_an_import_is_taken_back_whole_and_not_offered_again(home, state):  # noqa: F811
    _claude(home)
    _write(state / "AGENTS.md", "My own line.\n")
    outcome = app_import.bring(_items())
    assert set(_statuses(outcome).values()) == {"added"}
    run, = app_import.history()
    assert run["id"] == outcome["run"] and len(run["items"]) == len(outcome["results"]) and not run["undone_at"]
    undone = app_import.undo()
    assert {r["status"] for r in undone["results"]} == {"undone"}
    assert (state / "AGENTS.md").read_text(encoding="utf-8") == "My own line.\n"
    assert not (state / "skills" / "tidy").exists() and not (state / "commands" / "git" / "commit.md").exists()
    assert _servers(state) == {}
    config = _config(state)
    assert config["editor"]["vim_mode"] is False and config["agent"]["output_style"] == "default"
    assert not any(config["tools"]["permission_rules"].values())
    items = _items()
    assert not items["claude-code/skill/tidy"]["suggested"]
    assert {"code": "removed_here"} in items["claude-code/skill/tidy"]["notes"]
    assert app_import.history()[0]["undone_at"]
    with pytest.raises(LookupError):
        app_import.undo()
    # Chosen again, it comes back.
    assert set(_statuses(app_import.bring(items)).values()) == {"added"}


def test_a_second_import_changes_nothing(home, state):  # noqa: F811
    _claude(home)
    ids = list(_items())
    app_import.bring(ids)
    kept = {p: d for p, d in _digests(state).items() if "app-setup" not in p and "history" not in p}
    outcome = app_import.bring(ids)
    assert set(_statuses(outcome).values()) == {"present"} and outcome["run"] == ""
    assert {p: d for p, d in _digests(state).items() if "app-setup" not in p and "history" not in p} == kept
    assert len(app_import.history()) == 1


def test_imported_memories_are_forgotten_and_offered_again(home, state):  # noqa: F811
    _write(home / ".codex" / "memories" / "MEMORY.md", "# Work\n\nUses short names.\n\n# Style\n\nNo tabs.\n")
    ident = "codex/memory/memories"
    app_import.bring([ident])
    from openprogram.state.memory import store
    facts = store.ensure() / "topics" / "facts.md"
    assert "Work: Uses short names." in facts.read_text(encoding="utf-8")
    assert app_import.undo()["results"][0]["status"] == "undone"
    assert not facts.exists() or "Uses short names" not in facts.read_text(encoding="utf-8")
    assert _items()[ident]["state"] == "new"


def test_undo_leaves_a_record_that_was_here_before_and_starts_the_same(home, state):  # noqa: F811
    from openprogram.models.gateway.mcp import memory
    from openprogram.state.memory import store

    caller = memory.Caller()
    caller.agent = "codex"
    memory.save(caller, {"text": "Uses pnpm, never npm here", "kind": memory.FACT})
    facts = store.ensure() / "topics" / memory.KIND_TOPICS[memory.FACT]
    _write(home / ".codex" / "memories" / "MEMORY.md", "Uses pnpm\n")
    run = app_import.bring(["codex/memory/memories"])["run"]
    assert facts.read_text(encoding="utf-8").count("Uses pnpm") == 2

    assert _statuses(app_import.undo(run)) == {"codex/memory/memories": "undone"}
    left = facts.read_text(encoding="utf-8")
    assert "Uses pnpm, never npm here" in left and left.count("Uses pnpm") == 1


def test_only_the_person_can_read_the_record_of_imports(home, state):  # noqa: F811
    _claude(home)
    app_import.bring(["claude-code/mcp/github"], ["claude-code/mcp/github"])
    path = state / "imports" / "app-setup.json"
    assert KEY not in path.read_text(encoding="utf-8")
    if os.name != "nt":
        assert path.stat().st_mode & 0o077 == 0


# --- the model and the mode -----------------------------------------------------------

def test_the_model_is_offered_when_it_is_enabled_here(home, state, monkeypatch):  # noqa: F811
    from openprogram.models.listing import listing
    from openprogram.models.providers.catalog import last_used
    rows = [{"provider": "openrouter", "id": "anthropic/claude-opus-5-6"}, {"provider": "anthropic", "id": "claude-opus-5-6"},
            {"provider": "anthropic", "id": "claude-opus-4-1-20250805"}, {"provider": "openai-codex", "id": "gpt-5.5"}]
    monkeypatch.setattr(listing, "list_enabled_models", lambda: rows)
    monkeypatch.setattr(last_used, "_adopt_existing_install", lambda: None)
    _write(home / ".claude" / "settings.json", json.dumps({"model": "opus[1m]", "permissions": {"defaultMode": "plan"}}))
    _write(home / ".codex" / "config.toml", 'model = "gpt-9"\n')
    items = _items()
    assert items["claude-code/setting/model"]["name"] == "claude-opus-5-6" and "codex/setting/model" not in items
    assert not items["claude-code/setting/defaultMode"]["suggested"]
    app_import.bring(["claude-code/setting/model", "claude-code/setting/defaultMode"])
    assert _config(state)["last_used_model"] == {"provider": "anthropic", "model": "claude-opus-5-6"}
    assert _config(state)["tools"]["default_permission_mode"] == "plan"
    assert list(models.read("codex", "gpt-5.5", home))[0].payload == {"model": ("openai-codex", "gpt-5.5")}
    app_import.undo()
    assert not _config(state)["last_used_model"] and _config(state)["tools"]["default_permission_mode"] == "bypass"


def test_every_item_has_a_preview_without_secrets(home, state, plugins):  # noqa: F811
    _claude(home)
    _installed(home, "1.0.0", "One.")
    _write(home / ".codex" / "memories" / "MEMORY.md", f"Key {KEY}.\n")
    for ident in _items():
        shown = app_import.preview(ident)
        assert shown["parts"] and KEY not in json.dumps(shown), ident
    with pytest.raises(LookupError):
        app_import.preview("codex/mcp/none")


# --- Claude Desktop's extensions ---------------------------------------------------

def test_an_extension_of_claude_desktop_is_the_server_it_starts(home, state, monkeypatch):  # noqa: F811
    import sys

    from openprogram.models.gateway.agents import desktop_dirs
    data = home / "desktop"
    monkeypatch.setattr(desktop_dirs, "find", lambda: desktop_dirs.Dirs(data=data, mode=data, three_p=data))
    folder = data / "Claude Extensions" / "local.dxt.files"
    _write(folder / "manifest.json", json.dumps({
        "manifest_version": "0.3", "name": "files", "version": "1.0.0", "server": {"type": "node", "mcp_config": {
            "command": "node", "args": ["${__dirname}/server/index.js", "${user_config.folders}", "--mode=${user_config.mode}"],
            "env": {"LEVEL": "${user_config.level}"},
            "platform_overrides": {sys.platform: {"env": {"LEVEL": "${user_config.level}", "API_KEY": "${user_config.key}"}}}}},
        "user_config": {"folders": {"type": "directory", "multiple": True, "required": True},
                        "mode": {"type": "string", "default": "read"}, "level": {"type": "string"},
                        "key": {"type": "string", "sensitive": True, "required": True}}}))
    _write(data / "Claude Extensions Settings" / "local.dxt.files.json", json.dumps({
        "isEnabled": True, "userConfig": {"folders": ["/a b", "/c"], "key": "__encrypted__:AAAA"}}))
    _write(data / "Claude Extensions" / "elsewhere" / "manifest.json", json.dumps({
        "name": "elsewhere", "server": {"mcp_config": {"command": "x"}}, "compatibility": {"platforms": ["other"]}}))
    _write(data / "Claude Extensions" / "broken" / "manifest.json", "{")
    scan = app_import.scan()
    [item] = scan["items"]
    assert (item["id"], item["name"], item["missing"]) == (
        "claude-desktop/mcp/extensions/files", "files", ["user_config.key"])
    assert {"code": "extension"} in item["notes"] and [Path(u["path"]).parent.name for u in scan["unreadable"]] == ["broken"]
    app_import.bring([item["id"]])
    from openprogram.extensions.mcp.config import load_configs
    [config] = load_configs(include_disabled=True)
    assert config.command == ["node", f"{folder}/server/index.js", "/a b", "/c", "--mode=read"]
    assert not config.enabled and "AAAA" not in json.dumps(config.to_storage_dict())


# --- conversations ------------------------------------------------------------------

def test_a_conversation_listed_after_it_went_on_here_is_kept(home, state, monkeypatch):  # noqa: F811
    from openprogram.state.store import SessionStore, current
    from openprogram.state.store.session.external_import import service

    folder = home / ".claude" / "projects" / "-work"
    for name in ("cc-1", "cc-2"):
        _write(folder / f"{name}.jsonl", "".join(json.dumps({
            "type": kind, "uuid": f"{name}{kind}", "parentUuid": parent, "sessionId": name, "cwd": str(home),
            "timestamp": f"2026-10-01T10:00:0{at}Z", "message": {"role": kind, "content": [{"type": "text", "text": f"{kind} of {name}"}]},
        }) + "\n" for at, (kind, parent) in enumerate((("user", None), ("assistant", f"{name}user")))))
    store = SessionStore(state / "sessions")
    monkeypatch.setattr(current, "_resolver", lambda: store)
    went_on, untouched = [row["session_id"] for row in service.import_transcripts(
        ["claude-code"], store=store, paths=[str(folder / f"{name}.jsonl") for name in ("cc-1", "cc-2")])]
    for role in ("user", "assistant"):
        store.append_after_head(went_on, {"id": f"my-{role}", "role": role, "content": "said here"})

    run = app_import.bring([], conversations=[went_on, untouched])["run"]
    # The page asks again when only the answer was lost.
    assert app_import.bring([], conversations=[went_on, untouched])["run"] == ""
    assert [row["conversations"] for row in app_import.history()] == [2]
    outcome = app_import.undo(run)
    assert outcome["conversations"] == [untouched] and outcome["conversations_kept"] == 1
