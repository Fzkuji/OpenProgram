"""Offline checks of the real sessions command parser and Worker HTTP boundary."""

from contextlib import nullcontext
import json
from types import SimpleNamespace
import urllib.request

from fastapi import FastAPI
import pytest

from openprogram.interfaces.cli.commands.conversations import chat, sessions, watch
from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.server.routes import sessions as routes
from openprogram.runtime import execution, jobs
from openprogram.runtime.conversation.peer_agents import dispatch
from openprogram.runtime.execution.model import CommandKind, CommandStatus, ExecutionStatus
from openprogram.runtime.jobs.types import Job, JobStatus
from openprogram.state.store.session.session_store import SessionStore

SID = "local_aaaa1111"
OTHER = "local_bbbb2222"
RUN = "exec_demo"
RESOLVE_ENDPOINT = sessions._try_worker_endpoint
DISPATCH = dispatch.deliver


@pytest.fixture(scope="module")
def parser():
    return build_parser()


@pytest.fixture()
def context(tmp_path, monkeypatch, parser, capsys):
    db = SessionStore(tmp_path / "sessions")
    db.create_session(SID, "main", title="First")
    db.create_session(OTHER, "main", title="Second")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    endpoint = SimpleNamespace(base_url="http://fixture.invalid", scheme="http", host="fixture.invalid",
                               authorization_header="local fixture")
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: endpoint)
    local = []
    monkeypatch.setattr(chat, "_cmd_cli_chat", lambda **kw: local.append(kw))

    def call(verb, target=SID, *options):
        args = parser.parse_args(["sessions", verb, target, *(["hello"] if verb == "send" else []), *options, "--json"])
        if verb == "send":
            result = sessions._cmd_session_send(args, parser)
        elif verb == "watch":
            result = watch._cmd_session_watch(args)
        else:
            result = getattr(sessions, "_cmd_session_" + verb)(args)
        return result, json.loads(capsys.readouterr().out or "{}")

    return SimpleNamespace(db=db, call=call, local=local)


@pytest.fixture()
def worker(context, as_owner, monkeypatch):
    app = FastAPI()
    routes.register(app)
    client = as_owner(app)
    record = SimpleNamespace(execution_id=RUN, session_id=SID, status=ExecutionStatus.COMPLETED,
                             status_version=1, reason_code=None)
    source = SimpleNamespace(execution_id=RUN, session_id=SID, assistant_message_id="answer")
    command = SimpleNamespace(command_id="cmd", execution_id=RUN, status=CommandStatus.APPLIED, kind=CommandKind.STEER)
    store = SimpleNamespace(get_execution=lambda rid: record if rid == RUN else None,
                            list_nonterminal=lambda **kw: [],
                            ending_owed=lambda rid: None,
                            get_command=lambda cid: command if cid == "cmd" else None,
                            get_execution_input=lambda rid: source if rid == RUN else None)
    monkeypatch.setattr(execution, "default_store", lambda: store)
    job = Job(id="j_demo", parent_session_id=SID, prompt="hello", agent_id="main",
              status=JobStatus.COMPLETED, result_text="delivered")
    runner = SimpleNamespace(get_job=lambda rid: job if rid == job.id else None, await_job=lambda *a, **kw: job)
    monkeypatch.setattr(jobs, "get_runner", lambda: runner)
    monkeypatch.setattr("openprogram.runtime.jobs.notices.consume", lambda job: None)
    deliveries = []
    ctx = SimpleNamespace(**vars(context), client=client, store=store, source=source, record=record, job=job,
                          runner=runner, requests=[], deliveries=deliveries, lose_response=False,
                          admission=dispatch.DeliveryAdmission("delivered", SID, "", "j_demo"),
                          delivery="[delivered] execution_id=j_demo target=" + SID)

    def deliver(**kw):
        deliveries.append(kw)
        if ctx.admission is not None:
            kw["on_admitted"](ctx.admission)
        return ctx.delivery

    def open_request(request, timeout):
        ctx.requests.append(request)
        response = client.request(request.method, request.selector, content=request.data,
                                  headers={"content-type": "application/json"})
        if ctx.lose_response:
            raise TimeoutError("reply lost after Worker dispatch")
        return nullcontext(SimpleNamespace(status=response.status_code, read=lambda: response.content))

    monkeypatch.setattr(dispatch, "deliver", deliver)
    monkeypatch.setattr(urllib.request, "build_opener", lambda *a: SimpleNamespace(open=open_request))
    yield ctx
    client.close()


def test_one_admission_even_when_the_response_is_lost(worker):
    worker.lose_response = True
    code, payload = worker.call("send", SID, "--from", OTHER, "--steer")
    assert len(worker.requests) == len(worker.deliveries) == 1
    request = worker.deliveries[0]
    assert (request["run_session"], request["sid"], request["steer"]) == (SID, OTHER, True)
    assert worker.local == []
    assert code == 1 and "unconfirmed" in payload["error"].lower()


def test_real_send_wait_and_no_wait_carry_the_delivery_id(worker):
    code, result = worker.call("send")
    assert (code, result["status"], result["execution_id"], result["reply"]) == (0, "replied", "j_demo", "delivered")
    code, result = worker.call("send", SID, "--no-wait")
    assert (code, result["status"], result["execution_id"]) == (0, "delivered", "j_demo")
    assert len(worker.deliveries) == 2 and worker.local == []


@pytest.mark.parametrize("verb", ["send", "stop", "read", "watch"])
@pytest.mark.parametrize("reply", [(0, None), (200, None), (200, {}), (401, {"error": "unauthorized"}),
                                    (403, []), (200, {"ok": False, "error": "refused"})])
def test_an_attempted_request_never_falls_back_or_claims_success(context, monkeypatch, verb, reply):
    def unexpected(*a, **kw):
        pytest.fail("a Worker request must not run again or read a stale local result")

    monkeypatch.setattr(sessions, "_worker_http", lambda *a, **kw: reply)
    monkeypatch.setattr(routes, "read_target_summary", unexpected)
    monkeypatch.setattr(routes, "_cross_stop_sync", unexpected)
    monkeypatch.setattr(routes, "latest_reply_for_session", unexpected)
    code, payload = context.call(verb)
    assert not context.local
    assert code == 1 and payload["error"]


@pytest.mark.parametrize(("verb", "result"), [
    ("send", {"status": "replied", "target_session_id": OTHER, "execution_id": RUN, "reply": "wrong"}),
    ("send", {"status": "replied", "target_session_id": SID, "reply": "no admission"}),
    ("read", {"kind": "transcript", "session_id": OTHER, "status": "idle", "transcript": "wrong"}),
    ("watch", {"kind": "session", "session_id": OTHER, "status": "idle", "reply": "wrong"}),
    ("stop", {"kind": "session", "session_id": OTHER, "stopped_count": 1}),
    ("stop", {"kind": "session", "session_id": SID, "stopped_count": True}),
])
def test_mismatched_or_incomplete_receipts_are_not_success(context, monkeypatch, verb, result):
    monkeypatch.setattr(sessions, "_worker_http", lambda *a, **kw: (200, {"ok": True, **result}))
    code, payload = context.call(verb)
    assert code == 1 and payload["error"] and "wrong" not in str(payload)


@pytest.mark.parametrize("option", ["--from", "--steer", "--no-wait"])
def test_offline_mode_must_not_change_the_delivery_kind(context, monkeypatch, option):
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: None)
    options = [option, OTHER] if option == "--from" else [option]
    code, payload = context.call("send", SID, *options)
    assert code and payload["error"] and not context.local


def test_waiting_for_a_specific_execution_does_not_return_a_newer_turn(worker):
    for mid, text in (("answer", "the answer"), ("later", "unrelated")):
        worker.db.append_after_head(SID, {"id": mid, "role": "assistant", "content": text})
    code, result = worker.call("watch", RUN)
    assert (code, result["head_id"], result["reply"]) == (0, "answer", "the answer")
    worker.source.assistant_message_id = "missing"
    code, result = worker.call("watch", RUN)
    assert code and "unrelated" not in str(result)


@pytest.mark.parametrize("terminal", [ExecutionStatus.CANCELLED, ExecutionStatus.INTERRUPTED, ExecutionStatus.FAILED])
def test_steering_and_watching_an_unsuccessful_turn_are_not_a_reply(worker, terminal):
    worker.db.append_after_head(SID, {"id": "old", "role": "assistant", "content": "older"})
    worker.record.status = terminal
    worker.admission = dispatch.DeliveryAdmission("steering", SID, "old", RUN, "cmd")
    for verb, target in (("send", SID), ("watch", RUN), ("read", RUN)):
        code, result = worker.call(verb, target)
        assert code == 1 and "older" not in str(result)
        assert result.get("status") != "replied"


def test_failed_stop_of_one_execution_does_not_cancel_its_peers_or_archive(worker, monkeypatch):
    from openprogram.runtime.execution.run_control import cancellation

    worker.record.status = ExecutionStatus.RUNNING
    cancelled = []

    async def unavailable(**kw):
        raise RuntimeError("could not confirm the stop")

    control = SimpleNamespace(request_cancel=unavailable)
    monkeypatch.setattr(execution, "default_control_service", lambda: control)
    monkeypatch.setattr(cancellation, "_canonical_control_service", lambda rid: control)
    monkeypatch.setattr(cancellation, "cancel_session_executions", lambda sid: cancelled.append(sid) or [OTHER])
    code, result = worker.call("stop", RUN, "--archive")
    assert not cancelled and not worker.db.get_session_meta(SID).get("archived")
    assert code == 1 and result["error"]


def test_terminal_execution_cannot_be_reported_as_stopped(worker):
    code, result = worker.call("stop", RUN)
    assert code == 1 and result["stopped"] is False


@pytest.mark.parametrize("verb", ["send", "stop", "read", "watch", "delete", "new", "update", "list", "branches",
                                  "merge", "archive", "import"])
@pytest.mark.parametrize("problem", ["auth", "lost"])
def test_authenticated_worker_operations_do_not_switch_to_local(context, monkeypatch, parser, capsys, verb, problem):
    from openprogram.host.security import backend_endpoint
    from openprogram.interfaces.cli.commands.conversations import listing, subagent
    from openprogram.state.store.session import external_import

    def denied():
        raise backend_endpoint.OwnerAuthError("invalid Worker credentials")

    def unexpected(*a, **kw):
        pytest.fail("unexpected local operation")

    def lost(*a, **kw):
        assert problem == "lost"
        return 0, None

    monkeypatch.setattr(backend_endpoint, "resolve_backend_endpoint", denied)
    if problem == "auth":
        monkeypatch.setattr(sessions, "_try_worker_endpoint", RESOLVE_ENDPOINT)
    monkeypatch.setattr(sessions, "_worker_http", lost)
    for name in ("create_configured_session", "update_configured_session", "list_sessions_summary",
                 "list_branches_summary", "read_target_summary", "latest_reply_for_session", "_cross_stop_sync"):
        monkeypatch.setattr(routes, name, unexpected)
    monkeypatch.setattr("openprogram.runtime.conversation.peer_agents.merge.process_merge_turn", unexpected)
    monkeypatch.setattr(context.db, "set_archived", unexpected)
    monkeypatch.setattr(context.db, "delete_session", unexpected)
    if verb in ("archive", "import"):
        monkeypatch.setattr(external_import, "list_candidates", lambda *a, **kw: [{"state": "new", "path": "temp"}])
        monkeypatch.setattr(external_import, "import_transcripts", unexpected)
        with pytest.raises(SystemExit) as exit_info:
            if verb == "archive":
                sessions._cmd_session_archive(SID, True)
            else:
                sessions._cmd_sessions_import([])
        assert exit_info.value.code == 1
        assert capsys.readouterr().err
        return

    if verb == "new":
        code = sessions._cmd_session_new(as_json=True)
    elif verb == "delete":
        code = sessions._cmd_session_delete(SID, force=True, yes=True, as_json=True)
    elif verb == "branches":
        args = SimpleNamespace(session_id=SID, branches_verb="list", json=True)
        code = sessions._cmd_session_branches(args, parser)
    elif verb == "list":
        code = listing._cmd_chat_sessions(as_json=True)
    elif verb == "merge":
        code, payload = subagent.run_merge_via_worker_or_local(target=SID, branches=[OTHER], message="merge")
        assert code == 1 and payload["error"]
        return
    else:
        code, payload = context.call(verb)
        assert not context.local and code == 1 and payload["error"]
        return
    assert code == 1 and json.loads(capsys.readouterr().out)["error"]


@pytest.mark.parametrize("options", [("--standalone", "--from", OTHER), ("--output-format", "stream-json", "--steer"),
                                     ("--output-format", "stream-json", "--no-wait")])
def test_direct_print_modes_cannot_drop_delivery_options(context, options):
    code, payload = context.call("send", SID, *options)
    assert code and payload["error"] and not context.local


def test_offline_stored_read_and_simple_send_preserve_the_requested_target(context, monkeypatch):
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: None)
    context.db.append_after_head(SID, {"id": "answer", "role": "assistant", "content": "example"})
    code, payload = context.call("read")
    assert code == 0 and payload["session_id"] == SID and "example" in payload["transcript"]
    code, _ = context.call("send")
    assert code == 0 and context.local == [
        {"oneshot": "hello", "resume": SID, "tui": False, "standalone": True, "output_format": "json", "wait_timeout": 300}
    ]
    for verb in ("watch", "stop"):
        code, result = context.call(verb)
        assert code and result["error"]


@pytest.mark.parametrize("delivery, admission", [
    ("", None), ("ok", None), ("[delivered] target=" + SID, ("delivered", SID, "", "")),
    ("[queued] execution_id=missing target=" + SID, ("queued", SID, "", "missing")),
    ("[delivered] execution_id=j_demo target=" + OTHER, ("delivered", OTHER, "", "j_demo")),
    ("[delivered] execution_id=j_demo target=" + SID, ("delivered", SID, "other", "j_demo")),
])
@pytest.mark.parametrize("options", [(), ("--no-wait",)])
def test_incomplete_or_different_admission_is_not_acknowledged(worker, delivery, admission, options):
    worker.admission = dispatch.DeliveryAdmission(*admission) if admission else None
    worker.delivery = delivery
    code, payload = worker.call("send", SID, *options)
    assert code == 1 and payload["error"] and not worker.local


def test_owned_job_required_before_reporting_a_reply(worker):
    worker.job.parent_session_id = OTHER
    code, payload = worker.call("send")
    assert code == 1 and "delivered" not in str(payload)


def test_an_unsettled_ending_times_out_without_a_reply_or_another_delivery(worker, monkeypatch):
    waited = []

    def unsettled(store, rid, *, timeout):
        assert store is worker.store and rid == RUN
        assert 0 <= timeout <= 1
        waited.append(rid)
        return False

    monkeypatch.setattr("openprogram.runtime.execution.event_effects.wait_until_settled", unsettled)
    worker.db.append_after_head(SID, {"id": "answer", "role": "assistant", "content": "not ready"})
    worker.admission = dispatch.DeliveryAdmission("steering", SID, "answer", RUN, "cmd")
    code, sent = worker.call("send", SID, "--steer", "--timeout", "1")
    assert code == 1 and sent["command_id"] == "cmd"
    watched = worker.client.post("/api/sessions/cross/watch", json={"target": RUN, "timeout": 1}).json()
    for result in (sent, watched):
        assert result["execution_id"] == RUN and result["reply"] is None
        assert result["status"] == "timeout" and result["timed_out"] is True
    assert waited == [RUN, RUN]
    assert len(worker.deliveries) == 1 and not worker.local


def test_steered_result_is_bound_to_the_admitted_execution(worker):
    worker.admission = dispatch.DeliveryAdmission("steering", SID, "later", RUN, "cmd")
    worker.db.append_after_head(SID, {"id": "answer", "role": "assistant", "content": "mine"})
    worker.db.append_after_head(SID, {"id": "later", "role": "assistant", "content": "different"})
    code, payload = worker.call("send", SID, "--steer")
    assert code == 0 and payload["reply"] == "mine"
    worker.source.session_id = OTHER
    code, payload = worker.call("send", SID, "--steer")
    assert code == 1 and payload["error"] and not worker.local


@pytest.mark.parametrize("command_status", ["accepted", "applying", "rejected", "unknown", "wrong_owner"])
def test_steer_must_be_consumed_by_this_execution_before_reporting_reply(worker, monkeypatch, command_status):
    from openprogram.runtime.conversation.peer_agents import inbox, steer

    monkeypatch.setattr(dispatch, "deliver", DISPATCH)
    monkeypatch.setattr(inbox, "target_busy", lambda *a: True)
    monkeypatch.setattr(inbox, "enqueue", lambda *a, **kw: None)
    monkeypatch.setattr(steer, "spawned_running_job", lambda *a: None)
    monkeypatch.setattr(steer, "active_steerable_execution", lambda *a, **kw: RUN)
    monkeypatch.setattr(steer, "submit", lambda *a, **kw: "cmd")
    worker.db.append_after_head(SID, {"id": "answer", "role": "assistant", "content": "unrelated"})
    def command(cid):
        assert cid == "cmd"
        if command_status == "unknown":
            return None
        wrong = command_status == "wrong_owner"
        return SimpleNamespace(command_id=cid, execution_id="exec_other" if wrong else RUN,
                               kind=CommandKind.STEER, status=CommandStatus.APPLIED if wrong else CommandStatus(command_status))
    worker.store.get_command = command
    code, payload = worker.call("send", SID, "--steer")
    assert code == 1 and "unrelated" not in str(payload) and not worker.local


def test_explicit_standalone_does_not_contact_a_worker(context, monkeypatch):
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: pytest.fail("explicit standalone"))
    code, _ = context.call("send", SID, "--standalone")
    assert code == 0 and context.local == [
        {"oneshot": "hello", "resume": SID, "tui": False, "standalone": True, "output_format": "json", "wait_timeout": 300}
    ]


def test_branch_stop_does_not_expand_to_the_foreground_session(worker, monkeypatch):
    from openprogram.runtime.execution.run_control import cancellation
    from openprogram.runtime.jobs import store as job_store

    worker.db.append_after_head(SID, {"id": "main", "role": "assistant", "content": "main"})
    monkeypatch.setattr(job_store, "list_jobs", lambda sid: [])
    worker.store.list_nonterminal = lambda **kw: []
    stopped = []
    monkeypatch.setattr(cancellation, "cancel_session_executions", lambda sid: stopped.append(sid) or [OTHER])
    code, payload = worker.call("stop", SID + ":main")
    assert not stopped and code == 1 and payload["stopped_count"] == 0


@pytest.mark.parametrize("result", ["cancelled", "cancelling", "completed", "recovery", "wrong_owner"])
def test_single_execution_stop_requires_its_own_accepted_result(worker, monkeypatch, result):
    from openprogram.runtime.execution.run_control import cancellation

    worker.record.status = ExecutionStatus.RUNNING
    stopped = []

    def cancel(rid):
        stopped.append(rid)
        return {"execution_id": rid, "session_id": OTHER if result == "wrong_owner" else SID,
                "status": "completed" if result == "completed" else "cancelled" if result == "cancelled" else "cancelling",
                "recovery_required": result == "recovery"}

    monkeypatch.setattr(cancellation, "cancel_execution", cancel)
    monkeypatch.setattr(cancellation, "cancel_session_executions", lambda sid: pytest.fail("unscoped stop"))
    code, payload = worker.call("stop", RUN)
    assert stopped == [RUN]
    if result in ("cancelled", "cancelling"):
        assert code == 0 and payload["stopped"] is True
    else:
        assert code == 1 and not payload.get("stopped")


def test_session_close_stops_only_confirmed_targets(worker, monkeypatch):
    from openprogram.runtime.conversation.peer_agents import inbox
    from openprogram.runtime.execution.run_control import cancellation

    monkeypatch.setattr(inbox, "clear", lambda *a, **kw: 0)
    monkeypatch.setattr(cancellation, "cancel_session_executions", lambda sid: [
        {"execution_id": RUN, "session_id": sid, "status": "cancelling"},
    ])
    code, result = worker.call("stop")
    assert code == 0 and result["stopped_count"] == 1


def test_remote_update_list_and_read_use_the_worker(worker, monkeypatch, capsys):
    from openprogram.interfaces.cli.commands.conversations import listing

    code, result = worker.call("update", SID, "--title", "Changed")
    assert code == 0 and result["session_id"] == SID and result["changes"] == ["title"]
    assert listing._cmd_chat_sessions(as_json=True) == 0
    assert {r["id"] for r in json.loads(capsys.readouterr().out)["sessions"]} == {SID, OTHER}
    code, result = worker.call("read", SID)
    assert code == 0 and result["session_id"] == SID and result["kind"] == "transcript"
    assert len(worker.requests) == 3


def test_real_dispatch_acknowledges_once_if_http_reply_is_lost(worker, monkeypatch):
    from openprogram.runtime.conversation.peer_agents import inbox

    submitted = []
    monkeypatch.setattr(dispatch, "deliver", DISPATCH)
    monkeypatch.setattr(inbox, "target_busy", lambda *a: False)
    monkeypatch.setattr(jobs.types, "mint_job_id", lambda: "j_demo")
    monkeypatch.setattr(inbox, "drain", lambda sid: inbox.discard_job(sid, "j_demo"))
    worker.runner.admit_job_entity = lambda job, **kw: submitted.append(job)
    code, result = worker.call("send", SID, "--from", OTHER)
    assert (code, result["status"], result["execution_id"]) == (0, "replied", "j_demo")
    assert len(submitted) == 1
    worker.lose_response = True
    code, result = worker.call("send", SID, "--from", OTHER)
    assert code == 1 and "unconfirmed" in result["error"]
    assert len(submitted) == len(worker.requests) == 2 and not worker.local
    assert all(job.parent_session_id == SID and job.caller_session_id == OTHER for job in submitted)


def test_a_steer_and_its_fallback_share_the_admitted_command_id(worker, monkeypatch):
    from openprogram.runtime.conversation.peer_agents import inbox, steer

    queued = []
    monkeypatch.setattr(dispatch, "deliver", DISPATCH)
    monkeypatch.setattr(inbox, "target_busy", lambda *a: True)
    monkeypatch.setattr(inbox, "enqueue", lambda sid, **kw: queued.append((sid, kw["steer"])))
    monkeypatch.setattr(steer, "spawned_running_job", lambda *a: None)
    monkeypatch.setattr(steer, "active_steerable_execution", lambda *a, **kw: RUN)
    monkeypatch.setattr(steer, "submit", lambda *a, **kw: "cmd")
    worker.db.append_after_head(SID, {"id": "answer", "role": "assistant", "content": "correct"})
    code, payload = worker.call("send", SID, "--steer")
    assert code == 0 and payload["reply"] == "correct"
    assert queued == [(SID, {"command_id": payload["command_id"], "execution_id": payload["execution_id"]})]


def test_running_execution_uses_only_its_own_questions(worker, monkeypatch):
    from openprogram.runtime.execution.waits import DurableWaitStore

    calls = []
    worker.record.status = ExecutionStatus.PAUSED
    def questions(self, **filters):
        calls.append(filters)
        return [SimpleNamespace(kind="ask", request={"prompt": "this question" if filters.get("execution_id") == RUN else "other"})]

    monkeypatch.setattr(DurableWaitStore, "list_open", questions)
    code, payload = worker.call("watch", RUN)
    assert calls == [{"session_id": SID, "execution_id": RUN}]
    assert code == 3 and payload["question"] == "this question"


@pytest.mark.parametrize("status", [JobStatus.CANCELLED, JobStatus.ERRORED])
def test_stopped_and_failed_jobs_are_not_successful_turns(worker, status):
    worker.job.status = status
    for verb, target in (("send", SID), ("watch", worker.job.id), ("read", worker.job.id)):
        code, result = worker.call(verb, target)
        assert code == 1 and result["failed"] is True and not result.get("reply")


def test_update_and_delete_validate_the_ack_before_reporting_success(context, monkeypatch, capsys):
    requests = []
    def wrong(endpoint, method, path, body, **kw):
        requests.append(body)
        return 200, {"session_id": OTHER, "deleted": True, "changes": ["title"]}

    monkeypatch.setattr(sessions, "_worker_http", wrong)
    assert sessions._cmd_session_delete(SID, force=True, as_json=True, yes=True) == 1
    assert "unconfirmed" in json.loads(capsys.readouterr().out)["error"]
    code, result = context.call("update", SID, "--title", "New")
    assert code == 1 and result["error"] and len(requests) == 2
    assert context.db.get_session_meta(SID)["title"] == "First"


def test_session_flags_cannot_archive_or_send_on_behalf_of_a_different_target(worker):
    response = worker.client.post("/api/sessions/cross/stop", json={"target": RUN, "archive": "false"})
    assert response.status_code == 400 and not worker.db.get_session_meta(SID).get("archived")
    code, result = worker.call("send", SID, "--from", OTHER + ":wrong")
    assert code == 1 and result["error"] and not worker.deliveries


def test_invalid_head_must_not_be_resolved_again_as_a_title(worker):
    worker.db.update_session(OTHER, title=SID + ":missing")
    for verb in ("send", "read", "watch", "stop"):
        code, result = worker.call(verb, SID + ":missing")
        assert code == 1 and result["error"]
    assert not worker.deliveries


def test_an_unavailable_read_head_does_not_return_an_unrelated_transcript(worker):
    worker.db.append_after_head(SID, {"id": "answer", "role": "assistant", "content": "here"})
    worker.db.append_after_head(OTHER, {"id": "wrong", "role": "assistant", "content": "elsewhere"})
    code, result = worker.call("read", SID, "--head", "wrong")
    assert code == 1 and result["error"] and "transcript" not in result


def test_stream_print_delegates_endpoint_selection_only_once(context, monkeypatch):
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: pytest.fail("print mode owns endpoint selection"))
    code, _ = context.call("send", SID, "--output-format", "stream-json")
    assert code == 0 and context.local == [
        {"oneshot": "hello", "resume": SID, "tui": False, "output_format": "stream-json", "wait_timeout": 300}
    ]


@pytest.mark.parametrize("verb", ["read", "watch", "stop"])
@pytest.mark.parametrize("rid", ["exec_" + "a" * 32, "j_" + "b" * 16])
def test_explicit_execution_id_is_never_rewritten_to_a_session_title(context, parser, rid, verb):
    from openprogram.interfaces.cli.commands.conversations.targets import resolve_arguments

    context.db.update_session(OTHER, title=rid)
    args = parser.parse_args(["sessions", verb, rid, "--json"])
    assert resolve_arguments(args) is None
    assert args.target == rid


@pytest.mark.parametrize("rid", ["j_" + "a" * 14, "exec_" + "b" * 64, "local_" + "f" * 10])
def test_missing_identifiers_do_not_resolve_as_other_conversations(worker, parser, rid, monkeypatch):
    from openprogram.interfaces.cli.commands.conversations.targets import resolve_arguments
    from openprogram.runtime.execution.run_control import cancellation

    monkeypatch.setattr(cancellation, "cancel_session_executions", lambda sid: pytest.fail("wrong session stop"))
    worker.db.update_session(OTHER, title=rid)
    for verb in ("read", "watch", "stop", "send"):
        args = parser.parse_args(["sessions", verb, rid, "--json"])
        assert resolve_arguments(args) is None
        assert getattr(args, "target", getattr(args, "session_id", None)) == rid
        code, payload = worker.call(verb, rid)
        assert code == 1 and payload["error"]
    worker.db.update_session(OTHER, title=rid + ":elsewhere")
    code, payload = worker.call("stop", rid + ":elsewhere")
    assert code == 1 and payload["error"]
    assert not worker.deliveries


def test_ordinary_names_still_resolve_to_the_intended_session(worker, parser):
    from openprogram.interfaces.cli.commands.conversations.targets import resolve_arguments

    for name in ("First", SID.removeprefix("local_")[:4]):
        args = parser.parse_args(["sessions", "read", name, "--json"])
        assert resolve_arguments(args) is None and args.target == SID
    code, payload = worker.call("read", "First")
    assert code == 0 and payload["session_id"] == SID


def test_standalone_cannot_bypass_non_addressable_session(context, monkeypatch):
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: None)
    context.db.update_session(SID, agent_trial=True)
    code, result = context.call("send", SID, "--standalone")
    assert code and result["error"] and not context.local


def test_exact_stop_uses_the_real_durable_control_and_leaves_the_other_run(worker, tmp_path, monkeypatch):
    from openprogram.runtime.execution import AttemptStore, DriverRegistry, ExecutionStore, RuntimeControlService

    store = ExecutionStore(tmp_path / "execution.db")
    revision = store.create_revision(manifest={"entrypoint": "chat"})
    for index, rid in enumerate((RUN, "exec_peer")):
        store.admit_execution(
            execution_id=rid, run_id=f"run{index}", session_id=SID, revision_id=revision.revision_id,
            input_ref="blob:input", input_hash="input-hash", entrypoint="chat", trusted_actor={"subject": "owner"},
            config_snapshot_ref="blob:config", user_message_id=f"user{index}", assistant_message_id=f"assistant{index}",
        )
    service = RuntimeControlService(store, AttemptStore(store), DriverRegistry())
    monkeypatch.setattr(execution, "default_store", lambda: store)
    monkeypatch.setattr(execution, "default_control_service", lambda: service)
    monkeypatch.setattr("openprogram.runtime.jobs.runner.runner_for_execution_store", lambda _store: None)
    code, result = worker.call("stop", RUN)
    assert code == 0 and result["execution_id"] == RUN and result["stopped"] is True
    assert store.get_execution(RUN).status == ExecutionStatus.CANCELLED
    assert store.get_execution("exec_peer").status == ExecutionStatus.QUEUED
    code, result = worker.call("stop", RUN)
    assert code == 1 and result["stopped"] is False
    assert store.get_execution("exec_peer").status == ExecutionStatus.QUEUED


def test_active_execution_blocks_cli_delete_before_the_write(worker, monkeypatch, capsys):
    worker.record.status = ExecutionStatus.RUNNING
    worker.store.list_nonterminal = lambda *, session_id: [worker.record] if session_id == SID else []
    assert sessions._cmd_session_delete(SID, as_json=True, yes=True) == 1
    assert "active" in json.loads(capsys.readouterr().out)["error"]
    assert not worker.requests and worker.db.get_session_meta(SID)


def test_job_cancel_without_an_accepted_intent_leaves_the_inbox_alone(worker, monkeypatch):
    from openprogram.runtime.conversation.peer_agents import inbox

    worker.job.status = JobStatus.RUNNING
    worker.runner._cancel_cascade = lambda *a, **kw: worker.job
    discarded = []
    monkeypatch.setattr(inbox, "discard_job", lambda sid, rid: discarded.append((sid, rid)))
    code, payload = worker.call("stop", worker.job.id)
    assert code == 1 and payload["error"] and not discarded
    worker.job.cancel_requested_at = 1.0
    code, payload = worker.call("stop", worker.job.id)
    assert code == 0 and payload["stopped"] is True and discarded == [(SID, worker.job.id)]


def test_assistant_text_blocks_are_read_only_from_the_named_execution(worker):
    worker.db.append_after_head(SID, {"id": "answer", "role": "assistant", "execution_id": RUN,
                                     "content": [{"type": "text", "text": "first"}, {"type": "tool_use"},
                                                 {"type": "text", "text": "second"}]})
    code, result = worker.call("watch", RUN)
    assert code == 0 and result["reply"] == "first\n\nsecond"


def test_steered_reply_requires_a_matching_execution_id_on_the_message(worker):
    worker.db.append_after_head(SID, {"id": "answer", "role": "assistant", "execution_id": "exec_someone_else",
                                     "content": "unrelated"})
    code, result = worker.call("watch", RUN)
    assert code == 1 and result["error"] and "unrelated" not in str(result)


def test_a_stale_or_invalid_discard_count_is_not_a_success(context, monkeypatch):
    payload = {"ok": True, "kind": "session", "session_id": SID,
               "stopped_count": 0, "archived": False, "discarded_inbox": True}
    monkeypatch.setattr(sessions, "_worker_http", lambda *a, **kw: (200, payload))
    code, result = context.call("stop")
    assert code == 1 and result["error"]


def test_job_from_another_caller_cannot_supply_the_result(worker):
    worker.job.caller_session_id = "someone_else"
    code, result = worker.call("send", SID, "--from", OTHER)
    assert code == 1 and result["error"] and worker.job.result_text not in str(result)


@pytest.mark.parametrize("returned", ["another", None, "", True])
def test_read_rejects_a_receipt_from_the_wrong_pinned_head(context, monkeypatch, returned):
    receipt = {"ok": True, "kind": "transcript", "session_id": SID, "status": "idle",
               "head_id": returned, "transcript": "wrong branch"}
    monkeypatch.setattr(sessions, "_worker_http", lambda *a, **kw: (200, receipt))
    code, result = context.call("read", SID, "--head", "requested")
    assert code == 1 and result["error"] and "wrong branch" not in str(result)


@pytest.mark.parametrize("verb", ["send", "read"])
@pytest.mark.parametrize("returned", [None, "", True])
def test_explicit_branch_requires_a_confirmed_head(context, monkeypatch, verb, returned):
    receipt = ({"ok": True, "status": "replied", "target_session_id": SID, "execution_id": RUN, "reply": "wrong"}
               if verb == "send" else
               {"ok": True, "kind": "transcript", "session_id": SID, "status": "idle", "transcript": "wrong"})
    monkeypatch.setattr(sessions, "_worker_http", lambda *a, **kw: (200, {**receipt, "head_id": returned}))
    code, result = context.call(verb, SID + ":requested")
    assert code == 1 and result["error"] and "wrong" not in str(result)
    assert not context.local


def test_explicit_head_pins_a_read_but_branch_addresses_can_advance(worker):
    worker.db.append_after_head(SID, {"id": "requested", "role": "assistant", "content": "start"})
    worker.db.append_after_head(SID, {"id": "latest", "role": "assistant", "content": "later"})
    code, result = worker.call("read", SID, "--head", "requested")
    assert code == 0 and result["head_id"] == "requested" and "later" not in result["transcript"]
    branch = SID + ":requested"
    code, result = worker.call("read", branch)
    assert code == 0 and result["head_id"] == "latest" and "later" in result["transcript"]
    worker.admission = dispatch.DeliveryAdmission("delivered", SID, "latest", "j_demo")
    worker.job.head_id = "new_reply"
    code, result = worker.call("send", branch)
    assert code == 0 and result["head_id"] == "new_reply" and result["reply"] == "delivered"


@pytest.fixture
def send_print(tmp_path, monkeypatch, parser, capsys):
    """Send through the real sessions parser, print relay and final JSON record."""
    db = SessionStore(tmp_path / "stream-sessions")
    db.create_session(SID, "main", title="First")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(sessions, "_try_worker_endpoint", lambda: pytest.fail("print resolves its own Worker"))

    def invoke(*options, prompt="hello"):
        args = parser.parse_args(["sessions", "send", SID, prompt, "--output-format", "stream-json", *options])
        code = sessions._cmd_session_send(args, parser)
        output = capsys.readouterr()
        lines = [json.loads(row) for row in output.out.splitlines()]
        assert lines[-1]["type"] == "result"
        return code, lines[-1]["data"]

    try:
        yield invoke
    finally:
        db.close()


@pytest.mark.parametrize("seconds,expected", [(1, 1), (4, 0)])
def test_stream_send_bounds_the_reply_wait_without_cancelling(send_print, monkeypatch, seconds, expected):
    from tests.component.cli.test_print_admission import Socket

    class DelayedSocket(Socket):
        def recv(self, timeout):
            if not self.frames and self.clock >= 3:
                self.response("result", msg_id="u1", content="my reply")
            return super().recv(timeout)

    socket = DelayedSocket(lambda ws, _: ws.ack())
    socket.bind(monkeypatch)
    code, final = send_print("--wait", "--timeout", str(seconds))
    assert code == expected
    assert socket.closed and socket.clock == min(seconds, 3)
    assert len(socket.sent) == 1 and socket.command["action"] == "chat"
    assert final["execution_id"] == "e1" and final["client_request_id"] == socket.command["client_request_id"]
    if expected:
        assert final["ended"] == "failed" and not final["reply"]
        assert final["error_reason"] == "timeout" and final["error_kind"] == "execution_unconfirmed"
        assert final["error_retryable"] is False and final["stopped_by"] is None
    else:
        assert final["ended"] == "completed" and final["reply"] == "my reply"


@pytest.mark.parametrize("state", ["pending", "noisy", "disconnected", "late", "replay"])
def test_stream_send_shares_one_deadline_across_the_relay(send_print, monkeypatch, state):
    from websockets.exceptions import ConnectionClosedError

    from openprogram.interfaces.cli.print_mode import worker_turn
    from tests.component.cli.test_print_admission import Socket

    class BranchSocket(Socket):
        def recv(self, timeout):
            if self.frames and state == "late" and self.frames[0].get("type") == "chat_response":
                # A result returned by a delayed socket after the deadline.
                self.clock += 1
            return super().recv(timeout)

    def script(ws, cmd):
        if state == "pending":
            ws.refusal("request_pending", retry_after_ms=1000)
        elif state == "noisy":
            ws.ack(session_id=OTHER)
        elif state == "replay":
            if cmd["action"] == "chat":
                ws.refusal("request_admitted", execution_id="e1", original_msg_id="u1",
                           status="completed", status_version=2)
            elif cmd["action"] == "execution.replay":
                ws.replay("completed")
        else:
            ws.ack()
            if state == "disconnected":
                ws.frames.append(ConnectionClosedError(None, None))
            else:
                ws.response("result", msg_id="u1", content="late")

    socket = BranchSocket(script, noisy=state == "noisy")
    socket.bind(monkeypatch)
    endpoints = iter([object()])
    monkeypatch.setattr(worker_turn, "resolve_worker", lambda: next(endpoints, None))
    code, final = send_print("--timeout", "1")
    assert code == 1 and socket.closed and socket.clock == 1
    assert final["ended"] == "failed" and not final["reply"]
    assert final["error_reason"] == "timeout" and final["error_retryable"] is False
    assert final["client_request_id"] == socket.command["client_request_id"]
    if state in {"pending", "noisy"}:
        assert not final.get("execution_id")
        assert final["phase"] == final["error_kind"] == "admission_unknown"
    else:
        assert final["execution_id"] == "e1" and final["error_kind"] == "execution_unconfirmed"
    actions = [json.loads(raw)["action"] for raw in socket.sent]
    assert actions == (["chat", "execution.replay", "load_session"] if state == "replay" else ["chat"])


def test_stream_send_limits_worker_compaction_without_cancel(send_print, monkeypatch):
    from tests.component.cli.test_print_admission import Socket

    class CompactionSocket(Socket):
        def recv(self, timeout):
            if self.clock >= 3:
                self.response("compaction_finished", content="too late")
            return super().recv(timeout)

    socket = CompactionSocket(lambda *_: None)
    socket.bind(monkeypatch)
    code, final = send_print("--timeout", "1", prompt="/compact")
    assert code == 1 and socket.closed and socket.clock == 1
    assert len(socket.sent) == 1 and socket.command["action"] == "compact"
    assert final["ended"] == "failed" and not final["reply"]
    assert final["error_reason"] == "timeout" and final["error_retryable"] is False


@pytest.mark.parametrize("stage", ["before_activation", "taken_elsewhere", "active"])
def test_stream_send_standalone_timeout_only_stops_its_own_admission(send_print, monkeypatch, stage):
    from threading import Event

    from openprogram.interfaces.cli.print_mode import print_turn
    from openprogram.runtime.conversation import production_driver
    from openprogram.runtime.execution import default_store

    stopped = Event()
    cancelled, activated = [], []
    record = SimpleNamespace(status=ExecutionStatus.RUNNING if stage == "taken_elsewhere" else ExecutionStatus.QUEUED)
    clock = SimpleNamespace(now=0)
    if stage != "active":
        monkeypatch.setattr(print_turn.print_stop, "time", SimpleNamespace(monotonic=lambda: clock.now))

    class Adapter:
        def __init__(self, **kwargs):
            pass

        def admit(self, *args, **kwargs):
            clock.now = 1
            return SimpleNamespace(execution_id=RUN)

        async def activate(self, admission, *, on_activated=None):
            activated.append(admission.execution_id)
            return None, SimpleNamespace(stopped=stopped.wait(2), final_text="late", structured_output=None)

    def cancel(execution_id):
        cancelled.append(execution_id)
        record.status = ExecutionStatus.CANCELLED
        stopped.set()

    monkeypatch.setattr("openprogram.runtime.execution.run_control.cancel_execution", cancel)
    if stage != "active":
        monkeypatch.setattr(type(default_store()), "get_execution", lambda _store, _id: record)
    monkeypatch.setattr(production_driver, "CanonicalAgentAdapter", Adapter)
    monkeypatch.setattr(print_turn, "chosen_model", lambda *args: "p/model")
    monkeypatch.setattr(print_turn, "_prepare_session", lambda *args, **kwargs: None)
    code, final = send_print("--standalone", "--timeout", "1")
    assert code == 1 and final["ended"] == "failed" and final["stopped_by"] is None
    assert final["error_reason"] == "timeout" and final["error_retryable"] is False
    assert final["execution_id"] == RUN and not final["reply"]
    assert final["error_kind"] == ("execution_unconfirmed" if stage == "taken_elsewhere" else "wait_timeout")
    assert activated == ([RUN] if stage == "active" else [])
    assert cancelled == ([] if stage == "taken_elsewhere" else [RUN])


@pytest.mark.parametrize("seconds", ["0", "-1"])
def test_session_send_refuses_nonpositive_wait_before_delivery(worker, seconds):
    with pytest.raises(SystemExit) as error:
        worker.call("send", SID, "--wait", "--timeout", seconds)
    assert error.value.code == 2 and not worker.requests and not worker.local


def test_session_send_wait_limit_matches_worker_and_no_wait_returns_at_admission(worker):
    waits = []
    worker.job.status = JobStatus.RUNNING

    def observe(job_id, timeout):
        waits.append((job_id, timeout))
        return worker.job

    worker.runner.await_job = observe
    for requested, effective in (("1", 1), ("3601", 3600)):
        code, row = worker.call("send", SID, "--wait", "--timeout", requested)
        assert code == 1 and row["timed_out"] and row["execution_id"] == "j_demo"
        assert json.loads(worker.requests[-1].data)["timeout"] == effective
        code, _ = worker.call("send", SID, "--timeout", requested, "--output-format", "stream-json")
        assert code == 0 and worker.local[-1]["wait_timeout"] == effective

    code, row = worker.call("send", SID, "--no-wait", "--timeout", "1")
    assert code == 0 and row["status"] == "delivered" and row["execution_id"] == "j_demo"
    assert waits == [("j_demo", 1.0), ("j_demo", 3600.0)]
    assert len(worker.requests) == len(worker.deliveries) == 3


def test_stream_send_expired_open_never_submits_a_frame(send_print, monkeypatch):
    from openprogram.interfaces.cli.print_mode import worker_turn
    from tests.component.cli.test_print_admission import Socket

    socket = Socket(lambda *_: pytest.fail("must not send after the deadline"))
    socket.bind(monkeypatch)

    def open_slowly(_, *, open_timeout):
        assert open_timeout == 1
        socket.clock += 1
        return socket

    monkeypatch.setattr(worker_turn, "_open", open_slowly)
    code, final = send_print("--timeout", "1")
    assert code == 1 and final["phase"] == "not_started" and final["error_reason"] == "timeout"
    assert not final.get("client_request_id") and not final.get("execution_id")
    assert socket.sent == [] and socket.closed


def test_stream_send_reconnect_consumes_only_remaining_time(send_print, monkeypatch):
    from websockets.exceptions import ConnectionClosedError

    from openprogram.interfaces.cli.print_mode import worker_turn
    from tests.component.cli.test_print_admission import Socket

    def script(ws, command):
        if command["action"] == "chat":
            ws.clock += 0.25
            ws.ack()
            ws.frames.append(ConnectionClosedError(None, None))
        else:
            assert command["action"] == "execution.replay"
            ws.replay("running")

    socket = Socket(script)
    socket.bind(monkeypatch)
    limits = []

    def reconnect(_, *, open_timeout):
        limits.append(open_timeout)
        socket.closed = False
        return socket

    monkeypatch.setattr(worker_turn, "_open", reconnect)
    code, final = send_print("--timeout", "3")
    assert code == 1 and final["execution_id"] == "e1" and final["error_reason"] == "timeout"
    assert socket.clock == 3 and limits == [3, 0.75]
    assert [json.loads(frame)["action"] for frame in socket.sent] == ["chat", "execution.replay"]


def test_stream_send_standalone_compaction_stops_only_its_own_work(send_print, monkeypatch):
    from openprogram.runtime.conversation.turn_admission import local_commands

    observed = []

    def compact(session_id, *, cancel_event, **kwargs):
        observed.append((session_id, cancel_event.wait(2)))
        return {"covered_count": 4}

    monkeypatch.setattr(local_commands, "compact", compact)
    monkeypatch.setattr("openprogram.runtime.execution.run_control.cancel_execution",
                        lambda *_: pytest.fail("compaction cannot cancel an existing execution"))
    code, final = send_print("--standalone", "--timeout", "1", prompt="/compact")
    assert code == 1 and observed == [(SID, True)]
    assert final["error_reason"] == "timeout" and not final["reply"] and not final.get("execution_id")
