from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace

import mcp.types as mcp_types
import pytest
from mcp.shared.exceptions import McpError

from openprogram.runtime.permissions.authority import mcp_client_authority
from openprogram.runtime.conversation.turn_runtime import TurnResult
from openprogram.runtime.events import create_event_bus, make_event
from openprogram.runtime.execution.control import ObservedCancelSubmission
from openprogram.runtime.execution.model import CommandStatus
from openprogram.interfaces.mcp_server.service import MCPClientContext, MCPService
from tests.support.conversations import HeldStore


class FakeSessionDB:
    def __init__(self) -> None:
        self.sessions = {
            "existing": {"id": "existing", "agent_id": "researcher"},
            "second": {"id": "second", "agent_id": "main"},
            "malformed": {"id": "malformed", "agent_id": ""},
        }
        self.created: list[tuple] = []

    def get_session(self, session_id):
        return self.sessions.get(session_id)

    def create_session(self, session_id, agent_id, **kwargs):
        self.created.append((session_id, agent_id, kwargs))
        self.sessions[session_id] = {"id": session_id, "agent_id": agent_id}


class CanonicalSessionDB(HeldStore, FakeSessionDB):
    def __init__(self, nodes=None) -> None:
        super().__init__()
        self.nodes = list(nodes or [])

    def get_nodes(self, session_id):
        return list(self.nodes)


class FakeQuestions:
    def __init__(self) -> None:
        self.pending: dict[str, str] = {}

    def list_pending(self, session_id):
        return [
            SimpleNamespace(id=qid, execution_id=execution_id, wait_generation=0)
            for qid, execution_id in self.pending.items()
        ]


def _context(client_id="0123456789abcdef"):
    return MCPClientContext(client_id, mcp_client_authority(client_id))


def _payload(result):
    assert len(result.content) == 1
    return json.loads(result.content[0].text)


def _active(service):
    with service._active_lock:
        return tuple(service._active_by_request.values())


def _patch_wait_decline(
    monkeypatch, calls, *, started=None, release=None,
):
    import openprogram.runtime.execution as execution_module

    actual_store = execution_module.default_store()

    class FakeExecutionStore:
        def get_execution(self, execution_id):
            execution = actual_store.get_execution(execution_id)
            return execution or SimpleNamespace(
                execution_id=execution_id, status_version=11,
            )

        def __getattr__(self, name):
            return getattr(actual_store, name)

    async def submit_wait_command(_control_service, **kwargs):
        calls.append(dict(kwargs))
        if started is not None:
            started.set()
        if release is not None:
            await asyncio.to_thread(release.wait, 2)
        return SimpleNamespace(command=SimpleNamespace(status=CommandStatus.APPLIED))

    monkeypatch.setattr(
        execution_module, "default_store", lambda: FakeExecutionStore(),
    )
    monkeypatch.setattr(
        "openprogram.runtime.execution.submit_wait_command", submit_wait_command,
    )


def _service(
    *, db=None, process=None, bus=None, questions=None, calls=None, context=None,
    cancel=None,
):
    calls = calls if calls is not None else []
    bus = bus or create_event_bus()
    questions = questions or FakeQuestions()
    current_events = {}
    cleanup_leases = {}

    def record(name, value=None):
        calls.append((name, value))

    def register(session_id, event, *, execution_id):
        record("register", (session_id, event, execution_id))
        current_events[(session_id, execution_id)] = event

    def unregister(session_id, event, *, execution_id):
        record("unregister", (session_id, event, execution_id))
        if current_events.get((session_id, execution_id)) is event:
            current_events.pop((session_id, execution_id), None)

    def cancel_execution(execution_id, **_kwargs):
        record("cancel", execution_id)
        for key, event in current_events.items():
            if key[1] == execution_id:
                event.set()
        return ObservedCancelSubmission(
            command=SimpleNamespace(status=CommandStatus.APPLYING),
            execution=SimpleNamespace(status="cancelling"),
            accepted=True,
        )

    supplied_cancel = cancel

    def submit_cancel(execution_id, **kwargs):
        if supplied_cancel is None:
            return cancel_execution(execution_id, **kwargs)
        result = supplied_cancel(execution_id)
        if asyncio.iscoroutine(result):
            async def normalize():
                value = await result
                return _normalize_cancel(value)
            return normalize()
        return _normalize_cancel(result)

    def _normalize_cancel(value):
        if isinstance(value, ObservedCancelSubmission):
            return value
        execution = getattr(value, "execution", None)
        status = getattr(execution, "status", None)
        return ObservedCancelSubmission(
            command=SimpleNamespace(status=CommandStatus.APPLYING),
            execution=execution,
            accepted=status in {"cancelling", "cancelled"},
        )

    def acquire_cleanup(session_id, event):
        if (
            not any(
                key[0] == session_id and candidate is event
                for key, candidate in current_events.items()
            )
            or session_id in cleanup_leases
        ):
            return False
        cleanup_leases[session_id] = event
        return True

    def release_cleanup(session_id, event):
        if cleanup_leases.get(session_id) is event:
            cleanup_leases.pop(session_id, None)

    return MCPService(
        context or _context(),
        session_db=db or FakeSessionDB(),
        process_user_turn=process
        or (lambda req, *, cancel_event: TurnResult("ok", "u", "a")),
        register_cancel_event=register,
        unregister_cancel_event=unregister,
        current_cancel_event=lambda session_id, *, execution_id: current_events.get(
            (session_id, execution_id)
        ),
        acquire_cancel_cleanup=acquire_cleanup,
        release_cancel_cleanup=release_cleanup,
        cancel_execution=submit_cancel,
        question_registry_getter=lambda: questions,
        event_bus_getter=lambda: bus,
    )


def test_prompt_send_creates_mcp_session_and_returns_exact_payload() -> None:
    db = FakeSessionDB()
    captured = []

    def process(req, *, cancel_event):
        captured.append((req, cancel_event))
        return TurnResult("回答", "user-1", "assistant-1", failed=False)

    result = asyncio.run(
        _service(db=db, process=process).prompt_send(
            "问题", session_id=None, request_id="request-1"
        )
    )

    assert result.is_error is False
    assert _payload(result) == {
        "session_id": captured[0][0].session_id,
        "text": "回答",
        "assistant_msg_id": "assistant-1",
        "failed": False,
    }
    session_id = captured[0][0].session_id
    assert session_id.startswith("mcp_") and len(session_id) == 36
    assert db.created == [(session_id, "main", {"source": "mcp"})]


def test_prompt_send_existing_session_uses_fixed_request_and_exact_events() -> None:
    calls = []
    captured = []

    def process(req, *, cancel_event):
        captured.append((req, cancel_event))
        return TurnResult("done", "u", "a", failed=True)

    service = _service(process=process, calls=calls)
    result = asyncio.run(
        service.prompt_send("prompt", session_id="existing", request_id="request-1")
    )

    req, passed_event = captured[0]
    registered = next(value for name, value in calls if name == "register")
    unregistered = next(value for name, value in calls if name == "unregister")
    assert req.session_id == "existing"
    assert req.agent_id == "researcher"
    assert req.user_text == "prompt"
    assert req.source == "mcp"
    assert req.permission_mode == "ask"
    assert req.user_msg_id
    assert registered[2].startswith("exec_")
    assert {key: getattr(req, key) for key in service.context.authority} == dict(
        service.context.authority
    )
    assert req.interaction == "non-interactive"
    assert registered[0] == "existing"
    assert registered[2].startswith("exec_")
    assert unregistered == registered
    assert _active(service) == ()
    assert _payload(result)["failed"] is True


def test_prompt_send_registers_exact_execution_before_dispatch() -> None:
    captured = []
    entered = threading.Event()

    def process(req, *, cancel_event):
        captured.append(req)
        with service._active_lock:
            active = service._active_by_request["request-1"]
        assert active.execution_id.startswith("exec_")
        entered.set()
        return TurnResult("done", req.user_msg_id, req.user_msg_id + "_reply")

    service = _service(process=process)
    result = asyncio.run(
        service.prompt_send("prompt", session_id="existing", request_id="request-1")
    )

    assert entered.is_set()
    assert result.is_error is False
    request = captured[0]
    assert request.user_msg_id


def test_cancel_barrier_before_admission_never_activates_prompt(monkeypatch) -> None:
    """A cancel racing the worker admission is consumed before activation."""
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdmission

    admitted = threading.Event()
    release = threading.Event()
    activated = threading.Event()
    failed: list[tuple[str, str]] = []

    class Adapter:
        def __init__(self, **_kwargs):
            pass

        def admit(self, *_args, **_kwargs):
            admitted.set()
            assert release.wait(30)
            return CanonicalAgentAdmission("exec-barrier", "existing", 0)

        def fail_admission(self, admission, *, reason_code, target=None):
            failed.append((admission.execution_id, reason_code))

        async def activate(self, _admission, *, on_activated=None):
            activated.set()

    monkeypatch.setattr(
        "openprogram.runtime.conversation.production_driver.CanonicalAgentAdapter", Adapter,
    )
    service = _service()

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(admitted.wait, 1)
        assert (await service.prompt_cancel("existing")).content[0].text == (
            '{"cancelled":true,"session_id":"existing"}'
        )
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert activated.is_set() is False
    assert failed == []
    assert _active(service) == ()
    with service._active_lock:
        assert service._cleaning_sessions == set()


def test_pre_admission_cancel_cleans_guard_before_next_prompt(monkeypatch) -> None:
    from openprogram.runtime.conversation.production_driver import CanonicalAgentAdmission

    first_admit = threading.Event()
    release_first = threading.Event()
    second_active = threading.Event()
    release_second = threading.Event()
    admissions = 0

    class Adapter:
        def __init__(self, **_kwargs):
            pass

        def admit(self, *_args, **_kwargs):
            nonlocal admissions
            admissions += 1
            if admissions == 1:
                first_admit.set()
                assert release_first.wait(30)
                return CanonicalAgentAdmission("exec-first", "existing", 0)
            return CanonicalAgentAdmission("exec-second", "existing", 0)

        def fail_admission(self, *_args, **_kwargs):
            return None

        async def activate(self, admission, *, on_activated=None):
            if admission.execution_id == "exec-second":
                second_active.set()
                await asyncio.to_thread(release_second.wait, 2)
            return None, TurnResult("done", "u", "a")

    monkeypatch.setattr(
        "openprogram.runtime.conversation.production_driver.CanonicalAgentAdapter", Adapter,
    )
    service = _service(cancel=lambda _execution_id: SimpleNamespace(
        execution=SimpleNamespace(status="cancelling")
    ))

    async def scenario():
        first = asyncio.create_task(
            service.prompt_send("first", session_id="existing", request_id="first")
        )
        await asyncio.to_thread(first_admit.wait, 1)
        assert _payload(await service.prompt_cancel("existing"))["cancelled"] is True
        release_first.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        with service._active_lock:
            assert service._cleaning_sessions == set()

        second = asyncio.create_task(
            service.prompt_send("second", session_id="existing", request_id="second")
        )
        await asyncio.to_thread(second_active.wait, 1)
        assert _payload(await service.prompt_cancel("existing"))["cancelled"] is True
        release_second.set()
        with pytest.raises(asyncio.CancelledError):
            await second

    asyncio.run(scenario())
    assert admissions == 2
    assert _active(service) == ()


def test_prompt_cancel_without_canonical_result_does_not_cleanup() -> None:
    entered = threading.Event()
    release = threading.Event()

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("normal", "u", "a")

    service = _service(process=process, cancel=lambda _execution_id: None)

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        record = _active(service)[0]
        result = await service.prompt_cancel("existing")
        assert _payload(result) == {"session_id": "existing", "cancelled": False}
        assert not record.thread_cancel.is_set()
        assert _active(service) == (record,)
        release.set()
        return await task

    result = asyncio.run(scenario())
    assert _payload(result)["text"] == "normal"


def test_sync_mcp_close_requires_async_lifecycle_inside_running_loop() -> None:
    service = _service()

    async def scenario():
        with pytest.raises(RuntimeError, match="requires await aclose"):
            service.close()
        assert service._closed is False
        await service.aclose()

    asyncio.run(scenario())


@pytest.mark.parametrize("session_id", ["unknown", "malformed"])
def test_prompt_send_rejects_unknown_or_malformed_supplied_session(session_id) -> None:
    db = FakeSessionDB()
    dispatched = []
    service = _service(db=db, process=lambda *args, **kwargs: dispatched.append(args))

    with pytest.raises(McpError) as caught:
        asyncio.run(
            service.prompt_send("prompt", session_id=session_id, request_id="request-1")
        )

    assert caught.value.error.code == mcp_types.INVALID_PARAMS
    assert caught.value.error.message == "invalid MCP prompt session"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert db.created == []
    assert dispatched == []


def test_prompt_send_rejects_duplicate_request_id_without_dispatch() -> None:
    entered = threading.Event()
    release = threading.Event()

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("first", "u", "a")

    service = _service(process=process)

    async def scenario():
        first = asyncio.create_task(
            service.prompt_send("first", session_id="existing", request_id="same")
        )
        await asyncio.to_thread(entered.wait, 1)
        second = await service.prompt_send(
            "second", session_id="existing", request_id="same"
        )
        release.set()
        await first
        return second

    second = asyncio.run(scenario())
    assert second.is_error is True
    assert _payload(second) == {"error": "prompt execution failed"}


@pytest.mark.parametrize("rejection", ["closed", "duplicate"])
def test_rejected_omitted_session_does_not_create_orphan(rejection) -> None:
    db = FakeSessionDB()
    entered = threading.Event()
    release = threading.Event()

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("first", "u", "a")

    service = _service(db=db, process=process)

    async def scenario():
        first = None
        if rejection == "closed":
            await service.aclose()
        else:
            first = asyncio.create_task(
                service.prompt_send("first", session_id="existing", request_id="same")
            )
            await asyncio.to_thread(entered.wait, 1)
        before = list(db.created)
        rejected = await service.prompt_send(
            "rejected", session_id=None, request_id="same"
        )
        assert db.created == before
        if first is not None:
            release.set()
            await first
        return rejected

    rejected = asyncio.run(scenario())
    assert rejected.is_error is True
    assert _payload(rejected) == {"error": "prompt execution failed"}


def test_concurrent_requests_are_isolated_and_completion_removes_only_owner() -> None:
    entered = {name: threading.Event() for name in ("one", "two")}
    release = {name: threading.Event() for name in ("one", "two")}

    def process(req, *, cancel_event):
        entered[req.user_text].set()
        release[req.user_text].wait(2)
        return TurnResult(req.user_text, "u", f"a-{req.user_text}")

    service = _service(process=process)

    async def scenario():
        one = asyncio.create_task(
            service.prompt_send("one", session_id="existing", request_id="r1")
        )
        two = asyncio.create_task(
            service.prompt_send("two", session_id="second", request_id="r2")
        )
        await asyncio.gather(
            asyncio.to_thread(entered["one"].wait, 1),
            asyncio.to_thread(entered["two"].wait, 1),
        )
        assert {item.request_id for item in _active(service)} == {"r1", "r2"}
        release["one"].set()
        await one
        assert tuple(item.request_id for item in _active(service)) == ("r2",)
        release["two"].set()
        await two

    asyncio.run(scenario())
    assert _active(service) == ()


def test_prompt_cancel_owned_request_performs_complete_idempotent_cleanup() -> None:
    calls = []
    questions = FakeQuestions()
    bus = create_event_bus()
    audit = []
    bus.subscribe(lambda event: audit.append(event), types={"mcp.request.cancelled"})
    entered = threading.Event()
    release = threading.Event()

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("late", "u", "a")

    service = _service(calls=calls, questions=questions, bus=bus, process=process)

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        record = _active(service)[0]
        first = await service.prompt_cancel("existing")
        second = await service.prompt_cancel("existing")
        await service.cancel_request("r1", reason="secret-repeat")
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return record, first, second

    record, first, second = asyncio.run(scenario())

    assert _payload(first) == {"session_id": "existing", "cancelled": True}
    assert _payload(second) == {"session_id": "existing", "cancelled": False}
    assert record.thread_cancel.is_set() and record.tool_cancel.is_set()
    assert calls == [
        ("register", ("existing", record.thread_cancel, record.execution_id)),
        ("cancel", record.execution_id),
        ("unregister", ("existing", record.thread_cancel, record.execution_id)),
    ]
    bus.emit(
        make_event(
            "question.asked",
            "agent",
            {
                "id": "late-question",
                "session_id": "existing",
                "execution_id": record.execution_id,
            },
        )
    )
    assert len(audit) == 1
    assert audit[0].payload == {
        "request_id": "r1",
        "execution_id": record.execution_id,
        "session_id": "existing",
        "client_id": "0123456789abcdef",
        "reason": "prompt_cancel",
    }
    assert "secret" not in repr(audit[0])


def test_prompt_cancel_waits_for_async_canonical_cancel_before_cleanup() -> None:
    process_started = threading.Event()
    process_release = threading.Event()
    cancel_started = threading.Event()
    cancel_release = threading.Event()
    calls = []

    async def cancel(execution_id):
        calls.append(("start", execution_id))
        cancel_started.set()
        await asyncio.to_thread(cancel_release.wait, 2)
        calls.append(("done", execution_id))
        return SimpleNamespace(execution=SimpleNamespace(status="cancelling"))

    def process(req, *, cancel_event):
        process_started.set()
        process_release.wait(2)
        return TurnResult("late", "u", "a")

    service = _service(process=process, cancel=cancel)

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(process_started.wait, 1)
        record = _active(service)[0]
        cancel_task = asyncio.create_task(service.prompt_cancel("existing"))
        assert await asyncio.to_thread(cancel_started.wait, 1)
        assert not record.thread_cancel.is_set()
        cancel_release.set()
        result = await cancel_task
        assert _payload(result)["cancelled"] is True
        assert record.thread_cancel.is_set(), calls
        process_release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        return result

    result = asyncio.run(scenario())
    assert _payload(result)["cancelled"] is True
    assert calls[0][0] == "start" and calls[-1][0] == "done"


def test_external_prompt_cancellation_waits_for_async_canonical_cancel() -> None:
    process_started = threading.Event()
    process_release = threading.Event()
    cancel_started = threading.Event()
    cancel_release = threading.Event()

    async def cancel(execution_id):
        cancel_started.set()
        await asyncio.to_thread(cancel_release.wait, 2)
        return SimpleNamespace(execution=SimpleNamespace(status="cancelling"))

    def process(req, *, cancel_event):
        process_started.set()
        process_release.wait(2)
        return TurnResult("late", "u", "a")

    service = _service(process=process, cancel=cancel)

    async def scenario():
        prompt = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(process_started.wait, 1)
        record = _active(service)[0]
        prompt.cancel()
        assert await asyncio.to_thread(cancel_started.wait, 1)
        assert not record.thread_cancel.is_set()
        cancel_release.set()
        with pytest.raises(asyncio.CancelledError):
            await prompt
        assert record.thread_cancel.is_set()
        process_release.set()

    asyncio.run(scenario())


@pytest.mark.parametrize("error", ["terminal", "unexpected"])
def test_prompt_cancel_service_failure_preserves_live_turn(error) -> None:
    from openprogram.runtime.execution import run_control as execution_run_control

    entered = threading.Event()
    release = threading.Event()
    audit = []
    questions = FakeQuestions()
    bus = create_event_bus()
    bus.subscribe(lambda event: audit.append(event), types={"mcp.request.cancelled"})

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("normal", "u", "a")

    def cancel(execution_id):
        if error == "terminal":
            raise execution_run_control.ExecutionNotCancellable(
                execution_id, {"execution_id": execution_id, "status": "completed"}
            )
        raise RuntimeError("store failure")

    service = _service(
        process=process, questions=questions, bus=bus, cancel=cancel,
    )

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        record = _active(service)[0]
        result = await service.prompt_cancel("existing")
        assert _payload(result) == {"session_id": "existing", "cancelled": False}
        assert not record.thread_cancel.is_set()
        assert not record.tool_cancel.is_set()
        assert _active(service) == (record,)
        release.set()
        normal = await task
        assert _payload(normal)["text"] == "normal"

    asyncio.run(scenario())
    assert audit == []


def test_prompt_cancel_not_found_allows_only_verified_pre_placeholder() -> None:
    from openprogram.runtime.execution import run_control as execution_run_control

    entered = threading.Event()
    release = threading.Event()
    db = CanonicalSessionDB()
    questions = FakeQuestions()
    audit = []
    bus = create_event_bus()
    bus.subscribe(lambda event: audit.append(event), types={"mcp.request.cancelled"})

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("late", "u", "a")

    service = _service(
        db=db, process=process, questions=questions, bus=bus,
        cancel=lambda execution_id: (_ for _ in ()).throw(
            execution_run_control.ExecutionNotFound(execution_id)
        ),
    )

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        record = _active(service)[0]
        result = await service.prompt_cancel("existing")
        assert _payload(result)["cancelled"] is False
        assert not record.thread_cancel.is_set()
        release.set()
        await task
        return record

    asyncio.run(scenario())
    assert audit == []


@pytest.mark.parametrize("lookup", ["placeholder", "store_failure", "retired"])
def test_prompt_cancel_not_found_guards(lookup) -> None:
    from openprogram.runtime.execution import run_control as execution_run_control

    entered = threading.Event()
    release = threading.Event()
    execution_nodes = []
    db = CanonicalSessionDB(execution_nodes)
    questions = FakeQuestions()

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("normal", "u", "a")

    def cancel(execution_id):
        raise execution_run_control.ExecutionNotFound(execution_id)

    service = _service(db=db, process=process, questions=questions, cancel=cancel)

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        record = _active(service)[0]
        if lookup == "placeholder":
            db.nodes.append(SimpleNamespace(id=record.execution_id))
        elif lookup == "store_failure":
            db.get_nodes = lambda _session_id: (_ for _ in ()).throw(
                RuntimeError("read failed")
            )
        else:
            service._current_cancel_event = (
                lambda _session_id, *, execution_id: None
            )
        result = await service.prompt_cancel("existing")
        assert _payload(result) == {"session_id": "existing", "cancelled": False}
        assert not record.thread_cancel.is_set()
        assert _active(service) == (record,)
        release.set()
        await task

    asyncio.run(scenario())


def test_abandoned_outer_cancel_keeps_owner_until_late_worker_returns() -> None:
    entered = threading.Event()
    release = threading.Event()
    worker_done = threading.Event()

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        worker_done.set()
        return TurnResult(req.user_text, "u", "a")

    def fail(_execution_id):
        raise RuntimeError("cancel service unavailable")

    service = _service(process=process, cancel=fail)

    async def scenario():
        old = asyncio.create_task(
            service.prompt_send("old", session_id="existing", request_id="old-r")
        )
        await asyncio.to_thread(entered.wait, 1)
        old_record = _active(service)[0]
        old.cancel()
        with pytest.raises(asyncio.CancelledError):
            await old
        assert _active(service) == (old_record,)
        assert not old_record.thread_cancel.is_set()

        blocked = await service.prompt_send(
            "successor", session_id="existing", request_id="new-r"
        )
        assert _payload(blocked) == {"error": "prompt execution failed"}
        assert not worker_done.is_set()

        release.set()
        await asyncio.to_thread(worker_done.wait, 1)
        for _ in range(20):
            if not _active(service):
                break
            await asyncio.sleep(0.01)
        assert _active(service) == ()

        result = await service.prompt_send(
            "successor", session_id="existing", request_id="new-r"
        )
        assert _payload(result)["text"] == "successor"

    asyncio.run(scenario())


def test_prompt_cancel_foreign_completed_and_stale_records_have_no_effect() -> None:
    calls = []
    own = _service(calls=calls)
    entered = threading.Event()
    release = threading.Event()

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("done", "u", "a")

    foreign = _service(calls=calls, process=process)

    async def scenario():
        task = asyncio.create_task(
            foreign.prompt_send("prompt", session_id="existing", request_id="foreign-r")
        )
        await asyncio.to_thread(entered.wait, 1)
        record = _active(foreign)[0]
        assert _payload(await own.prompt_cancel("existing"))["cancelled"] is False
        assert _payload(await own.prompt_cancel("unknown"))["cancelled"] is False
        assert not record.thread_cancel.is_set() and not record.tool_cancel.is_set()
        assert len(_active(foreign)) == 1
        release.set()
        await task

    asyncio.run(scenario())
    assert not any(name == "cancel" for name, _ in calls)


def test_two_services_cannot_share_or_cross_cancel_one_process_session() -> None:
    session_id = "shared-mcp-session"
    db = FakeSessionDB()
    db.sessions[session_id] = {"id": session_id, "agent_id": "main"}
    entered = {"a": threading.Event(), "b": threading.Event()}
    release = {"a": threading.Event(), "b": threading.Event()}
    cleanup = []
    questions_a = FakeQuestions()
    questions_b = FakeQuestions()

    def process(label):
        def run(req, *, cancel_event):
            entered[label].set()
            release[label].wait(2)
            return TurnResult(label, "u", f"assistant-{label}")

        return run

    def service(label, questions, client_id):
        return MCPService(
            _context(client_id),
            session_db=db,
            process_user_turn=process(label),
            cancel_execution=lambda execution_id, **_kwargs: (
                cleanup.append((label, "cancel", execution_id))
                or ObservedCancelSubmission(
                    command=SimpleNamespace(status=CommandStatus.APPLYING),
                    execution=SimpleNamespace(status="cancelling"),
                    accepted=True,
                )
            ),
            question_registry_getter=lambda: questions,
            event_bus_getter=create_event_bus,
        )

    service_a = service("a", questions_a, "0123456789abcdef")
    service_b = service("b", questions_b, "fedcba9876543210")

    async def scenario():
        task_a = asyncio.create_task(
            service_a.prompt_send("a", session_id=session_id, request_id="request-a")
        )
        await asyncio.to_thread(entered["a"].wait, 1)
        record_a = _active(service_a)[0]

        result_b = await asyncio.wait_for(
            service_b.prompt_send(
                "b", session_id=session_id, request_id="request-b-rejected"
            ),
            30,
        )
        assert result_b.is_error is True
        assert record_a.execution_id in _payload(result_b)["error"], "it names who has the conversation"
        assert not entered["b"].is_set()

        assert _payload(await service_a.prompt_cancel(session_id))["cancelled"] is True
        assert record_a.thread_cancel.is_set()
        assert cleanup == [("a", "cancel", record_a.execution_id)]
        release["a"].set()
        with pytest.raises(asyncio.CancelledError):
            await task_a

        task_b = asyncio.create_task(
            service_b.prompt_send("b", session_id=session_id, request_id="request-b")
        )
        await asyncio.to_thread(entered["b"].wait, 1)
        record_b = _active(service_b)[0]

        await service_a.aclose()
        assert not record_b.thread_cancel.is_set()
        assert not record_b.tool_cancel.is_set()
        assert cleanup == [("a", "cancel", record_a.execution_id)]

        assert _payload(await service_b.prompt_cancel(session_id))["cancelled"] is True
        release["b"].set()
        with pytest.raises(asyncio.CancelledError):
            await task_b

    try:
        asyncio.run(scenario())
    finally:
        release["a"].set()
        release["b"].set()
        service_a.close()
        service_b.close()


@pytest.mark.parametrize("operation", ["prompt_cancel", "close"])
def test_old_owner_cleanup_cannot_cross_concurrent_session_handover(operation) -> None:
    from openprogram.runtime.agent.questions import QuestionRegistry
    session_id = f"handover-{operation}"
    db = FakeSessionDB()
    db.sessions[session_id] = {"id": session_id, "agent_id": "main"}
    turn_entered = threading.Event()
    release_turn = threading.Event()
    owner_sampled = threading.Event()
    release_owner_sample = threading.Event()
    cleanup = []
    questions = QuestionRegistry()

    def process(req, *, cancel_event):
        turn_entered.set()
        release_turn.wait(2)
        return TurnResult("old", "u", "a")

    def acquire_cleanup(selected_session_id, event):
        del selected_session_id, event
        owner_sampled.set()
        release_owner_sample.wait(2)
        return True

    service = MCPService(
        _context(),
        session_db=db,
        process_user_turn=process,
        acquire_cancel_cleanup=acquire_cleanup,
        release_cancel_cleanup=lambda selected_session_id, event: None,
            cancel_execution=lambda execution_id, **_kwargs: (
                cleanup.append(("cancel", execution_id))
                or ObservedCancelSubmission(
                    command=SimpleNamespace(status=CommandStatus.APPLYING),
                    execution=SimpleNamespace(status="cancelling"),
                    accepted=True,
                )
            ),
        question_registry_getter=lambda: questions,
        event_bus_getter=create_event_bus,
    )
    foreign_event = threading.Event()

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send(
                "old", session_id=session_id, request_id=f"request-{operation}"
            )
        )
        await asyncio.to_thread(turn_entered.wait, 1)
        record = _active(service)[0]

        result = {}

        def cancel_old_owner():
            if operation == "prompt_cancel":
                result["value"] = _payload(asyncio.run(service.prompt_cancel(session_id)))
            else:
                service.close()

        cancel_thread = threading.Thread(target=cancel_old_owner)
        cancel_thread.start()
        assert owner_sampled.wait(30)
        release_owner_sample.set()
        cancel_thread.join(30)

        assert not cancel_thread.is_alive()
        if operation == "prompt_cancel":
            assert result["value"] == {"session_id": session_id, "cancelled": True}
        assert record.thread_cancel.is_set()
        assert record.tool_cancel.is_set()
        assert not foreign_event.is_set()
        assert cleanup == [("cancel", record.execution_id)]

        await service.aclose()

        release_turn.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    try:
        asyncio.run(scenario())
    finally:
        release_owner_sample.set()
        release_turn.set()
        service.close()


def test_question_events_decline_only_current_service_active_request(monkeypatch) -> None:
    bus = create_event_bus()
    wait_calls = []
    _patch_wait_decline(monkeypatch, wait_calls)
    own_questions = FakeQuestions()
    foreign_questions = FakeQuestions()
    entered = {"existing": threading.Event(), "second": threading.Event()}
    release = {"existing": threading.Event(), "second": threading.Event()}

    def process(req, *, cancel_event):
        entered[req.session_id].set()
        release[req.session_id].wait(2)
        return TurnResult("done", "u", "a")

    own = _service(bus=bus, questions=own_questions, process=process)
    foreign = _service(bus=bus, questions=foreign_questions, process=process)

    async def scenario():
        own_task = asyncio.create_task(
            own.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        foreign_task = asyncio.create_task(
            foreign.prompt_send("prompt", session_id="second", request_id="r2")
        )
        await asyncio.gather(
            asyncio.to_thread(entered["existing"].wait, 1),
            asyncio.to_thread(entered["second"].wait, 1),
        )
        own_record = _active(own)[0]
        foreign_record = _active(foreign)[0]
        own_questions.pending["q-own"] = own_record.execution_id
        own_questions.pending["q-sibling"] = foreign_record.execution_id
        own_questions.pending["q-ownerless"] = ""
        foreign_questions.pending["q-foreign"] = foreign_record.execution_id
        await asyncio.to_thread(bus.emit,
            make_event(
                "question.asked",
                "agent",
                {"id": "q-own", "session_id": "existing"},
            )
        )
        await asyncio.to_thread(bus.emit,
            make_event(
                "question.asked",
                "agent",
                {"id": "q-foreign", "session_id": "second"},
            )
        )
        for question_id in ("q-sibling", "q-ownerless"):
            await asyncio.to_thread(
                bus.emit,
                make_event(
                    "question.asked",
                    "agent",
                    {"id": question_id, "session_id": "existing"},
                )
            )
        await asyncio.to_thread(
            bus.emit, make_event("question.asked", "agent", {"bad": "event"})
        )
        release["existing"].set()
        release["second"].set()
        await asyncio.gather(own_task, foreign_task)
        await asyncio.to_thread(bus.emit,
            make_event(
                "question.asked",
                "agent",
                {"id": "q-completed", "session_id": "existing"},
            )
        )

    asyncio.run(scenario())

    assert [call["wait_id"] for call in wait_calls] == ["q-own", "q-foreign"]
    assert all(call["action"] == "execution.wait.decline" for call in wait_calls)


def test_question_event_requires_registry_exact_owner(monkeypatch) -> None:
    bus = create_event_bus()
    wait_calls = []
    _patch_wait_decline(monkeypatch, wait_calls)
    questions = FakeQuestions()
    entered = threading.Event()
    release = threading.Event()

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("done", "u", "a")

    service = _service(bus=bus, questions=questions, process=process)

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        execution_id = _active(service)[0].execution_id

        questions.pending["q-ownerless"] = ""
        await asyncio.to_thread(bus.emit, make_event("question.asked", "agent", {
            "id": "q-ownerless", "session_id": "existing",
            "execution_id": execution_id,
        }))
        questions.pending["q-conflict"] = execution_id
        await asyncio.to_thread(bus.emit, make_event("question.asked", "agent", {
            "id": "q-conflict", "session_id": "existing",
            "execution_id": "other-execution_reply",
        }))
        questions.pending.pop("q-missing", None)
        await asyncio.to_thread(bus.emit, make_event("question.asked", "agent", {
            "id": "q-missing", "session_id": "existing",
            "execution_id": execution_id,
        }))
        original_list_pending = questions.list_pending
        questions.list_pending = lambda _session_id: (_ for _ in ()).throw(
            RuntimeError("registry unavailable")
        )
        await asyncio.to_thread(bus.emit, make_event("question.asked", "agent", {
            "id": "q-registry-failure", "session_id": "existing",
            "execution_id": execution_id,
        }))
        questions.list_pending = original_list_pending
        questions.pending["q-valid-payload"] = execution_id
        await asyncio.to_thread(bus.emit, make_event("question.asked", "agent", {
            "id": "q-valid-payload", "session_id": "existing",
            "execution_id": execution_id,
        }))
        questions.pending["q-valid-registry"] = execution_id
        await asyncio.to_thread(bus.emit, make_event("question.asked", "agent", {
            "id": "q-valid-registry", "session_id": "existing",
        }))
        release.set()
        await task

    asyncio.run(scenario())
    assert [call["wait_id"] for call in wait_calls] == [
        "q-valid-payload", "q-valid-registry",
    ]
    assert all(call["action"] == "execution.wait.decline" for call in wait_calls)


def test_question_event_declines_using_same_registry_instance_used_for_ownership(
    monkeypatch,
) -> None:
    bus = create_event_bus()
    wait_calls = []
    _patch_wait_decline(monkeypatch, wait_calls)
    owner_registry = FakeQuestions()
    other_registry = FakeQuestions()
    entered = threading.Event()
    release = threading.Event()
    getter_calls = []

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("done", "u", "a")

    service = _service(bus=bus, questions=owner_registry, process=process)

    def getter():
        getter_calls.append(True)
        return owner_registry if len(getter_calls) == 1 else other_registry

    service._question_registry_getter = getter

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        execution_id = _active(service)[0].execution_id
        owner_registry.pending["q-exact"] = execution_id
        await asyncio.to_thread(bus.emit, make_event("question.asked", "agent", {
            "id": "q-exact", "session_id": "existing",
        }))
        release.set()
        await task

    asyncio.run(scenario())
    assert getter_calls == [True]
    assert [call["wait_id"] for call in wait_calls] == ["q-exact"]
    assert wait_calls[0]["action"] == "execution.wait.decline"
    assert other_registry.pending == {}


def test_question_claim_and_cancellation_coordinate_on_active_ownership(
    monkeypatch,
) -> None:
    question_entered = threading.Event()
    release_question = threading.Event()
    turn_entered = threading.Event()
    release_turn = threading.Event()
    cancel_done = threading.Event()

    def process(req, *, cancel_event):
        turn_entered.set()
        release_turn.wait(2)
        return TurnResult("late", "u", "a")

    bus = create_event_bus()
    wait_calls = []
    _patch_wait_decline(
        monkeypatch, wait_calls, started=question_entered, release=release_question,
    )
    questions = FakeQuestions()
    service = _service(bus=bus, questions=questions, process=process)

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(turn_entered.wait, 1)
        questions.pending["q-race"] = _active(service)[0].execution_id
        emit_thread = threading.Thread(
            target=lambda: bus.emit(
                make_event(
                    "question.asked",
                    "agent",
                    {"id": "q-race", "session_id": "existing"},
                )
            )
        )
        emit_thread.start()
        await asyncio.to_thread(question_entered.wait, 1)

        def cancel():
            asyncio.run(service.prompt_cancel("existing"))
            cancel_done.set()

        cancel_thread = threading.Thread(target=cancel)
        cancel_thread.start()
        assert not cancel_done.wait(0.05)
        release_question.set()
        emit_thread.join(1)
        cancel_thread.join(1)
        release_turn.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert [call["wait_id"] for call in wait_calls] == ["q-race"]
    assert wait_calls[0]["action"] == "execution.wait.decline"


def test_close_unsubscribes_once_and_cleans_only_owned_requests() -> None:
    bus = create_event_bus()
    questions = FakeQuestions()
    calls = []
    entered = threading.Event()
    release = threading.Event()

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("late", "u", "a")

    service = _service(bus=bus, questions=questions, calls=calls, process=process)

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        await service.aclose()
        await service.aclose()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    bus.emit(
        make_event(
            "question.asked",
            "agent",
            {"id": "after-close", "session_id": "existing"},
        )
    )

    assert _active(service) == ()
    assert [name for name, _ in calls].count("cancel") == 1


def test_prompt_send_async_cancellation_cleans_then_reraises_and_drops_late_result() -> (
    None
):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("late-secret", "u", "late-a")

    service = _service(process=process, calls=calls)

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _active(service) == ()
        release.set()
        async def wait_for_cleanup():
            while (
                sum(name == "cancel" for name, _ in calls) < 1
                or sum(name == "unregister" for name, _ in calls) < 1
            ):
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_cleanup(), timeout=30)

    asyncio.run(scenario())
    assert [name for name, _ in calls].count("cancel") == 1
    assert [name for name, _ in calls].count("unregister") == 1


@pytest.mark.parametrize("operation", ["prompt_cancel", "close"])
def test_cancelled_late_worker_exception_cannot_publish_result(operation) -> None:
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        raise RuntimeError("secret-late-worker")

    service = _service(process=process, calls=calls)

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        if operation == "prompt_cancel":
            assert _payload(await service.prompt_cancel("existing"))["cancelled"] is True
        else:
            await service.aclose()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())
    assert [name for name, _ in calls].count("cancel") == 1
    assert [name for name, _ in calls].count("unregister") == 1


def test_cancelled_late_worker_cannot_remove_reused_request_record() -> None:
    entered = {"old": threading.Event(), "new": threading.Event()}
    release = {"old": threading.Event(), "new": threading.Event()}
    calls = []

    def process(req, *, cancel_event):
        entered[req.user_text].set()
        release[req.user_text].wait(2)
        return TurnResult(req.user_text, "u", f"a-{req.user_text}")

    service = _service(process=process, calls=calls)

    async def scenario():
        old = asyncio.create_task(
            service.prompt_send("old", session_id="existing", request_id="reused")
        )
        await asyncio.to_thread(entered["old"].wait, 1)
        old_id = _active(service)[0].execution_id
        assert _payload(await service.prompt_cancel("existing"))["cancelled"] is True
        # The old turn still works on its branch, so no other turn starts there.
        refused = await service.prompt_send("new", session_id="existing", request_id="reused")
        assert refused.is_error is True
        assert old_id in _payload(refused)["error"]
        assert not entered["new"].is_set()
        new = asyncio.create_task(
            service.prompt_send("new", session_id="second", request_id="reused")
        )
        await asyncio.to_thread(entered["new"].wait, 1)
        release["old"].set()
        with pytest.raises(asyncio.CancelledError):
            await old
        assert len(_active(service)) == 1
        assert _active(service)[0].request_id == "reused"
        assert not _active(service)[0].thread_cancel.is_set()
        new_event = _active(service)[0].thread_cancel
        release["new"].set()
        result = await new
        assert _payload(result)["text"] == "new"
        unregistered_events = [
            value[1] for name, value in calls if name == "unregister"
        ]
        assert unregistered_events.count(new_event) == 1

    asyncio.run(scenario())


def test_new_same_session_request_is_rejected_until_old_cleanup_finishes() -> None:
    old_entered = threading.Event()
    old_release = threading.Event()
    cleanup_entered = threading.Event()
    cleanup_release = threading.Event()
    new_entered = threading.Event()

    def process(req, *, cancel_event):
        if req.user_text == "old":
            old_entered.set()
            old_release.wait(2)
        else:
            new_entered.set()
        return TurnResult(req.user_text, "u", f"a-{req.user_text}")

    service = _service(process=process)

    def blocking_cancel(_execution_id, **_kwargs):
        cleanup_entered.set()
        cleanup_release.wait(2)
        return ObservedCancelSubmission(
            command=SimpleNamespace(status=CommandStatus.APPLYING),
            execution=SimpleNamespace(status="cancelling"),
            accepted=True,
        )

    service._cancel_execution = blocking_cancel

    async def scenario():
        old = asyncio.create_task(
            service.prompt_send("old", session_id="existing", request_id="old-r")
        )
        await asyncio.to_thread(old_entered.wait, 1)
        cancel_thread = threading.Thread(
            target=lambda: asyncio.run(service.prompt_cancel("existing"))
        )
        cancel_thread.start()
        await asyncio.to_thread(cleanup_entered.wait, 1)
        new = asyncio.create_task(
            service.prompt_send("new", session_id="existing", request_id="new-r")
        )
        blocked = await asyncio.wait_for(new, 30)
        assert blocked.is_error is True
        assert _payload(blocked) == {"error": "prompt execution failed"}
        assert not new_entered.is_set()
        cleanup_release.set()
        cancel_thread.join(1)
        old_release.set()
        with pytest.raises(asyncio.CancelledError):
            await old
        later = await service.prompt_send(
            "new", session_id="existing", request_id="later-r"
        )
        assert _payload(later)["text"] == "new"

    asyncio.run(scenario())


@pytest.mark.parametrize("kind", ["exception", "malformed"])
def test_prompt_send_failures_are_fixed_and_sanitized(kind) -> None:
    secret = "secret-dispatch-value"

    def process(req, *, cancel_event):
        if kind == "exception":
            raise RuntimeError(secret)
        return object()

    result = asyncio.run(
        _service(process=process).prompt_send(
            "prompt", session_id="existing", request_id="r1"
        )
    )
    assert result.is_error is True
    assert _payload(result) == {"error": "prompt execution failed"}
    assert secret not in result.model_dump_json()


def test_prompt_send_session_exception_is_fixed_invalid_params() -> None:
    class BrokenSessionDB(FakeSessionDB):
        def get_session(self, session_id):
            raise RuntimeError("secret-session-value")

    with pytest.raises(McpError) as caught:
        asyncio.run(
            _service(db=BrokenSessionDB()).prompt_send(
                "prompt", session_id="existing", request_id="r1"
            )
        )

    assert caught.value.error.code == mcp_types.INVALID_PARAMS
    assert caught.value.error.message == "invalid MCP prompt session"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "secret-session-value" not in str(caught.value)


def test_cancel_request_cleanup_callback_failures_do_not_retain_ownership() -> None:
    entered = threading.Event()
    release = threading.Event()

    def process(req, *, cancel_event):
        entered.set()
        release.wait(2)
        return TurnResult("late", "u", "a")

    def fail(*_args, **_kwargs):
        raise RuntimeError("secret-cleanup-value")

    bus = create_event_bus()
    current_events = {}
    cleanup_leases = {}

    def register(session_id, event, *, execution_id):
        current_events[(session_id, execution_id)] = event

    def acquire_cleanup(session_id, event):
        if (
            not any(
                key[0] == session_id and candidate is event
                for key, candidate in current_events.items()
            )
            or session_id in cleanup_leases
        ):
            return False
        cleanup_leases[session_id] = event
        return True

    def release_cleanup(session_id, event):
        if cleanup_leases.get(session_id) is event:
            cleanup_leases.pop(session_id, None)

    service = MCPService(
        _context(),
        session_db=FakeSessionDB(),
        process_user_turn=process,
        register_cancel_event=register,
        unregister_cancel_event=fail,
        current_cancel_event=lambda session_id, *, execution_id: current_events.get(
            (session_id, execution_id)
        ),
        acquire_cancel_cleanup=acquire_cleanup,
        release_cancel_cleanup=release_cleanup,
        cancel_execution=fail,
        question_registry_getter=fail,
        event_bus_getter=lambda: bus,
    )

    async def scenario():
        task = asyncio.create_task(
            service.prompt_send("prompt", session_id="existing", request_id="r1")
        )
        await asyncio.to_thread(entered.wait, 1)
        await service.cancel_request("r1", reason="secret-caller-reason")
        assert _active(service)
        assert not service._active_by_request["r1"].thread_cancel.is_set()
        release.set()
        result = await task
        assert _payload(result)["text"] == "late"

    asyncio.run(scenario())
    assert cleanup_leases == {}
