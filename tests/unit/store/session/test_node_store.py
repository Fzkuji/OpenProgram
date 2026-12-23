"""The node store ``Agent`` and ``Context`` record a run in."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from openprogram.runtime.context import Context
from openprogram.runtime.context.scope import _call_id, _forced_predecessor
from openprogram.state.store import NodeStore, SessionNodeWriter, SessionStore, _store
from openprogram.state.store.session.nodes import Call


@pytest.fixture
def sessions(tmp_path):
    store = SessionStore(tmp_path / "sessions")
    store.create_session("s1", "main")
    yield store
    store.close()


def _turn(node_id: str, predecessor: str, **metadata) -> Call:
    return Call(id=node_id, role="user", output=node_id, predecessor=predecessor, metadata=metadata)


def test_the_session_writer_is_a_node_store(sessions):
    assert isinstance(SessionNodeWriter(sessions, "s1"), NodeStore)


def test_head_is_the_last_top_level_node(sessions):
    nodes = SessionNodeWriter(sessions, "s1")
    assert nodes.head_id() is None
    nodes.append(_turn("u1", "ROOT"))
    assert nodes.head_id() == "u1"
    # A node inside a call is not what the next turn follows, and neither is
    # one a background writer adds.
    nodes.append(Call(id="inner", role="code", caller="u1"))
    SessionNodeWriter(sessions, "s1", advance_head=False).append(_turn("side", "u1"))
    assert nodes.head_id() == "u1"


def test_a_session_that_does_not_exist_has_no_head_and_no_nodes(sessions):
    nodes = SessionNodeWriter(sessions, "missing")
    assert nodes.head_id() is None
    assert not nodes.has_node("u1")
    assert nodes.load().nodes == {}


def test_two_handles_on_one_session_are_the_same_session(sessions, tmp_path):
    nodes = SessionNodeWriter(sessions, "s1")
    assert nodes.same_session(nodes)
    assert nodes.same_session(SessionNodeWriter(sessions, "s1", advance_head=False))
    assert not nodes.same_session(SessionNodeWriter(sessions, "s2"))
    assert not nodes.same_session(SimpleNamespace(session_id="s1"))
    other = SessionStore(tmp_path / "elsewhere")
    try:
        assert not nodes.same_session(SessionNodeWriter(other, "s1"))
    finally:
        other.close()


def test_a_child_agent_records_in_a_session_of_its_own(sessions):
    nodes = SessionNodeWriter(sessions, "s1")
    nodes.append(_turn("u1", "ROOT"))
    child = nodes.open_child("reviewer", caller="u1")
    assert isinstance(child, NodeStore) and not child.same_session(nodes)
    record = sessions.get_session(child.session_id)
    assert (record["agent_id"], record["source"]) == ("reviewer", "agent")
    assert (record["parent_session_id"], record["parent_call_id"]) == ("s1", "u1")
    child.append(_turn("c1", "ROOT"))
    assert (nodes.head_id(), child.head_id()) == ("u1", "c1")
    assert not nodes.has_node("c1")


def test_a_context_binds_to_one_session_and_a_node_that_is_in_it(sessions):
    nodes = SessionNodeWriter(sessions, "s1")
    nodes.append(_turn("u1", "ROOT"))
    with Context(store=nodes, head_id="u1").bind():
        assert _store.get() is nodes
        assert _forced_predecessor.get() == "u1"
        # A second handle on the same session keeps the one that is bound.
        with Context(store=SessionNodeWriter(sessions, "s1")).bind():
            assert _store.get() is nodes
        with pytest.raises(ValueError, match="differs from the active session"):
            with Context(store=SessionNodeWriter(sessions, "s2")).bind():
                pass
    assert _store.get() is None and _forced_predecessor.get() is None
    with pytest.raises(ValueError, match="'gone' does not exist"):
        with Context(store=nodes, head_id="gone").bind():
            pass
    with pytest.raises(ValueError, match="'u1' does not exist"):
        with Context(head_id="u1").bind():
            pass


def test_a_context_refuses_a_store_that_is_not_one():
    with pytest.raises(TypeError, match="NodeStore"):
        Context(store=SimpleNamespace(load=list, append=print, update=print))


@pytest.mark.parametrize("session_id, expected", [("s1", "u1"), ("new", "ROOT")])
def test_a_top_level_call_follows_the_head_or_starts_the_session(sessions, session_id, expected):
    """A session that is not on disk yet starts at ROOT like any other one."""
    from openprogram.runtime.agent.scopes.state import create_pending_call_node

    SessionNodeWriter(sessions, "s1").append(_turn("u1", "ROOT"))
    assert _call_id.get() is None
    node = create_pending_call_node(
        pending_id="f1", function_name="work", arguments={}, expose="io",
        store=SessionNodeWriter(sessions, session_id))
    assert node.predecessor == expected


def test_the_row_of_a_call_its_reply_already_named_is_that_call(sessions):
    """A tool row says which call it is by ``tool_use`` or by its id alone; the reply shows one call, not two."""
    for call, extra in (("c1", {"tool_use": {"tool_call_id": "c1"}}), ("c2", {})):
        reply = f"reply-{call}"
        sessions.append_message("s1", {"id": reply, "role": "assistant", "content": "", "predecessor": "ROOT", "extra": {
            "blocks": [{"type": "tool", "tool": "look", "tool_call_id": call, "input": "{}", "result": "ok"}]}})
        sessions.append_message("s1", {"id": f"{reply}_t_{call}", "role": "tool", "content": "ok", "predecessor": reply,
                                       "caller": reply, "function": "look", "extra": extra})
        graph = SessionNodeWriter(sessions, "s1").load()
        assert [node.id for node in graph.called_by(reply)] == [f"{reply}_t_{call}"]
