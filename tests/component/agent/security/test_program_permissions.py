"""A Program the model calls starts its process only once the owner's policy lets it.

The model calls a Program directly or names it to the ``program`` tool. Both
are held to the same.
"""
from __future__ import annotations

import asyncio

import pytest

from openprogram.models.providers.types import AgentTool, AgentToolResult, Model, TextContent, ToolCall
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.context.session_database import SessionDB
from openprogram.runtime.permissions.approvals import card_text
from openprogram.runtime.permissions.authority import local_owner_authority
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.policy import permission_decision
from openprogram.runtime.tool_calls.call import GuardedToolCall

NAME = "owner_report"


class Turn:
    """One turn's tools as the loop gets them, with a process runner that only counts.

    ``way`` is how the model asks for the Program: ``direct``, or through ``program``.
    """

    def __init__(self, monkeypatch, tmp_path, way: str) -> None:
        from openprogram.programs._host import runtime
        from openprogram.programs.tools.runtime import program
        from openprogram.runtime.conversation import turn_runtime
        from openprogram.runtime.conversation.turn_runtime import loop_runner

        self.way = way
        self.processes: list[dict] = []
        self.asked: list[dict] = []
        self.rules = PermissionRules()
        self.unavailable: dict[str, str] = {}
        self._monkeypatch = monkeypatch
        db = SessionDB(tmp_path / "sessions")
        db.create_session("s", "main")
        monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)

        async def in_this_process(*_args):
            raise AssertionError("a Program of a turn runs in a process of its own")

        tool = AgentTool(name=NAME, label=NAME, description="Write the report.",
                         parameters={"type": "object", "properties": {}}, execute=in_this_process)
        tool._is_agent_method = True
        tool._resumable = True
        tool._source_module = "a mark nobody lists"
        model = Model(id="fake", name="fake", api="openai-completions", provider="openai",
                      base_url="https://example.invalid/v1")
        monkeypatch.setattr(turn_runtime, "_load_agent_profile", lambda *_a: {})
        monkeypatch.setattr(turn_runtime, "_resolve_model", lambda *_a: model)
        monkeypatch.setattr(program, "_program_entries", lambda: {NAME: tool})
        monkeypatch.setattr(loop_runner, "_resolve_tools", lambda *_a, **_k: [tool, runtime.get("program")])
        monkeypatch.setattr(loop_runner, "turn_availability", lambda *_a, **_k: dict(self.unavailable))
        monkeypatch.setattr("openprogram.runtime.context.prompt_assembly.components.build_system_prompt",
                            lambda *_a, **_k: "system")
        monkeypatch.setattr("openprogram.programs.tools.planning.goal.chat.instructions", lambda *_a: "")
        monkeypatch.setattr("openprogram.runtime.permissions.rule.load_merged_rules",
                            lambda *_a, **_k: self.rules)
        monkeypatch.setitem(runtime._unsafe_in_channel, NAME, {"plan"})
        monkeypatch.setattr("openprogram.runtime.conversation.process_runner.run_agent_method_in_subprocess",
                            self._process)

    def _process(self, **call) -> dict:
        self.processes.append(call)
        return {"ok": True, "text": "the report"}

    def request(self, mode: str) -> TurnRequest:
        request = TurnRequest(session_id="s", user_text="go", agent_id="main", source="web",
                              permission_mode=mode, permission_rules=self.rules, **local_owner_authority())
        request._execution_revision_id = "test-revision"
        return request

    def tool(self, mode: str, name: str = NAME) -> AgentTool:
        from openprogram.runtime.conversation.turn_runtime import loop_runner

        tools = loop_runner.resolve_agent_runtime(self.request(mode), assistant_msg_id="reply")[1]
        return next(tool for tool in tools if tool.name == name)

    def call(
        self, mode: str, answer: tuple | None = None, parent: GuardedToolCall | None = None,
    ) -> tuple[AgentToolResult, GuardedToolCall]:
        """Call the Program as the loop does, or as the code of ``parent``; ``answer`` is the owner's, where the mode asks."""
        async def answered(**question):
            assert answer is not None, "nobody was meant to be asked"
            self.asked.append(question)
            return answer

        self._monkeypatch.setattr("openprogram.runtime.permissions.approvals.approval.await_user_approval", answered)
        name, arguments = (NAME, {}) if self.way == "direct" else ("program", {"program": NAME, "args": {}})
        call = GuardedToolCall(self.tool(mode, name), ToolCall(id="call", name=name, arguments=arguments), parent=parent)

        async def run() -> AgentToolResult:
            await call.ask()
            assert await call.admit() is None
            return await call.execute()

        return asyncio.run(run()), call


@pytest.fixture(params=["direct", "program"])
def turn(monkeypatch, tmp_path, request) -> Turn:
    return Turn(monkeypatch, tmp_path, request.param)


@pytest.fixture
def through_program(monkeypatch, tmp_path) -> Turn:
    return Turn(monkeypatch, tmp_path, "program")


def _text(result: AgentToolResult) -> str:
    return "".join(part.text for part in result.content if isinstance(part, TextContent))


def test_an_allowed_program_starts_one_process_and_is_on_record_as_started(turn):
    result, call = turn.call("ask", (True, None, "once"))

    assert _text(result) == "the report"
    assert len(turn.asked) == len(turn.processes) == 1
    assert call.execution.started


def test_a_program_the_owner_declines_starts_no_process(turn):
    result, call = turn.call("ask", (False, None, "once"))

    assert result.is_error and "you declined it" in _text(result) and NAME in _text(result)
    assert turn.processes == []
    assert not call.execution.started


def test_a_deny_rule_holds_for_a_program_in_every_mode(turn):
    turn.rules = PermissionRules(deny=[NAME])

    for mode in ("bypass", "ask", "auto", "acceptEdits"):
        result, _ = turn.call(mode)
        assert result.is_error and "your deny rule" in _text(result), mode
    assert turn.processes == []


def test_plan_mode_holds_back_a_program_marked_unsafe_in_it(turn):
    result, _ = turn.call("plan")

    assert result.is_error and "Plan mode" in _text(result)
    assert turn.processes == []


def test_a_program_the_reviewer_blocks_starts_no_process(turn, monkeypatch, auto_reviews_by_model):
    async def risky(*_args, **_kwargs):
        return True, "risky"

    monkeypatch.setattr("openprogram.runtime.permissions.auto_mode.classifier.auto_classify_tool", risky)
    result, _ = turn.call("auto")

    assert result.details["reason_code"] == "AUTO_CLASSIFIER_DENY"
    assert turn.processes == []


def test_a_program_this_turn_cannot_use_starts_no_process(turn):
    turn.unavailable = {NAME: "no one can answer it here", "program": "no one can answer it here"}
    result, _ = turn.call("bypass")

    assert result.is_error and "no one can answer it here" in _text(result)
    assert turn.processes == []


def test_the_loop_sees_every_mark_of_the_program(turn):
    """The loop, the journal and the catalog read marks off the tool they are given."""
    tool = turn.tool("bypass")

    assert (tool._is_agent_method, tool._resumable, tool._source_module) == (True, True, "a mark nobody lists")


def test_only_a_program_the_model_asks_for_stops_between_its_steps(turn):
    """Code that runs one cannot go on in its middle, so the Program runs to its end and a pause waits."""
    code = GuardedToolCall(None, ToolCall(id="code", name="ptc_execute", arguments={}))

    turn.call("bypass")
    turn.call("bypass", parent=code)

    assert [process["keeps_steps"] for process in turn.processes] == [True, False]


def test_approval_cannot_be_put_inside_the_process(turn):
    """In this order the process would start whatever the approval says."""
    from openprogram.runtime.conversation.turn_runtime.runtime_attach import _wrap_agentic_runtime_block

    approved = turn.tool("ask")
    with pytest.raises(ValueError, match="approval belongs around the process"):
        _wrap_agentic_runtime_block(approved, None, lambda _event: None, "reply")


# -- a call of two names --------------------------------------------------------


@pytest.mark.parametrize("rules, mode, outcome", [
    # A rule that refuses or asks holds whichever name it uses, in any mode.
    ({"deny": ["program"]}, "bypass", "deny"),
    ({"deny": [NAME], "allow": ["program"]}, "bypass", "deny"),
    ({"deny": ["program"], "allow": [NAME]}, "bypass", "deny"),
    ({"deny": [NAME], "ask": ["program"]}, "bypass", "deny"),
    ({"ask": ["program"]}, "bypass", "ask"),
    ({"ask": [NAME], "allow": ["program"]}, "bypass", "ask"),
    ({"ask": ["program"], "allow": [NAME]}, "bypass", "ask"),
    # One that allows needs to name only one of them.
    ({"allow": ["program"]}, "ask", "allow"),
    ({"allow": [NAME]}, "ask", "allow"),
    # With no rule the mode decides, on the Program.
    ({}, "bypass", "allow"),
    ({}, "ask", "ask"),
    ({}, "plan", "deny"),
    ({"allow": ["program"]}, "plan", "deny"),
])
def test_rules_name_the_program_or_the_tool_that_runs_it(through_program, rules, mode, outcome):
    from openprogram.programs._host.runtime import get

    through_program.rules = PermissionRules(**rules)
    decision = permission_decision(get("program"), through_program.request(mode), {"program": NAME, "args": {}})

    assert decision.outcome == outcome


def test_listing_the_programs_asks_nobody(through_program):
    from openprogram.programs._host.runtime import get

    for mode in ("ask", "plan", "auto", "acceptEdits"):
        assert permission_decision(get("program"), through_program.request(mode), {"list_only": True}).outcome == "allow"


def test_the_card_names_the_program_that_will_run(through_program):
    card = through_program.tool("ask", "program")._interaction_manifest("call", {"program": NAME, "args": {"n": 1}})

    assert all(NAME in said for said in card_text.heading(card["request_metadata"]))
    assert card["request_metadata"]["tool"] == "program", "and is answered for the call the model made"
    assert card["request_metadata"]["args"] == {"program": NAME, "args": {"n": 1}}


def test_a_deny_rule_added_while_the_owner_is_asked_holds(through_program):
    """The call was reviewed under the rules of then; a rule that names the Program since is one about this call."""
    tool = through_program.tool("ask", "program")
    arguments = {"program": NAME, "args": {}}
    assert tool._interaction_manifest("call", arguments) is not None
    through_program.rules = PermissionRules(deny=[NAME])

    result = asyncio.run(tool.execute("call", arguments, None, None))

    assert result.is_error and through_program.processes == []
