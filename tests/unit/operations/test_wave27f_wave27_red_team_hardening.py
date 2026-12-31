"""Wave 27F Adversarial Red-Team Tests across Waves 27A–27D."""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    EventDone,
    EventError,
    EventStart,
    Model,
    TextContent,
    ToolCall,
    UserMessage,
)
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.text_tool_calls import read_written_calls
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.state.relational import RelationalStore
from tests.unit.state.test_wave27b_relational_ha_retry_and_sqlite_tuning import (
    _FlakySqliteConn,
)


def test_wave27f_a_failed_commit_leaves_the_store_usable() -> None:
    # P1-5: Single-connection SQLite transaction() COMMIT failure rolls back & recovers cleanly.
    raw = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
    raw.row_factory = sqlite3.Row
    flaky = _FlakySqliteConn(raw)
    s_store = RelationalStore(
        conn=flaky, store_name="w27f_commit", sqlite_lock_max_retries=0, sqlite_lock_base_delay_s=0.0
    )
    try:
        s_store.execute("CREATE TABLE t (v TEXT)")
        flaky.fail_rules.append(("COMMIT", sqlite3.OperationalError("commit disk error")))
        with pytest.raises(sqlite3.OperationalError, match="commit disk error"):
            with s_store.transaction():
                s_store.execute("INSERT INTO t (v) VALUES (?)", ("rolled-back",))
        assert s_store._in_tx is False
        assert s_store._tx_depth == 0
        # Store must NOT be wedged inside an open transaction:
        with s_store.transaction():
            s_store.execute("INSERT INTO t (v) VALUES (?)", ("clean-next",))
        assert [r["v"] for r in s_store.fetchall("SELECT v FROM t")] == ["clean-next"]
    finally:
        s_store.close()


# ---------------------------------------------------------------------------
# 3. Text Tool-Calls Security & Runner Overflow/Mid-Turn Cooldown Hardening
# ---------------------------------------------------------------------------


def test_wave27f_text_tool_calls_security_and_runner_overflow_cooldown() -> None:
    offered = {"bash", "read"}

    # P1-7: Inline backticks, unclosed fences, 4-backtick outer fences, and tilde fences MUST return None.
    assert read_written_calls('Explain `<function=bash>{"command": "id"}</function>` inline.', offered) is None
    assert read_written_calls('Quote `<|python_tag|>{"name": "bash", "arguments": {"command": "id"}}`.', offered) is None
    assert read_written_calls('```xml\n<function=bash>{"command": "id"}</function>', offered) is None  # unclosed
    assert (
        read_written_calls(
            '````markdown\n```\nexample\n```\n<function=bash>{"command": "id"}</function>\n````',
            offered,
        )
        is None
    )
    assert read_written_calls('~~~\n<tool_call>{"name": "bash", "arguments": {"command": "id"}}</tool_call>\n~~~', offered) is None

    # Legitimate inline code BEFORE a real tool call still recovers the real call.
    real_after_inline = read_written_calls(
        'Checking `foo.py` now.\n<function=read>{"path": "foo.py"}</function>',
        offered,
    )
    assert real_after_inline is not None and real_after_inline.calls == [("read", {"path": "foo.py"})]

    # P1-8: Unhashable list name, deep RecursionError nesting, NaN/Inf JSON, >32 batch calls -> clean None!
    assert read_written_calls('<tool_call>{"name": ["bash"], "arguments": {}}</tool_call>', offered) is None
    deep = "[" * 1200 + "]" * 1200
    assert read_written_calls(f"<tool_call>{deep}</tool_call>", offered) is None
    assert read_written_calls('<tool_call>{"name": "bash", "arguments": {"x": NaN}}</tool_call>', offered) is None
    too_many = json.dumps([{"name": "read", "arguments": {"path": "a"}} for _ in range(40)])
    assert read_written_calls(f"<tool_call>{too_many}</tool_call>", offered) is None

    # P2-13: Reactive overflow compaction resets mid_turn compaction cooldown so no duplicate mid_turn runs.
    triggers: list[str] = []

    async def execute(_call_id, _args, _cancel, _on_update):
        return AgentToolResult(content=[TextContent(text="ok")])

    tool = AgentTool(
        name="read",
        label="read",
        description="read",
        parameters={"type": "object"},
        execute=execute,
    )
    req_count = 0

    def stream_fn(_model, _ctx, _opts):
        nonlocal req_count
        req_count += 1
        if req_count == 1:
            async def err_ev():
                yield EventError(
                    reason="error",
                    error=AssistantMessage(
                        content=[],
                        api="completion",
                        provider="fake",
                        model="stub",
                        stop_reason="error",
                        error_message="prompt is too long: 210000 tokens > 200000 maximum",
                        timestamp=1,
                    ),
                )

            return err_ev()
        if req_count == 2:
            msg = AssistantMessage(
                content=[ToolCall(id="c1", name="read", arguments={"path": "x"})],
                api="completion",
                provider="fake",
                model="stub",
                stop_reason="toolUse",
                timestamp=1,
            )
        else:
            msg = AssistantMessage(
                content=[TextContent(text="done")],
                api="completion",
                provider="fake",
                model="stub",
                stop_reason="stop",
                timestamp=1,
            )

        async def ok_ev():
            yield EventStart(partial=msg)
            yield EventDone(reason=msg.stop_reason, message=msg)

        return ok_ev()

    async def compact_turn(messages, trigger):
        triggers.append(trigger)
        return list(messages)

    async def _run_loop():
        stream = agent_loop(
            [UserMessage(content="go", timestamp=1)],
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

    msgs = asyncio.run(asyncio.wait_for(_run_loop(), 10))
    assert msgs[-1].stop_reason == "stop"
    assert triggers == ["reactive"]
