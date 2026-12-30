"""One provider response: stream the assistant message, steer preemption and provider failover."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import contextlib
from dataclasses import dataclass, replace
import inspect
import json
import re
import time
from typing import Any

from openprogram.models.providers.types import (
    AssistantMessage,
    Context,
    TextContent,
    ThinkingContent,
    Tool,
)
from openprogram.models.providers.failures.errors import ExecInterrupt, ExecCancelled
from openprogram.models.providers.shared.list_values import shared_start
from openprogram.models.providers.shared.message_history import history, needs_validation
from openprogram.models.providers.streams.event_stream import EventStream, leave_unwinding
from openprogram.models.providers.streams.waiting import Read

from openprogram.runtime.events import emit_safe
from openprogram.runtime.agent.loop.types import (
    AgentContext,
    AgentEvent,
    AgentEventMessageEnd,
    AgentEventMessageStart,
    AgentEventMessageUpdate,
    AgentEventToolPreparing,
    AgentLoopConfig,
    AgentMessage,
    StreamFn,
)

from openprogram.runtime.agent.loop.guards import (
    RepetitiveOutputError,
    _RepeatedTextGuard,
    _SafePointStop,
    _SteeredResponse,
)
from openprogram.runtime.agent.loop.text_tool_calls import recover_text_tool_calls
from openprogram.runtime.agent.loop.message_context import (
    _durable_message,
    _inject_memory_prefetch,
    _latest_user_text,
)
from openprogram.runtime.agent.loop.lifecycle import (
    _job_operation_timeout,
    _record_job_activity,
)
import logging

_log = logging.getLogger(__name__)


def _steer_authorized_by_lease(session_id: str | None, probe: dict[str, Any]) -> bool:
    """Verify collaborative fencing-token & role authorization before steering preemption."""
    if not session_id:
        return True
    try:
        from openprogram.state.session_collab import (
            STEER_ELIGIBLE_ROLES,
            get_session_collab_store,
            has_initialized_collab_store,
        )

        if not has_initialized_collab_store():
            return True
        store = get_session_collab_store()
        principal_id = probe.get("steer_principal_id")
        fencing_token = probe.get("fencing_token")
        if isinstance(principal_id, str) and principal_id.strip():
            collab = store.get_collaborator(session_id, principal_id.strip())
            if collab is not None and collab["role"] not in STEER_ELIGIBLE_ROLES:
                _log.info("steer rejected for non-steering role %s on session %s", collab["role"], session_id)
                return False
        ok, reason = store.verify_steering_authorization(
            session_id,
            principal_id=str(principal_id).strip() if isinstance(principal_id, str) and principal_id.strip() else None,
            fencing_token=int(fencing_token) if fencing_token is not None and not isinstance(fencing_token, bool) else None,
        )
        if not ok:
            _log.info("steer rejected on session %s (%s)", session_id, reason)
            return False
        return True
    except Exception:
        _log.debug("steer lease check failed closed on session %s", session_id, exc_info=True)
        return False


def _instant_steer_enabled() -> bool:
    """``execution.instant_steer`` (default on): a steer preempts the response
    being generated instead of waiting for it to finish (Codex's
    ``instant_interrupt``). Read once per provider response."""
    try:
        from openprogram.state.user.config import read_config

        execution = read_config().get("execution", {})
        return not (isinstance(execution, dict) and execution.get("instant_steer") is False)
    except Exception:
        return True


def _steered_partial(partial: AssistantMessage, sent: dict[int, int] | None = None) -> AssistantMessage:
    """The part of a response a steer cut off that the history keeps.

    Calls the steer cut off were never dispatched, so they are dropped; only
    the text and thinking the user already saw remain. ``sent`` is how much
    of each block went on as deltas: a provider adds a delta to its partial
    before the loop reads the delta's event, so at a steer the partial can
    be ahead of the stream, and each block is cut back to what was sent
    (None: the response ended, all of it was). Mid-stream, providers
    hold blocks as plain dicts until the response finishes, and a dict call
    would otherwise slip past an ``isinstance`` check, be validated into a
    real call when the next request is built, and go out without a result
    (OpenAI: "No tool output found for function call ...").
    """
    message = partial.model_copy(deep=True)
    kept: list = []
    for index, block in enumerate(message.content):
        if isinstance(block, dict):
            if block.get("type") == "toolCall":
                continue
            # Streaming bookkeeping, not part of any content block.
            block = {key: value for key, value in block.items() if key not in ("index", "partial_json")}
            with contextlib.suppress(Exception):
                block = AssistantMessage.model_validate(
                    {**message.model_dump(exclude={"content"}), "content": [block]},
                ).content[0]
        elif getattr(block, "type", None) == "toolCall":
            continue
        kept.append(block if sent is None else _cut_to_sent(block, sent.get(index, 0)))
    message.content = kept
    return message


def _cut_to_sent(block: Any, length: int) -> Any:
    """A text or thinking block holding only its first ``length`` characters."""
    kind = block.get("type") if isinstance(block, dict) else getattr(block, "type", None)
    if kind not in ("text", "thinking"):
        return block
    value = block.get(kind) if isinstance(block, dict) else getattr(block, kind, None)
    if not isinstance(value, str) or len(value) <= length:
        return block
    if isinstance(block, dict):
        return {**block, kind: value[:length]}
    return block.model_copy(update={kind: value[:length]})


async def _cancel_response_stream(response_stream: Any, iterator: Any, *, cleanup_timeout: float | None = None) -> None:
    """Stop a discarded provider response before starting its recovery."""
    from openprogram.models.providers.streams.event_stream import close_stream
    await close_stream(response_stream, iterator, timeout=cleanup_timeout)


def _leave_response_stream(iterator: Any) -> None:
    """Close the reply's stream without waiting for it, once its last event is read.

    The wrapped generators close from the outside in, in one task. Left to
    the garbage collector they are closed one by one while the turn's loop
    shuts them all down, and the second close of one fails.
    """
    if getattr(iterator, "ag_frame", None) is not None and not iterator.ag_running:
        leave_unwinding(asyncio.ensure_future(iterator.aclose()))


def _note_tool_loaded(config: Any, messages: Any) -> None:
    """Announce the cache break a loaded tool makes when it enters the tools
    array: every load without a native form, and any load from a non-``tool_search``
    result (such as an ``autoload=True`` guide) even when a native form is active."""
    from openprogram.models.providers.settings.tool_search_spec import model_tool_search_form
    from openprogram.models.providers.shared.tool_loads import loaded_names

    from openprogram.runtime.agent.loop.message_context import RuntimeNote

    native = model_tool_search_form(getattr(config, "model", None)) is not None
    for message in reversed(list(messages or ())):
        if isinstance(message, RuntimeNote):
            continue
        if getattr(message, "role", None) != "toolResult":
            break
        if native and getattr(message, "tool_name", None) == "tool_search":
            continue
        if not getattr(message, "is_error", False) and loaded_names(getattr(message, "details", None)):
            try:
                from openprogram.models.usage.prefix_fingerprint import expect_break

                expect_break(getattr(config, "session_id", None), "tool_loaded")
            except Exception:
                _log.debug("tool_loaded break not announced", exc_info=True)
            return


async def _stream_assistant_response(
    context: AgentContext,
    config: AgentLoopConfig,
    cancel_event: asyncio.Event | None,
    ev_stream: EventStream[AgentEvent, list[AgentMessage]],
    stream_fn: StreamFn | None,
    structured_plan: Any | None = None,
    provider_snapshot: Any | None = None,
    output_attempt: int | None = None,
) -> AssistantMessage | _SteeredResponse:
    """
    Stream an assistant response from the LLM.
    Mirrors streamAssistantResponse() in TypeScript.

    Every credential picked for the call sticks to the conversation
    (``config.session_id``), so a rotating key pool keeps the vendor's
    prompt cache warm (``openprogram.models.auth.selection``).
    """
    from openprogram.models.auth.context import conversation_affinity

    with conversation_affinity(config.session_id):
        return await _stream_in_conversation(
            context, config, cancel_event, ev_stream, stream_fn,
            structured_plan, provider_snapshot, output_attempt,
        )


async def _prepare_llm_messages(
    context: AgentContext,
    config: AgentLoopConfig,
    cancel_event: asyncio.Event | None,
    structured_plan: Any | None,
) -> tuple[list, str | None]:
    """Transform history, convert to provider messages, and inject per-turn blocks."""
    messages = context.messages
    if config.transform_context:
        messages = await config.transform_context(messages, cancel_event)

    convert = config.convert_to_llm
    if inspect.iscoroutinefunction(convert):
        llm_messages = await convert(messages)
    else:
        result = convert(messages)
        llm_messages = await result if inspect.isawaitable(result) else result

    prefetch_block = context.memory_prefetch
    if prefetch_block is None and not getattr(config, "recall", True):
        prefetch_block = ""
    anchored = context._prefetch_anchor
    if prefetch_block is None and anchored is not None:
        prefetch_block = anchored[1]
    if prefetch_block is None:
        prefetch_block = ""
        latest_user_text = _latest_user_text(messages)
        from openprogram.state.memory.policy import current as _memory_policy_now
        from openprogram.state.standalone import is_standalone_run
        if is_standalone_run() and _memory_policy_now() is None:
            # A script's run recalls nothing from the profile owner's memory.
            latest_user_text = ""
        if latest_user_text:
            try:
                from openprogram.state.memory import get_backend
                prefetch_block = get_backend().search(latest_user_text)
            except Exception as exc:
                from openprogram.state.memory.policy import require_or_empty
                require_or_empty(exc)
                prefetch_block = ""

    from openprogram.state.memory.policy import allowed as _memory_allowed, current as _memory_policy
    if _memory_policy() is not None and not _memory_allowed():
        prefetch_block = ""
    if anchored is None:
        latest_text = _latest_user_text(llm_messages)
        if latest_text and getattr(config, "recall", True):
            from openprogram.runtime.agent.loop.bandit_hook import prefetch_promoted_playbooks
            from openprogram.runtime.agent.loop.memory_cache_hook import (
                prefetch_knowledge_graph_context,
                resolve_loop_scope,
            )

            scope = resolve_loop_scope(config)
            pb_ws = scope["workspace_id"]
            if not (_memory_policy() is not None and not _memory_allowed()):
                meta = getattr(config, "metadata", None) or {}
                if not (isinstance(meta, dict) and meta.get("kg_recall") is False):
                    kg_block = await asyncio.to_thread(
                        prefetch_knowledge_graph_context,
                        latest_text,
                        workspace_id=pb_ws,
                        user_id=scope["user_id"],
                        project_id=scope["project_id"],
                        agent_id=scope["agent_id"],
                    )
                    if kg_block:
                        prefetch_block = f"{prefetch_block}\n\n{kg_block}" if prefetch_block else kg_block
            pb_block = prefetch_promoted_playbooks(latest_text, workspace_id=pb_ws)
            if pb_block:
                prefetch_block = f"{prefetch_block}\n\n{pb_block}" if prefetch_block else pb_block
        anchored = context._prefetch_anchor = (latest_text, prefetch_block)
        if context.current_date is None:
            from openprogram.runtime.context.prompt_assembly.components import current_date_note
            context.current_date = current_date_note() if getattr(config, "dated", False) else ""

    from openprogram.runtime.context.session_dag.render import turn_block
    prefetch_block = turn_block(prefetch_block, context.run_note, context.current_date, context.turn_notes)
    sys_prompt = context.system_prompt or None
    if structured_plan is not None and structured_plan.mode == "prompt":
        from openprogram.models.providers.structured_output import build_prompt_fallback
        instruction = build_prompt_fallback(config.response_format)
        sys_prompt = f"{sys_prompt}\n\n{instruction}" if sys_prompt else instruction
    if prefetch_block:
        _inject_memory_prefetch(llm_messages, prefetch_block, anchored[0], context._prefetch_carrier)
    from openprogram.runtime.agent.loop import hooks as _loop_hooks
    _loop_hooks.observe_request(llm_messages)
    return llm_messages, sys_prompt


def _build_request_context(
    context: AgentContext,
    config: AgentLoopConfig,
    structured_plan: Any | None,
    llm_messages: list,
    sys_prompt: str | None,
) -> Context:
    """Resolve epoch/loaded tools, record replay snapshot, and build the provider Context."""
    from openprogram.models.providers.shared.tool_loads import loaded_records, loaded_tools
    from openprogram.runtime import program_host
    from openprogram.runtime.agent.loop import hooks as _loop_hooks, tool_epoch

    _known = history(llm_messages)
    _loaded = loaded_tools(_known)
    _program_host = program_host.host() if (context.tools or _loaded) else None
    if _program_host is not None:
        _program_host.note_request_loaded(_loaded)
    _submit = None
    if structured_plan is not None and structured_plan.mode == "tool":
        _submit = {
            "name": structured_plan.submit_tool_name,
            "description": "Submit the final response matching the required schema.",
            "parameters": structured_plan.provider_schema,
        }
    _epoch = tool_epoch.epoch_for(
        config.session_id,
        tool_epoch.epoch_key(config.model, llm_messages),
        context.tools or [],
        _submit,
    )
    if _program_host is not None:
        _provider_tools, _ = _program_host.split_tools_for_dispatch(
            [tool for tool in (context.tools or []) if tool.name not in _epoch.withheld],
            _loaded,
            loaded_records(_known),
        )
    else:
        _provider_tools = []
    _provider_tools = _loop_hooks.annotate_tools(_provider_tools, context.tools)
    _note_tool_loaded(config, llm_messages)
    if config.session_id and not str(config.session_id).startswith("op-"):
        from openprogram.runtime.agent.turns.request import get_turn_request

        _active_req = get_turn_request()
        _is_standalone_req = (
            getattr(_active_req, "agent_id", None) == "standalone"
            and getattr(_active_req, "source", None) == "python"
        )
        if not _is_standalone_req:
            try:
                from openprogram.runtime.context.prompt_assembly.tool_snapshot_node import record_tool_snapshot
                from openprogram.runtime.context.session_database import default_db

                record_tool_snapshot(default_db(), config.session_id, list(context.tools or []),
                                     epoch=_epoch.as_json())
            except Exception:
                _log.warning("tool snapshot not recorded for session %s", config.session_id, exc_info=True)
    if _epoch.submit is not None:
        _provider_tools = [*_provider_tools, Tool(**_epoch.submit)]
    if _known.where(needs_validation)[0]:
        return Context(system_prompt=sys_prompt, messages=llm_messages, tools=_provider_tools)
    # Validating reads every message of the conversation; these are validated.
    # The list is the request's own: the loop appends to its history.
    request = Context(system_prompt=sys_prompt, tools=_provider_tools)
    return request.model_copy(update={"messages": list(llm_messages)})


def _with_backups(backups: list, fallbacks: list) -> list:
    """Auto's backups, then the person's fallback models that are not among them."""
    known = {(model.provider, model.id) for model in backups}
    return [*backups, *(model for model in fallbacks if (model.provider, model.id) not in known)]


def _keep_answering(config: AgentLoopConfig, final_message: AssistantMessage, tried: list) -> None:
    """After a switch in a turn on Auto, its later requests start with the model that answered."""
    if not config.backup_models or not final_message.failover or final_message.stop_reason in ("error", "aborted"):
        return
    answered = (final_message.provider, final_message.model)
    config.answering_model = next((model for model in tried if (model.provider, model.id) == answered), None)


def _compatible_fallback_models(
    config: AgentLoopConfig,
    context: AgentContext,
    structured_plan: Any | None,
    raw_fallbacks: list,
    resolve_snapshot: Any,
    dispatch_snapshots: dict[int, Any],
) -> list:
    """Filter fallback models by provider availability and structured-output parity."""
    from openprogram.models.providers.structured_output import negotiate_structured_output

    chosen = []
    for fallback in raw_fallbacks:
        fallback_snapshot = resolve_snapshot(fallback)
        if fallback_snapshot.provider is None:
            continue
        if structured_plan is not None:
            try:
                fallback_plan = negotiate_structured_output(
                    fallback,
                    fallback_snapshot.structured_output,
                    config.response_format,
                    list(context.tools or []),
                    tool_choice=config.tool_choice,
                    parallel_tool_calls=config.parallel_tool_calls,
                )
            except Exception:
                continue
            if (
                fallback_plan.mode != structured_plan.mode
                or fallback_plan.provider_schema != structured_plan.provider_schema
            ):
                continue
        chosen.append(fallback)
        dispatch_snapshots[id(fallback)] = fallback_snapshot
    return chosen


def _build_stream_dispatch(
    context: AgentContext,
    config: AgentLoopConfig,
    stream_fn: StreamFn | None,
    structured_plan: Any | None,
    provider_snapshot: Any | None,
) -> tuple[Any, list, dict[int, Any], bool]:
    """Resolve stream callable, snapshot dispatch table, failover chain, and redaction."""
    from openprogram.models.providers.catalog.api_registry import resolve_api_provider_snapshot
    from openprogram.models.providers.request_hygiene.redaction import (
        redacting_stream_fn,
        redaction_enabled,
    )

    if provider_snapshot is None:
        provider_snapshot = resolve_api_provider_snapshot(config.model)
    dispatch_snapshots = {id(config.model): provider_snapshot}
    dispatch_models = [config.model]
    fn = stream_fn

    if fn is None:
        from openprogram.models.providers.settings.fast import resolve_service_tier
        from openprogram.models.providers.streaming.stream import stream_simple_with_provider

        async def snapshot_stream(candidate, candidate_context, candidate_options):
            snapshot = dispatch_snapshots.get(id(candidate))
            if candidate is not config.model:
                # What the person set, as this model has it: the options were resolved for ``config.model``.
                update = {
                    "max_tokens": config.max_tokens,
                    "reasoning": _reasoning_for(candidate, config.reasoning),
                    "service_tier": resolve_service_tier(candidate, config.service_tier),
                }
                if (
                    getattr(candidate_options, "web_search", None)
                    and not getattr(snapshot, "supports_web_search", False)
                ):
                    update["web_search"] = None
                candidate_options = candidate_options.model_copy(update=update)
                candidate_context = await context._request_compactor.prepare(
                    candidate_context, candidate, candidate_options, get_api_key=config.get_api_key)
            provider = snapshot.provider if snapshot is not None else None
            async with contextlib.aclosing(stream_simple_with_provider(
                provider, candidate, candidate_context, candidate_options,
                get_api_key=config.get_api_key,
            )) as events:
                async for event in events:
                    yield event

        fn = snapshot_stream
        try:
            import os as _os
            from openprogram.models.providers.failures.failover import (
                another_pick_helps,
                failover_stream_fn,
                resolve_fallback_models,
                should_failover,
            )

            fallbacks = _compatible_fallback_models(
                config, context, structured_plan,
                [] if config.only_this_model
                else _with_backups(config.backup_models, resolve_fallback_models(config.model)),
                resolve_api_provider_snapshot,
                dispatch_snapshots,
            )
            dispatch_models.extend(fallbacks)
            if fallbacks:
                fn = failover_stream_fn(
                    fn, fallbacks, switches=another_pick_helps if config.backup_models else should_failover,
                    start=next((model for model in fallbacks if model is config.answering_model), None))
                if _os.environ.get("OPENPROGRAM_DEBUG_PROVIDER", "").strip().lower() in ("1", "true", "yes"):
                    _log.info(
                        "provider failover candidates=%s",
                        ",".join(f"{getattr(item, 'provider', '?')}/{getattr(item, 'id', '?')}" for item in fallbacks),
                    )
        except Exception as exc:
            import os as _os
            if _os.environ.get("OPENPROGRAM_DEBUG_PROVIDER", "").strip().lower() in ("1", "true", "yes"):
                _log.info("provider failover setup failed: %s: %s", type(exc).__name__, exc)

    provider_supports_idempotency_key = bool(
        dispatch_models
        and all(
            snapshot is not None and snapshot.supports_idempotency_key
            for snapshot in (dispatch_snapshots.get(id(candidate)) for candidate in dispatch_models)
        )
    )
    assert fn is not None
    if stream_fn is not None and redaction_enabled():
        # The provider path of the other branch redacts by itself (stream.py).
        fn = redacting_stream_fn(fn)
    return fn, dispatch_models, dispatch_snapshots, provider_supports_idempotency_key


def _reasoning_for(model: Any, effort: str | None) -> str | None:
    """The effort the person set, as ``model`` takes it."""
    from openprogram.models.providers.settings.thinking_spec import normalize_reasoning_level, off_wire_value
    if effort not in ("off", "none"):
        return normalize_reasoning_level(model, effort)
    if getattr(model, "reasoning", False) and off_wire_value(
            model.provider, model.id, getattr(model, "api", None)) is not None:
        return "off"
    return None


async def _build_stream_options(
    config: AgentLoopConfig,
    cancel_event: asyncio.Event | None,
    stream_fn: StreamFn | None,
    structured_plan: Any | None,
    provider_supports_idempotency_key: bool,
):
    """Resolve credentials, structured output schema, reasoning level, and SimpleStreamOptions."""
    from openprogram.models.providers import SimpleStreamOptions

    resolved_api_key = config.api_key
    if stream_fn is not None and config.get_api_key:
        key_result = config.get_api_key(config.model.provider)
        if inspect.isawaitable(key_result):
            key_result = await key_result
        resolved_api_key = key_result or resolved_api_key

    provider_response_format = None
    if structured_plan is not None and structured_plan.mode == "native":
        provider_response_format = replace(
            config.response_format, schema=structured_plan.provider_schema,
        )

    return SimpleStreamOptions(
        reasoning=_reasoning_for(config.model, config.reasoning),
        thinking_budgets=config.thinking_budgets,
        temperature=config.temperature,
        max_tokens=config.max_tokens,
        signal=cancel_event,
        api_key=resolved_api_key,
        transport=config.transport,
        cache_retention=config.cache_retention,
        session_id=config.session_id,
        on_payload=config.on_payload,
        headers=config.headers,
        max_retry_delay_ms=config.max_retry_delay_ms,
        metadata=config.metadata,
        service_tier=config.service_tier,
        tool_choice=config.tool_choice,
        parallel_tool_calls=(
            False
            if structured_plan is not None and structured_plan.mode == "tool"
            else config.parallel_tool_calls
        ),
        web_search=config.web_search,
        response_format=provider_response_format,
        supports_idempotency_key=provider_supports_idempotency_key,
    )


async def _emit_safe_point_before(
    config: AgentLoopConfig,
    context: AgentContext,
    stream_opts: Any,
    dispatch_models: list,
    dispatch_snapshots: dict[int, Any],
    provider_supports_idempotency_key: bool,
) -> None:
    """Invoke ``provider.before`` durable safe point and stamp idempotency key."""
    if config.safe_point_hook is None:
        return
    from openprogram.runtime.agent.engine_link import runtime_contract_snapshot

    resolved_snapshot = context.runtime_contract
    if resolved_snapshot is None:
        resolved_snapshot = runtime_contract_snapshot(
            model=config.model,
            system_prompt=context.system_prompt,
            tools=context.tools,
            request=None,
            structured_output=config.response_format,
        )
    provider_payload = {
        "resolved_snapshot": resolved_snapshot,
        "supports_idempotency_key": provider_supports_idempotency_key,
        "dispatch_candidates": [
            {
                "api": getattr(candidate, "api", None),
                "provider": getattr(candidate, "provider", None),
                "model": getattr(candidate, "id", None),
                "supports_idempotency_key": bool(
                    snapshot is not None and snapshot.supports_idempotency_key
                ),
            }
            for candidate in dispatch_models
            for snapshot in (dispatch_snapshots.get(id(candidate)),)
        ],
    }
    if await config.safe_point_hook("provider.before", provider_payload):
        raise _SafePointStop()
    if provider_payload.get("supports_idempotency_key") is True:
        stream_opts.idempotency_key = provider_payload.get("idempotency_key")
    else:
        stream_opts.idempotency_key = None


class _SteerWake(asyncio.Event):
    """The wake-up of one response's readers. They wait on one future until it
    is set, not on a task of their own for every streamed event."""

    def __init__(self) -> None:
        super().__init__()
        self._fired: asyncio.Future[None] | None = None

    def set(self) -> None:
        super().set()
        if self._fired is not None and not self._fired.done():
            self._fired.set_result(None)

    def fired(self) -> asyncio.Future[None]:
        """Done once the event is set; the same future until then."""
        if self._fired is None or (self._fired.done() and not self.is_set()):
            self._fired = asyncio.get_running_loop().create_future()
            if self.is_set():
                self._fired.set_result(None)
        return self._fired


async def _poll_steerable_event(
    response_stream: Any,
    iterator: Any,
    config: AgentLoopConfig,
    timeout: float | None,
    next_steer_check: float,
    *,
    steer_wake: _SteerWake | None = None,
) -> tuple[bool, Any, float, bool]:
    """Wait for the next stream event while polling ``provider.poll`` on wakeup or backstop."""
    read = Read(iterator.__anext__())
    next_event = read.task
    deadline = time.monotonic() + timeout if timeout is not None else None
    poll_interval = 2.0 if steer_wake is not None else 0.1
    interrupt = False
    stopped = False
    reader_left = False
    event = None
    try:
        while True:
            now = time.monotonic()
            woke = steer_wake is not None and steer_wake.is_set()
            if woke:
                steer_wake.clear()
            if woke or now >= next_steer_check:
                probe: dict = {}
                await config.safe_point_hook("provider.poll", probe)
                next_steer_check = time.monotonic() + poll_interval
                if probe.get("steer_pending") and _steer_authorized_by_lease(config.session_id, probe):
                    interrupt = True
                    break
            if deadline is not None and now >= deadline:
                raise asyncio.TimeoutError()
            wait = max(0.0, next_steer_check - now)
            if deadline is not None:
                wait = min(wait, max(0.0, deadline - now))
            if await read.wait(wait, other=steer_wake.fired() if steer_wake is not None else None):
                event = next_event.result()
                break
    except (asyncio.CancelledError, ExecInterrupt):
        stopped = True
        raise
    finally:
        if not next_event.done():
            next_event.cancel()
            if stopped:
                reader_left = True
                leave_unwinding(next_event)
            else:
                ready, _ = await asyncio.wait({next_event}, timeout=0.5)
                if not ready:
                    reader_left = True
                    leave_unwinding(next_event)
                    raise RuntimeError("Provider did not stop after stream interruption")
        if next_event.done() and not next_event.cancelled():
            next_event.exception()

    if interrupt:
        cleanup = asyncio.create_task(_cancel_response_stream(response_stream, iterator))
        try:
            closed, _ = await asyncio.wait({cleanup}, timeout=0.5)
            if not closed:
                raise RuntimeError("Provider cleanup did not finish after steering")
            cleanup.result()
        finally:
            if not cleanup.done():
                cleanup.cancel()
            leave_unwinding(cleanup)
        return True, None, next_steer_check, reader_left
    return False, event, next_steer_check, reader_left


def _has_steered_partial(message: AssistantMessage) -> bool:
    """Whether a steer-cut partial holds any content worth keeping in context."""
    for block in message.content:
        if isinstance(block, TextContent):
            if block.text:
                return True
        elif isinstance(block, ThinkingContent):
            if block.thinking:
                return True
        elif isinstance(block, dict):
            kind = block.get("type")
            if kind == "text" and block.get("text"):
                return True
            if kind == "thinking" and block.get("thinking"):
                return True
            if kind not in ("text", "thinking"):
                return True
        else:
            return True
    return False


def _handle_steer_interrupt(
    context: AgentContext,
    config: AgentLoopConfig,
    ev_stream: EventStream[AgentEvent, list[AgentMessage]],
    response: Any,
    partial_message: AssistantMessage | None,
    sent: dict[int, int],
    added_partial: bool,
) -> _SteeredResponse:
    """Persist and emit the truncated assistant partial when a steer interrupts streaming."""
    message = (
        _steered_partial(partial_message, sent)
        if partial_message is not None
        else AssistantMessage(
            content=[], api=config.model.api, provider=config.model.provider, model=config.model.id,
            timestamp=int(time.time() * 1000),
        )
    )
    message.stop_reason = "aborted"
    if _has_steered_partial(message):
        if added_partial:
            context.messages[-1] = message
        else:
            context.messages.append(message)
            ev_stream.push(AgentEventMessageStart(message=message))
    else:
        if added_partial:
            context.messages.pop()
        else:
            ev_stream.push(AgentEventMessageStart(message=message))
    ev_stream.push(AgentEventMessageEnd(message=message))
    response.status = "completed"
    return _SteeredResponse(message)


def _handle_terminal_event(
    event: Any,
    *,
    context: AgentContext,
    config: AgentLoopConfig,
    ev_stream: EventStream[AgentEvent, list[AgentMessage]],
    llm_context: Context,
    stream_opts: Any,
    response: Any,
    receipt: Any,
    request_input_estimate: int,
    structured_plan: Any | None,
    partial_message: AssistantMessage | None,
    added_partial: bool,
    anchor: Any,
) -> AssistantMessage:
    """Finalize message recovery, usage accounting, event emission, and fork-anchor recording."""
    response.status = "completed" if event.type == "done" else (
        "cancelled" if event.error.stop_reason == "aborted" else "failed"
    )
    final_message = event.message if event.type == "done" else event.error
    if event.type == "done" and structured_plan is None:
        if final_message.stop_reason == "length":
            final_message = _steered_partial(final_message)
        else:
            recover_text_tool_calls(final_message, llm_context.tools)
    if final_message.usage.tokens_reported:
        final_message.usage.request_input_estimate = request_input_estimate
        if final_message.model == config.model.id and final_message.provider == config.model.provider:
            context._request_compactor.note_reply(config.model, final_message, request_input_estimate)
    if receipt is not None:
        receipt.update(stop_reason=final_message.stop_reason, usage=_durable_message(final_message.usage))
    if structured_plan is not None:
        from openprogram.runtime.events.turn_performance import structured_terminal
        structured_terminal(final_message)
        if partial_message is None:
            ev_stream.push(AgentEventMessageStart(message=final_message))
        return final_message
    if added_partial:
        context.messages[-1] = final_message
    else:
        context.messages.append(final_message)
        ev_stream.push(AgentEventMessageStart(message=final_message))
    ev_stream.push(AgentEventMessageEnd(message=final_message))
    if (
        anchor
        and event.type == "done"
        and final_message.model == config.model.id
        and final_message.provider == config.model.provider
        and final_message.stop_reason not in ("error", "aborted")
        and not any(getattr(b, "type", None) in ("toolCall", "tool_use") for b in (final_message.content or ()))
    ):
        from openprogram.runtime.context.compaction.fork import remember_request
        remember_request(
            config.session_id,
            anchor,
            config.model,
            llm_context.model_copy(update={"messages": [*llm_context.messages, final_message]}),
            options=stream_opts,
            branch_id=getattr(config.compact_turn, "branch_id", None),
            ended=True,
        )
    return final_message


_WRITER_PREPARING_TOOLS = frozenset({"write", "edit", "apply_patch"})
_HIDDEN_PREPARING_TOOLS = frozenset({
    "task_start",
    "task_step",
    "task_list",
    "__openprogram_submit_json",
})
_TOOL_PREPARING_DELTA_INTERVAL_S = 0.28
_TOOL_PREPARING_HEAD_CAP = 2048
_COMPACT_INPUT_KEYS = frozenset({
    "path", "file_path", "filename", "file", "notebook_path",
    "command", "cmd", "pattern", "query", "regex", "glob", "symbol",
    "url", "q", "action", "select", "call", "channel", "to", "app",
    "name", "program", "skill", "label", "section", "target", "epoch_id",
    "description", "ids", "wait_all", "reason", "question", "prompt",
    "title", "task",
})
_TARGET_HINT_KEYS = (
    "file_path", "path", "filename", "file", "notebook_path",
    "command", "cmd", "pattern", "query", "regex", "glob", "symbol",
    "url", "q", "select", "label", "section", "target", "channel",
    "to", "app", "name", "program", "skill", "description", "title", "task",
)
_PARTIAL_CALL_RE = re.compile(r'"call"\s*:\s*"((?:[^"\\]|\\.)*)"')
_PARTIAL_TARGET_RE = re.compile(
    r'"(?P<key>file_path|path|filename|file|notebook_path|command|cmd|pattern|query|regex|glob|symbol|url|select|label|section|target|channel|to|app|name|program|skill|description|title|task)"\s*:\s*"(?P<val>(?:[^"\\]|\\.)*)"'
)
_PATCH_FILE_RE = re.compile(r"\*\*\*\s+(?:Add|Update|Delete)\s+File:\s+([^\r\n\\\"]+)")


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _decode_json_fragment(raw: str) -> str:
    try:
        decoded = json.loads(f'"{raw}"')
        if isinstance(decoded, str):
            return decoded
    except ValueError:
        pass
    return raw


def _first_line_bounded(value: str, limit: int = 200) -> str:
    text = value.strip()
    if not text:
        return ""
    first = text.splitlines()[0].strip() if "\n" in text else text
    return first[:limit] if len(first) > limit else first


def _compact_args_dict(args: Mapping[str, Any], *, depth: int = 0) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in args.items():
        if key == "arguments" and depth == 0 and isinstance(val, Mapping):
            nested = _compact_args_dict(val, depth=1)
            if nested:
                out[key] = nested
            continue
        if key not in _COMPACT_INPUT_KEYS:
            continue
        if isinstance(val, str):
            trimmed = _first_line_bounded(val, 200)
            if trimmed:
                out[key] = trimmed
        elif isinstance(val, (int, float, bool)):
            out[key] = val
        elif isinstance(val, list):
            items = [
                _first_line_bounded(str(item), 60)
                for item in val[:8]
                if isinstance(item, (str, int, float)) and str(item).strip()
            ]
            if items:
                out[key] = items
    return out


def _extract_target_hint(tool_name: str, args: Any) -> str | None:
    if not isinstance(args, Mapping):
        return None
    if tool_name == "tool_search" and isinstance(args.get("call"), str) and args["call"].strip():
        nested = args.get("arguments")
        if isinstance(nested, Mapping):
            nested_hint = _extract_target_hint(args["call"].strip(), nested)
            if nested_hint:
                return nested_hint
    if tool_name == "apply_patch":
        patch = args.get("patch") or args.get("input")
        if isinstance(patch, str):
            match = _PATCH_FILE_RE.search(patch)
            if match:
                return _first_line_bounded(match.group(1), 200) or None
    for key in _TARGET_HINT_KEYS:
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return _first_line_bounded(val, 200) or None
    return None


def _compact_preparing_input(tool_name: str, args: Any) -> str | None:
    if not isinstance(args, Mapping) or not args:
        return None
    compact = _compact_args_dict(args)
    if tool_name == "apply_patch" and "path" not in compact:
        hint = _extract_target_hint(tool_name, args)
        if hint:
            compact["path"] = hint
    if not compact:
        return None
    try:
        return json.dumps(compact, ensure_ascii=False)
    except (TypeError, ValueError):
        return None


def _effective_tool_name(tool_name: str, args: Any) -> str:
    if tool_name == "tool_search" and isinstance(args, Mapping):
        call = args.get("call")
        if isinstance(call, str) and call.strip():
            return call.strip()
    return tool_name


def _writer_metrics(tool_name: str, args: Any) -> tuple[int | None, int | None]:
    eff = _effective_tool_name(tool_name, args)
    if eff not in _WRITER_PREPARING_TOOLS or not isinstance(args, Mapping):
        return None, None
    target_args = args.get("arguments") if tool_name == "tool_search" and isinstance(args.get("arguments"), Mapping) else args
    if not isinstance(target_args, Mapping):
        return None, None
    body: str | None = None
    if eff == "write" and isinstance(target_args.get("content"), str):
        body = target_args["content"]
    elif eff == "edit" and isinstance(target_args.get("new_string"), str):
        body = target_args["new_string"]
    elif eff == "apply_patch":
        raw = target_args.get("patch") or target_args.get("input")
        if isinstance(raw, str):
            body = raw
    if not body:
        return None, None
    byte_count = len(body.encode("utf-8"))
    line_count = body.count("\n") + (0 if body.endswith("\n") else 1)
    return byte_count, line_count


def _tool_block_at(inner: Any) -> Any:
    tool_call = getattr(inner, "tool_call", None)
    if tool_call is not None:
        return tool_call
    partial = getattr(inner, "partial", None)
    content = getattr(partial, "content", None)
    idx = getattr(inner, "content_index", None)
    if isinstance(idx, int) and isinstance(content, list) and 0 <= idx < len(content):
        return content[idx]
    return None


def _message_has_tool_calls(message: Any) -> bool:
    for block in getattr(message, "content", None) or ():
        if _field(block, "type") in ("toolCall", "tool_use"):
            return True
    return False


@dataclass
class _PreparingEntry:
    call_id: str
    content_index: int
    tool_name: str
    proxied_tool: str | None = None
    phase: str = "preparing"
    bytes: int = 0
    lines: int = 0
    target_key: str | None = None
    target_hint: str | None = None
    head_buf: str = ""
    last_emit: float = 0.0
    last_emitted_bytes: int = 0
    last_emitted_target: str | None = None
    last_emitted_proxied: str | None = None


class ToolPreparingTracker:
    """Track mid-generation tool-call deltas and emit throttled ephemeral ``tool_preparing`` dicts.

    Never writes to SQLite or mutates durable blocks; reconciles on
    ``tool_execution_start`` and clears cleanly on retry, abort, or turn end.
    """

    def __init__(
        self,
        *,
        throttle_s: float = _TOOL_PREPARING_DELTA_INTERVAL_S,
        clock: Callable[[], float] = time.monotonic,
        hidden_tools: frozenset[str] = frozenset(),
    ) -> None:
        self._throttle_s = max(0.0, float(throttle_s))
        self._clock = clock
        self._hidden_tools = hidden_tools
        self._by_index: dict[int, _PreparingEntry] = {}
        self._by_id: dict[str, _PreparingEntry] = {}
        self._suppressed_ids: set[str] = set()

    @property
    def active_ids(self) -> tuple[str, ...]:
        return tuple(self._by_id.keys())

    def _is_hidden(self, tool_name: str, proxied: str | None = None) -> bool:
        if not tool_name or tool_name in _HIDDEN_PREPARING_TOOLS or tool_name in self._hidden_tools:
            return True
        return bool(proxied and (proxied in _HIDDEN_PREPARING_TOOLS or proxied in self._hidden_tools))

    def _partial_input_json(self, entry: _PreparingEntry) -> str | None:
        if entry.tool_name == "tool_search" and entry.proxied_tool:
            nested: dict[str, Any] = {}
            if entry.target_hint:
                key = entry.target_key or "path"
                nested[key] = entry.target_hint
            payload: dict[str, Any] = {"call": entry.proxied_tool}
            if nested:
                payload["arguments"] = nested
            return json.dumps(payload, ensure_ascii=False)
        if entry.target_hint:
            key = entry.target_key or "path"
            return json.dumps({key: entry.target_hint}, ensure_ascii=False)
        return None

    def _build_event(
        self,
        entry: _PreparingEntry,
        *,
        input_json: str | None = None,
        byte_count: int | None = None,
        line_count: int | None = None,
    ) -> dict[str, Any]:
        event: dict[str, Any] = {
            "type": "tool_preparing",
            "tool_call_id": entry.call_id,
            "tool": entry.tool_name,
            "phase": entry.phase,
        }
        if entry.target_hint:
            event["target_hint"] = entry.target_hint
        effective_input = input_json if input_json is not None else self._partial_input_json(entry)
        if effective_input:
            event["input"] = effective_input
        eff_tool = entry.proxied_tool or entry.tool_name
        if eff_tool in _WRITER_PREPARING_TOOLS:
            out_bytes = byte_count if byte_count is not None else entry.bytes
            out_lines = line_count if line_count is not None else entry.lines
            if out_bytes > 0:
                event["bytes"] = out_bytes
            if out_lines > 0:
                event["lines"] = out_lines
        return event

    def _start_entry(self, inner: Any) -> _PreparingEntry | None:
        block = _tool_block_at(inner)
        if block is None:
            return None
        tool_name = str(_field(block, "name") or "").strip()
        if not tool_name:
            return None
        idx = getattr(inner, "content_index", -1)
        idx = idx if isinstance(idx, int) else -1
        call_id = str(_field(block, "id") or "").strip() or (f"idx:{idx}" if idx >= 0 else "")
        if not call_id or call_id in self._suppressed_ids:
            return None
        args = _field(block, "arguments")
        proxied = _effective_tool_name(tool_name, args)
        proxied_tool = proxied if proxied != tool_name else None
        if self._is_hidden(tool_name, proxied_tool):
            self._suppressed_ids.add(call_id)
            return None
        entry = self._by_id.get(call_id)
        if entry is None:
            entry = _PreparingEntry(
                call_id=call_id,
                content_index=idx,
                tool_name=tool_name,
                proxied_tool=proxied_tool,
            )
            self._by_id[call_id] = entry
        else:
            entry.tool_name = tool_name
            if proxied_tool:
                entry.proxied_tool = proxied_tool
            if idx >= 0:
                entry.content_index = idx
        if idx >= 0:
            self._by_index[idx] = entry
        hint = _extract_target_hint(tool_name, args)
        if hint:
            entry.target_hint = hint
        return entry

    def _scan_partial_head(self, entry: _PreparingEntry) -> None:
        buf = entry.head_buf
        if not buf:
            return
        if entry.tool_name == "tool_search" and not entry.proxied_tool:
            match_call = _PARTIAL_CALL_RE.search(buf)
            if match_call:
                decoded = _decode_json_fragment(match_call.group(1)).strip()
                if decoded and decoded != "tool_search":
                    entry.proxied_tool = decoded
        if not entry.target_hint:
            eff = entry.proxied_tool or entry.tool_name
            if eff == "apply_patch":
                patch_match = _PATCH_FILE_RE.search(buf)
                if patch_match:
                    entry.target_key = "path"
                    entry.target_hint = _first_line_bounded(_decode_json_fragment(patch_match.group(1)), 200) or None
            if not entry.target_hint:
                match_target = _PARTIAL_TARGET_RE.search(buf)
                if match_target:
                    decoded_val = _first_line_bounded(_decode_json_fragment(match_target.group("val")), 200)
                    if decoded_val:
                        entry.target_key = match_target.group("key")
                        entry.target_hint = decoded_val

    def on_message_update(self, inner: Any) -> dict[str, Any] | None:
        inner_type = getattr(inner, "type", None)
        if inner_type == "toolcall_start":
            entry = self._start_entry(inner)
            if entry is None:
                return None
            block = _tool_block_at(inner)
            args = _field(block, "arguments")
            compact_input = _compact_preparing_input(entry.tool_name, args)
            entry.phase = "preparing"
            entry.last_emit = self._clock()
            entry.last_emitted_target = entry.target_hint
            entry.last_emitted_proxied = entry.proxied_tool
            return self._build_event(entry, input_json=compact_input)

        if inner_type == "toolcall_delta":
            idx = getattr(inner, "content_index", None)
            entry = self._by_index.get(idx) if isinstance(idx, int) else None
            if entry is None:
                entry = self._start_entry(inner)
            if entry is None:
                return None
            delta = getattr(inner, "delta", "") or ""
            if not isinstance(delta, str) or not delta:
                return None
            entry.bytes += len(delta.encode("utf-8"))
            entry.lines += delta.count("\\n") + delta.count("\n")
            if len(entry.head_buf) < _TOOL_PREPARING_HEAD_CAP:
                remaining = _TOOL_PREPARING_HEAD_CAP - len(entry.head_buf)
                entry.head_buf += delta[:remaining]
                self._scan_partial_head(entry)
            if self._is_hidden(entry.tool_name, entry.proxied_tool):
                self._suppressed_ids.add(entry.call_id)
                return self._clear_call(entry.call_id)
            eff = entry.proxied_tool or entry.tool_name
            now = self._clock()
            target_changed = bool(entry.target_hint and entry.target_hint != entry.last_emitted_target)
            proxied_changed = bool(entry.proxied_tool and entry.proxied_tool != entry.last_emitted_proxied)
            writer_due = (
                eff in _WRITER_PREPARING_TOOLS
                and entry.bytes > entry.last_emitted_bytes
                and (now - entry.last_emit) >= self._throttle_s
            )
            if not (target_changed or proxied_changed or writer_due):
                return None
            entry.last_emit = now
            entry.last_emitted_bytes = entry.bytes
            entry.last_emitted_target = entry.target_hint
            entry.last_emitted_proxied = entry.proxied_tool
            return self._build_event(entry)

        if inner_type == "toolcall_end":
            block = _tool_block_at(inner)
            if block is None:
                return None
            tool_name = str(_field(block, "name") or "").strip()
            idx = getattr(inner, "content_index", -1)
            idx = idx if isinstance(idx, int) else -1
            call_id = str(_field(block, "id") or "").strip() or (f"idx:{idx}" if idx >= 0 else "")
            args = _field(block, "arguments")
            proxied = _effective_tool_name(tool_name, args)
            proxied_tool = proxied if proxied != tool_name else None
            if self._is_hidden(tool_name, proxied_tool):
                if call_id:
                    self._suppressed_ids.add(call_id)
                    return self._clear_call(call_id)
                return None
            entry = self._start_entry(inner)
            if entry is None:
                return None
            entry.phase = "ready"
            hint = _extract_target_hint(entry.tool_name, args)
            if hint:
                entry.target_hint = hint
            compact_input = _compact_preparing_input(entry.tool_name, args)
            byte_count, line_count = _writer_metrics(entry.tool_name, args)
            entry.last_emit = self._clock()
            entry.last_emitted_target = entry.target_hint
            entry.last_emitted_proxied = entry.proxied_tool
            if byte_count is not None:
                entry.last_emitted_bytes = byte_count
            return self._build_event(
                entry,
                input_json=compact_input,
                byte_count=byte_count,
                line_count=line_count,
            )

        if (inner_type == "retry" and getattr(inner, "restart", False)) or inner_type in ("structured_output_retry", "error"):
            return self.clear()

        if inner_type == "done":
            return self.on_message_end(getattr(inner, "message", None))

        return None

    def on_tool_preparing_event(self, ev: Any) -> dict[str, Any] | None:
        phase = str(getattr(ev, "phase", "") or "preparing")
        call_id = str(getattr(ev, "tool_call_id", "") or "").strip()
        if phase == "clear":
            if call_id:
                return self._clear_call(call_id)
            return self.clear()
        tool_name = str(getattr(ev, "tool_name", "") or "").strip()
        args = getattr(ev, "args", None)
        proxied = _effective_tool_name(tool_name, args)
        proxied_tool = proxied if proxied != tool_name else None
        if not call_id:
            return None
        if call_id in self._suppressed_ids or self._is_hidden(tool_name, proxied_tool):
            self._suppressed_ids.add(call_id)
            return self._clear_call(call_id)
        entry = self._by_id.get(call_id)
        if entry is None:
            entry = _PreparingEntry(
                call_id=call_id,
                content_index=-1,
                tool_name=tool_name,
                proxied_tool=proxied_tool,
            )
            self._by_id[call_id] = entry
        else:
            entry.tool_name = tool_name
            if proxied_tool:
                entry.proxied_tool = proxied_tool
        entry.phase = phase
        hint = getattr(ev, "target_hint", None) or _extract_target_hint(tool_name, args)
        if hint:
            entry.target_hint = hint
        compact_input = _compact_preparing_input(tool_name, args)
        entry.last_emit = self._clock()
        return self._build_event(
            entry,
            input_json=compact_input,
            byte_count=getattr(ev, "bytes", None),
            line_count=getattr(ev, "lines", None),
        )

    def _clear_call(self, call_id: str) -> dict[str, Any] | None:
        if not call_id or not self.on_tool_execution_start(call_id):
            return None
        return {
            "type": "tool_preparing",
            "tool_call_id": call_id,
            "tool": "",
            "phase": "clear",
        }

    def on_tool_execution_start(self, call_id: str) -> bool:
        if not call_id:
            return False
        entry = self._by_id.pop(call_id, None)
        if entry is not None and entry.content_index >= 0:
            if self._by_index.get(entry.content_index) is entry:
                self._by_index.pop(entry.content_index, None)
        return entry is not None

    def on_message_end(self, message: Any) -> dict[str, Any] | None:
        if not self._by_id:
            return None
        stop_reason = getattr(message, "stop_reason", None)
        if stop_reason in ("aborted", "error", "length") or not _message_has_tool_calls(message):
            return self.clear()
        return None

    def clear(self) -> dict[str, Any] | None:
        had_active = bool(self._by_id or self._by_index)
        self._by_id.clear()
        self._by_index.clear()
        self._suppressed_ids.clear()
        if not had_active:
            return None
        return {
            "type": "tool_preparing",
            "tool_call_id": "",
            "tool": "",
            "phase": "clear",
        }


def tool_preparing_event_from_update(inner: Any) -> dict[str, Any] | None:
    """Stateless conversion for ``toolcall_start`` / ``toolcall_end`` when no tracker is supplied."""
    inner_type = getattr(inner, "type", None)
    if inner_type not in ("toolcall_start", "toolcall_end"):
        return None
    return ToolPreparingTracker().on_message_update(inner)


def tool_preparing_event(ev: Any) -> dict[str, Any] | None:
    """Stateless conversion for ``AgentEventToolPreparing`` when no tracker is supplied."""
    phase = str(getattr(ev, "phase", "") or "preparing")
    call_id = str(getattr(ev, "tool_call_id", "") or "").strip()
    if phase == "clear":
        return {"type": "tool_preparing", "tool_call_id": call_id, "tool": "", "phase": "clear"}
    return ToolPreparingTracker().on_tool_preparing_event(ev)


_REPETITION_RESET_EVENTS = frozenset({
    "text_start",
    "thinking_start",
    "thinking_delta",
    "thinking_end",
    "toolcall_start",
    "toolcall_delta",
    "toolcall_end",
    "servertool_start",
    "servertool_end",
})
_DELTA_STREAM_EVENTS = (
    "text_start", "text_delta", "text_end",
    "thinking_start", "thinking_delta", "thinking_end",
    "toolcall_start", "toolcall_delta", "toolcall_end",
    "servertool_start", "servertool_end",
)


async def _stream_in_conversation(
    context: AgentContext,
    config: AgentLoopConfig,
    cancel_event: asyncio.Event | None,
    ev_stream: EventStream[AgentEvent, list[AgentMessage]],
    stream_fn: StreamFn | None,
    structured_plan: Any | None,
    provider_snapshot: Any | None,
    output_attempt: int | None,
) -> AssistantMessage | _SteeredResponse:
    llm_messages, sys_prompt = await _prepare_llm_messages(context, config, cancel_event, structured_plan)
    stale_spec = getattr(context, "_speculative_read_pool", None)
    if stale_spec is not None:
        context._speculative_read_pool = None
        await stale_spec.cancel_all()
    speculative_pool: Any | None = None
    handoff_speculative = False
    if structured_plan is None and context.tools:
        from openprogram.runtime.agent.loop.tool_dispatch import SpeculativeReadPool

        if SpeculativeReadPool.is_enabled():
            def _on_speculative_start(call_id: str, tool_name: str, args: Any) -> None:
                ev_stream.push(AgentEventToolPreparing(
                    tool_call_id=call_id,
                    tool_name=tool_name,
                    phase="speculative_running",
                    args=args,
                ))

            speculative_pool = SpeculativeReadPool(
                context.tools, cancel_event=cancel_event, raise_if_stopped=config.raise_if_stopped,
                context_window=getattr(config.model, "context_window", None),
                tool_output_weight=getattr(config.model, "tool_output_weight", None),
                history=context.messages,
                on_speculative_start=_on_speculative_start)
    llm_context = _build_request_context(context, config, structured_plan, llm_messages, sys_prompt)
    _bandit_dec = None
    if stream_fn is None:
        from openprogram.models.providers.catalog.api_registry import resolve_api_provider_snapshot
        from openprogram.models.providers.streaming.native_bandit import should_use_bandit_routing

        if should_use_bandit_routing(config.model, config):
            from openprogram.runtime.agent.loop.bandit_hook import resolve_loop_bandit_route

            routed_model, _bandit_dec, _esc_models = resolve_loop_bandit_route(
                context, config, llm_context, config,
            )
            if _bandit_dec is not None and routed_model is not config.model:
                config = config.model_copy(update={"model": routed_model})
                provider_snapshot = resolve_api_provider_snapshot(routed_model)
    fn, dispatch_models, dispatch_snapshots, supports_idem = _build_stream_dispatch(
        context, config, stream_fn, structured_plan, provider_snapshot,
    )
    stream_opts = await _build_stream_options(
        config, cancel_event, stream_fn, structured_plan, supports_idem,
    )
    if _bandit_dec is not None:
        stream_opts = stream_opts.model_copy(update={"bandit_cascade": False, "routing_policy": None})

    from openprogram.runtime.context.compaction.request import RequestCompactor
    if context._request_compactor is None:
        context._request_compactor = RequestCompactor(
            session_id=config.session_id if config.compact_turn is not None else None)
    whole = llm_context.messages
    llm_context = await context._request_compactor.prepare(
        llm_context, config.model, stream_opts, get_api_key=config.get_api_key,
    )
    from openprogram.runtime.context.token_accounting.measure import holds_compaction
    server_compacted = holds_compaction(llm_context.messages)
    # A summary may stand in only for what it read: a request cut to fit the
    # window, or one the provider reads from its own summary on, is not one to
    # fork, and the turn's earlier whole request stays.
    is_whole = not server_compacted and len(whole) == len(llm_context.messages) == shared_start(
        llm_context.messages, whole)
    anchor = getattr(config.compact_turn, "anchor_id", None) if is_whole else None
    if anchor:
        from openprogram.runtime.context.compaction.fork import remember_request
        remember_request(config.session_id, anchor, config.model, llm_context, options=stream_opts,
                         branch_id=getattr(config.compact_turn, "branch_id", None))

    from openprogram.runtime.context.token_accounting.budget import default_allocator
    from openprogram.runtime.context.token_accounting.tokens import real_context_window
    request_input_estimate = 0 if server_compacted else default_allocator.allocate(
        context_window=real_context_window(config.model),
        system_prompt=llm_context.system_prompt or "",
        history=llm_context.messages,
        tools=llm_context.tools or [],
        history_tokens=context._request_compactor.history_tokens,
    ).input_used

    await _emit_safe_point_before(
        config, context, stream_opts,
        dispatch_models, dispatch_snapshots, supports_idem,
    )
    _record_job_activity("operation_start")

    from openprogram.models.providers.failures.recovery import current_recovery
    from openprogram.runtime.agent.loop.provider_lifecycle import provider_response
    recovery = current_recovery.get()
    receipt = recovery.started(
        provider=config.model.provider, model=config.model.id,
        max_tokens=stream_opts.max_tokens,
        output_limit_source="explicit" if config.max_tokens is not None else "model_capacity",
        reasoning=stream_opts.reasoning,
    ) if recovery is not None else None

    partial_message: AssistantMessage | None = None
    added_partial = False
    repetition_guard = _RepeatedTextGuard() if context.tools else None
    sent: dict[int, int] = {}
    instant_steer = _instant_steer_enabled()
    can_steer = instant_steer and config.safe_point_hook is not None and structured_plan is None
    steer_wake: _SteerWake | None = None
    steer_handle: int | None = None
    if can_steer:
        from openprogram.runtime.execution.run_control import get_current_execution_id
        from openprogram.runtime.execution.run_control.wakeups import (
            register_execution,
            unregister_execution,
        )

        exec_id = get_current_execution_id()
        if exec_id:
            steer_wake = _SteerWake()
            steer_handle = register_execution(
                exec_id, steer_wake.set, loop=asyncio.get_running_loop(),
            )

    context._last_cache_hit = None
    cache_ctx = None
    cached_hit = None
    if structured_plan is None:
        from openprogram.runtime.agent.loop.memory_cache_hook import (
            build_loop_cache_context,
            lookup_loop_semantic_cache,
            replay_cached_response_stream,
            store_loop_semantic_cache,
        )

        cache_ctx = build_loop_cache_context(
            config,
            llm_context,
            stream_opts,
            raw_messages=context.messages,
        )
        if cache_ctx is not None:
            cached_hit = await asyncio.to_thread(lookup_loop_semantic_cache, cache_ctx)

    with provider_response(emit_safe) as response:
        if cached_hit is not None:
            context._last_cache_hit = cached_hit
            response_stream = replay_cached_response_stream(cached_hit, model=config.model)
        else:
            response_stream = fn(config.model, llm_context, stream_opts)
        iterator = response_stream.__aiter__()
        reader_left = False
        next_steer_check = 0.0
        try:
            while True:
                if structured_plan is not None and cancel_event and cancel_event.is_set():
                    raise ExecCancelled("cancelled")
                timeout = _job_operation_timeout(None)
                try:
                    if not can_steer:
                        event = (
                            await iterator.__anext__() if timeout is None
                            else await asyncio.wait_for(iterator.__anext__(), timeout=timeout)
                        )
                    else:
                        interrupted, event, next_steer_check, reader_left = await _poll_steerable_event(
                            response_stream, iterator, config, timeout, next_steer_check,
                            steer_wake=steer_wake,
                        )
                        if interrupted:
                            return _handle_steer_interrupt(
                                context, config, ev_stream, response, partial_message, sent, added_partial,
                            )
                except StopAsyncIteration:
                    break
                except BaseException as error:
                    if not reader_left:
                        bound = 0.5 if cancel_event and cancel_event.is_set() else None
                        if isinstance(error, ExecInterrupt):
                            # A stop leaves the close to the loop's owner, also when
                            # an event was ready as the poll saw it, which can be
                            # before the loop's cancel event is set.
                            bound = 0.0
                        await _cancel_response_stream(response_stream, iterator, cleanup_timeout=bound)
                    raise

                _record_job_activity("provider_data")
                if structured_plan is not None and cancel_event and cancel_event.is_set():
                    raise ExecCancelled("cancelled")
                if repetition_guard is not None and event.type in _REPETITION_RESET_EVENTS:
                    repetition_guard.reset()
                if (
                    repetition_guard is not None
                    and event.type == "text_delta"
                    and repetition_guard.observe(getattr(event, "delta", ""))
                ):
                    await _cancel_response_stream(response_stream, iterator)
                    if added_partial and context.messages and context.messages[-1] is partial_message:
                        context.messages.pop()
                    raise RepetitiveOutputError()

                if event.type == "start":
                    partial_message = event.partial
                    if structured_plan is None:
                        context.messages.append(partial_message)
                        added_partial = True
                    ev_stream.push(AgentEventMessageStart(message=partial_message))
                elif event.type in _DELTA_STREAM_EVENTS:
                    if partial_message is not None:
                        if output_attempt is not None and event.type in ("text_start", "text_delta", "text_end"):
                            event = event.model_copy(update={"output_attempt": output_attempt})
                        partial_message = event.partial
                        if added_partial:
                            context.messages[-1] = partial_message
                        if event.type in ("text_delta", "thinking_delta"):
                            sent[event.content_index] = sent.get(event.content_index, 0) + len(event.delta)
                        ev_stream.push(AgentEventMessageUpdate(
                            message=partial_message, assistant_message_event=event,
                        ))
                        if (
                            event.type == "toolcall_end"
                            and speculative_pool is not None
                            and getattr(event, "tool_call", None) is not None
                        ):
                            speculative_pool.maybe_submit(event.tool_call)
                elif event.type == "retry" and partial_message is not None:
                    if getattr(event, "restart", None):
                        partial_message = partial_message.model_copy(update={"content": []})
                        sent.clear()
                        if added_partial:
                            context.messages[-1] = partial_message
                        if repetition_guard is not None:
                            repetition_guard.reset()
                        if speculative_pool is not None:
                            await speculative_pool.cancel_all()
                            speculative_pool.reset()
                    ev_stream.push(AgentEventMessageUpdate(
                        message=partial_message, assistant_message_event=event,
                    ))
                elif event.type in ("done", "error"):
                    final_msg = _handle_terminal_event(
                        event, context=context, config=config, ev_stream=ev_stream,
                        llm_context=llm_context, stream_opts=stream_opts, response=response,
                        receipt=receipt, request_input_estimate=request_input_estimate,
                        structured_plan=structured_plan, partial_message=partial_message,
                        added_partial=added_partial, anchor=anchor,
                    )
                    _keep_answering(config, final_msg, dispatch_models)
                    if (
                        cached_hit is None
                        and cache_ctx is not None
                        and event.type == "done"
                        and structured_plan is None
                    ):
                        await asyncio.to_thread(store_loop_semantic_cache, cache_ctx, final_msg)
                    if (
                        event.type == "done"
                        and speculative_pool is not None
                        and speculative_pool.has_entries
                        and getattr(final_msg, "stop_reason", None) != "aborted"
                        and any(
                            getattr(block, "type", None) == "toolCall"
                            for block in (getattr(final_msg, "content", None) or ())
                        )
                    ):
                        context._speculative_read_pool = speculative_pool
                        handoff_speculative = True
                    return final_msg
        finally:
            if not reader_left:
                _leave_response_stream(iterator)
            if speculative_pool is not None and not handoff_speculative:
                await speculative_pool.cancel_all()
            if steer_handle is not None:
                unregister_execution(steer_handle)

        response.exhausted = True
        if structured_plan is not None:
            from openprogram.models.providers.structured_output import StructuredOutputGenerationError
            raise StructuredOutputGenerationError(
                "Structured output stream ended without a terminal event",
                code="incomplete",
                issues=[{"code": "incomplete", "message": "Stream ended without a terminal event", "path": ""}],
            )
        if partial_message:
            if cancel_event and cancel_event.is_set():
                response.status = "cancelled"
                raise RuntimeError("Request was aborted")
            return partial_message
        raise RuntimeError("Stream ended without a final message")
