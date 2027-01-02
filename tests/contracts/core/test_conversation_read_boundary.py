"""What reads a conversation's messages, and what must not.

Reading the messages of one conversation (``Conversation.nodes_by_seq``, a branch
of it) costs what the conversation holds, so nothing that goes over many
conversations may do it unless reading them is its purpose.

1. Every public ``SessionStore`` method is declared metadata, content or write.
   A metadata method answers with the reading of nodes raising.
2. The lists the app shows (sidebar, projects, imports, search results) are
   answered under the same condition. What shows a number made from the messages
   (memory status, the always-on inbox, ``list_agents``) is too, once the
   conversations' facts are stored.
3. Read from the source: no loop over conversations reaches a content method,
   except in the functions of ``MAY_READ_EACH``, each with its reason. An entry
   that no longer needs to be there fails, so the list only shrinks.

docs/reference/design/runtime/session/storage.html.
"""
from __future__ import annotations

import asyncio
import json
import time

import pytest

from openprogram.interfaces.server.websocket_actions import project as project_actions
from openprogram.interfaces.server.websocket_actions.session import listing, search
from openprogram.state.store import SessionStore
from openprogram.state.store.session.conversation import Conversation
from tests.support.conversation_loops import ROOT, Source
from tests.support.copies import copy_folder, prepared

SID = "s1"

#: Method → how to call it. It answers from the catalog, the conversation's
#: fields or its folder.
METADATA = {
    "branch_entries": lambda store: store.branch_entries(SID),
    "close": lambda store: store.close(),
    "facts_for": lambda store: store.facts_for([SID], wait=0),
    "count_sessions": lambda store: store.count_sessions(),
    "get_branch_meta": lambda store: store.get_branch_meta(SID, "a1"),
    "get_search_index": lambda store: store.get_search_index(),
    "get_session": lambda store: store.get_session(SID),
    "get_session_meta": lambda store: store.get_session_meta(SID),
    "held_operations": lambda store: store.held_operations(SID),
    "invalidate_cache": lambda store: store.invalidate_cache(SID),
    "is_created": lambda store: store.is_created(SID),
    "is_there": lambda store: store.is_there(SID),
    "list_sessions": lambda store: store.list_sessions(include_archived=True),
    "listed_session": lambda store: store.listed_session(SID),
    "merged_heads": lambda store: store.merged_heads(SID),
    "private_sessions": lambda store: store.private_sessions(),
    "read_disk_meta": lambda store: store.read_disk_meta(SID),
    "read_run_rows": lambda store: store.read_run_rows(SID, ("executions",)),
    "reconcile_index": lambda store: store.reconcile_index(),
    "session_workdir": lambda store: store.session_workdir(SID),
    "sessions_with_binding": lambda store: store.sessions_with_binding("telegram", None),
    "search_messages": lambda store: store.search_messages("zircon"),  # of conversations already indexed
    "search_sessions": lambda store: store.search_sessions("zircon"),
    "showing_recording": lambda store: store.showing_recording("r1"),  # from the search index
    "stamp_of": lambda store: store.stamp_of(SID),
    "state_file": lambda store: store.state_file(SID, "todo.json").exists(),
    "state_file_at": lambda store: store.state_file_at(store.session_workdir(SID), "todo.json").exists(),
    "unindexed_count": lambda store: store.unindexed_count(),
    "withdrawn": lambda store: store.withdrawn(SID),    # ids off an index, no message
}

#: Methods that read the messages.
CONTENT = frozenset({
    "branch_holding", "branch_tail", "changes", "conversation_facts", "count_branch_user_turns", "get_branch", "get_branch_ids", "get_branch_outline",
    "get_branch_since", "get_branch_token_stats", "get_deepest_leaf", "get_descendants", "get_messages", "get_messages_by_id",
    "get_node", "get_nodes", "get_tool_call_messages", "graph", "iter_branch_back",
    "has_nodes",  # of a conversation that has one; a draft is recognised without
    "has_persisted_ancestor", "history_in_effect", "latest_user_text",
    "list_archived_branches",  # of a conversation with an archived branch
    "list_branches", "message_exists", "message_was_written", "read_index", "read_turn",
    "reply_growth", "reply_layouts", "reply_live_text", "screen", "structure",
    "transcript_beside_calls", "transcript_children", "transcript_outline", "transcript_rows", "transcript_shape", "transcript_since",
})

#: Methods that change a conversation. What decides on a write reads what the
#: write is conditional on (``compare_and_set_*``), so these open it.
WRITE = frozenset({
    "append_after_head", "append_message", "append_messages", "append_on_new_branch",
    "assign_project", "bump_branch_turns", "carry_branch_entry", "change_operations", "change_state_line", "clear_session_field", "compare_and_set_head",
    "compare_and_set_session_dict", "create_session", "delete_branch_name", "delete_branch_tail", "delete_nodes",
    "delete_session", "drop_message", "ensure_branch_config", "mark_merged", "merge_node", "merge_node_metadata",
    "merge_node_metadata_batch", "move_session", "name_spawned_branch", "note_copy", "point_branch",
    "reserve_task_branch", "restore_deleted_nodes", "set_archived", "set_branch_meta",
    "set_branch_name", "set_head", "spawn_branch", "spill_large_node", "update_branch_config",
    "update_branch_fields", "update_node", "update_session", "update_session_dict", "update_stream_progress",
    "write_state_line", "write_turn", "writing_run_rows",
})

#: ``module:function`` → why its loop over conversations reads their messages.
MAY_READ_EACH = {
    "openprogram.interfaces.cli.commands.conversations.trace:build_trace_report":
        "reports the calls and usage of every conversation of a trace directory, on command",
    "openprogram.interfaces.cli.commands.maintenance.memory:cmd_flush":
        "on command, flushes conversations whose stored facts show pending unwritten memory turns",
    "openprogram.interfaces.server.routes.settings.memory:register.flush_memory._do_flush":
        "on request, flushes up to five conversations whose stored facts show pending unwritten memory turns",
    "openprogram.interfaces.server.routes.settings.routing:_session_lanes":
        "draws the branches of the eight most recent conversations; a changed one is read off the request",
    "openprogram.operations.self_update.delivery.owner_notice:tell":
        "writes one line into the owner's latest conversation and stops there",
    "openprogram.programs.applications.live_control.recall:_requests_elsewhere":
        "on a recall request, quote the newest request and its answer from at most five other branches",
    "openprogram.programs._authoring.reports.evidence_gate:EvidenceGate._prime_reads":
        "checks which listed branches exist before a weekly report reads them",
    "openprogram.programs._authoring.reports.sources:conversation_candidates":
        "quotes what the owner wrote during the week, from the 20 latest conversations",
    "openprogram.programs.tools.agents.send_message.list_agents.list_agents:_list_agents_impl":
        "finds the branch of each agent a conversation started, by message ids; the others answer from their facts",
    "openprogram.runtime.conversation.always_on.runtime:recover_reports":
        "once per Worker start: looks for the message of a report under an hour old",
    "openprogram.runtime.execution.run_control.records:_find_dag_execution":
        "finds a run whose conversation the caller did not name; stops at the first match",
    "openprogram.state.memory.session_watcher:_scan_locked":
        "writes idle conversations to memory from their messages; keeps none in memory",
}


# 1. The store's methods


def _public_methods(store_class: type) -> set[str]:
    return {name for name in dir(store_class) if not name.startswith("_") and callable(getattr(store_class, name))}


def test_every_store_method_is_declared():
    declared = [*METADATA, *CONTENT, *WRITE]
    assert len(declared) == len(set(declared)), "a method is one of the three"
    assert _public_methods(SessionStore) == set(declared)


def test_a_read_only_store_refuses_every_write():
    assert SessionStore._WRITES == WRITE


def test_an_undeclared_store_method_is_noticed():
    grown = type("Grown", (SessionStore,), {"peek": lambda self, session_id: None})
    assert _public_methods(grown) - {*METADATA, *CONTENT, *WRITE} == {"peek"}


def _write_sessions(folder):
    """Only the closed records belong to the template. Projects name real folders."""
    from openprogram.state.store.record.database import close_below

    store = SessionStore(folder / "sessions")
    try:
        for sid in ("s0", SID, "s2"):
            store.create_session(sid, "main", title=f"title {sid}")
            store.append_message(sid, {"id": "u1", "role": "user", "content": "find the zircon"})
            for reply in ("a1", "a2"):
                store.append_message(sid, {"id": reply, "role": "assistant", "content": "found", "predecessor": "u1"})
            store.set_branch_name(sid, "a1", "first")
        store.state_file(SID, "todo.json").write_text("[]")
        store.set_archived("s2", True)
        store.search_messages("zircon")
    finally:
        store.close()
        close_below(folder)  # close() alone leaves databases open on Unix


@pytest.fixture
def written(tmp_path, monkeypatch):
    """Conversations as an earlier process left them, with a fresh project for each test."""
    from openprogram.state.store.project import project_store

    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "state"))
    template, _ = prepared(_write_sessions)
    sessions = copy_folder(template / "sessions", tmp_path / "sessions")
    (tmp_path / "work").mkdir()
    project = project_store.resolve_project(tmp_path / "work", name="Project")
    store = SessionStore(sessions)
    try:
        store.move_session(SID, project.id)
        store.search_messages("zircon")  # brings the search index up to date
    finally:
        store.close()
    return sessions, project.id


@pytest.fixture
def cold(written, monkeypatch):
    """A new process's store. Reading messages raises, and is noted for the
    callers that turn an exception into an empty list."""
    read: list[str] = []

    def many(conversation, *_args):
        read.append(conversation.session_id)
        raise AssertionError(f"the messages of {conversation.session_id} were read")

    # Every read of a node goes through one of these; which node is the head is a field.
    monkeypatch.setattr(Conversation, "_select", many)
    monkeypatch.setattr(Conversation, "get_branch", many)
    store = SessionStore(written[0])
    store.read, store.project_id = read, written[1]
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: store)
    yield store
    store.close()


@pytest.mark.parametrize("method", sorted(METADATA))
def test_a_metadata_method_reads_no_messages(cold, method):
    METADATA[method](cold)
    assert cold.read == []


def test_the_condition_notices_a_read(cold):
    with pytest.raises(AssertionError, match="were read"):
        cold.get_messages(SID)
    assert cold.read == [SID]


# 2. The lists


def _ask(handler, command: dict) -> dict:
    class Socket:
        async def send_text(self, text: str) -> None:
            sent.append(json.loads(text))

    sent: list[dict] = []
    asyncio.run(handler(Socket(), command))
    return sent[-1]


def _sidebar(_store) -> list[str]:
    return [row["id"] for row in _ask(listing.handle_list_sessions, {"limit": 50})["data"]]


def _projects(store) -> list[str]:
    rows = _ask(project_actions.handle_list_projects, {"session_id": SID})["data"]["projects"]
    return [row["id"] for row in rows if SID in row["session_ids"]]


def _project_sessions(store) -> list[str]:
    answer = _ask(project_actions.handle_list_project_sessions, {"project_id": store.project_id})
    return [row["id"] for row in answer["data"]["sessions"]]


def _search_results(_store) -> list[str]:
    answer = _ask(search.handle_search_messages, {
        "query": "zircon", "include_titles": True, "include_archived": True, "group_by_session": True})
    return [row["session_id"] for row in answer["data"]["results"]]


LISTS = {
    "sidebar": (_sidebar, lambda store: ["s0", SID, "s2"]),
    "projects": (_projects, lambda store: [store.project_id]),
    "project conversations": (_project_sessions, lambda store: [SID]),
    "search results": (_search_results, lambda store: ["s0", SID, "s2"]),
}


@pytest.mark.parametrize("name", LISTS)
def test_a_list_reads_no_messages(cold, monkeypatch, name):
    # The check of the project folders that follows a listing is not the listing.
    monkeypatch.setattr(project_actions, "_claim_reconcile", lambda: None)
    ask, expected = LISTS[name]
    shown = ask(cold)
    assert cold.read == []
    assert sorted(shown) == sorted(expected(cold))


@pytest.fixture
def cold_with_facts(written, request):
    """``cold``, after an earlier process stored each conversation's facts."""
    store = SessionStore(written[0])
    for sid in ("s0", SID, "s2"):
        assert store.conversation_facts(sid)
    store.close()
    return request.getfixturevalue("cold")


def _memory_status() -> None:
    from openprogram.state.memory import store
    from openprogram.state.memory.retrieval import inspect

    writer = inspect.status(store.ensure())["writer"]
    assert writer["pending_turns"] == 6 and "pending_turns_unknown" not in writer


def _always_on_inbox() -> None:
    from openprogram.runtime.agent_registry import manager
    from openprogram.runtime.conversation.always_on import pending
    from openprogram.runtime.conversation.always_on import store as reports

    manager.create("main", name="Main", make_default=True)
    manager.update("main", {"always_on": {"enabled": True}})
    answered = reports.add_report(SID, title="Merge?", body="", kind="approval")
    reports.update_report(SID, answered["id"], at=time.time() - 3600)
    waiting = reports.add_report("s0", title="Deploy?", body="", kind="approval")
    assert [item["report_id"] for item in pending.items()] == [waiting["id"]]


def _list_agents() -> None:
    from openprogram.programs.tools.agents.send_message.list_agents.list_agents import _list_agents_impl

    lines = _list_agents_impl(scope="all", include_preview=True).splitlines()
    assert f"  - to={SID}:a1 «first» — 2 turns, <1k chars" in lines and lines.count("      “found”") == 4


@pytest.mark.parametrize("ask", [_memory_status, _always_on_inbox, _list_agents])
def test_what_shows_a_number_made_from_the_messages_reads_the_stored_one(cold_with_facts, ask):
    ask()
    assert cold_with_facts.read == []


def test_the_import_list_reads_no_messages(cold, tmp_path):
    from openprogram.state.store.session.external_import import service
    from tests.support.sources import put_entry

    home = tmp_path / "claude"
    (home / "projects" / "-work").mkdir(parents=True)
    (home / "projects" / "-work" / "cc.jsonl").write_text(json.dumps({
        "type": "user", "uuid": "u", "parentUuid": None, "sessionId": "cc", "cwd": "/work",
        "timestamp": "2026-10-01T10:00:00Z", "message": {"role": "user", "content": "hello"}}) + "\n", encoding="utf-8")
    where = {"homes": {"claude-code": home, "codex": tmp_path / "codex"}}
    (candidate,) = service.list_candidates(store=cold, **where)
    put_entry(cold, SID, "claude-code", candidate["source_id"], {"turns": 1})
    (candidate,) = service.list_candidates(store=cold, **where)
    assert candidate["session_id"] == SID and candidate["state"] in ("imported", "updated")
    assert cold.read == []


@pytest.mark.parametrize("calls_deep", [0, 2])
def test_a_list_that_reads_messages_is_noticed(cold, monkeypatch, calls_deep):
    format_row = listing._format_session_row

    def reads(row):
        return cold.get_messages(row["id"])

    def asks(row):
        return reads(row)

    monkeypatch.setattr(listing, "_format_session_row", lambda row, *rest: (
        (asks if calls_deep else reads)(row), format_row(row, *rest))[1])
    with pytest.raises(AssertionError):
        _sidebar(cold)
    assert cold.read


# 3. Loops over conversations

READS = CONTENT | {"_open"}


def test_no_loop_over_conversations_reads_messages():
    found = Source(READS).content_loops()
    new = {name: " -> ".join(path) for name, path in found.items() if name not in MAY_READ_EACH}
    assert not new, (
        "these loops read the messages of every conversation; use a metadata method, "
        f"or add the function to MAY_READ_EACH with the reason: {new}")
    stale = set(MAY_READ_EACH) - set(found)
    assert not stale, f"these no longer read messages; remove them from MAY_READ_EACH: {sorted(stale)}"


_LISTING = "openprogram.interfaces.server.websocket_actions.session.listing"
_LOOP = "    for row in rows:\n        if not _row_visible(row):\n"


@pytest.mark.parametrize("read, helpers", [
    ("default_db().get_messages(row['id'])", ""),
    ("_first(row)", "\n\ndef _first(row):\n    return _second(row)\n\n\n"
                    "def _second(row):\n    return default_db().get_messages(row['id'])\n"),
], ids=["directly", "two calls deep"])
def test_a_list_handler_that_reads_messages_is_noticed(read, helpers):
    text = (ROOT / (_LISTING.replace(".", "/") + ".py")).read_text(encoding="utf-8")
    assert _LOOP in text
    changed = text.replace(_LOOP, f"    for row in rows:\n        {read}\n        if not _row_visible(row):\n") + helpers
    found = Source(READS, {_LISTING: changed}).content_loops()
    path = found[f"{_LISTING}:build_sessions_page"]
    assert path[-1] == "get_messages" and len(path) == (3 if helpers else 1)
