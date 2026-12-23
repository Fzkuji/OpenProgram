"""Same tool+args failing 3 times in one turn is not executed the 3rd time."""
from __future__ import annotations

import asyncio
import time

import pytest

from openprogram.runtime.agent.loop import _execute_tool_calls
from openprogram.models.providers.types import AgentTool, AgentToolResult
from openprogram.models.providers.types import AssistantMessage, TextContent, ToolCall
from openprogram.models.providers.streams.event_stream import EventStream


def _asst(call_id: str, name: str, args: dict) -> AssistantMessage:
    return AssistantMessage(
        content=[ToolCall(id=call_id, name=name, arguments=args)],
        api="openai-completions",
        provider="openai",
        model="fake",
        stop_reason="toolUse",
        timestamp=int(time.time() * 1000),
    )


async def _run_once(tools, args, repeat_failures, *, call_id="c"):
    ev = EventStream()
    out = await _execute_tool_calls(
        tools, _asst(call_id, "boom", args), None, ev, None, repeat_failures,
    )
    return out["tool_results"][0]


def test_third_identical_failure_is_not_executed():
    hits = {"n": 0}

    async def execute(call_id, args, cancel, on_update):
        hits["n"] += 1
        return AgentToolResult(
            content=[TextContent(text="nope")],
            details={},
            is_error=True,
        )

    tool = AgentTool(
        name="boom",
        description="always fails",
        parameters={"type": "object", "properties": {}},
        label="boom",
        execute=execute,
    )
    failures: dict[str, int] = {}
    args = {"command": "act", "arguments": {}}

    first = asyncio.run(_run_once([tool], args, failures, call_id="1"))
    second = asyncio.run(_run_once([tool], args, failures, call_id="2"))
    third = asyncio.run(_run_once([tool], args, failures, call_id="3"))

    assert hits["n"] == 2
    assert first.is_error and first.content[0].text == "nope"
    assert second.is_error and second.content[0].text == "nope"
    assert third.is_error
    assert "already failed 2 times" in third.content[0].text
    assert "change the approach" in third.content[0].text


def _shell(outcomes, ran):
    """``bash`` that ends as ``outcomes`` says, next to other tools that succeed."""
    left = iter(outcomes)

    async def shell(call_id, args, cancel, on_update):
        ran.append(args["command"])
        ok, text = next(left)
        return AgentToolResult(content=[TextContent(text=text)], details={}, is_error=not ok)

    async def fine(call_id, args, cancel, on_update):
        return AgentToolResult(content=[TextContent(text="done")], details={"remote": True})

    return [
        AgentTool(name="bash", description="shell", parameters={}, label="bash", execute=shell),
        *(AgentTool(name=name, description=name, parameters={}, label=name, execute=fine)
          for name in ("edit", "agent", "web_search")),
    ]


def _play(tools, calls, failures=None, results=None, hook=None):
    failures = {} if failures is None else failures
    results = {} if results is None else results

    async def run():
        answers = []
        for i, (name, args) in enumerate(calls):
            out = await _execute_tool_calls(
                tools, _asst(str(i), name, args), None, EventStream(), None, failures, hook,
                failure_results=results,
            )
            answers.append(out["tool_results"][0])
        return answers

    return asyncio.run(run())


CHECK = ("bash", {"command": "pytest"})
EDIT = ("edit", {"file_path": "a.py"})


def test_a_failing_check_runs_again_after_each_edit():
    ran = []
    tools = _shell([(False, "1 failed"), (False, "1 failed"), (True, "passed")], ran)
    answers = _play(tools, [CHECK, EDIT, CHECK, EDIT, CHECK])
    assert ran == ["pytest"] * 3
    assert answers[-1].is_error is False


def test_a_failing_check_runs_again_after_a_sub_agent_worked():
    ran = []
    tools = _shell([(False, "1 failed"), (False, "1 failed"), (True, "passed")], ran)
    answers = _play(tools, [CHECK, CHECK, ("agent", {"prompt": "fix it"}), CHECK])
    assert ran == ["pytest"] * 3
    assert answers[-1].is_error is False


def test_failures_with_different_results_do_not_add_up():
    ran = []
    tools = _shell([(False, "2 failed"), (False, "1 failed"), (False, "1 failed"), (True, "")], ran)
    answers = _play(tools, [CHECK] * 4)
    assert ran == ["pytest"] * 3
    assert "already failed 2 times" in answers[-1].content[0].text
    assert "Last error:\n1 failed" in answers[-1].content[0].text


def test_the_time_a_command_took_is_not_a_different_result():
    ran = []
    tools = _shell([(False, f"Wall time: 0.{i} seconds\nrefused") for i in range(3)], ran)
    _play(tools, [CHECK] * 3)
    assert ran == ["pytest"] * 2


def test_another_command_counts_as_a_change_even_when_it_fails_but_a_lookup_does_not():
    ran = []
    _play(_shell([(False, "no")] * 4, ran), [CHECK, CHECK, ("bash", {"command": "make"}), CHECK])
    assert ran == ["pytest", "pytest", "make", "pytest"]
    ran = []
    _play(_shell([(False, "no")] * 4, ran), [CHECK, CHECK, ("web_search", {"query": "q"}), CHECK])
    assert ran == ["pytest", "pytest"]


@pytest.mark.parametrize(("annotations", "runs"), [(None, 3), ({"readOnlyHint": False}, 3), ({"readOnlyHint": True}, 2)])
def test_an_mcp_tool_counts_as_a_change_unless_it_is_marked_read_only(annotations, runs):
    async def fine(call_id, args, cancel, on_update):
        return AgentToolResult(content=[TextContent(text="done")])

    ran = []
    mcp = AgentTool(name="mcp__files__save", description="", parameters={}, label="", execute=fine)
    object.__setattr__(mcp, "_mcp_annotations", annotations)
    _play([*_shell([(False, "no")] * 3, ran), mcp], [CHECK, CHECK, (mcp.name, {}), CHECK])
    assert len(ran) == runs


def test_a_result_the_host_blocks_counts_as_a_failure(monkeypatch):
    """The data policy makes an error of what the tool returned as a success."""
    from openprogram.runtime.agent.loop import tool_dispatch

    monkeypatch.setattr(tool_dispatch, "_rewrite_tool_result", lambda _call, result, *_: result if result.is_error else (
        result.model_copy(update={"content": [TextContent(text="blocked")], "is_error": True})))
    ran = []
    answers = _play(_shell([(True, "key")] * 3, ran), [CHECK] * 3)
    assert ran == ["pytest"] * 2
    assert "Last error:\nblocked" in answers[-1].content[0].text


def test_failure_results_travel_with_the_safe_point_and_stay_bounded():
    from openprogram.runtime.execution.admission_input.runtime_contract import MAX_AGENT_REPEAT_FAILURES

    seen = []

    async def hook(kind, payload):
        if kind == "tool.after":
            seen.append((payload["repeat_failures"], payload["failure_results"]))
        return False

    async def execute(call_id, args, cancel, on_update):
        return AgentToolResult(content=[TextContent(text="x" * 5000)], details={}, is_error=True)

    tool = AgentTool(name="boom", description="fails", parameters={}, label="boom", execute=execute)
    _play([tool], [("boom", {"x": i}) for i in range(40)], hook=hook)
    counts, results = seen[-1]
    assert counts.keys() == results.keys() and len(results) == MAX_AGENT_REPEAT_FAILURES
    assert all(len(kept["error"]) < 600 for kept in results.values())


def test_a_count_restored_without_its_result_starts_again():
    from openprogram.runtime.agent.loop.failure_policy import repeat_key

    ran = []
    failures = {repeat_key(*CHECK): 1}
    _play(_shell([(False, "no")] * 3, ran), [CHECK, CHECK, CHECK], failures=failures)
    assert ran == ["pytest"] * 2


def test_changed_args_are_not_tripped():
    hits = {"n": 0}

    async def execute(call_id, args, cancel, on_update):
        hits["n"] += 1
        return AgentToolResult(
            content=[TextContent(text="nope")],
            details={},
            is_error=True,
        )

    tool = AgentTool(
        name="boom",
        description="always fails",
        parameters={"type": "object", "properties": {"x": {"type": "string"}}},
        label="boom",
        execute=execute,
    )
    failures: dict[str, int] = {}
    asyncio.run(_run_once([tool], {"x": "a"}, failures, call_id="1"))
    asyncio.run(_run_once([tool], {"x": "a"}, failures, call_id="2"))
    third = asyncio.run(_run_once([tool], {"x": "b"}, failures, call_id="3"))
    assert hits["n"] == 3
    assert third.content[0].text == "nope"


def test_a_computer_use_wait_lets_a_busy_application_be_asked_again():
    from openprogram.runtime.agent.loop.failure_policy import clear_after_wait, repeat_key

    look = repeat_key("computer_use", {"action": "screenshot", "app": "Notes"})
    other = repeat_key("bash", {"command": "false"})
    failures = {look: 2, other: 2}
    clear_after_wait(failures, "computer_use", {"action": "click"})
    clear_after_wait(failures, "bash", {"action": "wait"})
    assert failures == {look: 2, other: 2}
    clear_after_wait(failures, "computer_use", {"action": "wait", "seconds": 5})
    assert failures == {other: 2}


def test_many_distinct_failures_keep_safe_point_payload_valid():
    from openprogram.runtime.execution.admission_input.runtime_contract import MAX_AGENT_REPEAT_FAILURES

    async def execute(call_id, args, cancel, on_update):
        return AgentToolResult(content=[TextContent(text="failed")], details={}, is_error=True)

    tool = AgentTool(name="boom", description="fails", parameters={}, label="boom", execute=execute)
    failures = {}
    observed = []

    async def safe_point(kind, payload):
        if kind == "tool.after":
            observed.append(dict(payload["repeat_failures"]))
            assert len(payload["repeat_failures"]) <= MAX_AGENT_REPEAT_FAILURES
        return False

    async def run():
        for i in range(40):
            await _execute_tool_calls(
                [tool], _asst(str(i), "boom", {"x": i}), None, EventStream(),
                None, failures, safe_point_hook=safe_point,
            )
    asyncio.run(run())
    assert len(observed) == 40


def test_bash_description_changes_do_not_reset_repeat_detection():
    calls = []

    async def execute(call_id, args, cancel, on_update):
        calls.append(args)
        return AgentToolResult(content=[TextContent(text="denied")], details={}, is_error=True)

    tool = AgentTool(name="bash", description="shell", parameters={}, label="bash", execute=execute)
    failures = {}

    async def run():
        for i in range(3):
            await _execute_tool_calls(
                [tool], _asst(str(i), "bash", {"command": "git status", "description": str(i)}),
                None, EventStream(), None, failures,
            )
    asyncio.run(run())
    assert len(calls) == 2


def test_serial_tool_batch_has_no_parallel_group_and_reused_raw_id_is_qualified():
    async def execute(call_id, args, cancel, on_update):
        return AgentToolResult(content=[TextContent(text=args["value"])], details={})

    tool = AgentTool(
        name="echo",
        description="echo",
        parameters={"type": "object", "properties": {"value": {"type": "string"}}},
        label="echo",
        execute=execute,
    )
    assistant = AssistantMessage(
        content=[
            ToolCall(id="call_1", name="echo", arguments={"value": "a"}),
            ToolCall(id="call_2", name="echo", arguments={"value": "b"}),
        ],
        api="openai-completions", provider="openai", model="fake",
        stop_reason="toolUse", timestamp=int(time.time() * 1000),
    )
    ev = EventStream()

    async def run():
        await _execute_tool_calls(
            [tool], assistant, None, ev, round_id="round-1",
        )
        await _execute_tool_calls(
            [tool],
            _asst("call_1", "echo", {"value": "next"}),
            None,
            ev,
            round_id="round-2",
        )

    asyncio.run(run())
    starts = [item for item in list(ev._queue._queue) if getattr(item, "type", None) == "tool_execution_start"]
    assert len(starts) == 3
    assert all(item.group_id is None for item in starts)
    assert starts[0].occurrence_id != starts[2].occurrence_id
