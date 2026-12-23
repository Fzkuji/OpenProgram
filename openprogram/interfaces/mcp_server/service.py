from __future__ import annotations

import asyncio
import inspect
import logging
import math
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any, Protocol

import mcp.types as mcp_types
import anyio
from jsonschema import Draft202012Validator
from mcp.shared.exceptions import McpError

from openprogram.runtime.permissions.authority import (
    mcp_client_authority,
)
from openprogram.runtime.permissions import refusal
from openprogram.runtime.permissions.tool_authority import decide_tool_authority
from openprogram.runtime.context.session_database import SessionDB, default_db
from openprogram.models.providers.types import AgentTool, AgentToolResult
from openprogram.runtime.execution.control import ObservedCancelSubmission, submit_observed_cancel
from openprogram.interfaces.mcp_server.tools import json_result, prompt_result, to_mcp_content
from openprogram.models.providers.types import TextContent


_log = logging.getLogger(__name__)

_LIVE_ANNOTATE_LOCK = threading.Lock()
_LIVE_ANNOTATE_TIMESTAMPS: list[float] = []
_LIVE_ANNOTATE_MAX_PER_MIN = 20
_LIVE_ANNOTATE_WINDOW_S = 60.0
_LIVE_ANNOTATE_TTL_S = 5.0
_LIVE_REQUEST_LOCK = threading.Lock()
_LIVE_REQUEST_PENDING = False
_LIVE_REQUEST_TIMEOUT_S = 60.0
_LIVE_REQUEST_MAX_TASK_CHARS = 500


def _live_monotonic() -> float:
    return time.monotonic()


def _default_live_control_service():
    from openprogram.programs._host import services as _services

    return _services.lookup("live_control")


@dataclass(frozen=True)
class MCPClientContext:
    client_id: str
    authority: Mapping[str, Any]

    def __post_init__(self) -> None:
        expected = mcp_client_authority(self.client_id)
        if dict(self.authority) != expected:
            raise ValueError("invalid MCP client authority")
        object.__setattr__(self, "authority", MappingProxyType(expected))


@dataclass
class ActiveMCPRequest:
    request_id: str
    session_id: str
    client_id: str
    thread_cancel: threading.Event
    tool_cancel: asyncio.Event
    execution_id: str = ""
    execution_status_version: int | None = None
    question_registry: Any | None = None
    cancel_requested: bool = False
    cancel_reason: str = ""
    cancel_command_id: str = ""
    activation_started: bool = False
    worker_done: threading.Event = field(default_factory=threading.Event)
    outer_abandoned: threading.Event = field(default_factory=threading.Event)


class _RegisterCancelEvent(Protocol):
    def __call__(
        self,
        session_id: str,
        event: threading.Event,
        *,
        execution_id: str,
    ) -> bool: ...


class _UnregisterCancelEvent(Protocol):
    def __call__(
        self,
        session_id: str,
        event: threading.Event,
        *,
        execution_id: str,
    ) -> None: ...


class _CurrentCancelEvent(Protocol):
    def __call__(
        self,
        session_id: str,
        *,
        execution_id: str,
    ) -> threading.Event | None: ...


def _default_config() -> Mapping[str, Any]:
    from openprogram.state.user.config import read_config

    return read_config()


def _default_registry_get(name: str) -> AgentTool | None:
    from openprogram.programs._host.runtime import get

    return get(name)


def _default_registry_exposed_names() -> set[str]:
    from openprogram.programs._host.runtime import exposed_names

    return exposed_names()


def _default_register_cancel_event(
    session_id, event, *, execution_id: str,
) -> bool:
    del session_id, event, execution_id
    return True


def _default_unregister_cancel_event(
    session_id, event, *, execution_id: str,
) -> None:
    del session_id, event, execution_id


def _default_current_cancel_event(session_id, *, execution_id: str):
    del session_id, execution_id
    return None


def _default_acquire_cancel_cleanup(session_id, event) -> bool:
    del session_id, event
    return True


def _default_release_cancel_cleanup(session_id, event) -> None:
    del session_id, event


async def _default_cancel_execution(
    execution_id: str,
    *,
    command_id: str,
    expected_version: int,
    actor: Mapping[str, Any],
    reason_code: str,
) -> ObservedCancelSubmission:
    """Submit an MCP intent directly to the canonical control service."""
    from openprogram.runtime.execution import default_control_service

    return await submit_observed_cancel(
        default_control_service(),
        command_id=command_id,
        execution_id=execution_id,
        expected_version=expected_version,
        actor=actor,
        reason_code=reason_code,
    )


def _default_question_registry():
    from openprogram.runtime.agent.questions import get_question_registry

    return get_question_registry()


def _default_event_bus():
    from openprogram.runtime.events import get_event_bus

    return get_event_bus()


def _best_effort(
    callback: Callable[..., Any], *args: Any, **kwargs: Any,
) -> Any:
    try:
        return callback(*args, **kwargs)
    except Exception:
        return None


def _trusted_approval_denial(
    result: AgentToolResult,
    *,
    request: Any,
    tool_name: str,
    arguments: dict[str, Any],
) -> AgentToolResult | None:
    details = result.details
    if not isinstance(details, dict):
        return None
    reason_code = details.get("reason_code")
    if reason_code == "AUTHORITY_CAPABILITY_DENIED":
        decision = decide_tool_authority(request, tool_name, arguments)
        if decision.allowed or decision.reason_code != reason_code:
            return None
        return refusal.tool_result(refusal.mcp_authority(tool_name, decision), capability=decision.capability)
    gate = refusal.MCP_GATE_REFUSALS.get(reason_code)
    return refusal.tool_result(gate) if gate is not None else None


def _number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _session_row(row: Any) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        raise ValueError
    session_id = row.get("id")
    title = row.get("title")
    updated_at = row.get("updated_at")
    if (
        not isinstance(session_id, str)
        or not session_id
        or not isinstance(title, str)
        or not _number(updated_at)
    ):
        raise ValueError
    return {"id": session_id, "title": title, "updated_at": updated_at}


def _message_row(row: Any) -> dict[str, Any]:
    if not isinstance(row, Mapping):
        raise ValueError
    message_id = row.get("id")
    role = row.get("role")
    content = row.get("content")
    timestamp = row.get("timestamp")
    if (
        not isinstance(message_id, str)
        or not message_id
        or not isinstance(role, str)
        or not role
        or not isinstance(content, str)
        or not _number(timestamp)
    ):
        raise ValueError
    return {
        "id": message_id,
        "role": role,
        "content": content,
        "timestamp": timestamp,
    }


def _mcp_error(code: int, message: str) -> McpError:
    return McpError(mcp_types.ErrorData(code=code, message=message))


def _copy_json(value: Any) -> Any:
    if isinstance(value, Mapping):
        copied = {}
        for key, item in value.items():
            if type(key) is not str:
                raise TypeError
            copied[key] = _copy_json(item)
        return copied
    if isinstance(value, list):
        return [_copy_json(item) for item in value]
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise TypeError


def _execution_error() -> AgentToolResult:
    return AgentToolResult(
        content=[TextContent(text="Runtime tool execution failed")],
        details={"reason_code": "RUNTIME_TOOL_EXECUTION_FAILED"},
        is_error=True,
    )


class MCPService:
    _process_session_lock = threading.RLock()
    _process_session_owners: dict[str, ActiveMCPRequest] = {}

    def __init__(
        self,
        context: MCPClientContext,
        *,
        session_db: SessionDB | None = None,
        config_getter: Callable[[], Mapping[str, Any]] | None = None,
        registry_get: Callable[[str], AgentTool | None] | None = None,
        registry_exposed_names: Callable[[], set[str]] | None = None,
        process_user_turn: Callable[..., Any] | None = None,
        register_cancel_event: _RegisterCancelEvent | None = None,
        unregister_cancel_event: _UnregisterCancelEvent | None = None,
        current_cancel_event: _CurrentCancelEvent | None = None,
        acquire_cancel_cleanup: Callable[[str, threading.Event], bool] | None = None,
        release_cancel_cleanup: Callable[[str, threading.Event], None] | None = None,
        cancel_execution: Callable[[str], Any] | None = None,
        question_registry_getter: Callable[[], Any] | None = None,
        event_bus_getter: Callable[[], Any] | None = None,
        workspace_id: str | None = None,
        org_id: str | None = None,
        bound_session: str | None = None,
        is_wildcard: bool = True,
        live_control_service_getter: Callable[[], Any] | None = None,
    ) -> None:
        self.context = context
        self._session_db = session_db or default_db()
        self._workspace_id = workspace_id.strip() if isinstance(workspace_id, str) and workspace_id.strip() else None
        self._org_id = org_id.strip() if isinstance(org_id, str) and org_id.strip() else None
        self._bound_session = bound_session.strip() if isinstance(bound_session, str) and bound_session.strip() else None
        self._is_wildcard = bool(is_wildcard)
        self._config_getter = config_getter or _default_config
        self._live_control_service_getter = (
            live_control_service_getter or _default_live_control_service
        )
        self._registry_get = registry_get or _default_registry_get
        self._registry_exposed_names = (
            registry_exposed_names or _default_registry_exposed_names
        )
        if process_user_turn is None:
            from openprogram.runtime.conversation.turn_runtime import process_user_turn as _canonical_turn_runner
            process_user_turn = _canonical_turn_runner
        self._process_user_turn = process_user_turn
        self._register_cancel_event = (
            register_cancel_event or _default_register_cancel_event
        )
        self._unregister_cancel_event = (
            unregister_cancel_event or _default_unregister_cancel_event
        )
        self._current_cancel_event = (
            current_cancel_event or _default_current_cancel_event
        )
        self._acquire_cancel_cleanup = (
            acquire_cancel_cleanup or _default_acquire_cancel_cleanup
        )
        self._release_cancel_cleanup = (
            release_cancel_cleanup or _default_release_cancel_cleanup
        )
        self._cancel_execution = cancel_execution or _default_cancel_execution
        self._question_registry_getter = (
            question_registry_getter or _default_question_registry
        )
        self._event_bus = (event_bus_getter or _default_event_bus)()
        self._control_connection_id = uuid.uuid4().hex
        self._active_lock = threading.RLock()
        self._active_by_request: dict[str, ActiveMCPRequest] = {}
        self._request_by_session: dict[str, str] = {}
        self._registered_requests: dict[str, ActiveMCPRequest] = {}
        self._cleaning_sessions: set[str] = set()
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._logging_level = "info"
        self._unsubscribe_questions = self._event_bus.subscribe(
            self._on_question_asked, types={"question.asked"}
        )

    def _on_question_asked(self, event: Any) -> None:
        payload = getattr(event, "payload", None)
        if not isinstance(payload, Mapping):
            return
        question_id = payload.get("id")
        session_id = payload.get("session_id")
        payload_execution_id = payload.get("execution_id")
        if (
            type(question_id) is not str
            or not question_id
            or type(session_id) is not str
            or not session_id
        ):
            return
        with self._active_lock:
            request_id = self._request_by_session.get(session_id)
            record = self._active_by_request.get(request_id) if request_id else None
            if self._closed or record is None:
                return
            try:
                questions = (
                    record.question_registry
                    or self._question_registry_getter()
                )
                pending = next(
                    (
                        question for question in questions.list_pending(session_id)
                        if getattr(question, "id", None) == question_id
                    ), None,
                )
            except Exception:
                _log.debug("question registry lookup failed for %s", session_id, exc_info=True)
                return
            registry_owner = getattr(pending, "execution_id", "") or ""
            if not registry_owner or registry_owner != record.execution_id:
                return
            if (
                type(payload_execution_id) is str
                and payload_execution_id
                and payload_execution_id != registry_owner
            ):
                return
            wait_generation = int(getattr(pending, "wait_generation", 0))
            thread_cancel = record.thread_cancel
            try:
                owns_session = self._acquire_cancel_cleanup(session_id, thread_cancel)
            except Exception:
                owns_session = False
            if not owns_session:
                return

            async def _submit_decline() -> None:
                try:
                    from openprogram.runtime.execution import (
                        default_control_service, default_store, submit_wait_command,
                    )
                    execution = default_store().get_execution(registry_owner)
                    if execution is None:
                        return
                    actor = dict(self.context.authority)
                    actor.update({
                        "project_ids": ["default"],
                        "session_ids": [session_id],
                        "execution_actions": ["execution.wait.decline"],
                    })
                    await submit_wait_command(
                        default_control_service(), action="execution.wait.decline",
                        command_id=f"mcp-wait:{uuid.uuid4().hex}",
                        execution_id=registry_owner,
                        expected_version=execution.status_version,
                        actor=actor, wait_id=question_id,
                        generation=wait_generation,
                    )
                except Exception:
                    _log.warning("failed to decline question %s for %s", question_id, session_id, exc_info=True)
                finally:
                    _best_effort(self._release_cancel_cleanup, session_id, thread_cancel)

            running_loop: asyncio.AbstractEventLoop | None = None
            try:
                running_loop = asyncio.get_running_loop()
            except RuntimeError:
                running_loop = None

            if running_loop is None:
                try:
                    asyncio.run(_submit_decline())
                except Exception:
                    _log.warning("sync decline failed for %s", session_id, exc_info=True)
                    _best_effort(self._release_cancel_cleanup, session_id, thread_cancel)
                return

        task = running_loop.create_task(_submit_decline())
        task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)

    def _unregister_once(self, record: ActiveMCPRequest) -> None:
        with self._active_lock:
            self._registered_requests.pop(record.request_id, None)

    def _remove_owned(self, record: ActiveMCPRequest) -> bool:
        removed = False
        with self._active_lock:
            if self._active_by_request.get(record.request_id) is not record:
                return False
            self._active_by_request.pop(record.request_id, None)
            if self._request_by_session.get(record.session_id) == record.request_id:
                self._request_by_session.pop(record.session_id, None)
            removed = True
        if removed:
            with self._process_session_lock:
                if self._process_session_owners.get(record.session_id) is record:
                    self._process_session_owners.pop(record.session_id, None)
        return removed

    @classmethod
    def _claim_process_session(cls, record: ActiveMCPRequest) -> bool:
        with cls._process_session_lock:
            current = cls._process_session_owners.get(record.session_id)
            if current is not None and current is not record:
                return False
            cls._process_session_owners[record.session_id] = record
            return True

    def _worker_finished(self, record: ActiveMCPRequest) -> None:
        """Release an abandoned request only after its worker has returned."""
        record.worker_done.set()
        if record.outer_abandoned.is_set():
            self._remove_owned(record)
            self._unregister_once(record)

    def _audit_cancellation(self, record: ActiveMCPRequest, reason: str) -> None:
        from openprogram.runtime.events import make_event

        indicator = (
            reason
            if reason in {"prompt_cancel", "request_cancelled", "connection_closed"}
            else "request_cancelled"
        )
        event = make_event(
            "mcp.request.cancelled",
            "system",
            {
                "request_id": record.request_id,
                "execution_id": record.execution_id,
                "session_id": record.session_id,
                "client_id": record.client_id,
                "reason": indicator,
            },
            {"session": record.session_id},
        )
        _best_effort(self._event_bus.emit, event)

    async def _cancel_record(self, record: ActiveMCPRequest, *, reason: str) -> bool:
        with self._active_lock:
            if (
                self._active_by_request.get(record.request_id) is not record
                or self._request_by_session.get(record.session_id)
                != record.request_id
                or record.session_id in self._cleaning_sessions
            ):
                return False
            self._cleaning_sessions.add(record.session_id)
            execution_id = record.execution_id
            if not execution_id:
                # Register the pending intent while holding the same lock as
                # worker admission publishes execution_id. This makes the
                # empty-identity window atomic with the worker's barrier.
                record.cancel_requested = True
                if not record.cancel_reason:
                    record.cancel_reason = reason
                if not record.cancel_command_id:
                    record.cancel_command_id = f"mcp-cancel:{uuid.uuid4().hex}"
            elif not record.cancel_command_id:
                record.cancel_requested = True
                record.cancel_reason = record.cancel_reason or reason
                record.cancel_command_id = f"mcp-cancel:{uuid.uuid4().hex}"
            expected_version = record.execution_status_version
            command_id = record.cancel_command_id
            reason_code = record.cancel_reason or reason
        try:
            if not execution_id:
                # Keep the pending intent, but always pass through the
                # finally block so a later prompt is not permanently blocked
                # by the cleaning-session guard.
                self._audit_cancellation(record, reason)
                return True
            try:
                if expected_version is None or not command_id:
                    return False
                result = self._cancel_execution(
                    execution_id,
                    command_id=command_id,
                    expected_version=expected_version,
                    actor=dict(self.context.authority),
                    reason_code=reason_code,
                )
                if inspect.isawaitable(result):
                    result = await result
            except Exception:
                return False

            if not isinstance(result, ObservedCancelSubmission):
                return False
            if not result.accepted:
                return False

            with self._active_lock:
                still_active = (
                    self._active_by_request.get(record.request_id) is record
                    and self._request_by_session.get(record.session_id)
                    == record.request_id
                )
            if still_active:
                record.thread_cancel.set()
                record.tool_cancel.set()
            try:
                owns_session = self._acquire_cancel_cleanup(
                    record.session_id, record.thread_cancel
                )
            except Exception:
                owns_session = False
            try:
                self._unregister_once(record)
            finally:
                if owns_session:
                    _best_effort(
                        self._release_cancel_cleanup,
                        record.session_id,
                        record.thread_cancel,
                    )
            self._remove_owned(record)
            self._audit_cancellation(record, reason)
            return True
        finally:
            with self._active_lock:
                self._cleaning_sessions.discard(record.session_id)

    async def cancel_request(self, request_id: str, *, reason: str) -> bool:
        with self._active_lock:
            record = self._active_by_request.get(request_id)
        return bool(
            record is not None and await self._cancel_record(record, reason=reason)
        )

    async def prompt_cancel(self, session_id: str) -> AgentToolResult:
        with self._active_lock:
            request_id = self._request_by_session.get(session_id)
            record = self._active_by_request.get(request_id) if request_id else None
        cancelled = bool(
            record is not None
            and await self._cancel_record(record, reason="prompt_cancel")
        )
        return json_result({"session_id": session_id, "cancelled": cancelled})

    def _begin_close(self) -> tuple[str, ...]:
        with self._active_lock:
            if self._closed:
                return ()
            self._closed = True
            unsubscribe = self._unsubscribe_questions
            self._unsubscribe_questions = None
            request_ids = tuple(self._active_by_request)
        if unsubscribe is not None:
            _best_effort(unsubscribe)
        return request_ids

    async def _finish_close(self, request_ids: tuple[str, ...]) -> None:
        await asyncio.gather(*(
            self.cancel_request(request_id, reason="connection_closed")
            for request_id in request_ids
        ))

    async def aclose(self) -> None:
        """Await canonical cancellation before releasing MCP-owned state."""
        request_ids = self._begin_close()
        await self._finish_close(request_ids)

    def close(self) -> None:
        """Synchronously close only when no event loop is running."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            request_ids = self._begin_close()
            asyncio.run(self._finish_close(request_ids))
        else:
            raise RuntimeError("MCPService.close() requires await aclose()")

    def close_idle(self) -> None:
        """Synchronously close an idle service with no in-flight requests.

        Safe to call inside a running event loop after read-only metadata
        queries because no active requests require async cancellation.
        """
        with self._active_lock:
            if self._closed:
                return
            if self._active_by_request:
                raise RuntimeError(
                    "MCPService.close_idle() requires await aclose() while requests are active"
                )
            self._closed = True
            unsubscribe = self._unsubscribe_questions
            self._unsubscribe_questions = None
        if unsubscribe is not None:
            _best_effort(unsubscribe)

    async def prompt_send(
        self,
        prompt: str,
        *,
        session_id: str | None,
        request_id: str,
    ) -> AgentToolResult:
        self._loop = asyncio.get_running_loop()
        from openprogram.runtime.agent.turns.request import TurnRequest
        from openprogram.runtime.permissions.rule import load_merged_rules

        selected_session_id = session_id
        agent_id = "main"
        record = None
        registered = False
        if selected_session_id is None:
            with self._active_lock:
                if self._closed or request_id in self._active_by_request:
                    return json_result(
                        {"error": "prompt execution failed"}, is_error=True
                    )
                try:
                    for _ in range(8):
                        candidate = f"mcp_{uuid.uuid4().hex}"
                        if self._session_db.get_session(candidate) is None:
                            selected_session_id = candidate
                            break
                    if selected_session_id is None:
                        raise RuntimeError
                    thread_cancel = threading.Event()
                    tool_cancel = asyncio.Event()
                    user_msg_id = uuid.uuid4().hex[:12]
                    record = ActiveMCPRequest(
                        request_id=request_id,
                        session_id=selected_session_id,
                        client_id=self.context.client_id,
                        thread_cancel=thread_cancel,
                        tool_cancel=tool_cancel,
                    )
                    self._session_db.create_session(
                        selected_session_id, "main", source="mcp"
                    )
                    if not self._claim_process_session(record):
                        raise RuntimeError("MCP session is already active")
                    registered = True
                    self._active_by_request[request_id] = record
                    self._request_by_session[selected_session_id] = request_id
                    self._registered_requests[request_id] = record
                except Exception:
                    registered = False
            if not registered:
                return json_result({"error": "prompt execution failed"}, is_error=True)
        else:
            invalid_session = False
            try:
                row = self._session_db.get_session(selected_session_id)
                if (
                    not isinstance(row, Mapping)
                    or row.get("id") != selected_session_id
                    or type(row.get("agent_id")) is not str
                    or not row["agent_id"]
                ):
                    raise ValueError
                agent_id = row["agent_id"]
            except Exception:
                invalid_session = True
            if invalid_session:
                raise _mcp_error(mcp_types.INVALID_PARAMS, "invalid MCP prompt session")

            thread_cancel = threading.Event()
            tool_cancel = asyncio.Event()
            record = ActiveMCPRequest(
                request_id=request_id,
                session_id=selected_session_id,
                client_id=self.context.client_id,
                thread_cancel=thread_cancel,
                tool_cancel=tool_cancel,
            )
            with self._active_lock:
                if (
                    self._closed
                    or request_id in self._active_by_request
                    or selected_session_id in self._request_by_session
                    or selected_session_id in self._cleaning_sessions
                ):
                    return json_result(
                        {"error": "prompt execution failed"}, is_error=True
                    )
                registered = True
                if registered:
                    if not self._claim_process_session(record):
                        return json_result(
                            {"error": "prompt execution failed"}, is_error=True
                        )
                    self._active_by_request[request_id] = record
                    self._request_by_session[selected_session_id] = request_id
                    self._registered_requests[request_id] = record
            if not registered:
                return json_result({"error": "prompt execution failed"}, is_error=True)

        user_msg_id = uuid.uuid4().hex[:12]
        try:
            request = TurnRequest(
                session_id=selected_session_id,
                user_text=prompt,
                agent_id=agent_id,
                source="mcp",
                permission_mode="ask",
                permission_rules=load_merged_rules(selected_session_id),
                user_msg_id=user_msg_id,
                **dict(self.context.authority),
            )
        except Exception:
            self._remove_owned(record)
            self._unregister_once(record)
            return json_result({"error": "prompt execution failed"}, is_error=True)
        failure = None
        try:
            result = await anyio.to_thread.run_sync(
                lambda: self._run_worker(record, request),
                abandon_on_cancel=True,
            )
        except asyncio.CancelledError:
            record.outer_abandoned.set()
            # The SDK cancels this handler through an anyio cancel scope,
            # which re-cancels the task at every await: ``asyncio.shield``
            # would return at the cancel's first real suspension (its writes
            # run in worker threads) and leave it an orphan task. The
            # shielded scope keeps the handler here until the turn is
            # cancelled and the request released.
            with anyio.CancelScope(shield=True):
                await self.cancel_request(request_id, reason="request_cancelled")
            raise
        except Exception:
            failure = json_result({"error": "prompt execution failed"}, is_error=True)
        finally:
            if not record.outer_abandoned.is_set() or record.worker_done.is_set():
                self._remove_owned(record)
                self._unregister_once(record)
        if thread_cancel.is_set() or tool_cancel.is_set():
            raise asyncio.CancelledError
        if failure is not None:
            return failure
        return prompt_result(selected_session_id, result)

    def _run_worker(self, record: ActiveMCPRequest, request: Any) -> Any:
        registered = False
        try:
            from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter

            try:
                question_registry = self._question_registry_getter()
            except Exception:
                # Question observation is auxiliary to turn execution. A
                # broken registry hook must not prevent the admitted prompt
                # from running or change its ownership outcome.
                question_registry = None
            record.question_registry = question_registry
            from openprogram.runtime.agent.tool_defaults import host_tool_default

            def _run_mcp_turn(*, request, cancel_event):
                with host_tool_default("full"):
                    return self._process_user_turn(
                        request, cancel_event=cancel_event,
                    )

            adapter = CanonicalAgentAdapter(
                turn_runner=_run_mcp_turn,
                question_registry=question_registry,
            )
            admission = adapter.admit(
                request,
                trusted_actor=dict(self.context.authority),
                user_message_id=request.user_msg_id,
                config_snapshot_ref=f"mcp:{record.client_id}",
            )
            with self._active_lock:
                record.execution_id = admission.execution_id
                record.execution_status_version = admission.status_version
                cancel_requested = record.cancel_requested
                cancel_reason = record.cancel_reason or "request_cancelled"
                if not cancel_requested:
                    # Publish the identity and close the admission barrier in
                    # one lock acquisition. A cancel arriving after this
                    # point is a normal exact execution cancellation.
                    record.activation_started = True
            if cancel_requested:
                if asyncio.run(self._cancel_record(record, reason=cancel_reason)):
                    return None
                # The durable cancellation was rejected or unavailable.  Do
                # not fabricate a local cancellation; continue the admitted
                # turn until a later protocol intent succeeds.
                with self._active_lock:
                    if self._active_by_request.get(record.request_id) is record:
                        record.activation_started = True
            self._register_cancel_event(
                record.session_id,
                record.thread_cancel,
                execution_id=record.execution_id,
            )
            registered = True
            activated = asyncio.run(adapter.activate(admission))
            # ``None``: a cancel reached the turn before it ran; no result.
            return activated[1] if activated is not None else None
        finally:
            if registered and record.execution_id:
                _best_effort(
                    self._unregister_cancel_event,
                    record.session_id,
                    record.thread_cancel,
                    execution_id=record.execution_id,
                )
            self._worker_finished(record)

    def sessions_list(self) -> AgentToolResult:
        try:
            rows = self._session_db.list_sessions(limit=100)
            if not isinstance(rows, list):
                raise ValueError
            payload = [_session_row(row) for row in rows]
        except Exception:
            return json_result({"error": "session data unavailable"}, is_error=True)
        return json_result(payload)

    def session_get(self, session_id: str) -> AgentToolResult:
        try:
            session = self._session_db.get_session(session_id)
        except Exception:
            return json_result({"error": "session data unavailable"}, is_error=True)
        if session is None:
            return json_result({"error": "session not found"}, is_error=True)
        if not isinstance(session, Mapping) or session.get("id") != session_id:
            return json_result({"error": "session data unavailable"}, is_error=True)
        try:
            rows = self._session_db.get_branch(session_id)
            if not isinstance(rows, list):
                raise ValueError
            payload = [_message_row(row) for row in rows]
        except Exception:
            return json_result({"error": "session data unavailable"}, is_error=True)
        return json_result(payload)

    def exposed_runtime_tools(self) -> tuple[AgentTool, ...]:
        try:
            config = self._config_getter()
            server = config.get("mcp_server", {})
            configured = server.get("exposed_tools", [])
            if not isinstance(configured, list) or not all(
                isinstance(name, str) for name in configured
            ):
                return ()
            exposed = self._registry_exposed_names()
        except Exception:
            return ()

        tools: list[AgentTool] = []
        seen: set[str] = set()
        for name in tuple(configured):
            if name in seen:
                continue
            seen.add(name)
            if name not in exposed:
                continue
            try:
                tool = self._registry_get(name)
                allowed = decide_tool_authority(self.context.authority, name).allowed
            except Exception:
                continue
            if tool is not None and tool.name == name and allowed:
                try:
                    tools.append(tool.model_copy(deep=True))
                except Exception:
                    continue
        return tuple(tools)

    def tools_list(self) -> AgentToolResult:
        return json_result(
            [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": tool.parameters,
                }
                for tool in self.exposed_runtime_tools()
            ]
        )

    def _resolve_scope(self) -> tuple[str | None, str | None, bool]:
        return self._workspace_id, self._org_id, self._is_wildcard

    def _session_in_scope(self, session: Mapping[str, Any]) -> bool:
        ws_id, _org_id, is_owner = self._resolve_scope()
        sid = session.get("id")
        if self._bound_session is not None and sid != self._bound_session:
            return False
        if is_owner:
            return True
        if not ws_id:
            return False
        proj = session.get("project_id")
        if isinstance(proj, str) and proj.strip():
            return proj.strip() == ws_id
        if isinstance(sid, str) and sid:
            try:
                from openprogram.runtime.execution.projections.public import project_id_for_session

                return project_id_for_session(sid) == ws_id
            except Exception:
                return False
        return False

    def _accessible_sessions(self, *, limit: int = 100) -> list[dict[str, Any]]:
        try:
            rows = self._session_db.list_sessions(limit=max(1, min(limit, 500)))
        except Exception:
            return []
        if not isinstance(rows, list):
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, Mapping) or not self._session_in_scope(row):
                continue
            try:
                out.append(_session_row(row))
            except ValueError:
                continue
        return out

    @staticmethod
    def _paginate(items: list[dict[str, Any]], cursor: str | None, limit: int) -> tuple[list[dict[str, Any]], str | None]:
        eff_limit = max(1, min(int(limit) if isinstance(limit, int) and not isinstance(limit, bool) else 50, 200))
        offset = 0
        if cursor is not None and str(cursor).strip():
            try:
                offset = max(0, int(str(cursor).strip()))
            except ValueError as exc:
                raise _mcp_error(-32602, "invalid pagination cursor") from exc
        page = items[offset : offset + eff_limit]
        next_cur = str(offset + eff_limit) if (offset + eff_limit) < len(items) else None
        return page, next_cur

    def list_resources(self, *, cursor: str | None = None, limit: int = 50) -> dict[str, Any]:
        ws_id, _org_id, _is_owner = self._resolve_scope()
        items: list[dict[str, Any]] = [
            {
                "uri": "openprogram://sessions",
                "name": "workspace-sessions",
                "description": "Sessions accessible to the current MCP caller",
                "mimeType": "application/json",
            },
            {
                "uri": "openprogram://tools",
                "name": "exposed-tools",
                "description": "Runtime tools exposed via MCP in this host",
                "mimeType": "application/json",
            },
            {
                "uri": "openprogram://skills",
                "name": "workspace-skills",
                "description": "Enabled skills available in this workspace",
                "mimeType": "application/json",
            },
            {
                "uri": "openprogram://workspace/status",
                "name": "workspace-status",
                "description": "Current workspace metadata and P2P mesh status",
                "mimeType": "application/json",
            },
        ]
        if ws_id:
            items.append(
                {
                    "uri": f"openprogram://workspace/{ws_id}/status",
                    "name": f"workspace-{ws_id}-status",
                    "description": f"Status snapshot for workspace {ws_id}",
                    "mimeType": "application/json",
                }
            )
        for sess in self._accessible_sessions(limit=100):
            items.append(
                {
                    "uri": f"openprogram://session/{sess['id']}",
                    "name": f"session-{sess['id']}",
                    "description": sess.get("title") or f"Session {sess['id']}",
                    "mimeType": "application/json",
                }
            )
        page, next_cur = self._paginate(items, cursor, limit)
        res: dict[str, Any] = {"resources": page}
        if next_cur is not None:
            res["nextCursor"] = next_cur
        return res

    def list_resource_templates(self) -> dict[str, Any]:
        return {
            "resourceTemplates": [
                {
                    "uriTemplate": "openprogram://session/{session_id}",
                    "name": "session-transcript",
                    "description": "Conversation messages for an accessible session",
                    "mimeType": "application/json",
                },
                {
                    "uriTemplate": "openprogram://workspace/{workspace_id}/status",
                    "name": "workspace-status",
                    "description": "Workspace and mesh status snapshot",
                    "mimeType": "application/json",
                },
                {
                    "uriTemplate": "openprogram://skill/{name}",
                    "name": "skill-definition",
                    "description": "Skill prompt instructions and metadata",
                    "mimeType": "text/markdown",
                },
            ]
        }

    def read_resource(self, uri: str) -> dict[str, Any]:
        import json as _json

        clean = str(uri or "").strip()
        if not clean or len(clean) > 2048 or not clean.startswith("openprogram://"):
            raise _mcp_error(-32602, "uri must use the openprogram:// scheme")
        ws_id, org_id, is_owner = self._resolve_scope()
        path = clean[len("openprogram://") :]

        if path == "sessions":
            payload = self._accessible_sessions(limit=100)
            return {
                "contents": [
                    {
                        "uri": clean,
                        "mimeType": "application/json",
                        "text": _json.dumps(payload, ensure_ascii=False),
                    }
                ]
            }
        if path == "tools":
            tools_payload = [
                {"name": t.name, "description": t.description, "inputSchema": t.parameters}
                for t in self.exposed_runtime_tools()
            ]
            return {
                "contents": [
                    {
                        "uri": clean,
                        "mimeType": "application/json",
                        "text": _json.dumps(tools_payload, ensure_ascii=False),
                    }
                ]
            }
        if path == "skills":
            skills_payload: list[dict[str, Any]] = []
            try:
                from openprogram.extensions.skills.loader import offered_skills

                for sk in offered_skills(workspace_id=ws_id):
                    skills_payload.append(
                        {
                            "name": sk.name,
                            "description": getattr(sk, "description", "") or "",
                            "category": getattr(sk, "category", None),
                        }
                    )
            except Exception:
                _log.debug("workspace skill resource enumeration failed", exc_info=True)
            return {
                "contents": [
                    {
                        "uri": clean,
                        "mimeType": "application/json",
                        "text": _json.dumps(skills_payload, ensure_ascii=False),
                    }
                ]
            }
        if path == "workspace/status" or path.startswith("workspace/"):
            target_ws = ws_id or "default"
            if path.startswith("workspace/"):
                seg = path[len("workspace/") :].split("/", 1)[0].strip()
                if seg and seg != "status":
                    if not is_owner and ws_id != seg:
                        raise _mcp_error(-32003, "Forbidden: cross-workspace resource access denied")
                    target_ws = seg
            status_doc: dict[str, Any] = {
                "workspace_id": target_ws,
                "org_id": org_id,
                "logging_level": self._logging_level,
            }
            try:
                from openprogram.operations.mesh.coordinator import get_mesh_coordinator

                coord = get_mesh_coordinator()
                status_doc["mesh_peers"] = len(coord.list_peers()) if coord is not None else 0
            except Exception:
                status_doc["mesh_peers"] = 0
            return {
                "contents": [
                    {
                        "uri": clean,
                        "mimeType": "application/json",
                        "text": _json.dumps(status_doc, ensure_ascii=False),
                    }
                ]
            }
        if path.startswith("session/"):
            sid = path[len("session/") :].split("/", 1)[0].strip()
            if not sid:
                raise _mcp_error(-32602, "session_id is required")
            try:
                sess = self._session_db.get_session(sid)
            except Exception as exc:
                raise _mcp_error(-32000, "session data unavailable") from exc
            if sess is None or not isinstance(sess, Mapping):
                raise _mcp_error(-32001, f"Unknown session: {sid}")
            if not self._session_in_scope(sess):
                raise _mcp_error(-32003, "Forbidden: cross-workspace session access denied")
            rows = self._session_db.get_branch(sid) or []
            msgs = []
            for r in rows:
                try:
                    msgs.append(_message_row(r))
                except ValueError:
                    continue
            return {
                "contents": [
                    {
                        "uri": clean,
                        "mimeType": "application/json",
                        "text": _json.dumps(msgs, ensure_ascii=False),
                    }
                ]
            }
        if path.startswith("skill/"):
            skill_name = path[len("skill/") :].strip()
            if not skill_name:
                raise _mcp_error(-32602, "skill name is required")
            try:
                from openprogram.extensions.skills.loader import offered_skills

                matched = next(
                    (s for s in offered_skills(workspace_id=ws_id) if s.name == skill_name),
                    None,
                )
            except Exception:
                matched = None
            if matched is None:
                raise _mcp_error(-32001, f"Unknown skill: {skill_name}")
            body = getattr(matched, "body", None) or getattr(matched, "description", "") or ""
            return {
                "contents": [
                    {
                        "uri": clean,
                        "mimeType": "text/markdown",
                        "text": str(body),
                    }
                ]
            }
        raise _mcp_error(-32001, f"Resource not found: {clean}")

    def _collect_prompts(self) -> list[dict[str, Any]]:
        ws_id, _org_id, _is_owner = self._resolve_scope()
        prompts: list[dict[str, Any]] = [
            {
                "name": "code-review",
                "description": "Review code or a patch for correctness, concurrency, and security.",
                "arguments": [
                    {"name": "target", "description": "File path or diff snippet to review", "required": True},
                    {"name": "focus", "description": "Optional review focus area", "required": False},
                ],
            },
            {
                "name": "debug-failure",
                "description": "Diagnose a failing test, traceback, or runtime incident.",
                "arguments": [
                    {"name": "symptom", "description": "Error output or failure description", "required": True},
                ],
            },
            {
                "name": "session-summary",
                "description": "Summarize progress and decisions from an OpenProgram session.",
                "arguments": [
                    {"name": "session_id", "description": "Accessible OpenProgram session ID", "required": True},
                ],
            },
        ]
        seen = {p["name"] for p in prompts}
        try:
            from openprogram.extensions.skills.loader import offered_skills

            for sk in offered_skills(workspace_id=ws_id):
                pname = f"skill:{sk.name}"
                if pname in seen:
                    continue
                seen.add(pname)
                prompts.append(
                    {
                        "name": pname,
                        "description": (getattr(sk, "description", "") or f"Run skill {sk.name}")[:240],
                        "arguments": [
                            {"name": "task", "description": "Task instructions for this skill", "required": False},
                        ],
                    }
                )
        except Exception:
            _log.debug("workspace skill prompt enumeration failed", exc_info=True)
        return prompts

    def list_prompts(self, *, cursor: str | None = None, limit: int = 50) -> dict[str, Any]:
        prompts = self._collect_prompts()
        page, next_cur = self._paginate(prompts, cursor, limit)
        res: dict[str, Any] = {"prompts": page}
        if next_cur is not None:
            res["nextCursor"] = next_cur
        return res

    def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        clean = str(name or "").strip()
        if not clean:
            raise _mcp_error(-32602, "prompt name is required")
        args = {str(k): str(v) for k, v in (arguments or {}).items() if v is not None}
        ws_id, _org_id, _is_owner = self._resolve_scope()

        if clean == "code-review":
            target = args.get("target")
            if not target:
                raise _mcp_error(-32602, "argument 'target' is required")
            focus = f"\nFocus: {args['focus']}" if args.get("focus") else ""
            text = f"Review the following target for correctness, security, and edge cases:{focus}\n\n{target}"
            return {
                "description": "Code review prompt",
                "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
            }
        if clean == "debug-failure":
            symptom = args.get("symptom")
            if not symptom:
                raise _mcp_error(-32602, "argument 'symptom' is required")
            text = f"Diagnose the root cause and propose a minimal fix for:\n\n{symptom}"
            return {
                "description": "Failure diagnosis prompt",
                "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
            }
        if clean == "session-summary":
            sid = args.get("session_id")
            if not sid:
                raise _mcp_error(-32602, "argument 'session_id' is required")
            sess = self._session_db.get_session(sid)
            if sess is None or not isinstance(sess, Mapping):
                raise _mcp_error(-32001, f"Unknown session: {sid}")
            if not self._session_in_scope(sess):
                raise _mcp_error(-32003, "Forbidden: cross-workspace session access denied")
            rows = self._session_db.get_branch(sid) or []
            snippets = [f"[{r.get('role', 'user')}] {str(r.get('content', ''))[:300]}" for r in rows[-12:]]
            text = f"Summarize key outcomes and open items for session {sid}:\n\n" + "\n".join(snippets)
            return {
                "description": f"Summary prompt for session {sid}",
                "messages": [{"role": "user", "content": {"type": "text", "text": text}}],
            }
        if clean.startswith("skill:"):
            skill_name = clean[len("skill:") :]
            try:
                from openprogram.extensions.skills.loader import offered_skills

                matched = next((s for s in offered_skills(workspace_id=ws_id) if s.name == skill_name), None)
            except Exception:
                matched = None
            if matched is None:
                raise _mcp_error(-32001, f"Unknown prompt: {clean}")
            instr = str(getattr(matched, "body", None) or getattr(matched, "description", "") or clean)
            task = args.get("task", "").strip()
            body = f"{instr}\n\nTask: {task}" if task else instr
            return {
                "description": getattr(matched, "description", None) or f"Skill {skill_name}",
                "messages": [{"role": "user", "content": {"type": "text", "text": body}}],
            }
        raise _mcp_error(-32001, f"Unknown prompt: {clean}")

    def complete(
        self,
        ref: dict[str, Any],
        argument: dict[str, Any],
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del context
        if not isinstance(ref, Mapping) or not isinstance(argument, Mapping):
            raise _mcp_error(-32602, "ref and argument must be objects")
        ref_type = str(ref.get("type") or "").strip()
        arg_name = str(argument.get("name") or "").strip()
        prefix = str(argument.get("value") or "")
        candidates: list[str] = []

        if ref_type == "ref/prompt":
            prompt_name = str(ref.get("name") or "").strip()
            if arg_name == "session_id" or prompt_name == "session-summary":
                candidates = [s["id"] for s in self._accessible_sessions(limit=200)]
            else:
                candidates = [p["name"] for p in self._collect_prompts()]
        elif ref_type == "ref/resource":
            uri = str(ref.get("uri") or "")
            if "session_id" in uri or arg_name == "session_id":
                candidates = [s["id"] for s in self._accessible_sessions(limit=200)]
            elif "skill" in uri or arg_name == "name":
                ws_id, _org, _own = self._resolve_scope()
                try:
                    from openprogram.extensions.skills.loader import offered_skills

                    candidates = [s.name for s in offered_skills(workspace_id=ws_id)]
                except Exception:
                    candidates = []
            elif "workspace_id" in uri or arg_name == "workspace_id":
                ws_id, _org, _own = self._resolve_scope()
                candidates = [ws_id or "default"]
        else:
            raise _mcp_error(-32602, f"unsupported completion ref type: {ref_type!r}")

        matches = [c for c in dict.fromkeys(candidates) if c.startswith(prefix)]
        capped = matches[:100]
        return {
            "completion": {
                "values": capped,
                "total": len(matches),
                "hasMore": len(matches) > len(capped),
            }
        }

    def set_logging_level(self, level: str) -> str:
        norm = str(level or "").strip().lower()
        allowed = {"debug", "info", "notice", "warning", "error", "critical", "alert", "emergency"}
        if norm not in allowed:
            raise _mcp_error(-32602, f"invalid MCP logging level: {level!r}")
        self._logging_level = norm
        return norm

    async def tool_call(
        self,
        name: str,
        arguments: Mapping[str, Any],
        *,
        call_id: str,
        cancel_event: asyncio.Event,
        on_progress: Callable[[str], None] | None,
        require_exposed: bool = True,
    ) -> AgentToolResult:
        """Execute one currently exposed Runtime tool under fixed MCP authority."""
        tool: AgentTool | None = None
        try:
            config = self._config_getter()
            server = config.get("mcp_server", {})
            configured = server.get("exposed_tools", [])
            exposed = self._registry_exposed_names()
            if (
                not isinstance(configured, list)
                or not all(isinstance(item, str) for item in configured)
                or (require_exposed and name not in configured)
                or name not in exposed
            ):
                raise LookupError
            tool = self._registry_get(name)
            if tool is None or tool.name != name:
                raise LookupError
        except Exception:
            tool = None
        if tool is None:
            raise _mcp_error(
                mcp_types.METHOD_NOT_FOUND,
                "underlying Runtime tool not found",
            )

        invalid_arguments = False
        try:
            copied_arguments = _copy_json(arguments)
            if not isinstance(copied_arguments, dict):
                raise TypeError
            Draft202012Validator.check_schema(tool.parameters)
            validator = Draft202012Validator(tool.parameters)
            if next(validator.iter_errors(copied_arguments), None) is not None:
                raise ValueError
        except Exception:
            invalid_arguments = True
        if invalid_arguments:
            raise _mcp_error(
                mcp_types.INVALID_PARAMS,
                "invalid underlying Runtime tool arguments",
            )

        from openprogram.runtime.agent.turns.request import TurnRequest
        from openprogram.runtime.permissions.approvals.approval import wrap_with_approval
        from openprogram.runtime.permissions.rule import load_merged_rules

        underlying_started = False

        async def forward_execute(
            forwarded_call_id,
            forwarded_arguments,
            forwarded_cancel_event,
            forwarded_update_callback,
        ):
            nonlocal underlying_started
            underlying_started = True
            return await tool.execute(
                forwarded_call_id,
                forwarded_arguments,
                forwarded_cancel_event,
                forwarded_update_callback,
            )

        setup_failed = False
        try:
            req = TurnRequest(
                session_id="",
                user_text="",
                agent_id="main",
                source="mcp",
                permission_mode="ask",
                permission_rules=load_merged_rules(""),
                **dict(self.context.authority),
            )
            forwarding_tool = tool.model_copy(update={"execute": forward_execute})
            gated = wrap_with_approval(forwarding_tool, req, lambda _event: None)
        except Exception:
            setup_failed = True
        if setup_failed:
            return _execution_error()

        update_callback = None
        if on_progress is not None:

            def update_callback(update: Any) -> None:
                if not isinstance(update, str):
                    return
                try:
                    on_progress(update)
                except Exception:
                    return

        execution_failed = False
        from openprogram.runtime.agent.tool_defaults import host_tool_default
        try:
            with host_tool_default("full"):
                result = await gated.execute(
                    call_id,
                    copied_arguments,
                    cancel_event,
                    update_callback,
                )
            if not isinstance(result, AgentToolResult):
                raise TypeError
            detached = result.model_copy(deep=True)
            to_mcp_content(detached)
            if detached.is_error:
                detached = (
                    _trusted_approval_denial(
                        detached,
                        request=req,
                        tool_name=name,
                        arguments=copied_arguments,
                    )
                    if not underlying_started
                    else None
                ) or _execution_error()
        except Exception:
            execution_failed = True
        if execution_failed:
            return _execution_error()
        return detached

    # ------------------------------------------------------------------ Live Control (local HTTP MCP only)

    def live_control_enabled(self) -> bool:
        """Whether ``mcp_server.live_control`` is explicitly enabled (default False)."""
        try:
            cfg = self._config_getter()
        except Exception:
            return False
        if not isinstance(cfg, Mapping):
            return False
        section = cfg.get("mcp_server")
        if not isinstance(section, Mapping):
            return False
        return section.get("live_control") is True

    def _active_live_control_session(self):
        try:
            svc = self._live_control_service_getter()
        except Exception:
            return None
        if svc is None:
            return None
        active_fn = getattr(svc, "active", None)
        if not callable(active_fn):
            return None
        try:
            sess = active_fn()
        except Exception:
            return None
        if sess is None or getattr(sess, "state", "stopped") == "stopped":
            return None
        return sess

    def live_status(self) -> AgentToolResult:
        """Report only whether Live Control is running and its current mode."""
        sess = self._active_live_control_session()
        if sess is None:
            return json_result({"running": False, "mode": None})
        mode = getattr(sess, "mode", None)
        return json_result({"running": True, "mode": str(mode) if mode else None})

    def live_annotate(
        self,
        x: float,
        y: float,
        *,
        width: float = 0.0,
        height: float = 0.0,
        label: str = "",
        kind: str = "pin",
    ) -> AgentToolResult:
        """Draw a temporary 5-second screen annotation attributed to ``context.client_id``."""
        sess = self._active_live_control_session()
        if sess is None:
            return json_result({"status": "not_running", "message": "Live Control is not running."})

        now_mono = _live_monotonic()
        with _LIVE_ANNOTATE_LOCK:
            cutoff = now_mono - _LIVE_ANNOTATE_WINDOW_S
            _LIVE_ANNOTATE_TIMESTAMPS[:] = [ts for ts in _LIVE_ANNOTATE_TIMESTAMPS if ts > cutoff]
            if len(_LIVE_ANNOTATE_TIMESTAMPS) >= _LIVE_ANNOTATE_MAX_PER_MIN:
                return json_result(
                    {
                        "status": "rate_limited",
                        "message": "Annotation rate limit exceeded (max 20 per minute).",
                    }
                )
            _LIVE_ANNOTATE_TIMESTAMPS.append(now_mono)

        clean_label = str(label or "").strip()[:120]
        attributed = f"[{self.context.client_id}] {clean_label}" if clean_label else f"[{self.context.client_id}]"
        # LiveControlSession prunes annotations after ANNOTATION_TTL_S (default 8.0 s); offset `at` so
        # MCP annotations expire after exactly 5.0 seconds.
        import sys as _sys

        sess_mod = _sys.modules.get(type(sess).__module__)
        sess_ttl = float(getattr(sess_mod, "ANNOTATION_TTL_S", 8.0)) if sess_mod is not None else 8.0
        ann_at = time.time() - max(0.0, sess_ttl - _LIVE_ANNOTATE_TTL_S)
        payload = {
            "x": float(x),
            "y": float(y),
            "width": max(0.0, float(width or 0.0)),
            "height": max(0.0, float(height or 0.0)),
            "label": attributed[:160],
            "kind": "box" if kind == "box" else "pin",
            "at": ann_at,
        }
        on_ann = getattr(sess, "_on_annotation", None)
        if callable(on_ann):
            on_ann(payload)
        else:
            return json_result({"status": "not_running", "message": "Live Control is not running."})
        return json_result({"status": "annotated", "message": "Annotation displayed for 5 seconds."})

    async def live_request(
        self,
        task: str,
        *,
        timeout_s: float = _LIVE_REQUEST_TIMEOUT_S,
    ) -> AgentToolResult:
        """Submit a plain-text Live Control task after physical user click approval on the floating bar."""
        global _LIVE_REQUEST_PENDING

        plain_task = str(task or "").strip()
        if not plain_task or len(plain_task) > _LIVE_REQUEST_MAX_TASK_CHARS:
            raise _mcp_error(mcp_types.INVALID_PARAMS, "invalid arguments at $.task: length")

        sess = self._active_live_control_session()
        if sess is None:
            return json_result({"status": "not_running", "message": "Live Control is not running."})

        with _LIVE_REQUEST_LOCK:
            if _LIVE_REQUEST_PENDING:
                return json_result(
                    {
                        "status": "busy",
                        "message": "Another Live Control request is already awaiting approval.",
                    }
                )
            _LIVE_REQUEST_PENDING = True

        confirm_id = "cfm_mcp_" + uuid.uuid4().hex[:10]
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        wait_s = max(0.05, float(timeout_s))
        deadline = time.time() + wait_s
        monitor = getattr(sess, "input_monitor", None)
        mon_clock = getattr(monitor, "_clock", None)
        shown_at = float(mon_clock()) if callable(mon_clock) else time.monotonic()
        client_id = self.context.client_id
        display_prompt = f"{client_id} wants to: {plain_task}"
        current_mode = str(getattr(sess, "mode", "dry-run"))
        reason = f"External MCP request from {client_id} (plain text; runs in current mode {current_mode})"
        entry = {
            "id": confirm_id,
            "command": display_prompt,
            "app": f"MCP ({client_id})",
            "reason": reason,
            "risk": 1.0,
            "shown_at": shown_at,
            "deadline_at": deadline,
            "timeout_s": wait_s,
            "future": fut,
            "loop": loop,
        }

        sess_lock = getattr(sess, "_lock", None)
        pending_map = getattr(sess, "_pending_confirms", None)
        if not isinstance(pending_map, dict):
            with _LIVE_REQUEST_LOCK:
                _LIVE_REQUEST_PENDING = False
            return json_result({"status": "not_running", "message": "Live Control is not running."})

        prev_state = str(getattr(sess, "state", "idle"))
        if sess_lock is not None:
            with sess_lock:
                pending_map[confirm_id] = entry
                prev_state = str(getattr(sess, "state", "idle"))
                if prev_state != "stopped":
                    sess.state = "confirming"
        else:
            pending_map[confirm_id] = entry
            if prev_state != "stopped":
                sess.state = "confirming"

        signal_fn = getattr(sess, "_signal", None)
        broadcast_fn = getattr(sess, "_broadcast_overlay", None)
        if callable(signal_fn):
            signal_fn(
                "confirmation.requested",
                id=confirm_id,
                command=display_prompt,
                app=entry["app"],
                reason=reason,
                risk=1.0,
                timeout_s=wait_s,
                deadline_at=deadline,
            )
        if callable(broadcast_fn):
            broadcast_fn()

        approved = False
        timed_out = False
        try:
            approved = bool(await asyncio.wait_for(fut, timeout=wait_s))
        except (TimeoutError, asyncio.TimeoutError):
            approved = False
            timed_out = True
        except asyncio.CancelledError:
            approved = False
            raise
        finally:
            if sess_lock is not None:
                with sess_lock:
                    pending_map.pop(confirm_id, None)
                    if getattr(sess, "state", None) == "confirming":
                        sess.state = prev_state if prev_state not in ("stopped", "confirming") else "idle"
            else:
                pending_map.pop(confirm_id, None)
                if getattr(sess, "state", None) == "confirming":
                    sess.state = prev_state if prev_state not in ("stopped", "confirming") else "idle"
            if callable(signal_fn):
                signal_fn("confirmation.resolved", id=confirm_id, approved=bool(approved))
            if callable(broadcast_fn):
                broadcast_fn()
            with _LIVE_REQUEST_LOCK:
                _LIVE_REQUEST_PENDING = False

        if not approved:
            msg = (
                "The Live Control request timed out without approval."
                if timed_out
                else "The Live Control request was denied."
            )
            return json_result({"status": "denied", "message": msg})

        # Fail closed if the running session does not enforce D6 physical approval inside resolve_confirmation().
        if not callable(getattr(sess, "verify_physical_approval", None)):
            consume = getattr(monitor, "consume_physical_approval", None)
            if not callable(consume):
                return json_result(
                    {
                        "status": "denied",
                        "message": "Physical approval verification is unavailable.",
                    }
                )
            ok, _code, _reason = consume(
                shown_at=shown_at,
                is_own_point=lambda _pt: False,
                is_hud_focused=lambda: False,
            )
            if not ok:
                return json_result(
                    {
                        "status": "denied",
                        "message": "The Live Control request requires physical user confirmation.",
                    }
                )

        if getattr(sess, "state", "stopped") == "stopped":
            return json_result({"status": "not_running", "message": "Live Control is not running."})

        try:
            outcome = await sess.submit_utterance(plain_task, final=True)
        except Exception:
            return json_result({"status": "failed", "message": "The Live Control task failed to start."})

        if not isinstance(outcome, Mapping) or not outcome.get("accepted"):
            return json_result({"status": "failed", "message": "Live Control did not accept the task."})

        task_handle = getattr(sess, "_task", None)
        if outcome.get("action") == "started" and task_handle is not None and inspect.isawaitable(task_handle):
            try:
                plan_res = await task_handle
            except Exception:
                return json_result({"status": "failed", "message": "The Live Control task failed."})
            status_val = str(getattr(plan_res, "status", "") or "")
            if status_val == "done":
                return json_result({"status": "done", "message": "The Live Control task completed."})
            return json_result({"status": "failed", "message": "The Live Control task did not complete."})

        return json_result({"status": "accepted", "message": "The task was accepted by Live Control."})


__all__ = ["ActiveMCPRequest", "MCPClientContext", "MCPService"]
