"""/api/keybindings reads and writes the keybindings.json every surface shares,
and /keybindings shows and edits the same file in text."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.state.user import keybindings as kb


@pytest.fixture()
def keyfile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "keybindings.json"
    signals: list[str] = []
    monkeypatch.setattr(kb, "keybindings_path", lambda: path)
    monkeypatch.setattr("openprogram.host._platform.changes.signal", lambda topic, *keys: signals.append(":".join((topic, *keys))))
    monkeypatch.setattr("openprogram.host._platform.changes.watch", lambda *a, **k: None)
    return path, signals


@pytest.fixture()
def client(keyfile):
    from openprogram.interfaces.server.routes.settings.keybindings import register

    app = FastAPI()
    register(app)
    return TestClient(app)


def test_every_action_is_declared_once_with_a_title_and_surfaces():
    ids = [a["id"] for a in kb.catalog()["actions"]]
    assert len(ids) == len(set(ids))
    groups = {g["id"] for g in kb.catalog()["groups"]}
    for action in kb.catalog()["actions"]:
        assert action["group"] in groups, action["id"]
        assert action["title"]["en"] and action["title"]["zh"], action["id"]
        assert set(action["surfaces"]) <= {"web", "desktop", "tui"} and action["surfaces"], action["id"]
        for keys in (action["keys"], action.get("keysMac", []), action.get("keysWindows", [])):
            assert all(kb.sequence_ok(k) for k in keys), action["id"]


def test_the_terminal_actions_keep_their_ids():
    tui = {a["id"] for a in kb.catalog()["actions"] if "tui" in a["surfaces"]}
    assert {"app.commandPalette", "app.interrupt", "input.submit", "input.newline", "queue.edit", "app.stopOrExit"} <= tui
    shared = {a["id"] for a in kb.catalog()["actions"] if "tui" in a["surfaces"] and "web" in a["surfaces"]}
    assert shared == {"app.commandPalette", "app.interrupt", "app.permissionCycle", "app.toolsExpand",
                      "input.submit", "input.newline", "input.historyPrev", "input.historyNext"}


def test_key_syntax():
    for ok in ("mod+k", "ctrl+shift+]", "?", "mod++", "+", "mod+k mod+s", "f12", "alt+space", "esc"):
        assert kb.sequence_ok(ok), ok
    for bad in ("", "hyper+x", "ctrl+notakey", "a b c", "mod+"):
        assert not kb.sequence_ok(bad), bad


def test_get_without_a_file_is_empty(client, keyfile):
    path, _ = keyfile
    response = client.get("/api/keybindings")
    assert response.status_code == 200
    assert response.json() == {"path": str(path), "overrides": {}}


def test_put_changes_named_entries_and_keeps_the_rest(client, keyfile):
    path, signals = keyfile
    path.write_text(json.dumps({"$schema": "x", "app.toolsExpand": "ctrl+t"}))
    response = client.put("/api/keybindings", json={"changes": {"chat.find": ["mod+f", "ctrl+s"], "app.newChat": "none"}})
    assert response.status_code == 200
    assert response.json()["overrides"] == {"app.toolsExpand": "ctrl+t", "chat.find": ["mod+f", "ctrl+s"], "app.newChat": "none"}
    on_disk = json.loads(path.read_text())
    assert on_disk["$schema"] == "x" and on_disk["app.toolsExpand"] == "ctrl+t"
    assert signals == ["settings:keybindings"]
    client.put("/api/keybindings", json={"changes": {"chat.find": None}})
    assert "chat.find" not in json.loads(path.read_text())


@pytest.mark.parametrize("changes, message", [
    ({"no.such": "mod+k"}, "unknown action"),
    ({"app.stopOrExit": "ctrl+x"}, "cannot be changed"),
    ({"chat.find": "hyper+f"}, "cannot read key"),
    ({"chat.find": 3}, "needs a key"),
])
def test_put_refuses_what_the_file_cannot_take(client, keyfile, changes, message):
    path, signals = keyfile
    response = client.put("/api/keybindings", json={"changes": changes})
    assert response.status_code == 422 and message in response.json()["error"]
    assert not path.exists() and signals == []


def test_an_unreadable_file_is_never_overwritten(client, keyfile):
    path, _ = keyfile
    path.write_text("{ not json")
    assert client.get("/api/keybindings").status_code == 422
    response = client.put("/api/keybindings", json={"changes": {"chat.find": "mod+f"}})
    assert response.status_code == 422 and "not valid JSON" in response.json()["error"]
    assert path.read_text() == "{ not json"


def test_put_needs_changes(client):
    assert client.put("/api/keybindings", json={"chat.find": "mod+f"}).status_code == 400


# ------------------------------------------------------------- /keybindings

@pytest.fixture()
def isolated_commands(monkeypatch: pytest.MonkeyPatch):
    from openprogram.runtime.commands import registry

    monkeypatch.setattr(registry, "_buckets", {source: {} for source in registry.SOURCE_ORDER})
    monkeypatch.setattr(registry, "_aliases", {source: {} for source in registry.SOURCE_ORDER})
    monkeypatch.setattr(registry, "_loaded", False)
    monkeypatch.setattr(registry, "load_user", lambda: [])
    monkeypatch.setattr(registry, "load_project", lambda cwd=None: [])
    import openprogram.extensions.plugins.commands as plugin_adapter
    import openprogram.extensions.skills.commands as skill_adapter

    monkeypatch.setattr(plugin_adapter, "sync_into_registry", lambda: None)
    monkeypatch.setattr(skill_adapter, "sync_into_registry", lambda: None)
    registry.reload()


def _run(text: str) -> str:
    from openprogram.runtime.conversation.turn_admission import local_commands

    return local_commands.run(local_commands.resolve(text, "s1"), "s1").text


def test_keybindings_is_a_shared_local_built_in(isolated_commands):
    from openprogram.runtime.commands import registry
    from openprogram.runtime.commands.dispatch import invoke

    result = invoke("/keybindings")
    assert (result.ok, result.kind, result.command_name) == (True, "local", "keybindings")
    assert "reset ACTION|all" in registry.get("keybindings").to_view()["argument_hint"]


def test_keybindings_lists_sets_adds_removes_and_resets(isolated_commands, keyfile):
    path, signals = keyfile
    assert "Every action has its default keys." in _run("/keybindings")
    assert _run("/keybindings set app.commandPalette mod+k mod+p") == "app.commandPalette = mod+k mod+p"
    assert json.loads(path.read_text()) == {"app.commandPalette": "mod+k mod+p"}
    assert _run("/keybindings add chat.find ctrl+s") == "chat.find = mod+f, ctrl+s"
    assert _run("/keybindings remove app.newChat") == "app.newChat has no key now."
    listing = _run("/keybindings")
    assert "3 changed:" in listing and "chat.find = mod+f, ctrl+s  (Find in the conversation)" in listing
    assert _run("/keybindings reset chat.find") == "chat.find is back to its default keys."
    assert _run("/keybindings reset all") == "Every shortcut is back to its default."
    assert json.loads(path.read_text()) == {}
    assert signals.count("settings:keybindings") == 5


def test_keybindings_reports_bad_input(isolated_commands, keyfile):
    path, _ = keyfile
    assert _run("/keybindings set no.such mod+k") == '/keybindings: unknown action "no.such"'
    assert _run("/keybindings sideways").startswith("Usage: /keybindings")
    assert not path.exists()


def test_the_file_watch_announces_its_own_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Other settings changes must not make every window read keybindings.json again."""
    from openprogram.interfaces.server.routes.settings import keybindings as route

    seen: list[tuple] = []
    monkeypatch.setattr(kb, "keybindings_path", lambda: tmp_path / "keybindings.json")
    monkeypatch.setattr("openprogram.host._platform.changes.watch",
                        lambda path, topic, **k: seen.append((topic, k["key"](tmp_path / "keybindings.json"))))
    route.watch_keybindings()
    assert seen == [("settings", route.KEYBINDINGS_KEY)]
