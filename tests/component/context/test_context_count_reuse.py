"""A stored or just-made context count is used again while it still holds.

- After a restart, ``GET /context`` reads the stored count: the number of
  graph changes a server process has seen is not kept with it.
- A running turn reports after every provider reply; its own rounds are not on
  the branch yet, so the branch is counted once, until something the count
  reads changes.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from openprogram.interfaces.server import server as srv
from openprogram.interfaces.server.server_runtime import context_stats
from openprogram.interfaces.server.websocket_actions.session.load import _context_stats_for_load
from openprogram.runtime.context.compaction.persistence import Persister
from openprogram.runtime.context.prompt_assembly.system_prompt_node import record_system_prompt
from openprogram.runtime.context.token_accounting import context_record, session_stats
from openprogram.state.store import SessionNodeWriter
from openprogram.state.store.session.nodes import Call
from openprogram.state.store.session.session_store import SessionStore
from tests.support.owner_client import owner_client

SESSION = "reused"


@pytest.fixture
def store(tmp_path, monkeypatch):
    store = SessionStore(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    monkeypatch.setattr(srv, "_broadcast_chat_response", lambda *_a: None)
    monkeypatch.setattr(srv, "_conv_context_window", lambda *_a, **_k: 200_000)
    store.create_session(SESSION, "main")
    previous = None
    for i in range(6):
        store.append_message(SESSION, {"id": f"u{i}", "role": "user", "content": f"question {i} " * 30,
                                       "predecessor": previous})
        store.append_message(SESSION, {"id": f"a{i}", "role": "assistant", "content": f"answer {i} " * 30,
                                       "predecessor": f"u{i}"})
        previous = f"a{i}"
    record_system_prompt(store, SESSION, "You are a helpful agent. " * 20)
    SessionNodeWriter(store, SESSION).append(Call(
        id="ctxtools_1", role="code", name="context/tool_snapshot", caller="ROOT",
        output=json.dumps({"tools": [{"name": "read", "tokens": 90, "deferred": False, "server": ""}]}),
        metadata={"anchor_head_id": "a5"}))
    yield store
    srv._sessions.pop(SESSION, None)
    store.close()


@pytest.fixture
def counts(monkeypatch):
    """The branch counts made, one entry each."""
    made = []
    real = session_stats._compute_breakdown

    def count(session_id, head_id=None, **kwargs):
        made.append(head_id)
        return real(session_id, head_id, **kwargs)

    monkeypatch.setattr(session_stats, "_compute_breakdown", count)
    return made


def _client():
    from openprogram.interfaces.server.routes.files import tree
    app = FastAPI()
    tree.register(app)
    return owner_client(app)


def _panel(client):
    return client.get(f"/api/sessions/{SESSION}/context", params={"head_id": "a5"}).json()


# --- after a restart ---------------------------------------------------

@pytest.mark.parametrize("written_before", [False, True])
def test_a_reopened_conversation_is_not_counted_again(store, counts, written_before):
    srv._sessions[SESSION] = {"id": SESSION, "head_id": "a5", "messages": [{"id": "a5"}]}
    srv.refresh_context_stats(SESSION)
    srv.refresh_context_stats(SESSION)
    srv._sessions[SESSION]["_last_context_stats"].update(basis="measured", total_used=4_321)
    srv._save_session(SESSION)
    if written_before:  # files of an earlier version carry the old number
        path = context_record._session_dir(SESSION, store) / context_record.FILE_NAME
        record = json.loads(path.read_text())
        record["breakdown"]["_context_rev"] = 2
        path.write_text(json.dumps(record))
        saved = dict(store.get_session(SESSION)["_last_context_stats"])
        store.update_session(SESSION, _last_context_stats={**saved, "_context_rev": 2})
    del srv._sessions[SESSION]
    counts.clear()

    conv = srv._get_or_create_session(SESSION)
    stats, refresh = _context_stats_for_load(conv, "a5")
    client = _client()
    assert refresh is False and stats["total_used"] == 4_321
    # The panel shows what the ring does, the measurement.
    assert [_panel(client)["total_used"] for _ in range(2)] == [4_321, 4_321]
    assert counts == []


def test_a_panel_that_asks_before_the_conversation_is_open_is_not_counted(store, counts):
    """The page asks for the panel beside opening the conversation; it once counted the whole branch then."""
    srv._sessions[SESSION] = {"id": SESSION, "head_id": "a5"}
    client = _client()
    counted = _panel(client)
    srv.refresh_context_stats(SESSION)
    del srv._sessions[SESSION]
    counts.clear()
    store.update_session(SESSION, head_id="a5")

    found = _panel(client)

    assert counts == []
    for name in ("total_used", "messages", "system_prompt", "message_detail"):
        assert found.get(name) == counted.get(name)
    # Another branch, or a conversation without a stored count, is counted.
    client.get(f"/api/sessions/{SESSION}/context", params={"head_id": "a2"})
    assert counts == ["a2"]


def test_a_compaction_nobody_counted_after_leaves_no_count_of_what_it_covered(store, counts):
    """HEAD stays where it was; without the page open, nothing counts when the summary lands."""
    from openprogram.runtime.context.compaction.persistence import Persister, rendered_history

    srv._sessions[SESSION] = {"id": SESSION, "head_id": "a5"}
    srv.refresh_context_stats(SESSION)
    del srv._sessions[SESSION]
    store.update_session(SESSION, head_id="a5")
    client = _client()
    before = _panel(client)["messages"]
    history = rendered_history(store, SESSION, "a5")
    assert Persister().insert_summary_node(SESSION, summary_text="short", cut_idx=len(history) - 2, history=history, db=store)
    counts.clear()

    assert _panel(client)["messages"] < before
    assert counts == ["a5"]


def test_a_count_the_panel_had_to_make_is_kept_until_the_graph_moves(store, counts):
    conv = srv._sessions[SESSION] = {"id": SESSION, "head_id": "a5", "_context_rev": 3}
    client = _client()
    first = _panel(client)
    assert _panel(client)["messages"] == first["messages"] > 0
    assert len(counts) == 1

    store.append_message(SESSION, {"id": "u6", "role": "user", "content": "more " * 200, "predecessor": "a5"})
    conv["head_id"] = "u6"
    srv.refresh_context_stats(SESSION)
    counts.clear()
    moved = client.get(f"/api/sessions/{SESSION}/context").json()
    assert moved["messages"] > first["messages"]
    assert counts == []


def test_a_count_of_a_reply_still_being_written_is_not_kept(store, counts):
    """A turn started on another branch ends without a count for this one, so a
    count taken while its reply grew would stay after the reply is done."""
    store.append_message(SESSION, {"id": "u6", "role": "user", "content": "go", "predecessor": "a5"})
    store.append_message(SESSION, {"id": "r6", "role": "assistant", "content": "par", "predecessor": "u6",
                                   "status": "running"})
    srv._sessions[SESSION] = {"id": SESSION, "head_id": "r6"}
    client = _client()
    url = f"/api/sessions/{SESSION}/context"
    during = client.get(url).json()["messages"]
    store.update_node(SESSION, "r6", output="the whole answer " * 200, status="done")
    after = client.get(url).json()["messages"]
    assert after > during > 0
    assert client.get(url).json()["messages"] == after
    assert len(counts) == 2


# --- inside a running turn ---------------------------------------------

def _report(measured):
    runtime = SimpleNamespace(model=None, context_window=None, running_turn=True, last_usage={
        "input_tokens": measured, "context_tokens": measured, "request_input_estimate": measured - 100})
    context_stats._broadcast_context_stats(SESSION, "m", chat_runtime=runtime)
    return srv._sessions[SESSION]["_last_context_breakdown"]


def test_replies_of_a_running_turn_count_the_branch_once(store, counts):
    conv = srv._sessions[SESSION] = {"id": SESSION, "head_id": "a5"}
    sizes = [1_500 + 700 * i for i in range(8)]
    shown = [_report(size) for size in sizes]
    assert len(counts) == 1
    # The last report equals one made from a fresh count.
    conv.pop("_turn_context_rows")
    assert _report(sizes[-1]) == shown[-1]
    assert [b["total_used"] for b in shown] == sizes


@pytest.mark.parametrize("change", ["summary", "prompt", "tools", "content"])
def test_what_the_count_reads_makes_it_count_again(store, counts, change):
    srv._sessions[SESSION] = {"id": SESSION, "head_id": "a5"}
    before = _report(2_000)
    if change == "summary":
        history = store.get_messages_by_id(SESSION, [m["id"] for m in store.get_branch(SESSION, "a5")])
        assert Persister().insert_summary_node(SESSION, summary_text="recap", cut_idx=8, history=history)
    elif change == "prompt":
        assert record_system_prompt(store, SESSION, "Another prompt. " * 60)
    elif change == "tools":
        SessionNodeWriter(store, SESSION).append(Call(
            id="ctxtools_2", role="code", name="context/tool_snapshot", caller="ROOT",
            output=json.dumps({"tools": []}), metadata={"anchor_head_id": "a5"}))
    else:
        store.update_node(SESSION, "a2", output="rewritten")
    after = _report(2_000)
    assert _report(2_000) == after
    assert len(counts) == 2
    assert after["classified_estimate"] != before["classified_estimate"]


def test_a_real_turn_of_several_steps_counts_the_branch_once(store, counts, monkeypatch):
    """The turn's calls and replies are written while it runs, on its reply;
    the conversation's head stays on the message that opened it."""
    from openprogram.interfaces.server.websocket_actions.chat.context_usage import _record_context_usage
    from openprogram.models.providers.types import (
        AssistantMessage, EventDone, Model, TextContent, ToolCall, Usage,
    )
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation import turn_runtime

    for name in ("openprogram.state.store.session.session_store.default_store",
                 "openprogram.state.store.default_store"):
        monkeypatch.setattr(name, lambda: store)
    model = Model(id="stub", name="stub", api="completion", provider="openai",
                  base_url="https://example.invalid", context_window=200_000, max_tokens=4_000)
    monkeypatch.setattr(turn_runtime, "_resolve_model", lambda *_a, **_k: model)
    monkeypatch.setattr(turn_runtime, "_load_agent_profile",
                        lambda agent_id: {"id": agent_id, "system_prompt": "You are helpful."})
    steps = 6
    sent = []

    async def stream(_model, _context, _options):
        sent.append(1)
        last = len(sent) == steps
        content = [TextContent(text=f"step {len(sent)}")]
        if not last:
            content.append(ToolCall(id=f"t{len(sent)}", name="no_such_tool", arguments={}))
        reason = "stop" if last else "toolUse"
        yield EventDone(reason=reason, message=AssistantMessage(
            content=content, api=model.api, provider=model.provider, model=model.id, stop_reason=reason,
            usage=Usage(input=2_000 + 300 * len(sent), output=10, tokens_reported=True), timestamp=0))

    loop = turn_runtime._run_loop_blocking
    monkeypatch.setattr(turn_runtime, "_run_loop_blocking", lambda **kwargs: loop(**kwargs, stream_fn=stream))
    conv = srv._sessions[SESSION] = {"id": SESSION}
    shown = []

    def sink(envelope):
        data = envelope.get("data") or {}
        if data.get("type") == "context_usage":
            conv["head_id"] = data["msg_id"]
            _record_context_usage(SESSION, data["msg_id"], conv, data["usage"], model=data.get("model"),
                                  context_window=data.get("context_window"))
            shown.append(conv["_last_context_breakdown"]["total_used"])

    result = turn_runtime.process_user_turn(TurnRequest(
        session_id=SESSION, user_text="go", agent_id="main", source="web", permission_mode="bypass"),
        on_event=sink)
    assert not result.failed, result.error
    assert shown == [2_000 + 300 * step for step in range(1, steps + 1)]
    assert len(counts) == 1
