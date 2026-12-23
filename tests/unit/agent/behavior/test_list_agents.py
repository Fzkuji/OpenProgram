"""list_agents — the discovery tool for branch-to-branch communication.

See docs/reference/design/runtime/collaboration/agent-collaboration.html.
"""
from __future__ import annotations

import pytest

from openprogram.programs.tools.agents.send_message.list_agents.list_agents import (
    _list_agents_impl as list_agents,
)
from openprogram.state.store.session.reading.text_clip import shorten


@pytest.fixture
def two_sessions(tmp_path, monkeypatch):
    from openprogram.state.store.session.session_store import SessionStore
    from openprogram.runtime.context import session_database as sdb_mod

    s = SessionStore(tmp_path / "sessions-git")
    monkeypatch.setattr(sdb_mod, "default_store", lambda: s)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: s)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: s)

    s.create_session("p1", "main", title="first")
    s.append_message("p1", {"id": "u1", "role": "user", "content": "hello one",
                            "timestamp": 0, "predecessor": None})
    s.append_message("p1", {"id": "a1", "role": "assistant",
                            "content": "answer one", "timestamp": 1,
                            "predecessor": "u1"})

    s.create_session("p2", "research", title="second")
    s.append_message("p2", {"id": "u2", "role": "user", "content": "hello two",
                            "timestamp": 0, "predecessor": None})
    s.append_message("p2", {"id": "a2", "role": "assistant",
                            "content": "answer two", "timestamp": 1,
                            "predecessor": "u2"})

    from openprogram.runtime.execution.run_control import binding as run_control_binding
    tok = run_control_binding._current_session_id.set("p1")
    yield s
    run_control_binding._current_session_id.reset(tok)


def test_clip():
    assert shorten("a" * 100, 70).endswith("…")
    assert shorten("short", 70) == "short"
    assert shorten("line1\nline2", 70) == "line1 line2"


def test_list_agents_lists_both_sessions(two_sessions):
    out = list_agents(scope="all")
    assert "p1" in out and "p2" in out
    assert "first" in out and "second" in out
    # Each session line names its agent and the harness it runs on.
    assert "[main | openprogram]" in out and "[research | openprogram]" in out


def test_list_agents_marks_current_session(two_sessions):
    out = list_agents(scope="all")
    p1_line = next(ln for ln in out.splitlines() if ln.startswith("p1"))
    assert "← current" in p1_line


def test_list_agents_gives_to_per_branch(two_sessions):
    out = list_agents(scope="all")
    # every session's branches carry a ready-to-use to=SID:HEAD
    assert "to=p1:" in out
    assert "to=p2:" in out


def test_list_agents_shows_branch_stats(two_sessions):
    out = list_agents()
    # p1's branch: 2 turns, "hello one" + "answer one" = 19 chars < 1000
    p1_branch = next(ln for ln in out.splitlines()
                     if ln.strip().startswith("- to=p1:"))
    assert "— 2 turns, <1k chars" in p1_branch


def test_list_agents_stats_kilochars(two_sessions):
    s = two_sessions
    s.append_message("p1", {"id": "u3", "role": "user", "content": "x" * 3000,
                            "timestamp": 2, "predecessor": "a1"})
    out = list_agents()
    p1_branch = next(ln for ln in out.splitlines()
                     if ln.strip().startswith("- to=p1:"))
    assert "3 turns" in p1_branch
    assert "~3k chars" in p1_branch


def test_list_agents_emits_event(two_sessions):
    from openprogram.runtime.events import get_event_bus
    got = []
    unsub = get_event_bus().subscribe(lambda e: got.append(e),
                                      types={"agents.listed"})
    try:
        list_agents(scope="all")
    finally:
        unsub()
    ev = next(e for e in got if e.type == "agents.listed")
    assert ev.payload["sessions"] == 2
    assert ev.payload["branches"] >= 2


def test_list_agents_default_scope_is_current_session_only(two_sessions):
    out = list_agents()
    assert "to=p1:" in out
    assert "p2" not in out


def test_list_agents_default_scope_keeps_preview(two_sessions):
    out = list_agents()
    assert "answer one" in out


def test_list_agents_all_scope_has_no_preview(two_sessions):
    out = list_agents(scope="all")
    assert "answer one" not in out and "answer two" not in out


def test_list_agents_all_scope_limit(two_sessions):
    out = list_agents(scope="all", limit=1)
    # list_sessions is most-recently-active first; only one session shows
    assert out.count("to=") == 1
    assert "1 session(s)" in out


def test_list_agents_unknown_scope_errors(two_sessions):
    """An unrecognised scope used to fall through to the session view and
    silently list live branches — a typo (scope="archive") looked like
    "nothing was archived". It names the legal values instead."""
    out = list_agents(scope="archive")
    assert "[list_agents error]" in out
    assert "'archive'" in out
    for legal in ("session", "all", "archived"):
        assert f'"{legal}"' in out


def test_list_agents_preview_comes_from_each_branch_itself(two_sessions):
    """A branch whose tip has no text yet (a helper stopped mid-turn)
    previews its own last text, not the latest message of another branch."""
    s = two_sessions
    s.append_message("p1", {"id": "hu", "role": "user", "content": "helper task text",
                            "timestamp": 2, "predecessor": "a1"})
    s.append_message("p1", {"id": "hu_reply", "role": "assistant", "content": "",
                            "timestamp": 3, "predecessor": "hu"})
    s.append_message("p1", {"id": "mu", "role": "user", "content": "main branch latest",
                            "timestamp": 4, "predecessor": "a1"})
    out = list_agents()
    lines = out.splitlines()
    helper = next(i for i, ln in enumerate(lines) if "to=p1:hu_reply" in ln)
    assert "helper task text" in lines[helper + 1]
    assert "main branch latest" not in lines[helper + 1]


# From stored facts


@pytest.fixture
def many(two_sessions, monkeypatch):
    """More kinds of conversations, as a process sees them that has read none;
    ``read`` names those whose messages it reads."""
    from types import SimpleNamespace

    from openprogram.runtime.jobs import store as jobs_store
    from openprogram.state.store.session.files.session_log import SessionLog

    s = two_sessions
    s.append_message("p1", {"id": "b1", "role": "assistant", "content": "another\n answer " + "x" * 3000,
                            "timestamp": 2, "predecessor": "u1"})
    s.append_message("p1", {"id": "b2", "role": "user", "content": "retired", "timestamp": 3, "predecessor": "a1"})
    s.set_branch_name("p1", "b1", "second try")
    s.set_branch_meta("p1", "b2", archived=True)
    s.create_session("draft", "main", title="nothing said")
    s.create_session("agents", "main", title="with helpers")
    for name, before, text in (("g1", None, "go"), ("g2", "g1", "going"), ("h1", "g2", "helped"), ("k1", "g2", "went on")):
        s.append_message("agents", {"id": name, "role": "assistant" if before else "user", "content": text,
                                    "timestamp": 1, "predecessor": before})
    s.mark_merged("agents", ["h1"])
    job = SimpleNamespace(id="j1", creates_agent=True, label="scout", head_id="h1", created_at=1.0,
                          parent_session_id="agents", status=SimpleNamespace(value="completed"))
    monkeypatch.setattr(jobs_store, "list_jobs", lambda sid, **_kw: [job] if sid == "agents" and not _kw else [])
    read: list[str] = []
    list_history = SessionLog.list_history
    monkeypatch.setattr(SessionLog, "list_history", lambda log: read.append(log.path.name) or list_history(log))
    s.release_idle(0)
    s.read = read
    yield s


@pytest.mark.parametrize("ask", [
    {"scope": "all"}, {"scope": "all", "include_preview": True}, {}, {"scope": "archived"},
], ids=["all", "all with previews", "session", "archived"])
def test_the_text_is_the_same_from_stored_facts_and_from_the_messages(many, monkeypatch, ask):
    with monkeypatch.context() as unknown:
        unknown.setattr(many, "facts_for", lambda sids, wait=0: dict.fromkeys(sids))
        for sid in ("p1", "p2", "agents"):
            many.get_messages(sid)
        from_messages = list_agents(**ask)
    many.release_idle(0)
    many.facts_for(["p1", "p2", "agents", "draft"])
    assert list_agents(**ask) == from_messages
    if ask.get("scope") == "all":
        assert "«second try» — 2 turns, ~3k chars" in from_messages and "retired" not in from_messages
        assert "to=agents:h1 (agent «scout») — 3 turns" in from_messages
        assert ("“another answer xxx" in from_messages) is bool(ask.get("include_preview"))


def test_only_a_conversation_with_agents_is_read_and_none_is_kept(many):
    many.facts_for(["p1", "p2", "agents", "draft"])
    many.read.clear()
    list_agents(scope="all", include_preview=True)
    assert set(many.read) == {"agents"} and many.in_memory() == set()


def test_a_conversation_not_known_in_time_is_still_addressable(many, monkeypatch):
    from openprogram.state.store.session.session_store.facts import set_facts_refresher

    many.facts_for(["p2"])
    many.get_messages("p1")  # Its turn is running: nobody waits for facts that are always behind.
    many.read.clear()
    asked = []
    set_facts_refresher(lambda _store, sids, _wait: asked.append(sorted(sids)) or {})
    try:
        lines = list_agents(scope="all").splitlines()
        assert asked == [["agents", "draft"]]
        many.append_message("p2", {"id": "u9", "role": "user", "content": "more", "timestamp": 9, "predecessor": "a2"})
        many.release_idle(0)
        many.read.clear()
        later = list_agents(scope="all").splitlines()
    finally:
        set_facts_refresher(None)
    assert any("to=p1:b1" in line for line in lines) and any("to=p2:a2 — 2 turns" in line for line in lines)
    assert any("to=agents:h1 (agent «scout»)" in line for line in lines)
    assert "  - to=draft (no turns yet — send_message starts it)" in lines
    assert ("  - to=p2:u9 (the selected branch; its size and any other branch are not read yet, "
            "list_agents again shows them)") in later
    assert "p2" not in many.read
    from openprogram.runtime.conversation.peer_agents.addressing import resolve_existing_target
    assert resolve_existing_target("p2:u9", "p1") == ("ok", ("p2", "u9"))
