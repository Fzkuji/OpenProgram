"""An imported command, skill or Agent never gets a name OpenProgram runs something else under."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from openprogram.operations import app_import
from openprogram.operations.app_import.command import import_command
from tests.support.app_setup import _items, _statuses, _write, home, state  # noqa: F401


@pytest.fixture
def plugins(state, monkeypatch):  # noqa: F811
    from openprogram.extensions.plugins import loader
    monkeypatch.setattr(loader, "_plugins", {})
    yield loader
    for plugin in list(loader._plugins.values()):
        if plugin.loaded:
            loader._deactivate(plugin)


def _renames(item: dict) -> list[tuple[str, str]]:
    return [(row["from"], row["to"]) for row in item["renamed"]]


def _typed() -> dict[str, str]:
    """The person's commands as the registry gives them: name to text."""
    from openprogram.runtime.commands.loader import load_user
    return {command.spec.name: command.spec.body.strip() for command in load_user()}


def test_a_command_under_an_own_name_is_added_under_a_free_one(home, state):  # noqa: F811
    source = _write(home / ".codex" / "prompts" / "review.md", "Look at the diff.\n")
    _write(home / ".codex" / "prompts" / "Private.md", "Think alone.\n")
    items = _items()
    review = items["codex/command/review.md"]
    # The terminal reads /Private as /private, so that name is in use too.
    assert _renames(items["codex/command/Private.md"]) == [("/Private", "/Private-codex")]
    assert _renames(review) == [("/review", "/review-codex")]
    assert review["notes"] == [{"code": "own_name", "name": "/review-codex"}]
    assert review["state"] == "new" and review["suggested"]

    (result,) = app_import.bring([review["id"]])["results"]
    assert result["status"] == "added" and _renames(result) == _renames(review)
    assert _typed() == {"review-codex": "Look at the diff."}
    here = _items()[review["id"]]
    assert here["state"] == "present" and _renames(here) == _renames(review)
    assert _renames(app_import.history()[0]["items"][0]) == _renames(review)

    source.write_text("Look at the whole diff.\n", encoding="utf-8")
    assert _items()[review["id"]]["state"] == "update"
    assert _statuses(app_import.bring([review["id"]])) == {review["id"]: "updated"}
    assert _typed() == {"review-codex": "Look at the whole diff."}
    app_import.undo()
    app_import.undo()
    assert _typed() == {}


def test_the_name_in_the_front_matter_is_the_one_that_counts(home, state):  # noqa: F811
    _write(home / ".claude" / "commands" / "team" / "check.md",
           "---\nname: btw\ndescription: 审查 it\nargument-hint: '[file]'\n---\nCheck $ARGUMENTS\n")
    item = _items()["claude-code/command/team/check.md"]
    assert _renames(item) == [("/btw", "/btw-claude-code")]
    from openprogram.operations.app_import.previews import preview
    assert "name: btw-claude-code" in preview(item["id"])["parts"][0]["text"]
    app_import.bring([item["id"]])
    text = (state / "commands" / "team" / "check-claude-code.md").read_text(encoding="utf-8")
    assert "name: btw-claude-code\n" in text and "description: 审查 it\n" in text and text.endswith("Check $ARGUMENTS\n")
    assert _typed() == {"btw-claude-code": "Check $ARGUMENTS"}
    assert _items()[item["id"]]["state"] == "present"


def test_a_skill_under_an_own_name_and_two_things_of_one_name(home, state):  # noqa: F811
    _write(home / ".claude" / "skills" / "compact" / "SKILL.md", "---\nname: compact\ndescription: x\n---\nShort.\n")
    _write(home / ".claude" / "commands" / "deploy.md", "Deploy to a.\n")
    _write(home / ".codex" / "prompts" / "deploy.md", "Deploy to b.\n")
    items = _items()
    assert _renames(items["claude-code/skill/compact"]) == [("compact", "compact-claude-code")]
    assert items["claude-code/command/deploy.md"]["renamed"] == []
    second = items["codex/command/deploy.md"]
    assert _renames(second) == [("/deploy", "/deploy-codex")] and second["suggested"]
    assert second["notes"] == [{"code": "same_name", "name": "/deploy-codex"}]
    # Chosen alone it still gets the name it was listed with.
    app_import.bring([second["id"], "claude-code/skill/compact"])
    assert _typed() == {"deploy-codex": "Deploy to b."}
    assert (state / "skills" / "compact-claude-code" / "SKILL.md").is_file()


def test_a_name_the_persons_own_command_or_skill_has(home, state):  # noqa: F811
    _write(state / "commands" / "mine" / "ship.md", "Mine.\n")
    _write(state / "skills" / "tidy" / "SKILL.md", "---\nname: tidy\n---\nMine.\n")
    _write(home / ".claude" / "commands" / "ship.md", "Theirs.\n")
    _write(home / ".claude" / "commands" / "tidy.md", "Theirs.\n")
    items = _items()
    for name in ("ship", "tidy"):
        item = items[f"claude-code/command/{name}.md"]
        assert item["state"] == "taken" and not item["suggested"]
        assert _renames(item) == [(f"/{name}", f"/{name}-claude-code")]


def test_the_import_command_says_the_new_names(home, state):  # noqa: F811
    _write(home / ".codex" / "prompts" / "review.md", "Look.\n")
    assert "/review is added as /review-codex" in import_command({}, "")["text"]
    said = import_command({}, "all")["text"]
    assert "Imported 1 command." in said and "/review is /review-codex here." in said


def test_the_commands_skills_and_agents_of_a_plugin(home, state, plugins, monkeypatch):  # noqa: F811
    from openprogram.runtime.agent_registry import delegation, manager
    from openprogram.runtime.commands import registry

    root = home / ".claude" / "plugins"
    folder = root / "cache" / "market" / "kit" / "1"
    _write(folder / ".claude-plugin" / "plugin.json", json.dumps({"name": "kit"}))
    _write(folder / "commands" / "review.md", "---\ndescription: r\n---\nReview it.\n")
    _write(folder / "commands" / "ship.md", "Ship it.\n")
    _write(folder / "skills" / "context" / "SKILL.md", "---\nname: context\ndescription: c\n---\nRead.\n")
    _write(folder / "agents" / "explorer.md", "---\nname: Explorer\ndescription: e\n---\nLook around.\n")
    _write(root / "installed_plugins.json", json.dumps({"plugins": {"kit@market": [{"installPath": str(folder)}]}}))
    _write(home / ".claude" / "settings.json", json.dumps({"enabledPlugins": {"kit@market": True}}))
    manager.create("explorer", name="Explorer")
    ident = "claude-code/plugin/kit@market"
    renames = [("/review", "/kit:review"), ("/context", "/kit:context"), ("Explorer", "kit-explorer")]
    assert _renames(_items()[ident]) == renames
    (result,) = app_import.bring([ident])["results"]
    assert result["status"] == "added" and _renames(result) == renames

    plugins.rescan()
    plugins.load_enabled()
    registry.clear_all()
    commands = {spec.name: spec.raw.body for spec in registry.list_all() if spec.source in ("plugin", "skill")}
    assert commands["kit:review"] == "Review it." and commands["ship"] == "Ship it."
    assert commands["kit:context"].strip() == "Read." and not {"review", "context"} & commands.keys()
    assert delegation.find("Explorer").id == "explorer"
    assert delegation.find("kit-explorer").system_prompt == "Look around."
    assert _renames(_items()[ident]) == renames
    assert Path(state / "plugins" / "kit").is_dir()
