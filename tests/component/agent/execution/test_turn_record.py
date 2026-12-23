"""An Agent turn in the record of its conversation: what it writes and how an interrupted one resumes."""

import pytest

from openprogram.models.providers.types import AssistantMessage, ToolResultMessage
from openprogram.runtime.execution.turn_record import (
    INTERRUPTED_TOOL_TEXT,
    TURN_REF,
    TurnRecord,
    begin_branch,
    interrupted_outcome,
    latest_place,
    load_turn,
    manifest_fields,
    place_to_ask_again,
    rounds_of,
)
from tests.support.turn_records import SESSION, TURN, add_reply, add_steer, conversation


def _decision(*calls):
    return {
        "role": "assistant", "api": "fake", "provider": "fake", "model": "fake", "timestamp": 1,
        "stop_reason": "toolUse",
        "content": [{"type": "text", "text": "working"}]
        + [{"type": "toolCall", "id": call, "name": name, "arguments": {}} for call, name in calls],
    }


def _result(call, name):
    return {
        "role": "toolResult", "tool_call_id": call, "tool_name": name, "timestamp": 1,
        "content": [{"type": "text", "text": f"{call} done"}],
    }


def _record(sessions, execution_id="e1"):
    record = TurnRecord(SESSION, execution_id, sessions=sessions)
    record.record_snapshot({"contract": 1})
    return record


def _interrupted(sessions, execution_id="e1"):
    state = load_turn(SESSION, latest_place(SESSION, execution_id, sessions=sessions), sessions=sessions)
    return state.interrupted_step()


def test_folding_restores_the_decision_and_finished_results():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "bash"), ("c2", "bash")), action_id="p1", turn=TURN)
    record.record_tool_started("c1", "bash", {})
    record.record_tool_result("c1", _result("c1", "bash"), is_error=False, outcome="completed",
                               repeat_failures={"bash": 1})
    state = load_turn(SESSION, record.place(), sessions=sessions)
    assert state.last.action_id == "p1"
    assert [item["tool_call_id"] for item in state.tool_results()] == ["c1"]
    assert state.repeat_failures == {"bash": 1}
    assert state.failure_results == {}  # as in a record written before results were kept
    assert state.interrupted_step() is None


def test_the_results_of_counted_failures_are_restored():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "bash")), action_id="p1", turn=TURN)
    kept = {"bash": {"digest": "d", "error": "1 failed"}}
    record.record_tool_result("c1", _result("c1", "bash"), is_error=True, outcome="failed",
                               repeat_failures={"bash": 1}, failure_results=kept)
    state = load_turn(SESSION, record.place(), sessions=sessions)
    assert state.failure_results == kept


def test_a_read_only_tool_is_simply_run_again():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "read")), action_id="p1", turn=TURN)
    record.record_tool_started("c1", "read", {})
    assert interrupted_outcome(_interrupted(sessions)[1]) == "rerun"


def test_an_edit_that_did_not_touch_the_file_runs_again(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("before")
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "edit")), action_id="p1", turn=TURN)
    record.record_tool_started("c1", "edit", {"file_path": str(target)})
    assert interrupted_outcome(_interrupted(sessions)[1]) == "rerun"


def test_an_edit_that_changed_the_file_is_reported(tmp_path):
    target = tmp_path / "a.txt"
    target.write_text("before")
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "edit")), action_id="p1", turn=TURN)
    record.record_tool_started("c1", "edit", {"file_path": str(target)})
    target.write_text("after")
    assert interrupted_outcome(_interrupted(sessions)[1]) == "report"


def test_any_other_tool_is_reported_and_never_rerun():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "bash")), action_id="p1", turn=TURN)
    record.record_tool_started("c1", "bash", {})
    assert interrupted_outcome(_interrupted(sessions)[1]) == "report"
    state = load_turn(SESSION, record.place(), sessions=sessions)
    assert state.last.steps["c1"].result is None
    assert INTERRUPTED_TOOL_TEXT


def test_a_tool_that_resumes_runs_again_and_goes_on():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "weekly_report")), action_id="p1", turn=TURN)
    record.record_tool_started("c1", "weekly_report", {}, resumes=True)
    assert interrupted_outcome(_interrupted(sessions)[1]) == "rerun"


def test_a_suspended_function_is_not_an_interruption():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "ask_user")), action_id="p1", turn=TURN)
    record.record_tool_started("c1", "ask_user", {})
    record.record_tool_suspended("c1")
    assert _interrupted(sessions) is None


def test_steering_is_folded_once_and_kept_for_the_next_context():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "bash")), action_id="p1", turn=TURN)
    message = {"role": "user", "content": [{"type": "text", "text": "also this"}], "timestamp": 1}
    add_steer(sessions, SESSION, "m1", "also this", "cmd-1")
    record.record_steer("cmd-1", "m1", message, turn=TURN)
    record.record_steer("cmd-1", "m1", message, turn=TURN)
    state = load_turn(SESSION, record.place(), sessions=sessions)
    assert state.decisions[-1].steers_after == [{"command_id": "cmd-1", "message_id": "m1", "message": message}]


def test_steering_before_the_model_is_asked_again_survives_the_failed_response():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "bash")), action_id="p1", turn=TURN)
    record.record_decision({**_decision(), "stop_reason": "error"}, action_id="failed", turn=TURN)
    message = {"role": "user", "content": [{"type": "text", "text": "also this"}], "timestamp": 1}
    add_steer(sessions, SESSION, "m1", "also this", "cmd-1")
    record.record_steer("cmd-1", "m1", message, turn=TURN)
    record.record_decision(_decision(("c2", "bash")), action_id="p2", turn=TURN)
    state = load_turn(SESSION, record.place(), sessions=sessions)
    assert [item.action_id for item in state.decisions] == ["p1", "p2"]
    assert [item["command_id"] for item in state.decisions[0].steers_after] == ["cmd-1"]


def test_a_branch_reads_its_source_up_to_the_fork_point():
    sessions = conversation()
    source = _record(sessions, "e1")
    source.record_decision(_decision(("c1", "bash")), action_id="p1", turn=TURN)
    fork_point = source.place()
    source.record_decision(_decision(("c2", "bash")), action_id="after-fork", turn=TURN)
    own = {**TURN, "assistant_message_id": "a2"}
    add_reply(sessions, SESSION, own)
    begin_branch(SESSION, fork_point, execution_id="e2", turn=own, sessions=sessions)
    branch = TurnRecord(SESSION, "e2", state=load_turn(SESSION, latest_place(SESSION, "e2", sessions=sessions), sessions=sessions),
                        sessions=sessions)
    branch.record_decision(_decision(("c3", "bash")), action_id="p2", turn=own)
    state = load_turn(SESSION, branch.place(), sessions=sessions)
    assert [item.action_id for item in state.decisions] == ["p1", "p2"]


def test_the_manifest_names_a_place_in_the_turn_and_holds_no_messages():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "bash")), action_id="p1", turn=TURN)
    state = load_turn(SESSION, record.place(), sessions=sessions)
    kind, frontier, refs = manifest_fields(state, record.place())
    assert refs[TURN_REF] == record.place()
    assert refs["agent_position"]["current_decision"]["provider_action_id"] == "p1"
    assert "working" not in str(refs) and kind and frontier


def test_a_resumed_tool_result_keeps_its_details():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "tool_search")), action_id="p1", turn=TURN)
    loads = {"loads": [{"name": "t", "definition": {"name": "t", "description": "", "parameters": {}}}]}
    message = ToolResultMessage.model_validate({**_result("c1", "tool_search"), "details": loads})
    record.record_tool_result("c1", message.model_dump(mode="json"), is_error=False,
                               outcome="completed", repeat_failures={})

    state = load_turn(SESSION, record.place(), sessions=sessions)
    restored = [ToolResultMessage.model_validate(item) for item in state.tool_results()]
    assert restored[0].details == loads


def test_interrupted_write_requires_positive_unchanged_file_evidence(tmp_path):
    target = tmp_path / "target"
    source = tmp_path / "source"
    source.write_text("payload")

    def interrupt():
        sessions = conversation()
        record = _record(sessions)
        record.record_decision(_decision(("c1", "write")), action_id="p1", turn=TURN)
        record.record_tool_started("c1", "write", {"file_path": str(target), "source_path": str(source)})
        return _interrupted(sessions)[1]

    target.mkdir()
    assert interrupted_outcome(interrupt()) == "report"
    target.rmdir()
    target.write_text("original")
    step = interrupt()
    source.write_text("changed")
    assert interrupted_outcome(step) == "report"
    step = interrupt()
    replacement = tmp_path / "replacement"
    replacement.write_text("original")
    replacement.replace(target)
    assert interrupted_outcome(step) == "report"


def test_a_committed_tool_cannot_be_started_or_overwritten_and_the_record_stays_readable():
    sessions = conversation()
    record = _record(sessions)
    with pytest.raises(ValueError, match="tool call ID"):
        record.record_decision(_decision(("id", "write"), ("id", "read")), action_id="dup", turn=TURN)
    record.record_decision(_decision(("id", "write")), action_id="p1", turn=TURN)
    with pytest.raises(ValueError, match="receipt"):
        record.record_tool_result("id", _result("other", "write"), is_error=False,
                                   outcome="completed", repeat_failures={})
    receipt = _result("id", "write")
    record.record_tool_result("id", receipt, is_error=False, outcome="completed", repeat_failures={})
    position = record.position
    with pytest.raises(ValueError, match="completed"):
        record.record_tool_started("id", "write", {})
    with pytest.raises(ValueError, match="completed"):
        record.record_tool_result("id", receipt, is_error=True, outcome="failed", repeat_failures={})
    assert record.position == position
    assert load_turn(SESSION, record.place(), sessions=sessions).tool_results() == [{**receipt, "is_error": False}]


def test_only_a_tool_that_reads_starts_before_the_disk_has_it(monkeypatch):
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "read"), ("c2", "bash")), action_id="p1", turn=TURN)
    waited = []
    write = type(sessions).write_turn
    monkeypatch.setattr(type(sessions), "write_turn", lambda self, *args, durable=True: (
        waited.append(durable), write(self, *args, durable=durable))[1])
    record.record_tool_started("c1", "read", {})
    record.record_tool_started("c2", "bash", {})
    record.record_tool_result("c1", _result("c1", "read"), is_error=False, outcome="completed", repeat_failures={})
    assert waited == [False, True, True]


def test_a_turn_goes_on_without_the_response_that_failed_last():
    """The model is asked again, and the message that came with the failed response is kept."""
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "bash")), action_id="p1", turn=TURN)
    record.record_tool_result("c1", _result("c1", "bash"), is_error=False, outcome="completed", repeat_failures={})
    record.record_decision({**_decision(), "stop_reason": "error"}, action_id="failed", turn=TURN)
    state = load_turn(SESSION, place_to_ask_again(load_turn(SESSION, record.place(), sessions=sessions), record.place()), sessions=sessions)
    assert [item.action_id for item in state.decisions] == ["p1"]
    going_on = TurnRecord(SESSION, "e1", state=state, sessions=sessions)
    going_on.begin_attempt()
    going_on.record_decision(_decision(("c2", "bash")), action_id="p2", turn=TURN)
    state = load_turn(SESSION, going_on.place(), sessions=sessions)
    assert [item.action_id for item in state.decisions] == ["p1", "p2"]


def _failed_at_the_end(sessions, *, steered):
    """A turn whose last response failed, and the place from which the model is asked again."""
    record = _record(sessions)
    record.record_decision(_decision(("c1", "bash")), action_id="p1", turn=TURN)
    record.record_tool_started("c1", "bash", {})
    record.record_tool_result("c1", _result("c1", "bash"), is_error=False, outcome="completed", repeat_failures={"bash": 1})
    record.record_decision({**_decision(), "stop_reason": "error"}, action_id="failed-1", turn=TURN)
    record.record_decision({**_decision(), "stop_reason": "error"}, action_id="failed-2", turn=TURN)
    if steered:
        add_steer(sessions, SESSION, "m1", "also this", "cmd-1")
        record.record_steer("cmd-1", "m1", {"role": "user", "content": [{"type": "text", "text": "also this"}], "timestamp": 1}, turn=TURN)
    return place_to_ask_again(load_turn(SESSION, record.place(), sessions=sessions), record.place())


@pytest.mark.parametrize("steered", [False, True])
def test_the_place_before_a_failed_response_says_the_same_after_every_attempt_from_it(steered):
    """Its first attempt takes the failed response away and dies; the next one still finds the finished call."""
    sessions = conversation()
    place = _failed_at_the_end(sessions, steered=steered)

    def begins_with():
        state = load_turn(SESSION, place, sessions=sessions)
        return ([item.action_id for item in state.decisions], [item["tool_call_id"] for item in state.tool_results()],
                [item["message_id"] for item in state.last.steers_after], state.repeat_failures)

    first = begins_with()
    assert first == (["p1"], ["c1"], ["m1"] if steered else [], {"bash": 1})
    for action in ("p2", "p3"):
        going_on = TurnRecord(SESSION, "e1", state=load_turn(SESSION, place, sessions=sessions), sessions=sessions)
        going_on.begin_attempt()
        assert begins_with() == first
        going_on.record_decision(_decision((action, "bash")), action_id=action, turn=TURN)
        # What the attempt adds is behind the place, also for a branch that begins there later.
        assert begins_with() == first
        assert [item.action_id for item in load_turn(SESSION, going_on.place(), sessions=sessions).decisions] == ["p1", action]


def test_a_branch_takes_an_unknown_outcome_along_and_shares_what_had_finished():
    sessions = conversation()
    source = _record(sessions)
    source.record_decision(_decision(("c1", "bash"), ("c2", "bash")), action_id="p1", turn=TURN)
    source.record_tool_started("c1", "bash", {})
    source.record_tool_result("c1", _result("c1", "bash"), is_error=False, outcome="completed", repeat_failures={"bash": 1})
    source.record_tool_started("c2", "bash", {})
    fork_point = source.place()
    source.record_tool_result("c2", _result("c2", "bash"), is_error=False, outcome="completed", repeat_failures={})
    own = {**TURN, "assistant_message_id": "a2"}
    add_reply(sessions, SESSION, own)
    begin_branch(SESSION, fork_point, execution_id="e2", turn=own, sessions=sessions)
    state = load_turn(SESSION, latest_place(SESSION, "e2", sessions=sessions), sessions=sessions)
    assert [item["tool_call_id"] for item in state.tool_results()] == ["c1"] and state.repeat_failures == {"bash": 1}
    assert interrupted_outcome(state.interrupted_step()[1]) == "report"


def test_loaded_tools_are_what_the_last_finished_step_says():
    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "tool_search")), action_id="p1", turn=TURN, loaded_deferred_tools=["a"])
    record.record_tool_result("c1", _result("c1", "tool_search"), is_error=False, outcome="completed", repeat_failures={},
                              loaded_deferred_tools=["a", "b"])
    assert load_turn(SESSION, record.place(), sessions=sessions).loaded_deferred_tools == ["a", "b"]


def test_a_purged_reply_ends_the_turn_instead_of_resuming_it():
    from openprogram.state.store.catalog.removal import purge
    from openprogram.state.store.record.database import Purged

    sessions = conversation()
    record = _record(sessions)
    record.record_decision(_decision(("c1", "bash")), action_id="p1", turn=TURN)
    place = record.place()
    purge(sessions._open(SESSION)[0].record, ["a1"])
    with pytest.raises(Purged):
        load_turn(SESSION, place, sessions=sessions)
    with pytest.raises((Purged, KeyError)):
        record.record_tool_started("c1", "bash", {})
    assert rounds_of(SESSION, {"e1"}, sessions=sessions) == []
