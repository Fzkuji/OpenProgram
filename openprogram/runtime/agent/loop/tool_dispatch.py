"""Tool dispatch: which calls of one assistant message run, in what order and side by side with what.

What a call has to pass on its way, and what its result goes through, belongs
to the host (``openprogram.runtime.tool_calls``): the loop hands each call to
a ``GuardedToolCall`` and never runs a tool itself.
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import hashlib
import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from openprogram.host.cancellation import Cancelled
from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    TextContent,
    ToolCall,
    ToolResultMessage,
)
from openprogram.models.providers.streams.event_stream import EventStream
from openprogram.models.providers.schema.validation import validate_tool_output

from openprogram.runtime.agent.loop.types import (
    AgentEvent,
    AgentEventMessageEnd,
    AgentEventMessageStart,
    AgentEventToolEnd,
    AgentEventToolStart,
    AgentEventToolUpdate,
    AgentMessage,
    nothing_stops_it,
)
from openprogram.runtime.agent.loop import hooks
from openprogram.runtime.agent.loop.guards import _SafePointStop
from openprogram.runtime.agent.loop.message_context import _durable_message
from openprogram.runtime.agent.loop.lifecycle import (
    _job_operation_timeout,
    _record_job_activity,
)
from openprogram.runtime.permissions import refusal
from openprogram.runtime.tool_calls.call import GuardedToolCall
from openprogram.runtime.tool_calls.limits import READ_ONLY_TOOLS, reads_only
from openprogram.runtime.tool_calls.running import listed
from openprogram.runtime.tool_calls.screening import screen
from openprogram.state.store.session.files import spill

_log = logging.getLogger(__name__)

_MAX_PARALLEL_READ_TOOLS = 8


def _consume_verify_task_exc(task: asyncio.Task[Any]) -> None:
    if not task.cancelled():
        with contextlib.suppress(Exception):
            task.exception()


async def _run_speculative_verify_job(
    tool_name: str,
    arguments: Any,
    result: Any,
    session_id: str | None,
    budget_s: float,
) -> list[Any]:
    from openprogram.runtime.verification import run_post_edit_verifiers

    return await run_post_edit_verifiers(
        tool_name,
        arguments,
        result,
        session_id=session_id,
        timeout_s=budget_s,
    )


def _attach_nested_agents_md(tool_call: Any, result: AgentToolResult,
                             seen: set[str]) -> AgentToolResult:
    """Record the AGENTS.md files a file tool just reached (below the
    working directory or in another project) as the attachment sent after
    its result, unless ``seen`` (the paths the request's history already
    attaches, and those claimed earlier in this group of calls) holds them."""
    if result.is_error:
        return result
    try:
        from openprogram.runtime.context.prompt_assembly import agents_md
        paths, text = agents_md.nested_for(tool_call.name, tool_call.arguments, seen)
    except Exception:
        _log.debug("AGENTS.md lookup failed for %s", tool_call.name, exc_info=True)
        return result
    if not text:
        return result
    seen.update(paths)
    from openprogram.models.providers.shared.tool_attachments import with_attachment
    return result.model_copy(update={
        "details": with_attachment(result.details, text, paths=paths)})


def _validate_tool_output_result(tool: Any, result: AgentToolResult) -> AgentToolResult:
    """Validate structured tool output against ``tool.output_schema`` and record details['output_validation']."""
    if tool is None or result.is_error:
        return result
    output_schema = getattr(tool, "output_schema", None)
    if not isinstance(output_schema, dict) or not output_schema:
        return result
    if getattr(tool, "_output_schema_strict", False):
        mode = "strict"
    else:
        mode = os.environ.get("OPENPROGRAM_TOOL_OUTPUT_VALIDATION", "warn").strip().lower() or "warn"
        if mode not in {"off", "warn", "strict"}:
            mode = "warn"
    if mode == "off":
        return result

    details = dict(result.details) if isinstance(result.details, dict) else {}
    has_structured = "structured_content" in details
    payload: Any = details.get("structured_content") if has_structured else None
    if not has_structured:
        text_blocks = [
            c.text for c in (result.content or [])
            if hasattr(c, "text") and isinstance(c.text, str)
        ]
        if details.get("prompt_injection_flagged") and text_blocks and text_blocks[0].lstrip().startswith("<prompt-injection"):
            text_blocks = text_blocks[1:]
        raw_text = "".join(text_blocks).strip()
        if raw_text:
            if output_schema.get("type") == "string":
                payload = raw_text
            else:
                try:
                    payload = json.loads(raw_text)
                except ValueError:
                    payload = raw_text
        else:
            payload = ""

    report = validate_tool_output(output_schema, payload)
    details["output_validation"] = {
        "valid": bool(report["valid"]),
        "errors": list(report["errors"]),
        "mode": mode,
    }
    updates: dict[str, Any] = {"details": details}
    if not report["valid"] and mode == "strict":
        summary = "; ".join(str(e) for e in report["errors"][:3]) or "schema mismatch"
        updates["is_error"] = True
        updates["content"] = [
            *(result.content or []),
            TextContent(type="text", text=f"[output schema validation failed] {summary}"),
        ]
    return result.model_copy(update=updates)


def _rewrite_tool_result(tool_call: Any, result: AgentToolResult,
                         seen: set[str] | None = None) -> AgentToolResult:
    """The result the model reads: screened by the host (``tool_calls.screening``),
    in the form history stores (``_as_stored``), with the guide and the
    AGENTS.md files the call is due recorded as the attachment sent after it
    (``shared.tool_attachments``)."""
    result = hooks.attach_to_result(tool_call.name, tool_call.arguments, result)
    result = _attach_nested_agents_md(tool_call, result, set() if seen is None else seen)
    return _as_stored(tool_call, screen(tool_call, result))


#: Characters of a bounded result's original text the live tool card shows
#: (``event_parsing``): the card shows the tool's own output, not the note
#: written for the model.
PREVIEW_CHARS = 4_000


def _no_output(tool_call: Any, result: AgentToolResult) -> str:
    """What a result with neither text nor media says, as Claude Code
    writes it: an empty tool result is rejected by some providers and read
    as a call that never returned by others."""
    verb = "failed" if result.is_error else "completed"
    return f"({tool_call.name} {verb} with no output)"


def _bound_attachment(tool_call: Any, result: AgentToolResult) -> AgentToolResult:
    """``result`` with its attachment bounded to ``spill.result_cap()``."""
    from openprogram.models.providers.shared.tool_attachments import ATTACHMENT, record
    entry = record(result.details)
    if entry is None:
        return result
    from openprogram.runtime.agent import tool_execution
    from openprogram.state.store.session.files.spill import bound_text
    text = bound_text(entry["text"], lambda whole: tool_execution._persist_full_result(str(tool_call.id), whole))
    if text == entry["text"]:
        return result
    return result.model_copy(update={"details": {**result.details, ATTACHMENT: {**entry, "text": text}}})


def _as_stored(tool_call: Any, result: AgentToolResult) -> AgentToolResult:
    """The result in the form its turn sends and history stores.

    History keeps a result as one text (``tool_calls.record.text_to_keep``)
    and every later request renders it as one text block, so the turn sends
    that same block: its non-empty text blocks joined with ``\n``, as the
    store joins them, in the place of the first, with images and audio
    where they were. Each
    provider then sends the same bytes in the turn and after it, whether it
    sends blocks one by one (Anthropic) or joins them (``\n`` for
    Responses, a space for chat completions).

    This is the one place a result is cut: an over-cap text is bounded
    here, once, to ``spill.result_cap`` (or the smaller cap the tool
    declared, ``details["cap"]``), with the whole text saved to one file,
    so the turn and history read the same head, tail and path. The details
    then say where the whole text is (``output``) and keep the head of the
    original for the live card (``preview``). Every tool is bounded,
    ``tool_search`` too: the tools it loaded are read from its
    ``details["loads"]`` record, which bounding leaves alone, not from its
    text. A result with neither text nor media gets a sentence saying so.
    """
    result = _bound_attachment(tool_call, result)
    content = list(result.content or [])
    texts = [i for i, c in enumerate(content) if isinstance(c, TextContent)]
    text = "\n".join(content[i].text for i in texts if content[i].text)
    if not text:
        media = [c for c in content if not isinstance(c, TextContent)]
        if media:
            # Media alone: no empty text block, as history renders it.
            return result if len(media) == len(content) else result.model_copy(update={"content": media})
        return result.model_copy(update={"content": [TextContent(text=_no_output(tool_call, result))]})
    from openprogram.runtime.agent import tool_execution
    from openprogram.state.store.session.files.spill import bound_text, result_cap
    details = dict(result.details) if isinstance(result.details, dict) else {}
    cap = result_cap(details.get(tool_execution.CAP_DETAIL))
    saved: list[Any] = []

    def _save(whole: str) -> Any:
        path = tool_execution._persist_full_result(str(tool_call.id), whole)
        saved.append(path)
        return path

    bounded = bound_text(text, _save, cap)
    update: dict[str, Any] = {}
    if bounded != text:
        details["output"] = {
            "full_path": str(saved[0]) if saved else None,
            "total_lines": text.count("\n") + 1,
            "total_chars": len(text),
            "cap": cap,
            "unit": "weight",
        }
        details["preview"] = text[:PREVIEW_CHARS]
        update["details"] = details
    if len(texts) == 1 and content[texts[0]].text == bounded and not update:
        return result
    joined = [c for i, c in enumerate(content) if i not in texts[1:]]
    joined[texts[0]] = TextContent(text=bounded)
    update["content"] = joined
    return result.model_copy(update=update)


def _apply_call_arguments(tools: Any, tool: Any, call: ToolCall, occurrence_id: str) -> tuple[dict | None, str]:
    """Apply the carried arguments a call has (the task tools'
    ``task_progress``). Returns the effect for its card
    (``state.messages.task_blocks``) and a note the model reads in the result when
    one was not applied. Each is applied once per ``occurrence_id``, not
    per call id: some providers give the calls of every response the same
    ids (Gemini's ``call_<index>_<name>``)."""
    effect: dict | None = None
    notes: list[str] = []
    for argument in list(hooks.call_arguments):
        _, value = argument.take(tool, call.arguments, tools)
        if value is None:
            continue
        try:
            applied, note = argument.apply(value, occurrence_id)
        except Exception:
            # Bookkeeping; the call itself still runs.
            _log.warning("%s of %s not applied", argument.key, call.name, exc_info=True)
            applied, note = None, f"{argument.key} not applied: an internal error."
        effect = applied if applied is not None else effect
        if note:
            notes.append(note)
    return effect, "\n".join(notes)


def _tool_repeat_key(name: str, args: Any) -> str:
    from openprogram.runtime.agent.loop.failure_policy import repeat_key
    return repeat_key(name, args)


_TOOL_NAME_ALIASES = {"Bash": "bash", "Read": "read", "ToolSearch": "tool_search"}


def _resolve_called_tool(tools: list[AgentTool] | None, call: ToolCall) -> tuple[AgentTool | None, dict]:
    """Resolve observed Claude spellings only within the turn's allowed tools."""
    available = {tool.name: tool for tool in (tools or [])}
    tool = available.get(call.name)
    if tool is None:
        tool = available.get(_TOOL_NAME_ALIASES.get(call.name, ""))
    args = dict(call.arguments)
    if tool is not None and tool.name == "tool_search":
        if call.name == "ToolSearch" and "query" in args and "select" not in args:
            args["select"] = args.pop("query")
        if args.get("max_results", object()) is None:
            args.pop("max_results")
    return tool, args


@dataclass
class _SpeculativeEntry:
    tool_name: str
    args_digest: str
    task: asyncio.Task[AgentToolResult | None]
    call: GuardedToolCall


class SpeculativeReadPool:
    """Overlap read-only tool execution with the remainder of a streaming LLM turn.

    Only reads that nobody has to be told of first, asked about or keep count
    of start early (``GuardedToolCall.admit_early``). Any non-read-only, mutating, or
    unresolvable call poisons the pool for subsequent calls in the same message
    so reads after a potential mutation wait for execution order.

    The results go to the same model as those of the calls that wait:
    ``context_window``, ``tool_output_weight`` and ``history`` are what
    ``_execute_tool_calls`` is given, and bound a page the same way.
    """

    def __init__(
        self,
        tools: list[AgentTool] | None,
        *,
        cancel_event: asyncio.Event | None = None,
        raise_if_stopped: Callable[[], None] = nothing_stops_it,
        max_concurrent: int = _MAX_PARALLEL_READ_TOOLS,
        context_window: int | None = None,
        tool_output_weight: int | None = None,
        history: Sequence[Any] = (),
    ) -> None:
        self._tools: list[AgentTool] = list(tools or [])
        self._cancel_event = cancel_event
        self._raise_if_stopped = raise_if_stopped
        self._semaphore = asyncio.Semaphore(max(1, min(max_concurrent, _MAX_PARALLEL_READ_TOOLS)))
        self._entries: dict[str, _SpeculativeEntry] = {}
        self._poisoned: bool = False
        self._context_window = context_window
        self._tool_output_weight = tool_output_weight
        self._history = history
        self._occupancy: float | None = None

    @classmethod
    def is_enabled(cls) -> bool:
        raw = os.environ.get("OPENPROGRAM_SPECULATIVE_READS", "").strip().lower()
        return raw not in {"0", "false", "off", "no"}

    @property
    def has_entries(self) -> bool:
        return bool(self._entries)

    def reset(self) -> None:
        self._entries.clear()
        self._poisoned = False

    def maybe_submit(self, tool_call: ToolCall) -> bool:
        if self._poisoned or not self.is_enabled():
            return False
        if self._cancel_event is not None and self._cancel_event.is_set():
            self._poisoned = True
            return False
        call_id = getattr(tool_call, "id", None)
        if not call_id or call_id in self._entries:
            return False

        tool, call_args = _resolve_called_tool(self._tools, tool_call)
        if tool is None:
            self._poisoned = True
            return False
        # Without the arguments Programs carry on calls (task_progress), as _resolve_meta takes them off.
        call = GuardedToolCall(
            tool, tool_call,
            arguments=hooks.without_call_arguments(self._tools, tool, call_args),
            occurrence_id=f"spec:{call_id}", tools=self._tools,
            raise_if_stopped=self._raise_if_stopped,
        )

        from openprogram.runtime.agent.loop.tool_cache import _canonical_args, is_mutating_tool

        if (
            call.problem is not None
            or is_mutating_tool(tool.name)
            or getattr(tool, "task_effect", None) is not None
            or not reads_only(tool, call.checked)
        ):
            self._poisoned = True
            return False

        from openprogram.runtime.agent.turns.request import get_turn_request

        if not call.admit_early(get_turn_request()):
            return False
        if len(self._entries) >= _MAX_PARALLEL_READ_TOOLS:
            return False

        if self._occupancy is None:
            self._occupancy = occupancy_ratio(self._history, self._context_window)

        async def _run_speculative() -> AgentToolResult | None:
            # The task has a context of its own, which ends with it.
            spill.set_window(self._context_window, self._tool_output_weight, occupancy_ratio=self._occupancy)
            async with self._semaphore:
                if self._cancel_event is not None and self._cancel_event.is_set():
                    return None
                res = await call.execute(self._cancel_event, timeout=_job_operation_timeout(None))
                return res if isinstance(res, AgentToolResult) else None

        async def _guarded() -> AgentToolResult | None:
            try:
                return await _run_speculative()
            except asyncio.CancelledError:
                raise
            except Cancelled:
                return None  # A stop: the call's own turn finds it too.
            except Exception:
                _log.debug(
                    "Speculative read failed for %s (%s); will rerun on dispatch",
                    tool.name,
                    call_id,
                    exc_info=True,
                )
                return None

        task = asyncio.create_task(_guarded(), name=f"spec_read:{tool.name}:{call_id[:12]}")
        self._entries[call_id] = _SpeculativeEntry(
            tool_name=tool.name,
            args_digest=_canonical_args(call.checked),
            task=task,
            call=call,
        )
        return True

    async def consume(
        self,
        call_id: str,
        tool_name: str,
        validated_args: Any,
    ) -> tuple[GuardedToolCall, AgentToolResult] | None:
        """The early call with this id and its result, or ``None`` when the tool has to run in its turn."""
        entry = self._entries.pop(call_id, None)
        if entry is None:
            return None
        from openprogram.runtime.agent.loop.tool_cache import _canonical_args

        if entry.tool_name != tool_name or entry.args_digest != _canonical_args(validated_args):
            if not entry.task.done():
                entry.task.cancel()
            with contextlib.suppress(BaseException):
                await entry.task
            return None
        try:
            result = await entry.task
        except asyncio.CancelledError:
            if self._cancel_event is not None and self._cancel_event.is_set():
                raise
            return None
        except Exception:
            _log.debug("Speculative read wait failed for %s (%s)", tool_name, call_id, exc_info=True)
            return None
        if result is None or getattr(result, "is_error", False):
            return None
        return entry.call, result

    async def cancel_all(self) -> None:
        entries = list(self._entries.values())
        self._entries.clear()
        pending: list[asyncio.Task[Any]] = []
        for entry in entries:
            if not entry.task.done():
                entry.task.cancel()
                pending.append(entry.task)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


def occupancy_ratio(messages: Sequence[Any], context_window: Any) -> float | None:
    """How full ``messages`` make a window of ``context_window`` tokens, or ``None`` when its size is unknown."""
    if not isinstance(context_window, (int, float)) or context_window <= 0:
        return None
    try:
        from openprogram.runtime.context.token_accounting.tokens import estimate_history_tokens

        tokens = estimate_history_tokens(list(messages))
    except Exception:
        _log.debug("history not counted; its length stands in", exc_info=True)
        tokens = sum(len(str(message)) // 4 for message in messages)
    return min(1.0, max(0.0, float(tokens) / float(context_window)))


async def _execute_tool_calls(*args: Any, context_window: int | None = None,
                              tool_output_weight: int | None = None,
                              history: Any = None,
                              occupancy_ratio: float | None = None,
                              **kwargs: Any) -> dict[str, Any]:
    """Execute tool calls from an assistant message (``_dispatch_tool_calls``).

    ``context_window`` and ``tool_output_weight`` describe the model the
    results go to: each stored result is bounded to its
    ``tool_output_weight`` and at most a share of its window
    (``spill.result_cap``), and a paging tool's page shrinks with it.
    ``history`` is the request's messages: the AGENTS.md files they already
    attach are not attached again (``shared.tool_attachments``).
    """
    from openprogram.models.providers.shared.tool_attachments import attached_paths

    loaded = None
    if history is not None:
        from openprogram.models.providers.shared.tool_loads import loaded_records

        loaded = loaded_records(history)
    window_token = spill.set_window(
        context_window,
        tool_output_weight,
        occupancy_ratio=occupancy_ratio,
    )
    speculative_pool = kwargs.get("speculative_pool")
    try:
        return await _dispatch_tool_calls(*args, attached=attached_paths(history), loaded=loaded, **kwargs)
    finally:
        if speculative_pool is not None:
            await speculative_pool.cancel_all()
        spill.reset_window(window_token)


async def _dispatch_tool_calls(
    tools: list[AgentTool] | None,
    assistant_message: AssistantMessage,
    cancel_event: asyncio.Event | None,
    ev_stream: EventStream[AgentEvent, list[AgentMessage]],
    get_steering_messages: Any | None = None,
    repeat_failures: dict[str, int] | None = None,
    safe_point_hook: Any | None = None,
    *,
    raise_if_stopped: Callable[[], None] = nothing_stops_it,
    start_index: int = 0,
    round_id: str | None = None,
    attached: set[str] | None = None,
    loaded: dict[str, dict[str, Any]] | None = None,
    speculative_pool: SpeculativeReadPool | None = None,
) -> dict[str, Any]:
    """
    Execute tool calls from an assistant message.
    Mirrors executeToolCalls() in TypeScript.

    ``raise_if_stopped`` is the run's (``AgentLoopConfig.raise_if_stopped``).

    ``attached`` is the AGENTS.md paths the request already attaches; the
    group's calls claim the ones they attach in it, so two calls reaching
    the same directory attach its file once.

    ``loaded`` is what the request's messages loaded
    (``tool_loads.loaded_records``); without it, the last request's
    loaded names (``runtime._request_loaded``).
    """
    if attached is None:
        attached = set()
    from openprogram.runtime.agent.durable_steps import FunctionSuspended

    tool_calls = [c for c in assistant_message.content if isinstance(c, ToolCall)]
    results: list[ToolResultMessage] = []
    steering_messages: list[AgentMessage] | None = None
    stop_at_safe_point = False
    if repeat_failures is None:
        repeat_failures = {}

    # Batch-level memoization to avoid re-serializing assistant_message per tool call.
    if round_id is None:
        round_id = "msg_" + hashlib.sha256(
            json.dumps(
                _durable_message(assistant_message),
                sort_keys=True,
                ensure_ascii=False,
                default=str,
            ).encode("utf-8")
        ).hexdigest()[:16]
    batch_operation_id: str | None = None

    def _operation_id() -> str:
        nonlocal batch_operation_id
        if batch_operation_id is None:
            batch_operation_id = hashlib.sha256(json.dumps(
                _durable_message(assistant_message), sort_keys=True, ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
        return batch_operation_id

    def _occurrence_id(index: int, call: ToolCall) -> str:
        payload = {
            "round": round_id,
            "index": index,
            "tool_call_id": str(call.id),
            "tool_name": call.name,
            "arguments": call.arguments,
        }
        return "occ_" + hashlib.sha256(
            json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
        ).hexdigest()[:24]

    async def _record_started(tool_call_id: str) -> None:
        if safe_point_hook is not None and await safe_point_hook("tool.started", {"tool_call_id": tool_call_id}):
            raise _SafePointStop()

    def _resolve_meta(index: int) -> dict[str, Any]:
        tool_call = tool_calls[index]
        tool, call_args = _resolve_called_tool(tools, tool_call)
        if tool is None and (loaded or {}).get(tool_call.name):
            from openprogram.runtime import program_host
            tool = program_host.host().unavailable_tool(tool_call.name, loaded[tool_call.name])
        occurrence_id = _occurrence_id(index, tool_call)
        sent = tool_call
        task_effect, task_note = _apply_call_arguments(tools, tool, tool_call, occurrence_id)
        if call_args is tool_call.arguments:
            call_args = hooks.without_call_arguments(tools, tool, call_args)
            bare = call_args
        else:
            call_args = hooks.without_call_arguments(tools, tool, call_args)
            bare = hooks.without_call_arguments(tools, tool, tool_call.arguments)
        if bare is not tool_call.arguments:
            tool_call = tool_call.model_copy(update={"arguments": bare})
        dag_expose = getattr(tool, "_dag_expose", None) or "full"
        call = GuardedToolCall(
            tool, tool_call,
            arguments=call_args, occurrence_id=occurrence_id, tools=tools or (), loaded=loaded,
            on_start=functools.partial(_record_started, str(tool_call.id)),
            raise_if_stopped=raise_if_stopped,
        )
        fail_key = _tool_repeat_key(tool_call.name, call.checked)
        streak = repeat_failures.get(fail_key, 0)
        parallel_safe = (
            tool is not None
            and call.problem is None
            and streak < 2
            and task_effect is None
            and reads_only(tool, call.checked)
        )
        return {
            "index": index,
            "call": call,
            "sent": sent,
            "fail_key": fail_key,
            "streak": streak,
            "task_effect": task_effect,
            "task_note": task_note,
            "dag_expose": dag_expose,
            "parallel_safe": parallel_safe,
            "pre_wait": None,
            "preapproved_wait_id": None,
        }

    async def _run_preflight_and_manifest(meta: dict[str, Any]) -> None:
        call: GuardedToolCall = meta["call"]
        if call.problem is not None or meta["streak"] >= 2:
            return  # the tool will not run, so there is nothing to ask the owner
        preflight = getattr(call.tool, "_permission_preflight", None)
        if callable(preflight):
            await preflight(call.tool_call.id, call.checked, operation_id=_operation_id())
        interaction_manifest = getattr(call.tool, "_interaction_manifest", None)
        if callable(interaction_manifest):
            meta["pre_wait"] = interaction_manifest(call.tool_call.id, call.checked)

    def _push_tool_start(meta: dict[str, Any]) -> None:
        call: GuardedToolCall = meta["call"]
        ev_stream.push(AgentEventToolStart(
            tool_call_id=call.tool_call.id,
            tool_name=call.tool_call.name,
            args=meta["sent"].arguments,
            occurrence_id=call.occurrence_id,
            expose=meta["dag_expose"],
            task_effect=meta["task_effect"],
        ))

    async def _ask_hooks(meta: dict[str, Any]) -> bool:
        """Ask the ``tool.before`` hooks. Returns whether they leave the call to run."""
        call: GuardedToolCall = meta["call"]
        await call.ask()
        if call.rewritten:
            meta["sent"] = call.tool_call
            meta["parallel_safe"] = False
            meta["fail_key"] = _tool_repeat_key(call.tool_call.name, call.checked)
        return not call.denied and not call.stopped

    async def _reach_safe_point(meta: dict[str, Any], **extra: Any) -> bool:
        """Offer the run to pause before the call takes effect. Returns True if it did."""
        if safe_point_hook is None:
            return False
        call: GuardedToolCall = meta["call"]
        safe_payload = {
            "tool_call_id": str(call.tool_call.id), "tool_name": call.tool_call.name,
            "arguments": call.checked, "next_tool_index": meta["index"],
            "pre_wait": meta["pre_wait"], **extra,
        }
        if bool(await safe_point_hook("tool.before", safe_payload)):
            return True
        meta["preapproved_wait_id"] = safe_payload.get("preapproved_wait_id")
        return False

    async def _prepare_for_execution(meta: dict[str, Any]) -> bool:
        """Run ``tool.before`` hooks first, then ToolStart, preflight, and safe-point gate."""
        may_run = await _ask_hooks(meta)
        _push_tool_start(meta)
        if not may_run:
            return False
        await _run_preflight_and_manifest(meta)
        return await _reach_safe_point(meta)

    async def _prepare_lookahead_member(meta: dict[str, Any]) -> tuple[bool, bool]:
        """Validate a parallel batch candidate without emitting premature UI/checkpoint events.

        Returns ``(paused_at_hook, ready_for_exec)``.
        """
        if not await _ask_hooks(meta) or not meta["parallel_safe"]:
            return False, False
        await _run_preflight_and_manifest(meta)
        if meta["pre_wait"] is not None:
            return False, False
        if await _reach_safe_point(meta, batch_member=True):
            return True, False
        return False, True

    pending_verify_tasks: set[asyncio.Task[Any]] = set()

    async def _run_tool(meta: dict[str, Any], on_update: Any) -> tuple[Any, asyncio.Task[Any] | None]:
        """Admit a call and run its tool, or answer it with a read that has already run.

        Returns its result, and the check of an edit that runs beside the rest
        of the batch (``None`` when there is none).
        """
        call: GuardedToolCall = meta["call"]
        stopped = await call.admit()
        if stopped is not None:
            return stopped, None
        tool, tool_call = call.tool, call.tool_call
        _record_job_activity("operation_start")
        timeout = _job_operation_timeout(None)
        from openprogram.runtime.agent.loop.tool_cache import (
            get_session_tool_cache,
            is_mutating_tool,
        )

        cache_session_id = "_default"
        try:
            from openprogram.state.facts.execution import current_session_id

            cache_session_id = current_session_id() or "_default"
        except Exception:
            cache_session_id = "_default"

        cache_enabled = os.environ.get("OPENPROGRAM_TOOL_CACHE", "").strip().lower() not in {
            "0",
            "false",
            "off",
        }
        cache = get_session_tool_cache()
        preapproved_wait_id = meta["preapproved_wait_id"]
        cacheable = bool(
            cache_enabled
            and cache_session_id
            and meta["parallel_safe"]
            # Files are compared on a hit. Anything else a tool reads (how far
            # an update got) moves on with nothing here to notice it by.
            and tool.name in READ_ONLY_TOOLS
            and not preapproved_wait_id
        )
        cached_hit = await cache.aget(cache_session_id, tool.name, call.checked) if cacheable else None
        if cached_hit is not None:
            result = call.answer(cached_hit)
        elif preapproved_wait_id:
            from openprogram.runtime.agent.engine_link import preapproved_wait
            with preapproved_wait(preapproved_wait_id):
                result = await call.execute(cancel_event, on_update, timeout=timeout)
        else:
            from openprogram.state.trace_context import traced_span

            with traced_span(
                "gen_ai.execute_tool",
                {
                    "gen_ai.operation.name": "execute_tool",
                    "gen_ai.tool.name": str(tool.name),
                    "gen_ai.tool.call.id": str(tool_call.id),
                },
            ) as tool_span:
                early = (
                    await speculative_pool.consume(tool_call.id, tool.name, call.checked)
                    if speculative_pool is not None and meta["parallel_safe"]
                    else None
                )
                if early is not None:
                    result = await call.answer_from(*early)
                else:
                    result = await call.execute(cancel_event, on_update, timeout=timeout)
                if result is not None:
                    tool_span.set_attribute("gen_ai.tool.is_error", bool(result.is_error))
                # The cache compares files with how they are when it keeps a
                # result; since an early read they may have changed unnoticed.
                cacheable = cacheable and early is None
            if cacheable and result is not None and not result.is_error:
                await cache.aput(cache_session_id, tool.name, call.checked, result)

        speculative_verify_task: asyncio.Task[Any] | None = None
        if is_mutating_tool(tool_call.name) or not meta["parallel_safe"]:
            await cache.ainvalidate_for_tool_call(
                cache_session_id,
                tool_call.name,
                call.checked,
                force=not meta["parallel_safe"],
            )
            spec_verify_on = os.environ.get(
                "OPENPROGRAM_SPECULATIVE_POST_EDIT_VERIFY", "1"
            ).strip().lower() not in {"0", "false", "off"}
            if (
                spec_verify_on
                and result is not None
                and not getattr(result, "is_error", False)
                and tool_call.name in {"edit", "write", "apply_patch"}
                and not (isinstance(getattr(result, "details", None), dict) and result.details.get("remote"))
            ):
                with contextlib.suppress(Exception):
                    budget_raw = os.environ.get("OPENPROGRAM_SPECULATIVE_VERIFY_WAIT_S", "2.0")
                    budget_s = max(0.05, min(10.0, float(budget_raw)))
                    speculative_verify_task = asyncio.create_task(
                        _run_speculative_verify_job(
                            tool_call.name,
                            tool_call.arguments,
                            result,
                            cache_session_id or None,
                            budget_s,
                        )
                    )
                    speculative_verify_task.add_done_callback(_consume_verify_task_exc)
                    pending_verify_tasks.add(speculative_verify_task)
                    speculative_verify_task.add_done_callback(pending_verify_tasks.discard)
        return result, speculative_verify_task

    async def _run_prepared_call(meta: dict[str, Any]) -> dict[str, Any]:
        """Execute one prepared tool call within isolated per-task ContextVars."""
        call: GuardedToolCall = meta["call"]
        tool_call = call.tool_call
        call_started = time.monotonic()
        partial_output: list[str] = [""]
        skipped_repeat = meta["streak"] >= 2
        # Set only once the call runs; a skipped, refused or hook-stopped call
        # still returns it, so it starts unset.
        speculative_verify_task: asyncio.Task[Any] | None = None
        result: AgentToolResult | None = None

        def on_update(partial_result: AgentToolResult) -> None:
            _record_job_activity("tool_progress")
            partial_output[0] = "".join(
                c.text for c in (getattr(partial_result, "content", None) or [])
                if isinstance(getattr(c, "text", None), str)
            )
            ev_stream.push(AgentEventToolUpdate(
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                args=tool_call.arguments,
                partial_result=partial_result,
            ))

        try:
            async with listed(call.occurrence_id, tool_call):
                if skipped_repeat:
                    n = meta["streak"] + 1
                    from openprogram.runtime.agent.loop.failure_policy import record_failure
                    record_failure(repeat_failures, meta["fail_key"], n)
                    result = AgentToolResult(
                        content=[TextContent(
                            type="text",
                            text=(
                                f"你已连续 {n} 次重复同一失败调用，"
                                "请改变方法或向用户说明阻碍"
                            ),
                        )],
                        details={},
                        is_error=True,
                    )
                else:
                    result, speculative_verify_task = await _run_tool(meta, on_update)
        except _SafePointStop:
            return {"status": "safe_point_stop", "meta": meta}
        except FunctionSuspended:
            return {"status": "function_suspended", "meta": meta}
        except refusal.Refused as refused:
            from openprogram.runtime.agent.turns.request import get_turn_request
            result = refused.result(mode=getattr(get_turn_request(), "permission_mode", None))
        except Exception as e:
            result = AgentToolResult(
                content=[TextContent(type="text", text=str(e))],
                details={},
                is_error=True,
            )
        except BaseException as e:
            from openprogram.runtime.execution.run_control.stop_reasons import (
                WORKER, current_stop_reason, stopped_tool_text,
            )
            reason = WORKER if str(e) == "worker_stopping" else current_stop_reason()
            stop_result = AgentToolResult(
                content=[TextContent(type="text", text=stopped_tool_text(
                    reason, time.monotonic() - call_started, partial_output[0],
                ))],
                details={"stopped": {"reason_code": reason}},
                is_error=True,
            )
            ev_stream.push(AgentEventToolEnd(
                tool_call_id=tool_call.id,
                tool_name=tool_call.name,
                result=stop_result,
                is_error=True,
                outcome="cancelled",
                occurrence_id=call.occurrence_id,
                expose=meta["dag_expose"],
            ))
            raise

        assert result is not None
        return {
            "status": "ok",
            "meta": meta,
            "result": result,
            "skipped_repeat": skipped_repeat,
            "speculative_verify_task": speculative_verify_task,
        }

    async def _commit_outcome(outcome_rec: dict[str, Any], *, defer_stop: bool = False) -> bool:
        """Commit one completed call strictly in index order. Returns True if paused."""
        meta = outcome_rec["meta"]
        call: GuardedToolCall = meta["call"]
        tool_call = call.tool_call
        index = meta["index"]
        status = outcome_rec["status"]
        if status == "safe_point_stop":
            return True
        if status == "function_suspended":
            if safe_point_hook is None:
                raise FunctionSuspended("function suspended without safe point")
            paused = bool(await safe_point_hook("tool.suspended", {
                "tool_call_id": str(tool_call.id), "tool_name": tool_call.name,
                "next_tool_index": index, "repeat_failures": dict(repeat_failures),
                "tool_call_ids": [str(call.id) for call in tool_calls],
            }))
            if not paused:
                raise FunctionSuspended("tool.suspended did not pause")
            return True

        result: AgentToolResult = outcome_rec["result"]
        execution = call.execution
        skipped_repeat = outcome_rec["skipped_repeat"]
        outcome = "not_started" if not execution.started else ("failed" if result.is_error else "completed")
        result = _validate_tool_output_result(call.tool, result)
        if meta["task_note"]:
            result = result.model_copy(update={"content": [*(result.content or []), TextContent(text=meta["task_note"])]})
        if not result.is_error and tool_call.name in {"edit", "write", "apply_patch"} and not (
            isinstance(result.details, dict) and result.details.get("remote")
        ):
            try:
                from openprogram.runtime.verification import (
                    format_verification_attachment,
                    run_post_edit_verifiers,
                )

                reports: list[Any] = []
                speculative_verify_task = outcome_rec.get("speculative_verify_task")
                if speculative_verify_task is not None:
                    try:
                        wait_raw = os.environ.get("OPENPROGRAM_SPECULATIVE_VERIFY_WAIT_S", "2.0")
                        wait_s = max(0.05, min(10.0, float(wait_raw)))
                        reports = await asyncio.wait_for(asyncio.shield(speculative_verify_task), timeout=wait_s)
                    except asyncio.TimeoutError:
                        _log.debug("post-edit verifier continuing asynchronously for %s", tool_call.name)
                        reports = []
                else:
                    reports = await run_post_edit_verifiers(tool_call.name, tool_call.arguments, result)
                diag = format_verification_attachment(reports)
                if diag:
                    from openprogram.models.providers.shared.tool_attachments import with_attachment

                    result = result.model_copy(update={
                        "details": with_attachment(result.details, diag),
                    })
            except Exception:
                _log.debug("post-edit verification skipped for %s", tool_call.name, exc_info=True)
        result = call.finish(_rewrite_tool_result(tool_call, result, attached))
        if not skipped_repeat:
            if result.is_error and not execution.automatic_refusal:
                from openprogram.runtime.agent.loop.failure_policy import record_failure
                record_failure(repeat_failures, meta["fail_key"], repeat_failures.get(meta["fail_key"], 0) + 1)
            else:
                from openprogram.runtime.agent.loop.failure_policy import clear_after_wait
                repeat_failures.pop(meta["fail_key"], None)
                clear_after_wait(repeat_failures, tool_call.name, call.checked)

        ev_stream.push(AgentEventToolEnd(
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            result=result,
            is_error=result.is_error,
            outcome=outcome,
            occurrence_id=call.occurrence_id,
            expose=meta["dag_expose"],
        ))
        call.report(result)

        tool_result_msg = ToolResultMessage(
            role="toolResult",
            tool_call_id=tool_call.id,
            tool_name=tool_call.name,
            content=result.content,
            details=result.details,
            is_error=result.is_error,
            timestamp=int(time.time() * 1000),
        )
        paused = False
        if safe_point_hook is not None:
            after_payload = {
                "tool_call_id": str(tool_call.id), "tool_name": tool_call.name,
                "result": _durable_message(tool_result_msg),
                "is_error": bool(result.is_error),
                "outcome": outcome, "execution_started": execution.started,
                "next_tool_index": index + 1,
                "repeat_failures": dict(repeat_failures),
                "tool_call_ids": [str(call.id) for call in tool_calls],
            }
            if defer_stop:
                after_payload["defer_stop"] = True
            paused = bool(await safe_point_hook("tool.after", after_payload))
        results.append(tool_result_msg)
        ev_stream.push(AgentEventMessageStart(message=tool_result_msg))
        ev_stream.push(AgentEventMessageEnd(message=tool_result_msg))
        return paused

    def _is_batchable_after_prepare(meta: dict[str, Any]) -> bool:
        call: GuardedToolCall = meta["call"]
        return (
            meta["parallel_safe"]
            and not call.stopped
            and not call.denied
            and meta["pre_wait"] is None
            and meta["preapproved_wait_id"] is None
        )

    hook_stopped = False
    hook_stop_reason: str | None = None

    cursor = start_index
    n_calls = len(tool_calls)
    while cursor < n_calls:
        raise_if_stopped()
        first_meta = _resolve_meta(cursor)
        if await _prepare_for_execution(first_meta):
            stop_at_safe_point = True
            break

        batch: list[dict[str, Any]] = [first_meta]
        trailing_prepared: dict[str, Any] | None = None
        stop_after_batch = False
        if _is_batchable_after_prepare(first_meta):
            look = cursor + 1
            while look < n_calls and len(batch) < _MAX_PARALLEL_READ_TOOLS:
                nxt = _resolve_meta(look)
                if not nxt["parallel_safe"]:
                    break
                paused, ready = await _prepare_lookahead_member(nxt)
                if paused:
                    stop_after_batch = True
                    break
                if not ready:
                    break
                if _is_batchable_after_prepare(nxt):
                    _push_tool_start(nxt)
                    batch.append(nxt)
                    look += 1
                else:
                    trailing_prepared = nxt
                    break

        if len(batch) >= 2:
            tasks = [asyncio.create_task(_run_prepared_call(m)) for m in batch]
            try:
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)
            except BaseException:
                for t in tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            first_base_exc = next((o for o in outcomes if isinstance(o, BaseException)), None)
            if first_base_exc is not None:
                # What stopped one call stops the run. The calls that had ended by then stay on record.
                for out in outcomes:
                    if isinstance(out, dict) and out["status"] == "ok":
                        try:
                            await _commit_outcome(out, defer_stop=True)
                        except Exception:
                            _log.warning("a finished call is not on record at the stop", exc_info=True)
                raise first_base_exc
            for idx, out in enumerate(outcomes):
                assert isinstance(out, dict)
                if await _commit_outcome(out, defer_stop=(idx < len(outcomes) - 1)):
                    stop_at_safe_point = True
                if out["meta"]["call"].stopped:
                    hook_stopped = True
                    hook_stop_reason = out["meta"]["call"].stop_reason
        else:
            out = await _run_prepared_call(first_meta)
            if await _commit_outcome(out):
                stop_at_safe_point = True
            if first_meta["call"].stopped:
                hook_stopped = True
                hook_stop_reason = first_meta["call"].stop_reason

        if hook_stopped or stop_at_safe_point:
            break
        if trailing_prepared is not None:
            _push_tool_start(trailing_prepared)
            t_out = await _run_prepared_call(trailing_prepared)
            if await _commit_outcome(t_out):
                stop_at_safe_point = True
                break
            if trailing_prepared["call"].stopped:
                hook_stopped = True
                hook_stop_reason = trailing_prepared["call"].stop_reason
                break
            cursor = trailing_prepared["index"] + 1
            continue
        if stop_after_batch:
            stop_at_safe_point = True
            break
        cursor = batch[-1]["index"] + 1

    # Finish the already-issued tool batch before adding input to the next
    # model decision. Steering does not cancel or fabricate skipped tool results.
    # A pause owns its checkpoint; leave its pending input for continuation.
    if not hook_stopped and not stop_at_safe_point and get_steering_messages:
        steering_messages = await get_steering_messages() or None

    if speculative_pool is not None:
        await speculative_pool.cancel_all()
    for _vt in list(pending_verify_tasks):
        if not _vt.done():
            _vt.cancel()
    if pending_verify_tasks:
        await asyncio.gather(*list(pending_verify_tasks), return_exceptions=True)

    return {
        "tool_results": results, "steering_messages": steering_messages,
        "stop_at_safe_point": stop_at_safe_point,
        "hook_stop": hook_stopped,
        "hook_stop_reason": hook_stop_reason,
    }
