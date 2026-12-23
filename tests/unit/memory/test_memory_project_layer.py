"""A project's own Memory is read beside the personal one, behind switches.

Both switches are on by default; the fixture starts with them off so each
test turns on what it exercises.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest



def _note(fact: str, block: str) -> str:
    return (
        "# Note\n"
        "\n"
        f"{fact}[^e-1f4c7a2b90] ^{block}\n"
        "\n"
        "[^e-1f4c7a2b90]: Time: `2026-01-01`; "
        "Sources: [D1:1](/s/s1#d1-1)\n"
    )


def _seed(root: Path, fact: str, block: str) -> None:
    (root / "topics").mkdir(parents=True, exist_ok=True)
    (root / "topics" / "note.md").write_text(_note(fact, block), encoding="utf-8")


OWNER = {
    "speaker_kind": "owner",
    "speaker_id": "owner/local",
    "speaker_display": "Owner",
    "principal_id": "owner/install/0123456789abcdef",
    "authority_tier": "owner",
    "interaction": "interactive",
}


@pytest.fixture
def setup(tmp_path, monkeypatch):
    """Personal memory, a registered project, and switchable layer settings."""
    import openprogram.state.paths as paths
    from openprogram.state.user import config as user_config
    from openprogram.runtime.execution import run_control as execution_run_control
    from openprogram.state.memory import store
    from openprogram.state.store.project import project_store

    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path / "state")
    settings: dict = {"memory": {"layers": {"project": False, "project_writes": False}}}
    monkeypatch.setattr(user_config, "read_config", lambda: settings)
    folder = tmp_path / "repo"
    folder.mkdir()
    projects = {
        "s-project": SimpleNamespace(id="p1", path=str(folder), is_default=False),
        "s-adhoc": SimpleNamespace(id="default", path=str(tmp_path), is_default=True),
    }
    monkeypatch.setattr(project_store, "project_for_session", projects.get)
    monkeypatch.setattr(project_store, "list_projects", lambda: list(projects.values()))
    token = execution_run_control.set_current_session_id("s-project")
    personal = store.ensure()
    _seed(personal, "Personal: the user prefers tea.", "abc11111")
    try:
        yield SimpleNamespace(
            settings=settings,
            personal=personal,
            project=(tmp_path / "state" / "projects" / "p1" / "memory").resolve(),
        )
    finally:
        execution_run_control.reset_current_session_id(token)


def _turn_on(env, *, writes=False):
    env.settings["memory"]["layers"] = {"project": True, "project_writes": writes}


def _seed_project(env):
    from openprogram.state.memory import project_layer, store

    with project_layer.use(env.project, write=True):
        store.ensure()
    _seed(env.project, "Project: the API uses gRPC for transport.", "def22222")


def test_switched_off_reads_personal_and_reading_creates_nothing(setup):
    from openprogram.state.memory import project_layer

    assert project_layer.read_layers().single
    _turn_on(setup)
    # Switched on, but the project has no memory yet: reads stay personal
    # and do not create the project's workspace.
    assert project_layer.read_layers().single
    assert not setup.project.exists()


def test_an_opened_but_empty_project_workspace_adds_no_layer(setup):
    from openprogram.state.memory import project_layer, store

    _turn_on(setup)
    # Opening the project's Memory page initialises its workspace.
    with project_layer.use(setup.project, write=True):
        store.ensure()
    assert (setup.project / "topics").is_dir()
    assert project_layer.read_layers().single
    assert project_layer.project_roots() == []
    _seed_project(setup)
    assert not project_layer.read_layers().single
    assert project_layer.project_roots() == [setup.project]


def test_both_layers_are_on_by_default(setup):
    from openprogram.state.memory.management.config import load_memory_config

    setup.settings["memory"]["layers"] = {}
    config = load_memory_config()
    assert config.project_layer and config.project_writes


def test_personal_memory_is_the_system_projects(setup, tmp_path):
    assert setup.personal == (
        tmp_path / "state" / "projects" / "default" / "memory").resolve()


def test_reads_span_both_layers_with_qualified_paths(setup):
    from openprogram.state.memory import project_layer
    from openprogram.programs.tools.knowledge.memory import memory as tools

    _seed_project(setup)
    _turn_on(setup)
    overview = tools.memory_get()
    assert "project:topics/note.md" in overview
    assert "personal:topics/note.md" in overview
    assert "gRPC" in tools.memory_get(path="project:topics/note.md")
    assert "tea" in tools.memory_get(path="topics/note.md")  # default: personal
    exact = tools.memory_search(query="gRPC", exact=True)
    assert exact.startswith("project:topics/note.md:")

    found = project_layer.read_layers("s-project").search("API transport gRPC tea")
    assert [hit["layer"] for hit in found["results"]] == ["project", "personal"]
    # A conversation outside a project reads personal memory only.
    alone = project_layer.read_layers("s-adhoc").search("API transport gRPC tea")
    assert [hit["path"] for hit in alone["results"]] == ["topics/note.md"]


def test_recall_reads_the_layers_of_its_own_conversation(setup, monkeypatch):
    from openprogram.state.memory import project_layer
    from openprogram.state.memory.local_backend import LocalMemoryBackend

    asked = []

    class Layers:
        def search(self, query, **_):
            return {"results": [{"content": "Project: gRPC.", "trust_state": "trusted"}]}

    monkeypatch.setattr(project_layer, "read_layers", lambda sid=None: asked.append(sid) or Layers())
    assert "gRPC" in LocalMemoryBackend().search("transport", session_id="s-project")
    assert asked == ["s-project"]


def _cores(env):
    from openprogram.state.memory.runtime.memory_guide import write_core

    write_core(env.personal, "Personal core: the user prefers tea.")
    write_core(env.project, "Project core: builds run with make.")


def test_a_project_conversation_injects_project_then_personal(setup):
    """Both layers, each labelled, the project's first."""
    from openprogram.state.memory.local_backend import LAYER_LABELS, LocalMemoryBackend

    _seed_project(setup)
    _cores(setup)
    _turn_on(setup)
    prompt = LocalMemoryBackend().system_prompt(session_id="s-project")
    assert prompt.count("<memory-context>") == 2
    order = [
        prompt.index(LAYER_LABELS["project"]),
        prompt.index("Project core: builds run with make."),
        prompt.index(LAYER_LABELS["personal"]),
        prompt.index("Personal core: the user prefers tea."),
    ]
    assert order == sorted(order)
    # Same files, same bytes: the prompt cache holds.
    assert LocalMemoryBackend().system_prompt(session_id="s-project") == prompt


def test_outside_a_project_or_switched_off_only_personal_is_injected(setup):
    from openprogram.state.memory.local_backend import LocalMemoryBackend, _core_block

    _seed_project(setup)
    _cores(setup)
    # Switched off: the project's memory is not used at all.
    prompt = LocalMemoryBackend().system_prompt(session_id="s-project")
    assert "Project core" not in prompt and "Personal core" in prompt
    assert prompt == _core_block(setup.personal)
    _turn_on(setup)
    # Outside a project: the personal block exactly as before, unlabelled.
    assert LocalMemoryBackend().system_prompt(session_id="s-adhoc") == prompt


def test_the_maps_share_one_budget_and_the_project_fits_first(setup):
    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.state.memory.runtime import memory_guide

    _seed_project(setup)
    _cores(setup)
    _turn_on(setup)

    def big_map(root, word, sections):
        _, core = memory_guide.split((root / "MEMORY.md").read_text(encoding="utf-8"))
        body = "\n\n".join(
            f"## {word} {i}\n\n- `topics/{word}/{i}.md` " + "x" * 400
            for i in range(sections)
        )
        (root / "MEMORY.md").write_text(f"# Memory map\n\n{body}\n", encoding="utf-8")
        memory_guide.write_core(root, core)

    def map_bytes(prompt):
        return sum(
            len(line.encode("utf-8")) + 1 for line in prompt.splitlines()
            if line.startswith(("## ", "- `topics/", "# Memory map"))
        )

    # A small project map leaves room for the personal one.
    big_map(setup.project, "proj", 2)
    big_map(setup.personal, "pers", 30)
    prompt = LocalMemoryBackend().system_prompt(session_id="s-project")
    assert "## proj 0" in prompt and "## proj 1" in prompt and "## pers 0" in prompt
    assert map_bytes(prompt) <= memory_guide.GUIDE_MAX_BYTES
    assert "Personal core" in prompt and "Project core" in prompt

    # A project map that takes the budget leaves the personal map out, with
    # a pointer to it; the personal core is still there.
    big_map(setup.project, "proj", 30)
    prompt = LocalMemoryBackend().system_prompt(session_id="s-project")
    assert "## pers" not in prompt
    assert "`personal:MEMORY.md`" in prompt
    assert prompt.index("Project core") < prompt.index("Personal core")
    assert map_bytes(prompt) <= memory_guide.GUIDE_MAX_BYTES
    from openprogram.programs.tools.knowledge.memory import memory as tools
    assert "## pers 29" in tools.memory_get(path="personal:MEMORY.md")


def test_recall_returns_both_layers_labelled_and_the_label_reads_back(setup):
    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.programs.tools.knowledge.memory import memory as tools

    _seed_project(setup)
    (setup.project / "topics" / "note.md").write_text(
        _note("Project: the user's tea order is logged with gRPC.", "def22222"),
        encoding="utf-8",
    )
    _turn_on(setup)
    recalled = LocalMemoryBackend().search(
        "what tea does the user prefer", session_id="s-project")
    sources = re.findall(r"^Source: (\S+)$", recalled, re.MULTILINE)
    assert sources == [
        "project:topics/note.md#^def22222", "personal:topics/note.md#^abc11111",
    ], recalled
    assert "gRPC" in tools.memory_get(path=sources[0])
    assert "prefers tea" in tools.memory_get(path=sources[1])
    assert "gRPC" not in tools.memory_get(path=sources[1])

    # Outside a project, or with the project layer off: personal only.
    alone = LocalMemoryBackend().search(
        "what tea does the user prefer", session_id="s-adhoc")
    assert re.findall(r"^Source: (\S+)$", alone, re.MULTILINE) == [
        "topics/note.md#^abc11111"]
    setup.settings["memory"]["layers"]["project"] = False
    off = LocalMemoryBackend().search(
        "what tea does the user prefer", session_id="s-project")
    assert "gRPC" not in off and "prefers tea" in off


def test_update_names_its_layer_and_status_names_the_default(setup, monkeypatch, chats):
    from openprogram.programs.tools.knowledge.memory import memory as tools

    monkeypatch.setattr(tools, "authority_from_message", lambda *_: OWNER)
    chats.say("s1", "d1-1", "the API moved to HTTP/3")
    _seed_project(setup)
    _turn_on(setup)
    assert "layers: project, personal; writes go to personal" in tools.memory_get()
    accepted = json.loads(tools.memory_update(
        layer="project",
        memory_changes=[{
            "op": "update_record", "memory_id": "def22222",
            "content": "Project: the API moved to HTTP/3.", "time": "2026-01-01",
            "sources": [{"source": "/s/s1#d1-1", "label": "HTTP/3"}],
        }],
    ))
    assert accepted["ok"] is True and accepted["layer"] == "project", accepted
    assert "HTTP/3" in (setup.project / "topics/note.md").read_text(encoding="utf-8")
    assert "tea" in (setup.personal / "topics/note.md").read_text(encoding="utf-8")

    _turn_on(setup, writes=True)
    assert "writes go to project" in tools.memory_get()


def test_update_refuses_a_project_layer_that_is_not_there(setup, monkeypatch):
    from openprogram.programs.tools.knowledge.memory import memory as tools

    monkeypatch.setattr(tools, "authority_from_message", lambda *_: OWNER)
    refused = json.loads(tools.memory_update(
        layer="project",
        memory_changes=[{"op": "delete_record", "memory_id": "abc11111"}],
    ))
    assert refused["error"]["code"] == "INVALID_ARGUMENT"


def test_background_writes_route_to_the_project_and_never_twice(setup):
    from openprogram.state.memory import project_layer, store, writing

    personal_id = store.workspace_id()
    _turn_on(setup)
    with project_layer.write_target("s-project") as target:
        assert target is None and store.root() == setup.personal
    _turn_on(setup, writes=True)
    with project_layer.write_target("s-project") as target:
        assert target == setup.project
        assert store.root() == setup.project
        project_id = store.workspace_id()
        assert project_id != personal_id
        # A turn already written to personal memory is not written again.
        rows = [{"id": "n1", writing.WRITTEN_NODE_MARKER: personal_id},
                {"id": "n2"}]
        assert writing._marked_ids(rows, project_id) == {"n1"}
    assert store.root() == setup.personal
    # Switched back off, turns written to the project are not copied over.
    _turn_on(setup)
    with project_layer.write_target("s-project"):
        rows = [{"id": "n1", writing.WRITTEN_NODE_MARKER: project_id}]
        assert writing._marked_ids(rows, personal_id) == {"n1"}


def test_a_moved_conversation_leaves_its_written_turns_in_the_old_project(setup, monkeypatch, tmp_path):
    """The project it was moved out of keeps the turns it wrote; the new
    project's memory takes only the turns after the move."""
    from openprogram.state.memory import project_layer, store, writing

    old_root = (tmp_path / "state" / "projects" / "p0" / "memory").resolve()
    with project_layer.use(old_root, write=True):
        store.ensure()
        old_id = store.workspace_id()
    from openprogram.runtime.context import session_database
    monkeypatch.setattr(session_database, "default_db", lambda: SimpleNamespace(
        get_session=lambda sid: {"id": sid, "project_history": ["p0", "default"]}))
    _turn_on(setup, writes=True)
    with project_layer.write_target("s-project") as target:
        assert target == setup.project
        rows = [{"id": "n1", writing.WRITTEN_NODE_MARKER: old_id}, {"id": "n2"}]
        assert writing._marked_ids(rows, store.workspace_id()) == {"n1"}
    # Moved home, the personal memory does not take them either.
    with project_layer.write_target("s-adhoc"):
        assert writing._marked_ids(rows, store.workspace_id()) == {"n1"}


def test_nightly_reorganize_covers_project_memory(setup, monkeypatch):
    from openprogram.state.memory import scheduler, store

    _seed_project(setup)
    _turn_on(setup)
    seen = []

    class Backend:
        def reorganize(self, **_):
            seen.append(store.root())
            return {"status": "ok"}

    monkeypatch.setattr(scheduler, "get_backend", lambda: Backend())
    monkeypatch.setattr(
        "openprogram.runtime.agent_registry.manager.list_all", lambda: [],
    )
    scheduler.reorganize_spaces()
    assert seen == [setup.personal, setup.project]


def test_a_chat_edit_in_a_project_with_empty_memory_lands_in_the_project(
    setup, monkeypatch, chats,
):
    """Background writes already go to the project while its memory is
    still empty; an edit from the chat must land in the same place."""
    from openprogram.programs.tools.knowledge.memory import memory as tools

    monkeypatch.setattr(tools, "authority_from_message", lambda *_: OWNER)
    said = chats.link("s1", "d1-1", "the API uses gRPC")
    _turn_on(setup, writes=True)
    assert not setup.project.exists()
    accepted = json.loads(tools.memory_update(memory_changes=[{
        "op": "create_record", "content": "The API uses gRPC.",
        "time": "2026-01-01",
        "sources": [{"source": said, "label": "gRPC"}],
        "destination": {
            "topic_path": "topics/api.md", "headings": [], "position": "end",
        },
    }]))
    assert accepted["ok"] is True and accepted["layer"] == "project", accepted
    assert "gRPC" in (setup.project / "topics/api.md").read_text(encoding="utf-8")
    assert not (setup.personal / "topics/api.md").exists()
    # Personal memory is still read beside it.
    assert "tea" in tools.memory_get(path="personal:topics/note.md")


def test_an_empty_project_adds_no_layer_while_writes_stay_personal(setup):
    from openprogram.state.memory import project_layer

    _turn_on(setup, writes=False)
    assert project_layer.read_layers("s-project").single
    assert not setup.project.exists()


def test_an_empty_project_reads_as_before_while_writes_go_to_it(
    setup, monkeypatch, chats,
):
    """Until the project holds notes, reads and edits of what exists are
    the personal memory's, unqualified, exactly as with project writes
    off; only a new record goes where the background writer puts it."""
    from openprogram.programs.tools.knowledge.memory import memory as tools

    monkeypatch.setattr(tools, "authority_from_message", lambda *_: OWNER)
    said = chats.link("s1", "d1-1", "green tea")
    _turn_on(setup, writes=True)

    assert "personal:" not in tools.memory_get()
    assert "tea" in tools.memory_get(path="topics/note.md")
    assert "personal:" not in tools.memory_search(query="tea")
    updated = json.loads(tools.memory_update(memory_changes=[{
        "op": "update_record", "memory_id": "abc11111",
        "content": "Personal: the user prefers green tea.",
        "time": "2026-01-01",
        "sources": [{"source": said, "label": "tea"}],
    }]))
    assert updated["ok"] is True and "layer" not in updated, updated
    assert "green tea" in (setup.personal / "topics/note.md").read_text()
    # Nothing landed in the project, so its workspace is not created.
    assert not setup.project.exists()


@pytest.fixture
def fresh_personal(setup, tmp_path, monkeypatch):
    from openprogram.state.memory import store
    from openprogram.state.store.project import layout

    personal = tmp_path / "fresh"
    monkeypatch.setattr(layout, "personal_memory_dir", lambda: personal)
    assert store.root() == personal and not any(personal.iterdir())
    return personal


def test_automatic_recall_leaves_an_empty_workspace_without_git_until_initialized(
    fresh_personal, monkeypatch,
):
    from openprogram.state.memory import store
    from openprogram.state.memory.local_backend import LocalMemoryBackend

    history = []
    initialize = store._ensure_git_history

    def observed(base):
        history.append(base)
        initialize(base)

    monkeypatch.setattr(store, "_ensure_git_history", observed)
    for _ in range(2):
        assert LocalMemoryBackend().search("tea preference", session_id="s-adhoc", tier="owner") == ""
    assert history == []
    assert not any(fresh_personal.iterdir())
    assert store.ensure() == fresh_personal
    assert history == [fresh_personal]
    assert (fresh_personal / ".git" / "openprogram-memory-ready").is_file()


def test_automatic_recall_keeps_project_results_with_empty_personal_memory(setup, fresh_personal):
    from openprogram.state.memory.local_backend import LocalMemoryBackend

    _turn_on(setup)
    _seed_project(setup)
    backend = LocalMemoryBackend()
    reply = backend.search("API transport gRPC", session_id="s-project", tier="owner")
    assert "gRPC" in reply and "project:topics/note.md" in reply
    assert backend.search("API transport gRPC", session_id="s-adhoc", tier="owner") == ""
    assert backend.search("API transport gRPC", session_id="s-project", tier="unknown") == ""
    assert not any(fresh_personal.iterdir())


def test_automatic_recall_does_not_cache_emptiness_across_first_write(fresh_personal):
    from openprogram.state.memory import store
    from openprogram.state.memory.local_backend import LocalMemoryBackend

    backend = LocalMemoryBackend()
    assert backend.search("tea preference", session_id="s-adhoc") == ""
    assert not (fresh_personal / ".git").exists()
    _seed(store.ensure(), "Personal: my tea preference is oolong.", "abc11111")
    assert "oolong" in backend.search("tea preference", session_id="s-adhoc")
    assert (fresh_personal / ".git" / "openprogram-memory-ready").is_file()


def test_automatic_recall_prepares_existing_files_and_migrations(fresh_personal):
    from openprogram.state.memory.local_backend import LocalMemoryBackend

    _seed(fresh_personal, "Personal: my tea preference is oolong.", "abc11111")
    (fresh_personal / "journal").mkdir()
    (fresh_personal / "journal" / "old.md").write_text("prior", encoding="utf-8")
    reply = LocalMemoryBackend().search("tea preference", session_id="s-adhoc")
    assert "oolong" in reply
    assert (fresh_personal / ".git" / "openprogram-memory-ready").is_file()
    moved = fresh_personal.with_name("fresh-superseded") / "journal" / "old.md"
    assert moved.read_text(encoding="utf-8") == "prior"


def test_automatic_recall_recovers_a_stranded_topic_install(setup):
    from openprogram.state.memory.local_backend import LocalMemoryBackend
    from openprogram.state.memory.workspace_layout import runtime_dir

    root = setup.personal
    backup = root / f"{runtime_dir(root).name}-block-backup"
    backup.mkdir()
    (root / "topics").rename(backup / "topics")
    reply = LocalMemoryBackend().search("user prefers tea", session_id="s-adhoc")
    assert "prefers tea" in reply
    assert (root / "topics" / "note.md").exists() and not backup.exists()


def test_automatic_recall_checks_the_next_authorized_space_after_an_empty_one(
    fresh_personal, monkeypatch,
):
    from openprogram.state.facts import execution
    from openprogram.state.memory import policy
    from openprogram.state.memory.local_backend import LocalMemoryBackend

    spec = {"memory": {"mode": "read_only", "read_spaces": ["global", "self"]}}
    monkeypatch.setattr(execution, "agent_registry", lambda: {"private": spec})
    backend = policy.ScopedBackend(LocalMemoryBackend())
    identity = policy.resolve("private")
    private = policy.space_path(identity, "self")
    _seed(private, "Private: my tea preference is oolong.", "abc11111")

    with policy.scope(identity):
        result = backend.search("tea preference", session_id="s-adhoc", tier="owner")
        assert result.count("oolong") == 1
        spec["memory"]["read_spaces"] = ["global"]
        assert backend.search("tea preference", session_id="s-adhoc", tier="owner") == ""
    assert not any(fresh_personal.iterdir())
