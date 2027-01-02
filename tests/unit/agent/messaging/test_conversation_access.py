"""Which conversations an agent's tools may act on.

Listing, reading, forking, messaging and configuring reach every conversation
and belong to owner turns. Stopping and archiving needs the conversation that
started the work, or an orchestrator Agent. See "Another conversation" in
docs/reference/design/runtime/collaboration/agent-collaboration.html.
"""
from __future__ import annotations

import importlib

import pytest

from openprogram.programs.tools.agents.agent import _ownership
from openprogram.programs.tools.agents.agent.agent.agent import _agent_impl
from openprogram.programs.tools.agents.send_message.list_agents.list_agents import _list_agents_impl
from openprogram.programs.tools.agents.send_message.manage_session.manage_session import _manage_session_impl
from openprogram.programs.tools.knowledge.read_conversation import _read_conversation_impl
from openprogram.runtime.agent.turns.request import TurnRequest, reset_turn_request, set_turn_request
from openprogram.runtime.jobs.store import save_job
from openprogram.runtime.jobs.types import Job, JobStatus
from openprogram.runtime.permissions.policy import permission_decision

close_module = importlib.import_module(
    "openprogram.programs.tools.agents.send_message.close_agent.close_agent")
_close_agent_impl = close_module._close_agent_impl

AUTHORITY = {
    "speaker_kind": "owner", "speaker_id": "owner/local", "speaker_display": "Owner",
    "principal_id": "owner/install/0123456789abcdef", "authority_tier": "owner", "interaction": "interactive",
}


def _conversation(store, sid: str, title: str, said: str, **fields) -> None:
    store.create_session(sid, "main", title=title, **fields)
    store.append_message(sid, {"id": f"{sid}-u", "role": "user", "content": said,
                               "timestamp": 1, "predecessor": None, **AUTHORITY})
    store.append_message(sid, {"id": f"{sid}-a", "role": "assistant", "content": f"reply to {said}",
                               "timestamp": 2, "predecessor": f"{sid}-u", **AUTHORITY})


@pytest.fixture
def chats(tmp_path, monkeypatch):
    """``mine`` runs the turn; ``other`` is unrelated; ``child`` was started by ``mine``."""
    from openprogram.runtime.execution.run_control import binding
    from openprogram.state import store as store_mod
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions-git")
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: store)
    monkeypatch.setattr("openprogram.runtime.jobs.runner.shared._broadcast", lambda *a, **k: None)
    _conversation(store, "other", "Tax papers", "the number is 4711")
    _conversation(store, "mine", "Mine", "hello")
    _conversation(store, "child", "Child", "work of the child", spawned_from_session="mine")
    store.cancelled = []
    monkeypatch.setattr(close_module, "_cancel_session_work",
                        lambda sid: store.cancelled.append(sid) or 1)
    store.spawned = []
    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.sub_agent_run.run_agent_turn_async",
                        lambda **kw: store.spawned.append(kw) or "j_fake")

    session = binding._current_session_id.set("mine")
    turn = store_mod._current_turn_id.set("mine-a")
    yield store
    store_mod._current_turn_id.reset(turn)
    binding._current_session_id.reset(session)
    import openprogram.runtime.jobs.runner as runner_mod
    runner_mod.shutdown_runner()


@pytest.fixture
def as_turn():
    """Run as a turn of ``mine`` with this tier and Agent."""
    tokens = []

    def bind(tier: str | None = "owner", agent: str = "main", **authority) -> None:
        fields = {**AUTHORITY, **authority, "authority_tier": tier}
        tokens.append(set_turn_request(TurnRequest(
            session_id="mine", user_text="go", agent_id=agent, source="web", **fields)))

    yield bind
    for token in reversed(tokens):
        reset_turn_request(token)


def _job(sid: str, job_id: str, **fields) -> Job:
    job = Job(id=job_id, parent_session_id=sid, prompt="work", agent_id="main", **{
        "status": JobStatus.COMPLETED, "created_at": 1.0, **fields})
    save_job(sid, job)
    return job


# --- close_agent -----------------------------------------------------------

@pytest.mark.parametrize("stop_only", [True, False])
@pytest.mark.parametrize("target", ["other", "Tax papers", "other:other-a"])
def test_close_agent_leaves_a_conversation_it_did_not_start(chats, as_turn, target, stop_only):
    as_turn()
    out = _close_agent_impl(target, stop_only=stop_only)
    assert out.startswith("[close_agent error]") and "not started by this" in out
    assert chats.cancelled == []
    assert not chats.get_session("other").get("archived")
    assert not chats.get_branch_meta("other", "other-a").get("archived")


@pytest.mark.parametrize("target", ["child", "Child"])
def test_close_agent_closes_the_conversation_it_started(chats, as_turn, target):
    as_turn()
    assert _close_agent_impl(target).startswith("[close_agent] Child (child): stopped 1")
    assert chats.cancelled == ["child"]
    assert chats.get_session("child").get("archived")


def test_close_agent_reaches_what_a_started_conversation_started(chats, as_turn):
    _conversation(chats, "grandchild", "Grandchild", "deeper", spawned_from_session="child")
    as_turn()
    assert _close_agent_impl("grandchild", stop_only=True).startswith("[close_agent] Grandchild")
    assert chats.cancelled == ["grandchild"]


def test_a_started_conversation_may_not_close_the_one_that_started_it(chats, as_turn):
    chats.update_session("mine", spawned_from_session="other")
    as_turn()
    assert _close_agent_impl("other").startswith("[close_agent error]")
    assert chats.cancelled == []


def test_an_owner_orchestrator_closes_any_conversation(chats, as_turn):
    as_turn(agent="session-manager")
    assert _close_agent_impl("other").startswith("[close_agent] Tax papers")
    assert chats.cancelled == ["other"] and chats.get_session("other").get("archived")


def test_an_orchestrator_without_owner_authority_closes_nothing_else(chats, as_turn):
    as_turn("paired", agent="session-manager")
    assert _close_agent_impl("other").startswith("[close_agent error]")
    assert chats.cancelled == []


def test_a_call_from_outside_any_conversation_keeps_its_access(chats):
    """The local MCP bridge and the CLI run without a conversation."""
    from openprogram.runtime.execution.run_control import binding
    from openprogram.state import store as store_mod

    session, turn = binding._current_session_id.set(None), store_mod._current_turn_id.set(None)
    try:
        assert "4711" in _read_conversation_impl("other")
        assert "Tax papers" in _list_agents_impl(scope="all")
        assert _close_agent_impl("other", stop_only=True).startswith("[close_agent] Tax papers")
    finally:
        store_mod._current_turn_id.reset(turn)
        binding._current_session_id.reset(session)


def test_a_helper_forked_into_a_conversation_gives_only_its_own_branch(chats, as_turn):
    """``agent(start_from="other:other-u")`` starts a branch there, not the conversation."""
    chats.append_message("other", {"id": "h-u", "role": "user", "content": "helper", "timestamp": 3,
                                   "predecessor": "other-u"})
    chats.append_message("other", {"id": "h-a", "role": "assistant", "content": "done", "timestamp": 4,
                                   "predecessor": "h-u"})
    helper = _job("other", "j_helper", caller_session_id="mine", creates_agent=True, context_mode="inherit",
                  parent_msg_id="other-u", head_id="h-a")
    save_job("mine", helper)
    chats.set_head("other", "other-a")
    own_work = _job("other", "j_own", creates_agent=True, context_mode="clean", head_id="x")
    as_turn()

    for target in ("other", "other:other-a", "other:other-u"):
        assert _close_agent_impl(target).startswith("[close_agent error]")
    assert _ownership.check_job_ownership(own_work.id, "close_agent")
    assert _ownership.check_job_ownership(helper.id, "close_agent") is None
    assert not chats.get_session("other").get("archived")

    # The person looks at the helper's branch: the work of the conversation still goes on.
    chats.set_head("other", "h-a")
    out = _close_agent_impl("other:h-a")
    assert "archived" in out and not out.startswith("[close_agent error]")
    assert chats.get_branch_meta("other", "h-a").get("archived")
    assert not chats.get_branch_meta("other", "other-a").get("archived")
    assert chats.cancelled == []


def test_closing_a_delivered_message_does_not_archive_the_branch_it_went_to(chats, as_turn):
    _job("other", "j_sent", caller_session_id="mine", creates_agent=False, context_mode="inherit",
         parent_msg_id="other-a", head_id="other-a")
    as_turn()
    out = _close_agent_impl("j_sent")
    assert not out.startswith("[close_agent error]") and "archived" not in out
    assert not chats.get_branch_meta("other", "other-a").get("archived")


def test_a_conversation_started_with_the_agent_tool_is_known_by_its_job(chats, as_turn):
    """Conversations from before the record had the field."""
    _conversation(chats, "older", "Older", "first task")
    _job("older", "j_first", caller_session_id="mine", creates_agent=True, context_mode="clean", head_id="older-a")
    # Its own helpers, and the messages it is sent, start no conversation.
    _job("other", "j_fresh", caller_session_id="other", creates_agent=True, context_mode="clean",
         chain_ancestors=["mine"])
    _job("other", "j_message", caller_session_id="mine", creates_agent=False, context_mode="clean")
    as_turn()
    assert _close_agent_impl("older", stop_only=True).startswith("[close_agent] Older")
    assert _close_agent_impl("other", stop_only=True).startswith("[close_agent error]")


def test_a_created_conversation_names_the_one_that_created_it(chats, as_turn):
    as_turn()
    out = _manage_session_impl("create", title="New one")
    created = out.partition("session_id=")[2].split()[0]
    assert chats.get_session(created)["spawned_from_session"] == "mine"
    assert _close_agent_impl(created, stop_only=True).startswith("[close_agent] New one")

    _agent_impl("first task", new_session=True, run_in_background=True)
    started = chats.spawned[-1]["session_id"]
    assert started not in ("mine", created)
    assert chats.get_session(started)["spawned_from_session"] == "mine"


# --- the other tools -------------------------------------------------------

@pytest.mark.parametrize("tier, reason", [("paired", "AUTHORITY_CAPABILITY_DENIED"), (None, "AUTHORITY_TIER_MISSING")])
@pytest.mark.parametrize("tool, args", [
    ("list_agents", {"scope": "all"}),
    ("read_conversation", {"session_id": "other"}),
    ("agent", {"prompt": "go on", "start_from": "other:other-u"}),
    ("send_message", {"to": "other", "message": "hello"}),
    ("manage_session", {"action": "inspect", "session_id": "other"}),
    ("manage_session", {"action": "update", "session_id": "other", "title": "taken"}),
    ("close_agent", {"target": "other"}),
])
def test_only_an_owner_turn_calls_them(tool, args, tier, reason):
    """Before the tool runs, whatever the conversation named, and in bypass too."""
    from openprogram.programs._host.runtime import get

    request = TurnRequest(session_id="mine", user_text="go", agent_id="main", source="web",
                          permission_mode="bypass", **{**AUTHORITY, "authority_tier": tier})
    decision = permission_decision(get(tool), request, args)
    assert decision.outcome == "deny" and decision.authority.reason_code == reason


def test_an_owner_turn_keeps_every_conversation(chats, as_turn):
    """Whatever Agent runs, and whoever started the conversation."""
    as_turn()
    assert "4711" in _read_conversation_impl("other")
    assert "4711" in _read_conversation_impl("Tax papers")
    assert "Session other:" in _manage_session_impl("inspect", session_id="other")
    assert "Tax papers" in _list_agents_impl(scope="all")
    _agent_impl("go on", start_from="other:other-u", run_in_background=True)
    assert [call["session_id"] for call in chats.spawned] == ["other"]
    assert _manage_session_impl("update", session_id="other", title="Renamed").startswith("[manage_session] updated")
    assert chats.get_session("other")["title"] == "Renamed"
