"""One skill registry, one prompt renderer.

Skills used to be loaded twice — a flat two-directory scanner feeding the
system prompt and a multi-source loader feeding everything else — with two
different renderers and opposite conflict rules. These tests pin the
merged behaviour: which sources are read, who wins a name clash, and that
every path into the model produces the same block.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.extensions.skills import loader as L


def _write_skill(root: Path, rel: str, description: str, body: str = "body\n") -> Path:
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    md = d / "SKILL.md"
    md.write_text(
        f"---\nname: {rel.split('/')[-1]}\ndescription: {description}\n---\n\n{body}",
        encoding="utf-8",
    )
    return md


@pytest.fixture()
def sources(tmp_path, monkeypatch):
    """Point all filesystem source roots at throwaway directories; the
    running conversation belongs to a project whose skills are ``project``."""
    from openprogram.state.store.project import current

    roots = {
        "remote_cache": tmp_path / "remote_cache",
        "user": tmp_path / "user",
        "project": tmp_path / "work" / "skills",
    }
    for p in roots.values():
        p.mkdir(parents=True)
    monkeypatch.setattr(L, "remote_cache_dir", lambda: roots["remote_cache"])
    monkeypatch.setattr(L, "user_dir", lambda: roots["user"])
    monkeypatch.setattr(current, "current_folder", lambda session_id=None: tmp_path / "work")
    monkeypatch.setattr(L, "_PLUGIN_SKILL_DIRS", {})
    monkeypatch.setattr(L, "BUILTIN_DIR", tmp_path / "builtin")
    return roots


def _write_trusted(roots: dict, rel: str, description: str, body: str = "body\n") -> Path:
    """A skill of the project whose text the person has trusted."""
    from openprogram.extensions.skills.trust import trust

    md = _write_skill(roots["project"], rel, description, body)
    trust(next(s for s in L.all_skills(_work(roots)) if s.path == str(md)))
    return md


def _work(roots: dict) -> Path:
    return roots["project"].parent


def test_one_entry_per_name_across_sources(sources):
    for root in ("remote_cache", "user"):
        _write_skill(sources[root], "deploy", f"from {root}")
    _write_trusted(sources, "deploy", "from project")
    skills = L.list_skills(_work(sources))
    assert [s.name for s in skills] == ["deploy"]
    assert L.format_skills_for_prompt(skills).count("<skill>") == 1


def test_the_skill_sources_in_their_order(sources):
    assert [source for source, _ in L._source_dirs(_work(sources))] == [
        "builtin",
        "remote-cache",
        "user",
        "project",
    ]
    # Without a project there is none: the process's own folder is no source.
    assert [source for source, _ in L._source_dirs()] == ["builtin", "remote-cache", "user"]


@pytest.mark.parametrize(
    "present, winner",
    [
        (("remote_cache", "user"), "user"),
        (("user", "project"), "project"),
        (("remote_cache", "user", "project"), "project"),
    ],
)
def test_the_more_local_source_wins(sources, present, winner):
    """What the user wrote beats what was installed for them, and the more
    specific location beats the more general one."""
    for root in present:
        if root == "project":
            _write_trusted(sources, "deploy", "from project")
        else:
            _write_skill(sources[root], "deploy", f"from {root}")
    (skill,) = L.list_skills(_work(sources))
    assert skill.description == f"from {winner}"


def test_plugin_loses_to_user_and_project(tmp_path, sources, monkeypatch):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    _write_skill(plugin_root, "deploy", "from plugin")
    monkeypatch.setattr(L, "_PLUGIN_SKILL_DIRS", {"p": plugin_root})

    assert L.list_skills()[0].description == "from plugin"
    _write_skill(sources["user"], "deploy", "from user")
    assert L.list_skills()[0].description == "from user"


def test_plugin_source_is_discovered(tmp_path, sources, monkeypatch):
    plugin_root = tmp_path / "plugin"
    plugin_root.mkdir()
    _write_skill(plugin_root, "review", "from plugin")
    monkeypatch.setattr(L, "_PLUGIN_SKILL_DIRS", {"example": plugin_root})

    (skill,) = L.list_skills()
    assert skill.source == "plugin:example"
    assert skill.description == "from plugin"


def test_hierarchical_names_come_from_the_directory(sources):
    _write_skill(sources["remote_cache"], "anthropic-skills/docx", "word files")
    _write_trusted(sources, "docx", "our own")
    names = sorted(s.name for s in L.list_skills(_work(sources)))
    assert names == ["anthropic-skills/docx", "docx"]


def test_listing_carries_name_description_and_path(sources):
    md = _write_trusted(sources, "deploy", "ship it")
    block = L.format_skills_for_prompt(L.list_skills(_work(sources)))
    assert "<name>deploy</name>" in block
    assert "<description>ship it</description>" in block
    assert f"<location>{md}</location>" in block


def test_listing_caps_the_description_but_never_the_skill_count(sources):
    long_desc = "x" * (L.MAX_LISTING_DESC_CHARS + 500)
    for i in range(40):
        _write_trusted(sources, f"skill-{i:02d}", long_desc)
    block = L.format_skills_for_prompt(L.list_skills(_work(sources)))
    assert block.count("<skill>") == 40, "every skill is listed; no silent cutoff"
    assert "…" in block
    assert long_desc not in block


@pytest.mark.parametrize("count", [40, 100, 200, 1000])
def test_the_listing_stays_within_its_budget_and_keeps_every_name(count):
    skills = [L.Skill(name=f"group/skill-{i:04d}", description="short" if i % 10 == 0 else "word " * 80, category="",
                      optional=False, allowed_tools=[], triggers={}, version="", source="user",
                      path=f"/home/someone/.openprogram/skills/group/skill-{i:04d}/SKILL.md") for i in range(count)]
    block = L.format_skills_for_prompt(skills)
    assert block.count("<name>") == count
    if count <= 40:
        assert len(block) <= L.MAX_LISTING_CHARS + 700
        # Short descriptions stay whole; the long ones give way.
        assert block.count("<description>short</description>") == 4 and "word word word" in block
    elif count == 100:
        # The model chooses by the description: the locations go before it does.
        assert "<location>" not in block and block.count("<description>word word word") == 90
        assert len(block) <= L.MAX_LISTING_CHARS + 700
    elif count == 200:
        # Names and locations alone are more than the budget here.
        assert "<location>" not in block and len(block) <= L.MAX_LISTING_CHARS + 700


def test_listing_escapes_xml(sources):
    _write_trusted(sources, "deploy", "handles <tags> & \"quotes\"")
    block = L.format_skills_for_prompt(L.list_skills(_work(sources)))
    assert "&lt;tags&gt;" in block
    assert "&amp;" in block


def test_empty_input_renders_nothing():
    assert L.format_skills_for_prompt([]) == ""


def test_a_description_written_as_a_block_scalar_is_read_whole(sources):
    """Skills published elsewhere fold a long description over several
    lines (``description: >-``); the listing shows its text, not ``>-``."""
    d = sources["user"] / "figures"
    d.mkdir()
    (d / "SKILL.md").write_text(
        "---\nname: figures\ndescription: >-\n  Covers publication figures: bars\n  and trends.\n"
        "notes: |\n  first\n  second\nversion: 2\n---\n\nbody\n", encoding="utf-8")
    (skill,) = L.list_skills()
    assert skill.description == "Covers publication figures: bars and trends."
    assert skill.version == "2"
    fm, body = L._h.parse_frontmatter((d / "SKILL.md").read_text(encoding="utf-8"))
    assert fm["notes"] == "first\nsecond" and body.strip() == "body"


def test_explicit_dirs_use_the_same_parser_and_rule(tmp_path):
    low, high = tmp_path / "low", tmp_path / "high"
    _write_skill(low, "deploy", "from low")
    _write_skill(high, "deploy", "from high")
    (skill,) = L.load_skills([low, high, tmp_path / "missing"])
    assert skill.description == "from high"
    assert skill.body.strip() == "body"


def test_chat_and_exec_render_the_same_block(sources, monkeypatch):
    """context.prompt_assembly.components (chat turns) and Runtime._skills_block (inside an
    agentic function) go through the one loader and the one renderer."""
    _write_skill(sources["remote_cache"], "summarize", "summarize a document")
    from openprogram.runtime.agent.runtime import Runtime
    from openprogram.runtime.context.prompt_assembly import components

    rt = Runtime.__new__(Runtime)
    rt._skills_config = True

    assert components._build_skills(None) == rt._skills_block().strip("\n")
    assert "<name>summarize</name>" in rt._skills_block()


def test_disabled_skills_drop_out_of_the_chat_listing(sources):
    _write_skill(sources["remote_cache"], "summarize", "summarize a document")
    _write_trusted(sources, "deploy", "ship it")
    from openprogram.runtime.context.prompt_assembly import components

    block = components._build_skills({"skills": {"disabled": ["summarize"]}})
    assert "<name>deploy</name>" in block
    assert "summarize" not in block


def test_skill_tool_is_registered_and_deferred():
    """The load verb exists as a tool, and costs one catalog line per turn
    rather than a schema."""
    from openprogram.programs import agent_tools, get_agent_tool, split_tools_for_dispatch

    tool = get_agent_tool("skill")
    assert tool is not None
    assert getattr(tool, "_defer", False) is True
    _loaded, catalog = split_tools_for_dispatch(list(agent_tools(toolset="default")))
    assert "skill" in [name for name, _desc in catalog]


def _run_skill_tool(**args) -> str:
    import asyncio

    from openprogram.programs import get_agent_tool

    result = asyncio.run(get_agent_tool("skill").execute("call-test", args, None, None))
    return "".join(getattr(c, "text", "") for c in result.content)


def test_skill_tool_loads_a_body(sources):
    md = _write_trusted(sources, "deploy", "ship it", body="step one\n")
    out = _run_skill_tool(name="deploy")
    assert "step one" in out
    assert str(md.parent) in out


def test_skill_tool_resolves_a_short_name(sources):
    _write_skill(sources["remote_cache"], "anthropic-skills/docx", "word", body="open it\n")
    assert "open it" in _run_skill_tool(name="docx")


def test_skill_tool_reports_a_bad_name(sources):
    _write_trusted(sources, "deploy", "ship it")
    assert "no skill named" in _run_skill_tool(name="nope")
    assert "pass a skill name" in _run_skill_tool(name="")


def test_skill_paths_follow_the_active_profile(tmp_path, monkeypatch):
    # The dev instance (profile "dev") must read its own skills, not the
    # stable instance's ~/.openprogram/skills.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "dev")
    from openprogram.extensions.skills import loader, tool
    from openprogram.interfaces.server.routes.catalog import skills as skills_route
    root = tmp_path / ".openprogram-dev"
    assert loader.user_dir() == root / "skills"
    assert loader.remote_cache_dir() == root / "cache" / "skills"
    assert tool._log_path() == root / "skills" / "invoke_log.jsonl"
    assert skills_route._state_root() == root


def test_a_source_is_walked_again_only_when_it_changed(tmp_path, monkeypatch):
    import os

    root = tmp_path / "skills"
    _write_skill(root, "alpha", "first")
    (root / "notes" / "deep").mkdir(parents=True)
    # A change time of just now does not yet tell a later change apart.
    for path in [root, *root.rglob("*")]:
        os.utime(path, (1_700_000_000, 1_700_000_000))
    walks = []
    real_walk = os.walk
    monkeypatch.setattr(L.os, "walk", lambda top: walks.append(top) or real_walk(top))

    def names():
        return [(s.name, s.description) for s in L.load_skills([root])]

    assert names() == [("alpha", "first")]
    assert names() == [("alpha", "first")]
    assert len(walks) == 1

    # A caller's changes to what it was given stay its own.
    given = L.load_skills([root])[0]
    given.allowed_tools.append("bash")
    assert L.load_skills([root])[0].allowed_tools == []
    assert len(walks) == 1

    # A skill added in a directory that was already there.
    _write_skill(root, "notes/deep", "second")
    assert names() == [("alpha", "first"), ("notes/deep", "second")]
    # One edited in place.
    _write_skill(root, "alpha", "first, rewritten")
    assert names() == [("alpha", "first, rewritten"), ("notes/deep", "second")]
    # One removed.
    (root / "notes" / "deep" / "SKILL.md").unlink()
    assert names() == [("alpha", "first, rewritten")]
    assert len(walks) == 4
