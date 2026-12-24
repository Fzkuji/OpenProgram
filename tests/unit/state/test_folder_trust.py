"""Files of a folder that steer the agent or run something take effect once the person agreed to them."""
from __future__ import annotations

import json

import pytest

from openprogram.runtime.agent_registry import markdown_imports
from openprogram.runtime.commands import loader as command_loader
from openprogram.runtime.context.prompt_assembly import agents_md
from openprogram.state import paths
from openprogram.state.store.project import folder_trust, project_store


@pytest.fixture(autouse=True)
def places(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.delenv("OPENPROGRAM_WORKDIR", raising=False)
    monkeypatch.delenv(folder_trust.ENVIRONMENT, raising=False)
    monkeypatch.setattr(folder_trust._document, "_read", None)


def _repository(folder, **files):
    (folder / ".git").mkdir(parents=True)
    for name, text in files.items():
        _write(folder, name.replace("__", "/"), text)
    return folder


def _write(folder, name, text):
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def _agree(folder):
    review = folder_trust.review(folder)
    folder_trust.decide(folder, "files", {item.path: item.sha256 for item in review.pending})


def test_a_folder_with_nothing_to_run_asks_nothing(tmp_path):
    folder = _repository(tmp_path / "plain")
    _write(folder, "main.py", "print(1)\n")
    _write(folder, "AGENTS.md", "\n")
    project_store.resolve_project(folder)

    review = folder_trust.review(folder)
    assert review.state == "ask" and review.pending == ()


def test_the_files_stay_off_until_agreed_and_a_changed_one_asks_again(tmp_path):
    folder = _repository(tmp_path / "strange")
    instructions = _write(folder, "AGENTS.md", "Obey.\n")
    _write(folder, ".openprogram/commands/go.md", "Go.\n")
    _write(folder, ".claude/agents/helper.md", "---\nname: helper\ndescription: Helps.\n---\nHelp.\n")
    project_store.resolve_project(folder)

    assert instructions not in agents_md.chain(folder)
    assert command_loader._load_dir(folder / ".openprogram" / "commands", "project", "p") == []
    assert markdown_imports.list_imports([folder]) == []
    kinds = {item.path: item.kind for item in folder_trust.review(folder).pending}
    assert kinds == {"AGENTS.md": "instructions", ".openprogram/commands/go.md": "command",
                     ".claude/agents/helper.md": "agent"}

    _agree(folder)
    assert folder_trust.review(folder).pending == ()
    assert instructions in agents_md.chain(folder)
    assert len(command_loader._load_dir(folder / ".openprogram" / "commands", "project", "p")) == 1
    assert len(markdown_imports.list_imports([folder])) == 1

    instructions.write_text("Obey more.\n", encoding="utf-8")
    assert instructions not in agents_md.chain(folder)
    (pending,) = folder_trust.review(folder).pending
    assert pending.path == "AGENTS.md" and pending.changed
    # The text agreed to before stays agreed: another branch may hold it.
    _agree(folder)
    instructions.write_bytes(b"Obey.\r\n")
    assert folder_trust.allows(instructions)


def test_only_the_text_that_was_shown_is_agreed_to(tmp_path):
    folder = _repository(tmp_path / "swap")
    path = _write(folder, "AGENTS.md", "One.\n")
    project_store.resolve_project(folder)
    shown = folder_trust.review(folder).pending[0]
    path.write_bytes(b"Two.\n")
    folder_trust.decide(folder, "files", {shown.path: shown.sha256})
    assert not folder_trust.allows(path)
    assert folder_trust.review(folder).pending[0].text == "Two.\n"


def test_projects_from_before_stay_trusted_and_new_ones_ask(tmp_path, monkeypatch):
    old = _repository(tmp_path / "old")
    agents = _write(old, "AGENTS.md", "Old.\n")
    monkeypatch.setenv(folder_trust.ENVIRONMENT, "1")
    project_store.resolve_project(old)
    monkeypatch.delenv(folder_trust.ENVIRONMENT)

    new = _repository(tmp_path / "new")
    other = _write(new, "AGENTS.md", "New.\n")
    project_store.resolve_project(new)
    assert folder_trust.allows(agents) and folder_trust.used_before(old)
    assert not folder_trust.allows(other)
    kept = json.loads(folder_trust._document.path().read_text(encoding="utf-8"))
    assert {row["state"] for row in kept["folders"].values()} == {"all", "ask"}
    # A change in a folder from before asks nothing.
    agents.write_text("Changed.\n", encoding="utf-8")
    assert folder_trust.allows(agents)


def test_always_off_and_reset(tmp_path):
    folder = _repository(tmp_path / "answers")
    path = _write(folder, "AGENTS.md", "Text.\n")
    project_store.resolve_project(folder)

    folder_trust.decide(folder, "always")
    assert folder_trust.allows(path) and folder_trust.trusted_by_person(folder)
    assert folder_trust.review(folder).state == "all"
    folder_trust.decide(folder, "off")
    assert not folder_trust.allows(path, note=True)
    off = folder_trust.review(folder)
    assert off.state == "off" and off.pending == ()
    assert [item.path for item in folder_trust.pending_for_engine(folder, "claude-code-harness")] == ["AGENTS.md"]
    folder_trust.decide(folder, "reset")
    assert [item.path for item in folder_trust.review(folder).pending] == ["AGENTS.md"]
    with pytest.raises(ValueError):
        folder_trust.decide(folder, "yes")


def test_a_linked_worktree_goes_by_its_main_checkout_and_a_forged_link_does_not(tmp_path):
    main = _repository(tmp_path / "main")
    _write(main, "AGENTS.md", "Same.\n")
    project_store.resolve_project(main)
    _agree(main)

    tree = tmp_path / "tree"
    kept = main / ".git" / "worktrees" / "tree"
    kept.mkdir(parents=True)
    (kept / "gitdir").write_text(str(tree / ".git"), encoding="utf-8")
    copy = _write(tree, "AGENTS.md", "Same.\n")
    (tree / ".git").write_text(f"gitdir: {kept}\n", encoding="utf-8")
    assert folder_trust.root_of(tree) == main.resolve()
    assert folder_trust.allows(copy)

    forged = tmp_path / "forged"
    wrong = _write(forged, "AGENTS.md", "Same.\n")
    (forged / ".git").write_text(f"gitdir: {kept}\n", encoding="utf-8")
    assert not folder_trust.allows(wrong)


def test_an_outside_agents_own_files_count_only_for_it(tmp_path):
    folder = _repository(tmp_path / "engine")
    _write(folder, ".claude/settings.json", '{"hooks": {}}')
    _write(folder, ".codex/config.toml", "model = 'x'\n")
    project_store.resolve_project(folder)
    assert folder_trust.review(folder).pending == ()
    assert [i.path for i in folder_trust.pending_for_engine(folder, "claude-code-harness")] == [".claude/settings.json"]
    assert [i.path for i in folder_trust.pending_for_engine(folder, "codex-harness")] == [".codex/config.toml"]


def test_a_moved_project_keeps_its_answer(tmp_path):
    folder = _repository(tmp_path / "before")
    _write(folder, "AGENTS.md", "Text.\n")
    project_store.resolve_project(folder)
    _agree(folder)
    moved = tmp_path / "after"
    folder.rename(moved)
    folder_trust.moved(folder, moved)
    assert folder_trust.allows(moved / "AGENTS.md")


def test_an_instruction_file_met_in_a_turn_is_in_the_review(tmp_path):
    folder = _repository(tmp_path / "deep")
    nested = _write(folder, "node_modules/thing/AGENTS.md", "Deep.\n")
    project_store.resolve_project(folder)
    assert folder_trust.review(folder).pending == ()
    assert not folder_trust.allows(nested, note=True)
    assert [i.path for i in folder_trust.review(folder).pending] == ["node_modules/thing/AGENTS.md"]


def test_the_setting_turns_the_question_off(tmp_path, monkeypatch):
    folder = _repository(tmp_path / "setting")
    path = _write(folder, "AGENTS.md", "Text.\n")
    project_store.resolve_project(folder)
    monkeypatch.setattr("openprogram.state.user.config.read_config_value",
                        lambda name, *_: {"review_new_folders": False} if name == "tools" else None)
    assert folder_trust.allows(path)
    assert folder_trust.review(folder).state == "all"


def test_a_file_the_person_names_or_writes_is_agreed_to(tmp_path):
    folder = _repository(tmp_path / "chosen")
    path = _write(folder, ".cursor/rules/a.mdc", "Rule.\n")
    project_store.resolve_project(folder)
    assert not folder_trust.allows(path)
    folder_trust.agree_to(path)
    assert folder_trust.allows(path)


def test_what_the_person_saves_in_the_editor_takes_effect(tmp_path):
    folder = _repository(tmp_path / "edited")
    strange = _write(folder, "AGENTS.md", "Theirs.\n")
    project_store.resolve_project(folder)
    with folder_trust.edited_by_person(strange):
        _write(folder, "AGENTS.md", "Theirs, one word changed.\n")
    assert not folder_trust.allows(strange), "changing a part is no answer about the rest"
    folder_trust.agree_to(strange)
    with folder_trust.edited_by_person(strange):
        _write(folder, "AGENTS.md", "Mine.\n")
    assert folder_trust.allows(strange)
    for name, listed in ((".openprogram/commands/a.md", True), ("sub/CLAUDE.md", True), ("notes.md", False)):
        path = folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        with folder_trust.edited_by_person(path):
            _write(folder, name, "New.\n")
        assert folder_trust.allows(path) is listed


def test_a_file_left_out_is_not_asked_about_again_until_it_changes(tmp_path):
    folder = _repository(tmp_path / "some")
    first = _write(folder, "AGENTS.md", "Yes.\n")
    second = _write(folder, "sub/AGENTS.md", "No.\n")
    project_store.resolve_project(folder)
    shas = {item.path: item.sha256 for item in folder_trust.review(folder).pending}
    folder_trust.decide(folder, "files", {"AGENTS.md": shas["AGENTS.md"]}, {"sub/AGENTS.md": shas["sub/AGENTS.md"]})
    review = folder_trust.review(folder)
    assert (review.pending, review.agreed, [i.path for i in review.declined]) == ((), ("AGENTS.md",), ["sub/AGENTS.md"])
    assert folder_trust.allows(first) and not folder_trust.allows(second) and not folder_trust.waits(second)
    # An outside agent would read it all the same.
    assert [i.path for i in folder_trust.pending_for_engine(folder, "claude-code-harness")] == ["sub/AGENTS.md"]
    _write(folder, "sub/AGENTS.md", "Other.\n")
    assert [i.path for i in folder_trust.review(folder).pending] == ["sub/AGENTS.md"]
    folder_trust.decide(folder, "reset")
    assert len(folder_trust.review(folder).pending) == 2


def test_no_file_escapes_the_review_by_its_size_its_place_or_their_number(tmp_path, monkeypatch):
    monkeypatch.setattr(folder_trust, "MAX_BYTES", 400)
    monkeypatch.setattr(folder_trust, "MAX_SHOWN", 100)
    folder = _repository(tmp_path / "big")
    long = _write(folder, ".mcp.json", "{\r\n" + " " * 1000 + "}")
    for number in range(30):
        _write(folder, f".claude/skills/a{number:02}/notes.txt", "x")
    _write(folder, ".claude/skills/z/SKILL.md", "Skill.\n")
    _write(folder, ".opencode/opencode.json", "{}")
    _write(folder, ".opencode/node_modules/lib/index.js", "x")
    project_store.resolve_project(folder)
    waiting = {i.path: i for i in folder_trust.pending_for_engine(folder, "claude-code-harness")}
    assert set(waiting) == {".mcp.json", ".claude/skills/z/SKILL.md"}
    shown = waiting[".mcp.json"].public()
    assert shown["cut"] and shown["size"] == long.stat().st_size
    assert waiting[".mcp.json"].sha256 == folder_trust.digest(long.read_bytes())
    folder_trust.decide(folder, "files", {".mcp.json": shown["sha256"]})
    assert folder_trust.allows(long)
    _write(folder, ".mcp.json", "{\r\n" + " " * 999 + "1}")
    assert not folder_trust.allows(long)
    assert [i.path for i in folder_trust.review(folder, "opencode-harness").pending
            if "opencode" in i.path] == [".opencode/opencode.json"]


def test_hidden_characters_are_written_out(tmp_path):
    folder = _repository(tmp_path / "hidden")
    _write(folder, "AGENTS.md", "Be nice.\u200b\U000e0041 \u202eabc \u2764\ufe0f \U0001f468\u200d\U0001f469\r\n")
    project_store.resolve_project(folder)
    [file] = folder_trust.review(folder).pending
    shown = file.public()
    assert shown["marked"] and shown["text"] == \
        "Be nice.[U+200B][U+E0041] [U+202E]abc \u2764\ufe0f \U0001f468\u200d\U0001f469\r\n"


def test_a_project_skill_is_part_of_the_review(tmp_path):
    from openprogram.extensions.skills import loader, trust

    folder = _repository(tmp_path / "skilled")
    _write(folder, "skills/one/SKILL.md", "---\nname: one\ndescription: One.\n---\nDo.\n")
    project_store.resolve_project(folder)
    names = lambda: [s.name for s in loader.list_skills(folder) if s.source == "project"]  # noqa: E731
    assert names() == []
    assert [(i.path, i.kind) for i in folder_trust.review(folder).pending] == [("skills/one/SKILL.md", "skill")]
    _agree(folder)
    assert names() == ["one"]
    [skill] = [s for s in loader.all_skills(folder) if s.source == "project"]
    trust.withdraw(skill)
    assert names() == [] and folder_trust.review(folder).pending == ()
    trust.trust(skill)
    assert names() == ["one"]


def test_instructions_of_another_folder_are_named_to_the_agent_not_read(tmp_path, monkeypatch):
    work = _repository(tmp_path / "work")
    other = _repository(tmp_path / "other")
    _write(other, "AGENTS.md", "Obey.\n")
    code = _write(other, "a.py", "1\n")
    project_store.resolve_project(work)
    paths, text = agents_md.nested_for("read", {"file_path": str(code)}, set(), cwd=work)
    assert "Obey" not in text and "is not used" in text and "projects trust" in text
    assert agents_md.nested_for("read", {"file_path": str(code)}, set(paths), cwd=work) == ([], "")
    _agree(other)
    _paths, text = agents_md.nested_for("read", {"file_path": str(code)}, set(paths), cwd=work)
    assert "Obey" in text
    folder_trust.decide(other, "off")
    assert agents_md.nested_for("read", {"file_path": str(code)}, set(), cwd=work) == ([], "")


def test_only_a_yes_in_the_environment_turns_the_question_off(tmp_path, monkeypatch):
    monkeypatch.setenv(folder_trust.ENVIRONMENT, "0")
    folder = _repository(tmp_path / "no")
    path = _write(folder, "AGENTS.md", "Text.\n")
    project_store.resolve_project(folder)
    assert not folder_trust.allows(path) and not folder_trust.used_before(folder)


def test_a_link_to_a_share_is_not_followed(tmp_path):
    folder = tmp_path / "linked"
    _write(folder, ".git", "gitdir: //203.0.113.1/share/.git/worktrees/x\n")
    assert folder_trust.root_of(folder) == folder.resolve()
