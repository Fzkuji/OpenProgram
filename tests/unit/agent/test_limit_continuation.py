"""A conversation a usage limit stopped goes on by itself when the limit resets:
when it is due, how often in a row, what drops it, and what the person changes."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation import limit_continuation as limits
from openprogram.runtime.execution.model import ExecutionStatus

SID = "conversation"


class _Db:
    def __init__(self):
        self.session = {"id": SID, "branch_refs": {"main": {"head_id": "u1_reply"}}}
        self.rows = {}
        self.holding = "main"

    def get_session(self, _sid):
        return self.session

    def branch_holding(self, _sid, _reply, **_kw):
        return self.holding

    def get_messages_by_id(self, _sid, ids):
        return [self.rows[i] for i in ids if i in self.rows]


class _Store:
    def __init__(self):
        self.runs = []  # newest first
        self.busy = False

    def add(self, execution_id, user, predecessor, db, *, status=ExecutionStatus.FAILED, **request):
        self.runs.insert(0, (execution_id, user, {"source": "web", "branch_id": "main", "user_msg_id": user, **request}))
        db.rows[user] = {"id": user, "predecessor": predecessor}
        return SimpleNamespace(execution_id=execution_id, session_id=SID, status=status)

    def _run(self, execution_id):
        return next(run for run in self.runs if run[0] == execution_id)

    def get_agent_turn_input(self, execution_id):
        return {"kind": "chat", "request": dict(self._run(execution_id)[2])}

    def get_execution_input(self, execution_id):
        user = self._run(execution_id)[1]
        return SimpleNamespace(user_message_id=user, assistant_message_id=f"{user}_reply",
                               trusted_actor={"speaker_kind": "owner"}, config_snapshot_ref="session")

    def list_for_session(self, _sid):
        return [SimpleNamespace(execution_id=run[0]) for run in self.runs]

    def list_nonterminal(self, *, session_id):
        return [object()] if self.busy else []

    def admission_execution_id(self, _sid, key):
        return "exec-" + key.replace(":", "-")


@pytest.fixture
def world(tmp_path, monkeypatch):
    import openprogram.runtime.conversation.production_driver as driver
    import openprogram.runtime.conversation.run_control as run_control
    import openprogram.runtime.execution as execution
    from openprogram.runtime.conversation.run_control import run_slot

    db, store, admitted = _Db(), _Store(), []

    class Adapter:
        def __init__(self, **_):
            pass

        def admit_payload(self, **kwargs):
            admitted.append(kwargs)
            return SimpleNamespace(execution_id="new", status_version=0)

        async def activate(self, _admission):
            return None

    state = SimpleNamespace(db=db, store=store, admitted=admitted, enabled=True, goal=None)
    monkeypatch.setattr(limits, "_path", lambda: tmp_path / "limit_continuations.json")
    monkeypatch.setattr(limits, "enabled", lambda: state.enabled)
    monkeypatch.setattr(limits, "_broadcast", lambda *_: None)
    monkeypatch.setattr(limits, "_goal", lambda name, *a: getattr(state.goal, name)(*a) if state.goal else None)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(driver, "CanonicalAgentAdapter", Adapter)
    monkeypatch.setattr(run_control, "is_turn_running", lambda _sid: False)
    monkeypatch.setattr(run_control, "is_worker_stopping", lambda: False)
    monkeypatch.setattr(execution, "default_store", lambda: store)
    monkeypatch.setattr(run_slot, "_port", None)
    return state


def _limit(world, *, reset_in=3600.0, execution_id="e1", user="u1", predecessor="root", **request):
    run = world.store.add(execution_id, user, predecessor, world.db, **request)
    world.db.rows[f"{user}_reply"] = {"id": f"{user}_reply", "error_reason": "rate_limit", "error_cause": {
        "cause": "quota_exhausted", "provider": "codex-harness", "limit": "5h", "resets_at": time.time() + reset_in}}
    limits.turn_finished(world.store, run)
    return f"{user}_reply"


def test_it_continues_once_at_the_reset_with_the_failed_turns_request(world):
    reply = _limit(world, model_override="codex-harness/gpt", branch_from="x")
    seen = limits.view(SID, reply)
    assert seen["state"] == "waiting" and seen["continues_at"] > seen["resets_at"]
    upcoming = limits.sweep()
    assert world.admitted == [] and upcoming == pytest.approx(seen["continues_at"])

    assert limits.sweep(seen["continues_at"] + 1) is None
    (call,) = world.admitted
    request = call["payload"]["request"]
    assert request["model_override"] == "codex-harness/gpt" and "branch_from" not in request
    assert request["user_text"] == limits.PROMPT and request["branch_id"] == "main"
    assert request["limit_continuation"] == {"message_id": request["user_msg_id"], "count": 1}
    assert call["trusted_actor"] == {"speaker_kind": "owner"}
    assert limits.view(SID, reply) is None
    limits.sweep(seen["continues_at"] + 2)
    assert len(world.admitted) == 1


def test_a_rate_limit_continues_after_its_retry_after(world):
    run = world.store.add("e1", "u1", "root", world.db)
    world.db.rows["u1_reply"] = {"id": "u1_reply", "error_reason": "rate_limit", "error_retry_after_s": 300}
    limits.turn_finished(world.store, run)
    assert limits.view(SID, "u1_reply")["resets_at"] == pytest.approx(time.time() + 300, abs=5)


@pytest.mark.parametrize("row, request_fields, status", [
    ({"error_cause": {"cause": "quota_exhausted", "resets_at": None}}, {}, ExecutionStatus.FAILED),
    ({"error_cause": {"cause": "invalid_key", "resets_at": 1}}, {}, ExecutionStatus.FAILED),
    ({"error_reason": "transport", "error_retry_after_s": 5}, {}, ExecutionStatus.FAILED),
    ({"error_reason": "rate_limit", "error_retry_after_s": 30 * 86400}, {}, ExecutionStatus.FAILED),
    ({"error_reason": "rate_limit", "error_retry_after_s": 60}, {"background": True}, ExecutionStatus.FAILED),
    ({"error_reason": "rate_limit", "error_retry_after_s": 60}, {"source": "agent_spawn"}, ExecutionStatus.FAILED),
    ({"error_reason": "rate_limit", "error_retry_after_s": 60}, {}, ExecutionStatus.CANCELLED),
])
def test_what_is_not_continued(world, row, request_fields, status):
    run = world.store.add("e1", "u1", "root", world.db, status=status, **request_fields)
    world.db.rows["u1_reply"] = {"id": "u1_reply", **row}
    limits.turn_finished(world.store, run)
    assert limits.view(SID, "u1_reply") is None


def test_at_most_three_in_a_row_and_a_later_turn_counts_from_the_start(world):
    def after(count, message="u2"):
        return {"limit_continuation": {"message_id": message, "count": count}}

    third = _limit(world, execution_id="e2", user="u2", **after(2))
    assert limits.view(SID, third)["state"] == "waiting"
    stopped = _limit(world, execution_id="e3", user="u3", **after(3, "u3"))
    assert limits.view(SID, stopped)["state"] == "stopped"
    # Admitted from a copy of the continuation's request: a turn of its own.
    fresh = _limit(world, execution_id="e4", user="u4", **after(3, "u3"))
    assert limits.view(SID, fresh) | {"continues_at": 0, "resets_at": 0} == {
        "reply_id": fresh, "state": "waiting", "count": 0, "max_in_a_row": 3, "continues_at": 0, "resets_at": 0}
    # The person asks for one more.
    assert limits.ask(SID, stopped)["state"] == "waiting"


def test_a_cancel_and_the_setting_keep_it_from_starting_and_asking_starts_it(world):
    reply = _limit(world)
    due = limits.view(SID, reply)["continues_at"] + 1
    assert limits.cancel(SID, reply)["state"] == "cancelled"
    limits.sweep(due)
    assert world.admitted == []
    assert limits.ask(SID, reply)["state"] == "waiting"
    world.enabled = False
    assert limits.view(SID, reply)["state"] == "waiting"  # asked for: holds with the setting off
    limits.sweep(due + 60)
    assert len(world.admitted) == 1

    other = _limit(world, execution_id="e2", user="u2")
    assert limits.view(SID, other)["state"] == "off"
    limits.sweep(due + 60)
    assert len(world.admitted) == 1 and limits.view(SID, other)["state"] == "off"


def test_another_conversation_cannot_change_it(world):
    reply = _limit(world)
    assert limits.view("other", reply) is None and limits.cancel("other", reply) is None
    assert limits.view(SID, reply)["state"] == "waiting"


@pytest.mark.parametrize("went_on", ["same_branch", "sent_again", "rewound", "archived"])
def test_a_conversation_that_went_on_drops_it(world, went_on):
    reply = _limit(world)
    due = limits.view(SID, reply)["continues_at"] + 1
    if went_on == "same_branch":
        world.store.add("e2", "u2", "u1_reply", world.db)
    elif went_on == "sent_again":
        world.store.add("e2", "u2", "root", world.db, branch_id="second")
    elif went_on == "rewound":
        world.db.holding = None
    else:
        world.db.session["archived"] = True
    limits.sweep(due)
    assert world.admitted == [] and limits.view(SID, reply) is None


def test_a_turn_on_another_branch_does_not_drop_it(world):
    reply = _limit(world)
    world.store.add("e2", "u2", "elsewhere", world.db, branch_id="second")
    limits.sweep(limits.view(SID, reply)["continues_at"] + 1)
    assert len(world.admitted) == 1


def test_a_busy_conversation_is_tried_again(world):
    reply = _limit(world)
    due = limits.view(SID, reply)["continues_at"] + 1
    world.store.busy = True
    again = limits.sweep(due)
    assert world.admitted == [] and again == pytest.approx(due + limits.BUSY_RETRY_SECONDS)
    world.store.busy = False
    limits.sweep(again)
    assert len(world.admitted) == 1


def test_one_missed_by_more_than_a_day_waits_for_the_person(world):
    reply = _limit(world)
    limits.sweep(limits.view(SID, reply)["continues_at"] + limits.MAX_OVERDUE_SECONDS + 1)
    assert world.admitted == [] and limits.view(SID, reply)["state"] == "expired"


def test_a_start_that_keeps_failing_is_given_up(world, monkeypatch):
    reply = _limit(world)
    monkeypatch.setattr(limits, "_start_turn", lambda *_: (_ for _ in ()).throw(RuntimeError("no")))
    at = limits.view(SID, reply)["continues_at"] + 1
    for _ in range(limits.START_ATTEMPTS):
        at = limits.sweep(at) or at
    assert limits.view(SID, reply)["state"] == "failed"


def test_a_goal_goes_on_through_its_own_turn(world):
    resumed = []
    world.goal = SimpleNamespace(attempts=lambda _sid, _eid: 1,
                                 resume=lambda sid, eid: resumed.append((sid, eid)) or True)
    reply = _limit(world, goal_trigger=True)
    assert limits.view(SID, reply)["count"] == 1
    limits.sweep(limits.view(SID, reply)["continues_at"] + 1)
    assert resumed == [(SID, "e1")] and world.admitted == []


def test_the_chat_draws_no_message_for_it():
    from openprogram.interfaces.server.transcript.rows import _user_row
    from openprogram.runtime.conversation.turn_runtime.preparation import is_runtime_prompt

    request = SimpleNamespace(source="web", goal_trigger=False, restart_resume=False, user_msg_id="m1",
                              limit_continuation={"message_id": "m1", "count": 1})
    assert is_runtime_prompt(request)
    request.user_msg_id = "m2"  # a later turn admitted from a copy
    assert not is_runtime_prompt(request)
    row = _user_row({"content": "x", "display": "runtime", "trigger": "limit_reset"}, "m1", 1, None)
    assert row["trigger"] == "limit_reset"
