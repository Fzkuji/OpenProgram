"""The steps of a durable function in the record of its conversation."""
from __future__ import annotations

import pytest

from openprogram.host.cancellation import Cancelled
from openprogram.runtime.execution.function_steps import FunctionSteps, place_of, space_of, steps_as_items
from openprogram.state.store.record import OUTPUT, delete, open_record, purge

SESSION = "talk"


@pytest.fixture
def place(tmp_path):
    record = open_record(SESSION, create=True, root=tmp_path)
    with record.write() as w:
        reply = w.node("reply", "llm", status="running")
        w.node("call", "code", caller=reply, status="running")
    return place_of(tmp_path, SESSION, "run")


def _start(steps, action, call="call"):
    steps.start_step(action_id=action, identity={"call": call, "step": action}, input_hash="i", code_hash="c", attempt_id="t")


def test_another_reader_learns_what_was_done_and_what_is_unknown(place):
    steps = FunctionSteps(place)
    steps.save("function.admitted", "call", {"name": "f"})
    steps.add_node("call", 0, {"step": "one"})
    steps.add_node("call", 1, {"step": "two"})
    steps.add_node("call/inner", 0, {"step": "three"})
    _start(steps, "one")
    _start(steps, "three", "call/inner")
    other = FunctionSteps(tuple(place))
    assert [step.action_id for step in other.unresolved()] == ["one", "three"]
    assert not other.settled_at_boundary("call")
    steps.commit_step("one", '"done"')
    other.resolve_step("three", "failed", {"reason": "unknown"})
    assert other.unresolved() == [] and other.settled_at_boundary("call") and not other.settled_at_boundary("call/inner")
    assert other.nodes("call") == [{"step": "one"}, {"step": "two"}] and other.nodes("call/inner") == [{"step": "three"}]
    assert (other.step("one").status, other.step("one").result) == ("committed", '"done"')
    assert (steps.step("three").status, steps.step("three").receipt) == ("failed", {"reason": "unknown"})
    other.request("pause", 2)
    assert steps.requested(2) == {"pause"} and steps.requested(1) == steps.requested(20) == set()
    assert steps.admitted() == [{"name": "f"}]


def test_a_writer_that_has_the_whole_call_writes_the_same_items(place):
    steps = FunctionSteps(place)
    steps.save("function.admitted", "call", {"name": "f"})
    steps.add_node("call", 0, {"step": "one"})
    _start(steps, "one")
    steps.request("cancel", 3)
    step = steps.step("one")
    assert open_record(SESSION, root=place.conversations).items(space_of("run")) == steps_as_items(
        saved=[{"kind": "function.admitted", "key": "call", "value": {"name": "f"}}], nodes={"call": [{"step": "one"}]},
        steps={"one": dict(vars(step))}, requests=[{"command": "cancel", "generation": 3}])


def test_a_purge_of_the_call_takes_what_its_steps_returned_and_ends_the_function(place, tmp_path):
    steps = FunctionSteps(place)
    _start(steps, "one", "call/inner")
    steps.commit_step("one", '"the word is zircon"')
    record = open_record(SESSION, root=tmp_path)
    with record.write() as w:
        w.body(w.find("call"), OUTPUT, "done")
        w.set(w.find("call"), status="done")
    purge(record, ["call"])
    assert steps.step("one") is None
    with pytest.raises(Cancelled):
        steps.save("function.completed", "call", {"result": 1})


def test_a_function_whose_conversation_was_deleted_is_over(place, tmp_path):
    steps = FunctionSteps(place)
    _start(steps, "one")
    delete(open_record(SESSION, root=tmp_path))
    assert steps.unresolved() == [] and steps.step("one") is None and steps.requested(0) == set()
    with pytest.raises(Cancelled):
        steps.commit_step("one", "1")
    assert not (tmp_path / SESSION).exists()


def test_a_step_writes_the_same_however_many_came_before(place):
    """A function with thousands of steps is not slower at the end than at the beginning."""
    steps = FunctionSteps(place)
    record = open_record(SESSION, root=place.conversations)

    def cost(number):
        written = record._writer_connection.total_changes
        steps.add_node("call", number, {"step": number})
        _start(steps, f"s{number}")
        assert len(steps.unresolved()) == 1
        steps.commit_step(f"s{number}", "1")
        return record._writer_connection.total_changes - written

    first = cost(0)
    for number in range(1, 200):
        cost(number)
    assert cost(200) == first <= 8
