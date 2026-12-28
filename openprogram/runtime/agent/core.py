"""Configured agent entries without implicit conversation state."""
from __future__ import annotations

import inspect
import sys
import warnings
from functools import partial, wraps
from contextlib import contextmanager
from typing import Any

from openprogram.runtime.context import Context

_UNSET = object()

# Class attributes that configure an Agent; a subclass sets them to values.
_SETTINGS = frozenset({"model", "effort", "instructions", "context", "tools",
                       "runtime", "method_options"})
# Moved to ChatAgent (TurnOperations); kept on Agent, deprecated, for 1.x callers.
_DEPRECATED_TURN_METHODS = frozenset({"run_turn", "resume_turn", "arun_turn", "aresume_turn"})


class Agent:
    """Configure model calls and automatically scope ordinary subclass methods.

    Context stores explicit named content. Each independent invocation owns a
    separate execution session. Methods are not registered as model tools.

    A subclass's own methods share a namespace with the SDK's: defining
    ``choose``, ``arun`` or ``from_spec`` (or, on a ``ChatAgent``, a turn
    method) replaces the SDK's method, so it must be marked
    ``@typing.override``; and the settings (``model``, ``tools``, ...) are
    values, not methods. Both are checked when the subclass is defined.

    ``tools`` is what the model may call. Left as ``None``, a script's call
    has none, and a call inside the host (a conversation, a Program) has the
    host's default set. Otherwise it is one of:

    - the name of a tool set (``"default"``, ``"full"``, ...);
    - ``[]``, for no tools;
    - a list of registered tool names, Python functions, ``AgentTool`` objects
      (from ``openprogram.mcp.connect``, say) and other Agents' methods.

    A ``ChatAgent``'s turns are stored and may resume after a restart, so
    their tools are names only: a function cannot be stored. ``run_turn``
    refuses any other entry and says so.
    """

    model = None
    effort = None
    instructions = None
    context = None
    tools = None
    runtime = None
    method_options = {}

    # The SDK's own methods here (see the class docstring).
    _sdk_entry_points = frozenset({"choose", "achoose", "arun", "from_spec"})

    def __init__(self, model=_UNSET, instructions=_UNSET, context=_UNSET,
                 tools=_UNSET, runtime=_UNSET, *, effort=_UNSET, **options):
        for name, value in dict(model=model, instructions=instructions,
                                context=context, tools=tools, runtime=runtime,
                                effort=effort).items():
            if value is not _UNSET:
                setattr(self, name, value)
        if self.context is not None and not isinstance(self.context, Context):
            raise TypeError("Agent context must be a Context or None.")
        if self.context is not None:
            self.context = self.context.derive()
        from openprogram.runtime.agent.invoke import agent, warn_deprecated_tool_options
        allowed = set(inspect.signature(agent).parameters) - {"prompt"}
        unknown = set(options) - allowed
        if unknown:
            raise TypeError("Unsupported Agent options: " + ", ".join(sorted(unknown)))
        warn_deprecated_tool_options(options, caller="Agent", stacklevel=2)
        self._options = dict(options)
        self._method_tools = {}
        from openprogram.runtime.agent.methods import register_agent_method
        for name, method_config in self.method_options.items():
            as_tool = method_config.get("as_tool")
            enabled = method_config.get("tool", False) if as_tool is None else as_tool
            if not enabled and not method_config.get("resumable", False):
                continue
            method = getattr(self, name)
            bound = _instance_tool_callable(method)
            bound._agent_owner = getattr(method, "__self__", None)
            bound._agent_method_name = name
            bound._method_options = dict(method_config)
            bound.resumable = method_config.get("resumable", False)
            setattr(self, name, bound)
            if enabled:
                tool = register_agent_method(bound, method_config)
                bound.execute = bound
                if tool is not None:
                    self._method_tools[name] = tool


    def _effective_context(self, override=_UNSET):
        from .scopes.agent import context_for_agent_graph
        ambient = Context.current()
        result = ambient.derive() if ambient is not None else Context()
        if self.context is not None and override is not None:
            result = result.merge(context_for_agent_graph(self.context))
        if override is not _UNSET and override is not None:
            if not isinstance(override, Context):
                raise TypeError("Agent context must be a Context or None.")
            result = result.merge(context_for_agent_graph(override))
        return result.derive(call_id=ambient.call_id if ambient is not None else None,
                             excluded_call_ids=ambient.excluded_call_ids if ambient is not None else ())

    def _call_options(self, overrides):
        from openprogram.runtime.agent.invoke import warn_deprecated_tool_options
        from openprogram.runtime.agent.runtime.shared import _current_agent_options
        warn_deprecated_tool_options(overrides, caller="Agent", stacklevel=3)
        ambient = _current_agent_options.get()
        options = dict(ambient)
        configured = dict(self._options, model=self.model, effort=self.effort,
                          tools=self.tools, runtime=self.runtime)
        options.update({key: value for key, value in configured.items() if value is not None})
        options.update({key: value for key, value in overrides.items() if value is not None})
        deny = list(dict.fromkeys([*(ambient.get("tools_deny") or []),
                                 *(self._options.get("tools_deny") or []),
                                 *(overrides.get("tools_deny") or [])]))
        if deny:
            options["tools_deny"] = deny
        if isinstance(options.get("tools"), str):
            # A toolset's name is the runtime's to resolve (it also narrows a
            # saved profile's tools), so the methods' own exec calls see it too.
            options["toolset"], options["tools"] = options["tools"], None
        if getattr(self, "_spec", None) is not None:
            from openprogram.runtime.agent import engine_link
            options["tools"] = engine_link.resolve_tools(self._spec.to_dict(),
                                                         override=options.get("tools"))
        return options

    def _role_site(self, frame, context):
        from openprogram.runtime.agent.scopes.site import capture_site, role_name
        defaults = self.context if context is not None else None
        site = capture_site(frame, contexts=(Context.current(), defaults, context))
        if site is not None:
            role_name(self, site)
        return site

    def _record_turn(self, context, prompt, reply):
        target = self.context if context is _UNSET else context
        if isinstance(target, Context):
            from openprogram.runtime.context.content import record_turn
            record_turn(target, prompt, reply)

    def __call__(self, prompt: str | list[dict], **overrides) -> Any:
        """Run one synchronous agent call with explicit option overrides."""
        from openprogram.runtime.agent.invoke import agent
        from openprogram.runtime.agent.scopes.agent import prepared_agent_call
        from openprogram.runtime.agent.scopes.site import bind_site
        context = overrides.pop("context", _UNSET)
        site = self._role_site(sys._getframe(1), context)
        instructions = overrides.pop("instructions", self.instructions)
        with _configuration_scope(self, context=context, instructions=instructions,
                                  runtime=overrides.get("runtime", _UNSET), request=True) as link, \
                prepared_agent_call(), bind_site(site):
            with _reported_deprecations():
                result = agent(prompt=prompt, **self._call_options(overrides))
            if link is not None:
                link.output = result
        self._record_turn(context, prompt, result)
        return result

    def choose(self, prompt: str, options: dict[str, str], *, context=_UNSET,
               model: str | None = None, effort: str | None = None,
               timeout_s: float | None = None) -> str:
        """Pick one of ``options`` and return its ID.

        ``options`` maps each option's ID to what it means. The model sees the
        prompt and the options, with no tools, and answers with one ID; an
        answer that names none is an error, not a second try. To have the pick
        run what it picked, see ``agent(prompt, choices=...)`` (the model may
        work first) and ``openprogram.runtime.agent.decision.make``.
        """
        from openprogram.runtime.agent.invoke import llm
        from openprogram.runtime.agent.scopes.call import managed_function
        from openprogram.runtime.agent.scopes.site import bind_site
        menu = _choice_menu(options)
        site = self._role_site(sys._getframe(1), context)

        def choose(prompt, **options):
            with bind_site(site):
                return llm(prompt, **options)

        with self._choice_scope(context) as link:
            result = managed_function(choose, name="choose")(
                prompt, choices=menu, model=model, effort=effort, timeout_s=timeout_s)
            if link is not None:
                link.output = result
        self._record_turn(context, prompt, result)
        return result

    async def achoose(self, prompt: str, options: dict[str, str], *, context=_UNSET,
                      model: str | None = None, effort: str | None = None,
                      timeout_s: float | None = None) -> str:
        """The awaitable ``choose``: the same options and result."""
        from openprogram.runtime.agent.invoke import allm
        from openprogram.runtime.agent.scopes.call import managed_function
        from openprogram.runtime.agent.scopes.site import bind_site
        menu = _choice_menu(options)
        site = self._role_site(sys._getframe(1), context)

        async def choose(prompt, **options):
            with bind_site(site):
                return await allm(prompt, **options)

        with self._choice_scope(context) as link:
            result = await managed_function(choose, name="choose")(
                prompt, choices=menu, model=model, effort=effort, timeout_s=timeout_s)
            if link is not None:
                link.output = result
        self._record_turn(context, prompt, result)
        return result

    @contextmanager
    def _choice_scope(self, context):
        """This Agent's configuration, minus tools and any output contract around it."""
        from openprogram.runtime.agent.runtime.shared import (
            _current_agent_options, _current_response_format, _current_model_call_budget,
        )
        with _configuration_scope(self, context=context, request=True) as link:
            # A selection has its own output contract, independent of any
            # surrounding tool loop or structured-output repair defaults.
            token = _current_agent_options.set(dict(
                _current_agent_options.get(), response_format=None,
                tools=[], web_search=False, tool_choice="none",
            ))
            format_token = _current_response_format.set(None)
            budget_token = _current_model_call_budget.set(None)
            try:
                yield link
            finally:
                _current_model_call_budget.reset(budget_token)
                _current_response_format.reset(format_token)
                _current_agent_options.reset(token)

    async def arun(self, prompt: str | list[dict], **overrides) -> Any:
        """Run one asynchronous agent call with explicit option overrides."""
        from openprogram.runtime.agent.invoke import agent_async
        from openprogram.runtime.agent.scopes.agent import prepared_agent_call
        from openprogram.runtime.agent.scopes.site import bind_site
        context = overrides.pop("context", _UNSET)
        site = self._role_site(sys._getframe(1), context)
        instructions = overrides.pop("instructions", self.instructions)
        with _configuration_scope(self, context=context, instructions=instructions,
                                  runtime=overrides.get("runtime", _UNSET), request=True) as link, \
                prepared_agent_call(), bind_site(site):
            with _reported_deprecations():
                result = await agent_async(prompt, **self._call_options(overrides))
            if link is not None:
                link.output = result
        self._record_turn(context, prompt, result)
        return result

    # Deprecated: persistent turns are ChatAgent's (TurnOperations). These run
    # the same turn and warn; they go in 2.0.
    def run_turn(self, request, **options):
        """Deprecated: use ``ChatAgent.run_turn``."""
        _warn_turn_method_moved("run_turn")
        from .turns.api import run_agent_turn
        return run_agent_turn(self, request, **options)

    def resume_turn(self, continuation, **options):
        """Deprecated: use ``ChatAgent.resume_turn``."""
        _warn_turn_method_moved("resume_turn")
        from .turns.api import resume_agent_turn
        return resume_agent_turn(self, continuation, **options)

    async def arun_turn(self, request, **options):
        """Deprecated: use ``ChatAgent.arun_turn``."""
        _warn_turn_method_moved("arun_turn")
        from .turns.api import await_turn, run_agent_turn
        return await await_turn(partial(run_agent_turn, self), request, **options)

    async def aresume_turn(self, continuation, **options):
        """Deprecated: use ``ChatAgent.aresume_turn``."""
        _warn_turn_method_moved("aresume_turn")
        from .turns.api import await_turn, resume_agent_turn
        return await await_turn(partial(resume_agent_turn, self), continuation, **options)

    @classmethod
    def from_spec(cls, spec, **overrides):
        """Use saved parameters, inheriting caller instructions when none are saved."""
        policy = spec.tools or {}
        options = dict(model=spec.model.id, effort=spec.thinking_effort,
                       instructions=spec.system_prompt or None, tools_deny=policy.get("disabled"))
        if policy.get("mode") == "none" or policy.get("enabled") is False:
            options["tools"] = []
        elif policy.get("toolset"):
            options["tools"] = policy["toolset"]
        options.update(overrides)
        instance = cls(**options)
        instance._spec = spec
        return instance

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        if "instructions" not in vars(cls) and cls.__doc__:
            cls.instructions = inspect.cleandoc(cls.__doc__)
        entry_points = _check_own_names(cls)
        merged_options = {}
        for base in reversed(cls.__mro__):
            for method_name, method_options in getattr(base, "method_options", {}).items():
                merged_options.setdefault(method_name, {}).update(method_options)
        cls.method_options = merged_options
        declarations = dict(vars(cls))
        for method_name in merged_options:
            if method_name not in declarations and hasattr(cls, method_name):
                declarations[method_name] = inspect.getattr_static(cls, method_name)
        for name, descriptor in declarations.items():
            # The SDK's own entry points manage their own scopes; an override
            # replaces one and is not wrapped as an ordinary method.
            if name.startswith("__") or name in entry_points or name in _DEPRECATED_TURN_METHODS:
                continue
            kind = type(descriptor) if isinstance(descriptor, (staticmethod, classmethod)) else None
            fn = descriptor.__func__ if kind else descriptor
            if not inspect.isfunction(fn):
                continue
            if inspect.isgeneratorfunction(fn) or inspect.isasyncgenfunction(fn):
                continue
            if getattr(fn, "_is_agent_configured_method", False):
                fn = fn._agent_method_source
            elif getattr(fn, "_is_managed_function", False):
                fn = fn.__wrapped__
            if getattr(fn, "_is_agent_method", False):
                continue
            options = cls.method_options.get(name, {})
            from openprogram.runtime.agent.methods import wrap_agent_method
            wrapped = wrap_agent_method(fn, options)
            if kind is None:
                wrapped = _configured_method(wrapped)
            else:
                wrapped = _class_scoped_method(wrapped, cls)
            wrapped._is_agent_configured_method = True
            wrapped._agent_method_source = fn
            setattr(cls, name, kind(wrapped) if kind else wrapped)


def _choice_menu(options):
    """The ``decision`` menu of ``choose``'s options: each ID resolves to itself."""
    if not isinstance(options, dict) or not options or any(
        not isinstance(key, str) or not key.strip() or not isinstance(label, str)
        for key, label in options.items()
    ):
        raise ValueError("Choice options must map non-empty string IDs to string labels.")
    return {key: (key, label) for key, label in options.items()}


@contextmanager
def _reported_deprecations():
    """Around an Agent's own agent() call: the Agent warned where it was configured."""
    from openprogram.runtime.agent.invoke import _deprecations_reported
    token = _deprecations_reported.set(True)
    try:
        yield
    finally:
        _deprecations_reported.reset(token)


def _warn_turn_method_moved(name):
    warnings.warn(
        f"Agent.{name} is deprecated and goes in 2.0: persistent turns are ChatAgent's "
        f"(from openprogram.runtime.conversation import ChatAgent; ChatAgent(...).{name}(...)).",
        DeprecationWarning, stacklevel=3)


def _check_own_names(cls):
    """Refuse a subclass name that would silently replace the SDK's; return the SDK's names.

    A method that replaces an SDK entry point must say so with
    ``@typing.override`` (or ``typing_extensions.override``), which marks it
    ``__override__``; a setting must not be a method.
    """
    entry_points = frozenset().union(*(
        vars(base).get("_sdk_entry_points", frozenset()) for base in cls.__mro__[1:]))
    for name, value in vars(cls).items():
        fn = value.__func__ if isinstance(value, (staticmethod, classmethod)) else value
        if not inspect.isfunction(fn):
            continue
        if name in _SETTINGS:
            raise TypeError(
                f"{cls.__qualname__}.{name} is a method, but {name!r} is an Agent setting "
                "(set it to a value); give the method another name.")
        if name in entry_points and not (getattr(value, "__override__", False)
                                         or getattr(fn, "__override__", False)):
            owner = next(base.__name__ for base in cls.__mro__[1:]
                         if name in vars(base).get("_sdk_entry_points", ()))
            raise TypeError(
                f"{cls.__qualname__}.{name} replaces {owner}.{name}, which the SDK calls. "
                "Give the method another name, or mark it @typing.override if it is "
                "meant to replace the SDK's.")
    return entry_points


@contextmanager
def _configuration_scope(instance, *, context=_UNSET, instructions=_UNSET, runtime=_UNSET,
                         request=False):
    from openprogram.runtime.agent.scopes.agent import agent_scope
    from openprogram.runtime.agent.scopes.runtime import execution_scope
    from openprogram.runtime.agent.runtime.shared import _current_instructions, _current_agent_options
    from openprogram.runtime.agent.scopes.state import _current_runtime
    runtime = instance.runtime if runtime is _UNSET else runtime
    instructions = instance.instructions if instructions is _UNSET else instructions
    token = _current_instructions.set(_current_instructions.get() if instructions is None else instructions)
    owned = None
    try:
        with agent_scope(instance, request=request) as link, instance._effective_context(context).bind():
            spec = getattr(instance, "_spec", None)
            if runtime is None and _current_runtime.get(None) is None and spec is not None and spec.model.provider:
                from openprogram.runtime.agent.runtime.factory import create_runtime
                owned = runtime = create_runtime(provider=spec.model.provider, model=spec.model.id or None)
            with execution_scope(runtime=runtime):
                defaults_token = _current_agent_options.set(instance._call_options({}))
                try:
                    yield link
                finally:
                    _current_agent_options.reset(defaults_token)
    finally:
        _current_instructions.reset(token)
        if owned is not None:
            owned.close()


def _instance_tool_callable(bound):
    """Keep tool metadata and executors private to one configured instance."""
    if inspect.iscoroutinefunction(bound):
        @wraps(bound)
        async def async_tool(*args, **kwargs):
            return await bound(*args, **kwargs)
        return async_tool
    @wraps(bound)
    def tool(*args, **kwargs):
        return bound(*args, **kwargs)
    return tool


def _passed_runtime(signature, instance, args, kwargs):
    """The runtime the caller handed to this call, by name or by position,
    so the scope around the method is the caller's and not a default one
    resolved from a profile."""
    from .scopes.state import _RUNTIME_PARAMS
    try:
        passed = signature.bind_partial(instance, *args, **kwargs).arguments
    except TypeError:
        # The call does not fit the method; the method itself reports that.
        return _UNSET
    return next((passed[name] for name in signature.parameters
                 if name in _RUNTIME_PARAMS and passed.get(name) is not None), _UNSET)


def _configured_method(fn):
    signature = inspect.signature(fn)
    if inspect.iscoroutinefunction(fn):
        @wraps(fn)
        async def async_method(self, *args, **kwargs):
            runtime = _passed_runtime(signature, self, args, kwargs)
            with _configuration_scope(self, runtime=runtime) as link:
                result = await fn(self, *args, **kwargs)
                if link is not None:
                    link.output = result
                return result
        return async_method
    @wraps(fn)
    def method(self, *args, **kwargs):
        runtime = _passed_runtime(signature, self, args, kwargs)
        with _configuration_scope(self, runtime=runtime) as link:
            result = fn(self, *args, **kwargs)
            if link is not None:
                link.output = result
            return result
    return method


def _class_scoped_method(fn, owner):
    from .scopes.agent import agent_scope
    if inspect.iscoroutinefunction(fn):
        @wraps(fn)
        async def async_method(*args, **kwargs):
            with agent_scope(owner) as link:
                result = await fn(*args, **kwargs)
                if link is not None:
                    link.output = result
                return result
        return async_method
    @wraps(fn)
    def method(*args, **kwargs):
        with agent_scope(owner) as link:
            result = fn(*args, **kwargs)
            if link is not None:
                link.output = result
            return result
    return method


__all__ = ["Agent"]
