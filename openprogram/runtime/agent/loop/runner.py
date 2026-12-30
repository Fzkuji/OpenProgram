"""The agent run loop: model turns, tool rounds, steering and recovery until the turn ends."""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import time
from dataclasses import replace

from openprogram.host.cancellation import run_was_stopped
from openprogram.models.providers.types import (
    AssistantMessage,
    EventDone,
    EventRetry,
    EventStructuredOutputEnd,
    EventStructuredOutputRetry,
    TextContent,
    ToolCall,
    ToolResultMessage,
    UserMessage,
)
from openprogram.models.providers.streams.event_stream import EventStream
from openprogram.models.providers.failures.overflow import is_context_overflow
from openprogram.state.disk_room import stop_without_room
from openprogram.runtime.agent.loop.types import (
    AgentContext,
    AgentEvent,
    AgentEventAgentEnd,
    AgentEventMessageEnd,
    AgentEventMessageStart,
    AgentEventMessageUpdate,
    AgentEventRuntimeNote,
    AgentEventTurnEnd,
    AgentEventTurnStart,
    AgentLoopConfig,
    AgentMessage,
    StreamFn,
)

from openprogram.runtime.agent.loop.guards import (
    RepetitiveOutputError,
    _SafePointStop,
    _SteeredResponse,
    iteration_cap_for,
)
from openprogram.runtime.agent.loop.message_context import _durable_message
from openprogram.runtime.agent.loop.streaming import _stream_assistant_response
from openprogram.runtime.agent.loop.tool_dispatch import _execute_tool_calls, ends_the_run, occupancy_ratio
from openprogram.runtime.agent.loop.progress_note import QuietStretch
from openprogram.runtime.agent.loop.tool_loop_guard import ToolLoopGuard


#: Compactions one turn may run to recover from a context overflow.
OVERFLOW_COMPACTIONS_PER_TURN = 2
#: Minimum tool rounds between automatic durable mid-turn compactions so prompt
#: cache prefixes stay hot instead of compacting on every step.
MID_TURN_COMPACT_COOLDOWN_ROUNDS = 6
#: Maximum durable mid-turn compactions permitted in a single long autonomous turn.
MAX_MID_TURN_COMPACTIONS_PER_TURN = 8
#: Maximum automatic continuations when a turn repeatedly ends at max_tokens
#: (stop_reason == "length") without tool calls on uncapped chat turns.
MAX_LENGTH_CONTINUATIONS = 5
#: How the error a run stopped at its iteration cap begins. A caller whose
#: work is saved as it goes (the memory writer) keeps that work instead of
#: treating the stop as a failure.
ITERATION_LIMIT_MESSAGE = "Agent iteration limit"


async def _run_loop(
    current_context,
    new_messages,
    config,
    cancel_event,
    ev_stream,
    stream_fn,
    *,
    _hooks_entered: bool = False,
):
    from openprogram.models.providers.failures.recovery import RecoveryState, current_recovery

    token = None
    if current_recovery.get() is None:
        limit = config.response_format.max_validation_retries if config.response_format else 2
        token = current_recovery.set(RecoveryState(limit=limit))
    from openprogram.models.providers.structured_output import StructuredOutputError
    from openprogram.models.providers.failures.errors import ExecInterrupt

    from openprogram.runtime.agent.loop import hooks
    entered = None if _hooks_entered else hooks.begin_run()
    state = current_recovery.get()
    try:
        await _run_loop_with_recovery(current_context, new_messages, config, cancel_event, ev_stream, stream_fn)
    except (ExecInterrupt, asyncio.CancelledError) as exc:
        # A provider connection that was cancelled by itself may be tried again.
        if isinstance(exc, ExecInterrupt) or run_was_stopped(cancel_event, config.raise_if_stopped):
            state.mark_cancelled()
        raise
    except StructuredOutputError:
        state.mark_paused()
        raise
    finally:
        if entered is not None:
            hooks.end_run(entered)
        if token is not None:
            current_recovery.reset(token)


async def _run_loop_with_recovery(
    current_context: AgentContext,
    new_messages: list[AgentMessage],
    config: AgentLoopConfig,
    cancel_event: asyncio.Event | None,
    ev_stream: EventStream[AgentEvent, list[AgentMessage]],
    stream_fn: StreamFn | None,
) -> None:
    """
    Main loop logic — mirrors runLoop() in TypeScript.
    """
    # Keep this import at function scope.  Repetitive-output recovery can
    # raise the same cancellation boundary as structured recovery; importing
    # it only in a later branch makes that path an UnboundLocalError.
    from openprogram.models.providers.failures.errors import ExecInterrupt, ExecCancelled

    first_turn = True
    pending_messages: list[AgentMessage] = []
    if config.get_steering_messages:
        pending_messages = await config.get_steering_messages()

    from openprogram.models.providers.catalog.api_registry import resolve_api_provider_snapshot

    provider_snapshot = resolve_api_provider_snapshot(config.model)
    structured_plan = None
    if config.response_format is not None:
        from openprogram.models.providers.structured_output import negotiate_structured_output

        structured_plan = negotiate_structured_output(
            config.model,
            provider_snapshot.structured_output,
            config.response_format,
            list(current_context.tools or []),
            tool_choice=config.tool_choice,
            parallel_tool_calls=config.parallel_tool_calls,
        )
    if config.stop_after_tool_round and config.response_format is not None:
        raise ValueError("stop_after_tool_round cannot be combined with response_format")
    structured_attempt = 1
    pending_validation_error: Exception | None = None

    def commit_assistant(message: AssistantMessage) -> None:
        if structured_plan is not None:
            current_context.messages.append(message)
            ev_stream.push(AgentEventMessageEnd(message=message))
        new_messages.append(message)

    async def finish_provider_response(message: AssistantMessage) -> None:
        # A returned response is known even when it cannot become a decision.
        if config.safe_point_hook is not None:
            await config.safe_point_hook("provider.finished", {
                "message": _durable_message(message),
                "usage": _durable_message(message.usage),
            })

    async def add_runtime_note(text: str) -> None:
        """Append a synthetic runtime note to this turn's context and record it
        so later turns and resumes replay the exact prefix the provider cached."""
        current_context.messages.append(
            UserMessage(
                content=text,
                synthetic_note=True,
                timestamp=int(time.time() * 1000),
            )
        )
        ev_stream.push(AgentEventRuntimeNote(text=text))
        if config.on_runtime_note is not None:
            recorded = config.on_runtime_note(text)
            if inspect.isawaitable(recorded):
                await recorded

    async def schedule_structured_repair(
        error: Exception,
        candidate: AssistantMessage,
    ) -> bool:
        nonlocal structured_attempt, has_more_tool_calls, pending_validation_error
        if candidate.stop_reason != "length":
            await finish_provider_response(candidate)
        if structured_plan is None or config.response_format is None:
            return False
        from openprogram.models.providers.structured_output import (
            StructuredOutputValidationError,
            StructuredOutputGenerationError,
            build_repair_prompt,
        )

        incomplete = isinstance(error, StructuredOutputGenerationError) and error.code == "incomplete"
        if not isinstance(error, StructuredOutputValidationError) and not incomplete:
            return False
        if cancel_event is not None and cancel_event.is_set():
            from openprogram.models.providers.failures.errors import ExecCancelled
            from openprogram.models.providers.failures.recovery import current_recovery
            state = current_recovery.get()
            if state is not None:
                state.mark_cancelled()
            raise ExecCancelled("cancelled")
        if structured_attempt > config.response_format.max_validation_retries:
            return False
        if iteration_cap is not None and inner_iterations >= iteration_cap:
            return False
        from openprogram.models.providers.failures.recovery import reserve_recovery
        if not reserve_recovery(error.code):
            return False
        next_attempt = structured_attempt + 1
        ev_stream.push(AgentEventMessageUpdate(
            message=candidate,
            assistant_message_event=EventStructuredOutputRetry(
                attempt=structured_attempt,
                next_attempt=next_attempt,
                issues=error.issues,
            ),
        ))
        # A truncated tool call is not a valid assistant protocol turn.
        # Keep completed tools in context, but never include partial arguments.
        if not incomplete:
            current_context.messages.append(candidate)
        await add_runtime_note(
            "The previous generation was incomplete. Generate the complete required "
            "JSON value from the existing evidence. Do not continue a partial JSON "
            "prefix or repeat completed tool operations. Avoid redundant explanation; "
            "preserve all required facts and fields."
            if incomplete else build_repair_prompt(error)
        )
        structured_attempt = next_attempt
        pending_validation_error = error
        has_more_tool_calls = True
        return True

    # ``runtime.exec`` passes max_iterations=20. Chat turns pass None
    # and run until text, cancel, or error — same as Codex / DeepSeek.
    iteration_cap = iteration_cap_for(config.max_iterations)
    inner_iterations = 0

    # Overflow recovery (context/compaction.html, "Reactive"): the request
    # that overflowed is sent again once after a compaction, never the turn.
    # One compaction per request, two per turn, so a compaction that does not
    # help cannot loop (Codex's "retry once per model step").
    overflow_compactions = 0
    retrying_after_overflow = False
    mid_turn_compactions = 0
    rounds_since_mid_turn_compact = MID_TURN_COMPACT_COOLDOWN_ROUNDS

    async def recover_from_overflow() -> bool:
        """Compact and replace the loop's messages; whether to send again."""
        nonlocal overflow_compactions, retrying_after_overflow, rounds_since_mid_turn_compact
        if (config.compact_turn is None or structured_plan is not None
                or retrying_after_overflow
                or overflow_compactions >= OVERFLOW_COMPACTIONS_PER_TURN):
            return False
        overflow_compactions += 1
        replaced = await config.compact_turn(list(current_context.messages), "reactive")
        if cancel_event is not None and cancel_event.is_set():
            raise ExecCancelled("cancelled")
        if replaced is None:
            return False
        current_context.messages = replaced
        if current_context._request_compactor is not None:
            current_context._request_compactor.reset_anchors()
        retrying_after_overflow = True
        rounds_since_mid_turn_compact = 0
        return True

    # A synthetic note continues the same work. Only new user input
    # establishes a new baseline for judging progress.
    repeat_failures: dict[str, int] = {}
    failure_results: dict[str, dict[str, str]] = {}
    tool_loop = ToolLoopGuard()
    quiet = QuietStretch()

    def reset_on_user_input(messages: list[AgentMessage]) -> bool:
        if any(isinstance(msg, UserMessage) and not msg.synthetic_note for msg in messages):
            repeat_failures.clear()
            failure_results.clear()
            tool_loop.reset()
            quiet.reset()
            return True
        return False

    while True:
        has_more_tool_calls = True
        steering_after_tools: list[AgentMessage] | None = None
        incomplete_responses = 0
        length_continuations = 0

        while has_more_tool_calls or len(pending_messages) > 0:
            config.raise_if_stopped()
            inner_iterations += 1
            if iteration_cap is not None and inner_iterations > iteration_cap:
                if pending_validation_error is not None:
                    raise pending_validation_error
                if structured_plan is not None and structured_plan.mode == "tool":
                    from openprogram.models.providers.structured_output import (
                        StructuredOutputValidationError,
                    )

                    raise StructuredOutputValidationError(
                        "The model did not call the hidden structured-output submission tool",
                        code="missing_submission",
                    )
                error = RuntimeError(
                    f"{ITERATION_LIMIT_MESSAGE} ({iteration_cap}) reached with pending work"
                )
                error.retryable = False
                raise error
            if cancel_event is not None and cancel_event.is_set():
                raise ExecCancelled("cancelled")
            stop_without_room()
            from openprogram.state.subagent_envelope import (
                current_subagent_envelope,
                get_envelope_tracker,
            )

            env_tracker = current_subagent_envelope()
            if env_tracker is None:
                try:
                    from openprogram.runtime.execution.run_control import get_current_execution_id

                    exec_id = get_current_execution_id()
                    if exec_id:
                        env_tracker = get_envelope_tracker(str(exec_id))
                except Exception:
                    env_tracker = None
            if env_tracker is not None:
                env_reason = env_tracker.try_consume_turn()
                if env_reason is not None:
                    error = RuntimeError(f"Subagent budget envelope exhausted: {env_reason}")
                    error.retryable = False
                    raise error
            if not first_turn:
                ev_stream.push(AgentEventTurnStart())
            else:
                first_turn = False

            # Inject pending messages
            if pending_messages:
                for msg in pending_messages:
                    ev_stream.push(AgentEventMessageStart(message=msg))
                    ev_stream.push(AgentEventMessageEnd(message=msg))
                    current_context.messages.append(msg)
                    new_messages.append(msg)
                pending_messages = []

            # Stream assistant response
            steered_response = False
            from openprogram.models.providers.structured_output import StructuredOutputGenerationError
            from openprogram.state.trace_context import traced_span
            try:
                with traced_span(
                    "gen_ai.chat",
                    {
                        "gen_ai.operation.name": "chat",
                        "gen_ai.system": getattr(config.model, "provider", None) or "unknown",
                        "gen_ai.request.model": getattr(config.model, "id", None) or "unknown",
                    },
                ) as chat_span:
                    message = await _stream_assistant_response(
                        current_context,
                        config,
                        cancel_event,
                        ev_stream,
                        stream_fn,
                        structured_plan,
                        provider_snapshot,
                        structured_attempt if structured_plan is not None else None,
                    )
                    msg_obj = message.message if isinstance(message, _SteeredResponse) else message
                    usage_obj = getattr(msg_obj, "usage", None)
                    if usage_obj is not None:
                        chat_span.set_attribute("gen_ai.usage.input_tokens", getattr(usage_obj, "input", None))
                        chat_span.set_attribute("gen_ai.usage.output_tokens", getattr(usage_obj, "output", None))
                    chat_span.set_attribute("gen_ai.response.finish_reasons", getattr(msg_obj, "stop_reason", None))
                if isinstance(message, _SteeredResponse):
                    steered_response = True
                    message = message.message
            except _SafePointStop:
                ev_stream.push(AgentEventAgentEnd(messages=new_messages))
                return
            except RepetitiveOutputError as error:
                from openprogram.models.providers.failures.recovery import (
                    current_recovery,
                    reserve_recovery,
                )

                state = current_recovery.get()
                has_recovery_budget = bool(
                    state is None
                    or (state.phase != "cancelled" and state.used < state.limit)
                )
                failed_message = AssistantMessage(
                    content=[],
                    api=config.model.api,
                    provider=config.model.provider,
                    model=config.model.id,
                    stop_reason="error",
                    error_message=error.code,
                    error_retryable=(
                        has_recovery_budget
                        and not (cancel_event is not None and cancel_event.is_set())
                    ),
                    error_transport_exhausted=(
                        has_recovery_budget is False
                    ),
                    timestamp=int(time.time() * 1000),
                )
                # The provider.before durable effect must be closed even
                # though this response has no terminal provider event.  This
                # mirrors the incomplete structured-output path and prevents
                # the next durable request from seeing an unfinished effect.
                await finish_provider_response(failed_message)
                if cancel_event is not None and cancel_event.is_set():
                    if state is not None:
                        state.mark_cancelled()
                    raise ExecCancelled("cancelled")
                if not reserve_recovery(error.code):
                    if state is not None:
                        state.mark_paused()
                    error.transport_exhausted = True
                    error.retryable = False
                    raise
                # The runtime stream projection already treats this event as
                # an attempt boundary.  Keep the actual reason in ``issues``
                # so the existing projection starts a fresh visible attempt
                # without presenting this as a schema-validation failure.
                attempt = max(1, int(state.requests)) if state is not None else 1
                ev_stream.push(AgentEventMessageUpdate(
                    message=failed_message,
                    assistant_message_event=EventStructuredOutputRetry(
                        attempt=attempt,
                        next_attempt=attempt + 1,
                        issues=[{
                            "code": error.code,
                            "message": "provider response repeated text without progress",
                        }],
                    ),
                ))
                # Discard the failed provider response, but keep every
                # completed tool result already installed in this context.
                # The next model call stays inside this agent loop, so the
                # tool executor cannot replay an external operation.
                await add_runtime_note(
                    "The previous response repeated the same text without "
                    "making progress. Continue from the completed tool "
                    "results, use an available tool when needed, and "
                    "produce one complete response without repeating that text."
                )
                continue
            except StructuredOutputGenerationError as error:
                if error.code != "incomplete" or structured_plan is None:
                    raise
                # EOF is a failed response, not a valid partial assistant turn.
                # Retain earlier completed tool rounds and discard this candidate.
                candidate = AssistantMessage(
                    content=[], api=config.model.api, provider=config.model.provider,
                    model=config.model.id, stop_reason="error", error_message=str(error),
                    timestamp=int(time.time() * 1000),
                )
                if await schedule_structured_repair(error, candidate):
                    continue
                raise
            except Exception as error:
                from openprogram.models.providers.failures.overflow import is_overflow_error
                if not is_overflow_error(error):
                    raise
                failed = AssistantMessage(
                    content=[], api=config.model.api, provider=config.model.provider,
                    model=config.model.id, stop_reason="error", error_message=str(error),
                    timestamp=int(time.time() * 1000),
                )
                last = current_context.messages[-1] if current_context.messages else None
                if isinstance(last, AssistantMessage) and not any(last is m for m in new_messages):
                    # What the failed response streamed before it failed.
                    current_context.messages.pop()
                if not await recover_from_overflow():
                    raise
                await finish_provider_response(failed)
                has_more_tool_calls = True
                continue

            if env_tracker is not None and getattr(message, "usage", None) is not None:
                usage_obj = message.usage
                raw_tokens = getattr(usage_obj, "total_tokens", None)
                if raw_tokens is None:
                    raw_tokens = int(getattr(usage_obj, "input", 0) or 0) + int(
                        getattr(usage_obj, "output", 0) or 0
                    )
                cost_obj = getattr(usage_obj, "cost", None)
                cost_val = float(getattr(cost_obj, "total", 0.0) or 0.0) if cost_obj is not None else 0.0
                env_tracker.record_usage(tokens=int(raw_tokens or 0), cost_usd=cost_val)

            if (not steered_response and message.stop_reason == "error"
                    and is_context_overflow(message)):
                # The overflowed response is not part of the turn: it leaves
                # the messages before the compaction rebuilds them.
                if current_context.messages and current_context.messages[-1] is message:
                    current_context.messages.pop()
                if await recover_from_overflow():
                    await finish_provider_response(message)
                    has_more_tool_calls = True
                    continue
                current_context.messages.append(message)
            elif not steered_response and message.stop_reason != "error":
                retrying_after_overflow = False

            if not steered_response and (message.stop_reason in ("error", "aborted") or (
                structured_plan is not None and message.stop_reason == "length"
            )):
                await finish_provider_response(message)

            if structured_plan is not None and message.stop_reason in (
                "length", "error", "aborted",
            ):
                from openprogram.models.providers.structured_output import (
                    StructuredOutputGenerationError,
                )

                if message.stop_reason == "aborted":
                    from openprogram.models.providers.failures.errors import ExecInterrupt, ExecCancelled
                    raise ExecInterrupt("aborted")
                if message.stop_reason == "error" and message.error_message:
                    reason = message.error_message.lower()
                    if not any(
                        marker in reason
                        for marker in ("refusal", "content filter", "content_filter", "safety")
                    ):
                        commit_assistant(message)
                        ev_stream.push(AgentEventTurnEnd(message=message, tool_results=[]))
                        ev_stream.push(AgentEventAgentEnd(messages=new_messages))
                        ev_stream.end(new_messages)
                        return
                code = "incomplete" if message.stop_reason == "length" else "refusal"
                error = StructuredOutputGenerationError(
                    "Structured output generation did not produce a complete value",
                    code=code,
                    issues=[{"code": code, "message": "Provider stopped before a complete value", "path": ""}],
                )
                if code == "incomplete" and await schedule_structured_repair(error, message):
                    continue
                raise error

            if not steered_response and message.stop_reason in ("error", "aborted"):
                stale_pool = getattr(current_context, "_speculative_read_pool", None)
                if stale_pool is not None:
                    current_context._speculative_read_pool = None
                    await stale_pool.cancel_all()
                commit_assistant(message)
                ev_stream.push(AgentEventTurnEnd(message=message, tool_results=[]))
                ev_stream.push(AgentEventAgentEnd(messages=new_messages))
                ev_stream.end(new_messages)
                return

            # Check for tool calls
            tool_calls = [c for c in message.content if isinstance(c, ToolCall)]
            has_more_tool_calls = len(tool_calls) > 0

            # A provider can exhaust its output budget entirely on thinking,
            # or stop at its token limit before answering. Neither is a
            # completed agent turn. Keep completed tool effects in context and
            # ask for a continuation. Only consecutive turns without visible
            # progress count toward the no-progress limit.
            visible_text = "".join(
                block.text for block in message.content
                if isinstance(block, TextContent)
            ).strip()
            if structured_plan is None and not steered_response and not has_more_tool_calls and (
                message.stop_reason == "length" or not visible_text
            ):
                await finish_provider_response(message)
                incomplete_responses = 0 if visible_text else incomplete_responses + 1
                if message.stop_reason == "length":
                    length_continuations += 1
                else:
                    length_continuations = 0
                if incomplete_responses > 2 or length_continuations > MAX_LENGTH_CONTINUATIONS:
                    raise RuntimeError(
                        "model_response_incomplete: provider stopped without a complete answer"
                    )
                ev_stream.push(AgentEventMessageUpdate(
                    message=message,
                    assistant_message_event=EventRetry(
                        attempt=length_continuations + 1 if visible_text else incomplete_responses + 1,
                        max_attempts=MAX_LENGTH_CONTINUATIONS + 1 if message.stop_reason == "length" and visible_text
                        else (None if visible_text else 3),
                        reason="output_limit" if message.stop_reason == "length" and visible_text
                        else "incomplete_response",
                    ),
                ))
                commit_assistant(message)
                ev_stream.push(AgentEventTurnEnd(message=message, tool_results=[]))
                await add_runtime_note(
                    "Continue from the completed work and give a complete "
                    "answer to the user's request. Do not repeat tool calls "
                    "that have already succeeded."
                )
                has_more_tool_calls = True
                continue
            if visible_text or has_more_tool_calls:
                incomplete_responses = 0
                if message.stop_reason != "length":
                    length_continuations = 0

            if structured_plan is not None and structured_plan.mode == "tool":
                submit_calls = [
                    call
                    for call in tool_calls
                    if call.name == structured_plan.submit_tool_name
                ]
                if submit_calls and len(tool_calls) != 1:
                    from openprogram.models.providers.structured_output import (
                        StructuredOutputValidationError,
                    )

                    error = StructuredOutputValidationError(
                        "The hidden structured-output submission must be the only tool call",
                        code="mixed_submission",
                    )
                    if await schedule_structured_repair(error, message):
                        continue
                    raise error
                if submit_calls:
                    from openprogram.models.providers.structured_output import (
                        StructuredOutputValidationError,
                        parse_and_validate_json_with_repair,
                    )

                    validation_output = replace(
                        config.response_format,
                        schema=structured_plan.original_schema,
                    )
                    try:
                        if submit_calls[0].unreadable is not None:
                            raise StructuredOutputValidationError(
                                "The submitted value is not one JSON object",
                                code="invalid_json",
                                issues=[{
                                    "code": "invalid_json", "path": "",
                                    "message": submit_calls[0].unreadable.reading_error,
                                }],
                            )
                        value = parse_and_validate_json_with_repair(
                            json.dumps(submit_calls[0].arguments, ensure_ascii=False),
                            validation_output,
                        )
                    except Exception as error:
                        if await schedule_structured_repair(error, message):
                            continue
                        raise
                    message.content = [TextContent(
                        text=json.dumps(
                            value,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    )]
                    message.stop_reason = "stop"
                    message.structured_output = value
                    message.structured_output_mode = "tool"
                    message.structured_output_attempt = structured_attempt
                    has_more_tool_calls = False
                elif not tool_calls:
                    from openprogram.models.providers.structured_output import (
                        StructuredOutputValidationError,
                    )

                    error = StructuredOutputValidationError(
                        "The model did not call the hidden structured-output submission tool",
                        code="missing_submission",
                    )
                    if await schedule_structured_repair(error, message):
                        continue
                    raise error

            if (
                structured_plan is not None
                and structured_plan.mode in ("native", "prompt")
                and not tool_calls
            ):
                from openprogram.models.providers.structured_output import (
                    parse_and_validate_json_with_repair,
                )

                raw = "".join(
                    block.text for block in message.content
                    if isinstance(block, TextContent)
                )
                validation_output = replace(
                    config.response_format,
                    schema=structured_plan.original_schema,
                )
                try:
                    value = parse_and_validate_json_with_repair(raw, validation_output)
                except Exception as error:
                    if await schedule_structured_repair(error, message):
                        continue
                    raise
                message.content = [TextContent(
                    text=json.dumps(
                        value,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                )]
                message.structured_output = value
                message.structured_output_mode = structured_plan.mode
                message.structured_output_attempt = structured_attempt

            if structured_plan is not None and message.structured_output_mode is not None:
                pending_validation_error = None
                ev_stream.push(AgentEventMessageUpdate(
                    message=message,
                    assistant_message_event=EventStructuredOutputEnd(
                        attempt=structured_attempt,
                        mode=message.structured_output_mode,
                        value=message.structured_output,
                    ),
                ))
                ev_stream.push(AgentEventMessageUpdate(
                    message=message,
                    assistant_message_event=EventDone(reason="stop", message=message),
                ))

            commit_assistant(message)

            stop_at_safe_point = False
            if config.safe_point_hook is not None:
                stop_at_safe_point = bool(await config.safe_point_hook(
                    "provider.after",
                    {
                        "message": _durable_message(message),
                        "tool_call_ids": [
                            str(call.id) for call in message.content
                            if isinstance(call, ToolCall)
                        ],
                        "next_tool_index": 0,
                        "interrupted_by_steer": steered_response,
                        "usage": _durable_message(message.usage),
                    },
                ))

            if stop_at_safe_point:
                stale_pool = getattr(current_context, "_speculative_read_pool", None)
                if stale_pool is not None:
                    current_context._speculative_read_pool = None
                    await stale_pool.cancel_all()
                with contextlib.suppress(Exception):
                    from openprogram.runtime.agent.loop.bandit_hook import finalize_turn_bandit_feedback

                    finalize_turn_bandit_feedback(current_context, final_message=message, tool_results=[])
                ev_stream.push(AgentEventTurnEnd(message=message, tool_results=[]))
                ev_stream.push(AgentEventAgentEnd(messages=new_messages))
                ev_stream.end(new_messages)
                return

            tool_results: list[ToolResultMessage] = []
            if has_more_tool_calls:
                ctx_window = getattr(config.model, "context_window", None)
                spec_pool = getattr(current_context, "_speculative_read_pool", None)
                current_context._speculative_read_pool = None
                occupancy = spec_pool.occupancy if spec_pool is not None else None
                if occupancy is None:
                    occupancy = occupancy_ratio(current_context.messages, ctx_window)
                try:
                    execution = await _execute_tool_calls(
                        current_context.tools,
                        message,
                        cancel_event,
                        ev_stream,
                        config.get_steering_messages,
                        repeat_failures,
                        config.safe_point_hook,
                        raise_if_stopped=config.raise_if_stopped,
                        round_id=f"turn:{inner_iterations}",
                        context_window=ctx_window,
                        tool_output_weight=getattr(config.model, "tool_output_weight", None),
                        model_id=getattr(config.model, "id", None),
                        model=config.model,
                        history=current_context.messages,
                        occupancy_ratio=occupancy,
                        speculative_pool=spec_pool,
                        failure_results=failure_results,
                    )
                finally:
                    if spec_pool is not None:
                        await spec_pool.cancel_all()
                tool_results.extend(execution["tool_results"])
                steering_after_tools = execution.get("steering_messages")

                for result in tool_results:
                    current_context.messages.append(result)
                    new_messages.append(result)

                if ends_the_run(execution):
                    with contextlib.suppress(Exception):
                        from openprogram.runtime.agent.loop.bandit_hook import finalize_turn_bandit_feedback

                        finalize_turn_bandit_feedback(
                            current_context,
                            final_message=message,
                            tool_results=tool_results,
                        )
                    ev_stream.push(AgentEventTurnEnd(message=message, tool_results=tool_results))
                    ev_stream.push(AgentEventAgentEnd(messages=new_messages))
                    ev_stream.end(new_messages)
                    return

            with contextlib.suppress(Exception):
                from openprogram.runtime.agent.loop.bandit_hook import finalize_turn_bandit_feedback

                finalize_turn_bandit_feedback(
                    current_context,
                    final_message=message,
                    tool_results=tool_results,
                )
            if not has_more_tool_calls and getattr(current_context, "_last_cache_hit", None) is None:
                with contextlib.suppress(Exception):
                    from openprogram.runtime.agent.loop.memory_cache_hook import (
                        extract_and_persist_turn_knowledge,
                    )

                    await asyncio.to_thread(
                        extract_and_persist_turn_knowledge,
                        current_context,
                        config,
                        final_message=message,
                        tool_results=tool_results,
                    )
            ev_stream.push(AgentEventTurnEnd(message=message, tool_results=tool_results))

            if config.stop_after_tool_round and tool_results:
                ev_stream.push(AgentEventAgentEnd(messages=new_messages))
                ev_stream.end(new_messages)
                return

            if steering_after_tools:
                pending_messages = steering_after_tools
                steering_after_tools = None
            else:
                pending_messages = []
                if config.get_steering_messages:
                    pending_messages = await config.get_steering_messages()

            if (
                config.compact_turn is not None
                and tool_results
                and structured_plan is None
            ):
                # Step 1: Proactive 0-extra-LLM-call hot-swap when the model
                # committed an Epoch v2 node via context_manage(commit_epoch)
                # (or staged immediate prunes in clm_immediate mode). Never
                # gated by the harness fallback cooldown.
                step_messages = list(current_context.messages)
                swapped = None
                swap_fn = getattr(config.compact_turn, "consume_pending_swap", None)
                if callable(swap_fn):
                    swapped = swap_fn(step_messages)
                    if inspect.isawaitable(swapped):
                        swapped = await swapped
                if swapped is not None:
                    current_context.messages = swapped
                    if current_context._request_compactor is not None:
                        current_context._request_compactor.reset_anchors()
                    rounds_since_mid_turn_compact = 0
                else:
                    # Step 2: Harness mid-turn fallback compaction at a step
                    # boundary when over budget, subject to round cooldown
                    # unless urgent intra-turn pressure bypasses it.
                    replaced = None
                    if mid_turn_compactions < MAX_MID_TURN_COMPACTIONS_PER_TURN:
                        due = rounds_since_mid_turn_compact >= MID_TURN_COMPACT_COOLDOWN_ROUNDS
                        if not due:
                            bypass_fn = getattr(config.compact_turn, "should_bypass_cooldown", None)
                            due = bool(callable(bypass_fn) and bypass_fn(step_messages))
                        if due:
                            replaced = await config.compact_turn(step_messages, "mid_turn")
                            if replaced is not None:
                                current_context.messages = replaced
                                if current_context._request_compactor is not None:
                                    current_context._request_compactor.reset_anchors()
                                mid_turn_compactions += 1
                                rounds_since_mid_turn_compact = 0
                            else:
                                rounds_since_mid_turn_compact += 1
                        else:
                            rounds_since_mid_turn_compact += 1
                    else:
                        rounds_since_mid_turn_compact += 1

                    # Step 3: Cache-safe append-only soft budget cue (65% / 85%)
                    # emitted once per band when compaction did not just fire.
                    if replaced is None:
                        cue_fn = getattr(config.compact_turn, "budget_cue", None)
                        if callable(cue_fn):
                            cue = cue_fn(step_messages)
                            if cue:
                                await add_runtime_note(cue)

            # Anything the user says mid-turn is progress; otherwise emit a
            # mid-streak self-correction nudge or end the turn when stuck.
            if not reset_on_user_input(pending_messages) and tool_results:
                if stuck := tool_loop.observe(message, tool_results):
                    notice = AssistantMessage(
                        content=[],
                        api=config.model.api,
                        provider=config.model.provider,
                        model=config.model.id,
                        stop_reason="error",
                        error_message=stuck.notice(),
                        error_retryable=False,
                        timestamp=int(time.time() * 1000),
                    )
                    ev_stream.push(AgentEventMessageStart(message=notice))
                    ev_stream.push(AgentEventMessageEnd(message=notice))
                    new_messages.append(notice)
                    ev_stream.push(AgentEventTurnEnd(message=notice, tool_results=[]))
                    ev_stream.push(AgentEventAgentEnd(messages=new_messages))
                    ev_stream.end(new_messages)
                    return
                if loop_warn := tool_loop.pop_warning():
                    quiet.reset()
                    await add_runtime_note(loop_warn)
                elif config.progress_notes and (note := quiet.observe(message)):
                    # Recorded as an unshown note part so later turns keep the cached prefix.
                    await add_runtime_note(note)

        # Check for follow-up messages
        follow_up_messages: list[AgentMessage] = []
        if config.get_follow_up_messages:
            follow_up_messages = await config.get_follow_up_messages()

        if follow_up_messages:
            reset_on_user_input(follow_up_messages)
            current_context._prefetch_anchor = None
            current_context._last_cache_hit = None
            pending_messages = follow_up_messages
            continue

        break

    stale_pool = getattr(current_context, "_speculative_read_pool", None)
    if stale_pool is not None:
        current_context._speculative_read_pool = None
        await stale_pool.cancel_all()
    ev_stream.push(AgentEventAgentEnd(messages=new_messages))
    ev_stream.end(new_messages)
