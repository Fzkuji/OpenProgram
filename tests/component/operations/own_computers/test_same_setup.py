"""Two computers with the same setup: what goes where, what waits, what stays, and undoing it."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.support.own_computers import computers, pair


def _state() -> Path:
    from openprogram.state.paths import get_state_dir
    return get_state_dir()


def write(files: dict[str, str | None]) -> None:
    for name, text in files.items():
        path = _state() / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def read(name: str) -> str | None:
    path = _state() / name
    return path.read_text(encoding="utf-8") if path.is_file() else None


def setting(key: str, value: object = None) -> object:
    from openprogram.state import settings
    if value is not None:
        answer = settings.set_setting(key, value)
        assert "error" not in answer, answer
    return settings.setting_value(key)


def add_server(name: str, entry: dict) -> None:
    from openprogram.operations.own_computers.items import _change_servers
    _change_servers(name, lambda _before: entry)


def servers() -> dict:
    from openprogram.extensions.mcp.config import load_configs
    return {config.name: config.to_storage_dict() for config in load_configs(include_disabled=True)}


def by_itself(machine: str) -> dict:
    from openprogram.operations.own_computers import sharing
    return sharing.same_now(machine, by_itself=True)


@pytest.fixture
def two(tmp_path):
    with computers(tmp_path, "Studio", "Laptop") as (studio, laptop):
        yield studio, laptop, pair(studio, laptop)


def rows(found: dict) -> dict[str, tuple[str, str]]:
    return {row["id"]: (row["action"], row.get("reason", "")) for row in found["rows"]}


def test_first_shown_then_done_then_kept_the_same_and_undone(two):
    studio, laptop, other = two
    studio.call(write, {"commands/plan.md": "Plan it.", "commands/both.md": "of the studio", "commands/key.md": "token ghp_" + "R7kQ2mZx9LpV4tWc8NbY3sHd6JfG1aEuT5oi",
                        "skills/notes/SKILL.md": "---\nname: notes\ndescription: Notes\n---\nTake notes."})
    laptop.call(write, {"AGENTS.md": "Answer briefly.", "commands/both.md": "of the laptop"})
    studio.call(setting, "agent.max_hops", 7)

    status, shown = studio.ask("POST", f"/machines/{other}/compare", {})
    assert status == 200, shown
    assert rows(shown) == {
        "commands/plan.md": ("send", ""), "commands/both.md": ("choose", ""), "commands/key.md": ("stay", "key_inside"),
        "skills/notes": ("send", ""), "instructions/AGENTS.md": ("fetch", ""), "settings/agent.max_hops": ("send", ""),
    }
    assert laptop.call(read, "commands/plan.md") is None and studio.call(read, "AGENTS.md") is None, "comparing writes nothing"
    assert studio.ask("POST", f"/machines/{other}/difference", {"item": "commands/both.md"})[1] == {
        "here": "of the studio", "there": "of the laptop"}

    status, done = studio.ask("POST", f"/machines/{other}/sync", {"on": True, "choices": {"commands/both.md": "there"}})
    assert status == 200 and (done["sent"], done["fetched"], done["waiting"]) == (3, 2, []), done
    assert laptop.call(read, "commands/plan.md") == "Plan it." and "Take notes." in laptop.call(read, "skills/notes/SKILL.md")
    assert studio.call(read, "commands/both.md") == "of the laptop" and studio.call(read, "AGENTS.md") == "Answer briefly."
    assert laptop.call(setting, "agent.max_hops") == 7

    # A change and a removal on one side go to the other; a change on both waits.
    laptop.call(write, {"commands/plan.md": None, "AGENTS.md": "Answer in one line."})
    studio.call(write, {"commands/both.md": "newer here"})
    laptop.call(write, {"commands/both.md": "newer there"})
    outcome = studio.call(by_itself, other)
    assert outcome["waiting"] == ["commands/both.md"] and studio.call(read, "commands/plan.md") is None
    assert studio.call(read, "AGENTS.md") == "Answer in one line."
    assert studio.ask("GET", "")[1]["computers"][0]["waiting"] == 1

    status, back = studio.ask("POST", f"/runs/{done['run']}/undo")
    assert status == 200, back
    # Changed since that run, so they stay as they are.
    assert set(back["kept"]) == {"commands/plan.md", "commands/both.md", "instructions/AGENTS.md"}
    assert laptop.call(read, "skills/notes/SKILL.md") is None and studio.call(read, "skills/notes/SKILL.md") is not None
    # What was undone is not done again.
    assert studio.call(by_itself, other)["sent"] == outcome["sent"] and laptop.call(read, "skills/notes/SKILL.md") is None
    assert rows(studio.ask("POST", f"/machines/{other}/compare", {})[1])["skills/notes"] == ("stay", "apart")


def test_keys_go_only_when_chosen_here_and_allowed_there(two):
    studio, laptop, other = two
    studio.call(add_server, "search", {"command": ["npx", "search"], "env": {"API_KEY": "s3cr3t-of-studio", "MODE": "fast"}})
    studio.call(add_server, "gone", {"command": [str(studio.home / "own" / "tool.exe")]})
    shown = studio.ask("POST", f"/machines/{other}/compare", {})[1]
    assert rows(shown) == {"mcp/search": ("send", ""), "mcp/gone": ("stay", "program_missing")}
    assert shown["rows"][1]["secrets"] == ["API_KEY"] and "s3cr3t" not in json.dumps(shown)
    studio.ask("POST", f"/machines/{other}/sync", {})
    assert laptop.call(servers)["search"]["env"] == {"MODE": "fast"}

    with_keys = {"kinds": ["mcp", "keys"]}
    assert studio.ask("POST", f"/machines/{other}/compare", with_keys)[1]["notices"] == ["keys_off"]
    laptop.call(setting, "own_computers.give_keys", True)
    assert rows(studio.ask("POST", f"/machines/{other}/compare", with_keys)[1])["keys/mcp/search"] == ("send", "")
    studio.ask("POST", f"/machines/{other}/sync", with_keys)
    assert laptop.call(servers)["search"]["env"] == {"MODE": "fast", "API_KEY": "s3cr3t-of-studio"}

    # The server is removed on one computer and comes back, with its key, when that is undone.
    laptop.call(add_server, "search", None)
    removed = studio.ask("POST", f"/machines/{other}/sync", {})[1]
    assert "search" not in studio.call(servers)
    studio.ask("POST", f"/runs/{removed['run']}/undo")
    assert studio.call(servers)["search"]["env"]["API_KEY"] == "s3cr3t-of-studio"


def test_many_removals_wait_for_the_person_and_a_computer_that_is_off_says_so(two):
    studio, laptop, other = two
    studio.call(write, {f"commands/c{number}.md": str(number) for number in range(12)})
    studio.ask("POST", f"/machines/{other}/sync", {"on": True})
    laptop.call(write, {f"commands/c{number}.md": None for number in range(12)})
    assert studio.call(by_itself, other)["removals"] == 12 and studio.call(read, "commands/c0.md") == "0"
    laptop.stop()
    status, said = studio.ask("POST", f"/machines/{other}/sync", {})
    assert (status, said["code"]) == (409, "offline")
    last = studio.ask("GET", "")[1]["computers"][0]
    assert last["last"]["error"] == "offline" and last["waiting"] == 12, "what waits is still said"
    laptop.start()
    # Sync now shows no list, so it takes nothing away either.
    done = studio.ask("POST", f"/machines/{other}/sync", {})[1]
    assert (done["fetched"], done["removals"]) == (0, 12)
    assert studio.ask("POST", f"/machines/{other}/sync", {"choices": {}})[1]["fetched"] == 12
    assert studio.call(read, "commands/c0.md") is None

    # A few wait as well when nothing of the kind is left: the folder is lost, nobody removed them one by one.
    studio.call(write, {f"commands/d{number}.md": str(number) for number in range(3)})
    studio.ask("POST", f"/machines/{other}/sync", {"choices": {}})
    laptop.call(write, {"commands/d0.md": None})
    assert studio.call(by_itself, other)["removals"] == 0 and studio.call(read, "commands/d0.md") is None
    laptop.call(write, {"commands/d1.md": None, "commands/d2.md": None})
    assert studio.call(by_itself, other)["removals"] == 0, "two are no lost folder"


def _spoil(name: str, text: str) -> None:
    write({name: text})
    (_state() / (name + ".bak")).unlink(missing_ok=True)


def _hook(program: str) -> None:
    setting("hooks", {"turn.end": [{"command": f'"{program}" --now'}]})


def switch_off(name: str) -> None:
    from openprogram.extensions.skills.loader import switch
    switch(name, False)


def switched_off() -> list[str]:
    from openprogram.extensions.skills.loader import disabled_names
    return sorted(disabled_names())


def forget_setting_of_a_later_version(key: str) -> None:
    from openprogram.operations.own_computers import items
    known = items.known_settings
    items.known_settings = lambda: [name for name in known() if name != key]


def test_a_file_that_cannot_be_read_and_a_setting_of_a_later_version_remove_nothing(two):
    studio, laptop, other = two
    studio.call(add_server, "search", {"command": ["npx", "search"]})
    studio.call(setting, "agent.max_hops", 7)
    studio.call(setting, "agent.max_messages", 9)
    studio.call(switch_off, "notes")
    studio.call(write, {"commands/plan.md": "Plan it."})
    studio.call(_hook, str(studio.home / "bin" / "ring.exe"))
    shown = studio.ask("POST", f"/machines/{other}/compare", {})[1]
    assert rows(shown)["settings/hooks"] == ("stay", "program_missing"), "it would run a program that is not there"
    studio.ask("POST", f"/machines/{other}/sync", {"on": True, "choices": {}})
    assert laptop.call(switched_off) == ["notes"] and laptop.call(setting, "agent.max_hops") == 7

    laptop.call(_spoil, "mcp_servers.json", "{ not json")
    laptop.call(_spoil, "keybindings.json", "{ not json")
    laptop.call(write, {"commands/plan.md": "Plan it well."})
    outcome = studio.call(by_itself, other)
    assert outcome["notices"] == ["unreadable_there:mcp"] and "search" in studio.call(servers)
    assert studio.call(read, "commands/plan.md") == "Plan it well.", "the other kinds go on"

    # The laptop goes back to a version without this setting.
    laptop.call(forget_setting_of_a_later_version, "agent.max_messages")
    laptop.call(_forget_setting, "agent.max_messages")
    assert rows(studio.ask("POST", f"/machines/{other}/compare", {})[1])["settings/agent.max_messages"] == ("stay", "unknown")
    studio.call(by_itself, other)
    assert studio.call(setting, "agent.max_messages") == 9


def _forget_setting(key: str) -> None:
    from openprogram.state import settings
    settings.forget_setting(key)


def test_one_of_the_two_carries_it_out(two):
    studio, laptop, other = two
    back = pair(laptop, studio)
    assert studio.ask("POST", f"/machines/{other}/sync", {"on": True})[0] == 200
    status, said = laptop.ask("POST", f"/machines/{back}/sync", {"on": True})
    assert (status, said["code"]) == (409, "other_side")
    # Turned off, nothing is removed and the other one may take over.
    assert studio.ask("PATCH", f"/machines/{other}", {"on": False})[0] == 200
    assert laptop.ask("POST", f"/machines/{back}/sync", {"on": True})[0] == 200
