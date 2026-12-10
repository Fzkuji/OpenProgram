"""Wave 27D Tests: Self-healing loop nudges, multi-round mid-turn compaction & universal text tool-call recovery."""
from __future__ import annotations

import asyncio

from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    EventDone,
    EventStart,
    Model,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.runner import MID_TURN_COMPACT_COOLDOWN_ROUNDS
from openprogram.runtime.agent.loop.text_tool_calls import read_written_calls
from openprogram.runtime.agent.loop.tool_loop_guard import ToolLoopGuard
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig


def _asked(*calls: tuple[str, dict], round_no: int = 0) -> AssistantMessage:
    return AssistantMessage(
        content=[
            ToolCall(id=f"r{round_no}-{i}", name=name, arguments=args)
            for i, (name, args) in enumerate(calls)
        ],
        api="completion",
        provider="fake",
        model="stub",
        stop_reason="toolUse",
        timestamp=1,
    )


def _results(message: AssistantMessage, text: str, *, is_error: bool = False) -> list[ToolResultMessage]:
    return [
        ToolResultMessage(
            tool_call_id=call.id,
            tool_name=call.name,
            content=[TextContent(text=text)],
            is_error=is_error,
            timestamp=1,
        )
        for call in message.content
    ]


def test_tool_loop_guard_mid_streak_and_error_streak_nudges() -> None:
    guard = ToolLoopGuard(repeats=8, warn_after=4, error_streak_warn=4)

    # 1) Exact repeat warning fires ONCE on round 4, resets after progress, hard-stops at round 8 if ignored.
    for r in range(3):
        asked = _asked(("read", {"path": "a.py"}), round_no=r)
        assert guard.observe(asked, _results(asked, "same")) is None
        assert guard.pop_warning() is None

    asked4 = _asked(("read", {"path": "a.py"}), round_no=4)
    assert guard.observe(asked4, _results(asked4, "same")) is None
    warn4 = guard.pop_warning()
    assert warn4 is not None and "Loop warning" in warn4 and "4 times" in warn4
    assert guard.pop_warning() is None

    # Round 5 same again does not re-spam duplicate warning before round 8 hard stop.
    asked5 = _asked(("read", {"path": "a.py"}), round_no=5)
    assert guard.observe(asked5, _results(asked5, "same")) is None
    assert guard.pop_warning() is None

    # Progress resets both hard-stop counter and repeat warning state.
    asked_prog = _asked(("read", {"path": "b.py"}), round_no=6)
    assert guard.observe(asked_prog, _results(asked_prog, "changed")) is None
    assert guard.pop_warning() is None

    # Ignore 8 identical rounds -> hard stop still triggers on round 8.
    for r in range(7):
        a = _asked(("ls", {"path": "."}), round_no=10 + r)
        assert guard.observe(a, _results(a, "dir")) is None
    a8 = _asked(("ls", {"path": "."}), round_no=18)
    stuck = guard.observe(a8, _results(a8, "dir"))
    assert stuck is not None and stuck.rounds == 8

    # 2) Period-2 alternating A-B-A-B emits warning at round 4, hard stop at cycle 4 (round 8).
    guard2 = ToolLoopGuard(repeats=8, warn_after=4)
    for r in range(7):
        call = ("read", {"path": "x"}) if r % 2 == 0 else ("grep", {"q": "y"})
        m = _asked(call, round_no=r)
        assert guard2.observe(m, _results(m, "unchanged")) is None
        w = guard2.pop_warning()
        if r == 3:
            assert w is not None and "alternating" in w
        else:
            assert w is None
    m8 = _asked(("grep", {"q": "y"}), round_no=7)
    assert guard2.observe(m8, _results(m8, "unchanged")) is not None

    # 3) Consecutive all-error streak on same tool with DIFFERENT arguments emits warning once, clears on ok.
    guard3 = ToolLoopGuard(repeats=8, error_streak_warn=4)
    for r in range(3):
        m = _asked(("edit", {"old": f"v{r}"}), round_no=r)
        assert guard3.observe(m, _results(m, f"not found {r}", is_error=True)) is None
        assert guard3.pop_warning() is None
    m4 = _asked(("edit", {"old": "v3"}), round_no=4)
    assert guard3.observe(m4, _results(m4, "not found 3", is_error=True)) is None
    err_warn = guard3.pop_warning()
    assert err_warn is not None and "Repeated failure warning" in err_warn and "edit" in err_warn

    # Successful edit resets error streak; next failure sequence needs 4 rounds again.
    m_ok = _asked(("edit", {"old": "real"}), round_no=5)
    assert guard3.observe(m_ok, _results(m_ok, "edited", is_error=False)) is None
    m_err = _asked(("edit", {"old": "x"}), round_no=6)
    assert guard3.observe(m_err, _results(m_err, "fail", is_error=True)) is None
    assert guard3.pop_warning() is None


def test_agent_loop_self_heals_from_mid_streak_loop_warning() -> None:
    """Stub LLM receives synthetic loop warning on round 4, pivots on round 5, and completes cleanly."""
    seen_notes: list[str] = []
    executed: list[str] = []

    async def execute(call_id, args, _cancel, _on_update):
        executed.append(f"{args['path']}:{call_id}")
        return AgentToolResult(content=[TextContent(text=f"contents:{args['path']}")])

    tool = AgentTool(
        name="read",
        label="read",
        description="read",
        parameters={"type": "object", "properties": {"path": {"type": "string"}}},
        execute=execute,
    )
    req_idx = 0

    def stream_fn(_model, context, _options):
        nonlocal req_idx
        req_idx += 1
        synthetic = [
            m for m in context.messages
            if getattr(m, "role", None) == "user" and getattr(m, "synthetic_note", False)
        ]
        if synthetic and any("Loop warning:" in str(m.content) for m in synthetic):
            seen_notes.append(str(synthetic[-1].content))
            msg = AssistantMessage(
                content=[TextContent(text="Recovered after strategy pivot.")],
                api="completion",
                provider="fake",
                model="stub",
                stop_reason="stop",
                timestamp=1,
            )
        else:
            msg = _asked(("read", {"path": "stuck.py"}), round_no=req_idx)

        async def events():
            yield EventStart(partial=msg)
            yield EventDone(reason=msg.stop_reason, message=msg)

        return events()

    async def _run():
        stream = agent_loop(
            [UserMessage(content="fix it", timestamp=1)],
            AgentContext(tools=[tool], memory_prefetch=""),
            AgentLoopConfig(
                model=Model(
                    id="stub",
                    name="stub",
                    api="completion",
                    provider="fake",
                    base_url="https://example.invalid",
                ),
                convert_to_llm=lambda m: m,
            ),
            stream_fn=stream_fn,
        )
        async for _ in stream:
            pass
        return await stream.result()

    messages = asyncio.run(asyncio.wait_for(_run(), 10))
    assert len(seen_notes) == 1
    assert "Loop warning:" in seen_notes[0]
    assert req_idx == 5
    last = messages[-1]
    assert isinstance(last, AssistantMessage)
    assert last.stop_reason == "stop"


def test_agent_loop_multi_round_mid_turn_compaction_respects_cooldown() -> None:
    """Long turns re-enable durable mid_turn compaction once cooldown rounds elapse."""
    compact_calls: list[tuple[int, str]] = []
    step_idx = 0

    async def execute(_call_id, args, _cancel, _on_update):
        return AgentToolResult(content=[TextContent(text=f"out:{args['n']}")])

    tool = AgentTool(
        name="step",
        label="step",
        description="step",
        parameters={"type": "object", "properties": {"n": {"type": "integer"}}},
        execute=execute,
    )

    total_tool_rounds = MID_TURN_COMPACT_COOLDOWN_ROUNDS + 3  # 9 rounds -> compacts at round 1 & round 8

    async def compact_turn(messages, trigger):
        compact_calls.append((step_idx, trigger))
        return list(messages)

    def stream_fn(_model, _context, _options):
        nonlocal step_idx
        step_idx += 1
        if step_idx <= total_tool_rounds:
            msg = _asked(("step", {"n": step_idx}), round_no=step_idx)
        else:
            msg = AssistantMessage(
                content=[TextContent(text="all done")],
                api="completion",
                provider="fake",
                model="stub",
                stop_reason="stop",
                timestamp=1,
            )

        async def events():
            yield EventStart(partial=msg)
            yield EventDone(reason=msg.stop_reason, message=msg)

        return events()

    async def _run():
        stream = agent_loop(
            [UserMessage(content="long job", timestamp=1)],
            AgentContext(tools=[tool], memory_prefetch=""),
            AgentLoopConfig(
                model=Model(
                    id="stub",
                    name="stub",
                    api="completion",
                    provider="fake",
                    base_url="https://example.invalid",
                ),
                convert_to_llm=lambda m: m,
                compact_turn=compact_turn,
            ),
            stream_fn=stream_fn,
        )
        async for _ in stream:
            pass
        return await stream.result()

    messages = asyncio.run(asyncio.wait_for(_run(), 10))
    assert compact_calls == [(1, "mid_turn"), (1 + MID_TURN_COMPACT_COOLDOWN_ROUNDS + 1, "mid_turn")]
    assert messages[-1].stop_reason == "stop"


def test_text_tool_calls_universal_chat_templates_and_strict_guards() -> None:
    offered = {"bash", "edit", "read"}

    # 1) Anthropic antml: namespace + single-quoted attributes
    antml_text = (
        "Let me inspect.\n"
        "<antml:function_calls>\n"
        '<antml:invoke name=\'bash\'><antml:parameter name=\'command\'>ls -la</antml:parameter></antml:invoke>\n'
        "</antml:function_calls>"
    )
    res_antml = read_written_calls(antml_text, offered)
    assert res_antml is not None
    assert res_antml.before == "Let me inspect."
    assert res_antml.calls == [("bash", {"command": "ls -la"})]

    # 2) Llama 3.3 <function=name>{...}</function>
    llama_text = 'Checking tests.\n<function=bash>{"command": "pytest -q"}</function>'
    res_llama = read_written_calls(llama_text, offered)
    assert res_llama is not None
    assert res_llama.before == "Checking tests."
    assert res_llama.calls == [("bash", {"command": "pytest -q"})]

    # 3) Llama <|python_tag|>{...}
    py_tag = '<|python_tag|>{"name": "read", "parameters": {"path": "a.py"}}<|eom_id|>'
    res_py = read_written_calls(py_tag, offered)
    assert res_py is not None
    assert res_py.calls == [("read", {"path": "a.py"})]

    # 4) <function_call> alias + JSON array batch
    batch_text = (
        '<function_call>[{"name": "read", "arguments": {"path": "a.py"}}, '
        '{"name": "edit", "arguments": {"path": "b.py"}}]</function_call>'
    )
    res_batch = read_written_calls(batch_text, offered)
    assert res_batch is not None
    assert res_batch.calls == [("read", {"path": "a.py"}), ("edit", {"path": "b.py"})]

    # 5) Trailing-comma JSON tolerance preserves commas inside quoted string literals!
    trailing = '<tool_call>{"name": "bash", "arguments": {"command": "echo hi,}",},}</tool_call>'
    res_trailing = read_written_calls(trailing, offered)
    assert res_trailing is not None
    assert res_trailing.calls == [("bash", {"command": "echo hi,}"})]

    # 6) Strict security/false-positive invariants: fenced code, unoffered tool in array, malformed tag -> None
    assert read_written_calls('```xml\n<function=bash>{"command": "ls"}</function>\n```', offered) is None
    assert read_written_calls(
        '<tool_call>[{"name": "read", "arguments": {}}, {"name": "rm_rf", "arguments": {}}]</tool_call>',
        offered,
    ) is None
    assert read_written_calls('<function=bash>{"command": </function>', offered) is None
