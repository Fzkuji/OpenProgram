"""One tool call, held to everything the host asks of it before and after the tool runs.

Whoever makes calls decides when one runs; what a call has to pass is decided
here, in steps taken in this order::

    call = GuardedToolCall(tool, tool_call)
    await call.ask()                        # the tool.before hooks
    stopped = await call.admit()            # raises whatever keeps it from running
    result = await call.execute(cancel)     # the tool; only an admitted call runs
    result = screening.screen(call.tool_call, result)
    result = await call.ask_after(result)   # what the hooks say of the result
    result = call.finish(result)            # what the hooks said about this call
    call.report(result)                     # tool.after, tool.failed

Permission is not one of the steps. A tool of a turn carries it in its own
``execute`` (``runtime.permissions.approvals``), so it holds whoever calls.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import time
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Iterator, Sequence

from openprogram.host.cancellation import Cancelled, OwnWorkCancelled, run_was_stopped
from openprogram.models.providers.failures.errors import raise_if_cancelled
from openprogram.models.providers.schema.validation import validate_tool_arguments
from openprogram.models.providers.shared import tool_attachments
from openprogram.models.providers.types import AgentToolResult, TextContent, Tool, ToolCall
from openprogram.runtime.events import emit_safe, get_event_bus, make_event
from openprogram.runtime.events.hook_protocol import (
    MAX_HOOK_CONTEXT_CHARS,
    HookDirective,
    clear_call_hook_directives,
    get_hook_directives,
    merge_hook_directives,
    set_call_hook_directives,
)
from openprogram.runtime.events.tool_gate import decide_tool_gate_detail_async
from openprogram.runtime.permissions import refusal, tool_profiles
from openprogram.runtime.permissions.execution import ToolExecution, current_execution, mark_started
from openprogram.runtime.tool_calls import identity, limits, resources, unreported
from openprogram.runtime.tool_calls.screening import text_of
from openprogram.runtime.tool_calls.threads import run_in_thread
from openprogram.state.store.snapshot import read_tracking

_log = logging.getLogger(__name__)


async def _nothing_to_record() -> None:
    return None


def _no_update(*_args: Any, **_kwargs: Any) -> None:
    return None


def _misnamed_secret(arguments: Any) -> str:
    """What is wrong with a call that names a hidden secret the reply could not be given back.

    Only the module that hides them can tell; not loaded, no reply came through it."""
    redaction = sys.modules.get("openprogram.models.providers.request_hygiene.redaction")
    return redaction.misnamed_placeholder(arguments) if redaction is not None else ""


class GuardedToolCall:
    """A call of ``tool`` as ``tool_call`` asks for it (``tool`` is ``None`` when there is no such tool).

    ``arguments`` is what the tool takes when that is not exactly what the
    call carries (an alias rewritten to the tool's own names). ``tools`` is
    what the caller may call, which is all that code run by this tool may
    call. ``on_start`` is awaited once, right before the call takes effect,
    to put on record that it started.

    ``parent`` is the call whose tool makes this one. The model reads the
    parent's result and not this one's, so what is attached to this result
    is handed up, and a hook that ends the run here ends the parent's.

    ``raise_if_stopped`` raises when the run this call belongs to was
    stopped. Left out, it is the parent's, or else the stop of the code that
    makes the call.

    A tool may run the tool its arguments name (``program`` runs a Program).
    ``named`` is then that call, and this one is held to both: the hooks are
    asked about each, the arguments have to pass each schema, and each is
    told how it ended. It is one call of the model all the same: counted
    once, on record once, and the named tool is given the id of the call that
    named it. The tool makes it with ``await
    current_call().named.execute(...)``. ``_ready_named`` on the tool says how
    a tool it names runs here (a turn gives a Program a process of its own).
    """

    def __init__(
        self,
        tool: Any,
        tool_call: ToolCall,
        *,
        arguments: Any = None,
        occurrence_id: str = "",
        tools: Sequence[Any] = (),
        parent: "GuardedToolCall | None" = None,
        origin: str = "agent",
        loaded: Any = None,
        on_start: Callable[[], Awaitable[None]] | None = None,
        raise_if_stopped: Callable[[], None] | None = None,
    ) -> None:
        self.tool = tool
        self.tool_call = tool_call
        self.occurrence_id = occurrence_id
        self.tools = tuple(tools)
        self.parent = parent
        self.execution = ToolExecution(on_start or _nothing_to_record)
        self.raise_if_stopped = raise_if_stopped or (
            parent.raise_if_stopped if parent is not None else raise_if_cancelled)
        #: The stop signal the tool was given, for the calls it makes in turn.
        self.cancel_event: asyncio.Event | None = None
        #: The arguments as the tool's schema takes them, or why it does not take them.
        self.checked: Any = None
        self.problem: Exception | None = None
        #: The call of the tool this one names, or ``None``.
        self.named: GuardedToolCall | None = None
        self._named_outer_allows: bool = True
        #: What the ``tool.before`` hooks answered.
        self.denial: str | None = None
        self.denied_by: str | None = None
        self.directive: HookDirective | None = None
        self.rewritten = False
        self._origin = origin
        self._loaded = loaded
        self._asked = False
        self._admitted = False
        #: An early start's: when the tool ran, and what it read, to be counted as seen.
        self._early = False
        self._ran: tuple[float, float] | None = None
        self._has_read: read_tracking.Held = []
        #: When the early start ran whose result this call was given.
        self._ran_early: tuple[float, float] | None = None
        self._stop: str | None = None
        self._from_below: list[str] = []
        #: What the hooks asked after the tool ran want the model to know.
        self._said_after: list[str] = []
        self._check(tool_call.arguments if arguments is None else arguments)

    def _check(self, arguments: Any) -> None:
        self.checked, self.problem, self.named, self._named_outer_allows = arguments, None, None, True
        if self.tool is None:
            return
        try:
            self.checked = validate_tool_arguments(
                Tool(name=self.tool.name, description=self.tool.description, parameters=self.tool.parameters),
                self.tool_call.model_copy(update={"arguments": arguments}),
            )
        except Exception as exc:
            self.problem = exc
            unread = self.tool_call.unreadable
            if unread is not None and (misnamed := _misnamed_secret(unread.text)):
                self.problem = ValueError(f"{exc}\n\n{misnamed}")
            return
        if self.parent is None:
            misnamed = _misnamed_secret(self.checked)
            if misnamed:
                self.problem = ValueError(misnamed)
                return
        other = tool_profiles.named_call(self.tool.name, self.checked)
        if other is None:
            return
        ancestors: set[str] = {self.tool.name}
        ancestor = self.parent
        while ancestor is not None:
            if ancestor.tool is not None:
                ancestors.add(ancestor.tool.name)
            ancestor = ancestor.parent
        if other.tool.name in ancestors:
            return
        self._named_outer_allows = bool(other.outer_allows)
        ready = getattr(self.tool, "_ready_named", None)
        inner_tool = other.tool if ready is None else ready(other.tool)
        if (
            ready is None
            and not other.outer_allows
            and getattr(self.tool, "_permission_managed", False)
            and not getattr(inner_tool, "_unavailable_reason", None)
        ):
            while getattr(inner_tool, "_permission_managed", False) and hasattr(inner_tool, "_unwrapped_tool"):
                unwrapped = getattr(inner_tool, "_unwrapped_tool", None)
                if unwrapped is None or unwrapped is inner_tool:
                    break
                inner_tool = unwrapped
        self.named = GuardedToolCall(
            inner_tool,
            ToolCall(id=f"{self.tool_call.id}:{other.tool.name}", name=other.tool.name, arguments=other.arguments),
            occurrence_id=self.occurrence_id, tools=self.tools, parent=self, origin="tool",
        )
        self._named_in = other.held_in
        self._take_checked_of_named()

    def _take_checked_of_named(self) -> None:
        """Keep the named call's arguments as that tool takes them: they are what is approved and what runs."""
        self.checked = {**self.checked, self._named_in: self.named.checked}
        self.problem = self.named.problem

    # -- before the tool runs -------------------------------------------------

    async def ask(self) -> None:
        """Tell the observers of ``tool.before``, ask its gates, and take the input a hook rewrote."""
        self._asked = True
        event = self._before(self.tool_call.arguments)
        get_event_bus().emit(event)  # never raises: handlers are isolated
        if self.tool_call.unreadable is not None:
            return  # the tool will not run, and no hook can judge arguments nobody could read
        self.denial, self.denied_by = await decide_tool_gate_detail_async(event)
        answers = get_hook_directives(event)
        if answers:
            self.directive = merge_hook_directives(answers)
            if self.directive.updated_input is not None and self.denial is None:
                self._rewrite(self.directive.updated_input)
                self._check(self.tool_call.arguments)
                await self._ask_again()
            self._heed_stop()
        if self.named is not None and not self.denied and not self.stopped:
            await self.named.ask()
            if self.named.rewritten and not self.named.denied:
                self._rewrite({self._named_in: self.named.tool_call.arguments})
                self._take_checked_of_named()
                await self._ask_again()
                self._heed_stop()
        if self._named_in_call is self and self.tool is not None:
            self._publish_permission_directives()

    def _publish_permission_directives(self) -> None:
        """Expose ``PreToolUse`` ``ask``/``allow`` directives to permission-managed approval wrappers."""
        call_id = str(self.tool_call.id)
        if self.nested or not getattr(self.tool, "_permission_managed", False):
            clear_call_hook_directives(self.tool, call_id)
            return
        collected: dict[str, HookDirective] = {}
        cursor: GuardedToolCall | None = self
        while cursor is not None:
            if (
                cursor.tool is not None
                and cursor.directive is not None
                and cursor.directive.decision in {"ask", "allow"}
            ):
                existing = collected.get(cursor.tool.name)
                collected[cursor.tool.name] = (
                    cursor.directive
                    if existing is None
                    else merge_hook_directives([existing, cursor.directive])
                )
            cursor = cursor.named
        if collected:
            set_call_hook_directives(self.tool, call_id, collected)
        else:
            clear_call_hook_directives(self.tool, call_id)

    def _rewrite(self, updated: dict[str, Any]) -> None:
        own = self.tool_call.arguments if isinstance(self.tool_call.arguments, dict) else {}
        self.tool_call = self.tool_call.model_copy(update={"arguments": {**own, **updated}})
        self.rewritten = True

    async def _ask_again(self) -> None:
        """Ask the gates about what will now run, its input having been rewritten.

        This answer can refuse, stop, hide or hold the call; it cannot
        rewrite it again.
        """
        event = self._before(self.checked, metadata={"_rewritten": True})
        denial, denied_by = await decide_tool_gate_detail_async(event)
        if denial is not None:
            self.denial, self.denied_by = denial, denied_by
        for answer in get_hook_directives(event):
            answer = HookDirective(
                decision=answer.decision, reason=answer.reason, continue_run=answer.continue_run,
                stop_reason=answer.stop_reason, suppress_output=answer.suppress_output,
                hook_name=answer.hook_name,
            )
            self.directive = merge_hook_directives([answer] if self.directive is None else [self.directive, answer])

    def _heed_stop(self) -> None:
        if self.directive is not None and not self.directive.continue_run:
            self._stop_here(self.directive.stop_reason)

    @property
    def nested(self) -> bool:
        """Whether a tool makes this call for itself: the model asked for that tool, and reads its result.

        The call a tool names is as much the model's as the one it named it in.
        """
        return self._named_in_call.parent is not None

    @property
    def _named_in_call(self) -> "GuardedToolCall":
        """The call whose tool named this one, and this one when none did."""
        call = self
        while call.parent is not None and call.parent.named is call:
            call = call.parent
        return call

    @property
    def denied(self) -> bool:
        """Whether a hook refused this call, or the call it names."""
        return self.denial is not None or (self.named is not None and self.named.denied)

    def _before(self, arguments: Any, metadata: dict[str, Any] | None = None) -> Any:
        return make_event("tool.before", self._origin, self._about(args=arguments), metadata=metadata)

    async def admit(self) -> AgentToolResult | None:
        """Raise what keeps the call from running, or admit it for one execution.

        Returns a result only when a hook ended the run here: the tool does
        not run, and that is not an error.
        """
        ended = self._held_by_hooks()
        if ended is not None:
            return ended
        chain: list[GuardedToolCall] = []
        cursor = self.named
        while cursor is not None:
            chain.append(cursor)
            cursor = cursor.named
        limits.hold_to_limits(
            self.tool, self.tool_call, self.checked, checked=self.problem is None,
            runs=tuple(hop.tool_call.name for hop in chain) if chain else None,
            outer_allows=self._named_outer_allows,
        )
        if not self.tool:
            raise ValueError(f"Tool {self.tool_call.name} not found")
        if self.problem is not None:
            # An argument the named tool does not take says nothing about the schema of this one.
            raise self.problem if self.named is not None else self._with_schema_hint(self.problem)
        self.raise_if_stopped()
        self._admitted = True
        for hop in chain:
            hop._admitted = True
        return None

    def _held_by_hooks(self) -> AgentToolResult | None:
        """Raise what a hook said against the call, or return the result of a run it ended here."""
        name, args = self.tool_call.name, self.tool_call.arguments
        if self.parent is not None and self.parent.stopped and not self.stopped:
            raise refusal.hook(name, args, self.parent.stop_reason or "a hook ended this run")
        if self.denial is not None:
            raise refusal.hook(name, args, self.denial, hook_name=self.denied_by)
        directive = self.directive
        if directive is not None and not directive.continue_run:
            return AgentToolResult(
                content=[TextContent(text=directive.stop_reason or "Stopped by hook directive")],
                details={"hook_stop": True, "stop_reason": directive.stop_reason or ""},
                is_error=False,
            )
        if directive is not None and directive.decision == "ask":
            # Permission-managed top-level calls route "ask" to durable approval waits
            # (and fail closed inside policy._ask_or_nobody if approval is unavailable).
            # Unmanaged tools and nested code calls have no approval wait seam, so fail closed here.
            if self.nested or not getattr(self._named_in_call.tool, "_permission_managed", False):
                raise refusal.hook(
                    name, args, directive.reason or "hook requested explicit approval (fail-closed)",
                    hook_name=directive.hook_name or self.denied_by,
                )
        return self.named._held_by_hooks() if self.named is not None else None

    def _with_schema_hint(self, problem: Exception) -> Exception:
        """A failed argument check of a deferred tool the request had not loaded
        says the schema was not sent and how to load it (Claude Code's
        ``buildSchemaNotSentHint``); any other failure is left as it is. The
        call itself is never held back: valid arguments run (Codex)."""
        from openprogram.runtime import program_host

        hint = program_host.host().schema_hint(self.tool, self._loaded)
        return ValueError(f"{problem}\n\n{hint}") if hint else problem

    def admit_early(self, request: Any) -> bool:
        """Admit a read before its message has ended, when no one has to be told first, is asked or keeps count.

        ``False`` leaves the call for its turn, where every step is taken.
        The call that takes the result (:meth:`answer_from`) takes them too,
        so a passive observer is told of it there, once and in order, and is
        told nothing of a read whose result nobody takes. ``request`` is the
        turn's request, which the tool's permission is decided on.
        """
        if get_event_bus().must_tell_first("tool.before"):
            return False
        if not self.tool or self.problem is not None:
            return False
        try:
            self._admitted = (
                limits.reads_only(self.tool, self.checked)
                and not limits.wants_approval(self.tool, self.checked)
                and limits.leaves_read_uncounted(self.tool, self.tool_call)
                and (not getattr(self.tool, "_permission_managed", False)
                     or limits.refused_unasked(self.tool, request, self.tool_call.id, self.checked) is None)
            )
        except Exception:
            _log.debug("early run of %s not decided; it waits its turn", self.tool_call.name, exc_info=True)
            self._admitted = False
        self._early = self._admitted
        return self._admitted

    # -- the tool -------------------------------------------------------------

    def reserve(self, signal: asyncio.Event | None):
        """Hold a call's file ownership across execution and optional cache publication."""
        return resources.reserve(self._named_in_call.execution, self.tool, self.checked, signal)

    async def execute(
        self,
        cancel_event: asyncio.Event | None = None,
        on_update: Callable[..., None] | None = None,
        *,
        timeout: float | None = None,
        off_loop: bool = False,
    ) -> Any:
        """Run the tool. An admission is for one run, and a stop since then still holds.

        ``off_loop`` is for a caller whose event loop has other work while the
        tool runs: a tool that would hold the loop gets a thread and a loop of
        its own.

        Raises ``OwnWorkCancelled`` for a tool that ended because something it
        had started itself was cancelled: the call failed, nobody stopped the run.
        """
        if not self._admitted:
            raise RuntimeError(f"tool call {self.tool_call.name!r} has not been admitted")
        self._admitted = False
        self.cancel_event = cancel_event
        self.raise_if_stopped()
        resources.check_stop(cancel_event)
        started = time.time()

        async def invoke() -> Any:
            # Permission-managed tools acquire inside the approval wrapper, after any user wait.
            managed = bool(
                getattr(self.tool, "_permission_managed", False)
                or getattr(self._named_in_call.tool, "_permission_managed", False)
            )
            async with contextlib.nullcontext() if managed else self.reserve(cancel_event):
                self.raise_if_stopped()
                if not managed and not self._early:
                    await mark_started()
                    self.raise_if_stopped()
                resources.check_stop(cancel_event)

                def operation():
                    return self.tool.execute(
                        self._named_in_call.tool_call.id, self.checked, cancel_event, on_update or _no_update,
                    )

                async with contextlib.nullcontext(unreported.Call()) if managed else (
                        unreported.recorded(self.tool, self.checked)) as files:
                    if off_loop and getattr(self.tool, "_holds_loop", False):
                        files.result = await run_in_thread(lambda: asyncio.run(operation()))
                    else:
                        files.result = await operation()
                    return files.result

        try:
            with self._running(), read_tracking.held_back(self._has_read) if self._early else contextlib.nullcontext():
                return await (invoke() if timeout is None else asyncio.wait_for(invoke(), timeout=timeout))
        except (Cancelled, asyncio.CancelledError) as cancelled:
            if run_was_stopped(cancel_event, self.raise_if_stopped):
                raise
            raise OwnWorkCancelled(
                f"{self.tool_call.name} did not finish: work it had started itself was cancelled."
            ) from cancelled
        finally:
            self._ran = (started, time.time())
            if self._named_in_call is self and self.tool is not None:
                clear_call_hook_directives(self.tool, str(self.tool_call.id))

    def answer(self, result: Any) -> Any:
        """Give this call the result of the same read, which has run already: the tool does not run again."""
        self._admitted = False
        self.execution.started = True
        return result

    async def answer_from(self, early: "GuardedToolCall", result: Any) -> Any:
        """Give this call the ``result`` of ``early``, the same read started before its turn.

        The model reads it now, so now the files count as read (an edit is
        held to that), and the end of this call says when the tool ran.
        """
        self._ran_early = early._ran
        if early._has_read:
            await asyncio.to_thread(read_tracking.record, early._has_read)
        return self.answer(result)

    @contextlib.contextmanager
    def _running(self) -> Iterator[None]:
        bound = [(variable, variable.set(value)) for variable, value in (
            (current_execution, self.execution),
            (_running_call, self),
            (identity._current_tool_call_occurrence_id, self.occurrence_id or None),
            (identity._tool_call_identity_consumed, not self._keeps_own_record),
            (identity._inside_tool_call_id, self._recorded_inside),
        )]
        try:
            yield
        finally:
            for variable, token in reversed(bound):
                try:
                    variable.reset(token)
                except (ValueError, RuntimeError):
                    _log.debug("%s token already spent or foreign", variable.name, exc_info=True)

    @property
    def _keeps_own_record(self) -> bool:
        """Whether the tool writes the node that stands for this call (an Agent method does)."""
        return bool(getattr(self.tool, "_is_agent_method", False))

    @property
    def _recorded_inside(self) -> str | None:
        """The model's call that a node this tool writes happened in, or ``None`` when the node is that call's."""
        if self._keeps_own_record and not self.nested:
            return None
        call = self
        while call.parent is not None:
            call = call.parent
        return call.tool_call.id

    # -- after the tool ran ---------------------------------------------------

    async def ask_after(self, result: AgentToolResult) -> AgentToolResult:
        """Ask the hooks of a call that ran what the model should know of ``result``.

        A reason to deny and any context go to :meth:`finish`, which attaches
        them; the tool's work stands. A hook may also give the text the model
        reads instead, or end the run here. A call that never started, and one
        the run was stopped under, is not asked about.
        """
        if self.named is not None:
            result = await self.named.ask_after(result)
        kind = "tool.finished_with_error" if result.is_error else "tool.finished"
        bus = get_event_bus()
        if not self.execution.started or not bus.has_gates(kind) \
                or run_was_stopped(self.cancel_event, self.raise_if_stopped):
            return result
        text = text_of(result)
        event = make_event(kind, self._origin, self._about(
            args=self.tool_call.arguments,
            **({"error_text": text} if result.is_error else {"result_text": text})))
        reasons = (await bus.emit_gate_async(event)).reasons
        answers = get_hook_directives(event)
        said = merge_hook_directives(answers) if answers else HookDirective()
        self._said_after += [note for note in (*reasons, said.system_message, said.additional_context)
                             if isinstance(note, str) and note.strip()]
        if said.updated_output is not None:
            result = _marked(result, "hook_updated_output").model_copy(
                update={"content": [TextContent(text=said.updated_output)]})
        if not said.continue_run:
            self._stop_here(said.stop_reason)
        return result

    def finish(self, result: AgentToolResult) -> AgentToolResult:
        """``result`` with what the hooks said about this call: input they
        rewrote is marked, output they hide is replaced, and what they want
        the model to know is attached."""
        if self.named is not None:
            result = self.named.finish(result)
        directive = self.directive
        notes: list[str] = []
        if self.rewritten:
            result = _marked(result, "hook_updated_input")
        if directive is not None:
            if directive.suppress_output:
                result = _marked(result, "hook_suppressed").model_copy(
                    update={"content": [TextContent(text="[output suppressed by hook]")]},
                )
            notes = [note for note in (directive.system_message, directive.additional_context)
                     if isinstance(note, str) and note.strip()]
        notes += [*self._said_after, *self._from_below]
        if self.parent is not None:
            return self._hand_up(result, notes)
        if notes:
            result = result.model_copy(update={
                "details": tool_attachments.with_attachment(result.details, "\n\n".join(notes)),
            })
        return result

    def _hand_up(self, result: AgentToolResult, notes: list[str]) -> AgentToolResult:
        """Give ``notes`` and whatever is attached to ``result`` to the parent, whose result the model reads."""
        attached = tool_attachments.record(result.details)
        if attached is not None:
            notes = [attached["text"], *notes]
            result = result.model_copy(update={"details": {
                key: value for key, value in result.details.items() if key != tool_attachments.ATTACHMENT
            }})
        below = self.parent._from_below
        for note in notes:
            # One snippet may make many calls: the same note once, and no more of them than one hook may add.
            if note not in below and sum(map(len, below)) < MAX_HOOK_CONTEXT_CHARS:
                below.append(note)
        return result

    def report(self, result: AgentToolResult) -> None:
        """Tell the observers how the call ended, and how the one it names did if they were told of that."""
        if self.named is not None and self.named._asked:
            self.named.report(result)
        text = text_of(result)
        ran = {} if self._ran_early is None else {
            "ran_early": dict(zip(("started_at", "ended_at"), self._ran_early, strict=True))}
        emit_safe("tool.after", "tool", self._about(
            args=self.tool_call.arguments, is_error=result.is_error, result_text=text, **ran))
        if result.is_error:
            emit_safe("tool.failed", "tool", self._about(args=self.tool_call.arguments, error_text=text[:2000]))

    def _about(self, **facts: Any) -> dict[str, Any]:
        payload = {"tool": self.tool_call.name, "tool_call_id": self.tool_call.id, **facts}
        if self.parent is not None:
            payload["parent_tool_call_id"] = self.parent.tool_call.id
        return payload

    # -- a hook ending the run ------------------------------------------------

    @property
    def stopped(self) -> bool:
        """Whether a hook ended the run, at this call or at one its tool made."""
        return self._stop is not None

    @property
    def stop_reason(self) -> str | None:
        return self._stop or None

    def _stop_here(self, reason: str | None) -> None:
        if self._stop is None:
            self._stop = reason or ""
        if self.parent is not None:
            self.parent._stop_here(reason)


def _marked(result: AgentToolResult, key: str) -> AgentToolResult:
    details = dict(result.details) if isinstance(result.details, dict) else {}
    details[key] = True
    return result.model_copy(update={"details": details})


_running_call: ContextVar[GuardedToolCall | None] = ContextVar("_running_call", default=None)


def current_call() -> GuardedToolCall | None:
    """The tool call the running code belongs to, or ``None`` outside one."""
    return _running_call.get()


__all__ = ["GuardedToolCall", "current_call"]
