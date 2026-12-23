"""A turn whose tool rounds keep coming back the same ends with a notice.

Eight rounds in a row of the same calls, arguments and results stop the
turn; a changed result, a wait, or a word from the user starts the count
again.
"""
from __future__ import annotations

import asyncio
import time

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
from openprogram.runtime.agent.loop.tool_loop_guard import TOOL_LOOP_REPEATS, ToolLoopGuard
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig


def _asked(*calls: tuple[str, dict], round_no: int = 0) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolCall(id=f"r{round_no}-{i}", name=name, arguments=args)
                 for i, (name, args) in enumerate(calls)],
        api="completion", provider="fake", model="stub",
        stop_reason="toolUse", timestamp=1,
    )


def _results(message: AssistantMessage, text: str) -> list[ToolResultMessage]:
    return [
        ToolResultMessage(tool_call_id=call.id, tool_name=call.name,
                          content=[TextContent(text=text)], timestamp=1)
        for call in message.content
    ]


def _rounds(guard: ToolLoopGuard, count: int, *, calls=(("read", {"path": "a.py"}),),
            text=lambda n: "same"):
    tripped = None
    for n in range(count):
        asked = _asked(*calls, round_no=n)
        tripped = guard.observe(asked, _results(asked, text(n)))
    return tripped


def test_the_eighth_identical_round_trips_and_not_before():
    guard = ToolLoopGuard()
    assert _rounds(guard, TOOL_LOOP_REPEATS - 1) is None
    asked = _asked(("read", {"path": "a.py"}), round_no=99)
    stuck = guard.observe(asked, _results(asked, "same"))
    assert stuck is not None and stuck.rounds == TOOL_LOOP_REPEATS
    assert 'read {"path": "a.py"}' in stuck.notice()


def test_a_result_that_moves_is_progress():
    guard = ToolLoopGuard()
    assert _rounds(guard, 20, text=lambda n: f"status {n // 3}") is None


def test_argument_order_and_elapsed_time_do_not_tell_rounds_apart():
    guard = ToolLoopGuard()
    for n in range(TOOL_LOOP_REPEATS):
        args = {"a": 1, "b": 2} if n % 2 else {"b": 2, "a": 1}
        asked = _asked(("run", args), round_no=n)
        stuck = guard.observe(asked, _results(asked, f"(elapsed {n}.{n}s)\nok"))
    assert stuck is not None


def test_waits_are_never_a_loop():
    guard = ToolLoopGuard()
    assert _rounds(guard, 20, calls=(("clock__sleep", {"duration_ms": 60000}),)) is None
    assert _rounds(guard, 20, calls=(("waitForCi", {"run": 7}),)) is None
    assert _rounds(guard, 20, calls=(("anything", {"seconds": 30}),)) is None


def test_a_wait_beside_another_call_is_judged_as_usual():
    guard = ToolLoopGuard()
    calls = (("sleep", {"seconds": 5}), ("read", {"path": "a.py"}))
    assert _rounds(guard, TOOL_LOOP_REPEATS, calls=calls) is not None


def test_reset_starts_the_count_again():
    guard = ToolLoopGuard()
    _rounds(guard, TOOL_LOOP_REPEATS - 1)
    guard.reset()
    assert _rounds(guard, TOOL_LOOP_REPEATS - 1) is None


def test_the_agent_loop_ends_the_turn_with_the_notice(monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_TOOL_CACHE", "0")
    executed: list[str] = []

    async def execute(call_id, _args, _cancel, _on_update):
        executed.append(call_id)
        return AgentToolResult(content=[TextContent(text="the same file")])

    tool = AgentTool(name="read", label="read", description="read",
                     parameters={"type": "object"}, execute=execute)
    requests = []

    def stream_fn(_model, _context, _options):
        requests.append(1)
        asked = _asked(("read", {"path": "a.py"}), round_no=len(requests))

        async def events():
            yield EventStart(partial=asked)
            yield EventDone(reason="toolUse", message=asked)

        return events()

    async def run():
        stream = agent_loop(
            [UserMessage(content="inspect", timestamp=1)],
            AgentContext(tools=[tool], memory_prefetch=""),
            AgentLoopConfig(
                model=Model(id="stub", name="stub", api="completion", provider="fake",
                            base_url="https://example.invalid"),
                convert_to_llm=lambda messages: messages,
            ),
            stream_fn=stream_fn,
        )
        async for _ in stream:
            pass
        return await stream.result()

    messages = asyncio.run(asyncio.wait_for(run(), 10))
    assert len(requests) == TOOL_LOOP_REPEATS
    assert len(executed) == TOOL_LOOP_REPEATS
    last = messages[-1]
    assert isinstance(last, AssistantMessage) and last.stop_reason == "error"
    assert "same tool call 8 times" in last.error_message
    assert last.error_retryable is False


def test_capture_processing_cycle_stops_after_release_despite_fresh_paths(monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_TOOL_CACHE", "0")
    requests = []
    completed = []

    async def execute(call_id, args, _cancel, _on_update):
        completed.append(call_id)
        return AgentToolResult(content=[TextContent(text=f"fresh result {call_id}")])

    tools = [AgentTool(name=name, label=name, description=name,
                       parameters={"type": "object"}, execute=execute)
             for name in ("computer_use", "bash")]

    def stream_fn(_model, context, _options):
        requests.append(1)
        n = len(requests)
        assert n < 12
        action = "start_audio_recording" if n % 2 else "stop_audio_recording"
        step = {"action": action} if n % 2 else {"actions": [{"action": f" {action} "}]}
        calls = [("computer_use", {"type": "window", "app": "Browser", **step}),
                 ("bash", {"command": f"process /private/clip-{n}"})]
        asked = _asked(*(calls if n % 2 else calls[::-1]), round_no=n)

        async def events():
            yield EventStart(partial=asked)
            yield EventDone(reason="toolUse", message=asked)
        return events()

    async def run():
        stream = agent_loop(
            [UserMessage(content="test", timestamp=1)],
            AgentContext(tools=tools, memory_prefetch=""),
            AgentLoopConfig(model=Model(id="stub", name="stub", api="completion", provider="fake",
                                        base_url="https://example.invalid"),
                            convert_to_llm=lambda messages: messages),
            stream_fn=stream_fn,
        )
        async for _ in stream:
            pass
        return await stream.result()

    messages = asyncio.run(asyncio.wait_for(run(), 10))
    assert len(requests) == 8 and len(completed) == 16
    assert "recording" in messages[-1].error_message
    assert "/private/" not in messages[-1].error_message


def test_capture_guard_resets_after_user_input_and_ignores_failed_stops():
    guard = ToolLoopGuard()
    for _ in range(2):
        for n in range(4):
            for action in ("start_audio_recording", "stop_audio_recording"):
                asked = _asked(("computer_use", {"app": "Browser", "action": action}))
                result = _results(asked, f"clip {n}")
                if n == 0 and action.startswith("stop"):
                    result[0].is_error = True
                assert guard.observe(asked, result) is None
            assert bool(guard.pop_warning()) == (n == 2)
        guard.reset()


def test_changing_operation_cycle_prompts_one_progress_check_without_blocking():
    guard = ToolLoopGuard()
    warnings = []
    for n in range(24):
        asked = _asked(("computer_use", {"action": "find" if n % 2 else "zoom", "x": n}),
                       ("bash", {"command": f"inspect {n}"}), round_no=n)
        assert guard.observe(asked, _results(asked, f"changed {n}")) is None
        if warning := guard.pop_warning():
            warnings.append(warning)
    assert len(warnings) == 1
    assert "progress" in warnings[0] and "inspect" not in warnings[0]


def test_alternating_capture_sources_are_not_one_recurring_target():
    guard = ToolLoopGuard()
    for n in range(8):
        app = "Music" if n % 2 else "Browser"
        for step in ({"action": "start_audio_recording", "args": {"app": app}},
                     {"actions": [{"action": "stop_audio_recording", "args": {"app": app}}]}):
            asked = _asked(("computer_use", step))
            assert guard.observe(asked, _results(asked, f"changed {n}")) is None


def _loop_with_messages(monkeypatch, *, steering=None, follow_up=None, max_iterations=20, fail=False, hook=None):
    """Run a bounded fake provider through the production agent loop."""
    monkeypatch.setenv("OPENPROGRAM_TOOL_CACHE", "0")
    requests = []
    completed = []

    async def execute(call_id, _args, _cancel, _on_update):
        completed.append(call_id)
        return AgentToolResult(content=[TextContent(text="unchanged")], is_error=fail)

    def stream_fn(_model, _context, _options):
        requests.append(1)
        if (follow_up is not None and len(requests) % 4 == 0) or len(completed) >= 13:
            message = AssistantMessage(
                content=[TextContent(text="done")], api="completion", provider="fake", model="stub",
                stop_reason="stop", timestamp=1,
            )
        else:
            message = _asked(("read", {"path": "same"}), round_no=len(requests))

        async def events():
            yield EventStart(partial=message)
            yield EventDone(reason=message.stop_reason, message=message)

        return events()

    async def steer():
        return steering(len(completed)) if steering else []

    async def follow():
        return follow_up(len(completed)) if follow_up and len(completed) < 13 else []

    async def run():
        tool = AgentTool(name="read", label="read", description="read",
                         parameters={"type": "object"}, execute=execute)
        stream = agent_loop(
            [UserMessage(content="inspect", timestamp=1)],
            AgentContext(tools=[tool], memory_prefetch=""),
            AgentLoopConfig(
                model=Model(id="stub", name="stub", api="completion", provider="fake",
                            base_url="https://example.invalid"),
                convert_to_llm=lambda messages: messages,
                get_steering_messages=steer, get_follow_up_messages=follow,
                max_iterations=max_iterations, safe_point_hook=hook,
            ),
            stream_fn=stream_fn,
        )
        async for _ in stream:
            pass
        return await stream.result()

    messages = asyncio.run(asyncio.wait_for(run(), 10))
    return len(completed), messages[-1]


def test_synthetic_steering_cannot_erase_tool_history(monkeypatch):
    def steering(n):
        return [UserMessage(content="runtime note", timestamp=n, synthetic_note=True)] if 0 < n < 13 else []

    count, last = _loop_with_messages(monkeypatch, steering=steering)
    assert count == TOOL_LOOP_REPEATS
    assert last.stop_reason == "error" and last.error_retryable is False


def test_synthetic_follow_ups_share_history_until_a_user_correction(monkeypatch):
    def follow(n):
        # Only the first follow-up is human. The next notes continue the same work.
        return [UserMessage(content="more", timestamp=n, synthetic_note=(n != 3))]

    count, last = _loop_with_messages(monkeypatch, follow_up=follow)
    assert count == 3 + TOOL_LOOP_REPEATS
    assert last.stop_reason == "error" and last.error_retryable is False


def test_synthetic_follow_up_keeps_failure_results_until_new_user_input(monkeypatch):
    # Three identical failures per provider decision group. A synthetic
    # continuation still sees the earlier failures, a user correction starts over.
    counts = []

    def follow(n):
        counts.append(n)
        if len(counts) == 3:
            return []
        return [UserMessage(content="more", timestamp=n, synthetic_note=len(counts) == 1)]

    checkpoints = []

    async def record(kind, payload):
        if kind == "tool.after":
            failures = payload["repeat_failures"]
            results = payload["failure_results"]
            assert failures.keys() == results.keys()
            assert next(iter(results.values()))["error"] == "unchanged"
            checkpoints.append(next(iter(failures.values())))
        return False

    count, last = _loop_with_messages(monkeypatch, follow_up=follow, fail=True, hook=record)
    assert counts == [2, 2, 4]
    assert checkpoints == [1, 2, 2, 2, 2, 2, 1, 2, 2]
    assert count == 4 and last.stop_reason == "stop"


def test_iteration_rejection_does_not_charge_an_unstarted_turn(monkeypatch):
    import pytest

    from openprogram.state.subagent_envelope import (
        SubagentBudgetEnvelope, SubagentEnvelopeTracker, bind_subagent_envelope,
    )

    tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(max_turns=3))
    with bind_subagent_envelope(tracker), pytest.raises(RuntimeError, match="pending work"):
        _loop_with_messages(monkeypatch, max_iterations=1)
    assert tracker.turns_used == 1


def test_longer_exact_cycle_with_a_repeated_step_stops_without_blocking_batches():
    guard = ToolLoopGuard()
    cycle = ("read", "index", "read", "search")
    for step in range(12):
        asked = _asked((cycle[step % 4], {"target": "same"}), round_no=step)
        stopped = guard.observe(asked, _results(asked, "unchanged"))
        if step < 11:
            assert stopped is None
    assert stopped and stopped.rounds == 3
    guard.reset()
    for step in range(500):
        asked = _asked((cycle[step % 4], {"target": step // 4}), round_no=step)
        assert guard.observe(asked, _results(asked, "processed")) is None


def test_zero_time_polling_cannot_disable_repetition_checks():
    for name in ("sleep", "poll", "inspect"):
        guard = ToolLoopGuard()
        assert _rounds(guard, TOOL_LOOP_REPEATS, calls=((name, {"duration_ms": 0}),)) is not None
