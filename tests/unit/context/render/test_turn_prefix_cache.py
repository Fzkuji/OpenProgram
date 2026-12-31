"""A finished turn renders, in the next turn, the way its own requests sent it.

The provider caches a request's prefix. The next turn's first request reuses
it only if every byte before the new user message is what the last request
of the previous turn sent. These tests run real turns (dispatcher, agent
loop, DAG render) with a scripted provider, serialize every request with
the real Codex and Anthropic adapters (``tests/support/request_bytes.py``)
and assert the next turn's request starts with the whole of the previous
turn's last request.

The scenario matrix at the end changes one thing between two turns, as
users and the runtime do. Where the prefix still breaks the case is marked
``xfail`` with the gap it shows; the prompt-cache check
(``models/usage/prefix_fingerprint.py``) must name the part that changed.
"""
from __future__ import annotations

import json

import pytest

from openprogram.models.providers.types import AgentToolResult, TextContent, ToolCall, ToolResultMessage
from openprogram.models.usage import prefix_fingerprint
from openprogram.models.usage.context import UsageContext
from openprogram.models.usage.ledger import UsageLedger
from tests.support.request_bytes import (
    assert_extends,
    call,
    install_bench,
    lookup_tool,
    reply,
    sent,
)

MEMORY = "<memory-context>\nThe user's dog is called Pip.\n</memory-context>"
WIRES = ["codex", "anthropic"]


@pytest.fixture(params=WIRES)
def bench(request, monkeypatch, tmp_path):
    return install_bench(monkeypatch, tmp_path, request.param, [lookup_tool()])


def _calls(bench, *keys, start=1):
    return [call(bench.model, n, key=key) for n, key in enumerate(keys, start)]


def _text(bench, text):
    return reply(bench.model, TextContent(text=text))


def _escaped(text: str) -> str:
    return json.dumps(text)[1:-1]


def _count(history: list[str], text: str) -> int:
    return sum(_escaped(text) in item for item in history)


def _assert_next_turn_extends(bench) -> None:
    last, first_next = bench.history(-2), bench.history(-1)
    assert_extends(last, first_next)
    assert len(first_next) > len(last)


def test_the_next_turn_starts_with_the_previous_turns_last_request(bench):
    bench.turn("look up a, then b", *_calls(bench, "a", "b"), _text(bench, "a and b are 42"))
    bench.turn("now c", *_calls(bench, "c", start=3), _text(bench, "c is 42"))
    bench.turn("thanks", _text(bench, "ok"))
    assert len(bench.requests) == 6
    # Inside a turn every request carries the previous one on; across turns
    # the next turn's first request begins with the previous turn's last.
    for earlier, later in ((0, 1), (1, 2), (3, 4), (2, 3), (4, 5)):
        assert_extends(bench.history(earlier), bench.history(later))
    assert bench.contexts[3].system_prompt == bench.contexts[2].system_prompt
    assert [tool.name for tool in bench.contexts[3].tools] == [tool.name for tool in bench.contexts[2].tools]
    # The calls keep their arguments when replayed.
    replayed = [json.loads(item) for item in bench.history(5)
                if '"function_call"' in item or '"tool_use"' in item]
    arguments = [json.loads(item["arguments"]) if "arguments" in item else item["block"]["input"]
                 for item in replayed]
    assert arguments == [{"key": "a"}, {"key": "b"}, {"key": "c"}]


def test_recalled_memory_stays_on_its_turns_message(bench, monkeypatch):
    class Memory:
        def search(self, query, **_kwargs):
            return MEMORY if "dog" in query else ""

    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: Memory())
    bench.turn("what is my dog called", *_calls(bench, "dog"), _text(bench, "Pip"))
    bench.turn("thanks", _text(bench, "ok"))
    assert _count(bench.history(0), MEMORY) == 1
    _assert_next_turn_extends(bench)
    assert _count(bench.history(-1), MEMORY) == 1


def test_the_permission_note_keeps_its_place_and_goes_once_per_mode(bench, monkeypatch, tmp_path):
    """The note of a mode the owner set is sent once, where it was first told,
    in every later request and turn. At the end of each request instead, it
    was the last message a provider stores a cached prefix to, and the next
    request, without it there, read none of the history from the cache.
    The turn's message is still the person's: recall is searched with their
    words and the memory goes in front of their message."""
    import copy

    import openprogram.runtime.permissions as permissions

    queries, chosen = [], [3, "bypass"]

    class Memory:
        def search(self, query, **_kwargs):
            queries.append(query)
            return MEMORY

    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: Memory())
    real = permissions.current_permission_request

    def set_by_owner(req):
        current = copy.copy(real(req))
        current._permission_version, current.permission_mode = chosen
        return current

    monkeypatch.setattr(permissions, "current_permission_request", set_by_owner)
    bench.turn("what is my dog called", *_calls(bench, "dog"), _text(bench, "Pip"))
    bench.turn("thanks", _text(bench, "ok"))
    chosen[:] = 4, "ask"
    bench.turn("and now", _text(bench, "ok"))
    assert queries[:1] == ["what is my dog called"]
    note, message = "Runtime permission setting", bench.history(0)[-2]
    assert MEMORY.splitlines()[1] in message and note not in message
    assert [_count(bench.history(n), note) for n in range(4)] == [1, 1, 1, 2]
    assert "version 4" in bench.history(3)[-1]
    if bench.requests[0].wire == "anthropic":
        # The breakpoint on the turn's message stays there past the note.
        for request in bench.requests[:2]:
            message = next(m for m in request.body["messages"] if "called Pip" in json.dumps(m))
            assert "cache_control" in message["content"][0]
    for n in range(3):
        assert_extends(bench.history(n), bench.history(n + 1))
    assert [check.break_cause for check in _checks(bench, tmp_path)] == [None] * 4


def test_text_before_a_call_stays_in_its_round(bench):
    """The usual reply shape: a line of text, a call, then the answer."""
    model = bench.model
    bench.turn("look up a and b",
               reply(model, TextContent(text="Let me check."),
                     ToolCall(id="call_1|fc_1", name="lookup", arguments={"key": "a"}), stop="toolUse"),
               reply(model, TextContent(text="Now b."),
                     ToolCall(id="call_2|fc_2", name="lookup", arguments={"key": "b"}), stop="toolUse"),
               _text(bench, "a and b are 42"))
    bench.turn("thanks", _text(bench, "ok"))
    _assert_next_turn_extends(bench)


def test_calls_made_together_render_together(bench):
    """Two calls in one response go back as one response, then both results."""
    model = bench.model
    bench.turn("look up a and b",
               reply(model, ToolCall(id="call_1|fc_1", name="lookup", arguments={"key": "a"}),
                     ToolCall(id="call_2|fc_2", name="lookup", arguments={"key": "b"}), stop="toolUse"),
               reply(model, TextContent(text="Checking c."),
                     ToolCall(id="call_3|fc_3", name="lookup", arguments={"key": "c"}), stop="toolUse"),
               _text(bench, "all 42"))
    bench.turn("thanks", _text(bench, "ok"))
    _assert_next_turn_extends(bench)
    if bench.model.api == "openai-codex":
        kinds = [json.loads(item).get("type") for item in bench.history(-1)]
        assert kinds[1:5] == ["function_call", "function_call", "function_call_output", "function_call_output"]


def test_a_run_note_stays_on_its_turns_message(bench):
    note = "<run-note>Nobody is watching this run.</run-note>"
    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"), run_note=note)
    bench.turn("thanks", _text(bench, "ok"))
    assert _count(bench.history(0), note) == 1
    _assert_next_turn_extends(bench)
    assert _count(bench.history(-1), note) == 1


def test_a_resumed_turn_sends_its_run_note_once(bench):
    """A resumed turn renders its message from the node, which already
    carries the note, so the loop is not given it to add again."""
    from types import SimpleNamespace

    from openprogram.models.providers.types import Context
    from openprogram.runtime.agent.turns import request as agent_turn_request
    from openprogram.runtime.agent.loop.message_context import _inject_memory_prefetch
    from openprogram.runtime.conversation.turn_runtime.loop_runner import _continuation_agent_context

    note = "<run-note>Nobody is watching this run.</run-note>"
    result = bench.turn("look up a", _text(bench, "ok"), run_note=note)
    continuation = SimpleNamespace(
        resolved_snapshot={"system_prompt": "you are helpful", "model": {"id": bench.model.id}},
        user_message_id=result.user_msg_id, prior_messages=lambda: [])
    req = agent_turn_request.TurnRequest(session_id="c1", user_text="look up a", agent_id="main", source="tui",
                                         run_note=note)
    context = _continuation_agent_context(req, continuation, db=bench.db, model=bench.model,
                                          tools=[], runtime_contract=None)
    assert context.run_note is None
    messages = list(context.messages)
    _inject_memory_prefetch(messages, context.run_note or "", "look up a")
    resumed = sent(bench.model, Context(system_prompt="", messages=messages)).history_bytes()
    assert [item for item in resumed if "look up a" in item] == [
        item for item in bench.history(0) if "look up a" in item]


def _four_turns(bench):
    for n in range(4):
        bench.turn(f"look up k{n}", call(bench.model, n, key=f"k{n}"), _text(bench, f"k{n} is 42"))


def test_old_tool_results_are_resent_whole_every_turn(bench):
    """No turn rewrites an older result: each next turn extends the last
    request of the turn before (aging is gone; compaction alone replaces
    old results)."""
    _four_turns(bench)
    for last, first_next in ((1, 2), (3, 4), (5, 6)):
        assert_extends(bench.history(last), bench.history(first_next))
    assert not any("[aged]" in item for item in bench.history(-1))
    assert any("k0 is 42" in item or "value of k0" in item for item in bench.history(-1))


def test_a_message_stored_before_its_turn_keeps_what_was_sent_with_it(bench, monkeypatch):
    """The Worker stores the message, then starts the turn: the memory the
    turn recalled and its run note still go onto that message's node."""
    class Memory:
        def search(self, query, **_kwargs):
            return MEMORY if "dog" in query else ""

    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: Memory())
    note = "<run-note>Nobody is watching this run.</run-note>"
    db = bench.db
    db.create_session("c1", "main", title="t")
    db.append_message("c1", {"id": "u1", "role": "user", "content": "what is my dog called",
                             "timestamp": 1.0, "predecessor": None})
    db.set_head("c1", "u1")
    from openprogram.runtime.conversation.turn_admission.turn_lifecycle import insert_placeholder
    assert insert_placeholder(db, "c1", "u1_reply", "u1", "web")

    bench.turn("what is my dog called", *_calls(bench, "dog"), _text(bench, "Pip"),
               user_msg_id="u1", user_already_persisted=True, run_note=note)
    bench.turn("thanks", _text(bench, "ok"))
    for text in (MEMORY, note):
        assert _count(bench.history(0), text) >= 1
        assert _count(bench.history(-1), text) == 1
    _assert_next_turn_extends(bench)


def test_a_turn_resumed_from_its_record_renders_as_it_was_sent(bench):
    """A resumed turn stores the cards its record gives back. They carry the
    mark where each provider response began, as the live turn's cards do, so
    the next turn renders those responses as they were sent and its first
    request still starts with the last request of the resumed turn."""
    from openprogram.runtime.execution.turn_record import TurnRecord
    from tests.support.turn_records import TURN, conversation

    model = bench.model
    replies = [
        reply(model, TextContent(text="Let me check."),
              ToolCall(id="call_1|fc_1", name="lookup", arguments={"key": "a"}), stop="toolUse"),
        reply(model, TextContent(text="Now b."),
              ToolCall(id="call_2|fc_2", name="lookup", arguments={"key": "b"}), stop="toolUse"),
        reply(model, TextContent(text="a and b are 42")),
    ]
    folder = conversation("c1")
    record = TurnRecord("c1", "run-1", sessions=folder)
    for n, answer in enumerate(replies, 1):
        record.record_decision(answer.model_dump(mode="json"), action_id=f"a{n}", turn=TURN)
        for block in answer.content:
            if isinstance(block, ToolCall):
                record.record_tool_result(block.id, ToolResultMessage(
                    tool_call_id=block.id, tool_name=block.name, timestamp=answer.timestamp,
                    content=[TextContent(text=f"value of {block.arguments['key']} is 42")],
                ).model_dump(mode="json"), is_error=False, outcome="completed", repeat_failures={})
    display = record.state.display_blocks()
    assert [bool(block.get("round_start")) for block in display] == [True, False, True, False, True]

    first = bench.turn("look up a and b", *replies)
    # Store the reply as a turn resumed from this record stores it.
    node = bench.db.get_messages_by_id("c1", [first.assistant_msg_id])[0]
    extra = json.loads(node["extra"]) if isinstance(node.get("extra"), str) else dict(node.get("extra") or {})
    extra["blocks"] = display
    bench.db.merge_node_metadata("c1", first.assistant_msg_id, {"extra": json.dumps(extra)})
    bench.turn("thanks", _text(bench, "ok"))
    _assert_next_turn_extends(bench)


def test_a_conversation_that_crosses_midnight_keeps_its_prefix(bench, monkeypatch):
    """The date rides each turn's message, not the instructions: the next
    day's first request begins with the last request of the day before, and
    the model is told the new date beside the new message."""
    import datetime

    from openprogram.runtime.context.prompt_assembly import components

    day = {"value": datetime.date(2026, 11, 12)}
    monkeypatch.setattr(components, "current_date_note",
                        lambda today=None: day["value"].strftime("Today is %A, %B %d, %Y."))
    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    day["value"] = datetime.date(2026, 11, 13)
    bench.turn("thanks", _text(bench, "ok"))

    assert bench.contexts[-1].system_prompt == bench.contexts[0].system_prompt
    assert "Today is" not in bench.contexts[0].system_prompt
    _assert_next_turn_extends(bench)
    thursday, friday = "Today is Thursday, November 12, 2026.", "Today is Friday, November 13, 2026."
    history = bench.history(-1)
    assert _count(history, thursday) == 1
    assert _escaped(friday) in history[-1] and _escaped(thursday) not in history[-1]


# The scenario matrix -------------------------------------------------------

def _between_turns(monkeypatch, target: str, first, second):
    """Make ``target`` (a dotted attribute) answer ``first`` until
    :func:`_switch` is called, then ``second``."""
    state = {"value": first}
    monkeypatch.setattr(target, lambda *_args, **_kwargs: state["value"])
    return lambda: state.update(value=second)


def _l2_section(monkeypatch, first, second):
    """A browser Page section (L2) that appears on the second turn."""
    from openprogram.runtime.context.prompt_assembly import components

    state = {"value": first}
    monkeypatch.setitem(components._REGISTRY, "L2", [
        *components._REGISTRY["L2"],
        components.ContextComponent("pages", "L2", 50, lambda agent: state["value"])])
    return lambda: state.update(value=second)


def _registered(monkeypatch, name, first, second):
    """Component ``name`` builds ``first`` on the first turn, ``second`` after."""
    from openprogram.runtime.context.prompt_assembly import components

    state = {"value": first}
    layer = next(layer for layer, bucket in components._REGISTRY.items()
                 if any(component.name == name for component in bucket))
    bucket = [components.ContextComponent(c.name, c.layer, c.order, lambda agent: state["value"], c.condition)
              if c.name == name else c for c in components._REGISTRY[layer]]
    monkeypatch.setitem(components._REGISTRY, layer, bucket)
    return lambda: state.update(value=second)


#: name -> (how the change is made, what the check names, the gap it shows or None)
SCENARIOS = {
    "open_work": (lambda mp: _between_turns(
        mp, "openprogram.runtime.conversation.open_work.prompt_block",
        "", "<open_work>Reply to Ann by Friday.</open_work>"),
        None, None),
    # A Goal starts between turns: its note goes beside the message (B1).
    "goal_active": (lambda mp: _between_turns(
        mp, "openprogram.programs.tools.planning.goal.chat.goal_note",
        None, ("<goal>\nAn active Goal: {\"usage\": 20}\n</goal>", {"status": "active"}, True)),
        None, None),
    # Memory is turned off between turns: what an earlier turn recalled stays
    # in its history (B4).
    "memory_off": (lambda mp: _memory_off_between_turns(mp), None, None),
    # Nobody is behind the next turn: the question tool stays, refused (B2).
    "nobody_answers": (lambda mp: _between_turns(
        mp, "openprogram.runtime.permissions.policy.nobody_answers", False, True),
        None, None),
    "rewind": (lambda mp: _between_turns(
        mp, "openprogram.runtime.conversation.rewinds.rewind_marks.take_rewind_note",
        "", "The user rewound the conversation."),
        None, None),
    "browser_page": (lambda mp: _l2_section(mp, "", "<pages>example.com</pages>"),
                     None, None),
    "agents_md_edit": (lambda mp: _between_turns(
        mp, "openprogram.runtime.context.prompt_assembly.agents_md.system_prompt_block",
        "<agents_md>Use tabs.</agents_md>", "<agents_md>Use spaces.</agents_md>"),
        None, None),
    "skill_installed": (lambda mp: _between_turns(
        mp, "openprogram.runtime.context.prompt_assembly.components._build_skills",
        "<skills>pdf</skills>", "<skills>pdf, docx</skills>"),
        None, None),
    "worktree_created": (lambda mp: _between_turns(
        mp, "openprogram.runtime.context.prompt_assembly.components.environment_block",
        "<environment>cwd: /repo</environment>", "<environment>cwd: /repo/.worktrees/a</environment>"),
        None, None),
    "memory_changed": (lambda mp: _registered(
        mp, "memory", "<memory>dog: Pip</memory>", "<memory>dog: Pip; cat: Tom</memory>"),
        None, None),
    # An always loaded MCP server connects: its instructions go beside the message.
    "mcp_server_connected": (lambda mp: _between_turns(
        mp, "openprogram.runtime.context.prompt_assembly.server_instructions.block",
        "", "<mcp_instructions>Ask for the project first.</mcp_instructions>"),
        None, None),
}


def _memory_off_between_turns(monkeypatch):
    class Memory:
        def search(self, query, **_kwargs):
            return MEMORY

    monkeypatch.setattr("openprogram.state.memory.get_backend", lambda: Memory())
    return _between_turns(monkeypatch, "openprogram.state.memory.policy.allowed", True, False)


def _two_turns_with(bench, monkeypatch, tmp_path, change):
    """Two turns with ``change`` made between them; the check of each request."""
    switch = change(monkeypatch)
    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    switch()
    bench.turn("thanks", _text(bench, "ok"))
    return _checks(bench, tmp_path)


@pytest.mark.parametrize("scenario", list(SCENARIOS))
def test_the_check_names_what_changed(bench, monkeypatch, tmp_path, scenario):
    change, cause, _gap = SCENARIOS[scenario]
    checks = _two_turns_with(bench, monkeypatch, tmp_path, change)
    assert [check.break_cause for check in checks[:-1]] == [None] * (len(checks) - 1)
    assert checks[-1].break_cause == cause


@pytest.mark.parametrize("scenario", [
    pytest.param(name, marks=[pytest.mark.xfail(reason=gap, strict=True)] if gap else [])
    for name, (_change, _cause, gap) in SCENARIOS.items()])
def test_one_change_between_two_turns_keeps_the_prefix(bench, monkeypatch, tmp_path, scenario):
    change, _cause, _gap = SCENARIOS[scenario]
    _two_turns_with(bench, monkeypatch, tmp_path, change)
    assert bench.contexts[-1].system_prompt == bench.contexts[0].system_prompt
    _assert_next_turn_extends(bench)


def _checks(bench, tmp_path):
    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    lane = UsageContext(session_id="c1", call_kind="chat", agent_id="main")
    return [prefix_fingerprint.settle_check(
                prefix_fingerprint.check_request(request, context=lane, ledger=ledger, now=float(n)),
                None, ledger=ledger)
            for n, request in enumerate(bench.requests)]


def test_a_source_switch_keeps_the_prefix(bench, tmp_path):
    """The same conversation answered from the TUI, then from the App: the
    channel rules in the environment section change (G5). The prompt is
    kept and the new environment goes beside the App turn's message."""
    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    bench.turn("thanks", _text(bench, "ok"), source="web")
    assert [check.break_cause for check in _checks(bench, tmp_path)] == [None, None, None]
    assert bench.contexts[-1].system_prompt == bench.contexts[0].system_prompt
    assert _escaped('<system-prompt-update section="environment">') in bench.history(-1)[-1]


def test_entering_and_leaving_plan_mode_keeps_the_prefix(bench, tmp_path):
    """The plan-mode instructions go beside the message (B2'): entering plan
    mode sends the full note, leaving it one exit note, and the system
    prompt and tools never change."""
    from openprogram.runtime.conversation.session_settings import plan_mode

    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    bench.turn("plan it", _text(bench, "plan"), permission_mode="plan")
    bench.turn("still planning", _text(bench, "plan"), permission_mode="plan")
    bench.turn("go", _text(bench, "ok"))
    assert [check.break_cause for check in _checks(bench, tmp_path)] == [None] * 5
    assert {context.system_prompt for context in bench.contexts} == {bench.contexts[0].system_prompt}
    assert "<plan-mode>" not in bench.contexts[0].system_prompt
    full = plan_mode.full_text().splitlines()[1]
    assert _escaped(full) in bench.history(2)[-1]
    assert _escaped(full) not in bench.history(3)[-1]
    assert _escaped("Plan mode has ended.") in bench.history(4)[-1]
    assert _count(bench.history(4), full) == 1


def test_a_date_is_sent_once_a_day(bench):
    """Two turns on the same day: only the first carries the date (B3)."""
    from openprogram.runtime.context.prompt_assembly.components import current_date_note

    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    bench.turn("thanks", _text(bench, "ok"))
    _assert_next_turn_extends(bench)
    assert _count(bench.history(-1), current_date_note()) == 1
    assert _escaped(current_date_note()) not in bench.history(-1)[-1]


def test_a_tool_this_turn_cannot_use_stays_listed_and_is_refused(bench, monkeypatch, tmp_path):
    """A question tool with nobody to answer stays in the array (B2): its
    call is refused without asking, and the next turn says once that it can
    be used again."""
    from openprogram.runtime.conversation.turn_runtime import loop_runner
    from tests.support.request_bytes import text_tool

    tools = [lookup_tool(), text_tool("ask_user_question", lambda arguments: "asked")]
    monkeypatch.setattr(loop_runner, "_configure_screen_tool", lambda *_a, **_k: (list(tools), False))
    nobody = {"value": True}
    monkeypatch.setattr("openprogram.runtime.permissions.policy.nobody_answers", lambda req: nobody["value"])
    model = bench.model
    bench.turn("ask me", reply(model, ToolCall(id="call_1|fc_1", name="ask_user_question",
                                               arguments={"key": "q"}), stop="toolUse"),
               _text(bench, "ok"))
    nobody["value"] = False
    bench.turn("thanks", _text(bench, "ok"))
    assert [check.break_cause for check in _checks(bench, tmp_path)] == [None] * 3
    assert [tool.name for tool in bench.contexts[0].tools] == [tool.name for tool in bench.contexts[-1].tools]
    assert _escaped("ask_user_question: nobody is there to answer") in bench.history(0)[-1]
    assert any("TOOL_UNAVAILABLE" in item or "carry on without it" in item for item in bench.history(1))
    assert _escaped("Every listed tool can be used again.") in bench.history(-1)[-1]


def test_an_active_goal_sends_its_full_note_then_short_ones(bench, monkeypatch, tmp_path):
    """A Goal never touches the system prompt (B1): the first Goal turn sends
    the full note, the next one the short note."""
    from openprogram.programs.tools.planning.goal import chat

    goal = {"goal_id": "g1", "revision": 1, "run_id": "r1", "execution_mode": "chat", "status": "active",
            "text": "ship it", "budget": {}, "usage": {"total_tokens": 5}, "last_reason": ""}
    monkeypatch.setattr(chat.goals, "load_goal", lambda _sid: goal)
    monkeypatch.setattr(chat, "todos", lambda *_a: [])
    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    bench.turn("go on", _text(bench, "ok"))
    assert [check.break_cause for check in _checks(bench, tmp_path)] == [None] * 3
    assert "Goal" not in bench.contexts[0].system_prompt
    assert _escaped("An active Goal persists") in bench.history(0)[-1]
    assert _escaped("<goal-reminder>") in bench.history(-1)[-1]
    assert _count(bench.history(-1), "An active Goal persists") == 1


def test_a_tool_added_between_turns_is_named(bench, monkeypatch, tmp_path):
    """A browser Page opened between turns adds its tool (G3): the tools
    come first in the prompt, so the whole request after them is re-read."""
    from openprogram.runtime.conversation.turn_runtime import loop_runner
    from tests.support.request_bytes import text_tool

    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    tools = [lookup_tool(), text_tool("computer_use", lambda arguments: "done")]
    monkeypatch.setattr(loop_runner, "_configure_screen_tool", lambda *_a, **_k: (tools, True))
    bench.turn("open the page", _text(bench, "ok"))
    assert _checks(bench, tmp_path)[-1].break_cause == "tools:computer_use"


def test_a_restart_between_turns_is_not_a_break(bench, monkeypatch, tmp_path):
    """After a Worker restart the prompt a turn sends again (kept, or from a
    saved contract) is no longer known as composed, so it is not cut into
    sections; the same bytes still match the baseline written before."""
    from openprogram.runtime.context.prompt_assembly import components

    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    sent_before = len(bench.requests)
    bench.turn("thanks", _text(bench, "ok"))
    lane = UsageContext(session_id="c1", call_kind="chat", agent_id="main")

    def checked(requests, ledger, start):
        return [prefix_fingerprint.settle_check(
                    prefix_fingerprint.check_request(request, context=lane, ledger=ledger, now=float(n)),
                    None, ledger=ledger)
                for n, request in enumerate(requests, start)]

    checked(bench.requests[:sent_before], UsageLedger(db_path=tmp_path / "usage.db"), 0)
    monkeypatch.setattr(components, "_RECENT_PARTS", {})
    monkeypatch.setattr(components, "_RECENT_SECTIONS", {})
    after = checked(bench.requests[sent_before:], UsageLedger(db_path=tmp_path / "usage.db"), sent_before)
    assert [check.break_cause for check in after] == [None] * len(after)


# Notes beside the message ----------------------------------------------------

def test_a_changed_section_is_sent_once_beside_its_turns_message(bench, monkeypatch):
    """open_work changes between turns: the prompt is kept, its whole new
    text goes beside the next message, and later turns render that note on
    the message it was sent with and send no other."""
    switch = _between_turns(monkeypatch, "openprogram.runtime.conversation.open_work.prompt_block",
                            "", "<open_work>Reply to Ann by Friday.</open_work>")
    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    switch()
    bench.turn("thanks", _text(bench, "ok"))
    bench.turn("and now?", _text(bench, "ok"))

    assert bench.contexts[-1].system_prompt == bench.contexts[0].system_prompt
    _assert_next_turn_extends(bench)
    assert _count(bench.history(-1), "Reply to Ann by Friday.") == 1
    assert _escaped("Reply to Ann by Friday.") not in bench.history(-1)[-1]


def test_a_shell_change_is_announced_once_across_a_restart(bench, monkeypatch):
    """The shell the conversation was told about stays in its prompt. A new
    shell (Git installed, the sandbox turned on) after a Worker restart is
    told once, beside the next message, as the whole environment section."""
    from openprogram.runtime.context.prompt_assembly import components, environment

    shell = {"value": " · Shell: bash (/bin/bash)"}
    monkeypatch.setattr(environment, "_command_shell_note", lambda env: shell["value"])
    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    monkeypatch.setattr(components, "_RECENT_PARTS", {})
    monkeypatch.setattr(components, "_RECENT_SECTIONS", {})
    shell["value"] = " · Shell: Windows PowerShell 5.1 (powershell.exe)"
    bench.turn("thanks", _text(bench, "ok"))
    bench.turn("and now?", _text(bench, "ok"))

    assert bench.contexts[-1].system_prompt == bench.contexts[0].system_prompt
    assert "bash (/bin/bash)" in bench.contexts[0].system_prompt
    _assert_next_turn_extends(bench)
    assert _count(bench.history(-1), "Windows PowerShell 5.1 (powershell.exe)") == 1


def test_a_rewind_note_stays_on_a_message_that_is_sent_again(bench, monkeypatch):
    """The rewind note is taken onto the turn's message when it is stored,
    not when a request is built: a turn that fails after that and is sent
    again with the same message still tells the model."""
    from openprogram.runtime.conversation.rewinds import rewind_marks

    note = {"value": "The user rewound the conversation."}

    def take(_session_id):
        text, note["value"] = note["value"], ""
        return text

    monkeypatch.setattr(rewind_marks, "take_rewind_note", take)
    first = bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    assert _escaped("The user rewound the conversation.") in bench.history(0)[-1]
    # The same message is sent again (a retry after a failure).
    bench.turn("look up a", _text(bench, "42"), user_msg_id=first.user_msg_id,
               user_already_persisted=True)
    assert _escaped("The user rewound the conversation.") in bench.history(-1)[-1]


def test_a_check_in_does_not_write_the_conversations_prompt(bench, monkeypatch):
    """Only the conversation's own turn records its branch's prompt; another
    turn on the conversation (a background check-in) builds its own."""
    from openprogram.runtime.context.prompt_assembly.system_prompt_node import NODE_NAME, _name_of

    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    switch = _between_turns(monkeypatch, "openprogram.runtime.conversation.open_work.prompt_block",
                            "", "<open_work>Reply to Ann by Friday.</open_work>")
    switch()
    bench.turn("check in", _text(bench, "ok"), background=True)
    recorded = [node for node in bench.db.get_nodes("c1") if _name_of(node) == NODE_NAME]
    assert len(recorded) == 1
    assert "Reply to Ann" in bench.contexts[-1].system_prompt


def test_system_and_tools_bytes_never_change_on_one_model(bench, monkeypatch):
    """Anthropic's preserved-thinking models refuse a request whose system
    prompt was rebuilt (``system_rerendered``) or whose tools changed
    (``tool_set_changed``): across plan mode in and out, a Goal starting, a
    turn nobody answers and memory turned off, every request on one model
    sends the same system and tools bytes."""
    from openprogram.programs.tools.planning.goal import chat

    goal = {"value": None}
    monkeypatch.setattr(chat.goals, "load_goal", lambda _sid: goal["value"])
    monkeypatch.setattr(chat, "todos", lambda *_a: [])
    nobody = {"value": False}
    monkeypatch.setattr("openprogram.runtime.permissions.policy.nobody_answers", lambda req: nobody["value"])
    bench.turn("look up a", *_calls(bench, "a"), _text(bench, "42"))
    bench.turn("plan it", _text(bench, "plan"), permission_mode="plan")
    goal["value"] = {"goal_id": "g1", "revision": 1, "run_id": "r1", "execution_mode": "chat",
                     "status": "active", "text": "ship it", "budget": {}, "usage": {}, "last_reason": ""}
    bench.turn("work on the goal", _text(bench, "ok"))
    nobody["value"] = True
    bench.turn("scheduled", _text(bench, "ok"))
    monkeypatch.setattr("openprogram.state.memory.policy.allowed", lambda **_k: False)
    bench.turn("thanks", _text(bench, "ok"))

    def fixed(request):
        return [unit.text for unit in request.units() if unit.label.split(":")[0] in ("system", "tools")]

    assert all(fixed(request) == fixed(bench.requests[0]) for request in bench.requests)


def test_a_forked_sub_agent_shares_its_callers_cached_prefix(bench, tmp_path):
    """``agent(start_from="fork")`` starts a sub-agent from the caller's node
    on the caller's own Agent. Its first request must extend the caller's
    last one: same settings, tools and system bytes, then the caller's
    history up to the fork point, so the provider's cached prefix is reused
    (Claude Code's fork reuses the exact rendered bytes the same way)."""
    first = bench.turn("look up a, then b", *_calls(bench, "a", "b"), _text(bench, "a and b are 42"))
    caller_last = len(bench.requests) - 1
    bench.turn("check a again in a fork", *_calls(bench, "a", start=3), _text(bench, "still 42"),
               source="agent_spawn", branch_from=first.assistant_msg_id, advance_head=False)
    caller = prefix_fingerprint.fingerprint(bench.requests[caller_last])
    fork = prefix_fingerprint.fingerprint(bench.requests[caller_last + 1])
    assert prefix_fingerprint.first_break(caller, fork) == (None, None)
    shared = len(caller["units"])
    assert [unit[0] for unit in fork["units"][:shared]] == [unit[0] for unit in caller["units"]]
    assert len(fork["units"]) > shared
    assert fork["settings"] == caller["settings"]
    # The check on the fork's own lane, seeded from the caller's, finds no break.
    ledger = UsageLedger(db_path=tmp_path / "usage.db")
    lane = UsageContext(session_id="c1", call_kind="chat", agent_id="main")
    checks = [prefix_fingerprint.settle_check(
                  prefix_fingerprint.check_request(request, context=lane, ledger=ledger, now=float(n)),
                  None, ledger=ledger)
              for n, request in enumerate(bench.requests[:caller_last + 2])]
    assert checks[-1].break_cause is None


@pytest.mark.parametrize("receipt", [{}, {"tool_call_id": "other"}])
def test_a_replayed_tool_receipt_must_identify_the_same_call(receipt):
    from openprogram.runtime.execution.turn_record import TurnRecord
    from tests.support.turn_records import TURN, conversation

    record = TurnRecord("c1", "run-1", sessions=conversation("c1"))
    call_block = ToolCall(id="requested", name="lookup", arguments={"key": "a"})
    record.record_decision({"content": [call_block.model_dump(mode="json")]}, action_id="a1", turn=TURN)
    position = record.position
    with pytest.raises(ValueError, match="tool receipt does not match the call"):
        record.record_tool_result("requested", {**receipt, "content": []}, is_error=False, outcome="completed", repeat_failures={})
    assert record.position == position and record.state.tool_results() == []


# Mid-turn synthetic runtime notes --------------------------------------------


def test_a_quiet_turn_progress_note_keeps_the_prefix_across_turns(bench, tmp_path):
    """After ``QUIET_ROUNDS`` tool-only rounds, the loop appends ``progress_note.NOTE``
    into the turn's context. Recording it as an unshown note lets the next turn
    replay the exact cached prefix without showing the note in the UI."""
    from openprogram.interfaces.server.transcript.blocks import project_blocks
    from openprogram.runtime.agent.loop.progress_note import NOTE, QUIET_ROUNDS
    from openprogram.state.messages.reply_text import reply_text
    from openprogram.state.store.session.reading.parts import blocks_of

    quiet_calls = _calls(bench, *(f"k{n}" for n in range(QUIET_ROUNDS + 1)))
    first = bench.turn("inspect everything", *quiet_calls, _text(bench, "All checked."))
    bench.turn("follow up", _text(bench, "ok"))

    assert _count(bench.history(QUIET_ROUNDS - 1), NOTE) == 0
    assert _count(bench.history(QUIET_ROUNDS), NOTE) == 1
    assert _count(bench.history(-1), NOTE) == 1
    _assert_next_turn_extends(bench)
    assert [check.break_cause for check in _checks(bench, tmp_path)] == [None] * len(bench.requests)

    # Unshown everywhere users or clients read the reply.
    assert NOTE not in first.final_text
    assert all("runtime_notes" not in block and block.get("type") != "note" for block in first.blocks)
    node = bench.db.get_node("c1", first.assistant_msg_id)
    assert NOTE not in (node.output or "")
    stored_blocks = blocks_of(node)
    assert all("runtime_notes" not in block and block.get("type") != "note" for block in stored_blocks)
    assert NOTE not in reply_text(stored_blocks)
    drawn, _tools, _thinking = project_blocks(first.assistant_msg_id, stored_blocks)
    assert all(NOTE not in (b.get("text") or "") for b in drawn)


def test_a_tool_loop_warning_keeps_the_prefix_across_turns(bench, tmp_path):
    """A mid-turn tool-loop warning stays in the replayed prefix of Turn 2 so
    the provider cache stays hot, while staying hidden from user-facing blocks."""
    from openprogram.runtime.agent.loop.tool_loop_guard import ToolLoopGuard

    warn_at = ToolLoopGuard()._warn_after
    repeated = [call(bench.model, n, key="same") for n in range(1, warn_at + 1)]
    pivot = call(bench.model, warn_at + 1, key="other")
    first = bench.turn("check same", *repeated, pivot, _text(bench, "Switched to other."))
    bench.turn("thanks", _text(bench, "ok"))

    assert _count(bench.history(-2), "Loop warning:") == 1
    assert _count(bench.history(-1), "Loop warning:") == 1
    _assert_next_turn_extends(bench)
    assert [check.break_cause for check in _checks(bench, tmp_path)] == [None] * len(bench.requests)
    assert "Loop warning:" not in first.final_text


def test_a_length_continuation_note_keeps_the_prefix_across_turns(bench, tmp_path):
    """An automatic continuation note after ``stop_reason='length'`` is replayed
    in Turn 2 at the same position without appearing in the reply text."""
    first = bench.turn(
        "write a long answer",
        reply(bench.model, TextContent(text="First half "), stop="length"),
        _text(bench, "second half."),
    )
    bench.turn("continue", _text(bench, "ok"))

    continuation = "Continue from the completed work"
    assert _count(bench.history(1), continuation) == 1
    assert _count(bench.history(2), continuation) == 1
    _assert_next_turn_extends(bench)
    assert [check.break_cause for check in _checks(bench, tmp_path)] == [None] * len(bench.requests)
    assert continuation not in first.final_text


def test_durable_turn_record_runtime_note_replays_in_render_and_resume(bench):
    """Durable turns write unshown ``note`` parts via ``TurnRecord.record_note``.
    Resumed continuations and next-turn DAG renders replay them in wire order
    while ``blocks_of``, ``growth``, and ``reply_text`` hide them."""
    from types import SimpleNamespace

    from openprogram.runtime.agent.loop.progress_note import NOTE
    from openprogram.runtime.conversation.checkpoint import AgentContinuation
    from openprogram.runtime.conversation.turn_runtime.call_records import record_call
    from openprogram.runtime.context.session_dag.render import render_dag_messages
    from openprogram.runtime.execution.turn_record import TurnRecord, load_turn
    from openprogram.state.messages.reply_text import reply_text
    from openprogram.state.store.session.reading.growth import UNSHOWN
    from openprogram.state.store.session.reading.parts import blocks_of, responses_of
    from tests.support.turn_records import TURN, conversation

    model = bench.model
    sessions = conversation("c1")
    record = TurnRecord("c1", "run-1", sessions=sessions)
    req = SimpleNamespace(session_id="c1", agent_id="main", source="web", user_msg_id=TURN["user_message_id"])

    r1 = reply(model, ToolCall(id="call_1|fc_1", name="lookup", arguments={"key": "a"}), stop="toolUse")
    r2 = reply(model, TextContent(text="Checking b."),
               ToolCall(id="call_2|fc_2", name="lookup", arguments={"key": "b"}), stop="toolUse")
    r3 = _text(bench, "All done.")

    def _finish_call(call_id: str, key: str) -> None:
        sent_args = json.dumps({"key": key})
        result_text = f"value of {key} is 42"
        node_id = record.call_id(call_id)
        record.record_tool_result(
            call_id,
            ToolResultMessage(
                tool_call_id=call_id, tool_name="lookup", timestamp=0,
                content=[TextContent(text=result_text)],
            ).model_dump(mode="json"),
            is_error=False, outcome="completed", repeat_failures={},
            write_call=lambda: record_call(
                sessions, req, TURN["assistant_message_id"], call_id,
                name="lookup", sent=sent_args, result=result_text, programs={},
                is_error=False, outcome="completed", node_id=node_id, made=sent_args,
            ),
        )

    record.record_note("mode is bypass", turn=TURN)  # before the first response, as the permission mode is
    record.record_decision(r1.model_dump(mode="json"), action_id="a1", turn=TURN)
    _finish_call("call_1|fc_1", "a")
    record.record_note(NOTE, turn=TURN)
    record.record_decision(r2.model_dump(mode="json"), action_id="a2", turn=TURN)
    _finish_call("call_2|fc_2", "b")
    record.record_decision(r3.model_dump(mode="json"), action_id="a3", turn=TURN)

    # 1. Reload via TurnRecord / AgentContinuation (resume path).
    loaded = load_turn("c1", record.place(), sessions=sessions)
    assert loaded.decisions[0].notes_after == [NOTE]
    cont = AgentContinuation(
        checkpoint=None, request=None, state=loaded, place=record.place(),
        user_message_id=TURN["user_message_id"], assistant_message_id=TURN["assistant_message_id"],
        assistant_message=r3, tool_results=(), resolved_snapshot={}, display=(),
    )
    prior = cont.prior_messages()
    assert [getattr(m, "role", None) for m in prior] == [
        "user", "assistant", "toolResult", "user", "assistant", "toolResult",
    ]
    assert prior[0].content == "mode is bypass" and prior[0].synthetic_note is True
    assert prior[3].content == NOTE and prior[3].synthetic_note is True

    # 2. Unshown in UI / blocks_of / growth / reply_text; present in responses_of(include_notes=True).
    assert "note" in UNSHOWN
    reply_node = sessions.get_node("c1", TURN["assistant_message_id"])
    assert all(b.get("type") != "note" and "runtime_notes" not in b for b in blocks_of(reply_node))
    assert NOTE not in reply_text(blocks_of(reply_node))
    assert all(part.type != "note" for response in (responses_of(reply_node) or []) for part in response)
    with_notes = responses_of(reply_node, include_notes=True)
    assert with_notes is not None
    assert [[part.type for part in response] for response in with_notes] == [
        ["note", "call"], ["note", "text", "call"], ["text"],
    ]

    # 3. DAG render replays the exact synthetic UserMessage between Round 1's tool result and Round 2.
    from openprogram.state.store.session.nodes import Graph

    nodes = sessions.get_nodes("c1")
    graph = Graph()
    for n in nodes:
        graph.add(n)
    rendered = render_dag_messages(graph, [TURN["user_message_id"], TURN["assistant_message_id"],
                                           *[n.id for n in nodes if n.is_code()]])
    note_msgs = [m for m in rendered if getattr(m, "role", None) == "user" and getattr(m, "synthetic_note", False)]
    assert [m.content for m in note_msgs] == ["mode is bypass", NOTE]
    assert rendered.index(note_msgs[0]) == 1
    note_idx = rendered.index(note_msgs[1])
    assert getattr(rendered[note_idx - 1], "role", None) == "toolResult"
    assert getattr(rendered[note_idx + 1], "role", None) == "assistant"
