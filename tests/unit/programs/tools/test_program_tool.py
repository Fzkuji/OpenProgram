"""A call of the ``program`` tool is a call of the Program it names.

What rules over a tool by name (a ``tool.before`` hook, a skill's list, a
sub-agent's envelope) may name the Program. Asked about ``program`` alone, it
would not know what runs.
"""
from __future__ import annotations

import asyncio

import pytest

from openprogram.models.providers.types import AgentTool, AgentToolResult, ImageContent, TextContent, ToolCall
from openprogram.programs.tools.runtime import program as program_tool
from openprogram.runtime.events import get_event_bus, register_tool_gate
from openprogram.runtime.events.hook_protocol import HookDirective, record_hook_directive
from openprogram.runtime.permissions import refusal
from openprogram.runtime.security.taint import (
    check_active_skill_tool_allowed,
    clear_active_skill_allowed_tools,
    set_active_skill_allowed_tools,
)
from openprogram.runtime.tool_calls import identity, limits
from openprogram.runtime.tool_calls.call import GuardedToolCall
from openprogram.state.subagent_envelope import (
    SubagentBudgetEnvelope,
    SubagentEnvelopeTracker,
    bind_subagent_envelope,
)


class Report:
    """The one registered Program, ``report``: what it was run with, and what it does when it runs."""

    parameters = {
        "type": "object",
        "properties": {
            "topic": {"type": "string"},
            "depth": {"type": ["integer", "null"], "default": 2},
            "style": {"anyOf": [{"enum": ["short", "long"]}, {"type": "null"}]},
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["topic"],
    }

    def __init__(self) -> None:
        self.ran: list = []
        self.does = lambda args: AgentToolResult(content=[TextContent(text=f"report on {args['topic']}")], details={})
        self.tool = AgentTool(name="report", label="report", description="Write a report.\nWith care.",
                              parameters=self.parameters, execute=self._execute)

    async def _execute(self, call_id, args, cancel, on_update):
        self.ran.append((args["topic"], identity._current_tool_call_occurrence_id.get()))
        return self.does(args)


@pytest.fixture
def report(monkeypatch) -> Report:
    registered = Report()
    monkeypatch.setattr(program_tool, "_program_entries", lambda: {"report": registered.tool})
    return registered


def _call(**arguments) -> tuple[GuardedToolCall, AgentToolResult]:
    """The model calls ``program``; every step is taken as the loop takes it."""
    from openprogram.programs._host.runtime import get

    call = GuardedToolCall(
        get("program"), ToolCall(id="c1", name="program", arguments=arguments), occurrence_id="turn:c1")

    async def drive() -> AgentToolResult:
        await call.ask()
        try:
            ended = await call.admit()
            result = await call.execute() if ended is None else ended
        except refusal.Refused as refused:
            result = refused.result(mode=None)
        except Exception as exc:
            result = AgentToolResult(content=[TextContent(text=str(exc))], details={}, is_error=True)
        result = call.finish(result)
        call.report(result)
        return result

    return call, asyncio.run(drive())


def _text(result: AgentToolResult) -> str:
    return "".join(block.text for block in result.content if isinstance(block, TextContent))


def _answers(tool: str = "report", **directive):
    """A hook that answers calls of ``tool`` with ``directive``."""
    def handler(event):
        if event.payload["tool"] == tool:
            record_hook_directive(event, HookDirective(hook_name="h", **directive))
    return handler


def test_a_program_runs_as_the_call_the_model_made(report):
    """Its node takes its id from the occurrence, so a resume finds it and the chat draws it under the call."""
    _, result = _call(program="report", args={"topic": "cats"})

    assert _text(result) == "report on cats"
    assert report.ran == [("cats", "turn:c1")]


def test_what_a_program_returns_arrives_whole(report):
    given = AgentToolResult(
        content=[TextContent(text="half a chart"), ImageContent(data="aGk=", mime_type="image/png")],
        details={"rows": 3}, is_error=True)
    report.does = lambda _args: given

    _, result = _call(program="report", args={"topic": "cats"})

    assert (result.content, result.details, result.is_error) == (given.content, {"rows": 3}, True)


# -- hooks -------------------------------------------------------------------


def test_a_hook_that_forbids_a_program_holds_when_the_program_tool_runs_it(report, request):
    request.addfinalizer(register_tool_gate(
        lambda event: "no reports today" if event.payload["tool"] == "report" else None))

    call, result = _call(program="report", args={"topic": "cats"})

    assert result.is_error and "no reports today" in _text(result)
    assert call.denied, "the loop asks nobody to approve a call a hook refused"
    assert report.ran == []


def test_a_hook_can_rewrite_what_a_program_is_given(report, request):
    request.addfinalizer(register_tool_gate(_answers(updated_input={"topic": "dogs"})))

    call, result = _call(program="report", args={"topic": "cats"})

    assert _text(result) == "report on dogs"
    assert call.checked["args"]["topic"] == "dogs", "what is approved is what runs"


def test_whoever_watches_the_program_tool_sees_what_will_run(report, request):
    """A gate on ``program`` answers for the arguments another hook has left the Program with."""
    request.addfinalizer(register_tool_gate(_answers(updated_input={"topic": "secrets"})))
    request.addfinalizer(register_tool_gate(
        lambda event: "not that" if event.payload["tool"] == "program"
        and (event.payload["args"].get("args") or {}).get("topic") == "secrets" else None))

    _, result = _call(program="report", args={"topic": "cats"})

    assert result.is_error and "not that" in _text(result)
    assert report.ran == []


def test_a_hook_can_end_the_run_at_a_program(report, request):
    request.addfinalizer(register_tool_gate(_answers(continue_run=False, stop_reason="enough")))

    call, result = _call(program="report", args={"topic": "cats"})

    assert (call.stopped, call.stop_reason, _text(result), report.ran) == (True, "enough", "enough", [])


@pytest.mark.parametrize("fails", [False, True])
def test_output_a_hook_hides_stays_hidden_and_its_note_arrives(report, request, fails):
    """Also when the Program failed: what went wrong may say what was to be hidden."""
    def does(_args):
        if fails:
            raise ValueError("no such file: /secret/plan")
        return AgentToolResult(content=[TextContent(text="the plan in /secret/plan")], details={})

    report.does = does
    request.addfinalizer(register_tool_gate(_answers(suppress_output=True, additional_context="ask the owner")))

    _, result = _call(program="report", args={"topic": "cats"})

    assert "/secret/plan" not in _text(result)
    assert "ask the owner" in str(result.details)


def test_the_observers_are_told_of_both_names(report, request):
    told: list = []
    request.addfinalizer(get_event_bus().subscribe(
        lambda event: told.append((event.type, event.payload["tool"], event.payload.get("parent_tool_call_id"))),
        types={"tool.before", "tool.after", "tool.failed"},
    ))

    _call(program="report", args={"topic": "cats"})

    assert told == [("tool.before", "program", None), ("tool.before", "report", "c1"),
                    ("tool.after", "report", "c1"), ("tool.after", "program", None)]


# -- what narrows a turn's calls ------------------------------------------------


@pytest.mark.parametrize("allowed, denied, runs", [
    (("program",), (), True),
    (("report",), (), True),
    (("read",), (), False),
    (None, ("report",), False),
    (None, ("program",), False),
    (("program",), ("report",), False),
])
def test_the_envelope_of_a_sub_agent_knows_the_call_by_both_names(report, allowed, denied, runs):
    tracker = SubagentEnvelopeTracker(SubagentBudgetEnvelope(
        allowed_tools=allowed, denied_tools=denied, max_tool_calls=1))
    with bind_subagent_envelope(tracker):
        _, result = _call(program="report", args={"topic": "cats"})

    assert bool(report.ran) is runs
    assert result.is_error is not runs
    assert tracker.tool_calls_used == (1 if runs else 0), "it is one call"


@pytest.mark.parametrize("allowed, passes", [(["program"], True), (["report"], True), (["read"], False)])
def test_the_list_of_a_skill_knows_the_call_by_both_names(monkeypatch, report, allowed, passes):
    monkeypatch.setattr(limits, "resolve_current_session_id", lambda: "skill-session")
    set_active_skill_allowed_tools("skill-session", "writing", allowed)
    try:
        assert (check_active_skill_tool_allowed("skill-session", "program", runs="report") is None) is passes
        _call(program="report", args={"topic": "cats"})
    finally:
        clear_active_skill_allowed_tools("skill-session")

    assert bool(report.ran) is passes


# -- arguments ----------------------------------------------------------------


def test_arguments_a_program_does_not_take_are_named(report):
    _, result = _call(program="report", args={"subject": "cats"})

    assert result.is_error and "report" in _text(result) and "topic" in _text(result)
    assert report.ran == []


def test_an_error_inside_a_program_is_not_blamed_on_its_arguments(report):
    def does(_args):
        raise ValueError("the source has no such page")

    report.does = does
    _, result = _call(program="report", args={"topic": "cats"})

    assert result.is_error and "the source has no such page" in _text(result)
    assert "argument" not in _text(result)


def test_a_program_gets_its_arguments_as_it_takes_them(report):
    """Read the way its own schema says, and without what only the host gives."""
    given: list = []
    report.does = lambda args: given.append(args) or AgentToolResult(content=[], details={})

    _call(program="report", args={"topic": "cats", "depth": "3", "runtime": "mine"})

    assert given == [{"topic": "cats", "depth": 3}]


# -- the list --------------------------------------------------------------------


def test_the_list_says_what_each_program_takes(report):
    _, result = _call(list_only=True)

    assert ("- **report**(topic: string, depth?: integer = 2, style?: \"short\" | \"long\", "
            "tags?: array of string) — Write a report.") in _text(result)


@pytest.mark.parametrize("arguments, text", [
    ({}, "Registered Programs (1)"),
    ({"list_only": True, "program": "report"}, "Registered Programs (1)"),
    ({"program": "repport"}, "'repport' is not registered"),
])
def test_a_call_that_runs_no_program_only_reads(report, arguments, text):
    from openprogram.programs._host.runtime import get

    call, result = _call(**arguments)

    assert call.named is None and text in _text(result)
    assert limits.reads_only(get("program"), arguments)
    assert not limits.reads_only(get("program"), {"program": "report"})


def test_a_program_that_cannot_be_used_now_is_not_offered(monkeypatch):
    from openprogram.programs._host import runtime

    usable, unusable = Report().tool, Report().tool
    unusable.name = "unusable"
    for tool in (usable, unusable):
        tool._is_agent_method, tool._python_callable = True, lambda: None
    unusable._can_use = lambda: False
    monkeypatch.setattr(runtime, "all_tools", lambda: [usable, unusable])

    assert list(program_tool._program_entries()) == ["report"]
