"""The protected form: the typed value reaches its target, and no record, event or answer has it."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import queue
import threading
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import openprogram.runtime.agent.questions as questions
import openprogram.runtime.execution as execution_module
from openprogram.runtime.execution.control import RuntimeControlService
from openprogram.runtime.execution.driver import DriverRegistry
from openprogram.runtime.execution.run_control import reset_current_execution_id, set_current_execution_id
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.runtime.permissions.approvals import secure_input, secure_relay
from openprogram.runtime.permissions.approvals.secure_input import NotFilled
from openprogram.runtime.permissions.authority import owner_authority
from openprogram.state import backend_adapter
from tests.component.execution.control.test_durable_waits import _active_execution
from tests.support.wire_frames import check_frame

SECRET = "hunter2 · 密码"
FORM = {"target": "page", "site": "accounts.example.org", "address": "https://accounts.example.org/login",
        "title": "Sign in", "insecure": False,
        "fields": [{"name": "f1", "label": "Password", "kind": "password"}]}
REQUEST = {"prompt": "To read your invoices", "secure_form": FORM}


@pytest.fixture
def run(monkeypatch, tmp_path, caplog):
    """A running execution, the frames its clients got, and the server's routes."""
    from openprogram.interfaces.server.routes.execution import lifecycle, questions as question_routes

    caplog.set_level(logging.DEBUG)
    store, attempts, execution, _attempt = _active_execution(tmp_path)
    service = RuntimeControlService(store, attempts, DriverRegistry())
    frames: list[dict] = []
    monkeypatch.setattr(execution_module, "default_store", lambda: store)
    monkeypatch.setattr(execution_module, "default_control_service", lambda: service)
    monkeypatch.setattr(questions, "_registry", questions.QuestionRegistry())
    monkeypatch.setattr("openprogram.runtime.events.emit_ws_frame", frames.append)
    monkeypatch.setattr(lifecycle, "emit_ws_frame", frames.append)
    monkeypatch.setattr(secure_input, "_LOOK_SECONDS", 0.2)
    app = FastAPI()
    app.state.owner_auth = type("OwnerAuth", (), {"authority": owner_authority("owner/install/0123456789abcdef")})()
    lifecycle.register(app)
    question_routes.register(app)
    token = set_current_execution_id(execution.execution_id)
    try:
        yield type("Run", (), {"store": store, "execution": execution, "frames": frames, "tmp": tmp_path,
                               "client": TestClient(app), "log": caplog})()
    finally:
        reset_current_execution_id(token)


class Asked:
    """``secure_input.ask`` on a thread of its own, and the frame of its form."""

    def __init__(self, run, deliver, *, look=lambda: "", stop=None, timeout=60.0, names=("f1",)) -> None:
        import contextvars

        self.run, stop = run, stop or threading.Event()
        context = contextvars.copy_context()
        self.pool = ThreadPoolExecutor(max_workers=1)
        before = len(run.frames)
        self.result = self.pool.submit(context.run, lambda: secure_input.ask(
            REQUEST, names, deliver, look=look, cancelled=stop.is_set, timeout=timeout))
        deadline = time.monotonic() + 20
        while not (shown := [frame for frame in run.frames[before:] if frame["type"] == "question.asked"]):
            assert time.monotonic() < deadline and not self.result.done(), self.result
            time.sleep(0.01)
        self.frame = shown[0]["data"]

    def post(self, values, **changes):
        body = {"type": "execution.command", "action": "execution.wait.answer", "command_id": f"c{time.monotonic_ns()}",
                "execution_id": self.frame["execution_id"], "expected_version": self.frame["expected_version"],
                "payload": {"wait_id": self.frame["id"], "generation": self.frame["wait_generation"]},
                "values": values, **changes}
        return self.run.client.post("/api/execution/wait/secure-input", json=body)

    def outcome(self):
        try:
            return self.result.result(timeout=20)
        finally:
            self.pool.shutdown()


def nowhere(run, secret: str, *texts) -> None:
    """``secret`` is in no file of the store, no frame, no log line and none of ``texts``."""
    forms = {secret, json.dumps(secret)[1:-1]}
    spoken = "\n".join([json.dumps(run.frames, ensure_ascii=False, default=str), run.log.text, *map(str, texts)])
    assert not [form for form in forms if form in spoken]
    for path in run.tmp.rglob("*"):
        if path.is_file():
            body = path.read_bytes()
            assert not [form for form in forms if form.encode() in body], path


def test_what_is_typed_reaches_its_field_and_no_record(run):
    typed = []
    asked = Asked(run, typed.append)
    assert check_frame({"type": "question.asked", "data": asked.frame}).__name__ == "QuestionAskedFrame"
    assert asked.frame["kind"] == "secure_input" and asked.frame["secure_form"] == FORM
    # A client that connects later is shown the same form.
    listed = run.client.get("/api/questions", params={"session_id": run.execution.session_id}).json()["questions"]
    assert [row["secure_form"] for row in listed] == [FORM]

    reply = asked.post({"f1": SECRET})
    assert reply.status_code == 200, reply.text
    assert asked.outcome().status == "filled"
    assert typed == [{"f1": SECRET}]
    wait = DurableWaitStore(run.store).get_wait(asked.frame["id"])
    assert wait.status.value == "resolved" and wait.answer == {"status": "filled"}
    nowhere(run, SECRET, reply.text)
    assert not secure_input._forms


def test_a_second_send_finds_the_form_closed(run):
    typed = []
    asked = Asked(run, typed.append)
    assert asked.post({"f1": SECRET}).status_code == 200
    again = asked.post({"f1": "other"})
    assert again.status_code == 409 and again.json()["command"]["rejection_code"] == "wait_not_open"
    asked.outcome()
    assert len(typed) == 1


@pytest.mark.parametrize("values, code", [
    ({}, "secure_input_incomplete"), ({"f1": ""}, "secure_input_incomplete"), ({"f1": 7}, "secure_input_incomplete"),
    ({"f1": SECRET, "f2": "x"}, "secure_input_incomplete"), ([SECRET], "secure_input_incomplete"),
    ({"f1": SECRET + "\n"}, "secure_input_not_text"), ({"f1": SECRET * 60}, "secure_input_too_long"),
])
def test_a_wrong_value_is_refused_and_the_form_stays_open(run, values, code):
    typed = []
    asked = Asked(run, typed.append)
    refused = asked.post(values)
    assert refused.status_code == 409 and refused.json()["command"]["rejection_code"] == code
    assert not typed and DurableWaitStore(run.store).get_wait(asked.frame["id"]).status.value == "open"
    nowhere(run, SECRET, refused.text)
    assert asked.post({"f1": "right"}).status_code == 200 and asked.outcome().status == "filled"


def test_a_refusal_of_the_page_keeps_the_form_or_closes_it(run):
    answers = [NotFilled("secure_input_too_long", "at most 6"), NotFilled("secure_input_moved_on", "gone", closes=True)]

    def deliver(_values):
        raise answers.pop(0)
    asked = Asked(run, deliver)
    assert asked.post({"f1": SECRET}).json()["command"]["rejection_code"] == "secure_input_too_long"
    assert not asked.result.done()
    assert asked.post({"f1": SECRET}).json()["command"]["rejection_code"] == "secure_input_moved_on"
    outcome = asked.outcome()
    assert (outcome.status, outcome.note) == ("closed", "gone")
    assert [frame for frame in run.frames if frame["type"] == "question.rejected"]


def test_an_unexpected_failure_is_reported_without_its_text(run):
    def deliver(values):
        raise RuntimeError(f"fill({values['f1']!r}) failed")
    asked = Asked(run, deliver)
    refused = asked.post({"f1": SECRET})
    assert refused.json()["command"]["rejection_code"] == "secure_input_failed"
    nowhere(run, SECRET, refused.text, asked.outcome())


def test_the_form_closes_when_its_page_moved_on_or_the_run_is_stopped(run):
    gone = {"why": ""}
    asked = Asked(run, lambda values: None, look=lambda: gone["why"])
    gone["why"] = "the page went to another address"
    outcome = asked.outcome()
    assert (outcome.status, outcome.note) == ("closed", "the page went to another address")
    late = asked.post({"f1": SECRET})
    assert late.status_code == 409 and late.json()["command"]["rejection_code"] == "wait_not_open"

    stop = threading.Event()
    asked = Asked(run, lambda values: None, stop=stop)
    stop.set()
    assert asked.outcome().status == "cancelled"
    assert Asked(run, lambda values: None, timeout=1.2).outcome().status == "timeout"

    def broken():
        raise OSError(f"cannot read {SECRET}")
    asked = Asked(run, lambda values: None, look=broken)
    assert asked.outcome().status == "closed" and SECRET not in run.log.text
    assert run.frames[-1]["type"] == "question.rejected", "no form stays that nobody waits for"


def test_declining_and_answering_like_a_question(run):
    asked = Asked(run, lambda values: None)
    command = {"type": "execution.command", "execution_id": asked.frame["execution_id"],
               "expected_version": asked.frame["expected_version"],
               "payload": {"wait_id": asked.frame["id"], "generation": asked.frame["wait_generation"]}}
    # An older client answers it as a question: the text is refused and not kept.
    refused = run.client.post("/api/execution/wait/answer", json={
        **command, "action": "execution.wait.answer", "command_id": "old",
        "payload": {**command["payload"], "answer": SECRET}})
    assert refused.json()["command"]["rejection_code"] == "invalid_wait_answer"
    for path in run.tmp.rglob("*"):
        assert not path.is_file() or SECRET.encode() not in path.read_bytes()
    declined = run.client.post("/api/execution/wait/decline", json={
        **command, "action": "execution.wait.decline", "command_id": "no",
        "payload": {**command["payload"], "reason": "I use a passkey"}})
    assert declined.status_code == 200
    outcome = asked.outcome()
    assert (outcome.status, outcome.note) == ("declined", "I use a passkey")


def test_a_run_that_changes_while_the_form_is_filled_in_still_takes_the_answer(run, monkeypatch):
    service, request = execution_module.default_control_service(), None
    request, stale = service.request_wait_answer, []

    async def raced(**command):
        if not stale:
            stale.append(True)
            raise secure_input.ExecutionConflict("stale_version", "another step was recorded")
        return await request(**command)
    monkeypatch.setattr(service, "request_wait_answer", raced)
    asked = Asked(run, lambda values: None)
    assert asked.post({"f1": SECRET}).json()["command"]["status"] == "applied" and stale
    assert asked.outcome().status == "filled"


def _in_another_process(run, tmp_path, monkeypatch) -> None:
    """The routes answer as those of a second Worker, that has the stores and not the form."""
    monkeypatch.setenv("OPENPROGRAM_DISTRIBUTED_CONTROL_PLANE", "1")
    monkeypatch.setattr(backend_adapter, "_DEFAULT_ADAPTER", backend_adapter.LocalSQLiteStateAdapter(run.tmp / "state_adapter.db"))
    submit = secure_input.submit

    def elsewhere(*args, **named):
        with monkeypatch.context() as patched:
            patched.setattr(secure_input, "_forms", {})
            submit(*args, **named)
    monkeypatch.setattr(secure_input, "submit", elsewhere)


def test_a_form_of_another_worker_is_filled_in_there(run, tmp_path, monkeypatch):
    _in_another_process(run, tmp_path, monkeypatch)
    typed, stored = [], []
    write = backend_adapter.LocalSQLiteStateAdapter.cas
    monkeypatch.setattr(backend_adapter.LocalSQLiteStateAdapter, "cas",
                        lambda self, space, key, expected, value, **more: (stored.append(value), write(self, space, key, expected, value, **more))[1])
    refusals = [NotFilled("secure_input_too_long", "at most 6")]

    def deliver(values):
        if refusals:
            raise refusals.pop()
        typed.append(values)
    asked = Asked(run, deliver)
    wrong = asked.post({"f1": SECRET, "f2": "x"})
    assert wrong.json()["command"]["rejection_code"] == "secure_input_incomplete"
    assert asked.post({"f1": SECRET}).json()["command"]["rejection_code"] == "secure_input_too_long"
    reply = asked.post({"f1": SECRET})
    assert reply.status_code == 200, reply.text
    assert asked.outcome().status == "filled" and typed == [{"f1": SECRET}]
    # What was stored on the way is sealed, and one length whatever was typed.
    assert len(stored) == 3 and len({len(value) for value in stored}) == 1
    nowhere(run, SECRET, reply.text)


def test_a_form_nobody_has_any_more_is_said_to_be_over(run, tmp_path, monkeypatch):
    """The other process ended a moment ago: its key is still there, and what is sent to it is taken back."""
    _in_another_process(run, tmp_path, monkeypatch)
    monkeypatch.setattr(secure_relay, "_TAKE_SECONDS", 0.5)
    monkeypatch.setattr(secure_relay.Receiver, "_take", lambda *_more: None)
    asked = Asked(run, lambda values: None)
    store = backend_adapter.get_state_backend_adapter()
    key = f"{asked.frame['id']}/key"
    deadline = time.monotonic() + 20
    while store.get("secure-input", key) is None:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    with monkeypatch.context() as patched:
        real = store.get
        patched.setattr(store, "get", lambda space, name: None if name.endswith("/sent") else real(space, name))
        refused = asked.post({"f1": SECRET})
    assert refused.json()["command"]["rejection_code"] == "secure_input_unavailable"
    assert store.get("secure-input", f"{asked.frame['id']}/sent") is None
    nowhere(run, SECRET, refused.text)
    asked.result.cancel()
    secure_input._forms[asked.frame["id"]].closed = "over"
    assert asked.outcome().status == "closed"
    deadline = time.monotonic() + 20
    while store.get("secure-input", key) is not None:
        assert time.monotonic() < deadline, "the key goes with its form"
        time.sleep(0.01)


def test_a_form_of_a_process_that_ended_is_not_filled_in(run, monkeypatch):
    """After the Worker started again nothing holds the page, whatever the record says."""
    asked = Asked(run, lambda values: None)
    form = secure_input._forms.pop(asked.frame["id"])
    with monkeypatch.context() as patched:
        patched.setattr(secure_relay, "send", lambda *_args: None)
        refused = asked.post({"f1": SECRET})
    assert refused.json()["command"]["rejection_code"] == "secure_input_unavailable"
    secure_input._forms[asked.frame["id"]] = form
    asked.post({"f1": SECRET})
    asked.outcome()


def test_a_malformed_or_foreign_request_is_refused_without_its_text(run):
    asked = Asked(run, lambda values: None)
    broken = run.client.post("/api/execution/wait/secure-input", content='{"values": {"f1": "' + SECRET + '"')
    assert broken.status_code == 400 and SECRET not in broken.text
    assert run.client.post("/api/execution/wait/secure-input", content=b"x" * 20_000).status_code == 413
    assert asked.post({"f1": SECRET}, execution_id="another").status_code == 404
    run.client.app.state.owner_auth = None
    assert asked.post({"f1": SECRET}).status_code in (404, 409)
    assert not asked.result.done()
    run.client.app.state.owner_auth = type("OwnerAuth", (), {"authority": owner_authority("owner/install/0123456789abcdef")})()
    asked.post({"f1": SECRET})
    asked.outcome()


def test_a_program_in_a_process_of_its_own_gets_the_value_over_its_queue(run, monkeypatch):
    """Both sides run here: the child's ``ask`` with the parent's bridge between two queues."""
    from openprogram.runtime.conversation.process_question_bridge import _bridge_question_to_parent

    to_child: queue.Queue = queue.Queue()
    answers = secure_input.ChildForms(to_child.put)
    owner = {"execution_id": run.execution.execution_id, "attempt_id": run.execution.current_attempt_id,
             "generation": run.execution.owner_lease["generation"], "producer_id": "process:1"}
    parent_forms, child_forms = {}, {}
    monkeypatch.setattr(questions, "emit_question_asked", lambda data: run.frames.append({"type": "question.asked", "data": data}))

    def to_parent(data):
        """What the parent's drain thread does, with the parent's own table of forms."""
        def handle():
            pending, lock = set(), threading.Lock()
            _bridge_question_to_parent({**data, "session_id": run.execution.session_id}, to_child, pending, lock,
                                       parent_session_id=run.execution.session_id, forms=answers, **owner)
        threading.Thread(target=handle, daemon=True).start()
    monkeypatch.setattr(secure_input, "to_parent", secure_input.ParentLink(
        questions._live_program_owner.get, to_parent, questions.get_question_registry))

    # Two processes have two tables: route each side to its own.
    class Tables(dict):
        def _own(self):
            return child_forms if threading.current_thread().name.startswith("child") else parent_forms

        def __setitem__(self, key, value):
            self._own()[key] = value

        def __getitem__(self, key):
            return self._own()[key]

        def get(self, key, default=None):
            return self._own().get(key, default)

        def pop(self, key, default=None):
            return self._own().pop(key, default)
    monkeypatch.setattr(secure_input, "_forms", Tables())
    stopped = threading.Event()

    def pump():
        registry = questions.get_question_registry()
        while not stopped.is_set():
            try:
                message = to_child.get(timeout=0.1)
            except queue.Empty:
                continue
            if not secure_input.from_parent(message, answers.answered):
                registry.deliver(message["id"], message.get("outcome"), message.get("value"))
    threading.Thread(target=pump, name="child-pump", daemon=True).start()

    typed, outcome = [], []

    def child():
        with questions.live_program_questions(**owner):
            outcome.append(secure_input.ask(REQUEST, ("f1",), typed.append, look=lambda: "", cancelled=lambda: False, timeout=30))
    asking = threading.Thread(target=child, name="child-ask", daemon=True)
    asking.start()
    deadline = time.monotonic() + 20
    while not (shown := [frame["data"] for frame in run.frames if frame["type"] == "question.asked"]):
        assert time.monotonic() < deadline and asking.is_alive()
        time.sleep(0.01)
    client = Asked.__new__(Asked)
    client.run, client.frame = run, shown[0]
    assert client.frame["secure_form"] == FORM
    reply = client.post({"f1": SECRET})
    assert reply.status_code == 200, reply.text
    asking.join(20)
    stopped.set()
    assert typed == [{"f1": SECRET}] and outcome[0].status == "filled"
    nowhere(run, SECRET, reply.text)


