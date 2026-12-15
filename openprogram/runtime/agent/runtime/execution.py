"""Agentic runtime: execution."""
from __future__ import annotations

import asyncio
import contextlib
import functools
from contextlib import contextmanager



import json




import time


from typing import TYPE_CHECKING, Any, Callable, Optional

from openprogram.models.providers.streams.stream_retry import retry_after_beyond_cap
from openprogram.models.providers.structured_output import StructuredOutputError
import logging

_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from openprogram.models.providers.failures.errors import RetryInfo

from .shared import (
    _ExecCallOptions,
    _ExecCallState,
    _current_agent_options,
    _build_llm_error,
    _current_call_model,
    _current_direct_content,
    _current_effort,
    _current_exec_state,
    _current_loop_opts,
    _current_model_call_budget,
    _current_on_stream,
    _current_response_format,
    _current_stream_fn,
    _current_tool_policy,
    _current_tools,
    _default_exec_timeout_s,
    _fire_on_retry,
    _is_permanent_error,
    _retry_sleep_seconds,
)

@contextmanager
def _exec_usage_scope():
    """Count a model call as Runtime work unless an outer scope already named it."""
    from openprogram.models.usage import usage_scope
    from openprogram.models.usage.context import current_usage_context
    from openprogram.models.usage.event import CALL_KIND_EXEC

    if current_usage_context().call_kind is not None:
        yield
        return
    with usage_scope(call_kind=CALL_KIND_EXEC):
        yield


def _metered_exec(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _exec_usage_scope(), _choice_scope(kwargs.get("choices")):
            return fn(*args, **kwargs)
    return wrapper


def _metered_async_exec(fn):
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        with _exec_usage_scope(), _choice_scope(kwargs.get("choices")):
            return await fn(*args, **kwargs)
    return wrapper


def _choice_scope(choices):
    """A call with ``choices`` ends in a pick (``decision.is_picking`` says so)."""
    if choices is None:
        return contextlib.nullcontext()
    from openprogram.runtime.agent.decision import picking

    return picking()


def _output_value(prep: dict, reply: Any) -> Any:
    """The call's result: an instance of the response format's Pydantic model, when it is one."""
    if prep["output_class"] is None:
        return reply
    from openprogram.models.providers.structured_output import output_value

    return output_value(prep["output_class"], reply)


class ExecutionOperations:
    def _bind_exec_options(
        self, *, content, use_model, tools, stream_fn, on_stream, effort, execution_kind,
        toolset, tools_source, tools_allow, tools_deny, tool_choice,
        parallel_tool_calls, max_iterations, web_search, stop_after_tool_round,
    ):
        # Normalize and validate policy/loop options before mutating any
        # ContextVar so malformed inputs cannot leave partial state behind.
        outer_policy = _current_tool_policy.get(None) or {}
        defaults = _current_agent_options.get()
        # Denials accumulate; allow lists constrain actual tool names separately.
        denied = list(dict.fromkeys(
            list(outer_policy.get("deny") or [])
            + list(defaults.get("tools_deny") or [])
            + list(tools_deny or [])
        ))
        allow_constraints = list(outer_policy.get("allow_constraints") or [])
        for allowed in (outer_policy.get("allow"), defaults.get("tools_allow"), tools_allow):
            if allowed and list(allowed) not in allow_constraints:
                allow_constraints.append(list(allowed))
        policy = dict(outer_policy)
        for key, value in (("toolset", toolset), ("source", tools_source),
                           ("allow", tools_allow)):
            if value is not None:
                policy[key] = value
        if denied or tools_deny is not None:
            policy["deny"] = denied
        if allow_constraints:
            policy["allow_constraints"] = allow_constraints
        # Loop options — only explicit values travel. In particular, structured
        # output negotiation must distinguish an explicit True (which conflicts
        # with the single hidden submission tool) from the provider default.
        _loop_opts = {}
        if tool_choice is not None and tool_choice != "auto":
            _loop_opts["tool_choice"] = tool_choice
        if parallel_tool_calls is not None:
            _loop_opts["parallel_tool_calls"] = parallel_tool_calls
        if max_iterations is not None:
            _loop_opts["max_iterations"] = max_iterations
        if stop_after_tool_round:
            _loop_opts["stop_after_tool_round"] = True
        if web_search:
            _loop_opts["web_search"] = True

        # ``tools=[]`` means "no tools" and must be distinguished from
        # "not specified" (None), which falls back to the default toolset.
        tools_token = _current_tools.set(tools) if tools is not None else None
        stream_fn_token = (
            _current_stream_fn.set(stream_fn) if stream_fn is not None else None
        )
        on_stream_token = (
            _current_on_stream.set(on_stream) if on_stream is not None else None
        )
        effort_token = _current_effort.set(effort) if effort is not None else None
        call_model_token = _current_call_model.set(use_model)
        direct_content_token = (
            _current_direct_content.set(content)
            if execution_kind == "llm" and self._call_fn is not None
            else None
        )
        policy_token = _current_tool_policy.set(policy) if policy else None
        loop_opts_token = _current_loop_opts.set(_loop_opts) if _loop_opts else None
        return (
            (_current_tools, tools_token),
            (_current_stream_fn, stream_fn_token),
            (_current_on_stream, on_stream_token),
            (_current_effort, effort_token),
            (_current_call_model, call_model_token),
            (_current_direct_content, direct_content_token),
            (_current_tool_policy, policy_token),
            (_current_loop_opts, loop_opts_token),
        )

    @staticmethod
    def _reset_exec_options(tokens):
        for variable, token in reversed(tokens):
            if token is not None:
                variable.reset(token)

    def _prepare_exec_call(
        self,
        content: list[dict],
        *,
        choices: Any = None,
        model: Optional[str] = None,
        response_format: Optional[dict] = None,
        tools: Optional[list] = None,
        toolset: Optional[str] = None,
        tools_source: Optional[str] = None,
        tools_allow: Optional[list[str]] = None,
        tools_deny: Optional[list[str]] = None,
        tool_choice: Any = None,
        parallel_tool_calls: Optional[bool] = None,
        max_iterations: Optional[int] = None,
        stop_after_tool_round: bool = False,
        timeout_s: Optional[float] = None,
        on_retry: Any = None,
        web_search: Optional[bool] = None,
        stream_fn: Any = None,
        on_stream: Any = None,
        effort: Optional[str] = None,
        execution_kind: str = "agent",
    ):
        """Normalize per-call options, validate flags, and prepare content/choices."""
        if self._closed:
            raise RuntimeError("Runtime is closed. Create a new runtime instance.")

        defaults = _current_agent_options.get()
        pick = lambda key, val: defaults.get(key) if val is None else val  # noqa: E731
        opts = _ExecCallOptions(
            model=pick("model", model),
            response_format=pick("response_format", response_format),
            tools=pick("tools", tools),
            toolset=pick("toolset", toolset),
            tools_source=pick("tools_source", tools_source),
            tools_allow=pick("tools_allow", tools_allow),
            tools_deny=pick("tools_deny", tools_deny),
            tool_choice="auto" if pick("tool_choice", tool_choice) is None else pick("tool_choice", tool_choice),
            parallel_tool_calls=pick("parallel_tool_calls", parallel_tool_calls),
            max_iterations=20 if pick("max_iterations", max_iterations) is None else pick("max_iterations", max_iterations),
            stop_after_tool_round=stop_after_tool_round,
            timeout_s=pick("timeout_s", timeout_s),
            on_retry=pick("on_retry", on_retry),
            web_search=False if pick("web_search", web_search) is None else pick("web_search", web_search),
            stream_fn=pick("stream_fn", stream_fn),
            on_stream=pick("on_stream", on_stream),
            effort=pick("effort", effort),
            execution_kind=execution_kind,
        )
        if opts.stop_after_tool_round and opts.response_format is not None:
            raise ValueError("stop_after_tool_round cannot be combined with response_format")
        structured_format = output_class = None
        call_response_format = opts.response_format
        if opts.response_format is not None:
            from openprogram.models.providers.structured_output import (
                normalize_response_format, output_model,
            )

            structured_format = normalize_response_format(opts.response_format)
            output_class = output_model(opts.response_format)
            if output_class is not None:
                # A Runtime's own _call takes a schema, never the model class.
                call_response_format = structured_format

        from openprogram.runtime.agent.scopes.state import _run_pre_invocation_hooks

        _run_pre_invocation_hooks()

        if isinstance(content, str):
            content = [{"type": "text", "text": content}]

        decision_menu = decision_values = None
        if choices is not None:
            from openprogram.runtime.agent.decision import (
                DECISION_FINISH_INSTRUCTION,
                _normalize_options,
                render_options,
            )

            decision_menu, decision_values = _normalize_options(choices)
            content = list(content) + [
                {
                    "type": "text",
                    "text": DECISION_FINISH_INSTRUCTION + render_options(decision_menu),
                }
            ]

        use_model = opts.model or self.model
        content_text = "\n".join(b["text"] for b in content if b.get("type") == "text")
        eff_timeout = (
            opts.timeout_s if (opts.timeout_s and opts.timeout_s > 0)
            else _default_exec_timeout_s()
        )
        exec_start = time.monotonic()
        deadline = exec_start + eff_timeout if (eff_timeout and eff_timeout > 0) else None
        return {
            "opts": opts,
            "structured_format": structured_format,
            "output_class": output_class,
            "call_response_format": call_response_format,
            "content": content,
            "content_text": content_text,
            "use_model": use_model,
            "decision_menu": decision_menu,
            "decision_values": decision_values,
            "timeout_s": eff_timeout,
            "exec_start": exec_start,
            "deadline": deadline,
        }

    def _enter_exec_scope(self, prep: dict) -> dict:
        """Bind per-call options and ContextVars, rolling back on failure."""
        from openprogram.models.providers.failures.recovery import (
            RecoveryState,
            current_recovery,
            recovery_limit_from_max_retries,
        )
        from openprogram.models.providers.http_transport import deadline as _dl

        opts = prep["opts"]
        structured_format = prep["structured_format"]
        deadline = prep["deadline"]
        use_model = prep["use_model"]
        scope: dict[str, Any] = {
            "option_tokens": (),
            "response_format_token": None,
            "model_call_budget_token": None,
            "deadline_token": None,
            "recovery_token": None,
            "exec_token": None,
            "llm_node_id": None,
            "llm_node_opened": False,
        }
        try:
            scope["option_tokens"] = self._bind_exec_options(
                content=prep["content"],
                use_model=use_model,
                tools=opts.tools,
                stream_fn=opts.stream_fn,
                on_stream=opts.on_stream,
                effort=opts.effort,
                execution_kind=opts.execution_kind,
                toolset=opts.toolset,
                tools_source=opts.tools_source,
                tools_allow=opts.tools_allow,
                tools_deny=opts.tools_deny,
                tool_choice=opts.tool_choice,
                parallel_tool_calls=opts.parallel_tool_calls,
                max_iterations=opts.max_iterations,
                web_search=opts.web_search,
                stop_after_tool_round=opts.stop_after_tool_round,
            )
            if structured_format is not None:
                scope["response_format_token"] = _current_response_format.set(structured_format)
                scope["model_call_budget_token"] = _current_model_call_budget.set(
                    {
                        "limit": self.max_retries,
                        "remaining": self.max_retries,
                        "validation_repairs_used": 0,
                        "deadline": deadline,
                    }
                )
            scope["deadline_token"] = _dl.set_deadline(deadline)
            scope["recovery_token"] = current_recovery.set(
                RecoveryState(limit=recovery_limit_from_max_retries(self.max_retries))
            )
            scope["exec_token"] = _current_exec_state.set(
                _ExecCallState(owner=self, parent=_current_exec_state.get())
            )
            return scope
        except BaseException:
            self._exit_exec_scope(
                scope,
                llm_closed=True,
                reply=None,
                execution_kind=opts.execution_kind,
                attempts_used=0,
            )
            raise

    def _open_exec_node(self, scope: dict, prep: dict) -> None:
        """Open the DAG model-call node and attach its call stream inside the try scope."""
        opts = prep["opts"]
        use_model = prep["use_model"]
        llm_node_id = self._open_model_call_node(
            model=use_model,
            execution_kind=opts.execution_kind,
            content_text=prep["content_text"],
        )
        scope["llm_node_id"] = llm_node_id
        scope["llm_node_opened"] = True
        self._active_llm_node_id = llm_node_id
        self.last_agent_iteration_count = 0
        try:
            from openprogram.runtime.agent.runtime.execution_stream.adapter import (
                attach_call_stream_to_exec,
            )
            attach_call_stream_to_exec(
                self._exec_state(),
                node_id=llm_node_id,
                provider=str(getattr(self, "provider_id", None) or getattr(self, "provider", None) or ""),
                model=str(use_model or getattr(self, "model", None) or ""),
            )
        except Exception:
            _log.warning("call stream not attached to node %s", llm_node_id, exc_info=True)

    def _exit_exec_scope(
        self,
        scope: dict,
        *,
        llm_closed: bool,
        reply: Any,
        execution_kind: str,
        attempts_used: int,
    ) -> None:
        """Close an unclosed DAG node and reset all per-exec ContextVars."""
        import sys as _sys
        from openprogram.host.cancellation import Cancelled as _HostCE
        from openprogram.models.providers.failures.errors import ExecInterrupt
        from openprogram.models.providers.failures.recovery import current_recovery
        from openprogram.models.providers.http_transport import deadline as _dl

        if not llm_closed and scope.get("llm_node_opened"):
            _exc = _sys.exc_info()[1]
            _st = (
                "cancelled"
                if (
                    isinstance(_exc, (asyncio.CancelledError, _HostCE))
                    or (isinstance(_exc, ExecInterrupt) and "cancel" in str(_exc).lower())
                )
                else "error"
            )
            self._close_model_call_node(
                scope["llm_node_id"],
                reply=reply if reply is not None else "",
                status=_st,
                execution_kind=execution_kind,
                provider_request_count=attempts_used,
                agent_iteration_count=(
                    0 if execution_kind == "llm"
                    else int(getattr(self, "last_agent_iteration_count", 0) or 0)
                ),
                error=_exc if _st == "error" else None,
            )
        if scope.get("recovery_token") is not None:
            current_recovery.reset(scope["recovery_token"])
        self._active_llm_node_id = None
        self._publish_exec_state()
        if scope.get("exec_token") is not None:
            try:
                _current_exec_state.reset(scope["exec_token"])
            except (ValueError, LookupError):
                pass
        if scope.get("deadline_token") is not None:
            _dl.reset_deadline(scope["deadline_token"])
        if scope.get("option_tokens"):
            self._reset_exec_options(scope["option_tokens"])
        if scope.get("response_format_token") is not None:
            _current_response_format.reset(scope["response_format_token"])
        if scope.get("model_call_budget_token") is not None:
            _current_model_call_budget.reset(scope["model_call_budget_token"])

    def _check_deadline_and_cancel(
        self,
        *,
        attempts_used: int,
        errors: list[str],
        prep: dict,
        fn_label: str,
    ) -> None:
        """Abort before starting another attempt if deadline passed or run cancelled."""
        from openprogram.host.cancellation import Cancelled as _CE, check_cancelled
        from openprogram.models.providers.failures.errors import ErrorReason as _ER, ExecCancelled

        deadline = prep["deadline"]
        timeout_s = prep["timeout_s"]
        if deadline is not None and time.monotonic() >= deadline:
            cause = TimeoutError(
                f"{fn_label}() timed out after {timeout_s}s ({attempts_used} attempt(s))"
            )
            raise _build_llm_error(
                cause=cause,
                attempts=max(1, attempts_used),
                elapsed_s=time.monotonic() - prep["exec_start"],
                content=prep["content"],
                model=prep["use_model"],
                provider=getattr(self, "provider_id", None) or getattr(self, "provider", None),
                history=errors,
                permanent=True,
                override_reason=_ER.TIMEOUT,
            ) from cause

        try:
            check_cancelled()
        except _CE:
            raise ExecCancelled("cancelled") from None

    def _reserve_transport_retry(self, *, attempts_used: int) -> None:
        """Reserve a shared transport-recovery slot on retry attempts."""
        if attempts_used <= 1:
            return
        from openprogram.models.providers.failures.recovery import current_recovery

        if not current_recovery.get().reserve("transport"):
            exhausted = RuntimeError("Model recovery attempts exhausted")
            exhausted.retryable = False
            exhausted.transport_exhausted = True
            raise exhausted
        try:
            from openprogram.runtime.agent.runtime.execution_stream.adapter import (
                note_transport_retry,
            )
            note_transport_retry(self._exec_state(), reason="transport_retry")
        except Exception:
            _log.debug("transport retry not noted on call stream", exc_info=True)

    def _finish_attempt_success(
        self,
        scope: dict,
        *,
        raw_reply: Any,
        structured_format: Any,
        execution_kind: str,
        attempts_used: int,
    ) -> Any:
        dag_reply = (
            json.dumps(
                raw_reply,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
            if structured_format is not None
            else raw_reply
        )
        agent_iteration_count = (
            0 if execution_kind == "llm"
            else int(getattr(self, "last_agent_iteration_count", 0) or 0)
        )
        provider_request_count = max(
            attempts_used,
            attempts_used - 1 + int(getattr(self, "last_agent_iteration_count", 0) or 0),
        )
        self._close_model_call_node(
            scope["llm_node_id"],
            reply=dag_reply,
            execution_kind=execution_kind,
            provider_request_count=provider_request_count,
            agent_iteration_count=agent_iteration_count,
        )
        return raw_reply

    def _classify_attempt_failure(
        self,
        exc: Exception,
        *,
        attempts_used: int,
        errors: list[str],
        prep: dict,
    ) -> tuple[float, int]:
        """Record failure and return ``(sleep_s, attempts_used)``, or raise ``LLMError``."""
        from openprogram.models.providers.failures.errors import ErrorReason as _ER

        model_call_budget = _current_model_call_budget.get(None)
        if model_call_budget is not None:
            attempts_used = max(
                attempts_used,
                self.max_retries - model_call_budget["remaining"],
            )
        errors.append(f"Attempt {attempts_used}: {type(exc).__name__}: {exc}")
        permanent = _is_permanent_error(exc)
        transport_done = bool(getattr(exc, "transport_exhausted", False))
        elapsed = time.monotonic() - prep["exec_start"]
        deadline = prep["deadline"]
        timed_out = deadline is not None and time.monotonic() >= deadline
        if (
            permanent
            or transport_done
            or timed_out
            or attempts_used >= self.max_retries
            or retry_after_beyond_cap(getattr(exc, "retry_after_s", None))
        ):
            raise _build_llm_error(
                cause=exc,
                attempts=attempts_used,
                elapsed_s=elapsed,
                content=prep["content"],
                model=prep["use_model"],
                provider=getattr(self, "provider_id", None) or getattr(self, "provider", None),
                history=errors,
                permanent=permanent or timed_out,
                override_reason=_ER.TIMEOUT if timed_out else None,
            ) from exc
        retry_after_s = getattr(exc, "retry_after_s", None)
        sleep_s = _retry_sleep_seconds(attempts_used - 1, retry_after_s)
        if deadline is not None and (time.monotonic() + sleep_s) >= deadline:
            raise _build_llm_error(
                cause=exc,
                attempts=attempts_used,
                elapsed_s=elapsed,
                content=prep["content"],
                model=prep["use_model"],
                provider=getattr(self, "provider_id", None) or getattr(self, "provider", None),
                history=errors,
                permanent=True,
                override_reason=_ER.TIMEOUT,
            ) from exc
        _fire_on_retry(
            prep["opts"].on_retry,
            cause=exc,
            attempt=attempts_used,
            max_attempts=self.max_retries,
            sleep_s=sleep_s,
            elapsed_s=elapsed,
            retry_after_s=retry_after_s,
        )
        return sleep_s, attempts_used

    def _remaining_choice_timeout(self, prep: dict) -> Optional[float]:
        timeout_s = prep["timeout_s"]
        if timeout_s is None:
            return None
        remaining = timeout_s - (time.monotonic() - prep["exec_start"])
        if remaining <= 0:
            from openprogram.models.providers.failures.errors import ErrorReason as _ER

            cause = TimeoutError(
                f"exec() exhausted timeout_s={timeout_s}s before choice "
                "resolution could start"
            )
            raise _build_llm_error(
                cause=cause,
                attempts=self.max_retries,
                elapsed_s=time.monotonic() - prep["exec_start"],
                content=prep["content"],
                model=prep["use_model"],
                provider=getattr(self, "provider_id", None) or getattr(self, "provider", None),
                history=[],
                permanent=True,
                override_reason=_ER.TIMEOUT,
            ) from cause
        return remaining

    @_metered_exec
    def exec(
        self,
        content: list[dict],
        context: Optional[str] = None,
        response_format: Optional[dict] = None,
        model: Optional[str] = None,
        tools: Optional[list] = None,
        toolset: Optional[str] = None,
        tools_source: Optional[str] = None,
        tools_allow: Optional[list[str]] = None,
        tools_deny: Optional[list[str]] = None,
        tool_choice: Any = None,
        parallel_tool_calls: Optional[bool] = None,
        max_iterations: Optional[int] = None,
        stop_after_tool_round: bool = False,
        choices: Any = None,
        timeout_s: Optional[float] = None,
        on_retry: Optional["Callable[[RetryInfo], None]"] = None,
        web_search: Optional[bool] = None,
        stream_fn: Any = None,
        on_stream: Any = None,
        effort: Optional[str] = None,
        execution_kind: str = "agent",
    ) -> Any:
        """
        Call the LLM. Appends a ModelCall node to the DAG.

        Args:
            content:          List of content blocks. Each block is a dict:
                              {"type": "text", "text": "..."}
                              {"type": "image", "path": "screenshot.png"}
                              {"type": "audio", "path": "recording.wav"}
                              {"type": "file", "path": "data.csv"}

            context:          Optional text prefix for the legacy ``_call``
                              path (``call=`` callable / subclass override).
                              Ignored on the default AgentSession path,
                              which builds history from the DAG.

            response_format:  JSON Schema or JsonSchemaOutput envelope. The
                              final reply is strictly parsed and validated.

            model:            Override the default model for this call.

            tools:            Optional list of tools the LLM may call. Each
                              entry may be an AgentTool, an Agent method, a
                              {"spec":..., "execute":...} dict, or an object
                              with .spec and .execute attributes. When set,
                              runs a tool loop until the model returns plain
                              text (or max_iterations is hit).

            tool_choice:      "auto" (default), "required", "none", or
                              {"type":"function","name":"X"} to force a
                              specific tool.

            parallel_tool_calls: explicitly allow or forbid multiple tool calls
                                 in one turn. ``None`` leaves the provider default.

            max_iterations:   safety cap on the tool loop (default 20).

            choices:          When set, constrains how the turn *finishes*.
                              The model runs the normal turn (reasoning,
                              tool calls — whatever ``tools`` allows), but
                              its final reply must pick one option from
                              ``choices``. The pick is then resolved: a
                              picked function is run and its return value
                              handed back, a picked value is returned
                              as-is. Same option forms as
                              ``decision.make`` — a dict ``{name: handler}``
                              or a list of callables / option tuples.

            timeout_s:        Wall-clock deadline for the entire exec()
                              call, **including all retry sleeps**.
                              When the elapsed time reaches the deadline,
                              raises ``LLMError(reason=TIMEOUT,
                              retryable=False)`` instead of starting
                              another attempt or sleeping further. The
                              currently-running ``_call`` is also bounded
                              when it's async (sync ``_call`` runs to
                              completion before the check, so very-long
                              synchronous calls can overshoot — set
                              ``max_retries=1`` if that matters).
                              ``None`` (default): no wall-clock cap,
                              behaviour is the same as before this knob
                              existed. Separate from ``max_retries`` —
                              ``max_retries`` is a count cap, this is a
                              time cap; they compose.

            on_retry:         Optional ``Callable[[RetryInfo], None]``.
                              Fired immediately before each backoff
                              sleep — i.e. once per *failed* attempt
                              that has a retry queued behind it. Not
                              fired for the terminal failure that
                              exhausts the budget (that raises
                              ``LLMError`` instead). Use this to emit
                              structured retry logs, drive a circuit
                              breaker, or accumulate per-provider
                              failure metrics without subclassing
                              Runtime. Exceptions inside the callback
                              are swallowed so a broken hook never
                              prevents the retry loop from making
                              progress.

            effort:           Per-call reasoning/thinking effort. It is
                              passed to AgentSession for this call only and
                              does not mutate ``Runtime.thinking_level``.

            execution_kind:   DAG observability label. ``llm`` is set by the
                              public one-request primitive; tool-loop-capable
                              Runtime calls default to ``agent``.

        Returns:
            ``str`` for ordinary calls; a Python JSON value for structured
            output calls. When ``choices`` is set, returns the resolved
            decision instead.
        """
        prep = self._prepare_exec_call(
            content,
            choices=choices,
            model=model,
            response_format=response_format,
            tools=tools,
            toolset=toolset,
            tools_source=tools_source,
            tools_allow=tools_allow,
            tools_deny=tools_deny,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            max_iterations=max_iterations,
            stop_after_tool_round=stop_after_tool_round,
            timeout_s=timeout_s,
            on_retry=on_retry,
            web_search=web_search,
            stream_fn=stream_fn,
            on_stream=on_stream,
            effort=effort,
            execution_kind=execution_kind,
        )
        from openprogram.host.cancellation import Cancelled as _CE, check_cancelled
        from openprogram.models.providers.failures.errors import ExecInterrupt, ExecCancelled

        opts = prep["opts"]
        call_input = prep["content"]
        scope = self._enter_exec_scope(prep)
        reply = None
        llm_closed = False
        attempts_used = 0
        errors: list[str] = []
        try:
            self._open_exec_node(scope, prep)
            while attempts_used < self.max_retries:
                self._check_deadline_and_cancel(
                    attempts_used=attempts_used,
                    errors=errors,
                    prep=prep,
                    fn_label="exec",
                )
                try:
                    attempts_used += 1
                    self._reserve_transport_retry(attempts_used=attempts_used)
                    raw_reply = self._call(
                        call_input, model=prep["use_model"], response_format=prep["call_response_format"],
                    )
                    reply = self._finish_attempt_success(
                        scope,
                        raw_reply=raw_reply,
                        structured_format=prep["structured_format"],
                        execution_kind=opts.execution_kind,
                        attempts_used=attempts_used,
                    )
                    llm_closed = True
                    break
                except (ExecInterrupt, TypeError, NotImplementedError, ImportError, StructuredOutputError):
                    raise
                except Exception as e:
                    sleep_s, attempts_used = self._classify_attempt_failure(
                        e, attempts_used=attempts_used, errors=errors, prep=prep,
                    )
                    if sleep_s <= 0.25:
                        time.sleep(sleep_s)
                    else:
                        slept = 0.0
                        end_sleep = time.monotonic() + sleep_s
                        while slept < sleep_s:
                            rem = min(sleep_s - slept, end_sleep - time.monotonic())
                            if rem <= 0:
                                break
                            chunk = min(0.25, rem)
                            time.sleep(chunk)
                            slept += chunk
                            try:
                                check_cancelled()
                            except _CE:
                                raise ExecCancelled("cancelled") from None
        finally:
            self._exit_exec_scope(
                scope,
                llm_closed=llm_closed,
                reply=reply,
                execution_kind=opts.execution_kind,
                attempts_used=attempts_used,
            )

        if choices is None:
            return _output_value(prep, reply)

        from openprogram.runtime.agent.decision import resolve_decision

        return resolve_decision(
            reply,
            prep["decision_menu"],
            prep["decision_values"],
            self,
            max_retries=0 if opts.execution_kind == "llm" else 1,
            timeout_s=self._remaining_choice_timeout(prep),
            on_retry=opts.on_retry,
        )


    @_metered_async_exec
    async def async_exec(
        self,
        content: list[dict],
        context: Optional[str] = None,
        response_format: Optional[dict] = None,
        model: Optional[str] = None,
        timeout_s: Optional[float] = None,
        on_retry: Optional["Callable[[RetryInfo], None]"] = None,
        tools: Optional[list] = None,
        toolset: Optional[str] = None,
        tools_source: Optional[str] = None,
        tools_allow: Optional[list[str]] = None,
        tools_deny: Optional[list[str]] = None,
        tool_choice: Any = None,
        parallel_tool_calls: Optional[bool] = None,
        max_iterations: Optional[int] = None,
        stop_after_tool_round: bool = False,
        web_search: Optional[bool] = None,
        stream_fn: Any = None,
        on_stream: Any = None,
        effort: Optional[str] = None,
        execution_kind: str = "agent",
        choices: Any = None,
    ) -> Any:
        """Async model execution with the same tool, retry, and choice options as exec.

        Async retries use ``asyncio.sleep`` so the loop yields to the
        event loop and an external cancellation (``asyncio.CancelledError``)
        actually wakes the runtime up — sync ``exec()`` blocks in
        ``time.sleep`` for the same path. ``timeout_s`` here is
        independent of any ``asyncio.wait_for`` wrapper the caller
        might add: this one converts to a structured
        ``LLMError(reason=TIMEOUT)``, ``wait_for`` raises
        ``TimeoutError``.
        """
        prep = self._prepare_exec_call(
            content,
            choices=choices,
            model=model,
            response_format=response_format,
            tools=tools,
            toolset=toolset,
            tools_source=tools_source,
            tools_allow=tools_allow,
            tools_deny=tools_deny,
            tool_choice=tool_choice,
            parallel_tool_calls=parallel_tool_calls,
            max_iterations=max_iterations,
            stop_after_tool_round=stop_after_tool_round,
            timeout_s=timeout_s,
            on_retry=on_retry,
            web_search=web_search,
            stream_fn=stream_fn,
            on_stream=on_stream,
            effort=effort,
            execution_kind=execution_kind,
        )
        from openprogram.models.providers.failures.errors import ExecInterrupt

        opts = prep["opts"]
        call_input = prep["content"]
        deadline = prep["deadline"]
        scope = self._enter_exec_scope(prep)
        reply = None
        llm_closed = False
        attempts_used = 0
        errors: list[str] = []
        try:
            self._open_exec_node(scope, prep)
            while attempts_used < self.max_retries:
                self._check_deadline_and_cancel(
                    attempts_used=attempts_used,
                    errors=errors,
                    prep=prep,
                    fn_label="async_exec",
                )
                try:
                    attempts_used += 1
                    self._reserve_transport_retry(attempts_used=attempts_used)
                    pending_call = self._async_call(
                        call_input, model=prep["use_model"], response_format=prep["call_response_format"],
                    )
                    raw_reply = (
                        await asyncio.wait_for(
                            pending_call,
                            timeout=max(0.0, deadline - time.monotonic()),
                        )
                        if deadline is not None
                        else await pending_call
                    )
                    reply = self._finish_attempt_success(
                        scope,
                        raw_reply=raw_reply,
                        structured_format=prep["structured_format"],
                        execution_kind=opts.execution_kind,
                        attempts_used=attempts_used,
                    )
                    llm_closed = True
                    break
                except (ExecInterrupt, TypeError, NotImplementedError, ImportError, StructuredOutputError):
                    raise
                except Exception as e:
                    sleep_s, attempts_used = self._classify_attempt_failure(
                        e, attempts_used=attempts_used, errors=errors, prep=prep,
                    )
                    await asyncio.sleep(sleep_s)
        finally:
            self._exit_exec_scope(
                scope,
                llm_closed=llm_closed,
                reply=reply,
                execution_kind=opts.execution_kind,
                attempts_used=attempts_used,
            )

        if choices is None:
            return _output_value(prep, reply)

        from openprogram.runtime.agent.decision import resolve_decision

        return await asyncio.to_thread(
            resolve_decision,
            reply,
            prep["decision_menu"],
            prep["decision_values"],
            self,
            max_retries=0 if opts.execution_kind == "llm" else 1,
            timeout_s=self._remaining_choice_timeout(prep),
            on_retry=opts.on_retry,
        )

