"""A conversation a usage limit stopped goes on by itself when the limit resets:
when it is due, how often in a row, what drops it, and what the person changes."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from openprogram.runtime.conversation import limit_continuation as limits
from openprogram.runtime.execution.model import ExecutionStatus
from tests.support.claims import stand_in

SID = "conversation"


class _Db:
    def __init__(self):
        self.session = {"id": SID, "branch_refs": {"main": {"head_id": "u1_reply", "config": {}}}}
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

    def get_job_agent_input(self, _execution_id):
        return None

    def get_execution_input(self, execution_id):
        user = self._run(execution_id)[1]
        return SimpleNamespace(user_message_id=user, assistant_message_id=f"{user}_reply",
                               trusted_actor={"speaker_kind": "owner"}, config_snapshot_ref="session")

    def list_for_session(self, _sid):
        return [SimpleNamespace(execution_id=run[0]) for run in self.runs]

    def admission_execution_id(self, _sid, key):
        return "exec-" + key.replace(":", "-")


@pytest.fixture
def world(tmp_path, monkeypatch):
    import openprogram.runtime.conversation.production_driver as driver
    import openprogram.runtime.conversation.run_control as run_control
    import openprogram.runtime.execution as execution

    db, store, admitted = _Db(), _Store(), []

    class Adapter:
        def __init__(self, **_):
            pass

        def admit_payload(self, **kwargs):
            admitted.append(kwargs)
            return SimpleNamespace(execution_id="new", status_version=0)

        async def activate(self, _admission, *, on_activated=None):
            return None

    state = SimpleNamespace(db=db, store=store, admitted=admitted, enabled=True, goal=None, tasks=[])
    monkeypatch.setattr(limits, "_path", lambda: tmp_path / "limit_continuations.json")
    monkeypatch.setattr(limits, "enabled", lambda: state.enabled)
    monkeypatch.setattr(limits, "_broadcast", lambda *_: None)
    monkeypatch.setattr(limits, "_goal", lambda name, *a: getattr(state.goal, name)(*a) if state.goal else None)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr("openprogram.runtime.permissions.state.permission_state_from_row",
                        lambda _sid, config: {"mode": config.get("permission_mode") or "ask"})
    monkeypatch.setattr("openprogram.runtime.permissions.rule.load_merged_rules", lambda *_a, **_k: ["branch rules"])
    monkeypatch.setattr("openprogram.runtime.scheduler_link.scheduled_tasks", lambda: state.tasks)
    monkeypatch.setattr(driver, "CanonicalAgentAdapter", Adapter)
    monkeypatch.setattr("openprogram.runtime.execution.branch_holder.taken", lambda *_a: store.busy)
    monkeypatch.setattr(run_control, "is_worker_stopping", lambda: False)
    monkeypatch.setattr(execution, "default_store", lambda: store)
    stand_in(monkeypatch)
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


@pytest.mark.parametrize("held", ["for a moment", "for long"])
def test_a_file_another_program_holds_keeps_the_other_continuations(world, monkeypatch, held):
    from openprogram.host._platform import filesystem

    first = _limit(world)
    path, reads = limits._path(), []

    class Held(type(path)):
        def open(self, *args, **kwargs):
            reads.append(1)
            if held == "for long" or len(reads) < 3:
                raise PermissionError(13, "held")
            return super().open(*args, **kwargs)

    monkeypatch.setattr(filesystem, "is_sharing_violation", lambda error: isinstance(error, PermissionError))
    monkeypatch.setattr(filesystem, "_SHARING_RETRY_SECONDS", 0.1)
    monkeypatch.setattr(limits, "_path", lambda: Held(path))
    second = _limit(world, execution_id="e2", user="u2")
    monkeypatch.setattr(limits, "_path", lambda: path)
    assert limits.view(SID, first)["state"] == "waiting"
    assert (limits.view(SID, second) is not None) == (held == "for a moment")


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


@pytest.mark.parametrize("request_fields, why", [
    ({"source": "agent_spawn"}, "helper"),
    ({"background": True, "speaker_id": "runtime/always_on"}, "check_in"),
    ({"source": "cli"}, "one_shot"),
    ({"source": "api"}, "one_shot"),
])
def test_a_turn_something_else_goes_on_with_says_so(world, request_fields, why):
    reply = _limit(world, **request_fields)
    seen = limits.view(SID, reply)
    assert seen["state"] == limits.NOT_CONTINUED and seen["why"] == why and seen["resets_at"] > time.time()
    assert limits.ask(SID, reply) == limits.cancel(SID, reply) == seen
    limits.sweep(time.time() + 7200)
    assert world.admitted == []


def test_a_model_and_permission_chosen_meanwhile_are_taken_over(world):
    config = {"provider_override": "openai", "model_override": "gpt", "thinking_effort": "high"}
    world.db.session["branch_refs"]["main"]["config"] = config
    record = {"values": {"model_override": "openai/gpt"}, "sources": {"model_override": "branch"}, "model": "openai/gpt"}
    reply = _limit(world, model_override="openai/gpt", thinking_effort="low", permission_mode="auto",
                   permission_rules=["own"], turn_settings=record)
    config.update(provider_override="anthropic", model_override="claude", permission_mode="plan")
    limits.sweep(limits.view(SID, reply)["continues_at"] + 1)
    request = world.admitted[0]["payload"]["request"]
    assert request["model_override"] == "anthropic/claude" == request["turn_settings"]["model"]
    assert request["permission_mode"] == "plan" and request["permission_rules"] == ["branch rules"]
    assert request["thinking_effort"] == "low", "the message's own effort; the branch's did not change"


def test_a_scheduled_run_is_run_again_unless_its_task_ran_or_is_off(world):
    task = {"scheduled_task": {"id": "t1", "title": "News"}, "source": "scheduler", "background": True,
            "user_text": "Read the news", "history_override": [], "run_note": "Be short."}
    world.tasks.append({"id": "t1", "enabled": True})
    reply = _limit(world, **task)
    due = limits.view(SID, reply)["continues_at"] + 1
    limits.sweep(due)
    request = world.admitted[0]["payload"]["request"]
    assert request["user_text"] == "Read the news" and request["history_override"] == []
    assert request["run_note"] == f"Be short.\n\n{limits.TASK_NOTE}" and request["scheduled_task"]["id"] == "t1"

    second = _limit(world, execution_id="e2", user="u2", **task)
    world.store.add("e3", "u3", "elsewhere", world.db, **task)
    limits.sweep(due)
    assert len(world.admitted) == 1 and limits.view(SID, second) is None
    third = _limit(world, execution_id="e4", user="u4", **task)
    world.tasks[0]["enabled"] = False
    limits.sweep(due)
    assert len(world.admitted) == 1 and limits.view(SID, third) is None


def test_the_chat_channel_hears_how_a_continued_turn_ended(world, monkeypatch):
    said = []
    monkeypatch.setattr(limits, "_tell_channel", lambda _sid, shown: said.append(shown["state"]))
    _limit(world)
    assert said == [], "the dispatcher of the channel adds it to the error of the first turn"
    _limit(world, execution_id="e2", user="u2", limit_continuation={"message_id": "u2", "count": 1})
    _limit(world, execution_id="e3", user="u3", limit_continuation={"message_id": "u3", "count": 3})
    run = world.store.add("e4", "u4", "root", world.db, limit_continuation={"message_id": "u4", "count": 1})
    world.db.rows["u4_reply"] = {"id": "u4_reply", "error_reason": "auth"}
    limits.turn_finished(world.store, run)
    assert said == ["waiting", "stopped", "ended"]


def test_a_surface_that_names_no_reply_gets_the_newest_one_the_conversation_did_not_leave(world):
    assert limits.latest(SID) is None
    reply = _limit(world)
    assert limits.latest(SID)["reply_id"] == reply and limits.latest("other") is None
    world.store.add("later", "u9", "u1_reply", world.db)
    assert limits.latest(SID) is None, "a newer message took the conversation on"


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


@pytest.mark.parametrize("end", ["expired", "off", "failed", "went_on"])
def test_the_chat_channel_hears_that_the_continuation_it_was_told_of_does_not_come(world, monkeypatch, end):
    said = []
    monkeypatch.setattr(limits, "_tell_channel", lambda sid, shown: said.append((sid, shown["state"])))
    reply = _limit(world)
    due = limits.view(SID, reply)["continues_at"] + 1
    if end == "failed":
        monkeypatch.setattr(limits, "START_ATTEMPTS", 1)
        monkeypatch.setattr(limits, "_start_turn", lambda *_: (_ for _ in ()).throw(RuntimeError("no")))
    elif end == "off":
        monkeypatch.setattr(limits, "enabled", lambda: False)
    else:
        due += limits.MAX_OVERDUE_SECONDS
        if end == "went_on":
            world.store.add("later", "u9", "u1_reply", world.db)
    limits.sweep(due)
    limits.sweep(due + 60)
    assert said == ([] if end == "went_on" else [(SID, end)])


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
                                 resume=lambda sid, eid, changed: resumed.append((sid, eid, changed)) or True)
    reply = _limit(world, goal_trigger=True)
    assert limits.view(SID, reply)["count"] == 1
    world.db.session["branch_refs"]["main"]["config"] = {"thinking_effort": "high"}
    limits.sweep(limits.view(SID, reply)["continues_at"] + 1)
    assert resumed == [(SID, "e1", {"thinking_effort": "high"})] and world.admitted == []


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


def test_messages_that_wait_go_after_the_continuation_or_at_the_reset(world):
    assert limits.messages_wait_until(SID, "main") is None
    reply = _limit(world)
    seen = limits.view(SID, reply)
    assert limits.messages_wait_until(SID, "main") == pytest.approx(seen["continues_at"])
    assert limits.messages_wait_until(SID, "other") is None
    limits.cancel(SID, reply)
    assert limits.messages_wait_until(SID, "main") == pytest.approx(seen["resets_at"])
