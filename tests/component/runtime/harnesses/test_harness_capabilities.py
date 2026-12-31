"""External engines through the production selection, admission and turn boundaries."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, nullcontext
import threading
from types import SimpleNamespace

import pytest

from openprogram.models.providers.failures.errors import ErrorReason, LLMError
from openprogram.models.usage import goal_port
from openprogram.models.usage.context import bind_goal
from openprogram.runtime.agent.turns.request import TurnRequest
from openprogram.runtime.conversation.production_driver import AgentProductionDriver, CanonicalAgentAdapter
from openprogram.runtime.conversation.turn_runtime import _usage_fields, loop_runner
from openprogram.runtime.conversation.turn_runtime.persistence import persist_assistant_message
from openprogram.runtime.harnesses import engine_for, harness_providers
from openprogram.runtime.jobs.input import JobAgentInputV1
from openprogram.runtime.jobs.runner.shared import _current_job_governance
from openprogram.runtime.jobs.types import Job
from openprogram.runtime.permissions.modes import PermissionRules

ENGINES = harness_providers()
STEER = {"codex-harness", "claude-code-harness", "antigravity-harness"}
ENGINE_ONLY_APPROVALS = {"cursor-harness", "antigravity-harness"}
MEDIATED_APPROVALS = tuple(provider for provider in ENGINES if provider not in ENGINE_ONLY_APPROVALS)


def _request(provider, **overrides):
    return TurnRequest(
        session_id="session-1", user_msg_id="user", user_text="question", agent_id="main",
        source=overrides.pop("source", "web"), model_override=f"{provider}/claude-probe", **overrides,
    )


def _job(provider, **overrides):
    return Job(
        id="job", parent_session_id="session-1", prompt="question", agent_id="main",
        model_override=f"{provider}/claude-probe", source="agent_spawn", advance_head=False, **overrides,
    )


def _admit(req):
    return AgentProductionDriver.capabilities_for_payload(CanonicalAgentAdapter.payload_for(req))


@pytest.mark.parametrize("provider", ENGINES)
@pytest.mark.parametrize("job", [False, True])
def test_external_controls_are_only_the_commands_the_adapter_consumes(provider, job):
    if job:
        payload = JobAgentInputV1.from_job(_job(provider)).to_dict()
        capabilities = AgentProductionDriver.capabilities_for_payload(payload)
    else:
        capabilities = _admit(_request(provider))
    assert capabilities.names() == ({"steer"} if provider in STEER else set())
    assert capabilities.safe_point_kinds == ()


def test_rejected_steer_persists_no_command_or_attachments(tmp_path, monkeypatch):
    from openprogram.runtime.execution import AttemptStore, DriverRegistry, ExecutionStore, RuntimeControlService
    from openprogram.runtime.execution.control.submission import submit_execution_control

    store = ExecutionStore(tmp_path / "control.db")
    revision = store.create_revision(manifest={"entrypoint": "chat"})
    turn = store.admit_execution(
        execution_id="turn", run_id="run", session_id="session-1", revision_id=revision.revision_id,
        input_ref="blob:input", input_hash="hash", entrypoint="chat", trusted_actor={"subject": "owner"},
        config_snapshot_ref="blob:config", user_message_id="user", assistant_message_id="assistant",
        capabilities=_admit(_request("cursor-harness")),
    )
    attempts = AttemptStore(store)
    lease, reserved = attempts.lease(turn.execution_id, expected_version=turn.status_version, owner_id="owner")
    attempts.activate(lease.attempt_id, generation=lease.generation, expected_execution_version=reserved.status_version)
    service = RuntimeControlService(store, attempts, DriverRegistry())
    monkeypatch.setattr("openprogram.runtime.execution.default_store", lambda: store)
    monkeypatch.setattr("openprogram.runtime.execution.default_control_service", lambda: service)
    monkeypatch.setattr("openprogram.runtime.jobs.runner.runner_for_execution_store", lambda _store: None)
    actor = {
        "speaker_kind": "owner", "speaker_id": "owner/local", "speaker_display": "Owner",
        "authority_tier": "owner", "principal_id": "owner/install/0123456789abcdef", "interaction": "interactive",
    }
    cmd = {
        "type": "execution.command", "action": "execution.steer", "command_id": "correction",
        "execution_id": turn.execution_id, "expected_version": store.get_execution(turn.execution_id).status_version,
        "payload": {"message": "Please stop listening", "attachments": [{"name": "note.txt"}]},
    }
    prepared = []

    async def prepare(_session, payload):
        prepared.append(payload)
        return payload

    command, _ = asyncio.run(submit_execution_control(
        cmd, "steer", actor=actor, bound_session="session-1", surface="ws", prepare_steer=prepare,
    ))
    assert prepared == []
    assert command["rejection_code"] == "unsupported_capability"
    assert store.get_command("correction") is None
    assert cmd["payload"]["message"] == "Please stop listening"


@pytest.fixture
def dispatched(monkeypatch):
    """Use the registered engines with only their external transport boundary replaced."""
    calls = []

    def transport(**kwargs):
        calls.append(kwargs)
        return "answer", {"provider_request_count": 1, "input_tokens": 0, "output_tokens": 0}, []

    for provider in ENGINES:
        monkeypatch.setattr(engine_for(provider), "run_turn", transport)
    return calls


def _run(req, **kwargs):
    return loop_runner.run_loop_blocking(
        req=req, history=kwargs.pop("history", []), on_event=lambda *_: None,
        cancel_event=kwargs.pop("cancel_event", threading.Event()), **kwargs,
    )


@contextmanager
def _claimed_job(tmp_path, monkeypatch, provider, **limits):
    """Use the governor and runner's real limit names, units and owning lease."""
    from openprogram.models.usage.ledger import UsageLedger
    from openprogram.runtime.jobs.resource_governance import ResourceGovernor, ResourceLimits, resolve_resource_limits
    from openprogram.runtime.jobs.runner import JobRunner

    monkeypatch.setattr("openprogram.host.worker.lock.is_held_by", lambda _: True, raising=False)
    resolved = resolve_resource_limits(ResourceLimits(**limits), scheduler_capacity=4)
    governor = ResourceGovernor(UsageLedger(tmp_path / "jobs.db"), limit_resolver=lambda _sid, _job: resolved)
    job = _job(provider)
    assert governor.admit_job(job, persist=lambda _: None).accepted
    claim = governor.claim_next(owner_instance_id="worker")
    assert claim is not None and claim.job_id == job.id
    runner = SimpleNamespace(
        _governor=governor, _lock=threading.Lock(), _jobs={job.id: {"lease_generation": claim.lease_generation}},
    )
    context = JobRunner._governance_context(runner, job)
    token = _current_job_governance.set(context)
    try:
        yield context
    finally:
        _current_job_governance.reset(token)


@pytest.mark.parametrize("provider", ENGINES)
@pytest.mark.parametrize("limit", ["max_total_tokens", "max_runtime_seconds", "idle_timeout_seconds"])
def test_claimed_job_rejects_unenforceable_effective_limits(provider, limit, dispatched, tmp_path, monkeypatch):
    req = _request(provider, source="agent_spawn", advance_head=False)
    with _claimed_job(tmp_path, monkeypatch, provider, **{limit: 7}):
        with pytest.raises(LLMError) as exc:
            _run(req)
    assert exc.value.provider == provider and limit in exc.value.message
    assert exc.value.reason is ErrorReason.INVALID_REQUEST and not exc.value.retryable
    assert not dispatched


def test_a_cost_limit_does_not_keep_an_agent_of_unknown_cost_from_running(dispatched, tmp_path, monkeypatch):
    req = _request("codex-harness", source="agent_spawn", advance_head=False)
    with _claimed_job(tmp_path, monkeypatch, "codex-harness", max_cost_usd="0.01") as context:
        assert dict(context.effective_limits)["max_cost_microusd"] == 10_000
        _run(req)
    assert [call["req"] for call in dispatched] == [req]


@pytest.mark.parametrize("provider", ENGINES)
def test_unrestricted_choices_and_scheduler_limits_still_dispatch_once(provider, dispatched, tmp_path, monkeypatch):
    req = _request(provider, source="agent_spawn", advance_head=False)
    with _claimed_job(tmp_path, monkeypatch, provider, max_jobs_per_session=1):
        text, _, _ = _run(req)
    assert text == "answer" and [call["req"] for call in dispatched] == [req]


@pytest.mark.parametrize("provider", ENGINES)
@pytest.mark.parametrize("requirement", ["sandbox", "checkpoint"])
def test_hidden_tools_and_native_checkpoint_requirements_are_rejected(provider, requirement, dispatched):
    req = _request(provider)
    options = {}
    if requirement == "sandbox":
        req.sandbox_enabled = True
    else:
        options["continuation"] = SimpleNamespace(resolved_snapshot={"model": {"provider": provider, "id": "model"}})
    said = {"sandbox": "Sandbox is on"}.get(requirement, requirement)
    with pytest.raises(LLMError, match=said) as exc:
        _run(req, **options)
    assert not dispatched and not exc.value.retryable


@pytest.mark.parametrize("provider", sorted(ENGINE_ONLY_APPROVALS))
@pytest.mark.parametrize("rule_kind", ["deny", "ask"])
@pytest.mark.parametrize("from_owner_policy", [False, True])
def test_engine_only_harnesses_reject_deny_and_ask_permission_rules(
    provider, rule_kind, from_owner_policy, dispatched, monkeypatch,
):
    from openprogram.runtime.permissions import rule
    from openprogram.runtime.permissions.approvals import lifecycle

    rules = PermissionRules(**{rule_kind: ["Bash"]})
    if from_owner_policy:
        monkeypatch.setattr(lifecycle, "permission_state", lambda *_a, **_k: {"principal_id": "other"})
        monkeypatch.setattr(rule, "load_merged_rules", lambda *_a, **_k: rules)
        req = _request(provider, authority_tier="owner", interaction="interactive", principal_id="owner")
    else:
        req = _request(provider, permission_rules=rules)
    with pytest.raises(LLMError, match="permission rules") as exc:
        _run(req)
    assert not dispatched and not exc.value.retryable


@pytest.mark.parametrize("provider", sorted(ENGINE_ONLY_APPROVALS))
def test_engine_only_harnesses_still_dispatch_with_allow_only_rules(provider, dispatched):
    req = _request(provider, permission_rules=PermissionRules(allow=["Bash"]))
    text, _, _ = _run(req)
    assert text == "answer" and [call["req"] for call in dispatched] == [req]


@pytest.mark.parametrize("provider", MEDIATED_APPROVALS)
@pytest.mark.parametrize("rule_kind", ["deny", "ask"])
@pytest.mark.parametrize("from_owner_policy", [False, True])
def test_interactive_approval_harnesses_dispatch_with_deny_and_ask_permission_rules(
    provider, rule_kind, from_owner_policy, dispatched, monkeypatch,
):
    from openprogram.runtime.permissions import rule
    from openprogram.runtime.permissions.approvals import lifecycle

    rules = PermissionRules(**{rule_kind: ["Bash"]})
    if from_owner_policy:
        monkeypatch.setattr(lifecycle, "permission_state", lambda *_a, **_k: {"principal_id": "other"})
        monkeypatch.setattr(rule, "load_merged_rules", lambda *_a, **_k: rules)
        req = _request(provider, authority_tier="owner", interaction="interactive", principal_id="owner")
    else:
        req = _request(provider, permission_rules=rules)
    text, _, _ = _run(req)
    assert text == "answer" and [call["req"] for call in dispatched] == [req]


def test_inherited_sandbox_cannot_be_relaxed_by_helper(dispatched):
    from openprogram.host.sandbox import turn_policy

    with turn_policy(True), pytest.raises(LLMError, match="Sandbox is on"):
        _run(_request("cursor-harness", source="agent_spawn", advance_head=False, sandbox_enabled=False))
    assert not dispatched


def test_unidentified_helper_must_not_use_the_callers_thread(dispatched):
    req = _request("cursor-harness", source="agent_spawn", advance_head=False)
    req.user_msg_id = None
    with pytest.raises(LLMError, match="thread"):
        _run(req)
    assert not dispatched
    # Delivery to an existing conversation intentionally continues the recipient's branch.
    req.message_origin = "agent_delivery"
    assert _run(req)[0] == "answer"


@pytest.mark.parametrize("restriction", ["tools", "native_checkpoint"])
def test_native_selection_precedes_external_checks(dispatched, monkeypatch, restriction):
    class NativeBoundary(Exception):
        pass

    def resolve(req, **_):
        if restriction == "native_checkpoint":
            assert req.model_override == "openai/pinned"
        raise NativeBoundary

    monkeypatch.setattr(loop_runner, "resolve_agent_runtime", resolve)
    monkeypatch.setattr("openprogram.runtime.conversation.session_settings.workdir.runtime_location_for",
                        lambda *_, **__: {"workdir": "/tmp"})
    req = _request("cursor-harness", sandbox_enabled=True)
    continuation = None
    if restriction == "tools":
        req.tools_override = ["read"]
        assert _admit(req).pause
        assert AgentProductionDriver.capabilities_for_payload(
            JobAgentInputV1.from_job(_job("cursor-harness", tools_override=["read"])).to_dict(),
        ).pause
    else:
        continuation = SimpleNamespace(resolved_snapshot={"model": {"provider": "openai", "id": "pinned"}})
    with pytest.raises(NativeBoundary):
        _run(req, continuation=continuation)
    assert not dispatched


@pytest.mark.parametrize("provider", ENGINES)
def test_missing_usage_is_persisted_and_returned_without_another_model_call(provider, dispatched, monkeypatch):
    calls = []
    monkeypatch.setattr(
        "openprogram.models.providers.shared.anthropic_token_count.count_tokens_via_anthropic",
        lambda *a, **kw: calls.append((a, kw)) or {"input_tokens": 200},
    )
    req = _request(provider)
    text, usage, tools = _run(req)
    saved = []
    persist_assistant_message(
        db=SimpleNamespace(append_message=lambda _, msg: saved.append(msg)), req=req, session={},
        usage=usage, final_text=text, history=[], tool_calls=tools, _ordered_blocks=[], _agentic_tool_names={},
        _placeholder_inserted=False, cancel_event=None, assistant_msg_id="assistant", user_msg_id="user",
    )
    assert not calls and len(dispatched) == 1
    assert "input_tokens" not in saved[0]
    frame = _usage_fields(usage)["usage"]
    for evidence in (saved[0]["usage"], frame):
        assert evidence["external_provider"] == provider
        assert evidence["tokens_known"] is False and evidence["cost_known"] is False
        assert evidence.get("input_tokens") is None and evidence.get("cost_usd") is None


@pytest.mark.parametrize("at_start", [True, False])
def test_local_stop_is_never_mistaken_for_confirmed_external_cancellation(dispatched, monkeypatch, at_start):
    stop = threading.Event()

    def running(**kwargs):
        dispatched.append(kwargs)
        stop.set()
        return "partial", {}, []

    monkeypatch.setattr(engine_for("cursor-harness"), "run_turn", running)
    if at_start:
        stop.set()
    text, usage, _ = _run(_request("cursor-harness"), cancel_event=stop)
    assert len(dispatched) == (0 if at_start else 1)
    assert text == ("" if at_start else "partial")
    assert _usage_fields(usage)["usage"]["cancellation"] == ("not_started" if at_start else "unconfirmed")


@pytest.fixture
def active_goal(monkeypatch):
    goal = {
        "goal_id": "objective", "revision": 1, "run_id": "run", "usage_mode": "requests",
        "status": "active", "budget": {}, "usage": {},
    }
    monkeypatch.setattr(goal_port, "locked", lambda _: nullcontext())
    monkeypatch.setattr(goal_port, "load_goal", lambda sid: dict(goal) if sid == "session-1" else None)
    monkeypatch.setattr(goal_port, "publish", lambda _, snapshot: goal.update(snapshot))
    return goal


@pytest.mark.parametrize("job", [False, True])
@pytest.mark.parametrize("limit", ["max_tokens", "max_elapsed_s"])
def test_effective_goal_limit_follows_turn_and_child_job(dispatched, active_goal, limit, job):
    active_goal["budget"][limit] = 10
    identity = {"goal_id": "objective", "revision": 1, "run_id": "run"}
    req = _request("codex-harness")
    token = goal_port.turn_goal.set(identity)
    try:
        inherited = bind_goal(
            {"goal_session_id": "session-1", "goal_id": "objective", "goal_revision": 1, "goal_run_id": "run"},
            session_id="child",
        )
        if job:
            req.session_id = "child"
        with inherited if job else nullcontext(), pytest.raises(LLMError, match=limit):
            _run(req)
    finally:
        goal_port.turn_goal.reset(token)
    assert not dispatched and active_goal["usage"] == {}


def test_unbounded_goal_counts_external_work_as_unknown_after_projection(dispatched, active_goal, tmp_path, monkeypatch):
    from openprogram.models.usage import ledger, request

    records = ledger.UsageLedger(tmp_path / "projection.db")
    monkeypatch.setattr(ledger, "default_ledger", records)
    token = goal_port.turn_goal.set({"goal_id": "objective", "revision": 1, "run_id": "run"})
    try:
        _run(_request("codex-harness"))
    finally:
        goal_port.turn_goal.reset(token)
    request.project("session-1", active_goal)
    assert len(dispatched) == 1
    assert active_goal["usage"]["requests"] == 0  # no fabricated native provider event
    assert not active_goal["usage"]["cost_known"]
    assert not active_goal["usage"]["tokens_known"]


def test_unconsumed_steering_cannot_be_silently_sent_to_another_engine(dispatched):
    pending = [{"command_id": "correction", "message": "Please stop listening"}]
    with pytest.raises(LLMError, match="steer"):
        _run(_request("hermes-harness"), execution_context={"steer_inputs": pending})
    assert not dispatched and pending == [{"command_id": "correction", "message": "Please stop listening"}]


def test_engine_change_after_admission_cannot_accept_a_future_correction(dispatched, tmp_path, monkeypatch):
    from openprogram.runtime import harnesses
    from openprogram.runtime.conversation.production_driver import CanonicalAgentEntry
    from openprogram.runtime.execution import ExecutionStore

    selected = "codex-harness"
    monkeypatch.setattr(harnesses, "branch_setting", lambda _req, key: selected if key == "provider_override" else None)
    outcomes = []

    def run_turn(*, request, cancel_event):
        try:
            _run(request, cancel_event=cancel_event)
        except LLMError as exc:
            outcomes.append(exc)
            return SimpleNamespace(failed=True, error=str(exc))
        return SimpleNamespace(failed=False, error=None)

    store = ExecutionStore(tmp_path / "change.db")
    entry = CanonicalAgentEntry(store, AgentProductionDriver(executions=store, turn_runner=run_turn))
    req = _request(selected)
    req.model_override = None
    admission = entry.admit(
        session_id=req.session_id, turn_payload=CanonicalAgentAdapter.payload_for(req),
        trusted_actor={"subject": "test"}, config_snapshot_ref="config:test",
        user_message_id=req.user_msg_id, assistant_message_id="user_reply",
    )
    assert store.get_execution(admission.execution_id).capabilities.names() == {"steer"}
    selected = "cursor-harness"

    async def activate():
        active = await entry.activate(admission)
        await active.handle.done

    asyncio.run(activate())
    assert not dispatched and len(outcomes) == 1
    assert "steer" in outcomes[0].message and outcomes[0].provider == selected


def test_cancel_during_client_resolution_prevents_dispatch(dispatched, monkeypatch):
    from openprogram.runtime.harnesses import execution

    stop = threading.Event()

    def resolving(provider):
        stop.set()
        return engine_for(provider)

    monkeypatch.setattr(execution, "engine_for", resolving)
    text, usage, _ = _run(_request("codex-harness"), cancel_event=stop)
    assert not dispatched and text == ""
    assert usage["cancellation"] == "not_started"


def test_native_structured_output_contract_is_not_silently_ignored(dispatched):
    req = _request("hermes-harness", response_format={"type": "json_object"})
    with pytest.raises(LLMError, match="response_format"):
        _run(req)
    assert not dispatched


def test_external_result_without_a_usage_object_is_unknown(dispatched, monkeypatch):
    monkeypatch.setattr(engine_for("codex-harness"), "run_turn", lambda **_: ("answer", None, []))
    text, usage, _ = _run(_request("codex-harness"))
    assert text == "answer" and not usage["tokens_known"] and not usage["cost_known"]


def test_cancellation_cleanup_never_sends_a_transcript_for_external_token_counting(monkeypatch):
    # A worker interrupt can reach persistence before the engine has a result.
    calls, saved = [], []
    monkeypatch.setattr(
        "openprogram.models.providers.shared.anthropic_token_count.count_tokens_via_anthropic",
        lambda *a, **kw: calls.append((a, kw)),
    )
    stop = threading.Event()
    stop.set()
    persist_assistant_message(
        db=SimpleNamespace(append_message=lambda _, msg: saved.append(msg)),
        req=_request("claude-code-harness"), session={}, usage={}, final_text="", history=[],
        tool_calls=[], _ordered_blocks=[], _agentic_tool_names={}, _placeholder_inserted=False,
        cancel_event=stop, assistant_msg_id="assistant", user_msg_id="user",
    )
    assert not calls and saved[0]["status"] == "cancelled"


def test_active_host_rules_must_be_readable_before_external_dispatch(dispatched, monkeypatch):
    from openprogram.runtime.permissions import rule
    from openprogram.runtime.permissions.approvals import lifecycle

    def unavailable(*_, **__):
        raise ValueError("permission rules malformed")

    monkeypatch.setattr(lifecycle, "permission_state", lambda *_a, **_k: {"principal_id": "other"})
    monkeypatch.setattr(rule, "load_merged_rules", unavailable)
    req = _request("codex-harness", authority_tier="owner", interaction="interactive", principal_id="owner")
    with pytest.raises(LLMError, match="permission"):
        _run(req)
    assert not dispatched
