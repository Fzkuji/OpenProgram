"""Tests for native session history lookup tools (`search_sessions`, `list_sessions`)
and targeted jump parameters on `read_conversation` (`find`, `around_message_id`).
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.programs import DEFERRED_DEFAULT_TOOLS, RESIDENT_TOOLS
from openprogram.programs.tools.knowledge import read_conversation as read_conv_mod
from openprogram.programs.tools.knowledge import search_sessions as search_mod
from openprogram.state.store import SessionStore


@pytest.fixture
def store(tmp_path: Path) -> SessionStore:
    return SessionStore(tmp_path / "sessions-git")


def _add_turn(
    db: SessionStore,
    sid: str,
    uid: str,
    aid: str,
    user_text: str,
    assistant_text: str,
    parent: str | None = None,
    *,
    ts: float | None = None,
) -> str:
    now = ts if ts is not None else time.time()
    db.append_message(sid, {
        "id": uid,
        "role": "user",
        "content": user_text,
        "predecessor": parent,
        "timestamp": now,
    })
    db.append_message(sid, {
        "id": aid,
        "role": "assistant",
        "content": assistant_text,
        "predecessor": uid,
        "timestamp": now + 1,
    })
    return aid


def _add_tool(
    db: SessionStore,
    sid: str,
    tid: str,
    caller: str,
    name: str,
    result: str,
    *,
    args: dict | None = None,
) -> None:
    db.append_message(sid, {
        "id": tid,
        "role": "tool",
        "content": result,
        "function": name,
        "caller": caller,
        "predecessor": None,
        "timestamp": time.time(),
        "extra": json.dumps({"tool_use": {"name": name, "arguments": args or {}}}),
    })


def test_session_search_tools_are_registered_and_resident():
    import openprogram.programs.tools  # noqa: F401
    from openprogram.programs._host import runtime as _runtime

    for name in ("search_sessions", "list_sessions"):
        tool = _runtime.get(name)
        assert tool is not None, f"{name} not registered"
        assert name in RESIDENT_TOOLS
        assert name not in DEFERRED_DEFAULT_TOOLS
        assert tool.parameters["type"] == "object"


def test_search_sessions_skips_tool_noise_by_default_and_includes_when_requested(
    store: SessionStore, monkeypatch,
):
    monkeypatch.setattr(search_mod, "_load_projects", lambda: [])
    monkeypatch.setattr(search_mod, "_caller_restricted_session", lambda: None)

    store.create_session("s-human", agent_id="a", title="Deployment architecture")
    a1 = _add_turn(
        store, "s-human", "u1", "a1",
        "Should we migrate billing to Frankfurt Postgres 17?",
        "Yes, Frankfurt Postgres 17 gives lower EU latency.",
    )
    _add_tool(store, "s-human", "t1", a1, "bash", "normal output")

    store.create_session("s-tool-only", agent_id="a", title="Log grep session")
    a2 = _add_turn(store, "s-tool-only", "u2", "a2", "check build logs", "Done checking logs.")
    _add_tool(
        store, "s-tool-only", "t2", a2, "bash",
        "FATAL: zebra_quantum_token_9941 failed in pipeline",
    )

    human_out = search_mod._search_sessions_impl("Frankfurt", store=store)
    assert "s-human" in human_out
    assert "Deployment architecture" in human_out
    assert "msg=" in human_out

    # Tool-only match is skipped when include_tools=False.
    skipped = search_mod._search_sessions_impl("zebra_quantum_token_9941", store=store)
    assert "No sessions matched" in skipped
    assert "include_tools=true" in skipped

    # Found when include_tools=True.
    included = search_mod._search_sessions_impl(
        "zebra_quantum_token_9941", include_tools=True, store=store,
    )
    assert "s-tool-only" in included


def test_search_sessions_filters_project_agent_privacy_and_authority(
    store: SessionStore, tmp_path: Path, monkeypatch,
):
    from openprogram.state.store.project import location as project_location
    from openprogram.state.store.project import project_store

    alpha_dir = tmp_path / "alpha"
    alpha_dir.mkdir()
    proj_alpha = SimpleNamespace(
        id="proj-alpha", name="AlphaRepo", path=str(alpha_dir), is_default=False, source_folders=(),
    )
    monkeypatch.setattr(search_mod, "_load_projects", lambda: [proj_alpha])
    monkeypatch.setattr(project_store, "get_project", lambda pid: proj_alpha if pid == "proj-alpha" else None)
    monkeypatch.setattr(project_store, "list_projects", lambda: [proj_alpha])
    monkeypatch.setattr(project_location, "bound_execution_state", lambda _proj: None)
    monkeypatch.setattr(search_mod, "_caller_restricted_session", lambda: None)

    store.create_session("s-alpha", agent_id="a", title="Alpha Codex Run", project_id="proj-alpha", harness="codex")
    _add_turn(store, "s-alpha", "u1", "a1", "configure cache invalidation token", "Configured cache invalidation.")

    store.create_session("s-personal", agent_id="a", title="Personal Chat")
    _add_turn(store, "s-personal", "u2", "a2", "configure cache invalidation for personal site", "Done.")

    store.create_session("s-private", agent_id="a", title="Private Chat", private=True)
    _add_turn(store, "s-private", "u3", "a3", "configure cache invalidation secret", "Secret done.")

    # Private sessions never leak.
    all_out = search_mod._search_sessions_impl("invalidation", store=store)
    assert "s-alpha" in all_out
    assert "s-personal" in all_out
    assert "s-private" not in all_out

    # Project filter by display name.
    proj_out = search_mod._search_sessions_impl("invalidation", project="AlphaRepo", store=store)
    assert "s-alpha" in proj_out
    assert "s-personal" not in proj_out

    # Agent filter.
    codex_out = search_mod._search_sessions_impl("invalidation", agent="codex", store=store)
    assert "s-alpha" in codex_out
    assert "s-personal" not in codex_out

    native_out = search_mod._search_sessions_impl("invalidation", agent="native", store=store)
    assert "s-personal" in native_out
    assert "s-alpha" not in native_out

    # Non-owner caller restricted to its own session.
    monkeypatch.setattr(search_mod, "_caller_restricted_session", lambda: "s-personal")
    restricted = search_mod._search_sessions_impl("invalidation", store=store)
    assert "s-personal" in restricted
    assert "s-alpha" not in restricted

    # Empty query error.
    assert "query is required" in search_mod._search_sessions_impl("   ", store=store)


def test_list_sessions_filters_and_excludes_private(
    store: SessionStore, tmp_path: Path, monkeypatch,
):
    from openprogram.state.store.project import location as project_location
    from openprogram.state.store.project import project_store

    alpha_dir = tmp_path / "alpha"
    alpha_dir.mkdir()
    proj_alpha = SimpleNamespace(
        id="proj-alpha", name="AlphaRepo", path=str(alpha_dir), is_default=False, source_folders=(),
    )
    monkeypatch.setattr(search_mod, "_load_projects", lambda: [proj_alpha])
    monkeypatch.setattr(project_store, "get_project", lambda pid: proj_alpha if pid == "proj-alpha" else None)
    monkeypatch.setattr(project_store, "list_projects", lambda: [proj_alpha])
    monkeypatch.setattr(project_location, "bound_execution_state", lambda _proj: None)
    monkeypatch.setattr(search_mod, "_caller_restricted_session", lambda: None)

    store.create_session("s1", agent_id="a", title="One", project_id="proj-alpha", harness="claude-code")
    store.create_session("s2", agent_id="a", title="Two")
    store.create_session("s3", agent_id="a", title="Private", private=True)

    out = search_mod._list_sessions_impl(store=store)
    assert "s1" in out and "s2" in out
    assert "s3" not in out

    by_agent = search_mod._list_sessions_impl(agent="claude", store=store)
    assert "s1" in by_agent
    assert "s2" not in by_agent

    by_proj = search_mod._list_sessions_impl(project="proj-alpha", store=store)
    assert "s1" in by_proj
    assert "s2" not in by_proj


def test_read_conversation_find_and_around_message_id_with_folded_tools(
    store: SessionStore, monkeypatch,
):
    sid = "long-chat"
    store.create_session(sid, agent_id="a", title="Long Chat")
    parent = None
    for i in range(1, 13):
        u_text = f"Question number {i}" + (" — unique_phoenix_marker" if i == 7 else "")
        a_text = f"Answer number {i}"
        parent = _add_turn(store, sid, f"u{i}", f"a{i}", u_text, a_text, parent, ts=1000 + i * 10)
        if i == 7:
            _add_tool(store, sid, "t7", f"a{i}", "bash", "x" * 2000, args={"cmd": "cat huge.log"})

    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)

    # 1. Jump by `find` phrase.
    found = read_conv_mod._read_conversation_impl(sid, find="unique_phoenix_marker")
    assert "unique_phoenix_marker" in found
    assert "Answer number 7" in found
    # Early and late distant turns are outside the ±window.
    assert "Question number 1" not in found
    assert "Question number 12" not in found
    # Long tool output is folded on targeted jump reads.
    assert "x" * 1500 not in found

    # 2. Jump by `around_message_id` pointing at a tool node resolves to its caller turn.
    around_tool = read_conv_mod._read_conversation_impl(sid, around_message_id="t7")
    assert "Answer number 7" in around_tool
    assert "Question number 7" in around_tool
    assert "Question number 1" not in around_tool

    # 3. Missing `find` phrase returns a clear notice.
    missing = read_conv_mod._read_conversation_impl(sid, find="never_mentioned_anywhere")
    assert "no turn in session" in missing.lower() and "matched" in missing.lower()


def test_session_search_tools_permission_profile_allows_owner_and_denies_paired():
    import openprogram.programs.tools  # noqa: F401
    from openprogram.programs._host import runtime as _rt
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.permissions import policy

    for name in ("search_sessions", "list_sessions"):
        tool = _rt.get(name)
        args = {"query": "test"} if name == "search_sessions" else {}
        for mode in ("ask", "acceptEdits", "plan"):
            owner_req = TurnRequest(
                session_id="s1", user_text="hi", agent_id="a", source="web",
                permission_mode=mode, authority_tier="owner",
            )
            dec = policy.permission_decision(tool, owner_req, args)
            assert dec.outcome == "allow", f"{name} in {mode} mode: {dec}"
            assert dec.code == "SAFE_TOOL"

        paired_req = TurnRequest(
            session_id="s1", user_text="hi", agent_id="a", source="channel",
            permission_mode="ask", authority_tier="paired",
        )
        pdec = policy.permission_decision(tool, paired_req, args)
        assert pdec.outcome == "deny"
        assert pdec.code == "AUTHORITY_CAPABILITY_DENIED"


def test_caller_restricted_session_checks_turn_request_and_fails_closed(
    store: SessionStore, monkeypatch,
):
    from openprogram.runtime.agent.turns.request import (
        TurnRequest,
        reset_turn_request,
        set_turn_request,
    )
    from openprogram.runtime.execution import run_control
    from openprogram.runtime.permissions import authority as perm_auth
    from openprogram.state.store import _current_turn_id

    store.create_session("s-one", agent_id="a", title="One")
    _add_turn(store, "s-one", "u1", "a1", "shared_keyword alpha", "ok")
    store.create_session("s-two", agent_id="a", title="Two")
    _add_turn(store, "s-two", "u2", "a2", "shared_keyword beta", "ok")

    # 1. Bound paired TurnRequest restricts to its own session.
    paired_req = TurnRequest(
        session_id="s-one", user_text="hi", agent_id="a", source="channel",
        authority_tier="paired",
    )
    tok = set_turn_request(paired_req)
    try:
        assert search_mod._caller_restricted_session() == "s-one"
        out = search_mod._search_sessions_impl("shared_keyword", store=store)
        assert "s-one" in out and "s-two" not in out
    finally:
        reset_turn_request(tok)

    # 2. Bound non-owner TurnRequest with empty session_id fails closed to 0 matches.
    empty_paired = TurnRequest(
        session_id="", user_text="hi", agent_id="a", source="channel",
        authority_tier="paired",
    )
    tok = set_turn_request(empty_paired)
    try:
        assert search_mod._caller_restricted_session() == ""
        assert "No sessions matched" in search_mod._search_sessions_impl("shared_keyword", store=store)
        assert "No matching sessions" in search_mod._list_sessions_impl(store=store)
    finally:
        reset_turn_request(tok)

    # 3. Bound owner TurnRequest is unrestricted.
    owner_req = TurnRequest(
        session_id="s-one", user_text="hi", agent_id="a", source="web",
        authority_tier="owner",
    )
    tok = set_turn_request(owner_req)
    try:
        assert search_mod._caller_restricted_session() is None
    finally:
        reset_turn_request(tok)

    # 4. Active turn without TurnRequest fails closed when authority lookup is empty or raises.
    sid_tok = run_control.set_current_session_id("s-one")
    turn_tok = _current_turn_id.set("turn-99")
    try:
        monkeypatch.setattr(perm_auth, "turn_origin", lambda _s, _t: ("origin-1", None))
        monkeypatch.setattr(perm_auth, "authority_from_message", lambda _s, _m: {})
        assert search_mod._caller_restricted_session() == "s-one"

        def _boom(_s, _m):
            raise RuntimeError("store offline")

        monkeypatch.setattr(perm_auth, "authority_from_message", _boom)
        assert search_mod._caller_restricted_session() == "s-one"
    finally:
        _current_turn_id.reset(turn_tok)
        run_control.reset_current_session_id(sid_tok)
