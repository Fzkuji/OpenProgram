"""The setup of other agents is listed and copied: sources stay as they are, secrets are asked for by name."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from openprogram.operations import app_import
from openprogram.operations.app_import.servers import converted
from openprogram.operations.app_import.sources import _records
from tests.support.app_setup import KEY, _claude, _digests, _items, _statuses, _write, home, state  # noqa: F401

# --- servers ----------------------------------------------------------------

def test_a_server_without_its_secret_is_named_and_switched_off():
    server = converted("github", {"command": "npx", "args": ["-y", "server"],
                                  "env": {"GITHUB_TOKEN": KEY, "LOG": "info"}}, {})
    assert server.secrets == ["GITHUB_TOKEN"]
    assert server.entry["env"]["GITHUB_TOKEN"] == KEY and server.entry["enabled"]
    assert server.clean["env"] == {"GITHUB_TOKEN": "", "LOG": "info"} and not server.clean["enabled"]


@pytest.mark.parametrize("raw, name", [
    ({"command": "x", "args": ["--api-key", "short-one"]}, "--api-key"),
    ({"command": "x", "args": ["--token=short-one"]}, "--token"),
    ({"command": "x", "args": ["postgres://me:pw@db/app"]}, "args[0]"),
    ({"url": "https://a.example/mcp?key=short-one"}, "URL"),
    ({"url": "https://a.example/mcp", "headers": {"Authorization": "Basic c2hvcnQ="}}, "Authorization"),
])
def test_a_secret_is_found_wherever_it_is_written(raw, name):
    server = converted("s", raw, {})
    assert server.secrets == [name]
    said = json.dumps(server.clean)
    assert "short-one" not in said and "me:pw" not in said and "c2hvcnQ" not in said


def test_package_names_and_paths_are_no_secrets():
    server = converted("s", {"command": "npx", "args": ["-y", "chrome-devtools-mcp-2024.11.3", "C:/Users/x1/some/long/folder"],
                             "env": {"MODE": "production-2024-readonly"}}, {})
    assert server.secrets == [] and server.clean == server.entry


def test_references_are_resolved_here_and_named_when_they_have_no_value():
    raw = {"command": "x", "args": ["${ROOT_DIR:-/data}"], "env": {"API_KEY": "${MY_KEY}", "HOST": "${env:DB_HOST}"}}
    server = converted("s", raw, {"MY_KEY": "short-one"})
    assert server.entry["command"] == ["x", "/data"]
    assert server.entry["env"]["API_KEY"] == "short-one" and server.clean["env"]["API_KEY"] == ""
    assert server.secrets == ["MY_KEY"] and server.missing == ["DB_HOST"]
    assert not server.entry["enabled"]


def test_codex_and_antigravity_spellings():
    remote = converted("r", {"url": "https://r.example/mcp", "bearer_token_env_var": "R", "tool_timeout_sec": 90,
                             "http_headers": {"X-Team": "a"}}, {"R": "short-one"})
    assert remote.entry["headers"] == {"X-Team": "a", "Authorization": "Bearer short-one"}
    assert remote.entry["type"] == "http" and remote.entry["tool_timeout_seconds"] == 90
    assert "short-one" not in json.dumps(remote.clean)
    assert converted("a", {"serverUrl": "https://a.example/sse"}, {}).entry["type"] == "sse"


def test_openprograms_own_servers_are_left_out():
    assert converted("openprogram-memory", {"url": "http://127.0.0.1:1/x"}, {}) is None
    assert converted("m", {"url": "http://127.0.0.1:1/gateway/mcp/openprogram/memory"}, {}) is None
    assert converted("mine", {"command": "C:/src/OpenProgram/tools/run.exe"}, {}) is not None


def test_records():
    assert _records("# Work\n\nUses Windows.\n\n# Style\n\nShort\nnames.\n") == ["Work: Uses Windows.", "Style: Short names."]


# --- the whole step ---------------------------------------------------------

def test_everything_new_is_copied_and_the_source_is_not_touched(home, state):
    _claude(home)
    before = _digests(home)
    found = _items()
    assert KEY not in json.dumps(app_import.scan())
    assert all(item["state"] == "new" for item in found.values())
    assert not found["claude-code/setting/permissions.allow"]["suggested"]

    outcome = app_import.bring(found)
    assert set(_statuses(outcome).values()) == {"added"} and outcome["servers"] == ["github"]
    assert _digests(home) == before

    server = json.loads((state / "mcp_servers.json").read_text(encoding="utf-8"))["servers"]["github"]
    assert server["env"] == {"GITHUB_TOKEN": ""} and server["enabled"] is False
    assert "[secret removed]" in (state / "skills" / "tidy" / "run.sh").read_text(encoding="utf-8")
    assert (state / "commands" / "git" / "commit.md").read_text(encoding="utf-8") == "Commit $ARGUMENTS\n"
    instructions = (state / "AGENTS.md").read_text(encoding="utf-8")
    assert "Answer briefly.\nUse tabs." in instructions
    config = json.loads((state / "config.json").read_text(encoding="utf-8"))
    assert config["agent"]["output_style"] == "terse" and config["editor"]["vim_mode"] is True
    assert config["tools"]["permission_rules"] == {"deny": ["bash(git push:*)"], "allow": ["bash(ls:*)"]}
    assert {item["state"] for item in _items().values()} == {"present"}
    assert set(_statuses(app_import.bring(found)).values()) == {"present"}


def test_secrets_are_copied_only_for_the_items_named(home, state):
    _claude(home)
    app_import.bring(["claude-code/mcp/github", "claude-code/skill/tidy"], ["claude-code/mcp/github"])
    server = json.loads((state / "mcp_servers.json").read_text(encoding="utf-8"))["servers"]["github"]
    assert server["env"]["GITHUB_TOKEN"] == KEY and server["enabled"] is True
    assert KEY not in (state / "skills" / "tidy" / "run.sh").read_text(encoding="utf-8")


def test_what_is_here_under_the_same_name_stays(home, state):
    _claude(home)
    mine = _write(state / "skills" / "tidy" / "SKILL.md", "---\nname: tidy\n---\nMine.\n")
    item = _items()["claude-code/skill/tidy"]
    assert item["state"] == "taken" and item["target"] == "tidy-claude-code" and not item["suggested"]
    app_import.bring([item["id"]])
    assert "Mine." in mine.read_text(encoding="utf-8")
    assert "Tidy." in (state / "skills" / "tidy-claude-code" / "SKILL.md").read_text(encoding="utf-8")


def test_changed_instructions_replace_their_own_block_only(home, state):
    _write(state / "AGENTS.md", "My own line.\n")
    source = _write(home / ".codex" / "AGENTS.md", "First.\n")
    ident = "codex/instructions/AGENTS.md"
    app_import.bring([ident])
    source.write_text("Second.\n", encoding="utf-8")
    item = _items()[ident]
    assert item["state"] == "update" and item["suggested"]
    app_import.bring([ident])
    text = (state / "AGENTS.md").read_text(encoding="utf-8")
    assert text.startswith("My own line.\n") and "Second." in text and "First." not in text


def test_the_same_thing_in_two_apps_is_suggested_once(home):
    _write(home / ".codex" / "AGENTS.md", "Answer in English.\n")
    (home / ".gemini" / "antigravity").mkdir(parents=True)
    _write(home / ".gemini" / "GEMINI.md", "Answer in English.\n")
    items = _items()
    assert items["codex/instructions/AGENTS.md"]["suggested"]
    assert items["antigravity/instructions/GEMINI.md"]["same_as"] == "Codex"
    assert not items["antigravity/instructions/GEMINI.md"]["suggested"]


def test_two_servers_of_one_command_are_two_when_they_are_set_differently(home, state):
    pg = lambda name: {"command": "uvx", "args": ["postgres-mcp"], "env": {"DATABASE_URI": f"postgres://{name}/x"}}  # noqa: E731
    _write(home / ".claude.json", json.dumps({"mcpServers": {"pg-prod": pg("prod"), "pg-dev": pg("dev")}}))
    _write(home / ".cursor" / "mcp.json", json.dumps({"mcpServers": {"pg-dev": pg("other"), "pg": pg("prod")}}))
    items = _items()
    said = {ident: (item["suggested"], item["same_as"]) for ident, item in items.items()}
    assert said == {
        "claude-code/mcp/pg-prod": (True, ""), "claude-code/mcp/pg-dev": (True, ""),
        "cursor/mcp/pg-dev": (False, "Claude Code"), "cursor/mcp/pg": (False, "Claude Code")}


def test_a_rule_deleted_there_is_an_update(home, state):
    source = _write(home / ".codex" / "AGENTS.md", "Use tabs.\n\nNever use npm.\n")
    ident = "codex/instructions/AGENTS.md"
    app_import.bring([ident])
    source.write_text("Use tabs.\n", encoding="utf-8")
    assert _items()[ident]["state"] == "update"
    assert _statuses(app_import.bring([ident])) == {ident: "updated"}
    text = (state / "AGENTS.md").read_text(encoding="utf-8")
    assert "Use tabs." in text and "npm" not in text
    assert _items()[ident]["state"] == "present"


def test_a_file_that_cannot_be_read_is_named_and_the_rest_is_listed(home):
    broken = _write(home / ".cursor" / "mcp.json", '{"mcpServers": ')
    _write(home / ".hermes" / "config.yaml", "mcp_servers:\n  fs:\n    command: uvx\n    enabled: false\n")
    _write(home / ".hermes" / "skills" / "dev" / "lint" / "SKILL.md", "---\nname: lint\n---\nLint.\n")
    _write(home / ".hermes" / "skills" / "own" / "SKILL.md", "---\nname: own\n---\nHermes's.\n")
    _write(home / ".hermes" / "skills" / ".bundled_manifest", "own:abc\n")
    scan = app_import.scan()
    assert scan["unreadable"] == [{"app": "cursor", "app_label": "Cursor", "path": str(broken)}]
    assert {i["id"] for i in scan["items"]} == {"hermes/mcp/fs", "hermes/skill/lint"}


def test_memories_go_to_memory_once_and_never_with_a_secret(home, state, monkeypatch):
    folder = home / "work"
    slug = re.sub(r"[^A-Za-z0-9]", "-", os.path.normpath(str(folder)))
    _write(home / ".claude.json", json.dumps({"projects": {folder.as_posix(): {}}}))
    notes = home / ".claude" / "projects" / slug / "memory"
    _write(notes / "MEMORY.md", "- [Tests](tests.md)\n")
    _write(notes / "tests.md", f"---\ndescription: How tests run\n---\nWith uv.\n\nThe key is {KEY}.\n")
    from openprogram.models.gateway.mcp import memory
    kept: list[tuple[str, list[str], str]] = []
    monkeypatch.setattr(memory, "project_of", lambda _folder: None)
    monkeypatch.setattr(memory, "save_records", lambda caller, texts, kind: kept.append((caller.agent, texts, kind)))
    ident = f"claude-code/memory/{slug}"
    assert _items()[ident]["name"] == folder.as_posix()
    app_import.bring([ident], [ident])
    (agent, texts, kind), = kept
    assert agent == "claude-code" and kind == memory.FACT
    assert texts == [f"In {folder.as_posix()}: How tests run: With uv. The key is [secret removed]."]
    assert _items()[ident]["state"] == "present"
    _write(notes / "new.md", "---\ndescription: New\n---\nLater.\n")
    app_import.bring([ident])
    assert kept[1][1] == [f"In {folder.as_posix()}: New: Later."]


def test_an_unknown_id_fails_and_changes_nothing(home, state):
    outcome = app_import.bring(["codex/mcp/none"])
    assert _statuses(outcome) == {"codex/mcp/none": "failed"} and not (state / "mcp_servers.json").exists()


def test_records_join_the_memory_and_a_second_import_follows_the_first(home, state):
    """Each import is said in the agent's saves session after the one before it."""
    source = _write(home / ".codex" / "memories" / "MEMORY.md", "# Work\n\nSee [[a]] and [b](b.md).\n")
    ident = "codex/memory/memories"
    assert _statuses(app_import.bring([ident])) == {ident: "added"}
    source.write_text("# Work\n\nSee [[a]] and [b](b.md).\n\n# Style\n\nShort names.\n", encoding="utf-8")
    assert _statuses(app_import.bring([ident])) == {ident: "added"}
    from openprogram.state.memory import store
    text = (store.ensure() / "topics" / "facts.md").read_text(encoding="utf-8")
    assert text.count("Work: See a and b.") == 1 and "Style: Short names." in text


def test_an_undone_import_leaves_the_memory_as_it_was(home, state):
    """Each record goes by the id it was given: a long one too, and never one the person had."""
    from openprogram.models.gateway.mcp import memory
    from openprogram.state.memory import store
    memory.save(memory.Caller(), {"text": "Prefers tabs in Go and spaces in Python", "scope": "global"})
    facts = store.ensure() / "topics" / "facts.md"
    before = memory.search(memory.Caller(), {})
    _write(home / ".codex" / "memories" / "MEMORY.md", f"Prefers tabs\n\n# Long\n\n{'a detail of the build, ' * 30}end\n")
    ident = "codex/memory/memories"
    assert _statuses(app_import.bring([ident])) == {ident: "added"}
    text = facts.read_text(encoding="utf-8")
    assert text.count("Prefers tabs") == 2 and "Long: a detail" in text
    outcome = app_import.undo()
    assert [row["status"] for row in outcome["results"]] == ["undone"]
    assert memory.search(memory.Caller(), {}) == before
    text = facts.read_text(encoding="utf-8")
    assert "Prefers tabs in Go and spaces in Python" in text and text.count("Prefers tabs") == 1 and "Long:" not in text
