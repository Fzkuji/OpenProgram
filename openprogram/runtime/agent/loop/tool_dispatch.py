"""Tool dispatch: which calls of one assistant message run, in what order and side by side with what.

What a call has to pass on its way, and what its result goes through, belongs
to the host (``openprogram.runtime.tool_calls``): the loop hands each call to
a ``GuardedToolCall`` and never runs a tool itself.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
import contextlib
import functools
import hashlib
import json
import logging
import os
from pathlib import Path
import sys
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from openprogram.host.cancellation import Cancelled
from openprogram.models.providers.shared import image_scaling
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
from openprogram.runtime.agent.loop import failure_policy, hooks
from openprogram.runtime.agent.loop.guards import _SafePointStop
from openprogram.runtime.agent.loop.message_context import _durable_message
from openprogram.runtime.agent.loop.lifecycle import (
    _job_operation_timeout,
    _record_job_activity,
)
from openprogram.runtime.agent.loop.tool_images import fit_images
from openprogram.runtime.agent.loop.tool_loop_guard import result_digest
from openprogram.runtime.execution.tool_identity import validate_call_ids
from openprogram.runtime.permissions import refusal
from openprogram.runtime.tool_calls import resources
from openprogram.runtime.tool_calls.call import GuardedToolCall
from openprogram.runtime.tool_calls.limits import (
    READ_ONLY_TOOLS,
    reads_only,
    runs_beside_others,
    wants_approval,
)
from openprogram.runtime.tool_calls.running import listed
from openprogram.runtime.tool_calls.screening import screen, text_of
from openprogram.state.store.session.files import spill

_log = logging.getLogger(__name__)

_MAX_PARALLEL_READ_TOOLS = 8
_MAX_PARALLEL_WRITE_TOOLS = 8
#: How long a stop waits for the ended calls of a group to be put on record.
#: ``lifecycle._attach_cancellable_producer`` cuts a stopped run again after 1 s.
_KEEP_AT_STOP_S = 0.3
#: Members of a group that do more than read. They go to services that limit how fast they are asked.
_MAX_PARALLEL_LOOKUPS = 4
_DISJOINT_WRITE_TOOLS = frozenset({"edit", "write"})
_POST_EDIT_VERIFY_TOOLS = frozenset({"edit", "write", "apply_patch"})


class KeyedLock:
    """Async per-key mutex acquiring sorted keys for deadlock-free path serialization."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        self._refcounts: dict[str, int] = {}

    @contextlib.asynccontextmanager
    async def acquire(self, keys: Sequence[str]):
        ordered = sorted(dict.fromkeys(k for k in keys if k))
        if not ordered:
            yield
            return
        acquired: list[tuple[str, asyncio.Lock]] = []
        try:
            for key in ordered:
                lock = self._locks.get(key)
                if lock is None:
                    lock = asyncio.Lock()
                    self._locks[key] = lock
                self._refcounts[key] = self._refcounts.get(key, 0) + 1
                try:
                    await lock.acquire()
                except BaseException:
                    self._release_ref(key)
                    raise
                acquired.append((key, lock))
            yield
        finally:
            for key, lock in reversed(acquired):
                lock.release()
                self._release_ref(key)

    def _release_ref(self, key: str) -> None:
        remaining = self._refcounts.get(key, 1) - 1
        if remaining <= 0:
            self._refcounts.pop(key, None)
            self._locks.pop(key, None)
        else:
            self._refcounts[key] = remaining


@dataclass(frozen=True)
class _WriteTarget:
    path: Path
    key: str
    identity: tuple[int, int] | None


def _resolve_write_targets(tool: Any, args: Any) -> tuple[_WriteTarget, ...] | None:
    """Resolved canonical local targets for an ``edit``/``write`` call, or ``None`` if unknown/remote."""
    if tool is None or tool.name not in _DISJOINT_WRITE_TOOLS or not isinstance(args, Mapping):
        return None
    from openprogram.host.machines.remote import remote_fs

    if remote_fs() is not None:
        return None
    primary = args.get("file_path") or args.get("path")
    if not isinstance(primary, str) or not primary.strip() or "\x00" in primary:
        return None
    raw_paths: list[str] = [primary]
    if tool.name == "write":
        src = args.get("source_path")
        if src is not None:
            if not isinstance(src, str) or not src.strip() or "\x00" in src:
                return None
            raw_paths.append(src)
    targets: list[_WriteTarget] = []
    seen_keys: set[str] = set()
    for raw in raw_paths:
        try:
            resolved = resources.local_path(raw)
        except (OSError, ValueError):
            return None
        try:
            st = resolved.stat()
            identity = (st.st_dev, st.st_ino) if st.st_ino else None
        except OSError:
            identity = None
        key = os.path.normcase(str(resolved))
        if sys.platform == "darwin":
            key = unicodedata.normalize("NFD", key).casefold()
        if key not in seen_keys:
            seen_keys.add(key)
            targets.append(_WriteTarget(path=Path(key), key=key, identity=identity))
    return tuple(targets) if targets else None


def _write_targets_overlap(
    left: Sequence[_WriteTarget],
    right: Sequence[_WriteTarget],
) -> bool:
    """Whether two resolved target sets share a file, hardlink, or ancestor/descendant path."""
    for a in left:
        for b in right:
            if a.key == b.key:
                return True
            if a.identity is not None and a.identity == b.identity:
                return True
            if a.path == b.path or a.path.is_relative_to(b.path) or b.path.is_relative_to(a.path):
                return True
    return False


def _verify_wait_budget_s() -> float:
    budget_raw = os.environ.get("OPENPROGRAM_SPECULATIVE_VERIFY_WAIT_S", "2.0")
    return max(0.05, min(10.0, float(budget_raw)))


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


async def _run_coalesced_verify_job(
    edits: Sequence[tuple[str, Any, Any]],
    session_id: str | None,
    budget_s: float,
) -> list[Any]:
    from openprogram.runtime.verification import run_post_edit_verifiers

    if not edits:
        return []
    last_name, last_args, last_result = edits[-1]
    kwargs: dict[str, Any] = {
        "session_id": session_id,
        "timeout_s": budget_s,
    }
    if len(edits) > 1:
        kwargs["extra_edits"] = list(edits[:-1])
    return await run_post_edit_verifiers(last_name, last_args, last_result, **kwargs)


def _attach_verification_diag(result: AgentToolResult, reports: Sequence[Any]) -> AgentToolResult:
    """Attach formatted mechanical verification diagnostics to ``result`` when any report failed."""
    from openprogram.runtime.verification import format_verification_attachment

    diag = format_verification_attachment(reports)
    if not diag:
        return result
    from openprogram.models.providers.shared.tool_attachments import with_attachment

    return result.model_copy(update={
        "details": with_attachment(result.details, diag),
    })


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
    if isinstance(result.details, dict) and result.details.get("background_session"):
        return result  # the call goes on; this says so and is not its output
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
                         seen: set[str] | None = None,
                         named_call: Any = None) -> AgentToolResult:
    """The result the model reads: screened by the host (``tool_calls.screening``),
    in the form history stores (``_as_stored``), with the guide and the
    AGENTS.md files the call is due recorded as the attachment sent after it
    (``shared.tool_attachments``)."""
    eff_call = named_call.tool_call if named_call is not None else tool_call
    eff_args = named_call.checked if named_call is not None else tool_call.arguments
    result = hooks.attach_to_result(eff_call.name, eff_args, result)
    result = _attach_nested_agents_md(eff_call, result, set() if seen is None else seen)
    return _as_stored(tool_call, screen(eff_call, result))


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
    return failure_policy.repeat_key(name, args)


def _counted_as(call: GuardedToolCall) -> str:
    """The key the failures of ``call`` are counted under. Unreadable arguments
    are not the empty ones that stand in for them."""
    unreadable = call.tool_call.unreadable
    return _tool_repeat_key(call.tool_call.name, call.checked if unreadable is None else unreadable.reading_error)


_TOOL_NAME_ALIASES = {"Bash": "bash", "Read": "read", "ToolSearch": "tool_search"}


def _resolve_called_tool(tools: list[AgentTool] | None, call: ToolCall) -> tuple[AgentTool | None, dict]:
    """Resolve observed Claude spellings and former names only within the turn's allowed tools."""
    from openprogram.runtime.permissions.tool_profiles import FORMER_NAMES

    available = {tool.name: tool for tool in (tools or [])}
    tool = available.get(call.name)
    if tool is None:
        tool = available.get(_TOOL_NAME_ALIASES.get(call.name) or FORMER_NAMES.get(call.name, ""))
    args = dict(call.arguments)
    if tool is not None and tool.name == "tool_search":
        if call.name == "ToolSearch" and "query" in args and "select" not in args:
            args["select"] = args.pop("query")
        for optional_key in ("select", "max_results", "call", "arguments"):
            if args.get(optional_key, object()) is None:
                args.pop(optional_key)
    return tool, args


@dataclass
class _SpeculativeEntry:
    tool_name: str
    args_digest: str
    task: asyncio.Task[tuple[AgentToolResult, tuple[Any, ...]] | None]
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
        on_speculative_start: Callable[[str, str, Any], Any] | None = None,
    ) -> None:
        self._tools: list[AgentTool] = list(tools or [])
        self._cancel_event = cancel_event
        self._raise_if_stopped = raise_if_stopped
        self._semaphore = asyncio.Semaphore(max(1, min(max_concurrent, _MAX_PARALLEL_READ_TOOLS)))
        self._lock = threading.RLock()
        self._entries: dict[str, _SpeculativeEntry] = {}
        self._poisoned: bool = False
        self._context_window = context_window
        self._tool_output_weight = tool_output_weight
        self._on_speculative_start = on_speculative_start
        # As the request has it: the reply being streamed joins the loop's list.
        self._history = list(history)
        #: How full the window is, counted when the first read starts early.
        #: The other calls of the message take the same number.
        self.occupancy: float | None = None

    @classmethod
    def is_enabled(cls) -> bool:
        raw = os.environ.get("OPENPROGRAM_SPECULATIVE_READS", "").strip().lower()
        return raw not in {"0", "false", "off", "no"}

    @property
    def has_entries(self) -> bool:
        with self._lock:
            return bool(self._entries)

    def reset(self) -> None:
        with self._lock:
            entries = list(self._entries.values())
            self._entries.clear()
            self._poisoned = False
            self.occupancy = None
        for entry in entries:
            if not entry.task.done():
                entry.task.cancel()

    def maybe_submit(self, tool_call: ToolCall) -> bool:
        with self._lock:
            if self._poisoned or not self.is_enabled():
                return False
            if self._cancel_event is not None and self._cancel_event.is_set():
                self._poisoned = True
                return False
            call_id = getattr(tool_call, "id", None)
            if not call_id or call_id in self._entries:
                return False
            if len(self._entries) >= _MAX_PARALLEL_READ_TOOLS:
                return False

        tool, call_args = _resolve_called_tool(self._tools, tool_call)
        if tool is None:
            with self._lock:
                self._poisoned = True
            return False
        from openprogram.runtime.permissions import tool_profiles

        dispatch_token = tool_profiles.bind_dispatch_tools(self._tools)
        try:
            # Without the arguments Programs carry on calls (task_progress), as _resolve_meta takes them off.
            call = GuardedToolCall(
                tool, tool_call,
                arguments=hooks.without_call_arguments(self._tools, tool, call_args),
                occurrence_id=f"spec:{call_id}", tools=self._tools,
                raise_if_stopped=self._raise_if_stopped,
            )

            from openprogram.runtime.agent.loop.tool_cache import _canonical_args, is_mutating_tool, local_files, read_stamp

            if (
                call.problem is not None
                or is_mutating_tool(tool.name, call.checked)
                or not local_files()
                or getattr(tool, "task_effect", None) is not None
                or not reads_only(tool, call.checked)
            ):
                with self._lock:
                    self._poisoned = True
                return False

            if tool.name == "bash" and isinstance(call.checked, Mapping) and call.checked.get("yield_time_ms") is not None:
                return False  # explicit yield_time_ms waits for dispatch without poisoning the pool

            from openprogram.runtime.agent.turns.request import get_turn_request

            if not call.admit_early(get_turn_request()):
                return False
        finally:
            tool_profiles.reset_dispatch_tools(dispatch_token)

        with self._lock:
            if (
                self._poisoned
                or call_id in self._entries
                or len(self._entries) >= _MAX_PARALLEL_READ_TOOLS
                or (self._cancel_event is not None and self._cancel_event.is_set())
            ):
                return False

            if self.occupancy is None:
                self.occupancy = occupancy_ratio(self._history, self._context_window)
            occupancy = self.occupancy

            async def _run_speculative() -> tuple[AgentToolResult, tuple[Any, ...]] | None:
                # The task has a context of its own, which ends with it.
                spill.set_window(self._context_window, self._tool_output_weight, occupancy_ratio=occupancy)
                async with self._semaphore:
                    if self._cancel_event is not None and self._cancel_event.is_set():
                        return None
                    stamp = await asyncio.to_thread(read_stamp, call.checked)
                    res = await call.execute(self._cancel_event, timeout=_job_operation_timeout(None))
                    return (res, stamp) if isinstance(res, AgentToolResult) else None

            async def _guarded() -> tuple[AgentToolResult, tuple[Any, ...]] | None:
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
            callback = self._on_speculative_start

        if callback is not None and getattr(tool, "_dag_expose", None) != "hidden":
            try:
                args_copy = dict(call.checked) if isinstance(call.checked, Mapping) else call.checked
                callback(str(call_id), tool.name, args_copy)
            except Exception:
                _log.debug(
                    "on_speculative_start callback failed for %s (%s)",
                    tool.name,
                    call_id,
                    exc_info=True,
                )
        return True

    async def consume(
        self,
        call_id: str,
        tool_name: str,
        validated_args: Any,
    ) -> tuple[GuardedToolCall, AgentToolResult] | None:
        """The early call with this id and its result, or ``None`` when the tool has to run in its turn."""
        with self._lock:
            entry = self._entries.pop(call_id, None)
        if entry is None:
            return None
        from openprogram.runtime.agent.loop.tool_cache import _canonical_args, local_files, read_stamp

        if entry.tool_name != tool_name or entry.args_digest != _canonical_args(validated_args):
            if not entry.task.done():
                entry.task.cancel()
            with contextlib.suppress(BaseException):
                await entry.task
            return None
        try:
            result = await entry.task
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if (task and task.cancelling()) or (self._cancel_event is not None and self._cancel_event.is_set()):
                raise
            return None
        except Exception:
            _log.debug("Speculative read wait failed for %s (%s)", tool_name, call_id, exc_info=True)
            return None
        if result is None or not local_files():
            return None
        answer, stamp = result
        if answer.is_error or stamp != await asyncio.to_thread(read_stamp, validated_args):
            return None
        return entry.call, answer

    async def cancel_all(self) -> None:
        with self._lock:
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
        from openprogram.runtime.context.request_history import history_tokens

        tokens = history_tokens(messages)
    except Exception:
        _log.debug("history not counted; its length stands in", exc_info=True)
        tokens = sum(len(str(message)) // 4 for message in messages)
    return min(1.0, max(0.0, float(tokens) / float(context_window)))


def _bind_tool_search_context(model: Any, dispatch_tools: Any) -> tuple[Any, Any]:
    """Bind the active model's proxy-mode setting and dispatch tools for ``tool_search``."""
    from openprogram.models.providers.settings.tool_search_spec import bind_tool_search_model
    from openprogram.runtime.permissions import tool_profiles

    return bind_tool_search_model(model), tool_profiles.bind_dispatch_tools(dispatch_tools)


def _reset_tool_search_context(tokens: tuple[Any, Any]) -> None:
    """Restore ``tool_search`` proxy-mode and dispatch-tools bindings."""
    from openprogram.models.providers.settings.tool_search_spec import reset_tool_search_model
    from openprogram.runtime.permissions import tool_profiles

    proxy_token, dispatch_token = tokens
    tool_profiles.reset_dispatch_tools(dispatch_token)
    reset_tool_search_model(proxy_token)


async def _execute_tool_calls(*args: Any, context_window: int | None = None,
                              tool_output_weight: int | None = None,
                              history: Any = None,
                              occupancy_ratio: float | None = None,
                              model_id: str | None = None,
                              model: Any = None,
                              **kwargs: Any) -> dict[str, Any]:
    """Execute tool calls from an assistant message (``_dispatch_tool_calls``).

    ``context_window`` and ``tool_output_weight`` describe the model the
    results go to: each stored result is bounded to its
    ``tool_output_weight`` and at most a share of its window
    (``spill.result_cap``), and a paging tool's page shrinks with it.
    ``model_id`` names it: a screenshot the model points at is made no larger
    than that model sees (``image_scaling.screenshot_scale``).
    ``model`` is the active ``Model`` (if available): non-native tool-search
    providers use the cache-safe deferred proxy instead of mutating ``tools[]``.
    ``history`` is the request's messages: the AGENTS.md files they already
    attach are not attached again (``shared.tool_attachments``).
    """
    from openprogram.models.providers.shared import message_history
    from openprogram.models.providers.shared.tool_attachments import attached_paths

    loaded = None
    if history is not None:
        history = message_history.history(history)
        from openprogram.models.providers.shared.tool_loads import loaded_records

        loaded = loaded_records(history)
    window_token = spill.set_window(
        context_window,
        tool_output_weight,
        occupancy_ratio=occupancy_ratio,
    )
    patches_token = image_scaling.set_screenshot_patches(image_scaling.patches_seen(model_id))
    dispatch_tools = args[0] if args else kwargs.get("tools")
    proxy_tokens = _bind_tool_search_context(model, dispatch_tools)
    speculative_pool = kwargs.get("speculative_pool")
    try:
        return await _dispatch_tool_calls(*args, attached=attached_paths(history), loaded=loaded, **kwargs)
    finally:
        if speculative_pool is not None:
            await speculative_pool.cancel_all()
        _reset_tool_search_context(proxy_tokens)
        image_scaling.reset_screenshot_patches(patches_token)
        spill.reset_window(window_token)


def ends_the_run(execution: dict[str, Any]) -> bool:
    """Whether a round of calls ended the run: it paused at one of them, or a hook stopped it there."""
    return bool(execution.get("stop_at_safe_point") or execution.get("hook_stop"))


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
    failure_results: dict[str, dict[str, str]] | None = None,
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

    ``failure_results`` is the last result of each call counted in
    ``repeat_failures`` (``failure_policy.count_failure``).
    """
    if attached is None:
        attached = set()
    from openprogram.runtime.agent.durable_steps import FunctionSuspended
    from openprogram.runtime.agent.loop.tool_cache import get_session_tool_cache, is_mutating_tool

    tool_calls = [c for c in assistant_message.content if isinstance(c, ToolCall)]
    validate_call_ids(call.id for call in tool_calls)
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
        meta = {
            "index": index,
            "call": call,
            "sent": sent,
            "asked": False,
            "fail_key": _counted_as(call),
            "task_effect": task_effect,
            "task_note": task_note,
            "dag_expose": dag_expose,
            "pre_wait": None,
            "preapproved_wait_id": None,
        }
        _look_at_effect(meta)
        _read_streak(meta)
        return meta

    def _look_at_effect(meta: dict[str, Any]) -> None:
        """Take what the call's checked arguments say it does."""
        call: GuardedToolCall = meta["call"]
        valid = call.tool is not None and call.problem is None
        takes = valid and not is_mutating_tool(call.tool.name, call.checked)
        meta["reads_only"] = takes and reads_only(call.tool, call.checked)
        meta["beside_others"] = takes and runs_beside_others(call.tool, call.checked)
        meta["write_targets"] = (
            _resolve_write_targets(call.tool, call.checked)
            if valid and not meta["beside_others"]
            else None
        )

    def _read_streak(meta: dict[str, Any]) -> None:
        """Take how often this call has failed by now, and whether it may still run in a group."""
        meta["streak"] = repeat_failures.get(meta["fail_key"], 0)
        base_safe = (
            meta["task_effect"] is None
            and not meta["call"].rewritten
            and meta["streak"] < 2
        )
        meta["parallel_safe"] = meta["beside_others"] and base_safe
        meta["parallel_write_safe"] = meta["write_targets"] is not None and base_safe

    async def _run_preflight_and_manifest(meta: dict[str, Any]) -> None:
        call: GuardedToolCall = meta["call"]
        meta["pre_wait"] = None  # a carried call may hold one from its lookahead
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
        """Ask the ``tool.before`` hooks, once per call. Returns whether they leave it to run."""
        call: GuardedToolCall = meta["call"]
        if not meta["asked"]:
            meta["asked"] = True
            await call.ask()
            if call.rewritten:
                meta["sent"] = call.tool_call
                _look_at_effect(meta)
                meta["fail_key"] = _counted_as(call)
                _read_streak(meta)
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

    async def _prepare_lookahead_member(
        meta: dict[str, Any],
        *,
        write_batch: bool = False,
    ) -> tuple[bool, bool]:
        """Validate a parallel batch candidate without emitting premature UI/checkpoint events.

        Returns ``(paused_at_hook, ready_for_exec)``.
        """
        safe_key = "parallel_write_safe" if write_batch else "parallel_safe"
        if not await _ask_hooks(meta) or not meta[safe_key]:
            return False, False
        await _run_preflight_and_manifest(meta)
        if meta["pre_wait"] is not None:
            return False, False
        if await _reach_safe_point(meta, batch_member=True):
            return True, False
        return False, True

    pending_verify_tasks: set[asyncio.Task[Any]] = set()
    write_keyed_lock = KeyedLock()

    def _current_cache_session_id() -> str:
        try:
            from openprogram.state.facts.execution import current_session_id

            return current_session_id() or "_default"
        except Exception:
            return "_default"

    async def _run_tool(
        meta: dict[str, Any],
        on_update: Any,
        *,
        defer_verify: bool = False,
    ) -> tuple[Any, asyncio.Task[Any] | None]:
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
        cache_session_id = _current_cache_session_id()

        cache_enabled = os.environ.get("OPENPROGRAM_TOOL_CACHE", "").strip().lower() not in {
            "0",
            "false",
            "off",
        }
        cache = get_session_tool_cache()
        preapproved_wait_id = meta["preapproved_wait_id"]
        # Real builtin ``read`` handles branch-scoped unchanged-file deduplication
        # via ``read_tracking``; caching its output in SessionToolResultCache would
        # replay full text instead of stubs or serve a stale stub after compaction.
        is_builtin_read = tool.name == "read" and getattr(tool, "_runtime_implementation", None) is not None
        # Only the known file reads can be checked against a saved stamp.
        file_cache = bool(
            cache_enabled and cache_session_id and tool.name in READ_ONLY_TOOLS and not is_builtin_read
        )
        # A lookup may run beside another tool without being a reusable read.
        # Check the current permission before substituting a result for execution.
        reusable = (
            (file_cache or speculative_pool is not None)
            and meta["parallel_safe"] and meta["reads_only"]
            and meta["pre_wait"] is None and preapproved_wait_id is None
        )
        if reusable:
            try:
                reusable = not wants_approval(tool, call.checked)
                if reusable and getattr(tool, "_permission_managed", False):
                    from openprogram.runtime.agent.turns.request import get_turn_request
                    from openprogram.runtime.tool_calls.limits import refused_unasked

                    request = get_turn_request()
                    reusable = request is not None and refused_unasked(tool, request, tool_call.id, call.checked) is None
            except Exception:
                # Let the normal approval wrapper decide, as for an early read.
                _log.debug("read reuse not established for %s", tool.name, exc_info=True)
                reusable = False

        # Join an early read before reserving its files. Otherwise an earlier
        # waiting writer could sit between this reader and the read it joins.
        early = (
            await speculative_pool.consume(tool_call.id, tool.name, call.checked)
            if speculative_pool is not None and reusable
            else None
        )
        cacheable = file_cache and reusable and early is None
        write_targets: tuple[_WriteTarget, ...] | None = meta.get("write_targets")
        lock_ctx = (
            write_keyed_lock.acquire([target.key for target in write_targets])
            if write_targets
            else contextlib.nullcontext()
        )
        speculative_verify_task: asyncio.Task[Any] | None = None
        async with lock_ctx:
            # A writer must not slip between producing the result and capturing
            # the state against which a later cache hit will be validated.
            async with call.reserve(cancel_event) if cacheable else contextlib.nullcontext():
                cached_hit = await cache.aget(cache_session_id, tool.name, call.checked) if cacheable else None
                call.raise_if_stopped()
                resources.check_stop(cancel_event)
                if isinstance(cached_hit, AgentToolResult):
                    result = call.answer(cached_hit)
                else:
                    from openprogram.state.trace_context import traced_span

                    eff_verify_name = call.named.tool_call.name if call.named is not None else tool_call.name
                    if eff_verify_name in _POST_EDIT_VERIFY_TOOLS:
                        from openprogram.runtime.verification import defer_inline_post_edit_diagnostics

                        diag_scope = defer_inline_post_edit_diagnostics()
                    else:
                        diag_scope = contextlib.nullcontext()
                    with traced_span(
                        "gen_ai.execute_tool",
                        {
                            "gen_ai.operation.name": "execute_tool",
                            "gen_ai.tool.name": str(tool.name),
                            "gen_ai.tool.call.id": str(tool_call.id),
                        },
                    ) as tool_span, diag_scope:
                        if preapproved_wait_id:
                            from openprogram.runtime.agent.engine_link import preapproved_wait
                            with preapproved_wait(preapproved_wait_id):
                                result = await call.execute(cancel_event, on_update, timeout=timeout)
                        elif early is not None:
                            result = await call.answer_from(*early)
                        else:
                            result = await call.execute(cancel_event, on_update, timeout=timeout)
                        if result is not None:
                            tool_span.set_attribute("gen_ai.tool.is_error", bool(result.is_error))
                    if (
                        cacheable
                        and result is not None
                        and not result.is_error
                        and not (isinstance(result.details, dict) and result.details.get("unchanged_stub"))
                    ):
                        await cache.aput(cache_session_id, tool.name, call.checked, result)

            if is_mutating_tool(tool_call.name, call.checked) or not meta["beside_others"]:
                await cache.ainvalidate_for_tool_call(
                    cache_session_id,
                    tool_call.name,
                    call.checked,
                    force=not meta["beside_others"],
                )
                spec_verify_on = os.environ.get(
                    "OPENPROGRAM_SPECULATIVE_POST_EDIT_VERIFY", "1"
                ).strip().lower() not in {"0", "false", "off"}
                eff_verify_name = call.named.tool_call.name if call.named is not None else tool_call.name
                eff_verify_args = call.named.checked if call.named is not None else tool_call.arguments
                if (
                    not defer_verify
                    and spec_verify_on
                    and result is not None
                    and not getattr(result, "is_error", False)
                    and eff_verify_name in _POST_EDIT_VERIFY_TOOLS
                    and not (isinstance(getattr(result, "details", None), dict) and result.details.get("remote"))
                ):
                    with contextlib.suppress(Exception):
                        budget_s = _verify_wait_budget_s()
                        speculative_verify_task = asyncio.create_task(
                            _run_speculative_verify_job(
                                eff_verify_name,
                                eff_verify_args,
                                result,
                                cache_session_id or None,
                                budget_s,
                            )
                        )
                        speculative_verify_task.add_done_callback(_consume_verify_task_exc)
                        pending_verify_tasks.add(speculative_verify_task)
                        speculative_verify_task.add_done_callback(pending_verify_tasks.discard)
        return result, speculative_verify_task

    async def _run_prepared_call(
        meta: dict[str, Any],
        *,
        defer_verify: bool = False,
    ) -> dict[str, Any]:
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
                    result = AgentToolResult(
                        content=[TextContent(type="text", text=failure_policy.refusal_text(
                            meta["streak"], (failure_results or {}).get(meta["fail_key"]),
                        ))],
                        details={},
                        is_error=True,
                    )
                else:
                    result, speculative_verify_task = await _run_tool(
                        meta, on_update, defer_verify=defer_verify,
                    )
                    # Part of the call, so a stop meanwhile puts the call on record as stopped.
                    output_tool = call.named.tool if call.named is not None else call.tool
                    result = await fit_images(_validate_tool_output_result(output_tool, result))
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
        """Commit one completed call strictly in index order. Returns True if paused.

        The tool has run. A stop while a verifier or a hook looks at its result
        ends that, puts the result on record as it is, and is raised then.
        """
        stop: asyncio.CancelledError | None = None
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
        # What a failure is compared by: the host adds what differs per call, such as the path a long result is saved to.
        returned = result
        if meta["task_note"]:
            result = result.model_copy(update={"content": [*(result.content or []), TextContent(text=meta["task_note"])]})
        eff_verify_name = call.named.tool_call.name if call.named is not None else tool_call.name
        eff_verify_args = call.named.checked if call.named is not None else tool_call.arguments
        if (
            not outcome_rec.get("verify_handled")
            and not result.is_error
            and eff_verify_name in _POST_EDIT_VERIFY_TOOLS
            and not (isinstance(result.details, dict) and result.details.get("remote"))
        ):
            try:
                from openprogram.runtime.verification import run_post_edit_verifiers

                reports: list[Any] = []
                speculative_verify_task = outcome_rec.get("speculative_verify_task")
                if speculative_verify_task is not None:
                    try:
                        wait_s = _verify_wait_budget_s()
                        reports = await asyncio.wait_for(asyncio.shield(speculative_verify_task), timeout=wait_s)
                    except asyncio.TimeoutError:
                        _log.debug("post-edit verifier continuing asynchronously for %s", eff_verify_name)
                        reports = []
                else:
                    reports = await run_post_edit_verifiers(eff_verify_name, eff_verify_args, result)
                result = _attach_verification_diag(result, reports)
            except Exception:
                _log.debug("post-edit verification skipped for %s", eff_verify_name, exc_info=True)
            except asyncio.CancelledError as cancelled:
                stop = cancelled
        result = _rewrite_tool_result(tool_call, result, attached, call.named)
        if stop is None:
            try:
                result = await call.ask_after(result)
            except asyncio.CancelledError as cancelled:
                stop = cancelled
        result = call.finish(result)
        if not skipped_repeat:
            eff_policy_tool = call.named.tool if call.named is not None else call.tool
            eff_policy_name = call.named.tool_call.name if call.named is not None else tool_call.name
            eff_policy_args = call.named.checked if call.named is not None else call.checked
            if execution.started and failure_policy.may_change_state(
                eff_policy_tool, eff_policy_args, failed=result.is_error,
            ):
                failure_policy.clear_after_change(repeat_failures, meta["fail_key"])
            if result.is_error and not execution.automatic_refusal:
                failure_policy.count_failure(
                    repeat_failures, failure_results, meta["fail_key"], result_digest(returned), text_of(result),
                )
            else:
                repeat_failures.pop(meta["fail_key"], None)
                failure_policy.clear_after_wait(repeat_failures, eff_policy_name, eff_policy_args)
            if failure_results is not None:
                failure_policy.keep_counted(repeat_failures, failure_results)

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
                "failure_results": {key: dict(kept) for key, kept in (failure_results or {}).items()},
                "tool_call_ids": [str(call.id) for call in tool_calls],
            }
            if defer_stop or stop is not None:
                after_payload["defer_stop"] = True
            paused = bool(await safe_point_hook("tool.after", after_payload))
        results.append(tool_result_msg)
        ev_stream.push(AgentEventMessageStart(message=tool_result_msg))
        ev_stream.push(AgentEventMessageEnd(message=tool_result_msg))
        if stop is not None:
            raise stop
        return paused

    async def _keep_ended(outcomes: list[dict[str, Any]], *, within: float | None = None) -> None:
        """Put the calls of a group that had ended when the run was stopped on record, in call order.

        Nothing raised here replaces the stop. ``within`` is how many seconds
        this may take, for a stop that is cut a second time when it is slow.
        """
        async def commit() -> None:
            for out in outcomes:
                if out["status"] == "ok":
                    try:
                        await _commit_outcome(out, defer_stop=True)
                    except Exception:
                        _log.warning("a finished call is not on record at the stop", exc_info=True)

        task = asyncio.create_task(commit())
        try:
            await asyncio.wait({task}, timeout=within)
        except asyncio.CancelledError:
            pass  # cut a second time; the caller raises the stop
        finally:
            task.cancel()

    def _is_batchable_after_prepare(meta: dict[str, Any], *, write_batch: bool = False) -> bool:
        call: GuardedToolCall = meta["call"]
        safe_key = "parallel_write_safe" if write_batch else "parallel_safe"
        return (
            meta[safe_key]
            and not call.stopped
            and not call.denied
            and meta["pre_wait"] is None
            and meta["preapproved_wait_id"] is None
        )

    hook_stopped = False
    hook_stop_reason: str | None = None

    cursor = start_index
    n_calls = len(tool_calls)
    # The call that ended a group's lookahead. Its hooks may have been asked,
    # so it runs next as it is; its permission is looked at again.
    carried: dict[str, Any] | None = None
    while cursor < n_calls:
        raise_if_stopped()
        if carried is not None:
            first_meta, carried = carried, None
            _read_streak(first_meta)
        else:
            first_meta = _resolve_meta(cursor)
        if await _prepare_for_execution(first_meta):
            stop_at_safe_point = True
            break

        batch: list[dict[str, Any]] = [first_meta]
        is_write_batch = False
        stop_after_batch = False
        if _is_batchable_after_prepare(first_meta, write_batch=False):
            look = cursor + 1
            while look < n_calls and len(batch) < _MAX_PARALLEL_READ_TOOLS:
                nxt = _resolve_meta(look)
                paused = ready = False
                lookups = sum(not member["reads_only"] for member in batch)
                if nxt["parallel_safe"] and (nxt["reads_only"] or lookups < _MAX_PARALLEL_LOOKUPS):
                    paused, ready = await _prepare_lookahead_member(nxt, write_batch=False)
                if paused:
                    stop_after_batch = True
                    break
                if not ready or not _is_batchable_after_prepare(nxt, write_batch=False):
                    carried = nxt
                    break
                _push_tool_start(nxt)
                batch.append(nxt)
                look += 1
        elif _is_batchable_after_prepare(first_meta, write_batch=True):
            is_write_batch = True
            batch_targets: list[_WriteTarget] = list(first_meta["write_targets"])
            look = cursor + 1
            while look < n_calls and len(batch) < _MAX_PARALLEL_WRITE_TOOLS:
                nxt = _resolve_meta(look)
                paused = ready = False
                nxt_targets = nxt["write_targets"]
                if (
                    nxt["parallel_write_safe"]
                    and nxt_targets is not None
                    and not _write_targets_overlap(nxt_targets, batch_targets)
                ):
                    paused, ready = await _prepare_lookahead_member(nxt, write_batch=True)
                if paused:
                    stop_after_batch = True
                    break
                if (
                    not ready
                    or not _is_batchable_after_prepare(nxt, write_batch=True)
                    or nxt["write_targets"] is None
                    or _write_targets_overlap(nxt["write_targets"], batch_targets)
                ):
                    carried = nxt
                    break
                _push_tool_start(nxt)
                batch.append(nxt)
                batch_targets.extend(nxt["write_targets"])
                look += 1

        if len(batch) >= 2 and is_write_batch:
            tasks = [asyncio.create_task(_run_prepared_call(m, defer_verify=True)) for m in batch]
            try:
                await asyncio.wait(tasks)
            except BaseException:
                ended = []
                for t in tasks:
                    if t.done() and not t.cancelled() and t.exception() is None:
                        rec = t.result()
                        rec["verify_handled"] = True
                        ended.append(rec)
                    else:
                        t.cancel()
                await _keep_ended(ended, within=_KEEP_AT_STOP_S)
                await asyncio.gather(*tasks, return_exceptions=True)
                raise

            first_err_idx = next(
                (i for i, t in enumerate(tasks) if t.cancelled() or t.exception() is not None),
                None,
            )
            if first_err_idx is not None:
                ended = []
                for t in tasks:
                    if t.done() and not t.cancelled() and t.exception() is None:
                        rec = t.result()
                        rec["verify_handled"] = True
                        ended.append(rec)
                await _keep_ended(ended, within=None)
                tasks[first_err_idx].result()

            outcomes = [t.result() for t in tasks]
            for out in outcomes:
                out["verify_handled"] = True

            # Coalesced post-edit verification runs once after all writes in the batch settle.
            verify_stop: asyncio.CancelledError | None = None
            verifiable: list[tuple[int, str, Any]] = []
            for idx, out in enumerate(outcomes):
                if out["status"] != "ok" or out["result"].is_error:
                    continue
                if isinstance(out["result"].details, dict) and out["result"].details.get("remote"):
                    continue
                out_call: GuardedToolCall = out["meta"]["call"]
                v_name = out_call.named.tool_call.name if out_call.named is not None else out_call.tool_call.name
                v_args = out_call.named.checked if out_call.named is not None else out_call.tool_call.arguments
                if v_name in _POST_EDIT_VERIFY_TOOLS:
                    verifiable.append((idx, v_name, v_args))
            if verifiable:
                verify_task: asyncio.Task[Any] | None = None
                try:
                    edits = [
                        (v_name, v_args, outcomes[idx]["result"])
                        for idx, v_name, v_args in verifiable
                    ]
                    cache_sid = _current_cache_session_id()
                    spec_verify_on = os.environ.get(
                        "OPENPROGRAM_SPECULATIVE_POST_EDIT_VERIFY", "1"
                    ).strip().lower() not in {"0", "false", "off"}
                    wait_s = _verify_wait_budget_s()
                    reports: list[Any] = []
                    if spec_verify_on:
                        verify_task = asyncio.create_task(
                            _run_coalesced_verify_job(edits, cache_sid or None, wait_s)
                        )
                        verify_task.add_done_callback(_consume_verify_task_exc)
                        pending_verify_tasks.add(verify_task)
                        verify_task.add_done_callback(pending_verify_tasks.discard)
                        try:
                            reports = await asyncio.wait_for(asyncio.shield(verify_task), timeout=wait_s)
                        except asyncio.TimeoutError:
                            _log.debug("post-edit verifier continuing asynchronously for write batch")
                            reports = []
                    else:
                        reports = await _run_coalesced_verify_job(edits, cache_sid or None, wait_s)
                    last_idx = verifiable[-1][0]
                    outcomes[last_idx]["result"] = _attach_verification_diag(
                        outcomes[last_idx]["result"], reports,
                    )
                except Exception:
                    _log.debug("coalesced post-edit verification skipped for write batch", exc_info=True)
                except asyncio.CancelledError as cancelled:
                    verify_stop = cancelled
                    if verify_task is not None and not verify_task.done():
                        verify_task.cancel()

            if verify_stop is not None:
                await _keep_ended(outcomes, within=_KEEP_AT_STOP_S)
                raise verify_stop

            for idx, out in enumerate(outcomes):
                paused = await _commit_outcome(out, defer_stop=(idx < len(outcomes) - 1))
                stop_at_safe_point = stop_at_safe_point or paused
                if out["meta"]["call"].stopped:
                    hook_stopped = True
                    hook_stop_reason = out["meta"]["call"].stop_reason
        elif len(batch) >= 2:
            tasks = [asyncio.create_task(_run_prepared_call(m)) for m in batch]
            # Results are put on record in call order, each as soon as it and
            # those before it are there: a read of 5 ms is shown and stored
            # while a search beside it still runs.
            taken = 0
            try:
                for idx, task in enumerate(tasks):
                    await asyncio.wait({task})
                    out = task.result()  # what stopped one call stops the run, once all have ended
                    taken = idx + 1
                    try:
                        paused = await _commit_outcome(out, defer_stop=(idx < len(tasks) - 1))
                    except Exception:
                        await asyncio.wait(tasks)  # a result that cannot be recorded cuts no other call
                        raise
                    stop_at_safe_point = stop_at_safe_point or paused
                    if out["meta"]["call"].stopped:
                        hook_stopped = True
                        hook_stop_reason = out["meta"]["call"].stop_reason
            except BaseException as stopped:
                # Did a call end the run, or was this whole step stopped?
                own = asyncio.current_task()
                by_call = taken < len(tasks) and tasks[taken].done() and not (own and own.cancelling()) and (
                    tasks[taken].cancelled() or tasks[taken].exception() is stopped)
                if by_call:
                    try:
                        await asyncio.wait(tasks)
                    except asyncio.CancelledError:
                        by_call = False  # stopped meanwhile; ``stopped`` is raised below
                ended = [t.result() for t in tasks[taken:]
                         if t.done() and not t.cancelled() and t.exception() is None]
                for t in tasks:
                    t.cancel()
                await _keep_ended(ended, within=None if by_call else _KEEP_AT_STOP_S)
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
        else:
            out = await _run_prepared_call(first_meta)
            if await _commit_outcome(out):
                stop_at_safe_point = True
            if first_meta["call"].stopped:
                hook_stopped = True
                hook_stop_reason = first_meta["call"].stop_reason

        if hook_stopped or stop_at_safe_point:
            break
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
