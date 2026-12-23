"""Wave 2C unit tests: event-driven steer wakeups, KMP/Z repeated-text guard, multi-period ToolLoopGuard."""
from __future__ import annotations

import asyncio

from openprogram.models.providers.types import (
    AssistantMessage,
    Model,
    TextContent,
    ToolCall,
    ToolResultMessage,
)
from openprogram.runtime.agent.loop.guards import _RepeatedTextGuard
from openprogram.runtime.agent.loop.streaming import _poll_steerable_event, _SteerWake
from openprogram.runtime.agent.loop.tool_loop_guard import ToolLoopGuard
from openprogram.runtime.agent.loop.types import AgentLoopConfig
from openprogram.runtime.execution.run_control import wakeups


def test_poll_steerable_event_wakes_immediately_on_execution_fire():
    polls: list[str] = []
    steer_ready = False

    class _FakeStream:
        closed = False

        async def aclose(self):
            self.closed = True

    async def _slow_stream():
        await asyncio.Future()
        yield "never"

    async def _safe_point(kind, payload):
        polls.append(kind)
        if steer_ready:
            payload["steer_pending"] = True
        return False

    model = Model(
        id="stub",
        name="stub",
        api="openai-completions",
        provider="openai",
        base_url="https://example.invalid",
        context_window=8192,
        max_tokens=1024,
    )
    cfg = AgentLoopConfig(model=model, convert_to_llm=lambda m: m, safe_point_hook=_safe_point)

    async def _run():
        nonlocal steer_ready
        wake = _SteerWake()
        loop = asyncio.get_running_loop()
        handle = wakeups.register_execution("exec-w2c", wake.set, loop=loop)
        stream = _FakeStream()
        it = _slow_stream()

        async def _trigger():
            nonlocal steer_ready
            # Let _poll_steerable_event run initial poll and enter wait
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            steer_ready = True
            wakeups.fire_execution("exec-w2c")

        trigger_task = asyncio.create_task(_trigger())
        try:
            interrupted, event, next_chk, reader_left = await asyncio.wait_for(
                _poll_steerable_event(
                    stream,
                    it,
                    cfg,
                    timeout=5.0,
                    next_steer_check=0.0,
                    steer_wake=wake,
                ),
                timeout=1.0,
            )
            await trigger_task
        finally:
            wakeups.unregister_execution(handle)
        return interrupted, event, next_chk, reader_left

    interrupted, event, _next_chk, _reader_left = asyncio.run(_run())
    assert interrupted is True
    assert event is None
    assert polls == ["provider.poll", "provider.poll"]


def test_a_streamed_event_starts_one_task_and_no_other():
    """The reader of an event is the only task it makes: the wake-up is one
    future for the whole response."""
    async def safe_point(_kind, _payload):
        return False

    async def deltas():
        for number in range(200):
            await asyncio.sleep(0)
            yield number

    model = Model(id="stub", name="stub", api="openai-completions", provider="openai",
                  base_url="https://example.invalid", context_window=8192, max_tokens=1024)
    cfg = AgentLoopConfig(model=model, convert_to_llm=lambda m: m, safe_point_hook=safe_point)

    async def run():
        loop, passes, events = asyncio.get_running_loop(), [0], []
        once = loop._run_once
        loop._run_once = lambda: (passes.__setitem__(0, passes[0] + 1), once())
        stream, wake = deltas(), _SteerWake()
        check = loop.time() + 60
        for _ in range(200):
            interrupted, event, check, _left = await _poll_steerable_event(
                stream, stream, cfg, timeout=None, next_steer_check=check, steer_wake=wake)
            assert not interrupted
            events.append(event)
        return events, passes[0]

    events, passes = asyncio.run(run())
    assert events == list(range(200))
    # The stream's own suspension, and the wait for its reader.
    assert passes <= 3 * 200 + 5


def test_repeated_text_guard_z_algorithm_ascii_and_multibyte():
    guard = _RepeatedTextGuard(
        min_period_chars=32,
        max_period_chars=1024,
        min_total_bytes=2048,
        min_count=8,
        check_bytes=16,
    )
    # Healthy varied text does not trigger
    for i in range(40):
        assert guard.observe(f"Sentence number {i} is completely distinct from previous ones. ") is False

    # ASCII exact periodic suffix (64 chars * 32 = 2048 bytes) triggers cleanly
    unit = "Repeated ASCII block of length 64 chars used to detect stuck!!"  # 62 chars
    unit = unit.ljust(64, "x")
    triggered = False
    for _ in range(34):
        if guard.observe(unit):
            triggered = True
            break
    assert triggered is True

    # Multibyte UTF-8 periodic suffix (32 chars * 3 bytes = 96B -> 22 repeats >= 2048B)
    guard2 = _RepeatedTextGuard(check_bytes=16)
    mb_unit = ("中文重复测试文本片段用来检测循环").ljust(32, "啊")
    assert len(mb_unit) == 32
    triggered_mb = False
    for _ in range(25):
        if guard2.observe(mb_unit):
            triggered_mb = True
            break
    assert triggered_mb is True


def _asked(name: str, args: dict, round_no: int) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolCall(id=f"c-{round_no}", name=name, arguments=args)],
        api="completion",
        provider="fake",
        model="stub",
        stop_reason="toolUse",
        timestamp=round_no,
    )


def _res(msg: AssistantMessage, text: str, *, is_error: bool = False) -> list[ToolResultMessage]:
    c = msg.content[0]
    return [
        ToolResultMessage(
            tool_call_id=c.id,
            tool_name=c.name,
            content=[TextContent(text=text)],
            is_error=is_error,
            timestamp=1,
        )
    ]


def test_tool_loop_guard_detects_alternating_cycles_noise_and_erroring_waits():
    guard = ToolLoopGuard(repeats=8)
    # Period-2 A-B-A-B cycle across 4 cycles (8 rounds) triggers loop detection
    tripped = None
    for i in range(8):
        name, path = ("read", "a.py") if i % 2 == 0 else ("grep", "b.py")
        msg = _asked(name, {"target": path}, i)
        txt = f"2026-12-08T14:00:0{i}.123Z pid={1000 + i} 0xdeadbeef{i:04x} same"
        tripped = guard.observe(msg, _res(msg, txt))
    assert tripped is not None and tripped.rounds == 4

    # Period-3 A-B-C cycle across 3 cycles (9 rounds) triggers loop detection
    guard3 = ToolLoopGuard(repeats=8)
    tripped3 = None
    for i in range(9):
        step = i % 3
        msg = _asked(f"tool_{step}", {"k": step}, i)
        tripped3 = guard3.observe(msg, _res(msg, f"stable {step}"))
    assert tripped3 is not None and tripped3.rounds == 3

    # Non-erroring wait tool resets/stays exempt, whereas repeated erroring wait IS caught
    guard_wait = ToolLoopGuard(repeats=4)
    for i in range(6):
        msg = _asked("wait_for_job", {"id": "j1"}, i)
        assert guard_wait.observe(msg, _res(msg, "still waiting", is_error=False)) is None
    tripped_err = None
    for i in range(4):
        msg = _asked("wait_for_job", {"id": "j1"}, i)
        tripped_err = guard_wait.observe(msg, _res(msg, "connection refused", is_error=True))
    assert tripped_err is not None
