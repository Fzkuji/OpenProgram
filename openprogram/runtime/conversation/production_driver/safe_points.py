"""What each boundary of a running Agent turn writes and checks.

A step writes what it did into the turn's reply and reads the open commands; it
writes nothing else. A checkpoint is published only where the turn stops: at a pause,
a step, a wait, or a suspended function.
"""
from __future__ import annotations
from openprogram.runtime.conversation.checkpoint import AgentContinuation
import time
from openprogram.runtime.conversation.production_driver import shared
from openprogram.runtime.execution.attempts import AttemptConflict, AttemptRecord
from openprogram.runtime.execution.model import CommandKind, CommandStatus
from openprogram.runtime.execution.model import ExecutionStatus
from openprogram.runtime.execution.turn_record import TurnRecord, TurnState, manifest_fields


def _digest(*parts: str) -> str:
    """Hash identity parts into a stable action identifier."""
    value = "\x1f".join(parts).encode("utf-8")
    return shared.hashlib.sha256(value).hexdigest()


def _interrupt_cancelled(cancel_event: shared.threading.Event | None = None) -> None:
    """Interrupt the Agent loop because the execution is cancelling."""
    if cancel_event is not None and not cancel_event.is_set():
        from openprogram.runtime.execution.run_control.wakeups import set_and_fire
        set_and_fire(cancel_event)
    from openprogram.models.providers.failures.errors import ExecInterrupt
    raise ExecInterrupt("cancelled")


class _AgentSafePointHook:
    """The record of one attempt's turn plus the callable the Agent loop invokes."""

    def __init__(
        self,
        driver: shared.Any,
        attempt: AttemptRecord,
        request: shared.Any,
        cancel_event: shared.threading.Event,
        continuation: AgentContinuation | None,
        steer_queue: list[dict[str, shared.Any]] | None,
        steer_consumed_ids: set[str] | None,
    ) -> None:
        self.driver = driver
        self.attempt = attempt
        self.request = request
        self.cancel_event = cancel_event
        self.continuation = continuation
        self.steer_queue = steer_queue
        self.steer_consumed_ids = steer_consumed_ids
        self.record = self._open_record(continuation)
        self.tool_arguments: dict[str, shared.Mapping[str, shared.Any]] = {}

    def _open_record(self, continuation: AgentContinuation | None) -> TurnRecord:
        session_id = self.request.session_id
        execution_id = self.attempt.execution_id
        if continuation is None:
            return TurnRecord(session_id, execution_id)
        record = TurnRecord(session_id, execution_id, state=continuation.state)
        record.begin_attempt()
        interrupted = continuation.interrupted_result
        if interrupted is not None:
            result = interrupted.model_dump(mode="json")
            record.record_tool_result(
                interrupted.tool_call_id, result, is_error=True,
                outcome="interrupted", repeat_failures=continuation.repeat_failures,
                loaded_deferred_tools=continuation.loaded_deferred_tools,
                failure_results=continuation.failure_results,
                write_call=self._call_writer(record, result, outcome="interrupted", status="interrupted"),
            )
        return record

    def _call_writer(self, record: TurnRecord, result: shared.Mapping[str, shared.Any], *, outcome: str,
                     status: str | None = None, ended: shared.Mapping[str, shared.Any] | None = None):
        """What writes the node of a call that ended (``record_call``).

        ``ended`` is what the reply's writer took from the event of the end;
        without it the call is as the model made it and its result says.
        """
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.conversation.turn_runtime.call_records import record_call
        from openprogram.runtime.execution.turn_record import text_of_result

        tool_call_id = str(result.get("tool_call_id") or "")
        call = next(item for item in record.state.last.tool_calls if item["id"] == tool_call_id)
        sent = shared.json.dumps(call.get("arguments") or {}, default=str)
        about = dict(ended) if ended is not None else {
            "name": str(result.get("tool_name") or ""), "sent": sent, "result": text_of_result(result),
            "is_error": bool(result.get("is_error")), "programs": self._as_programs(str(result.get("tool_name") or "")),
        }
        node_id = record.call_id(tool_call_id)
        return lambda: record_call(
            default_db(), self.request, record.reply_id, tool_call_id, node_id=node_id, outcome=outcome, status=status,
            made=sent, **about)

    @staticmethod
    def _as_programs(name: str) -> dict[str, str]:
        """The tool as a Program that may have written its call itself, where nobody resolved the turn's tools."""
        from openprogram.runtime import program_host
        return {name: getattr(program_host.host().get(name), "_dag_expose", None) or "io"}

    @property
    def provider_action_id(self) -> str:
        decision = self.record.state.last
        return decision.action_id if decision is not None else ""

    def record_steer(self, command_id: str, message_id: str, message: shared.Mapping[str, shared.Any]) -> None:
        """Note delivered steering so a resumed turn shows it to the model."""
        self.record.record_steer(command_id, message_id, message, turn=self._turn({}))

    def record_note(self, text: str) -> None:
        """Record a synthetic runtime note sent between responses so later turns keep the cached prefix."""
        self.record.record_note(text, turn=self._turn({}))

    @staticmethod
    def _current_command(service, execution_id: str):
        """Return the open control command that wins at this safe point."""
        commands = service.executions.list_commands(execution_id)
        priority = (CommandKind.PAUSE, CommandKind.STEP, CommandKind.STEER)
        for kind in priority:
            for command in commands:
                if (
                    command.kind is kind
                    and command.status in {
                        CommandStatus.ACCEPTED,
                        CommandStatus.APPLYING,
                    }
                ):
                    return command
        return None

    def reset_turn(self) -> None:
        """Clear cached per-turn state before a stop-hook continuation runs."""
        self.record.state = TurnState(execution_id=self.record.execution_id, snapshot=self.record.state.snapshot)
        self.tool_arguments.clear()

    def _turn(self, payload: shared.Mapping[str, shared.Any]) -> dict[str, str]:
        """The turn's message identities."""
        if self.record.state.turn:
            return dict(self.record.state.turn)
        execution = self.driver._control_service().executions.get_execution(self.attempt.execution_id)
        if execution is None:
            raise shared.AgentDriverError("execution_not_found", "execution disappeared at safe point")
        raw = payload.get("turn") if isinstance(payload.get("turn"), shared.Mapping) else {}
        exec_user_id = getattr(execution, "user_message_id", None)
        exec_assistant_id = getattr(execution, "assistant_message_id", None)
        user_id = str(
            raw.get("user_message_id") or exec_user_id
            or getattr(self.request, "user_msg_id", "") or "durable-user"
        )
        assistant_id = str(
            raw.get("assistant_message_id") or (
                f"{user_id}_reply" if raw.get("user_message_id") and user_id != exec_user_id
                else exec_assistant_id
            ) or f"{user_id}_reply"
        )
        turn_info: dict[str, str] = {
            "user_message_id": user_id,
            "assistant_message_id": assistant_id,
            "base_history_head_id": str(raw.get("base_history_head_id") or user_id),
        }
        if (
            isinstance(exec_user_id, str) and exec_user_id
            and (user_id != exec_user_id or getattr(self.request, "source", None) == "hook_continue")
        ):
            turn_info["root_user_message_id"] = exec_user_id
            if isinstance(exec_assistant_id, str) and exec_assistant_id:
                turn_info["root_assistant_message_id"] = exec_assistant_id
            turn_info["continuation_source"] = str(getattr(self.request, "source", None) or "hook_continue")
        return turn_info

    def _fragment(self, service, *, waiting_on: str | None = None, managed_action=None):
        """The small checkpoint manifest naming this place in the turn."""
        from openprogram.runtime.execution.recovery.checkpoints import CheckpointFragment
        from openprogram.runtime.execution.recovery.restart import window_seconds

        kind, frontier, refs = manifest_fields(
            self.record.state, self.record.place(), waiting_on=waiting_on,
            restart_window_seconds=window_seconds(),
        )
        pending = tuple(
            command.command_id
            for command in service.executions.list_commands(self.attempt.execution_id)
            if command.status not in {CommandStatus.APPLIED, CommandStatus.REJECTED}
            and command.command_id not in (self.steer_consumed_ids or ())
        )
        return CheckpointFragment(
            safe_point_kind=kind, frontier=frontier, state_refs=refs,
            pending_command_ids=pending, managed_action=managed_action, leaves_steering_open=True,
        )

    # -- Pausing: stop before new work starts ---------------------------

    def _pause_before_dispatch(self, service):
        """Consume pause at the last completed step, without starting work."""
        attempt = self.attempt
        execution = service.executions.get_execution(attempt.execution_id)
        if self.cancel_event.is_set() or (execution is not None and execution.status is ExecutionStatus.CANCELLING):
            _interrupt_cancelled(self.cancel_event)
        if execution is None or execution.current_attempt_id != attempt.attempt_id:
            raise shared.AgentDriverError("stale_owner", "this attempt no longer owns the execution")
        if execution.status is not ExecutionStatus.PAUSING:
            return False
        command = self._current_command(service, attempt.execution_id)
        if command is None or command.kind is not CommandKind.PAUSE:
            return False
        if command.status is CommandStatus.ACCEPTED:
            service.executions.transition_command(
                command.command_id, expected_status=CommandStatus.ACCEPTED,
                target=CommandStatus.APPLYING,
            )
        if not self.record.state.has_decision:
            try:
                service.pause_before_first_effect(
                    attempt_id=attempt.attempt_id, generation=attempt.generation,
                    command_id=command.command_id,
                )
            except AttemptConflict:
                # A stop accepted since the look above took the place of the pause.
                execution = service.executions.get_execution(attempt.execution_id)
                if execution is not None and execution.status is ExecutionStatus.CANCELLING:
                    _interrupt_cancelled(self.cancel_event)
                raise
            return True
        service.arrive_safe_point(
            attempt_id=attempt.attempt_id, generation=attempt.generation,
            command_id=command.command_id,
            expected_execution_version=execution.status_version, fragment=self._fragment(service),
        )
        return True

    # -- Running: observation --------------------------------------------

    def _observe_provider_poll(self, service, payload) -> bool:
        """Raise on cancel and flag a pending steer while the provider streams."""
        attempt = self.attempt
        # Observation only: application still occurs at provider.after,
        # after the producer closes and its partial response is saved.
        current = service.executions.get_execution(attempt.execution_id)
        if self.cancel_event.is_set() or (current and current.status is ExecutionStatus.CANCELLING):
            _interrupt_cancelled(self.cancel_event)
        command = self._current_command(service, attempt.execution_id)
        payload["steer_pending"] = bool(
            current and current.current_attempt_id == attempt.attempt_id
            and current.status is ExecutionStatus.RUNNING
            and command is not None and command.kind is CommandKind.STEER
        )
        return False

    @staticmethod
    def _recheck_system_access(payload) -> None:
        """Re-probe system access so a granted permission opens no wait."""
        from openprogram.host.system_access import access_manifest_for_tool
        # The manifest was captured while building the tool list;
        # re-probe at the canonical boundary before opening or
        # reusing a wait so a grant race does not suspend a task
        # after access is already available. When access has
        # arrived there is no wait, and the tool goes on to the
        # ordinary dispatch bookkeeping below (tool.started looks
        # its intent up there).
        payload["pre_wait"] = access_manifest_for_tool(
            str(payload.get("tool_name") or ""),
            dict(payload.get("arguments") or {}),
        )

    # -- Waiting: durable question or approval before a tool --------------

    def _wait_identity(self, payload, pre_wait):
        """Derive the wait's kind and stable id, and look up an existing record."""
        from openprogram.runtime.execution.waits import DurableWaitStore, WaitStatus

        attempt = self.attempt
        tool_call_id = str(payload.get("tool_call_id") or "")
        if not self.provider_action_id or not tool_call_id:
            raise shared.AgentDriverError("checkpoint_schema_invalid", "wait has no stable provider or tool identity")
        wait_kind = str(pre_wait.get("kind") or "")
        if wait_kind not in {"approval", "ask", "ask_many", "confirm", "form", "system_access"}:
            raise shared.AgentDriverError("invalid_wait", "wait kind is not supported at an Agent tool boundary")
        wait_id_parts = [
            attempt.execution_id, self.provider_action_id, tool_call_id, wait_kind,
        ]
        if wait_kind == "system_access":
            wait_id_parts.append(str(attempt.generation))
        wait_id = "wait_" + _digest(*wait_id_parts)[:32]
        existing = DurableWaitStore(self.driver.executions).get_wait(wait_id)
        if wait_kind == "system_access" and existing is not None and existing.status is WaitStatus.RESOLVED:
            # A resolved receipt is tied to an earlier executor
            # report. Never reuse it after a revocation race.
            wait_id = "wait_" + _digest(
                attempt.execution_id, self.provider_action_id, tool_call_id,
                wait_kind, str(attempt.generation), "recheck",
            )[:32]
            existing = DurableWaitStore(self.driver.executions).get_wait(wait_id)
        return wait_kind, wait_id, existing

    def _wait_before_tool(self, service, payload) -> bool:
        """Open or reuse the tool's durable wait; True suspends the turn."""
        from openprogram.runtime.execution.waits import WaitStatus

        pre_wait = dict(payload["pre_wait"])
        wait_kind, wait_id, existing = self._wait_identity(payload, pre_wait)
        if existing is not None:
            if existing.status is WaitStatus.RESOLVED or (
                existing.status is WaitStatus.DECLINED
                and existing.policy_snapshot.get("on_decline") == "continue"
            ):
                # The tool reads the outcome; a declined approval
                # reports the refusal instead of running.
                payload["preapproved_wait_id"] = wait_id
                return False
            # Other outcomes settle the execution before a
            # replacement attempt can reach this boundary. Do not
            # dispatch the protected tool from an unresolved record.
            return True
        self._open_wait(service, payload, pre_wait, wait_kind, wait_id)
        return True

    def _open_wait(self, service, payload, pre_wait, wait_kind: str, wait_id: str) -> None:
        """Record the wait on its call, checkpoint there, open it durably and announce it."""

        attempt = self.attempt
        current = service.executions.get_execution(attempt.execution_id)
        if current is None:
            raise shared.AgentDriverError("execution_not_found", "execution disappeared before wait")
        request_metadata = pre_wait.get("request_metadata", {})
        if not isinstance(request_metadata, shared.Mapping):
            raise shared.AgentDriverError("invalid_wait", "wait request metadata is invalid")
        wait_request = {
            "prompt": str(pre_wait.get("prompt") or ""),
            "options": list(pre_wait.get("options") or ()),
            "multi": bool(pre_wait.get("multi", False)),
            "allow_custom": bool(pre_wait.get("allow_custom", True)),
            "detail": str(pre_wait.get("detail") or ""),
            "schema": dict(pre_wait.get("schema") or {}),
            "questions": list(pre_wait.get("questions") or []),
        }
        reserved = set(wait_request).intersection(request_metadata)
        if reserved:
            raise shared.AgentDriverError("invalid_wait", "wait metadata cannot replace presentation fields")
        wait_request.update(dict(request_metadata))
        timeout = pre_wait.get("timeout", 300.0)
        if timeout is not None and (type(timeout) not in {int, float} or timeout <= 0):
            raise shared.AgentDriverError("invalid_wait", "approval wait timeout is invalid")
        policy = pre_wait.get("policy_snapshot")
        if not isinstance(policy, shared.Mapping):
            raise shared.AgentDriverError("invalid_wait_policy", "approval wait policy is invalid")
        tool_call_id = str(payload.get("tool_call_id") or "")
        self.record.record_tool_suspended(tool_call_id, wait_kind)
        suspension = service.open_wait_at_safe_point(
            execution_id=attempt.execution_id,
            attempt_id=attempt.attempt_id,
            generation=attempt.generation,
            expected_version=current.status_version,
            fragment=self._fragment(service, waiting_on=tool_call_id),
            kind=wait_kind, request=wait_request,
            policy_snapshot=dict(policy), expires_at=0 if timeout is None else time.time() + float(timeout),
            wait_id=wait_id,
        )
        self._publish_wait(suspension, wait_kind, wait_request)

    def _publish_wait(self, suspension, wait_kind: str, wait_request) -> None:
        """Send the live question or system-access frame for an opened wait."""
        try:
            # Durable continuations can outlive the original chat transport.
            # Their next wait still needs a live notification on the shared
            # event stream.
            sink = self.driver.event_sink
            from openprogram.runtime.execution.waits import announce_question, question_frame_data
            # A foreground helper forked into another conversation asks in
            # its caller's (approval._asker_metadata).
            shown_in = (wait_request.get("asked_in_session")
                        if isinstance(wait_request, shared.Mapping) else None)
            data = question_frame_data(
                suspension.wait, session_id=shown_in or self.request.session_id,
                expected_version=suspension.execution.status_version,
            )
            if wait_kind == "system_access":
                data.update({
                    "wait_id": suspension.wait.wait_id,
                    "execution_id": self.attempt.execution_id,
                    "required_capabilities": list(wait_request.get("required_capabilities", [])),
                    "capabilities": list(wait_request.get("capabilities", [])),
                    "reason_code": "system_access_required",
                    "live": True,
                })
                from openprogram.runtime.events import emit_ws_frame
                (sink or emit_ws_frame)({"type": "system_access.waiting", "data": data})
            else:
                announce_question(data, sink)
        except Exception:
            shared._log.exception("failed to publish durable approval wait")

    # -- Running: what each step writes -------------------------------------

    def _before_provider(self, payload) -> bool:
        snapshot = payload.get("resolved_snapshot")
        if not isinstance(snapshot, shared.Mapping):
            raise shared.AgentDriverError("checkpoint_schema_invalid", "provider action has no resolved snapshot")
        self.record.record_snapshot(snapshot)
        # A request cut off mid-way is simply sent again; nothing downstream
        # needs the provider to recognize it.
        payload["supports_idempotency_key"] = False
        payload["idempotency_key"] = None
        return False

    def _before_tool(self, payload) -> bool:
        tool_call_id = str(payload.get("tool_call_id") or "")
        if not self.provider_action_id or not tool_call_id:
            raise shared.AgentDriverError("checkpoint_schema_invalid", "tool action has no provider decision")
        self.tool_arguments[tool_call_id] = dict(payload.get("arguments") or {})
        return False

    def _tool_started(self, payload) -> bool:
        tool_call_id = str(payload.get("tool_call_id") or "")
        call = next(
            (item for item in self.record.state.last.tool_calls if str(item.get("id")) == tool_call_id), {},
        )
        from openprogram.runtime import program_host
        from openprogram.runtime.permissions import tool_profiles

        name, arguments = str(call.get("name") or ""), self.tool_arguments.get(tool_call_id, {})
        steps = tool_profiles.named_call_steps(name, arguments)
        tool = program_host.host().get(name) if not steps else steps[-1][0].tool
        self.record.record_tool_started(
            tool_call_id, name, arguments, resumes=bool(getattr(tool, "_resumable", False)),
        )
        return False

    def _record_decision(self, payload) -> None:
        message = payload.get("message")
        if not isinstance(message, shared.Mapping):
            raise shared.AgentDriverError("checkpoint_schema_invalid", "provider receipt lacks AssistantMessage")
        self.record.record_decision(
            message,
            action_id=_digest(self.attempt.execution_id, self.record.position),
            turn=self._turn(payload),
            loaded_deferred_tools=payload.get("loaded_deferred_tools") or (),
            shown=payload.get("shown"),
        )

    def _record_tool_result(self, payload) -> None:
        result = payload.get("result")
        if not isinstance(result, shared.Mapping):
            raise shared.AgentDriverError("checkpoint_schema_invalid", "tool receipt lacks ToolResultMessage")
        is_error = bool(payload.get("is_error"))
        outcome = (
            "not_started" if payload.get("execution_started") is False
            else "failed" if is_error else "completed"
        )
        self.record.record_tool_result(
            str(payload.get("tool_call_id") or ""), result, is_error=is_error, outcome=outcome,
            repeat_failures=payload.get("repeat_failures") or {},
            failure_results=payload.get("failure_results"),
            loaded_deferred_tools=payload.get("loaded_deferred_tools") or (),
            write_call=self._call_writer(self.record, result, outcome=outcome, ended=payload.get("ended")),
        )

    # -- Commands that land between steps --------------------------------

    def _take_steers(self, service) -> None:
        """Queue open steering for the next model call."""
        if self.steer_queue is None:
            return
        taken = service.take_steers(
            execution_id=self.attempt.execution_id, attempt_id=self.attempt.attempt_id,
            generation=self.attempt.generation,
        )
        consumed = self.steer_consumed_ids or set()
        for command in taken:
            message = command.payload.get("message")
            if (command.command_id not in consumed
                    and not any(item.get("command_id") == command.command_id for item in self.steer_queue)
                    and isinstance(message, str) and message.strip()):
                self.steer_queue.append({
                    "command_id": command.command_id,
                    "payload": shared._json_safe(command.payload),
                })

    def take_open_steers(self) -> None:
        """Queue open steering now, for an engine with no safe points (an outside agent)."""
        self._take_steers(self.driver._control_service())

    def _stop_for(self, service, command) -> bool:
        """Serve a pause or step command at the position just recorded."""
        if command.kind is CommandKind.STEER:
            self._take_steers(service)
            return False
        execution = service.executions.get_execution(self.attempt.execution_id)
        if execution is None or execution.current_attempt_id != self.attempt.attempt_id:
            raise shared.AgentDriverError("stale_owner", "this attempt no longer owns the execution")
        managed = None
        if command.kind is CommandKind.STEP:
            managed = {"action_id": _digest(self.provider_action_id, self.record.position)}
        service.arrive_safe_point(
            attempt_id=self.attempt.attempt_id, generation=self.attempt.generation,
            command_id=command.command_id, expected_execution_version=execution.status_version,
            fragment=self._fragment(service, managed_action=managed),
        )
        return True

    def _after_step(self, service, kind: str, payload) -> bool:
        if kind == "provider.finished":
            self._record_decision(payload)
            return False
        if kind == "provider.after":
            self._record_decision(payload)
        elif kind == "tool.after":
            self._record_tool_result(payload)
            if payload.get("defer_stop"):
                return False
        elif kind == "tool.suspended":
            self.record.record_tool_suspended(str(payload.get("tool_call_id") or ""))
        else:
            raise shared.AgentDriverError("invalid_safe_point", "unsupported Agent safe point")
        command = self._current_command(service, self.attempt.execution_id)
        if command is not None:
            return self._stop_for(service, command)
        if kind == "tool.suspended":
            # The function's own wait resumes the turn from here.
            service.publish_agent_position(
                attempt_id=self.attempt.attempt_id, generation=self.attempt.generation,
                fragment=self._fragment(service),
            )
        return False

    # -- entry points ----------------------------------------------------

    def hook(self, kind: str, payload: shared.Mapping[str, shared.Any]) -> bool:
        """Route one Agent-loop boundary to the step that handles it."""
        service = self.driver._control_service()
        if kind == "provider.poll":
            return self._observe_provider_poll(service, payload)
        if kind == "tool.started":
            return self._tool_started(payload)
        if kind == "tool.before" and isinstance(payload.get("pre_wait"), shared.Mapping) and (
            str(payload["pre_wait"].get("kind") or "") == "system_access"
        ):
            self._recheck_system_access(payload)
        if kind == "tool.before" and isinstance(payload.get("pre_wait"), shared.Mapping):
            if self._wait_before_tool(service, payload):
                return True
        if kind == "provider.before":
            return self._before_provider(payload)
        if kind == "tool.before":
            return self._before_tool(payload)
        return self._after_step(service, kind, payload)

    def __call__(self, kind, payload):
        """Check for pause before any new dispatch, then run the boundary."""
        if kind == "tool.before" and payload.get("batch_member"):
            service = self.driver._control_service()
            execution = service.executions.get_execution(self.attempt.execution_id)
            if self.cancel_event.is_set() or (execution is not None and execution.status is ExecutionStatus.CANCELLING):
                _interrupt_cancelled(self.cancel_event)
            if execution is None or execution.current_attempt_id != self.attempt.attempt_id:
                raise shared.AgentDriverError("stale_owner", "this attempt no longer owns the execution")
            command = self._current_command(service, self.attempt.execution_id)
            if command is not None and command.kind in (CommandKind.PAUSE, CommandKind.STEP):
                return True
            return self._before_tool(payload)
        if (kind.endswith(".before") or kind == "tool.started") and self._pause_before_dispatch(
            self.driver._control_service(),
        ):
            return True
        return self.hook(kind, payload)


class SafePointsOperations:
    def _safe_point_hook(
        self,
        attempt: AttemptRecord,
        request: shared.Any,
        cancel_event: shared.threading.Event,
        *,
        continuation: AgentContinuation | None = None,
        steer_queue: list[dict[str, shared.Any]] | None = None,
        steer_consumed_ids: set[str] | None = None,
    ) -> shared.Callable[[str, shared.Mapping[str, shared.Any]], bool]:
        """Bind Agent-loop boundaries to the canonical execution owner.

        The closure carries only durable identifiers and JSON payloads.  It
        deliberately retains no provider stream, coroutine, tool object, or
        dispatcher-local state for a future attempt.
        """
        return _AgentSafePointHook(
            self, attempt, request, cancel_event,
            continuation, steer_queue, steer_consumed_ids,
        )
