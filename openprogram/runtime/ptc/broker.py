"""Fail-closed broker between the Python that ``ptc_execute`` runs and the tools of its turn.

The code runs in a sandbox and asks for a tool over the wire; the broker makes
the call on the host. It is a tool call like the model's own
(``runtime.tool_calls``): the hooks are asked about it, the active skill and
the sub-agent envelope hold it, and its result is screened before the code
reads it. One thing differs. Approvals are settled before a tool starts, and
``ptc_execute`` has started, so a call that needs an answer is refused.

The model reads what the code returns, not the results the code read. So a
warning about an inner result is attached to the result of ``ptc_execute``,
and a hook that ends the run at an inner call ends it for the turn.

The calls are the snippet's and end with it, however it ends. Whoever reads
its requests only waits for them.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import uuid
from typing import Any, Iterable, Mapping

from openprogram.host.cancellation import Cancelled, stop_was_asked_for
from openprogram.models.providers.types import AgentToolResult, TextContent, ToolCall
from openprogram.runtime.agent.loop import hooks
from openprogram.runtime.permissions import refusal
from openprogram.runtime.ptc.protocol import MAX_BATCH_CONCURRENCY, MAX_OPS, MAX_OUTPUT_BYTES
from openprogram.runtime.tool_calls.call import GuardedToolCall, current_call
from openprogram.runtime.tool_calls.limits import refused_unasked
from openprogram.runtime.tool_calls.screening import screen, text_of

_log = logging.getLogger(__name__)

#: How long a call that is stopped with its code may take to end before the code's answer goes out without it.
SECONDS_TO_END = 2.0


class PTCToolError(RuntimeError):
    """Raised or returned when a programmatic tool call is refused or invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _failure(code: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": code, "message": message}


def _bounded(text: str) -> str:
    encoded = text.encode("utf-8", errors="replace")
    if len(encoded) <= MAX_OUTPUT_BYTES:
        return text
    return encoded[:MAX_OUTPUT_BYTES].decode("utf-8", errors="ignore") + "\n...(truncated)"


def _payload(result: AgentToolResult, as_returned: AgentToolResult) -> dict[str, Any]:
    """``result`` as the code reads it; ``as_returned`` is what the tool gave before it was screened."""
    details = dict(result.details) if isinstance(result.details, dict) else {}
    if text_of(result) != text_of(as_returned):
        # What was taken out of the text may still be in the data beside it.
        own = as_returned.details if isinstance(as_returned.details, dict) else {}
        details = {key: value for key, value in details.items() if key not in own}
    payload = {
        "ok": not result.is_error,
        "is_error": bool(result.is_error),
        "text": _bounded(text_of(result)),
        "details": details,
    }
    taint = details.get("taint")
    if isinstance(taint, dict):
        payload["taint"] = {"trust": taint.get("trust"), "source": taint.get("source")}
    return payload


class PTCToolBroker:
    """Makes the tool calls of one snippet, singly or in batches, and answers each with plain data."""

    def __init__(
        self,
        tools: Mapping[str, Any],
        *,
        req: Any = None,
        max_ops: int = MAX_OPS,
        max_concurrency: int = MAX_BATCH_CONCURRENCY,
        allow_unscoped: bool = False,
    ) -> None:
        self._tools = dict(tools)
        self._req = req
        self._max_ops = max(1, int(max_ops))
        self._max_concurrency = max(1, int(max_concurrency))
        self._allow_unscoped = bool(allow_unscoped)
        self._ops_used = 0
        self._semaphore = asyncio.Semaphore(self._max_concurrency)
        # The call whose tool runs the code, and everything bound around it: session, stop signal,
        # envelope, usage. Whoever reads the code's requests may have none of it, or an earlier
        # turn's (the reader of a warm worker lives on from the run that started it).
        self._parent = current_call()
        self._context = contextvars.copy_context()
        self._tasks: set[asyncio.Task[dict[str, Any]]] = set()
        self._at_work: list[GuardedToolCall] = []
        self._over = False
        #: The tools that were at work when the code ended, and were stopped with it.
        self.cut_short: list[str] = []

    @property
    def ops_used(self) -> int:
        return self._ops_used

    def _reserve_ops(self, count: int) -> None:
        if self._over:
            raise PTCToolError("PTC_STOPPED", "the code that made this call has ended")
        if self._ops_used + count > self._max_ops:
            raise PTCToolError(
                "PTC_MAX_OPS_EXCEEDED",
                f"programmatic tool call limit exceeded ({self._ops_used + count} > {self._max_ops})",
            )
        self._ops_used += count

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        self._reserve_ops(1)
        return await asyncio.shield(self._start(name, arguments))

    async def call_batch(
        self,
        calls: Iterable[tuple[str, dict[str, Any] | None]],
    ) -> list[dict[str, Any]]:
        items = list(calls)
        if not items:
            return []
        self._reserve_ops(len(items))
        answers = await asyncio.shield(
            asyncio.gather(*(self._start(name, args) for name, args in items), return_exceptions=True))
        return [
            _failure(type(answer).__name__, str(answer)) if isinstance(answer, BaseException) else answer
            for answer in answers
        ]

    def stop_calls(self) -> None:
        """Stop the calls still running and take no more: the code has ended, and nothing reads their answers."""
        if self._over:
            return
        self._over = True
        self.cut_short = [call.tool_call.name for call in self._at_work]
        for task in self._tasks:
            task.cancel()

    async def end_calls(self) -> None:
        """Stop the calls still running, and give each a moment to end."""
        self.stop_calls()
        if not self._tasks:
            return
        _, late = await asyncio.wait(tuple(self._tasks), timeout=SECONDS_TO_END)
        if late:
            _log.warning("%d tool call(s) still running after the code that made them", len(late))

    def _start(self, name: str, arguments: Any) -> asyncio.Task[dict[str, Any]]:
        task = asyncio.get_running_loop().create_task(
            self._execute_one(name, arguments), context=self._context.copy(),
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _execute_one(self, name: str, arguments: Any) -> dict[str, Any]:
        tool = self._tools.get(name)
        if tool is None:
            return _failure("unknown_tool", f"unknown tool: {name}")
        if arguments is not None and not isinstance(arguments, dict):
            return _failure(
                "invalid_arguments",
                f"tool {name!r} requires a dict of arguments, got {type(arguments).__name__}",
            )
        if self._req is None and not self._allow_unscoped:
            return _failure("PTC_UNSCOPED_DENIED", f"missing permission context for {name}")
        if self._parent is not None and self._parent.stopped:
            return _failure("PTC_HOOK_STOPPED", self._parent.stop_reason or "a hook ended this run")
        call_id = f"ptc_{uuid.uuid4().hex[:12]}"
        offered = tuple(self._tools.values())
        # The model writes here what it writes on its own calls; its task moves with those only.
        bare = hooks.without_call_arguments(offered, tool, dict(arguments or {}))
        call = GuardedToolCall(
            tool, ToolCall(id=call_id, name=name, arguments=bare),
            occurrence_id=call_id, tools=offered, parent=self._parent, origin="tool",
        )
        self._at_work.append(call)
        try:
            failure, answer = await self._run(call)
        except Cancelled:
            return _failure("PTC_STOPPED", "the run was stopped")
        except asyncio.CancelledError:
            # The observers hear of no end when the run was stopped, as for the model's own calls.
            signal = self._parent.cancel_event if self._parent is not None else None
            if not stop_was_asked_for(signal, call.raise_if_stopped):
                call.report(call.finish(_said("stopped with the code that made this call")))
            raise
        finally:
            self._at_work.remove(call)
        session_id = getattr(self._req, "session_id", None)
        result = call.finish(await call.ask_after(
            screen(call.tool_call, answer, session_id=str(session_id) if session_id else None)))
        call.report(result)
        return _payload(result, answer) if failure is None else _failure(failure, _bounded(text_of(result)))

    async def _run(self, call: GuardedToolCall) -> tuple[str | None, AgentToolResult]:
        """``(None, result)`` of the tool, or what kept it from giving one: a code for it, and what to say."""
        name = call.tool_call.name
        try:
            async with self._semaphore:
                call.raise_if_stopped()
                await call.ask()
                if self._req is not None and not call.denied and call.problem is None and not call.stopped:
                    refused = refused_unasked(call.tool, self._req, call.tool_call.id, call.checked)
                    if refused is not None:
                        return self._refused(name, refused)
                ended = await call.admit()
                if ended is not None:
                    return "PTC_HOOK_STOPPED", ended
            # Waiting on an overlapping file consumes no execution slot.
            # The broker has already refused anything requiring user input.
            signal = self._parent.cancel_event if self._parent is not None else None
            async with call.reserve(signal), self._semaphore:
                if self._parent is not None and self._parent.stopped:
                    return "PTC_HOOK_STOPPED", _said(self._parent.stop_reason or "a hook ended this run")
                return None, await call.execute(signal, off_loop=True)
        except refusal.Refused as refused:
            if refused.refusal.layer == "hook":
                return "PTC_GATE_DENIED", refused.result(mode=getattr(self._req, "permission_mode", None))
            return self._refused(name, refused.refusal)
        except (Cancelled, asyncio.CancelledError, KeyboardInterrupt, SystemExit, GeneratorExit):
            raise
        except BaseException as exc:
            # A suspended function is a BaseException too. The code cannot wait for it to go on.
            if call.problem is not None:
                return "invalid_arguments", _said(str(exc))
            _log.warning("PTC tool %r execution failed", name, exc_info=True)
            return type(exc).__name__, _said(str(exc) or type(exc).__name__)

    def _refused(self, name: str, refused: refusal.Refusal) -> tuple[str, AgentToolResult]:
        from openprogram.runtime.permissions.audit import log_permission_denied

        log_permission_denied(
            str(getattr(self._req, "session_id", None) or ""), name, refused.layer, refused.code,
        )
        return f"PTC_PERMISSION_{refused.code}", refusal.tool_result(
            refused, mode=getattr(self._req, "permission_mode", None),
        )


def _said(text: str) -> AgentToolResult:
    return AgentToolResult(content=[TextContent(text=text)], details={}, is_error=True)
