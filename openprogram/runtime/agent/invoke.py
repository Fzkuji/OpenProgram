"""agent() and agent_async(): one call of the model's tool loop, sync or awaited.

Both take the same options (one signature, written twice so each is a plain
function an IDE and a type checker can read) and run the same preparation:
explicit values first, then the enclosing Agent's configuration, then the
defaults. ``llm`` and ``allm`` make a single model request without tools.
"""
from __future__ import annotations

import warnings
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from openprogram.models.providers.structured_output import JsonSchemaOutput

# The loop's rounds when neither the call nor its Agent sets max_iterations.
DEFAULT_MAX_ITERATIONS = 20

# 1.x tool options; ``tools`` and ``tools_deny`` say the same.
_DEPRECATED_TOOL_OPTIONS = {
    "toolset": "name the toolset in tools=, e.g. tools=\"full\"",
    "tools_allow": "list the tools in tools=[...], or leave some out with tools_deny=[...]",
    "tools_source": "a channel's tool policy is the host's; leave it to the host",
}
# Set while an Agent calls agent(): the Agent already warned where it was configured.
_deprecations_reported: ContextVar[bool] = ContextVar("_deprecations_reported", default=False)


def warn_deprecated_tool_options(options: dict, *, caller: str, stacklevel: int) -> None:
    """Warn once per deprecated tool option ``options`` sets, at the caller's line."""
    for name, advice in _DEPRECATED_TOOL_OPTIONS.items():
        if options.get(name) is not None:
            warnings.warn(f"{caller}({name}=...) is deprecated and goes in 2.0: {advice}.",
                          DeprecationWarning, stacklevel=stacklevel + 1)


def agent(
    prompt: str | list[dict],
    *,
    model: str | None = None,
    effort: str | None = None,
    instructions: str | None = None,
    context=None,
    tools: list[Any] | str | None = None,
    tools_deny: list[str] | None = None,
    tool_choice: Any = None,
    parallel_tool_calls: bool | None = None,
    web_search: bool | None = None,
    response_format: dict[str, Any] | JsonSchemaOutput | None = None,
    choices: Any = None,
    return_raw: bool = False,
    max_iterations: int | None = None,
    stop_after_tool_round: bool = False,
    timeout_s: float | None = None,
    runtime=None,
    execution_kind: str = "agent",
    on_stream=None,
    stream_fn=None,
    on_retry=None,
    toolset: str | None = None,
    tools_allow: list[str] | None = None,
    tools_source: str | None = None,
) -> Any:
    """Run the model's tool loop on ``prompt``: it calls tools, reads their results, and replies.

    Every option left as None comes from the enclosing Agent (inside one of
    its methods or calls), then from the defaults.

    Args:
        prompt: The request: a string, or a list of content blocks
            (``{"type": "text", "text": ...}``, ``{"type": "image", "path": ...}``, ...).
        model: The model, as ``"provider/model"`` or a model ID; None is the
            configured default.
        effort: Reasoning effort, for models that take one (``"low"``,
            ``"medium"``, ``"high"``, ...).
        instructions: System instructions for this call.
        context: A ``Context`` merged over the enclosing one: named content
            and the history this call sees.
        tools: The tools the model may call. A list of Python functions,
            ``AgentTool`` objects (``openprogram.mcp.connect`` returns them) or
            registered tool names; ``[]`` for none; a toolset's name
            (``"default"``, ``"full"``) for that set; None for the host's
            default (none in a standalone script).
        tools_deny: Tool names to leave out of whatever ``tools`` selects.
        tool_choice: ``"auto"`` (default), ``"none"``, ``"required"``, or one
            tool's name to call.
        parallel_tool_calls: Whether the model may call several tools in one round.
        web_search: Turn on the provider's own web search, where it has one.
        response_format: A JSON Schema (dict), a ``JsonSchemaOutput`` or a
            Pydantic model class: the reply is parsed and validated, and the
            value is returned (an instance of the class, for a model).
        choices: Next-step options; the model works first, then its closing
            reply picks one, which is resolved (a picked function runs, a
            picked value is returned). Same forms as ``decision.make``.
        return_raw: Return the runtime's raw result dict instead of the text.
        max_iterations: The most tool rounds (default 20).
        stop_after_tool_round: Return after one tool round, for a caller
            that runs the loop itself.
        timeout_s: Wall-clock limit for the whole call, in seconds.
        runtime: The ``Runtime`` to run on; None uses the enclosing one or opens one.
        execution_kind: The label the call's node gets in the session graph.
        on_stream: ``fn(event: dict)`` for each streamed event
            (``{"type": "text", "text": ...}``, tool events, ...).
        stream_fn: Replace the provider stream (tests and custom transports).
        on_retry: ``fn(info)`` when a model request is retried.
        toolset: Deprecated; ``tools="name"``.
        tools_allow: Deprecated; ``tools=[...]`` or ``tools_deny=[...]``.
        tools_source: Deprecated; the host's channel tool policy.

    Returns:
        The reply's text; the validated value when ``response_format`` is set;
        the resolved pick when ``choices`` is set; the raw result with
        ``return_raw``.
    """
    options = dict(locals())
    prompt = options.pop("prompt")
    from openprogram.runtime.agent.scopes.agent import agent_request_scope
    from openprogram.runtime.agent.scopes.runtime import execution_scope

    call = _AgentCall.prepare(prompt, options, caller="agent")
    with agent_request_scope() as link, _entry_context(call.instructions, call.context), \
            execution_scope(runtime=call.runtime) as active:
        result = call.reply(active.exec(**call.exec_options()))
        if link is not None:
            link.output = result
        return result


async def agent_async(
    prompt: str | list[dict],
    *,
    model: str | None = None,
    effort: str | None = None,
    instructions: str | None = None,
    context=None,
    tools: list[Any] | str | None = None,
    tools_deny: list[str] | None = None,
    tool_choice: Any = None,
    parallel_tool_calls: bool | None = None,
    web_search: bool | None = None,
    response_format: dict[str, Any] | JsonSchemaOutput | None = None,
    choices: Any = None,
    return_raw: bool = False,
    max_iterations: int | None = None,
    stop_after_tool_round: bool = False,
    timeout_s: float | None = None,
    runtime=None,
    execution_kind: str = "agent",
    on_stream=None,
    stream_fn=None,
    on_retry=None,
    toolset: str | None = None,
    tools_allow: list[str] | None = None,
    tools_source: str | None = None,
) -> Any:
    """The awaitable ``agent()``: the same options, defaults and result.

    Cancelling the awaiting task cancels the model request.
    """
    options = dict(locals())
    prompt = options.pop("prompt")
    from openprogram.runtime.agent.scopes.agent import agent_request_scope
    from openprogram.runtime.agent.scopes.runtime import execution_scope

    call = _AgentCall.prepare(prompt, options, caller="agent_async")
    with agent_request_scope() as link, _entry_context(call.instructions, call.context), \
            execution_scope(runtime=call.runtime) as active:
        result = call.reply(await active.async_exec(**call.exec_options()))
        if link is not None:
            link.output = result
    return result


@dataclass
class _AgentCall:
    """One agent() call, its options read once for the sync and the awaited path."""

    caller: str
    content: list[dict]
    options: dict[str, Any]
    runtime: Any
    instructions: str | None
    context: Any
    return_raw: bool
    structured: bool = False

    @classmethod
    def prepare(cls, prompt, options: dict[str, Any], *, caller: str) -> _AgentCall:
        if _deprecations_reported.get():
            # Once: an agent() a tool runs inside this call warns for itself.
            _deprecations_reported.set(False)
        else:
            warn_deprecated_tool_options(options, caller=caller, stacklevel=3)
        if isinstance(prompt, str):
            content = [{"type": "text", "text": prompt}]
        elif isinstance(prompt, list):
            content = prompt
        else:
            raise TypeError(f"{caller}() prompt must be a string or a list of content blocks")
        return cls(caller=caller, content=content, options=options,
                   runtime=options.pop("runtime"), instructions=options.pop("instructions"),
                   context=options.pop("context"), return_raw=options.pop("return_raw"))

    def exec_options(self) -> dict[str, Any]:
        """The Runtime.exec options, read in the call's scope (the enclosing Agent's defaults)."""
        from openprogram.runtime.agent.runtime.shared import _current_agent_options
        options = dict(self.options)
        defaults = _current_agent_options.get()
        for key in ("model", "tools", "max_iterations", "effort", "response_format"):
            if options.get(key) is None:
                options[key] = defaults.get(key)
        if options["max_iterations"] is None:
            options["max_iterations"] = DEFAULT_MAX_ITERATIONS
        tools = options["tools"]
        if isinstance(tools, str):
            if options.get("toolset") not in (None, tools):
                raise TypeError(f"{self.caller}(): tools={tools!r} and toolset={options['toolset']!r} "
                                "name two toolsets")
            options["toolset"], options["tools"] = tools, None
        self.structured = options.get("response_format") is not None or options.get("choices") is not None
        keep = {"model", "tools", "max_iterations", "timeout_s", "effort", "execution_kind"}
        options = {key: value for key, value in options.items() if value is not None or key in keep}
        if not options.get("stop_after_tool_round"):
            options.pop("stop_after_tool_round", None)
        return dict(options, content=self.content)

    def reply(self, result: Any) -> Any:
        """What the call returns: the value of a structured call, else the reply's text."""
        if self.structured or self.return_raw:
            return result
        if isinstance(result, dict) and "text" in result:
            return result["text"]
        return str(result)


@contextmanager
def _entry_context(instructions, context):
    from openprogram.runtime.context import Context
    from openprogram.runtime.agent.runtime.shared import _current_instructions
    with ExitStack() as stack:
        if context is not None:
            if not isinstance(context, Context):
                raise TypeError("Agent context must be a Context or None.")
            from .scopes.agent import context_for_agent_graph
            context = context_for_agent_graph(context)
            ambient = Context.current()
            stack.enter_context((ambient.merge(context) if ambient is not None else context.derive()).bind())
        if instructions is not None:
            token = _current_instructions.set(instructions)
            stack.callback(_current_instructions.reset, token)
        yield


def llm(
    prompt: str | list[dict],
    *,
    model: str | None = None,
    effort: str | None = None,
    response_format: Any = None,
    choices: Any = None,
    web_search: bool = False,
    timeout_s: float | None = None,
) -> str | dict:
    """Make one model request, without tools, through the current or an owned execution scope."""
    from openprogram.runtime.agent.scopes.state import _current_runtime

    runtime = _current_runtime.get(None)
    if runtime is None:
        from openprogram.runtime.agent.scopes.runtime import runtime_scope

        with runtime_scope():
            return llm(prompt, model=model, effort=effort, response_format=response_format,
                       choices=choices, web_search=web_search, timeout_s=timeout_s)
    return runtime.exec(**_llm_options(prompt, model=model, effort=effort,
                                       response_format=response_format, choices=choices,
                                       web_search=web_search, timeout_s=timeout_s))


async def allm(
    prompt: str | list[dict],
    *,
    model: str | None = None,
    effort: str | None = None,
    response_format: Any = None,
    choices: Any = None,
    web_search: bool = False,
    timeout_s: float | None = None,
) -> str | dict:
    """The awaitable ``llm()``."""
    from openprogram.runtime.agent.scopes.state import _current_runtime

    runtime = _current_runtime.get(None)
    if runtime is None:
        from openprogram.runtime.agent.scopes.runtime import runtime_scope

        with runtime_scope():
            return await allm(prompt, model=model, effort=effort, response_format=response_format,
                              choices=choices, web_search=web_search, timeout_s=timeout_s)
    return await runtime.async_exec(**_llm_options(prompt, model=model, effort=effort,
                                                   response_format=response_format, choices=choices,
                                                   web_search=web_search, timeout_s=timeout_s))


def _llm_options(prompt, *, model, effort, response_format, choices, web_search, timeout_s) -> dict:
    if isinstance(prompt, str):
        content = [{"type": "text", "text": prompt}]
    elif isinstance(prompt, list):
        content = prompt
    else:
        raise TypeError("llm() prompt must be a string or a list of content blocks")
    iterations = 1
    if response_format is not None:
        from openprogram.models.providers.structured_output import normalize_response_format

        # exec normalizes it again (a Pydantic class stays a class, so the
        # call returns an instance); here it only gives the retry count.
        iterations += normalize_response_format(response_format).max_validation_retries
    return dict(content=content, response_format=response_format, model=model or None, tools=[],
                max_iterations=iterations, choices=choices, timeout_s=timeout_s,
                web_search=web_search, effort=effort or None, execution_kind="llm")


__all__ = ["DEFAULT_MAX_ITERATIONS", "agent", "agent_async", "allm", "llm"]
