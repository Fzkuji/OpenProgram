"""How the calls end that an outside agent had open when its turn was stopped: by the same rule for every engine."""
from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from openprogram.runtime.execution.run_control.stop_reasons import NOT_RUN_TEXT
from openprogram.runtime.permissions.approvals import live
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.state.messages.call_state import state_of_call
from tests.component.runtime.harnesses import test_claude_code_engine as claude_code
from tests.component.runtime.harnesses import test_codex_engine as codex_app_server
from tests.component.runtime.harnesses import test_deepseek_engine as deepseek
from tests.component.runtime.harnesses.test_claude_code_engine import claude  # noqa: F401 - fixture
from tests.component.runtime.harnesses.test_codex_engine import codex  # noqa: F401 - fixture
from tests.component.runtime.harnesses.test_deepseek_engine import dsh  # noqa: F401 - fixture


def _codex(method, **params):
    return {"send": {"method": method, "params": params}}


def _claude_result(text):
    return {"send": {"type": "user", "parent_tool_use_id": None, "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "t1", "content": text, "is_error": True}]}}}


CODEX_CALL = _codex("item/started", item=codex_app_server._item("commandExecution", "c1", command="make"))
CLAUDE_CALL = claude_code._assistant("u1", "m1", [{"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "make"}}])
DSH_CALL = {"update": {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "bash", "status": "in_progress",
                       "rawInput": {"command": "make"}}}
CODEX_ASKS = {"request": {"method": "item/commandExecution/requestApproval", "params": {"itemId": "c1", "command": "make"}}}
CLAUDE_ASKS = {"ask": {"subtype": "can_use_tool", "tool_name": "Bash", "input": {"command": "make"}, "tool_use_id": "t1"}}
DSH_FAILED = {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "failed",
                         "content": [{"type": "content", "content": {"type": "text", "text": "Cancelled"}}]}}

#: By case: the engine's test module and fixture, and what the agent does.
WAITING = {
    "codex exits": (codex_app_server, "codex", [CODEX_CALL, CODEX_ASKS, {"exit": 1}]),
    "claude code sends an error": (claude_code, "claude", [
        CLAUDE_CALL, CLAUDE_ASKS, _claude_result("The user doesn't want to proceed"), {"wait_interrupt": True}]),
    "claude code says nothing": (claude_code, "claude", [CLAUDE_CALL, CLAUDE_ASKS, {"wait_interrupt": True}]),
    "acp sends an error": (deepseek, "dsh", [DSH_CALL, {"permission": "c1"}, DSH_FAILED, {"wait_cancel": True}]),
    "acp says nothing": (deepseek, "dsh", [DSH_CALL, {"permission": "c1"}, {"wait_cancel": True}]),
}
#: The same, with the output the agent sent of a call that ran. The text after it is where the turn is stopped.
RUNNING = {
    "codex": (codex_app_server, "codex", [
        CODEX_CALL, *(_codex("item/commandExecution/outputDelta", itemId="c1", delta=text) for text in ("one\n", "two\n")),
        _codex("item/agentMessage/delta", itemId="a1", delta="Working"), {"wait_for": "turn/interrupt"},
        {"complete": "interrupted"}], "one\ntwo\n\nStopped"),
    "claude code": (claude_code, "claude", [
        CLAUDE_CALL, claude_code._start("m2"), claude_code._delta("text_delta", "Working"), {"sleep": 0.5},
        _claude_result("one\ntwo\nCommand was aborted"), {"wait_interrupt": True}], "one\ntwo\nCommand was aborted"),
    "acp": (deepseek, "dsh", [
        DSH_CALL, {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "c1", "status": "in_progress",
                              "content": DSH_FAILED["update"]["content"]}},
        deepseek._chunk("agent_message_chunk", "a", "Working"), {"wait_cancel": True}], "Cancelled\n\nStopped"),
}


@pytest.fixture
def agent(request):
    """The engine's test module, its stand-in agent, and the rest of the case."""
    module, stand_in, *rest = request.param
    return module, request.getfixturevalue(stand_in), *rest


def _ended(module, harness, steps, cancel, on_event=None):
    """The one result of the turn, as the chat is sent it."""
    from openprogram.runtime.harnesses import engine_for

    harness.script([steps])
    request = module._request(mode="ask")
    request.permission_rules = PermissionRules(ask=["bash"])
    frames: list[dict] = []

    def on_frame(frame):
        frames.append(frame)
        if on_event is not None:
            on_event(frame["data"].get("event") or {})

    engine_for(request.model_override.partition("/")[0]).run_turn(
        req=request, history=[], on_event=on_frame, cancel_event=cancel, assistant_msg_id="m1_reply",
        ordered_blocks_out=[], execution_context=None)
    [result] = [event for event in module._events(frames) if event["type"] == "tool_result"]
    return result


def _state(result):
    return state_of_call("done", result["outcome"], result["is_error"], result.get("stored_details"))


@pytest.mark.parametrize("agent", WAITING.values(), ids=WAITING, indirect=True)
def test_a_call_that_waited_for_an_approval_was_not_run(agent, monkeypatch):
    module, harness, steps = agent
    cancel = threading.Event()

    def ask(_owner, **_kwargs):
        cancel.set()
        return live.LiveDecision("cancelled")

    monkeypatch.setattr(live, "ask_live_approval", ask)
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    result = _ended(module, harness, steps, cancel)
    assert (_state(result), result["result"]) == ({"state": "not_run"}, NOT_RUN_TEXT)


@pytest.mark.parametrize("outcome,state,said", [
    ("cancelled", {"state": "not_run"}, NOT_RUN_TEXT), ("deny", {"state": "not_run", "reason": "declined"}, "you declined it")])
def test_a_call_of_openprograms_own_tool_that_got_no_yes_was_not_run(claude, monkeypatch, outcome, state, said):  # noqa: F811
    from openprogram.runtime.harnesses import host_tools
    from openprogram.runtime.permissions import tool_profiles
    cancel, asked, arguments = threading.Event(), [], {"action": "start"}

    def ask(_owner, **card):
        asked.append(card["call"])
        if outcome == "cancelled":
            cancel.set()
        return live.LiveDecision(outcome)

    monkeypatch.setattr(live, "ask_live_approval", ask)
    monkeypatch.setattr(live, "live_owner_from", lambda *_a: object())
    monkeypatch.setattr(host_tools, "_tool", lambda name: SimpleNamespace(name=name))
    monkeypatch.setattr(tool_profiles, "named_call", lambda _n, _a: tool_profiles.NamedCall(
        SimpleNamespace(name="bash"), {"command": "npm run dev"}, "run"))
    steps = [
        claude_code._assistant("u1", "m1", [{"type": "tool_use", "id": "t1", "name": f"mcp__{host_tools.SERVER}__project_preview",
                                             "input": arguments}]),
        {"ask": {"subtype": "mcp_message", "server_name": host_tools.SERVER, "message": {
            "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "project_preview", "arguments": arguments}}}},
        _claude_result(""), *([{"wait_interrupt": True}] if outcome == "cancelled" else [])]
    with host_tools.turn(claude_code._request(mode="ask"), "claude-code", cancel_event=cancel, execution_context=None):
        result = _ended(claude_code, claude, steps, cancel)
    assert asked == [("m1_reply", "t1")] and _state(result) == state and said in result["result"]


@pytest.mark.parametrize("settled,after", [("yes", "unknown"), ("no", "not_run")])
def test_only_a_call_that_was_let_begin_may_have_run_when_the_worker_dies(monkeypatch, settled, after):
    from openprogram.runtime.context import session_database
    from openprogram.runtime.execution.turn_record import TurnRecord
    from openprogram.state.store.session.reading.parts import call_states_of
    from tests.support.turn_records import SESSION, TURN, conversation
    sessions, reply = conversation(), TURN["assistant_message_id"]
    monkeypatch.setattr(session_database, "default_db", lambda: sessions)
    record = TurnRecord(SESSION, "e1", sessions=sessions)
    record.record_snapshot({"contract": 1})
    record.record_decision({"role": "assistant", "api": "f", "provider": "f", "model": "f", "timestamp": 1, "stop_reason": "toolUse",
                            "content": [{"type": "toolCall", "id": "asks", "name": "bash", "arguments": {}}]}, action_id="p1", turn=TURN)
    with live._call_waits(SimpleNamespace(session_id=SESSION), (reply, "asks"), "approval") as let_begin:
        if settled == "yes":
            let_begin()
    sessions.update_node(SESSION, reply, metadata={"status": "interrupted"})
    assert call_states_of(sessions.get_node(SESSION, reply)) == [{"state": after}]


@pytest.mark.parametrize("agent", RUNNING.values(), ids=RUNNING, indirect=True)
def test_a_call_that_ran_was_stopped_and_keeps_what_it_wrote(agent):
    module, harness, steps, said = agent
    cancel = threading.Event()
    result = _ended(module, harness, steps, cancel,
                    lambda event: cancel.set() if event.get("type") == "text" else None)
    assert (_state(result), result["result"]) == ({"state": "stopped"}, said)


def test_what_is_known_of_a_call_decides_how_it_ends():
    from openprogram.runtime.harnesses.turn import HarnessTurn
    events: list[dict] = []
    turn = HarnessTurn(req=SimpleNamespace(session_id="s1", user_msg_id="m1"), history=[],
                       on_event=lambda frame: events.append(frame["data"]["event"]), cancel_event=None,
                       assistant_msg_id="m1_reply", ordered_blocks_out=None)
    for call in ("allowed", "unanswered", "wrote before it was asked about", "ran all the same", "unknown"):
        turn._start_card(call, "bash", {})
    turn.written["wrote before it was asked about"] = ["a.py"]
    for call, outcome in (("allowed", "allow"), ("unanswered", "cancelled"), ("wrote before it was asked about", "cancelled"),
                          ("ran all the same", "cancelled")):
        turn.ask(lambda _owner, outcome=outcome, **_card: live.LiveDecision(outcome), None, call)
    turn._end_card("ran all the same", "a.py", False, "completed")
    turn._close_cards()
    assert {event["tool_call_id"]: event["outcome"] for event in events if event["type"] == "tool_result"} == {
        "ran all the same": "completed", "allowed": "cancelled", "unanswered": "not_started",
        "wrote before it was asked about": "cancelled", "unknown": "cancelled"}
