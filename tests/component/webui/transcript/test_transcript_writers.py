"""Writers record who owns a row: head, frames, send ids and origin."""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace

import pytest

from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.conversation.turn_runtime.stream_tap import (
    block_item_id,
    final_blocks,
    make_stream_tap,
    utf16_length,
)
from openprogram.state.store import SessionNodeWriter
from openprogram.state.store.record.record import Record
from openprogram.state.store.record.write import Write
from openprogram.state.store.session.nodes import Call
from openprogram.state.store.session.session_store import SessionStore
from tests.support.conversations import bytes_written
from tests.support.owner_client import OWNER_SCOPE


@pytest.fixture
def store(tmp_path, monkeypatch, request):
    sessions = SessionStore(tmp_path / "sessions")
    request.addfinalizer(sessions.close)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: sessions)
    sessions.create_session("s", "main")
    writer = SessionNodeWriter(sessions, "s")
    writer.append(Call(id="u", role="user", output="hi"))
    writer.append(Call(id="u_reply", role="llm", output="", predecessor="u", metadata={"status": "running"}))
    return sessions


def _head(store) -> str:
    return (store.get_session("s") or {})["head_id"]


def _attach_row(node_id="card", status="running", job_id="job-1", predecessor="u_reply", **attach):
    return {
        "id": node_id, "role": "assistant", "display": "runtime", "function": "attach",
        "content": "(running)", "predecessor": predecessor, "timestamp": 1,
        "extra": json.dumps({"attach": {
            "session_id": "s", "head_id": None, "status": status, "job_id": job_id, **attach,
        }}),
    }


# ---- head ------------------------------------------------------------

def test_an_attach_write_never_moves_the_head(store, monkeypatch):
    head = _head(store)
    moves = []
    real = store.set_head
    monkeypatch.setattr(store, "set_head", lambda *a, **k: (moves.append(a), real(*a, **k)))

    store.append_message("s", _attach_row(), advance_head=False)
    store.append_message("s", {
        "id": "notice", "role": "assistant", "display": "runtime", "function": "send_message",
        "content": "queued", "predecessor": head, "timestamp": 1,
    }, advance_head=False)

    assert moves == []
    assert _head(store) == head


def test_a_placeholder_with_no_head_is_closed_as_errored(store):
    from openprogram.runtime.conversation.peer_agents import sub_agent_run as module

    store.append_message("s", _attach_row(tool_call_id="call-1", delivery="tool_result"), advance_head=False)
    module.write_attach_pointer_for_spawn(
        session_id="s", caller_msg_id="u_reply",
        result=module.AgentTurnResult(failed=True, error="stopped"),
        label=None, prompt="p", chosen_agent="main", node_id="card",
    )

    node = next(n for n in store.get_nodes("s") if n.id == "card")
    assert node.metadata["attach"]["status"] == "errored"
    assert node.metadata["attach"]["job_id"] == "job-1"
    assert node.metadata["attach"]["tool_call_id"] == "call-1"
    assert node.output == "stopped" and node.metadata["is_error"] is True


@pytest.mark.parametrize("job_state,expected", [
    (None, "errored"), ("errored", "errored"), ("completed", "completed"), ("running", "running"),
])
def test_startup_closes_attach_rows_whose_job_is_not_active(store, monkeypatch, job_state, expected):
    from openprogram.runtime.execution.projections import dag

    store.append_message("s", _attach_row(), advance_head=False)
    job = None if job_state is None else SimpleNamespace(
        status=SimpleNamespace(value=job_state), head_id=None, result_text=None, error="worker died")
    records = SimpleNamespace(load=lambda _s, _j: job,
                              is_terminal=lambda j: j.status.value in {"errored", "completed"})
    monkeypatch.setattr(dag.hooks, "job_records", lambda: records)
    node = next(n for n in store.get_nodes("s") if n.id == "card")

    assert dag._close_stale_attach(node, "s", SessionNodeWriter(store, "s")) is (job_state != "running")
    node = next(n for n in store.get_nodes("s") if n.id == "card")
    assert node.metadata["attach"]["status"] == expected
    assert (node.output == "(running)") is (job_state == "running")


def test_an_ordinary_append_still_advances(store):
    store.append_message("s", {"id": "next", "role": "user", "content": "x",
                               "timestamp": 1, "predecessor": _head(store)})
    assert _head(store) == "next"


def test_render_context_ignores_a_running_sync_placeholder(store):
    from openprogram.state.store.session.reading.visibility import render_context
    from openprogram.runtime.context.session_dag.render import render_dag_messages

    def rendered():
        graph = SessionNodeWriter(store, "s").load()
        ids = render_context(graph, head_id=_head(store))
        return json.dumps([m.model_dump() for m in render_dag_messages(graph, ids)], default=str, sort_keys=True)

    before = rendered()
    store.append_message("s", _attach_row(delivery="tool_result"), advance_head=False)

    assert rendered() == before


# ---- stream ----------------------------------------------------------

def _frame(event, msg_id="u", session_id="s"):
    return {"type": "chat_response", "data": {
        "type": "stream_event", "session_id": session_id, "msg_id": msg_id, "event": event}}


def _tap(store, on_event):
    req = TurnRequest(session_id="s", user_text="hi", agent_id="main", source="web", user_msg_id="u")
    return make_stream_tap(on_event=on_event, req=req, assistant_msg_id="u_reply",
                           placeholder_inserted=True, agentic_tool_names=set())


def _stored_text(store):
    node = next(n for n in store.get_nodes("s") if n.id == "u_reply")
    return node.output


def test_the_stored_row_is_at_or_ahead_of_every_frame(store):
    seen = []
    shown = ""

    def on_event(env):
        nonlocal shown
        shown += env["data"]["event"]["text"]
        seen.append((shown, _stored_text(store)))

    tap = _tap(store, on_event)
    for piece in ("Hel", "lo ", "there"):
        tap(_frame({"type": "text", "text": piece}))

    assert seen == [("Hel", "Hel"), ("Hello ", "Hello "), ("Hello there", "Hello there")]


def test_a_marker_the_model_streams_is_stored_as_its_name(store):
    """The row's text mid-turn is what a reply cut off by a worker restart
    keeps; a marker in it was never recorded, so it reads the name, even
    split across frames. The live frames and blocks are left as streamed."""
    from openprogram.state.messages.attachment_markers import format_marker
    sent = []
    tap = _tap(store, sent.append)
    forged = format_marker("id_rsa", "/home/me/.ssh/id_rsa", 1)
    tap(_frame({"type": "text", "text": "Here: " + forged[:20]}))
    tap(_frame({"type": "text", "text": forged[20:] + " ok"}))

    assert _stored_text(store) == "Here: id_rsa ok"
    assert "".join(f["data"]["event"]["text"] for f in sent) == "Here: " + forged + " ok"


def test_text_frames_name_their_item_and_utf16_offset(store):
    sent = []
    tap = _tap(store, sent.append)
    tap(_frame({"type": "thinking", "text": "plan"}))
    tap(_frame({"type": "text", "text": "a\U0001F600"}))
    tap(_frame({"type": "text", "text": "b"}))
    tap(_frame({"type": "tool_use", "tool": "read", "tool_call_id": "t1", "input": {}}))
    tap(_frame({"type": "text", "text": "c"}))

    fields = [(f["data"].get("row_id"), f["data"].get("item_id"), f["data"].get("item_index"),
               f["data"].get("offset")) for f in sent]
    assert fields == [
        ("u_reply", "thinking:0", 0, 0),
        ("u_reply", "text:0", 1, 0),
        ("u_reply", "text:0", 1, 3),
        (None, None, None, None),
        ("u_reply", "text:1", 3, 0),
    ]


def _stored_blocks(store):
    node = next(n for n in store.get_nodes("s") if n.id == "u_reply")
    extra = (node.metadata or {}).get("extra") or "{}"
    return json.loads(extra)["blocks"] if isinstance(extra, str) else extra["blocks"]


def test_a_restarted_response_leaves_the_row_before_the_new_one_arrives(store):
    sent = []
    tap = _tap(store, sent.append)
    tap(_frame({"type": "text", "text": "first answer"}))
    tap(_frame({"type": "tool_use", "tool": "read", "tool_call_id": "t1", "input": {}}))
    tap(_frame({"type": "tool_result", "tool": "read", "tool_call_id": "t1", "result": "ok"}))
    # The next response streams reasoning and text, stalls, and is sent again.
    tap(_frame({"type": "thinking", "text": "Inspecting"}))
    tap(_frame({"type": "text", "text": "I will"}))
    tap(_frame({"type": "retry", "attempt": 2, "reason": "transport", "restart": True}))

    assert [b["type"] for b in tap.blocks] == ["text", "tool"]
    assert _stored_text(store) == "first answer"
    assert [b["type"] for b in _stored_blocks(store)] == ["text", "tool"]

    tap(_frame({"type": "text", "text": "done"}))
    assert [b.get("text") for b in tap.blocks if b["type"] == "text"] == ["first answer", "done"]
    # The new text starts its block: nothing is appended to the dropped one.
    assert (sent[-1]["data"]["item_index"], sent[-1]["data"]["offset"]) == (2, 0)
    # A tool call came between the two passages (``reply_text``).
    assert _stored_text(store) == "first answer\n\ndone"


def test_a_restart_cuts_only_the_response_being_sent_again(store):
    tap = _tap(store, lambda env: None)
    # A response that ran out of output is continued by the next one, which
    # adds to the same text block; a restart of the second keeps the first.
    tap(_frame({"type": "text", "text": "part one"}))
    tap(_frame({"type": "retry", "attempt": 2, "reason": "output_limit"}))
    tap(_frame({"type": "text", "text": ", part tw"}))
    tap(_frame({"type": "retry", "attempt": 2, "reason": "transport", "restart": True}))
    assert [b["text"] for b in tap.blocks] == ["part one"]

    # A reconnect before any content (no ``restart``) cuts nothing.
    tap(_frame({"type": "text", "text": ", part two"}))
    tap(_frame({"type": "retry", "attempt": 2, "reason": "transport"}))
    assert [b["text"] for b in tap.blocks] == ["part one, part two"]


def test_a_frame_of_a_child_row_gets_no_item_fields(store):
    sent = []
    _tap(store, sent.append)(_frame({"type": "text", "text": "x"}, msg_id="child", session_id="other"))
    assert "row_id" not in sent[0]["data"]


def test_citations_name_the_block_they_land_on(store):
    sent = []
    tap = _tap(store, sent.append)
    tap(_frame({"type": "text", "text": "a"}))
    tap(_frame({"type": "text_end", "citations": [{"url": "u"}]}))
    assert (sent[1]["data"]["row_id"], sent[1]["data"]["item_id"]) == ("u_reply", "text:0")


def test_a_failed_write_still_emits(store, monkeypatch):
    sent = []
    tap = _tap(store, sent.append)
    monkeypatch.setattr(store, "update_stream_progress",
                        lambda *a, **k: (_ for _ in ()).throw(OSError("disk")))
    tap(_frame({"type": "text", "text": "x"}))
    assert sent[0]["data"]["offset"] == 0


def test_text_is_written_without_fsync_and_tools_with_it(store, monkeypatch):
    # The tap writes in the caller's thread, and SQLite waits for the disk where the write asks for it.
    waited = []
    write, writer = Record.write, threading.get_ident()
    monkeypatch.setattr(Record, "write", lambda self, durable=True, **kwargs: (
        waited.append(durable) if threading.get_ident() == writer else None, write(self, durable, **kwargs))[1])
    tap = _tap(store, lambda _env: None)

    tap(_frame({"type": "text", "text": "x"}))
    assert waited == [False]
    tap(_frame({"type": "tool_use", "tool": "read", "tool_call_id": "t1", "input": {}}))
    assert waited[-1] is True


def test_item_ids_follow_runs():
    blocks = [{"type": "text"}, {"type": "text"}, {"type": "tool"}, {"type": "text"}]
    assert [block_item_id(blocks, i) for i in (0, 1, 3)] == ["text:0", "text:0.1", "text:1"]
    assert utf16_length("a\U0001F600") == 3


def _queued(data: dict):
    from openprogram.interfaces.server.ws_delivery import _Frame

    payload = json.dumps({"type": "chat_response", "data": {
        "type": "stream_event", "event": {"type": "text", "text": data.pop("text")}, **data}})
    return _Frame(payload=payload, size=len(payload), kind="append", key=("k",),
                  enqueued_at=0.0, waiters=[])


def test_queued_text_merges_only_when_contiguous():
    from openprogram.interfaces.server.ws_delivery import _merge_adjacent

    first = dict(row_id="r", item_id="text:0", offset=0, text="a\U0001F600")
    merged = _merge_adjacent(_queued(dict(first)), _queued(dict(row_id="r", item_id="text:0", offset=3, text="b")))
    assert json.loads(merged.payload)["data"]["event"]["text"] == "a\U0001F600b"
    assert _merge_adjacent(_queued(dict(first)), _queued(dict(row_id="r", item_id="text:0", offset=9, text="b"))) is None
    assert _merge_adjacent(_queued(dict(first)), _queued(dict(row_id="r", item_id="text:1", offset=3, text="b"))) is None


# ---- final blocks ----------------------------------------------------

# The loop's ordered blocks win, on a Stop too: they hold the cut response
# (``turn_tally._keep_stopped_response``). The tap's trace stands in only
# when they hold nothing.
@pytest.mark.parametrize("cancelled,ordered,expected", [
    (True, [{"type": "text", "text": "done"}], "done"),
    (True, [], "done and partial"),
    (False, [{"type": "text", "text": "done"}], "done"),
    (False, [], "done and partial"),
])
def test_final_blocks_keep_what_was_received(store, cancelled, ordered, expected):
    tap = _tap(store, lambda _env: None)
    tap(_frame({"type": "text", "text": "done and partial"}))
    stop = threading.Event()
    if cancelled:
        stop.set()

    assert final_blocks(tap, ordered, stop)[0]["text"] == expected


def test_a_stop_after_a_finished_message_stores_the_partial_text(store):
    from openprogram.runtime.conversation.turn_runtime.persistence import persist_assistant_message

    tap = _tap(store, lambda _env: None)
    tap(_frame({"type": "text", "text": "finished"}))
    tap(_frame({"type": "tool_use", "tool": "read", "tool_call_id": "t1", "input": {}}))
    tap(_frame({"type": "text", "text": "partial"}))
    stop = threading.Event()
    stop.set()
    req = TurnRequest(session_id="s", user_text="hi", agent_id="main", source="web", user_msg_id="u")
    # What the loop holds after the Stop: the finished response, then the cut
    # one's text as one last unsigned response, and the text of both.
    ordered = [
        {"type": "text", "text": "finished"},
        {"type": "text", "text": "partial", "partial": True, "round_start": True},
    ]

    msg, blocks, _tools, _usage = persist_assistant_message(
        db=store, req=req, session=store.get_session("s"), usage={}, final_text="finishedpartial",
        history=[], tool_calls=[], _ordered_blocks=final_blocks(tap, ordered, stop),
        _agentic_tool_names=set(), _placeholder_inserted=True, cancel_event=stop,
        assistant_msg_id="u_reply", user_msg_id="u",
    )

    assert [b.get("text") for b in blocks if b["type"] == "text"] == ["finished", "partial"]
    # The stored text is the turn's text as the loop returned it.
    assert msg["content"] == "finishedpartial"


# ---- ids and origin --------------------------------------------------

def _chat_request(cmd):
    return SimpleNamespace(
        text="typed", cmd=cmd, user_attachments=None, attachments=None, recording_meta=None, comparison=None,
    )


def test_a_web_user_row_names_its_send_and_is_a_person(monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat import turn

    monkeypatch.setattr(turn, "_skill_model_text", lambda _req: None)
    row = turn._build_user_msg(_chat_request({"client_request_id": "req-1"}), "m", {"action": "chat"}, {})
    assert (row["client_request_id"], row["origin"]) == ("req-1", "person")


def test_what_a_user_row_records_is_on_the_row(monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat import turn

    monkeypatch.setattr(turn, "_skill_model_text", lambda _req: None)
    request = _chat_request({})
    request.user_attachments = [{"type": "image", "media_type": "image/png", "data": "QUJD"}]
    request.recording_meta = {"seconds": 3}
    row = turn._build_user_msg(request, "m", {"action": "chat"}, {})
    assert row["attachments"] == [{"type": "image", "media_type": "image/png", "size_b64": 4}]
    assert row["recording"] == {"seconds": 3} and "extra" not in row


def test_an_invalid_send_id_is_not_stored(monkeypatch):
    from openprogram.interfaces.server.websocket_actions.chat import turn

    monkeypatch.setattr(turn, "_skill_model_text", lambda _req: None)
    row = turn._build_user_msg(_chat_request({"client_request_id": 7}), "m", {"action": "chat"}, {})
    assert "client_request_id" not in row


def test_function_http_forwards_the_send_id(monkeypatch):
    from fastapi import FastAPI
    from openprogram.interfaces.server.routes import chat as routes_chat
    from tests.support.owner_client import owner_client

    app = FastAPI()
    routes_chat.register(app)
    seen = {}

    def run(name, kwargs, session_id, **options):
        seen.update(kwargs=kwargs, options=options)
        return {"session_id": "s", "msg_id": "m"}

    monkeypatch.setattr(routes_chat, "run_agent_method_call", run)
    assert owner_client(app).post("/api/function/demo", json={"value": 1, "client_request_id": "req-2"}).status_code == 200
    assert seen["options"]["client_request_id"] == "req-2"
    assert seen["kwargs"] == {"value": 1}


def test_a_local_command_forwards_the_send_id(monkeypatch):
    import asyncio
    from openprogram.interfaces.server.websocket_actions.chat import turn_local_command as local
    from openprogram.interfaces.server.websocket_actions.chat.turn_request import _client_request_id

    seen = {}

    def run(name, kwargs, session_id, **options):
        seen.update(options)
        return {"session_id": "s", "msg_id": "m", "execution_id": "e"}

    monkeypatch.setattr("openprogram.interfaces.server.routes.chat.run_agent_method_call", run)

    class _Socket:
        scope = OWNER_SCOPE

        async def send_text(self, _text):
            return None

    async def go():
        token = _client_request_id.set("req-3")
        try:
            await local._run_local_invocation(_Socket(), {"name": "demo", "kwargs": {}}, "s", None)
        finally:
            _client_request_id.reset(token)

    asyncio.run(go())
    assert seen["client_request_id"] == "req-3"


@pytest.mark.parametrize("fields,expected", [
    ({"message_origin": "agent_delivery", "speaker_kind": "runtime", "source": "agent_spawn"}, "agent_delivery"),
    ({"speaker_kind": "owner", "source": "tui"}, "person"),
    ({"speaker_kind": "human", "source": "wechat"}, "person"),
    ({"speaker_kind": "runtime", "source": "agent_spawn"}, None),
    ({"speaker_kind": "owner", "source": "job_followup"}, None),
])
def test_a_runtime_written_user_row_records_who_wrote_it(store, monkeypatch, fields, expected):
    from openprogram.runtime.conversation.turn_runtime import preparation

    written = []
    writer = SimpleNamespace(persist_user=lambda _id, msg, _caller: written.append(msg))
    req = TurnRequest(session_id="s", user_text="[task from x:y] hello", agent_id="main",
                      history_override=[], **fields)

    preparation.prepare_turn(db=store, req=req, writer=writer, user_msg_id="new", on_event=lambda _e: None)

    assert written[0].get("origin") == expected


def test_a_delivery_carries_its_origin_through_the_job():
    from openprogram.runtime.jobs.input import turn_request_fields
    from openprogram.runtime.jobs.types import Job

    assert "message_origin" in turn_request_fields()
    restored = Job.from_dict(Job(id="j", parent_session_id="s", prompt="p", agent_id="main",
                                 message_origin="agent_delivery").to_dict())
    assert restored.message_origin == "agent_delivery"


def _reopened_reply(store):
    """The reply as a process that never saw it written reads it from the log."""
    reread = SessionStore(store.root_path)
    try:
        return next(n for n in reread.get_nodes("s") if n.id == "u_reply")
    finally:
        reread.close()


def test_a_long_reply_writes_what_it_added_not_its_whole_trace_again(store, monkeypatch):
    """Each write used to repeat the reply's whole trace, so a reply with
    many deltas and large tool results wrote hundreds of times its size."""
    import random
    noise = random.Random(7)
    written = bytes_written(monkeypatch)
    tap = _tap(store, lambda _env: None)
    for call in range(40):
        for piece in range(30):
            tap(_frame({"type": "text", "text": f"step {call}.{piece} "}))
        tid = f"t{call}"
        tap(_frame({"type": "tool_use", "tool": "read", "tool_call_id": tid, "input": {"n": call}}))
        tap(_frame({"type": "tool_result", "tool": "read", "tool_call_id": tid,
                    "result": "r" * 2000, "full_output": noise.randbytes(10000).hex()}))
    tap.flush()

    live = next(n for n in store.get_nodes("s") if n.id == "u_reply")
    trace = len(live.metadata["extra"])
    # Each piece of text is written when it comes and once more when its text is finished.
    assert sum(written.values()) < 4 * trace, written
    reopened = _reopened_reply(store)
    assert (reopened.output, reopened.metadata["extra"]) == (live.output, live.metadata["extra"])


def test_every_kind_of_change_reads_back_as_the_reply_held_it(store):
    tap = _tap(store, lambda _env: None)
    tap(_frame({"type": "thinking", "text": "plan"}))
    tap(_frame({"type": "text", "text": "Hello"}))
    tap(_frame({"type": "text", "text": " world"}))
    tap(_frame({"type": "text_end", "citations": [{"url": "u"}]}))
    tap(_frame({"type": "tool_use", "tool": "read", "tool_call_id": "a", "input": {}}))
    tap(_frame({"type": "retry", "reason": "provider"}))
    tap(_frame({"type": "text", "text": "cut"}))
    # The request goes out again: the text since the last response ends.
    tap(_frame({"type": "retry", "restart": True}))
    tap(_frame({"type": "text", "text": "again"}))
    tap(_frame({"type": "tool_result", "tool": "read", "tool_call_id": "a", "result": "ok"}))
    tap({"type": "chat_response", "data": {
        "type": "user_message", "steering": True, "assistant_msg_id": "u_reply",
        "session_id": "s", "msg_id": "steer-1", "content": "also this"}})
    tap(_frame({"type": "web_search", "provider_executed": True}))
    tap(_frame({"type": "tool_result", "tool": "web_search", "tool_call_id": "w",
                "provider_executed": True, "input": {"q": "x"}, "result": "found"}))
    tap(_frame({"type": "text", "text": "done [file: a.txt]"}))
    tap.flush()

    live = next(n for n in store.get_nodes("s") if n.id == "u_reply")
    reopened = _reopened_reply(store)
    assert (reopened.output, json.loads(reopened.metadata["extra"])) == (
        live.output, json.loads(live.metadata["extra"]))
    kinds = [block["type"] for block in json.loads(live.metadata["extra"])["blocks"]]
    assert kinds[:3] == ["thinking", "text", "tool"] and "steering" in kinds


def test_a_reply_cut_off_is_found_by_each_finished_passage(store):
    """A reply that never got its
    closing write (the worker died) must still be found by words that
    arrived in different deltas."""
    tap = _tap(store, lambda _env: None)
    for piece in ("the quar", "terly rep", "ort is ready"):
        tap(_frame({"type": "text", "text": piece}))
    tap(_frame({"type": "tool_use", "tool": "read", "tool_call_id": "a", "input": {}}))

    assert [hit["id"] for hit in store.search_messages("the quarterly report is ready")] == ["u_reply"]
    live = next(n for n in store.get_nodes("s") if n.id == "u_reply")
    reopened = _reopened_reply(store)
    assert (reopened.output, json.loads(reopened.metadata["extra"])) == (
        live.output, json.loads(live.metadata["extra"]))


# ---- the cost of one piece of text -----------------------------------

def _as_reloaded(store):
    """The reply as a store that has only the files reads it."""
    return SessionStore(store.root_path).get_node("s", "u_reply")


def test_a_streamed_piece_writes_the_reply_out_only_when_somebody_reads_it(store, monkeypatch):
    tap = _tap(store, lambda _env: None)
    tap(_frame({"type": "tool_use", "tool": "read", "tool_call_id": "t1", "input": "{}"}))
    tap(_frame({"type": "tool_result", "tool": "read", "tool_call_id": "t1", "result": "r" * 50_000}))
    tap(_frame({"type": "text", "text": "0 "}))
    dumps, sizes = json.dumps, []
    monkeypatch.setattr(json, "dumps", lambda *a, **k: sizes.append(len(text := dumps(*a, **k))) or text)
    for index in range(1, 600):
        tap(_frame({"type": "text", "text": f"{index} "}))
    # A long reply nobody reads is worked out now and then, not for each piece.
    assert sum(size > 50_000 for size in sizes) <= 3
    assert _stored_blocks(store)[-1]["text"] == "".join(f"{index} " for index in range(600))
    assert _stored_text(store) == "".join(f"{index} " for index in range(600))


def test_the_reply_in_memory_is_the_one_in_the_log_after_every_event(store):
    tap = _tap(store, lambda _env: None)
    events = [
        {"type": "text", "text": "a"}, {"type": "text", "text": "b [c"}, {"type": "text", "text": "d]"},
        {"type": "thinking", "text": "hm"}, {"type": "thinking", "text": " so"},
        {"type": "tool_use", "tool": "read", "tool_call_id": "t1", "input": "{}"},
        {"type": "text", "text": "meanwhile"},
        {"type": "tool_result", "tool": "read", "tool_call_id": "t1", "result": "ok"},
        {"type": "text", "text": "x"}, {"type": "text", "text": "y"},
        {"type": "text_end", "citations": [{"url": "u"}]},
        {"type": "retry", "attempt": 2, "reason": "transport", "restart": True},
        {"type": "text", "text": "again"}, {"type": "text", "text": " and more"},
    ]
    for step, event in enumerate(events):
        tap(_frame(event))
        if step % 3 == 2:
            continue  # Several changes are then worked out at once.
        live, stored = store.get_node("s", "u_reply"), _as_reloaded(store)
        assert live.output == stored.output
        assert json.loads(live.metadata["extra"]) == json.loads(stored.metadata["extra"])
        assert json.loads(live.metadata["extra"])["blocks"] == [
            {key: value for key, value in block.items() if value is not None or key == "result"} for block in json.loads(json.dumps(tap.blocks))]


def test_a_piece_of_text_after_a_whole_write_of_the_trace_follows_it(store):
    tap = _tap(store, lambda _env: None)
    tap(_frame({"type": "text", "text": "one"}))
    tap(_frame({"type": "text", "text": " two"}))
    store.update_node("s", "u_reply", metadata={"extra": json.dumps({"blocks": [{"type": "text", "text": "whole"}]})})
    store.update_stream_progress("s", "u_reply", change={"text": [0, " tail"], "stream_seq": 9}, output="whole tail")
    for node in (store.get_node("s", "u_reply"), _as_reloaded(store)):
        assert json.loads(node.metadata["extra"])["blocks"] == [{"type": "text", "text": "whole tail"}]


def test_a_piece_that_could_not_be_written_is_added_once(store, monkeypatch):
    tap = _tap(store, lambda _env: None)
    tap(_frame({"type": "text", "text": "one"}))
    with monkeypatch.context() as full:
        full.setattr(Write, "add_text", lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk")))
        tap(_frame({"type": "text", "text": " two"}))
    tap(_frame({"type": "text", "text": " three"}))
    assert _stored_blocks(store)[-1]["text"] == "one two three"
    assert _as_reloaded(store).output == "one two three"


def test_stream_tap_drawn_indices_and_ids_skip_unshown_encrypted_thinking(store):
    """Empty thinking blocks (encrypted reasoning without summary) are omitted by
    ``project_blocks``. ``stream_tap`` must count drawn blocks so text frames and
    ``text_end`` citations match the projected array instead of shifting onto a
    later tool call."""
    from openprogram.interfaces.server.transcript.blocks import assign_block_ids, project_blocks

    sent = []
    tap = _tap(store, sent.append)
    # Round 1 settles with an encrypted-only empty thinking block before text + tools.
    tap.settle([
        {"type": "thinking", "text": "", "signature": '{"type":"reasoning","encrypted_content":"abc"}'},
        {"type": "text", "text": "first note"},
        {"type": "tool", "tool": "bash", "tool_call_id": "c1", "input": "{}"},
        {"type": "tool", "tool": "read", "tool_call_id": "c2", "input": "{}"},
    ])
    # Round 2 runs provider web searches, then streams text + citations.
    tap(_frame({"type": "tool_use", "tool": "web_search", "tool_call_id": "ws1", "input": "{}", "provider_executed": True}))
    tap(_frame({"type": "tool_result", "tool": "web_search", "tool_call_id": "ws1", "result": "ok", "provider_executed": True}))
    tap(_frame({"type": "tool_use", "tool": "web_search", "tool_call_id": "ws2", "input": "{}", "provider_executed": True}))
    tap(_frame({"type": "tool_result", "tool": "web_search", "tool_call_id": "ws2", "result": "ok", "provider_executed": True}))
    tap(_frame({"type": "text", "text": "verified"}))
    tap(_frame({"type": "text_end", "citations": [{"url": "https://example.invalid/p", "title": "Paper"}]}))

    projected, _, _ = project_blocks("u_reply", tap.blocks)
    assign_block_ids(projected)
    expected_idx = next(i for i, b in enumerate(projected) if b["type"] == "text" and b["text"] == "verified")
    expected_id = projected[expected_idx]["id"]

    text_frame = next(e["data"] for e in sent if e["data"]["event"]["type"] == "text")
    cite_frame = next(e["data"] for e in sent if e["data"]["event"]["type"] == "text_end")
    assert text_frame["item_index"] == expected_idx == 5
    assert text_frame["item_id"] == expected_id == "text:1"
    assert cite_frame["item_id"] == expected_id == "text:1"


def test_block_item_id_ignores_unshown_empty_thinking_between_drawn_blocks():
    from openprogram.interfaces.server.transcript.blocks import assign_block_ids, project_blocks

    blocks = [
        {"type": "thinking", "text": "", "signature": "enc-0"},
        {"type": "text", "text": "a"},
        {"type": "thinking", "text": "", "signature": "enc-1"},
        {"type": "text", "text": "b"},
        {"type": "thinking", "text": "real thought"},
    ]
    projected, _, _ = project_blocks("r", blocks)
    assign_block_ids(projected)
    drawn_ids = [b["id"] for b in projected]
    tap_ids = [block_item_id(blocks, i) for i, b in enumerate(blocks) if b.get("text")]
    assert tap_ids == drawn_ids == ["text:0", "text:0.1", "thinking:0"]
