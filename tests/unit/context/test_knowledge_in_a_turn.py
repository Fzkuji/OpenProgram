"""What a turn offers and says about the knowledge collections of its conversation."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openprogram import programs
from openprogram.programs.tools.knowledge.collections import command
from openprogram.runtime.context.session_database import default_db
from openprogram.runtime.conversation.session_settings import knowledge
from openprogram.runtime.conversation.turn_runtime import loop_runner
from openprogram.state.knowledge import collections as store


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    root = tmp_path / "state"
    root.mkdir()
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(root))
    # The process keeps one store of conversations, where an earlier test chose collections for "c1".
    from openprogram.state.store.session.session_store import shared
    monkeypatch.setattr(shared, "_default_store", None)
    from openprogram.operations import knowledge_updates
    monkeypatch.setattr(knowledge_updates, "update_soon", lambda ids, every=False: None)
    return root


def _req(**changes):
    values = dict(session_id="c1", source="web", goal_verification=None, background=False, advance_head=True,
                  spawned_from_session=None, speaker_id="owner", branch_id=None, agent_id="main", tools_override=None)
    return SimpleNamespace(**{**values, **changes})


def _names(tools):
    return [tool.name for tool in tools or ()]


def test_the_tool_is_offered_only_while_there_is_a_collection():
    assert "search_knowledge" not in _names(programs.agent_tools(toolset="full", only_available=True))
    store.create("K")
    tool = next(tool for tool in programs.agent_tools(toolset="full", only_available=True) if tool.name == "search_knowledge")
    assert not getattr(tool, "_defer", False)


def test_the_turn_names_the_collections_in_use_and_refuses_the_tool_without_one():
    store.create("Handbook", description="Rules of the office")
    store.create("Recipes", everywhere=False)
    tool = SimpleNamespace(name="search_knowledge")
    default_db().create_session("c1", "main")
    assert "search_knowledge" not in loop_runner.turn_availability(_req(), [tool])
    text = knowledge.section(knowledge.used_by(_req()))
    assert "- Handbook: Rules of the office" in text and "Recipes" not in text
    default_db().update_branch_config("c1", None, {knowledge.FIELD: []})
    assert loop_runner.turn_availability(_req(), [tool])["search_knowledge"] == knowledge.NONE_USED
    assert knowledge.section([]) == ""


def test_an_agent_with_a_list_of_tools_gets_the_tool_with_its_collections():
    item = store.create("K", everywhere=False)
    read = programs.agent_tools(names=["read"])
    profile = {"tools": {"mode": "selected", "allowed": ["read"]}}
    add = lambda profile, **req: _names(knowledge.with_tool(read, _req(**req), profile, programs))  # noqa: E731
    assert add(profile) == ["read"]
    store.set_member(item.id, "agents", "main", True)
    assert add(profile) == ["read", "search_knowledge"]
    assert add({"tools": {**profile["tools"], "disabled": ["search_*"]}}) == ["read"]
    assert add({"tools": {"mode": "none"}}) == ["read"]
    assert add(profile, tools_override=["read"]) == ["read"]
    assert add(profile, agent_id="other") == ["read"]


def test_the_section_goes_beside_the_message_once_and_again_after_a_change():
    from openprogram.runtime.context.prompt_assembly import turn_context

    item = store.create("Handbook")
    section = turn_context.Section(knowledge.section([item]), "")
    note = turn_context.note_to_send("knowledge", section, None)
    assert "Handbook" in note and turn_context.note_to_send("knowledge", section, note) == ""
    gone = turn_context.note_to_send("knowledge", turn_context.Section("", ""), note)
    assert "uses no knowledge collection now" in gone


def test_the_tool_answers_from_the_collections_of_its_conversation(tmp_path):
    from openprogram.programs.tools.knowledge.collections.updating import update
    from openprogram.runtime.agent.turns.request import current_turn_request

    (tmp_path / "a.md").write_text("The warehouse is in Leipzig.", encoding="utf-8")
    item = store.create("Handbook")
    store.add_sources(item.id, [str(tmp_path / "a.md")])
    update(item.id)
    default_db().create_session("c1", "main")
    (tool,) = programs.agent_tools(names=["search_knowledge"])

    def call(**args):
        token = current_turn_request.set(_req())
        try:
            return asyncio.run(tool.execute("call", args, None, None)).content[0].text
        finally:
            current_turn_request.reset(token)
    assert "Leipzig" in call(query="warehouse") and "Leipzig" in call(query="warehouse", collection="handbook")
    assert "it uses: Handbook" in call(query="warehouse", collection="Other")
    default_db().update_branch_config("c1", None, {knowledge.FIELD: []})
    assert knowledge.NONE_USED in call(query="warehouse")


def test_a_copied_conversation_and_a_helper_keep_the_choice():
    from openprogram.runtime.context.session_dag import branch_session
    from openprogram.state.store.session.branch_config import BRANCH_CONFIG_FIELDS

    assert knowledge.FIELD in BRANCH_CONFIG_FIELDS
    with open(branch_session.__file__, encoding="utf-8") as stream:
        assert f'"{knowledge.FIELD}",' in stream.read()


# -- /knowledge --------------------------------------------------------------


def test_the_command_makes_fills_chooses_and_removes_a_collection(tmp_path):
    (tmp_path / "a.md").write_text("The warehouse is in Leipzig.", encoding="utf-8")
    default_db().create_session("c1", "main")
    run = lambda text: command.run(text, session_id="c1", base=str(tmp_path))  # noqa: E731
    assert run("") == command.EMPTY
    assert "There is no file or folder" in run('add "My rules" b.md') and store.list_collections() == []
    assert "Made My rules" in run('add "My rules" a.md')
    assert "This conversation searches: My rules" in run("")
    assert "has no reply yet" in run('note "My rules"')
    noted = run('note "My rules" The lift is broken')
    assert "Added the note “The lift is broken”" in noted
    assert "a.md" in run('show "my rules"')
    (note,) = [one.id for one in store.find("My rules").sources if one.kind == "note"]
    assert "holds the only copy" in run(f'remove "My rules" {note}') and store.find("My rules").source(note)
    assert "Took" in run(f'remove "My rules" {note} --yes')
    assert "searches no collection" in run("use none") and "(chosen here)" in run("")
    assert "searches My rules" in run("use default")
    assert "Took" in run('remove "My rules" a.md')
    assert "/knowledge restore" in run('remove "My rules"')
    assert "Removed, can be restored: My rules" in run("")
    assert run('restore "My rules"') == "My rules is back."
    assert run("nonsense") == command.USAGE


def test_a_folder_that_was_read_is_shown_with_its_documents(tmp_path):
    from openprogram.programs.tools.knowledge.collections.updating import update

    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("The warehouse is in Leipzig.", encoding="utf-8")
    item = store.create("K")
    store.add_sources(item.id, [str(tmp_path / "docs")])
    update(item.id)
    assert "docs  1 document" in command.run("show K")


def test_the_command_is_the_owners_alone():
    assert command.knowledge_handler({"scoped": True}, "")["text"].startswith("Only the owner")


def test_the_last_reply_becomes_a_note():
    db = default_db()
    db.create_session("c2", "main")
    db.append_message("c2", {"id": "u1", "role": "user", "content": "Where?"})
    db.append_message("c2", {"id": "a1", "role": "assistant", "content": "In **Leipzig**.", "predecessor": "u1"})
    command.run("note Places", session_id="c2")
    (item,) = store.list_collections()
    assert store.note_path(item.id, item.sources[0].id).read_text(encoding="utf-8") == "In **Leipzig**.\n"




def test_an_outside_agent_searches_the_collections_of_its_conversation(tmp_path, monkeypatch):
    from openprogram.operations import knowledge_updates
    from openprogram.programs._host.runtime import current_tool, get
    from openprogram.programs.tools.knowledge.collections import updating
    from openprogram.runtime.harnesses import host_tools
    from openprogram.state.facts import execution

    monkeypatch.setattr(host_tools, "_tool", lambda name: current_tool(get(name)) if name == "search_knowledge" else None)
    monkeypatch.setattr(knowledge_updates, "update_if_due", lambda collections: None)
    monkeypatch.setattr(execution, "current_session_id", lambda: "c1")
    default_db().create_session("c1", "main")
    turn = lambda: host_tools.turn(_req(), "codex", on_event=None, cancel_event=None, execution_context=None)  # noqa: E731
    with turn() as access:
        assert access is None, "a conversation without collections is given no search"

    item = store.create("Handbook", description="Rules of the office")
    page = tmp_path / "rules.md"
    page.write_text("The office opens at eight.\n", encoding="utf-8")
    store.add_sources(item.id, [str(page)])
    updating.update(item.id)
    with turn() as access:
        [row] = host_tools.listed(access.token)
        assert row["name"] == "search_knowledge" and "- Handbook: Rules of the office" in row["description"]
        assert row["annotations"]["readOnlyHint"]
        answer = host_tools.call(access.token, "search_knowledge", {"query": "office opens"})
    assert not answer["isError"] and "The office opens at eight." in answer["content"][0]["text"]
    assert host_tools.is_own("search_knowledge: office", {"query": "office"})
    assert not host_tools.is_own("search_knowledge", {"query": "x", "path": "/"})
