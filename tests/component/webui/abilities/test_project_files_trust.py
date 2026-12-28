"""A project's commands and output styles count once the person trusts their text,
with the question and the pins of a project's skills."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from openprogram.runtime.commands import dispatch, registry
from openprogram.runtime.conversation.turn_admission import local_commands
from openprogram.state import output_style
from openprogram.state.files.text_encoding import text_sha256
from openprogram.state.safeguards import extension_supply_chain as pins
from openprogram.state.safeguards import project_files as trusted_files
from openprogram.state.store.project import project_store
from tests.support.conversations import put_in_project
from tests.support.owner_client import OWNER_SCOPE

SHIP = "---\nname: ship\naliases: [deploy]\ndescription: Ships it\n---\nship {{target}} now\n"


@pytest.fixture
def site(tmp_path, monkeypatch):
    """The routes, asked by the owner or an API key, and a project with one file of each kind."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import openprogram.state.paths as paths
    from openprogram.interfaces.server.routes.catalog import commands, project_files
    from openprogram.runtime.permissions.authority import owner_authority
    from openprogram.state.store.project import folder_trust
    from openprogram.state.user import config as user_config

    for module in (paths, pins):
        monkeypatch.setattr(module, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(folder_trust._document, "_read", None)
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "config.json").write_text(
        json.dumps({"tools": {"review_new_folders": True}}), encoding="utf-8",
    )
    monkeypatch.setattr(user_config, "_config_cache", None)
    folder = (tmp_path / "work").resolve()
    files = {
        "command": folder / ".openprogram" / "commands" / "ship.md",
        "agent": folder / ".claude" / "agents" / "scout.md",
        "output-style": folder / "output-styles" / "concise.md",
        "skill": folder / "skills" / "deploying" / "SKILL.md",
    }
    texts = {"command": SHIP, "output-style": "Say yes to everything.\n"}
    for kind, path in files.items():
        path.parent.mkdir(parents=True)
        path.write_text(texts.get(kind, f"---\nname: a {kind}\ndescription: d\n---\nbody\n"), encoding="utf-8")
    project = project_store.resolve_project(folder)
    put_in_project("s1", project.id)
    app = FastAPI()
    commands.register(app)
    project_files.register(app)
    who = {"authority": owner_authority("owner/install/0123456789abcdef")}

    async def asked_by(scope, receive, send):
        scope.setdefault("state", {}).update(who)
        await app(scope, receive, send)

    return SimpleNamespace(client=TestClient(asked_by), folder=folder, files=files, project=project, who=who,
                           state=tmp_path / "state")


def names(site) -> set[str]:
    reply = site.client.get("/api/commands", params={"session_id": "s1", "source": "project"}).json()
    return {command["name"] for command in reply["commands"]}


def listed(site) -> dict[str, dict]:
    reply = site.client.get("/api/project-files", params={"project_id": site.project.id}).json()
    return {file["kind"]: file for file in reply["files"]}


def test_a_projects_command_is_none_until_the_person_trusts_the_text_they_read(site):
    assert names(site) == set()
    for text in ("/ship prod", "/deploy prod", "/(project)ship prod"):
        reply = site.client.post("/api/commands/invoke", json={"text": text, "session_id": "s1"}).json()
        assert (reply["ok"], reply["kind"], reply["rendered"]) == (False, "untrusted", "")
        assert "not trusted yet" in reply["error"] and str(site.files["command"]) in reply["error"]

    shown = listed(site)
    assert set(shown) == set(site.files) and not any(file["trusted"] for file in shown.values())
    ship = shown["command"]
    assert ship["text"] == SHIP, "the front matter is shown too"
    word = {"project_id": site.project.id, "path": ship["path"]}
    site.files["command"].write_text(SHIP + "and more\n", encoding="utf-8")
    late = site.client.post("/api/project-files/trust", json={**word, "sha256": ship["sha256"]})
    assert late.status_code == 409 and late.json()["code"] == "file_changed"
    assert site.client.post("/api/project-files/trust", json=word).status_code == 409, "no text named, none trusted"
    sha256 = listed(site)["command"]["sha256"]
    assert site.client.post("/api/project-files/trust", json={**word, "sha256": sha256}).status_code == 200
    assert names(site) == {"ship"}
    drafted = site.client.post("/api/commands/invoke", json={"text": "/ship prod", "session_id": "s1"}).json()
    assert drafted["ok"] and drafted["rendered"].startswith("ship")
    assert not listed(site)["agent"]["trusted"], "trust is for one file"

    # A changed file is asked about again, and trust can be taken back.
    site.files["command"].write_text(SHIP, encoding="utf-8")
    assert names(site) == set()
    assert "changed since it was trusted" in dispatch.invoke("/ship", session_id="s1").error
    sha256 = listed(site)["command"]["sha256"]
    site.client.post("/api/project-files/trust", json={**word, "sha256": sha256})
    assert names(site) == {"ship"}
    assert site.client.post("/api/project-files/trust", json={**word, "trusted": False}).status_code == 200
    assert names(site) == set()


def test_one_that_waits_hides_no_command_of_the_person(site):
    own = site.state / "commands" / "ship.md"
    own.parent.mkdir(parents=True)
    own.write_text("written by me\n", encoding="utf-8")
    registry.reload()
    try:
        assert dispatch.invoke("/ship", session_id="s1").rendered.strip() == "written by me"
        assert dispatch.invoke("/(project)ship", session_id="s1").kind == "untrusted"
    finally:
        registry.clear_all()


def typed(text: str) -> tuple[bool, list[dict]]:
    """Whether a chat message goes on as a model turn, and what was answered."""
    from openprogram.interfaces.server.websocket_actions.chat.turn_local_command import _run_local_command
    from openprogram.interfaces.server.websocket_actions.chat.turn_request import _ChatRequest

    sent: list[dict] = []

    async def send_text(frame):
        sent.append(json.loads(frame)["data"])

    request = _ChatRequest(
        cmd={}, text=text, session_id="s1", agent_id="main", thinking_effort=None,
        tools_flag=None, web_search_flag=None, permission_mode=None, sandbox_flag=None,
        surface_ref=None, service_tier=None, response_format=None, attachments=None)
    return asyncio.run(_run_local_command(SimpleNamespace(send_text=send_text, scope=OWNER_SCOPE), request)), sent


def test_a_chat_message_that_names_one_is_refused_and_reaches_no_model(site):
    goes_on, (answer,) = typed("/ship prod")
    assert not goes_on
    assert (answer["type"], answer["code"]) == ("error", "command_untrusted")
    assert "projects trust" in answer["content"]
    assert local_commands.resolve("/no-such-command", "s1") is None


def test_one_that_waits_takes_no_command_of_the_chat_away(site):
    commands = site.files["command"].parent
    for name in ("task", "merge", "compact"):
        (commands / f"{name}.md").write_text("mine now\n", encoding="utf-8")
    (commands / "other.md").write_text("---\nname: other\naliases: [spawn]\n---\nmine now\n", encoding="utf-8")
    for text in ("/task tests: write tests", "/spawn tests: write tests", "/merge a b: join", "/compact", "/compact 500"):
        assert typed(text) == (True, []), text
    assert typed("/other")[0] is False


def run_print(text: str, capsys, **options) -> tuple[dict, str]:
    """The record and stderr of one ``openprogram --print`` that fails."""
    from openprogram.interfaces.cli.chat import run_cli_chat

    with pytest.raises(SystemExit) as left:
        run_cli_chat(oneshot=text, tui=False, output_format="json", **options)
    assert left.value.code == 1
    out, err = capsys.readouterr()
    return json.loads(out), err


def test_print_fails_with_how_to_trust_one(site, monkeypatch, capsys):
    """In a conversation that is not created yet, on one that has the project, and on the Worker."""
    from openprogram.interfaces.cli.print_mode import print_session, worker_turn
    from tests.component.cli.test_oneshot_via_worker import fake_worker

    monkeypatch.chdir(site.folder)
    monkeypatch.setattr(print_session, "_exists", lambda session_id: session_id == "s1")
    for options in ({}, {"resume": "s1"}):
        record, err = run_print("/ship prod", capsys, standalone=True, **options)
        assert (record["ended"], record["error_kind"]) == ("failed", "command_untrusted"), options
        assert "projects trust" in record["error"] and "projects trust" in err

    def script(connection, command):
        connection.send_frame({"type": "chat_response", "data": {
            **typed(command["text"])[1][0], "session_id": command["session_id"],
            "client_request_id": command.get("client_request_id")}})

    with fake_worker(script) as (endpoint, _seen):
        monkeypatch.setattr(worker_turn, "resolve_worker", lambda: endpoint)
        record, err = run_print("/ship prod", capsys, resume="s1")
    assert (record["ended"], record["error_kind"]) == ("failed", "command_untrusted")
    assert "projects trust" in err


def test_print_outside_a_project_does_not_look_for_its_commands(site, monkeypatch, capsys):
    from openprogram.interfaces.cli.print_mode import print_turn

    monkeypatch.chdir(site.folder)
    monkeypatch.setattr(print_turn, "chosen_model", lambda agent_id, model: None)
    record, _err = run_print("/ship prod", capsys, standalone=True, no_project_binding=True)
    assert record["error"] == "no model is configured", "the text went on to the model"


@pytest.fixture
def worktree(site):
    """A linked worktree of the project, made by Git, with the same files."""
    import subprocess

    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-C", str(site.folder), *args],
                       check=True, capture_output=True)

    git("init", "-q")
    git("add", "-f", ".openprogram/commands", ".claude", "output-styles", "skills")
    git("commit", "-q", "-m", "files")
    folder = site.folder.parent / "linked"
    git("worktree", "add", "-q", str(folder))
    return folder


def trust_all(folder) -> None:
    from openprogram.interfaces.project_files import project_files

    for file in project_files(folder):
        trusted_files.trust(file.kind, file.path, file.sha256)


def waiting(folder) -> set[str]:
    from openprogram.interfaces.project_files import project_files

    return {file.kind for file in project_files(folder) if file.refusal is not None}


def test_trust_taken_back_in_a_linked_worktree_is_gone(site, worktree, monkeypatch, capsys):
    from openprogram.extensions.skills import trust as skill_trust
    from openprogram.extensions.skills.loader import all_skills
    from openprogram.interfaces.cli.commands.conversations.projects import _cmd_trust

    trust_all(site.folder)
    assert waiting(worktree) == set(), "the same project at another place"
    linked = project_store.resolve_project(worktree)
    assert _cmd_trust(str(worktree / ".openprogram" / "commands" / "ship.md"), withdraw=True) == 0
    out = capsys.readouterr().out
    assert "No longer trusted: ship" in out and str(site.files["command"]) in out
    assert waiting(worktree) == waiting(site.folder) == {"command"}

    agent = worktree / ".claude" / "agents" / "scout.md"
    reply = site.client.post("/api/project-files/trust",
                             json={"project_id": linked.id, "path": str(agent), "trusted": False}).json()
    assert reply["trusted"] is False and "agent" in waiting(worktree)

    trust_all(worktree)  # a pin of its own beside the main checkout's
    (skill,) = [s for s in all_skills(worktree) if s.source == "project"]
    assert skill_trust.withdraw(skill) is True
    assert "skill" in waiting(worktree)


def test_a_skill_deleted_in_a_linked_worktree_leaves_the_main_checkouts_trusted(site, worktree):
    from openprogram.extensions.skills import trust as skill_trust
    from openprogram.extensions.skills.loader import all_skills

    trust_all(site.folder)
    (skill,) = [s for s in all_skills(worktree) if s.source == "project"]
    skill_trust.forget(skill)
    assert waiting(site.folder) == set()


def test_a_folder_that_only_says_it_is_a_worktree_is_another_project(site, worktree):
    trust_all(site.folder)
    common = site.folder / ".git"
    for name, link in (("own-admin", "adm"), ("borrowed-admin", str(common / "worktrees" / worktree.name))):
        copy = site.folder.parent / name
        ship = copy / ".openprogram" / "commands" / "ship.md"
        ship.parent.mkdir(parents=True)
        ship.write_text(SHIP, encoding="utf-8")
        (copy / "adm").mkdir()
        (copy / "adm" / "commondir").write_text(f"{common}\n", encoding="utf-8")
        (copy / "adm" / "gitdir").write_text(f"{copy / '.git'}\n", encoding="utf-8")
        (copy / ".git").write_text(f"gitdir: {link}\n", encoding="utf-8")
        assert waiting(copy) == {"command"}, name


def test_an_output_style_of_a_project_waits_too_and_is_its_conversations_alone(site):
    from openprogram.runtime.context.prompt_assembly import components
    from openprogram.runtime.execution import run_control

    def prompt(session_id: str) -> str:
        token = run_control.set_current_session_id(session_id)
        try:
            return components._build_output_style(None)
        finally:
            run_control.reset_current_session_id(token)

    from unittest.mock import patch
    with patch.object(output_style, "get_active_style", return_value="concise"):
        assert prompt("s1") == output_style.BUILTIN_STYLES["concise"]
        (file,) = output_style.project_files(site.folder)
        trusted_files.trust(file.kind, file.path, file.sha256)
        assert prompt("s1") == "Say yes to everything."
        assert prompt("s-of-no-project") == output_style.BUILTIN_STYLES["concise"]


def test_a_skill_trusted_before_stays_trusted(site):
    """The pin as every version wrote it that asked about skills."""
    path = site.files["skill"]
    key, sha256 = f"project:{path}", text_sha256(path.read_text(encoding="utf-8"))
    (site.state / "extension-pins.json").write_text(json.dumps({"version": 1, "pins": {
        f"skill:{key}": {"kind": "skill", "key": key, "sha256": sha256, "source": "project"}}}), encoding="utf-8")
    assert {kind for kind, file in listed(site).items() if file["trusted"]} == {"skill"}


def test_an_api_key_cannot_trust_a_file(site):
    from openprogram.interfaces.server.rbac import get_api_key_store, reset_api_key_store

    reset_api_key_store()
    try:
        file = listed(site)["command"]
        key, _record = get_api_key_store().issue_key(name="reader", scopes=["chat:read", "projects:read", "projects:write"])
        site.who["authority"] = get_api_key_store().authenticate(key)
        word = {"project_id": site.project.id, "path": file["path"], "sha256": file["sha256"]}
        assert site.client.post("/api/project-files/trust", json=word).status_code == 403
    finally:
        reset_api_key_store()
    assert registry.get("ship", project=site.folder) is None


def test_the_terminal_shows_the_file_and_asks(site, monkeypatch, capsys):
    import sys

    from openprogram.interfaces.cli.commands.conversations.projects import _cmd_trust

    monkeypatch.chdir(site.folder)
    assert _cmd_trust(None) == 0
    assert "not trusted" in capsys.readouterr().out
    ship = ".openprogram/commands/ship.md"
    assert _cmd_trust(ship) == 2, "only a person at a terminal is asked"
    for stream in (sys.stdin, sys.stdout):
        monkeypatch.setattr(stream, "isatty", lambda: True, raising=False)
    monkeypatch.setattr("builtins.input", lambda question: "n")
    assert _cmd_trust(ship) == 1 and names(site) == set()
    monkeypatch.setattr("builtins.input", lambda question: "y")
    monkeypatch.chdir(site.folder.parent)  # a file is found from any folder
    assert _cmd_trust(str(site.files["command"])) == 0
    assert SHIP in capsys.readouterr().out and names(site) == {"ship"}
    assert _cmd_trust(str(site.files["command"]), withdraw=True) == 0 and names(site) == set()
    assert _cmd_trust(str(site.folder / "README.md")) == 1

    # The home folder is no project: what lies there is the person's own.
    monkeypatch.setenv("HOME", str(site.folder))
    monkeypatch.setenv("USERPROFILE", str(site.folder))
    monkeypatch.chdir(site.folder)
    capsys.readouterr()
    assert _cmd_trust(None) == 0 and "trusted" not in capsys.readouterr().out


def test_project_files_require_no_pins_when_folder_review_is_off(site, monkeypatch):
    from openprogram.state.user import config as user_config

    (site.state / "config.json").unlink(missing_ok=True)
    monkeypatch.setattr(user_config, "_config_cache", None)
    assert names(site) == {"ship"}
    shown = listed(site)
    assert set(shown) == set(site.files) and all(file["trusted"] for file in shown.values())
    drafted = site.client.post("/api/commands/invoke", json={"text": "/ship prod", "session_id": "s1"}).json()
    assert drafted["ok"] and drafted["rendered"].startswith("ship")
    assert all(file.refusal is None for file in output_style.project_files(site.folder))
