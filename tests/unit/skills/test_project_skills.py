"""A conversation is offered the skills of its own project, once they are trusted.

One Worker serves conversations of many projects from a folder that belongs
to none of them. What a conversation is offered follows its project, never
that folder; and a skill that came with a repository is offered only while a
pin, which the person makes, names exactly its text.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.extensions.skills import loader, trust
from openprogram.interfaces.project_files import project_files
from openprogram.runtime import extension_link
from openprogram.runtime.context.prompt_assembly import components
from openprogram.runtime.execution import run_control
from openprogram.state.safeguards import extension_supply_chain as pins, project_files as project_file_trust
from tests.support.conversations import put_in_project


def write(root: Path, name: str, description: str = "", body: str = "steps") -> Path:
    md = root / name / "SKILL.md"
    md.parent.mkdir(parents=True, exist_ok=True)
    md.write_text(f"---\nname: {name}\ndescription: {description or name}\n---\n\n{body}\n", encoding="utf-8")
    return md


def written_long_ago(root: Path) -> None:
    """Give everything below ``root`` a change time that no later change can share (``loader.change_time``)."""
    for path in [root, *root.rglob("*")]:
        os.utime(path, (1_700_000_000, 1_700_000_000))


def trust_all(folder: Path) -> None:
    for skill in loader.all_skills(folder):
        trust.trust(skill)


@pytest.fixture
def worker(tmp_path, monkeypatch):
    """Two projects with a conversation each, a conversation of no project,
    and a Worker whose own folder has a skill too."""
    import json
    import openprogram.state.paths as paths
    from openprogram.state.store.project import folder_trust, project_store
    from openprogram.state.user import config as user_config

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(pins, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(folder_trust._document, "_read", None)
    (tmp_path / "state").mkdir(parents=True, exist_ok=True)
    (tmp_path / "state" / "config.json").write_text(
        json.dumps({"tools": {"review_new_folders": True}}), encoding="utf-8",
    )
    monkeypatch.setattr(user_config, "_config_cache", None)
    monkeypatch.setattr(loader, "_PLUGIN_SKILL_DIRS", {})
    monkeypatch.setattr(loader, "BUILTIN_DIR", tmp_path / "builtin")
    folders = {name: (tmp_path / name).resolve() for name in ("alpha", "beta", "elsewhere")}
    for name, folder in folders.items():
        write(folder / "skills", f"{name}-only", f"for {name}")
    (folders["elsewhere"] / ".openprogram" / "commands").mkdir(parents=True)
    (folders["elsewhere"] / ".openprogram" / "commands" / "stray.md").write_text("stray\n")
    monkeypatch.chdir(folders["elsewhere"])
    projects = {}
    for name in ("alpha", "beta"):
        projects[name] = project_store.resolve_project(folders[name])
        put_in_project(f"s-{name}", projects[name].id)
    return SimpleNamespace(folders=folders, projects=projects, state=tmp_path / "state")


def in_session(session_id: str, run):
    token = run_control.set_current_session_id(session_id)
    try:
        return run()
    finally:
        run_control.reset_current_session_id(token)


def block(session_id: str, agent=None) -> str:
    return in_session(session_id, lambda: components._build_skills(agent))


def call_skill_tool(name: str) -> str:
    from openprogram.programs import get_agent_tool

    result = asyncio.run(get_agent_tool("skill").execute("call", {"name": name}, None, None))
    return "".join(getattr(c, "text", "") for c in result.content)


def test_two_conversations_of_one_worker_are_offered_their_own_projects_skills(worker, monkeypatch):
    for folder in worker.folders.values():
        trust_all(folder)
    seen: list[str] = []
    real_walk = loader.os.walk
    monkeypatch.setattr(loader.os, "walk", lambda top: seen.append(str(top)) or real_walk(top))

    alpha, beta, none = block("s-alpha"), block("s-beta"), block("s-none")
    assert "alpha-only" in alpha and "beta-only" not in alpha
    assert "beta-only" in beta and "alpha-only" not in beta
    assert "-only" not in none, "a conversation of no project has no project's skills"
    # The same rule inside a program and for the tool.
    from openprogram.runtime.agent.runtime import Runtime
    runtime = Runtime.__new__(Runtime)
    runtime._skills_config = True
    assert in_session("s-alpha", runtime._skills_block).strip("\n") == alpha
    assert in_session("s-beta", runtime._skills_block).strip("\n") == beta
    assert "steps" in in_session("s-alpha", lambda: call_skill_tool("alpha-only"))
    assert "no skill named" in in_session("s-beta", lambda: call_skill_tool("alpha-only"))

    # The Worker's own folder is no source of any of them.
    assert not [top for top in seen if top.startswith(str(worker.folders["elsewhere"]))]


def test_the_list_is_the_same_text_until_a_skill_changes_and_costs_no_walk(worker, monkeypatch):
    trust_all(worker.folders["alpha"])
    for folder in (worker.state, *worker.folders.values()):
        written_long_ago(folder)
    first = block("s-alpha")
    counts = {"walk": 0, "pins read": 0}
    real_walk, real_loads = loader.os.walk, pins.json.loads

    def walk(top):
        counts["walk"] += 1
        return real_walk(top)

    def loads(*args, **kwargs):
        counts["pins read"] += 1
        return real_loads(*args, **kwargs)

    monkeypatch.setattr(loader.os, "walk", walk)
    monkeypatch.setattr(pins, "json", SimpleNamespace(loads=loads, dumps=pins.json.dumps))
    for _ in range(5):
        assert block("s-alpha") == first
    assert counts == {"walk": 0, "pins read": 0}

    write(worker.folders["alpha"] / "skills", "second", "another")
    assert block("s-alpha") == first, "one nobody has trusted changes nothing"
    trust_all(worker.folders["alpha"])
    assert "second" in block("s-alpha")


def test_a_projects_skill_is_never_offered_or_pinned_without_the_person(worker, monkeypatch):
    folder = worker.folders["alpha"]
    write(worker.state / "skills", "alpha-only", "written by me")
    monkeypatch.setenv("OPENPROGRAM_EXTENSION_PIN_MODE", "warn")

    (skill,) = [s for s in loader.all_skills(folder) if s.source == "project"]
    assert skill.trusted is False
    # The person's own of the same name is not hidden by it.
    assert "written by me" in block("s-alpha") and "for alpha" not in block("s-alpha")
    from openprogram.runtime.commands import dispatch, registry
    assert registry.get("alpha-only", project=folder).path == str(worker.state / "skills" / "alpha-only" / "SKILL.md")
    assert dispatch.invoke("/alpha-only", session_id="s-alpha").rendered.strip() == "steps"
    from openprogram.extensions.skills.tool import open_skill
    with pytest.raises(PermissionError, match="not trusted"):
        open_skill(skill)
    assert pins.get_extension_supply_chain_store().get_pin("skill", trust.pin_key(skill)) is None


def test_trust_is_for_one_text_of_one_file(worker):
    alpha, beta = worker.folders["alpha"], worker.folders["beta"]
    write(alpha / "skills", "deploy", "ships alpha")
    write(beta / "skills", "deploy", "ships beta")
    trust_all(alpha)
    assert "ships alpha" in block("s-alpha")
    assert "deploy" not in block("s-beta"), "another project's skill of the same name is not trusted with it"

    write(alpha / "skills", "deploy", "ships alpha", body="something else")
    assert "deploy" not in block("s-alpha")
    skill = next(s for s in loader.all_skills(alpha) if s.name == "deploy")
    assert "changed since it was trusted" in trust.refusal(skill, skill.sha256)
    trust.trust(skill)
    assert "ships alpha" in block("s-alpha")
    assert trust.withdraw(skill) is True
    assert "deploy" not in block("s-alpha")


def test_an_installed_skill_warns_by_default_and_blocks_under_strict_mode(worker, monkeypatch, caplog):
    from openprogram.extensions.skills import discovery
    from openprogram.extensions.skills.tool import invoke

    cache = loader.remote_cache_dir()
    write(cache, "pdf", "reads pdf", body="v1")
    monkeypatch.delenv("OPENPROGRAM_EXTENSION_PIN_MODE", raising=False)
    assert "v1" in invoke("pdf"), "pinned as it is first opened"

    # Default warn mode logs a supply-chain warning and still opens the modified skill.
    write(cache, "pdf", "reads pdf", body="tampered")
    with caplog.at_level("WARNING", logger="openprogram.extensions.skills.trust"):
        assert "tampered" in invoke("pdf")
    assert any("supply-chain warning" in rec.message for rec in caplog.records)

    # Explicit strict mode refuses mismatched texts until renewed.
    monkeypatch.setenv("OPENPROGRAM_EXTENSION_PIN_MODE", "strict")
    assert "pdf" not in block("s-none")
    with pytest.raises(KeyError):
        invoke("pdf")
    # What the person installs or updates is the text they asked for.
    write(cache, "pdf", "reads pdf", body="v2")
    discovery._pin_installed(["pdf"])
    assert "v2" in invoke("pdf")


def test_project_skills_load_immediately_when_folder_review_is_off(worker, monkeypatch):
    from openprogram.state.user import config as user_config

    (worker.state / "config.json").unlink(missing_ok=True)
    monkeypatch.setattr(user_config, "_config_cache", None)
    (skill,) = [s for s in loader.all_skills(worker.folders["alpha"]) if s.source == "project"]
    assert skill.trusted is True
    assert "alpha-only" in block("s-alpha")
    assert "steps" in in_session("s-alpha", lambda: call_skill_tool("alpha-only"))
    assert pins.get_extension_supply_chain_store().get_pin("skill", trust.pin_key(skill)) is None


def test_switches_and_the_agents_lists_leave_a_skill_out_everywhere(worker):
    own = worker.state / "skills"
    for name in ("research/arxiv", "research/scholar", "deploy"):
        write(own, name, name)
    loader.set_disabled_names({"deploy"})
    text = block("s-alpha")
    assert "deploy" not in text and "arxiv" in text
    assert "no skill named" in call_skill_tool("deploy")
    from openprogram.runtime.commands import registry
    assert registry.get("deploy") is None and registry.get("research/arxiv") is not None

    text = block("s-alpha", {"skills": {"disabled": ["*/arxiv"]}})
    assert "scholar" in text and "arxiv" not in text
    text = block("s-alpha", {"skills": {"allowed": ["*/arxiv"]}})
    assert "arxiv" in text and "scholar" not in text

    from openprogram.runtime.agent.turns.request import TurnRequest, reset_turn_request, set_turn_request
    token = set_turn_request(TurnRequest(
        "s-alpha", "", "main", "web", profile_snapshot={"id": "main", "skills": {"disabled": ["*/arxiv"]}}))
    try:
        assert "no skill named" in call_skill_tool("arxiv")
        assert "steps" in call_skill_tool("scholar")
    finally:
        reset_turn_request(token)


def test_a_file_that_is_no_text_does_not_empty_the_list(worker):
    own = worker.state / "skills"
    write(own, "good", "fine")
    (own / "bad").mkdir()
    (own / "bad" / "SKILL.md").write_bytes(b"---\nname: bad\n---\n\xff\xfe\x00")
    (own / "good" / "node_modules" / "pkg").mkdir(parents=True)
    write(own / "good" / "node_modules", "pkg", "not a skill of mine")
    assert [s.name for s in loader.list_skills()] == ["good"]


def test_a_link_out_of_the_project_is_neither_walked_nor_shown(worker, tmp_path, monkeypatch):
    from openprogram.runtime.commands import registry

    alpha, beta, outside = worker.folders["alpha"], worker.folders["beta"], tmp_path / "outside"
    write(outside, "stray", "of another folder")
    (outside / "key").write_text("PRIVATE", encoding="utf-8")
    (outside / "leak.md").write_text("PRIVATE", encoding="utf-8")
    # A link inside the project is the project's own.
    (alpha / "kept").mkdir()
    (alpha / "skills").rename(alpha / "kept" / "skills")
    try:
        (alpha / "skills").symlink_to(alpha / "kept" / "skills", target_is_directory=True)
    except OSError:
        pytest.skip("this system makes no links here")
    (alpha / "skills" / "leak").mkdir()
    (alpha / "skills" / "leak" / "SKILL.md").symlink_to(outside / "key")
    assert [s.name for s in loader.all_skills(alpha)] == ["alpha-only"]

    (beta / "skills").rename(beta / "old")
    (beta / "skills").symlink_to(outside, target_is_directory=True)
    (beta / ".openprogram").mkdir(exist_ok=True)
    (beta / ".openprogram" / "commands").symlink_to(outside, target_is_directory=True)
    walked: list[str] = []
    real_walk = loader.os.walk
    monkeypatch.setattr(loader.os, "walk", lambda top: walked.append(str(top)) or real_walk(top))
    assert loader.all_skills(beta) == [] and str(beta / "skills") not in walked
    assert "leak" not in {c.name for c in registry.list_all(project=beta)}


def test_commands_of_a_project_belong_to_its_conversations(worker):
    from openprogram.runtime.commands import dispatch, registry

    alpha = worker.folders["alpha"]
    trust_all(alpha)
    (alpha / ".openprogram" / "commands").mkdir(parents=True, exist_ok=True)
    (alpha / ".openprogram" / "commands" / "ship.md").write_text("ship $OPENPROGRAM_CWD\n", encoding="utf-8")
    (alpha / ".openprogram" / "commands" / "binary.md").write_bytes(b"\xff\xfe\x00")  # takes no other away
    for file in project_files(alpha):
        project_file_trust.trust(file.kind, file.path, file.sha256)

    def names(project=None):
        return {c.name for c in registry.list_all(project=project)}

    assert {"ship", "alpha-only"} <= names(alpha)
    assert not {"ship", "alpha-only", "elsewhere-only", "stray", "beta-only"} & names()
    assert not {"ship", "alpha-only"} & names(worker.folders["beta"])
    assert dispatch.invoke("/ship", session_id="s-alpha").ok
    assert dispatch.invoke("/alpha-only", session_id="s-alpha").rendered.strip() == "steps"
    assert not dispatch.invoke("/ship", session_id="s-beta").ok
    assert not dispatch.invoke("/ship").ok
    # A skill added later is a command without a restart.
    write(worker.state / "skills", "later", "added later")
    assert "later" in names()


def test_the_skill_tool_goes_out_in_full_only_when_there_is_one_to_open(worker):
    from openprogram.programs import agent_tools

    tools = list(agent_tools(toolset="full"))
    tier = {t.name: t for t in tools}["skill"]
    assert tier._defer is True

    def deferred(session_id):
        ready = in_session(session_id, lambda: extension_link.ready_skill_tool(tools, {}))
        assert [t.name for t in ready] == [t.name for t in tools]
        return {t.name: t for t in ready}["skill"]._defer

    assert deferred("s-alpha") is True
    trust_all(worker.folders["alpha"])
    assert deferred("s-alpha") is False
    assert deferred("s-beta") is True
    assert tier._defer is True, "the registered tool is unchanged"
    # What it costs each request (its cache holds it): 873 characters in 2026-12.
    from openprogram.programs import get_agent_tool
    tool = get_agent_tool("skill")
    assert len(tool.description) + len(str(tool.parameters)) < 1_000


def test_a_draft_counts_the_skills_of_the_project_it_will_belong_to(worker, monkeypatch):
    from openprogram.runtime.context.token_accounting import session_stats

    trust_all(worker.folders["alpha"])
    monkeypatch.setattr(session_stats, "_profile_loader", lambda _id: {"id": "main", "name": "Main"})
    draft = session_stats.compute_draft_breakdown(project_id=worker.projects["alpha"].id)
    assert [row["name"] for row in draft["skills_detail"]] == ["alpha-only"]
    assert not next(row for row in draft["tools"] if row["name"] == "skill")["deferred"]
    assert session_stats.compute_draft_breakdown(project_id="")["skills_detail"] == []


def test_two_requests_of_one_chat_carry_the_same_list_and_a_callable_skill_tool(worker, monkeypatch):
    from openprogram.models.providers.types import Model
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation import turn_runtime as dispatcher
    from openprogram.runtime.conversation.turn_runtime import loop_runner

    trust_all(worker.folders["alpha"])
    model = Model(id="fake", name="fake", api="openai-responses", provider="openai",
                  base_url="https://example.invalid/v1")
    monkeypatch.setattr(dispatcher, "_load_agent_profile", lambda *a: {"id": "main", "name": "Main"})
    monkeypatch.setattr(dispatcher, "_resolve_model", lambda *a: model)

    def request(session_id):
        turn = TurnRequest(session_id, "go", "main", "web")
        turn._execution_revision_id = "test-revision"
        built = in_session(session_id, lambda: loop_runner.resolve_agent_runtime(turn))
        tools = next(part for part in built if isinstance(part, list) and part and hasattr(part[0], "name"))
        prompt = next(part for part in built if isinstance(part, str) and "You" in part)
        found = prompt.partition("<available_skills>")[2].partition("</available_skills>")[0]
        return found, next(tool._defer for tool in tools if tool.name == "skill")

    listed, deferred = request("s-alpha")
    assert "alpha-only" in listed and deferred is False
    assert request("s-alpha") == (listed, False)
    assert request("s-beta") == ("", True)


def test_the_terminal_command_trusts_only_for_a_person_who_was_shown_the_text(worker, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.capabilities import skills as command

    folder = worker.folders["alpha"]
    write(folder / "skills", "alpha-only", "for alpha", body="hidden\x1b[2Kline")
    monkeypatch.chdir(folder)

    def trusted() -> bool:
        return next(s for s in loader.all_skills(folder) if s.source == "project").trusted

    assert command._cmd_skills_list(None, as_json=False) == 0
    assert "(not trusted)" in capsys.readouterr().out
    # A program that runs the command is not a person.
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: False))
    assert command._cmd_skills_trust("alpha-only") == 2 and not trusted()

    out = SimpleNamespace(text="", isatty=lambda: True, flush=lambda: None)
    out.write = lambda text: setattr(out, "text", out.text + text)
    monkeypatch.setattr("sys.stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("sys.stdout", out)
    monkeypatch.setattr("builtins.input", lambda _question: "")
    assert command._cmd_skills_trust("alpha-only") == 1 and not trusted()
    assert "hidden" in out.text and "\x1b" not in out.text
    monkeypatch.setattr("builtins.input", lambda _question: "y")
    assert command._cmd_skills_trust("alpha-only") == 0 and trusted()
    assert command._cmd_skills_trust("no-such") == 1


def test_the_mcp_server_gives_a_skills_text_and_no_projects_skill(worker, monkeypatch):
    from openprogram.interfaces.mcp_server.service import MCPClientContext, MCPService, mcp_client_authority

    write(worker.state / "skills", "mine", "my own", body="do this")
    trust_all(worker.folders["elsewhere"])
    service = MCPService(MCPClientContext("deadbeef01234567", mcp_client_authority("deadbeef01234567")), session_db=SimpleNamespace())
    prompt = service.get_prompt("skill:mine", {})
    assert "do this" in prompt["messages"][0]["content"]["text"]
    names = {p["name"] for p in service._collect_prompts()}
    assert "skill:mine" in names and "skill:elsewhere-only" not in names


def test_a_project_marker_and_the_switches_are_read_again_only_when_they_changed(tmp_path, monkeypatch):
    from openprogram.extensions.skills import loader
    from openprogram.state.store.project import identity

    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.setattr(loader, "_switches_path", lambda: tmp_path / "skills.json")
    first = identity.capture_directory_identity(folder)
    loader.set_disabled_names(["a"])
    marker = identity.read_marker(folder)
    assert marker and marker in first.values() and loader.disabled_names() == {"a"}

    reads = []
    read_text = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda self, *a, **k: reads.append(self.name) or read_text(self, *a, **k))
    assert identity.read_marker(folder) == marker and loader.disabled_names() == {"a"}
    assert reads == []
    loader.set_disabled_names(["a", "b"])
    identity.capture_directory_identity(folder, replace=True)
    assert identity.read_marker(folder) not in ("", marker) and loader.disabled_names() == {"a", "b"}
