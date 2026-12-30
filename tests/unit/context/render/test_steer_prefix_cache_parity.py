"""Mid-turn steer prefix-cache parity across live rounds and next-turn DAG renders.

Proves that mid-turn steering produces 0 prefix-cache breaks between the live
post-steer request and the next turn's DAG render on Anthropic and OpenAI
Responses / Codex wires:

1. Steering before any visible text (nothing, start, thinking-only, or dropped
   tool call) never injects a phantom ``_INTERRUPTED`` assistant message into
   the live wire body, and Turn 2's DAG render replays the steer before Round 2's
   reply in byte-identical order.
2. Steering after committed partial text replays ``_INTERRUPTED`` + partial text
   + steer + post-steer reply identically in both live and next-turn DAG renders
   (for both non-durable ordered blocks and durable ``TurnRecord`` rounds).
3. Steering after a completed tool round replays the steer between the tool
   result and the post-steer reply (not shifted after the final assistant text).
"""
from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from openprogram.models.providers.shared.transform_messages import _INTERRUPTED, transform_messages
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventStart,
    EventTextDelta,
    EventTextStart,
    EventThinkingDelta,
    EventThinkingStart,
    EventToolCallDelta,
    EventToolCallStart,
    Model,
    TextContent,
    ThinkingContent,
    ToolCall,
    ToolResultMessage,
    Usage,
    UserMessage,
)
from openprogram.models.usage import prefix_fingerprint
from openprogram.models.usage.context import UsageContext
from openprogram.models.usage.ledger import UsageLedger
from openprogram.runtime.context.session_dag.render import render_dag_messages
from openprogram.state.store.session.nodes import Call, Graph, ROLE_LLM, ROLE_USER
from tests.support.request_bytes import (
    assert_extends,
    call,
    install_bench,
    lookup_tool,
    reply,
    sent,
)

STEER_WIRES = ["anthropic", "responses", "codex"]


@pytest.fixture(autouse=True)
def _no_memory(monkeypatch):
    class Nothing:
        def search(self, query, **_kwargs):
            return ""

    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: Nothing())


def _checks(bench, tmp_path):
    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    lane = UsageContext(session_id="c1", call_kind="chat", agent_id="main")
    return [
        prefix_fingerprint.settle_check(
            prefix_fingerprint.check_request(request, context=lane, ledger=ledger, now=float(n)),
            None,
            ledger=ledger,
        )
        for n, request in enumerate(bench.requests)
    ]


def _run_steered_turn(
    bench,
    *,
    phase: str,
    steer_text: str,
    after_steer: AssistantMessage,
    session_id: str = "c1",
):
    """Run one real turn through ``process_user_turn`` with a mid-stream steer."""
    from openprogram.runtime.agent.turns import request as turn_request
    from openprogram.runtime.conversation import turn_runtime as D

    model = bench.model
    steer_queue: list[dict] = []
    steer_ready = threading.Event()
    steer_flagged = False
    round_num = 0

    async def safe_point(kind, payload):
        nonlocal steer_flagged
        if kind == "provider.poll" and steer_ready.is_set() and not steer_flagged:
            steer_flagged = True
            steer_queue.append({"command_id": "cmd-steer-1", "payload": {"message": steer_text}})
            payload["steer_pending"] = True
        return False

    async def scripted(req_model, context, options):
        nonlocal round_num
        round_num += 1
        bench.contexts.append(
            context.model_copy(update={"messages": list(context.messages), "tools": list(context.tools or [])}),
        )
        bench.requests.append(sent(model, context, options))
        if round_num == 1:
            partial = AssistantMessage.empty(model)
            if phase == "nothing":
                steer_ready.set()
                await asyncio.Event().wait()
            yield EventStart(partial=partial)
            if phase == "start":
                steer_ready.set()
                await asyncio.Event().wait()
            elif phase == "thinking":
                partial = partial.model_copy(update={"content": [ThinkingContent(thinking="")]})
                yield EventThinkingStart(content_index=0, partial=partial)
                partial = partial.model_copy(update={"content": [ThinkingContent(thinking="silent reasoning")]})
                yield EventThinkingDelta(content_index=0, delta="silent reasoning", partial=partial)
                steer_ready.set()
                await asyncio.Event().wait()
            elif phase == "dropped_tool":
                partial = partial.model_copy(
                    update={"content": [ToolCall(id="call_cut|fc_cut", name="lookup", arguments={})]},
                )
                yield EventToolCallStart(content_index=0, partial=partial)
                yield EventToolCallDelta(content_index=0, delta='{"key":', partial=partial)
                steer_ready.set()
                await asyncio.Event().wait()
            elif phase == "text":
                partial = partial.model_copy(update={"content": [TextContent(text="")]})
                yield EventTextStart(content_index=0, partial=partial)
                partial = partial.model_copy(update={"content": [TextContent(text="Working on step 1...")]})
                yield EventTextDelta(content_index=0, delta="Working on step 1...", partial=partial)
                steer_ready.set()
                await asyncio.Event().wait()
            else:
                raise AssertionError(f"unknown phase {phase}")
        else:
            answer = after_steer.model_copy(deep=True)
            answer.timestamp = int(time.time() * 1000)
            yield EventStart(partial=answer)
            yield EventDone(reason=answer.stop_reason, message=answer)

    original = D._run_loop_blocking

    def run(*, req, history, on_event, cancel_event, stream_fn=None, execution_context=None, **extra):
        exec_ctx = {
            **(execution_context or {}),
            "canonical_execution": True,
            "steer_inputs": steer_queue,
            "steer_consumed_ids": set(),
            "safe_point_hook": safe_point,
        }
        return original(
            req=req,
            history=history,
            on_event=on_event,
            cancel_event=cancel_event,
            stream_fn=scripted,
            execution_context=exec_ctx,
            **extra,
        )

    bench.monkeypatch.setattr(D, "_run_loop_blocking", run)
    result = D.process_user_turn(turn_request.TurnRequest(
        session_id=session_id,
        user_text="start task A",
        agent_id="main",
        model_override=f"{model.provider}/{model.id}",
        source="tui",
        authority_tier="owner",
        permission_mode="bypass",
    ))
    assert not result.failed, result.error
    return result


@pytest.mark.parametrize("wire", STEER_WIRES)
@pytest.mark.parametrize("phase", ["nothing", "start", "thinking", "dropped_tool"])
def test_mid_turn_steer_before_text_produces_zero_prefix_breaks(wire, phase, monkeypatch, tmp_path):
    """Live post-steer request has no phantom ``_INTERRUPTED`` message and Turn 2's
    DAG render extends it byte-for-byte with 0 prefix breaks."""
    bench = install_bench(monkeypatch, tmp_path, wire, [lookup_tool()])
    model = bench.model
    post_blocks = [TextContent(text="Switched to task B.")]
    if wire in ("responses", "codex"):
        post_blocks.insert(
            0,
            ThinkingContent(
                thinking="",
                thinking_signature=json.dumps({
                    "type": "reasoning",
                    "summary": [],
                    "encrypted_content": "enc_post_steer_blob",
                }),
            ),
        )
    after_steer = reply(model, *post_blocks)

    _run_steered_turn(bench, phase=phase, steer_text="actually do task B", after_steer=after_steer)
    bench.turn("confirm", reply(model, TextContent(text="confirmed")))

    # Requests: [0]=Round 1 (aborted by steer), [1]=Round 2 (post-steer live), [2]=Turn 2 (DAG render)
    assert len(bench.requests) == 3
    live_post_steer = bench.history(1)
    next_turn = bench.history(2)

    assert _INTERRUPTED not in "\n".join(live_post_steer)
    assert _INTERRUPTED not in "\n".join(next_turn)
    assert_extends(live_post_steer, next_turn)
    assert "\n".join(next_turn).count("actually do task B") == 1
    assert "\n".join(next_turn).index("actually do task B") < "\n".join(next_turn).index("Switched to task B.")

    # Prefix check from Live Round 2 -> Turn 2 reports 0 breaks.
    checks = _checks(bench, tmp_path)
    assert [c.break_cause for c in checks] == [None, None, None]


@pytest.mark.parametrize("wire", STEER_WIRES)
def test_mid_turn_steer_after_partial_text_produces_zero_prefix_breaks(wire, monkeypatch, tmp_path):
    """When partial visible text was streamed before steer, both Live Round 2 and
    Turn 2 replay ``_INTERRUPTED`` + partial text + steer + post-steer reply
    identically with 0 prefix breaks."""
    bench = install_bench(monkeypatch, tmp_path, wire, [lookup_tool()])
    model = bench.model
    after_steer = reply(model, TextContent(text="Switched to task B."))

    _run_steered_turn(bench, phase="text", steer_text="actually do task B", after_steer=after_steer)
    bench.turn("confirm", reply(model, TextContent(text="confirmed")))

    assert len(bench.requests) == 3
    live_post_steer = bench.history(1)
    next_turn = bench.history(2)

    assert _INTERRUPTED in "\n".join(live_post_steer)
    assert "Working on step 1..." in "\n".join(live_post_steer)
    assert_extends(live_post_steer, next_turn)

    joined_next = "\n".join(next_turn)
    assert joined_next.count("actually do task B") == 1
    assert joined_next.index("Working on step 1...") < joined_next.index("actually do task B") < joined_next.index("Switched to task B.")

    checks = _checks(bench, tmp_path)
    assert [c.break_cause for c in checks] == [None, None, None]


@pytest.mark.parametrize("wire", STEER_WIRES)
def test_mid_turn_steer_after_completed_tool_round_preserves_order_and_prefix(wire, monkeypatch, tmp_path):
    """A steer arriving between a completed tool round and Round 2 renders in
    its exact mid-turn position on Turn 2, with 0 prefix breaks."""
    from openprogram.runtime.agent.turns import request as turn_request
    from openprogram.runtime.conversation import turn_runtime as D

    bench = install_bench(monkeypatch, tmp_path, wire, [lookup_tool()])
    model = bench.model
    steer_queue: list[dict] = []
    bench.replies.extend([
        call(model, 1, key="a"),
        reply(model, TextContent(text="Checked b as requested.")),
    ])

    original = D._run_loop_blocking
    inner_stream = bench.stream()
    seen_rounds = 0

    async def stream_with_post_round1_steer(req_model, context, options):
        nonlocal seen_rounds
        seen_rounds += 1
        async for ev in inner_stream(req_model, context, options):
            if seen_rounds == 1 and getattr(ev, "type", None) == "done":
                steer_queue.append({"command_id": "cmd-tool-steer", "payload": {"message": "now check b instead"}})
            yield ev

    def run(*, req, history, on_event, cancel_event, stream_fn=None, execution_context=None, **extra):
        exec_ctx = {
            **(execution_context or {}),
            "canonical_execution": True,
            "steer_inputs": steer_queue,
            "steer_consumed_ids": set(),
        }
        return original(
            req=req,
            history=history,
            on_event=on_event,
            cancel_event=cancel_event,
            stream_fn=stream_with_post_round1_steer,
            execution_context=exec_ctx,
            **extra,
        )

    bench.monkeypatch.setattr(D, "_run_loop_blocking", run)
    result = D.process_user_turn(turn_request.TurnRequest(
        session_id="c1",
        user_text="check a",
        agent_id="main",
        model_override=f"{model.provider}/{model.id}",
        source="tui",
        authority_tier="owner",
        permission_mode="bypass",
    ))
    assert not result.failed, result.error

    bench.turn("thanks", reply(model, TextContent(text="ok")))

    assert len(bench.requests) == 3
    assert_extends(bench.history(1), bench.history(2))
    joined = "\n".join(bench.history(2))
    assert joined.count("now check b instead") == 1
    assert joined.index("value of a is 42") < joined.index("now check b instead") < joined.index("Checked b as requested.")
    assert [c.break_cause for c in _checks(bench, tmp_path)] == [None, None, None]


@pytest.mark.parametrize("wire", STEER_WIRES)
@pytest.mark.parametrize("had_text", [False, True])
def test_durable_turn_record_steered_rounds_match_live_wire(wire, had_text, monkeypatch, tmp_path):
    """Durable ``TurnRecord`` turns with an aborted steered round (empty or partial
    text) replay byte-identically on the next turn's DAG render."""
    from openprogram.runtime.execution.turn_record import TurnRecord
    from openprogram.state.store.session.reading.visibility import render_context
    from openprogram.state.store.session.session_node_writer import SessionNodeWriter
    from tests.support.request_bytes import wire_model

    bench = install_bench(monkeypatch, tmp_path, wire, [lookup_tool()])
    model = wire_model(wire)
    monkeypatch.setattr("openprogram.models.providers.catalog.models.get_model",
                        lambda provider, model_id: model if model_id == model.id else None)
    db = bench.db
    db.create_session("s-dur", "main")
    w = SessionNodeWriter(db, "s-dur")
    w.append(Call(id="u1", role=ROLE_USER, output="start task", predecessor="ROOT"))
    w.append(Call(id="a1", role=ROLE_LLM, name=model.id, output="", predecessor="u1",
                  metadata={"provider": model.provider, "model": model.id, "status": "running"}))

    turn = {"user_message_id": "u1", "assistant_message_id": "a1", "base_history_head_id": "u1", "branch_id": "main"}
    record = TurnRecord("s-dur", "exec-1", sessions=db)

    r1 = AssistantMessage(
        content=[TextContent(text="partial line")] if had_text else [],
        api=model.api,
        provider=model.provider,
        model=model.id,
        usage=Usage(),
        stop_reason="aborted",
        timestamp=1,
    )
    record.record_decision(r1.model_dump(mode="json"), action_id="act-1", turn=turn)

    w_steer = SessionNodeWriter(db, "s-dur", advance_head=False)
    w_steer.append(Call(id="s1", role=ROLE_USER, output="change course", predecessor="u1",
                        metadata={"steering": True, "command_id": "cmd-1"}))
    w_steer.update("a1", predecessor="s1")
    steer_msg = UserMessage(content=[TextContent(text="change course")], timestamp=2)
    record.record_steer("cmd-1", "s1", steer_msg.model_dump(mode="json"), turn=turn)

    r2 = reply(model, TextContent(text="changed course"))
    record.record_decision(r2.model_dump(mode="json"), action_id="act-2", turn=turn)

    # Live Round 2 context vs next-turn DAG render.
    from openprogram.models.providers.types import Context
    live_messages = [UserMessage(content=[TextContent(text="start task")], timestamp=0)]
    if had_text:
        live_messages.append(r1)
    live_messages.append(steer_msg)
    live_wire = sent(model, Context(system_prompt="sys", messages=live_messages)).history_bytes()

    graph = SessionNodeWriter(db, "s-dur").load()
    read_ids = render_context(graph, head_id="a1", frame_entry_seq=-1)
    dag_messages = render_dag_messages(graph, read_ids, reasoning_for=model)
    dag_wire = sent(
        model,
        Context(system_prompt="sys", messages=[*dag_messages, UserMessage(content="next", timestamp=3)]),
    ).history_bytes()

    assert_extends(live_wire, dag_wire)
    if not had_text:
        assert _INTERRUPTED not in "\n".join(dag_wire)
    else:
        assert _INTERRUPTED in "\n".join(dag_wire)


def test_transform_messages_drops_empty_and_thinking_only_aborted_messages():
    model = Model(id="m1", name="m1", api="openai-responses", provider="openai", base_url="https://api.openai.com/v1")
    for stop in ("aborted", "error"):
        for content in ([], [TextContent(text="")], [ThinkingContent(thinking="hidden")]):
            msgs = [
                UserMessage(content="hello", timestamp=1),
                AssistantMessage(content=content, api=model.api, provider=model.provider, model=model.id,
                                 stop_reason=stop, timestamp=2),
                UserMessage(content="steer", timestamp=3),
            ]
            projected = transform_messages(msgs, model)
            assert [m.role for m in projected] == ["user", "user"]
            assert _INTERRUPTED not in str(projected)

    # Substantive partial text or tool call still gets _INTERRUPTED + tool repair.
    substantive = [
        UserMessage(content="hello", timestamp=1),
        AssistantMessage(
            content=[TextContent(text="half"), ToolCall(id="call_1", name="read", arguments={})],
            api=model.api, provider=model.provider, model=model.id, stop_reason="aborted", timestamp=2,
        ),
        UserMessage(content="steer", timestamp=3),
    ]
    projected = transform_messages(substantive, model)
    assert [m.role for m in projected] == ["user", "assistant", "toolResult", "user"]
    assert projected[1].content[0].text == _INTERRUPTED


def test_single_row_render_excludes_steer_not_in_read_ids():
    """Single-row renders (e.g. compaction/view.py token counting) must not
    duplicate a steering node that exists in the graph but is outside ``read_ids``."""
    graph = Graph()
    u1 = graph.add(Call(id="u1", role=ROLE_USER, output="first", predecessor="ROOT"))
    s1 = graph.add(Call(id="s1", role=ROLE_USER, output="steer", predecessor="u1", metadata={"steering": True}))
    a1 = graph.add(Call(
        id="a1", role=ROLE_LLM, output="done", predecessor="s1",
        metadata={
            "extra": json.dumps({
                "blocks": [
                    {"type": "steering", "message_id": s1.id, "text": "steer"},
                    {"type": "text", "text": "done", "round_start": True},
                ],
            }),
        },
    ))
    row_a1 = render_dag_messages(graph, [a1.id])
    assert [m.role for m in row_a1] == ["assistant"]
    full = render_dag_messages(graph, [u1.id, a1.id, s1.id])
    assert [m.role for m in full] == ["user", "user", "assistant"]
    assert full[1].content[0].text == "steer"


def test_parts_of_handles_leading_steering_block_before_round_start():
    """``parts_of`` and ``responses_of(..., include_notes=False)`` preserve
    round markers even when a leading ``steering`` block precedes the first
    ``round_start=True`` block."""
    from openprogram.state.store.session.reading import parts as reading_parts

    node = Call(
        id="a1", role=ROLE_LLM, output="done", predecessor="s1",
        metadata={
            "extra": json.dumps({
                "blocks": [
                    {"type": "steering", "message_id": "s1", "text": "steer first"},
                    {"type": "text", "text": "done", "round_start": True},
                ],
            }),
        },
    )
    parsed = reading_parts.parts_of(node)
    assert [p.type for p in parsed] == ["steer", "text", "round"]
    rounds = reading_parts.responses_of(node, include_notes=False)
    assert rounds is not None
    assert [[p.type for p in rnd] for rnd in rounds] == [["steer", "text"]]


def test_aborted_tool_only_round_stamps_aborted_on_tool_cards():
    """Both ``_append_response_blocks`` (turn_tally) and
    ``TurnState.display_blocks`` (turn_record) stamp ``aborted=True`` on tool
    cards of an aborted round so ordered-blocks replay preserves
    ``stop_reason='aborted'``."""
    from openprogram.runtime.conversation.turn_runtime.turn_tally import _TurnTally, _append_response_blocks
    from openprogram.runtime.execution.turn_record import Decision, TurnState

    model = Model(
        id="claude-sonnet-4-6", name="claude-sonnet-4-6", provider="anthropic",
        api="anthropic-messages", base_url="https://api.anthropic.com",
    )
    aborted_tool_msg = AssistantMessage(
        content=[ToolCall(id="call_ab1", name="lookup", arguments={"q": "x"})],
        api=model.api, provider=model.provider, model=model.id, stop_reason="aborted", timestamp=1,
    )
    tally = _TurnTally()
    ordered_blocks: list[dict] = []
    _append_response_blocks(aborted_tool_msg, tally, ordered_blocks)
    assert len(ordered_blocks) == 1
    assert ordered_blocks[0]["type"] == "tool"
    assert ordered_blocks[0]["aborted"] is True

    state = TurnState(execution_id="ex1", turn={})
    state.decisions.append(Decision(
        action_id="dec1",
        tool_calls=[{"id": "call_ab2", "name": "lookup", "arguments": {"q": "y"}}],
        message={
            "role": "assistant",
            "stop_reason": "aborted",
            "content": [{"type": "toolCall", "id": "call_ab2", "name": "lookup", "arguments": {"q": "y"}}],
        },
        steps={},
    ))
    display = state.display_blocks()
    assert len(display) == 1
    assert display[0]["type"] == "tool"
    assert display[0]["aborted"] is True

    # Replay via render_dag_messages restores stop_reason="aborted".
    from openprogram.state.store.session.nodes import ROLE_CODE

    graph = Graph()
    u1 = graph.add(Call(id="u1", role=ROLE_USER, output="go", predecessor="ROOT"))
    a1 = graph.add(Call(
        id="a1", role=ROLE_LLM, output="", predecessor=u1.id,
        metadata={"extra": json.dumps({"blocks": ordered_blocks})},
    ))
    c1 = graph.add(Call(
        id="c1", role=ROLE_CODE, name="lookup", caller=a1.id,
        input={"q": "x"}, output="interrupted",
        metadata={"tool_call_id": "call_ab1"},
    ))
    rendered = render_dag_messages(graph, [u1.id, a1.id, c1.id])
    assistant_msgs = [m for m in rendered if m.role == "assistant"]
    assert len(assistant_msgs) == 1
    assert assistant_msgs[0].stop_reason == "aborted"
