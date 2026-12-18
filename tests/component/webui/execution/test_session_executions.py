"""What Activity reads of a conversation: the open executions, the newest
others, and the same amount of work however many it ever had."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest
from fastapi import FastAPI

from openprogram.runtime.execution import CapabilitySet, ExecutionStore
from openprogram.state.store import SessionNodeWriter
from openprogram.state.store.session.nodes import Call
from openprogram.state.store.session.session_store import SessionStore

HERE = "conversation"
T0 = 1_794_000_000.0


class Conversation:
    """One conversation in real stores, and Activity's routes over it."""

    def __init__(self, tmp_path, monkeypatch):
        from openprogram.interfaces.server.routes.execution import activity_runs, lifecycle, processes

        self.messages = SessionStore(tmp_path / "sessions")
        self.messages.create_session(HERE, "main")
        self.writer = SessionNodeWriter(self.messages, HERE)
        self.store = ExecutionStore(tmp_path / "executions.sqlite3")
        self.store.create_revision(revision_id="r1", manifest={"entrypoint": "agent"})
        self.turns = 0
        for target, value in {
            "openprogram.state.paths.get_state_dir": lambda: tmp_path,
            "openprogram.runtime.context.session_database.default_db": lambda: self.messages,
            "openprogram.state.store.default_store": lambda: self.messages,
            "openprogram.runtime.execution.default_store": lambda: self.store,
            "openprogram.runtime.execution.authorization.authorize_session_action": lambda *_: None,
            "openprogram.runtime.scheduler.service.list_tasks": list,
        }.items():
            monkeypatch.setattr(target, value)
        monkeypatch.setattr(lifecycle, "_actor_and_session", lambda _: ({}, HERE))
        monkeypatch.setattr(processes, "_authorize", lambda *_, **__: None)
        app = FastAPI()
        for module in (activity_runs, lifecycle, processes):
            module.register(app)
        self.routes = {route.path: route.endpoint for route in app.routes if "GET" in getattr(route, "methods", ())}

    def get(self, path, **query):
        answer = self.routes[f"/api/session/{{session_id}}/{path}"](session_id=HERE, request=SimpleNamespace(), **query)
        assert answer.status_code == 200
        return json.loads(answer.body)

    def say(self, node_id, role, after):
        self.writer.append(Call(id=node_id, role=role, created_at=T0 + self.turns * 60, predecessor=after, output=node_id))

    def admit(self, execution_id, *, parent=None, user=None, assistant=None, request=None, ended=True):
        self.store.admit_execution(
            execution_id=execution_id, session_id=HERE, revision_id="r1", input_ref="i", input_hash="h",
            entrypoint="agent", trusted_actor={"subject": "u"}, config_snapshot_ref="c", parent_execution_id=parent,
            run_id=self.store.get_execution(parent).run_id if parent else None,
            capabilities=CapabilitySet(), user_message_id=user, assistant_message_id=assistant)
        with self.store._transaction() as tables:
            tables.update("executions", {"created_at": T0 + self.turns * 60 + (0 if parent is None else 5)},
                          execution_id=execution_id)
        if ended:
            self.move(execution_id, "completed")

    def move(self, execution_id, status):
        with self.store._transaction() as tables:
            tables.update("executions", {"status": status, "status_version": lambda row: row["status_version"] + 1},
                          execution_id=execution_id)

    def turn(self, after, *, ended=True):
        number = self.turns
        self.say(f"u{number}", "user", after)
        self.say(f"a{number}", "llm", f"u{number}")
        self.admit(f"run{number}", user=f"u{number}", assistant=f"a{number}", ended=ended)
        self.turns += 1
        return f"a{number}"


@pytest.fixture
def conversation(tmp_path, monkeypatch):
    found = Conversation(tmp_path, monkeypatch)
    yield found
    found.messages.close()


def test_open_executions_are_listed_whatever_the_limit(conversation):
    head = "ROOT"
    for number in range(6):
        head = conversation.turn(head, ended=number != 1)
    conversation.admit("j_helper", parent="run2", ended=False)
    conversation.admit("inside", parent="j_helper", ended=False)

    body = conversation.get("executions", limit=0, head=None, execution_id=None)
    assert body["total"] == 8
    assert {item["id"]: (item["sub_agents"], item["parent_execution_id"]) for item in body["items"]} == {
        "run1": ([], None), "j_helper": (["j_helper"], "run2"), "inside": (["j_helper"], "j_helper")}
    ids = [item["id"] for item in conversation.get("executions", limit=2, head=None, execution_id=["run0", "nope"])["items"]]
    assert ids[0] == "j_helper" or ids[0] == "inside"
    assert set(ids) == {"j_helper", "inside", "run1", "run0"}


def test_a_listed_execution_says_its_place_among_them_all(conversation):
    head = "ROOT"
    for _ in range(5):
        head = conversation.turn(head)
    conversation.admit("j_helper", parent="run3")
    items = conversation.get("executions", limit=1, head=None, execution_id=["run0", "run3"])["items"]
    assert {item["id"]: item["number"] for item in items} == {"j_helper": 6, "run3": 4, "run0": 1}


def test_a_tasks_run_names_the_sub_agents_under_it(conversation, monkeypatch):
    from openprogram.interfaces.server.routes.execution import activity_runs, conversation_work
    from openprogram.runtime.jobs.store import save_job
    from openprogram.runtime.jobs.types import Job
    from openprogram.runtime.scheduler import service, task_activity

    conversation.turn("ROOT")
    conversation.admit("j_first", parent="run0")
    conversation.admit("j_inner", parent="j_first", ended=False)
    save_job(HERE, Job(id="j_first", parent_session_id=HERE, prompt="look", agent_id="main", label="Scout",
                       head_id="j_first_reply"))
    row = {"execution_id": "run0"}
    monkeypatch.setattr(service, "list_tasks", lambda: [{"id": "daily"}])
    monkeypatch.setattr(conversation_work, "task_belongs_to_session", lambda *_: True)
    monkeypatch.setattr(activity_runs, "_may_read", lambda *_: True)
    monkeypatch.setattr(task_activity, "read_runs", lambda *_: {})
    monkeypatch.setattr(task_activity, "page", lambda *_, **__: {"page": [dict(row)]})
    body = conversation.get("activity/tasks/{task_id}", task_id="daily")
    helpers = sorted(body["page"][0]["helpers"], key=lambda helper: helper["execution_id"])
    assert helpers == [
        {"execution_id": "j_first", "status": "completed", "name": "Scout", "head_id": "j_first_reply"},
        {"execution_id": "j_inner", "status": "queued", "name": None, "head_id": None}]


def test_each_execution_names_the_asked_branches_its_run_is_on(conversation):
    first = conversation.turn("ROOT")
    left = conversation.turn(first)
    right = conversation.turn(first)
    # A retry answers the same message off the branch.
    conversation.say("again", "llm", "u1")
    conversation.admit("retry", user="u1", assistant="again")
    conversation.admit("unsaid", user="u1", assistant="not_written")
    conversation.admit("j_helper", parent="run2")
    items = conversation.get("executions", limit=50, head=[left, right], execution_id=None)["items"]
    assert {item["id"]: item["heads"] for item in items} == {
        "run0": [left, right], "run1": [left], "run2": [right], "j_helper": [right], "retry": [], "unsaid": [left]}
    both = f"{left},{right}"
    items = conversation.get("executions", limit=50, head=[both, right], execution_id=None)["items"]
    assert {item["id"]: item["heads"] for item in items} == {
        "run0": [both, right], "run1": [both], "run2": [both, right], "j_helper": [both, right], "retry": [],
        "unsaid": [both]}


def test_what_a_schedule_started_names_its_task(conversation, monkeypatch):
    from openprogram.runtime.scheduler import task_activity

    conversation.turn("ROOT")
    conversation.turn("a0")
    conversation.admit("j_helper", parent="run1")
    monkeypatch.setattr(task_activity, "turn_of", lambda _store, execution_id: task_activity.Turn(
        source="scheduler", task_id="daily", label=None) if execution_id == "run1" else task_activity.Turn())
    items = conversation.get("executions", limit=50, head=None, execution_id=None)["items"]
    assert {item["id"]: item["scheduled_task_id"] for item in items} == {"run0": None, "run1": "daily", "j_helper": "daily"}


def python_calls(work):
    calls = 0

    def count(_frame, event, _argument):
        nonlocal calls
        calls += event == "call"

    sys.setprofile(count)
    try:
        work()
    finally:
        sys.setprofile(None)
    return calls


READS = {
    "executions": dict(limit=0, head=None, execution_id=None),
    "processes": {},
    "activity/runs": dict(head=None, offset=0, limit=50, task_id=None, chart=True),
    "activity/roster": dict(head=None),
}


def test_a_read_after_a_change_costs_the_same_in_a_long_conversation(conversation):
    """The newest run moved, then every read Activity makes runs again."""
    costs = {}
    head = "ROOT"
    for size in (60, 600):
        while conversation.turns < size:
            head = conversation.turn(head)
        newest = f"run{size - 1}"
        conversation.move(newest, "running")
        for path, query in READS.items():
            conversation.get(path, **query)
        for path, query in READS.items():
            conversation.move(newest, "running")
            costs.setdefault(path, []).append(python_calls(lambda path=path, query=query: conversation.get(path, **query)))
        conversation.move(newest, "completed")
    for path, (small, large) in costs.items():
        assert large <= small * 1.15 + 50, costs
