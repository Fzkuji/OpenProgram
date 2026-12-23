"""Drive the public CLI through an in-memory authenticated Worker and isolated stores."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tests.component.cli.test_wave_b_cli_domains import _run_cli
from tests.component.webui.chat.test_turn_admission_reliability import goal_form  # noqa: F401
from tests.support.owner_client import owner_client


@pytest.fixture
def worker(goal_form, monkeypatch, capsys):
    from fastapi import FastAPI

    from openprogram.host.security import backend_endpoint
    from openprogram.interfaces.cli import worker_client
    from openprogram.interfaces.server.routes import chat
    from openprogram.interfaces.server.routes.execution import goal

    app = FastAPI()
    chat.register(app)
    goal.register(app)
    endpoint = object()
    resolve = Mock(return_value=endpoint)
    monkeypatch.setattr(backend_endpoint, "resolve_backend_endpoint", resolve)
    calls = []

    def request(owner, method, path, body=None, **options):
        assert owner is endpoint
        calls.append((method, path, body))
        response = client.request(method, path, json=body)
        return response.status_code, response.json()

    def invoke(verb, *args, as_json=True):
        argv = ["goals", verb, goal_form.sid, *args]
        if as_json:
            argv.append("--json")
        code, out, err = _run_cli(argv, capsys)
        if as_json:
            assert out.strip(), err
            return code, json.loads(out)
        return code, out + err

    monkeypatch.setattr(worker_client, "request", request)
    with owner_client(app) as client:
        yield SimpleNamespace(form=goal_form, client=client, invoke=invoke, resolve=resolve, request=request,
                              calls=calls, sid=goal_form.sid, path=f"/api/sessions/{goal_form.sid}/goal")


def test_start_submits_limits_in_the_first_admission_and_reuses_its_receipt(worker):
    from tests.component.execution.control.test_stop_by_request import _stop, _submit

    args = ("Ship CLI", "--max-tokens", "123", "--max-elapsed", "1.25", "--max-cost", "2")
    code, receipt = worker.invoke("start", *args)
    assert code == 0
    assert len(worker.calls) == 1
    key = receipt["client_request_id"]
    budget = {"max_tokens": 123, "max_elapsed_s": 1.25, "max_cost_usd": 2.0}
    assert worker.calls == [("POST", "/api/function/goal", {
        "session_id": worker.sid, "client_request_id": key, "kwargs": {"prompt": args[0], **budget},
    })]
    assert worker.resolve.call_count == 1
    assert key and worker.form.reached.wait(5)
    eid = worker.form.store.execution_for_request(worker.sid, key)
    assert receipt["execution_id"] == eid
    assert worker.form.goals.load_goal(worker.sid)["budget"] == budget
    args += ("--client-request-id", key)
    try:
        code, replay = worker.invoke("start", *args)
        assert code == 0
        assert replay["code"] == "request_admitted"
        assert replay["execution_id"] == eid
        assert replay["original_msg_id"] == receipt["msg_id"]
        assert replay["client_request_id"] == key
        code, conflict = worker.invoke("start", "Ship CLI", "--max-tokens", "124", *args[3:])
        assert code != 0
        assert conflict["code"] == "request_conflict" and conflict["client_request_id"] == key
        assert [row.execution_id for row in worker.form.store.list_for_session(worker.sid)] == [eid]
        assert worker.form.goals.load_goal(worker.sid)["budget"] == budget
    finally:
        _submit(_stop(key))
    code, stopped = worker.invoke("start", *args)
    assert code != 0 and stopped["status"] == "cancelled"


def test_cli_renders_actual_session_goal_and_execution_and_resumes_through_worker(worker):
    goals = worker.form.goals
    worker.form.chat.create(worker.sid, "Ship CLI", token_budget=100)
    goals.apply_goal_action(worker.sid, "pause")
    code, text = worker.invoke("show", as_json=False)
    assert code == 0
    assert all(item in text for item in (worker.sid, "paused", "Ship CLI", "100", "untracked", "paused by the user"))
    assert worker.resolve.call_count == 1
    before = goals.load_goal(worker.sid)
    code, result = worker.invoke("resume")
    assert code == 0
    assert worker.resolve.call_count == 2
    assert worker.calls[-1] == ("POST", worker.path, {
        "action": "resume", "expected": {k: before[k] for k in ("goal_id", "revision", "run_id", "version")},
    })
    assert worker.form.reached.wait(5)
    assert result["goal"]["run_id"] != before["run_id"]
    assert result["execution"]["execution_id"] == result["admission"]["execution_id"]
    assert result["session_id"] == worker.sid
    assert "controls" in result


@pytest.mark.parametrize("verb,args", [("start", ["draft"]), ("show", []), ("edit", ["overwrite"]), ("resume", [])])
def test_worker_proof_failure_never_reads_or_mutates_a_local_goal(worker, monkeypatch, verb, args):
    from openprogram.host.security.backend_endpoint import OwnerAuthError

    if verb != "start":
        worker.form.chat.create(worker.sid, "private local goal")
        worker.form.goals.apply_goal_action(worker.sid, "pause")
    db = worker.form.goals._db()
    original = db.read_disk_meta(worker.sid)
    monkeypatch.setattr(worker.form.goals, "load_goal", lambda *_: pytest.fail("unauthorized local read"))
    worker.resolve.side_effect = OwnerAuthError("private endpoint details")
    code, result = worker.invoke(verb, *args)
    assert code != 0 and "error" in result
    assert "private" not in json.dumps(result)
    assert worker.resolve.call_count == 1 and not worker.calls
    assert db.read_disk_meta(worker.sid) == original


@pytest.mark.parametrize("overrides", [
    {"max_tokens": True}, {"max_tokens": 4.5}, {"max_tokens": -1}, {"max_tokens": "5"},
    {"max_cost_usd": -0.1}, {"max_cost_usd": False}, {"max_elapsed_s": "nan"}, {"max_elapsed_s": None},
    {"max_token": 25}, {"max_tokens": 1, "max_cost": 0.12}, {"budget_scope_id": "other"},
    {"root_budget": {"max_cost_usd": 123}}, {"prompt": ["invalid"]},
])
def test_worker_rejects_bad_goal_arguments_before_saving_or_admitting(worker, overrides):
    response = worker.client.post("/api/function/goal", json={
        "session_id": worker.sid, "client_request_id": "r", "kwargs": {"prompt": "draft", **overrides},
    })
    assert response.status_code == 400
    assert worker.form.goals.load_goal(worker.sid) is None
    assert not worker.form.store.list_for_session(worker.sid)


def test_zero_and_unset_limits_do_not_set_a_ceiling_but_budget_changes_preserve_other_limits(worker):
    from tests.component.execution.control.test_stop_by_request import _stop, _submit

    code, receipt = worker.invoke("start", "Ship CLI", "--max-tokens", "0", "--max-cost", "5.25")
    assert code == 0 and receipt.get("client_request_id")
    assert worker.form.reached.wait(5)
    try:
        assert worker.form.goals.load_goal(worker.sid)["budget"] == {
            "max_tokens": None, "max_elapsed_s": None, "max_cost_usd": 5.25,
        }
        code, result = worker.invoke("budget", "--max-elapsed", "3.5")
        assert code == 0
        assert result["goal"]["budget"] == {"max_tokens": None, "max_elapsed_s": 3.5, "max_cost_usd": 5.25}
        code, result = worker.invoke("budget", "--max-cost", "0")
        assert code == 0
        assert result["goal"]["budget"] == {"max_tokens": None, "max_elapsed_s": 3.5, "max_cost_usd": None}
    finally:
        _submit(_stop(receipt["client_request_id"]))


@pytest.mark.parametrize("extra", [{"max_cost_usd": 5}, {"max_token": 1}, {"client_request_id": "x" * 129}])
def test_worker_does_not_discard_mixed_budget_arguments_or_invalid_request_key(worker, extra):
    response = worker.client.post("/api/function/goal", json={
        "session_id": worker.sid, "kwargs": {"prompt": "draft"}, **extra,
    })
    assert response.status_code == 400
    assert worker.form.goals.load_goal(worker.sid) is None
    assert not worker.form.store.list_for_session(worker.sid)


def test_cli_respects_worker_session_authority(worker, monkeypatch):
    from openprogram.interfaces.server import rbac

    monkeypatch.setattr(rbac, "authorize_session_tenant", lambda *a, **kw: (False, None))
    code, result = worker.invoke("start", "draft")
    assert code != 0 and "403" in result["error"]
    assert len(worker.calls) == 1 and result["client_request_id"] == worker.calls[0][2]["client_request_id"]
    assert worker.form.goals.load_goal(worker.sid) is None


def test_stale_version_does_not_edit_newer_work(worker, monkeypatch):
    worker.form.chat.create(worker.sid, "draft")

    def replace(*args, **kwargs):
        if args[1] == "POST":
            worker.form.goals.apply_goal_action(worker.sid, "edit", prompt="concurrent change")
        return worker.request(*args, **kwargs)

    monkeypatch.setattr("openprogram.interfaces.cli.worker_client.request", replace)
    code, result = worker.invoke("edit", "old change")
    assert code != 0 and "409" in result["error"]
    assert worker.resolve.call_count == 1
    assert worker.form.goals.load_goal(worker.sid)["text"] == "concurrent change"


def test_unconfirmed_saved_stop_is_visible_and_only_explicit_stop_retries_it(worker, monkeypatch):
    goals = worker.form.goals
    worker.form.chat.create(worker.sid, "draft")
    def unconfirmed(goal, sid):
        raise goals.GoalStopUnconfirmed(goal)

    stop = Mock(side_effect=unconfirmed)
    monkeypatch.setattr(goals, "request_goal_stop", stop)
    code, result = worker.invoke("pause")
    assert code != 0 and result["stop_error"]
    assert result["goal"]["stop_requested"] and result["goal"]["status"] == "paused"
    assert stop.call_count == 1
    stop.side_effect = None
    code, result = worker.invoke("stop")
    assert code == 0 and "stop_error" not in result
    assert stop.call_count == 2
    assert worker.calls[-1][2]["action"] == "stop"


@pytest.mark.parametrize("response", [(0, None), (409, {"code": "request_pending", "retry_after_ms": 500}),
                                      (200, {"session_id": "foreign", "msg_id": "m", "execution_id": "e"}),
                                      (409, {"code": "request_admitted", "status": "running"})])
def test_uncertain_start_preserves_key_without_retry_or_false_success(worker, monkeypatch, response):
    post = Mock(return_value=response)
    monkeypatch.setattr("openprogram.interfaces.cli.worker_client.request", post)
    code, result = worker.invoke("start", "draft")
    assert code != 0 and result["error"]
    assert post.call_count == 1
    assert result["client_request_id"] == post.call_args.args[3]["client_request_id"]
    if response[1] and "retry_after_ms" in response[1]:
        assert result["code"] == "request_pending" and result["retry_after_ms"] == 500
    assert worker.form.goals.load_goal(worker.sid) is None


@pytest.mark.parametrize("args", [["--max-cost", "inf"], ["--max-elapsed", "nan"], ["--max-tokens", "-1"]])
def test_invalid_cli_limits_fail_before_contacting_worker(worker, args):
    code, result = worker.invoke("start", "draft", *args)
    assert code == 2 and result["error"]
    assert worker.resolve.call_count == 0
    assert not worker.calls


@pytest.fixture
def scoped(worker):
    """Supply only the authenticated ASGI state. The route still checks scope and tenancy."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.routes import chat
    from openprogram.interfaces.server.routes.execution import goal

    app = FastAPI()
    chat.register(app)
    goal.register(app)
    actor = {
        "speaker_kind": "api_key", "speaker_id": "api_key/limited", "speaker_display": "Limited",
        "principal_id": "paired/synthetic", "authority_tier": "paired", "interaction": "non-interactive",
        "session_ids": [worker.sid], "scopes": ["executions:write", "chat:write"], "tenant_id": "test",
        "unrelated_private_claim": "must not persist",
    }

    @app.middleware("http")
    async def authenticated(request, call_next):
        request.state.authority = actor
        request.state.session_id = worker.sid
        return await call_next(request)

    with TestClient(app) as client:
        yield SimpleNamespace(client=client, actor=actor)


def _submit_control(worker, client, verb, **extras):
    if verb == "resume":
        worker.form.chat.create(worker.sid, "draft")
        worker.form.goals.apply_goal_action(worker.sid, "pause")
        return client.post(worker.path, json={"action": "resume", **extras})
    return client.post("/api/function/goal", json={
        "session_id": worker.sid, "kwargs": {"prompt": "draft"}, "client_request_id": "scoped", **extras,
    })


@pytest.mark.parametrize("verb", ["start", "resume"])
def test_admission_records_scoped_identity_on_the_request_and_durable_execution(worker, scoped, verb):
    response = _submit_control(worker, scoped.client, verb)
    assert response.status_code == 200, response.text
    assert worker.form.reached.wait(5)
    eid = worker.form.goals.load_goal(worker.sid)["execution_id"]
    actor = worker.form.store.get_execution_input(eid).trusted_actor
    request = worker.form.store.get_agent_turn_input(eid)["request"]
    for field in ("principal_id", "authority_tier", "speaker_kind", "speaker_id", "interaction"):
        assert request[field] == actor[field] == scoped.actor[field]
    assert actor["scopes"] == scoped.actor["scopes"]
    assert actor["session_ids"] == [worker.sid] and actor["tenant_id"] == "test"
    assert "unrelated_private_claim" not in actor


@pytest.mark.parametrize("verb", ["start", "resume"])
@pytest.mark.parametrize("change", [{"session_ids": ["different"]}, {"scopes": []}, {"authority_tier": "owner"}])
def test_invalid_scoped_goal_turn_never_mutates_the_session(worker, scoped, verb, change):
    scoped.actor.update(change)
    response = _submit_control(worker, scoped.client, verb)
    assert response.status_code == 403
    assert not worker.form.store.list_for_session(worker.sid)
    goal = worker.form.goals.load_goal(worker.sid)
    if verb == "resume":
        assert goal["status"] == "paused"
    else:
        assert goal is None


def test_scoped_start_needs_an_explicit_target_session(worker, scoped, monkeypatch):
    lookup = Mock(return_value={"id": worker.sid})
    monkeypatch.setattr(worker.form.server, "_get_or_create_session", lookup)
    response = _submit_control(worker, scoped.client, "start", session_id=None)
    assert response.status_code == 403
    assert not lookup.called
    assert worker.form.goals.load_goal(worker.sid) is None


@pytest.mark.parametrize("verb", ["start", "resume"])
def test_paired_device_remains_restricted_at_goal_admission(worker, monkeypatch, verb):
    from openprogram.runtime.permissions import authority

    peer = authority.mesh_peer_authority("synthetic", "Paired")
    monkeypatch.setattr(authority, "restricted_mesh_peer_authority", lambda: peer)
    response = _submit_control(worker, worker.client, verb)
    assert response.status_code == 200
    assert worker.form.reached.wait(5)
    eid = worker.form.goals.load_goal(worker.sid)["execution_id"]
    actor = worker.form.store.get_execution_input(eid).trusted_actor
    request = worker.form.store.get_agent_turn_input(eid)["request"]
    assert actor["speaker_id"] == request["speaker_id"] == peer["speaker_id"]
    assert actor["authority_tier"] == request["authority_tier"] == "paired"


@pytest.mark.parametrize("case", ["ordinary", "client_fields", "wrong_identity", "cancelled"])
def test_noninteractive_chat_never_takes_a_goal_from_request_fields_alone(worker, scoped, case):
    from openprogram.runtime.agent.turns.request import TurnRequest
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
    from openprogram.state.authority import normalize_authority

    goal = worker.form.chat.create(worker.sid, "held")
    trusted = dict(scoped.actor)
    request = TurnRequest(worker.sid, "ordinary turn", "main", "web", **normalize_authority(trusted))
    if case != "ordinary":
        request.goal_trigger = True
        request.goal_context = worker.form.chat.identity(goal)
    if case in ("wrong_identity", "cancelled"):
        trusted["goal_id"] = goal["goal_id"]
        if case == "wrong_identity":
            request.principal_id = "different"
        else:
            worker.form.goals.apply_goal_action(worker.sid, "cancel")

    def admit():
        return CanonicalAgentAdapter().admit(
            request, trusted_actor=trusted, user_message_id="m", config_snapshot_ref=f"session:{worker.sid}")

    if case == "ordinary":
        execution = admit()
        payload = worker.form.store.get_agent_turn_input(execution.execution_id)
        assert not payload["request"].get("goal_context")
    else:
        with pytest.raises(worker.form.chat.ContinuationSuperseded):
            admit()
        assert not worker.form.store.list_for_session(worker.sid)
    latest = worker.form.goals.load_goal(worker.sid)
    assert latest["status"] == ("cancelled" if case == "cancelled" else "active")
    assert not latest["execution_id"]


@pytest.mark.parametrize("verb", ["start", "resume"])
def test_admission_never_transfers_a_caller_to_a_replacement_goal(worker, monkeypatch, verb):
    chat = worker.form.chat
    start = chat.start_from_controls

    def replace(sid, **options):
        worker.form.goals.apply_goal_action(sid, "cancel")
        chat.create(sid, "replacement")
        return start(sid, **options)

    monkeypatch.setattr(chat, "start_from_controls", replace)
    response = _submit_control(worker, worker.client, verb)
    assert response.status_code == 409
    assert not worker.form.store.list_for_session(worker.sid)
    latest = worker.form.goals.load_goal(worker.sid)
    assert latest["text"] == "replacement" and not latest["execution_id"]


@pytest.mark.parametrize("changes", [{}, {"max_token": 1}, {"max_cost_usd": 1, "max_token": 10},
                                     {"max_tokens": "1"}, {"max_elapsed_s": None}, {"max_cost_usd": True}])
def test_goal_budget_change_rejects_bad_limits_without_a_partial_write(worker, changes):
    worker.form.chat.create(worker.sid, "draft", token_budget=10)
    before = worker.form.goals._db().read_disk_meta(worker.sid)
    response = worker.client.post(worker.path, json={"action": "budget", **changes})
    assert response.status_code == 400
    assert worker.form.goals._db().read_disk_meta(worker.sid) == before


def test_lost_ack_retry_by_original_key_observes_one_durable_execution(worker, monkeypatch):
    from tests.component.execution.control.test_stop_by_request import _stop, _submit

    def drop_ack(*args, **kwargs):
        status, _ = worker.request(*args, **kwargs)
        assert status == 200
        return 0, None

    monkeypatch.setattr("openprogram.interfaces.cli.worker_client.request", drop_ack)
    code, unknown = worker.invoke("start", "draft")
    assert code != 0 and worker.form.reached.wait(5)
    key = unknown["client_request_id"]
    try:
        assert len(worker.calls) == 1
        monkeypatch.setattr("openprogram.interfaces.cli.worker_client.request", worker.request)
        code, result = worker.invoke("start", "draft", "--client-request-id", key)
        assert code == 0 and result["code"] == "request_admitted"
        assert [row.execution_id for row in worker.form.store.list_for_session(worker.sid)] == [result["execution_id"]]
    finally:
        _submit(_stop(key))


@pytest.mark.parametrize("mismatch", [{"session_id": "another"}, {"client_request_id": "another"}])
def test_start_will_not_claim_a_foreign_receipt(worker, monkeypatch, mismatch):
    payload = {"code": "request_admitted", "execution_id": "foreign", "original_msg_id": "m",
               "status": "running", "status_version": 2, **mismatch}
    monkeypatch.setattr("openprogram.interfaces.cli.worker_client.request", Mock(return_value=(409, payload)))
    code, result = worker.invoke("start", "draft", "--client-request-id", "key")
    assert code != 0 and result["client_request_id"] == "key"
    assert "execution_id" not in result


def test_resume_needs_an_admission_that_matches_the_projected_execution(worker, monkeypatch):
    worker.form.chat.create(worker.sid, "draft")
    worker.form.goals.apply_goal_action(worker.sid, "pause")

    def change_reply(*args, **kwargs):
        status, result = worker.request(*args, **kwargs)
        if args[1] == "POST":
            result["admission"]["execution_id"] = "another"
        return status, result

    monkeypatch.setattr("openprogram.interfaces.cli.worker_client.request", change_reply)
    code, result = worker.invoke("resume")
    assert code != 0 and "error" in result
    assert len(worker.form.store.list_for_session(worker.sid)) == 1


def test_scope_is_part_of_the_durable_goal_request(worker, scoped):
    first = _submit_control(worker, scoped.client, "start")
    assert first.status_code == 200
    assert worker.form.reached.wait(5)
    assert _submit_control(worker, scoped.client, "start").json()["code"] == "request_admitted"
    scoped.actor["principal_id"] = "another-principal"
    assert _submit_control(worker, scoped.client, "start").json()["code"] == "request_conflict"
    assert len(worker.form.store.list_for_session(worker.sid)) == 1


def test_reading_the_version_before_cancellation_does_not_launch_recovery(worker, monkeypatch):
    chat = worker.form.chat
    chat.create(worker.sid, "draft")
    recover = Mock(return_value=False)
    retry = Mock()
    monkeypatch.setattr(chat, "recover_unsettled", recover)
    monkeypatch.setattr(chat, "continue_after_failure", retry)
    code, result = worker.invoke("cancel")
    assert code == 0 and result["goal"]["status"] == "cancelled"
    assert not recover.called and not retry.called
    # Existing clients' normal reads still perform the usual reconciliation.
    assert worker.client.get(worker.path).status_code == 200
    assert recover.call_count == retry.call_count == 1


def test_goals_cli_reports_a_corrupt_web_token_as_json(tmp_path):
    import os
    import subprocess
    import sys

    state = tmp_path / "state"
    web = state / "web"
    web.mkdir(parents=True)
    (web / "access.json").write_text(json.dumps({
        "version": 1, "bind_host": "127.0.0.1", "port": 45231,
        "effective_origins": ["http://127.0.0.1:45231"], "token_fingerprint": "sha256:deadbeefcafe",
    }), encoding="ascii")
    (web / "token").write_bytes(b"\xff")
    run = subprocess.run(
        [sys.executable, "-B", "-m", "openprogram", "goals", "show", "local_probe", "--json"],
        # Windows starts no sockets without SYSTEMROOT.
        env={"HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "OPENPROGRAM_DATA_DIR": str(state),
             **{name: os.environ[name] for name in ("SYSTEMROOT", "SYSTEMDRIVE") if name in os.environ}},
        capture_output=True, text=True, timeout=30,
    )
    assert run.returncode == 1
    assert "Traceback" not in run.stderr
    assert "Worker" in json.loads(run.stdout)["error"]
