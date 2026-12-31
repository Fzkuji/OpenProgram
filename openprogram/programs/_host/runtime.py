"""@function decorator + runtime layer.

Single-format function definitions. Authors write:

    from openprogram.programs import function

    @function
    async def bash(command: str, timeout: int = 30) -> str:
        '''Run a shell command. Returns combined stdout/stderr/exit_code.

        Args:
            command: Shell command to execute.
            timeout: Max seconds before kill.
        '''
        ...

The decorator returns an ``AgentTool`` instance compatible with
``openprogram.runtime.agent.loop`` and registers it into a global
registry. Everything else (schema generation from type hints,
docstring parsing, char cap, persist-to-disk, sync→async, error
wrap, cancel/on_update injection, approval gating, caching) is
handled by this module so authors stay focused on business
logic.

Design synthesizes three external frameworks (see ``references/``):

  - Claude Code's ``Tool<Input, Output>`` contract — async
    ``execute(call_id, args, cancel, on_update) → AgentToolResult``,
    schema auto-derived from signature + docstring.
  - Hermes' toolset composition — ``TOOLSETS`` with ``includes``
    chain, recursive expansion with first-occurrence dedupe
    (see ``openprogram/programs/__init__.py``).
  - OpenClaw's per-channel policy — ``unsafe_in=[channel, ...]``
    drops the function from the tool list when the request came
    in on a blacklisted channel (see ``apply_tool_policy``).

Beyond the references this module adds three knobs none of them ship
(a result's share of a small model window is the agent loop's bound,
``spill.result_cap``, applied once where the result is stored):

  - **LLM-controllable timeout**: when the wrapped function declares
    a ``timeout`` parameter AND the decorator passed
    ``timeout_min`` / ``timeout_max``, the LLM-supplied value is
    clamped into that range and used both for ``asyncio.wait_for``
    and passed through to the function body.
  - **Streaming tail accumulator**: ``on_update(text)`` writes pipe
    through a bounded ring buffer. Multi-megabyte streaming output
    (long shell commands, browser console dumps) keeps a tail
    window rather than growing without bound.
  - **``can_use()`` pre-flight gate**: a no-arg callable checked
    once per dispatcher session before the function is offered to
    the LLM. Distinct from ``check_fn`` (env presence) and
    ``unsafe_in`` (channel blacklist); covers role-based gating
    where the session's user lacks the privilege for this function.

A result's cap is a weight (``state.store.session.weight``), a fixed estimate of
its tokens that is the same on every installation, not a tokenizer's
count.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import copy
import difflib
import inspect
import threading
import traceback
from enum import Enum
from typing import Any, Callable, Optional, Union

from openprogram.models.providers.types import AgentTool, AgentToolResult
from openprogram.models.providers.types import TextContent
from openprogram.runtime.agent.scopes.state import (
    _current_tool_call_id,
    _tool_call_identity_consumed,
)
from openprogram.runtime.permissions.refusal import Refused

from openprogram.runtime.agent.tool_execution import (
    DEFAULT_STREAM_CAPACITY_CHARS,
    MIN_STREAM_CAPACITY_CHARS,
    ToolReturn,  # noqa: F401 -- @function authors import ToolReturn from here
    _cache_get,
    _cache_key,
    _cache_set,
    _normalize_result as _normalize_result_impl,
    dispatch_sandbox_error,
    invoke_callable,
    timeout_tool_result,
)
import logging
from openprogram.programs._host.tool_schema import _null_defaults
from openprogram.runtime.agent.tool_schema import (
    _PROGRAM_EXCLUDED_PARAMS,
    _build_parameters_schema,
    _parse_docstring,
    _resolved_annotations,
    _widen_optionals_to_null,
    cancel_parameter,
    is_injected_parameter,
)

_log = logging.getLogger(__name__)

def _normalize_result(raw: Any, *, call_id: str, cap: int | None = None) -> AgentToolResult:
    return _normalize_result_impl(raw, call_id=call_id, cap=cap)


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

# The provider tool call running in this context is the runtime's
# (``runtime.agent.scopes.state``): ``_execute`` binds it around a call.


class Tier(str, Enum):
    """How the model sees a registered entry (program-model.md §5).

    ``RESIDENT``: its schema is in every tools array. ``DEFERRED``: only its
    name is listed; ``tool_search`` loads the schema when the model needs it.
    ``HIDDEN``: callable from Python, never shown to the model. Whether a
    call waits for the user's approval is the entry's approval policy
    (``requires_approval``), which applies on top of any tier.
    """

    RESIDENT = "resident"
    DEFERRED = "deferred"
    HIDDEN = "hidden"


def owner_kind(owner: str) -> str:
    """``tool``, ``plugin`` or ``application`` for a tool owner string.

    Built-in tools have no owner or ``tool:<name>``; ``plugin:<name>`` is a
    plugin; everything else (``application:<id>``, ``external:<package>``
    and a user package's bare name) is an application.
    """
    if not owner or owner.startswith("tool:"):
        return "tool"
    if owner.startswith("plugin:"):
        return "plugin"
    return "application"


def tool_owner(t: Any) -> str:
    """The owner of a registered entry: ``_program_owner`` recorded by its
    ProgramContext, else the package owner ``register_entries`` recorded."""
    return getattr(t, "_program_owner", None) or getattr(t, "_package_owner", None) or ""


def application_of(owner: str) -> str:
    """The application id an ``application:<id>`` owner names, else ``""``."""
    return owner[len("application:"):] if owner.startswith("application:") else ""


def tool_tier(t: Any) -> Tier:
    """The registered tier of ``t``.

    Tool-like objects built outside the registry carry only the ``_defer``
    flag; they read as deferred or resident from it.
    """
    tier = getattr(t, "_tier", None)
    if isinstance(tier, Tier):
        return tier
    return Tier.DEFERRED if getattr(t, "_defer", False) else Tier.RESIDENT


def set_tier(t: Any, tier: Tier | str) -> Any:
    """Give ``t`` its tier; ``_defer`` mirrors it for the dispatch readers.

    A registered tool also moves in or out of the hidden index.
    """
    tier = Tier(tier)
    setattr(t, "_tier", tier)
    setattr(t, "_defer", tier is Tier.DEFERRED)
    name = getattr(t, "name", None)
    with _registry_lock:
        if name is not None and _registry.get(name) is t:
            if tier is Tier.HIDDEN:
                _unexposed.add(name)
            else:
                _unexposed.discard(name)
    return t


def as_resident(t: Any) -> Any:
    """A resident copy of ``t`` for one request; the registered tool is unchanged."""
    if tool_tier(t) is not Tier.DEFERRED:
        return t
    from copy import copy
    promoted = copy(t)
    setattr(promoted, "_tier", Tier.RESIDENT)
    setattr(promoted, "_defer", False)
    return promoted


_registry: dict[str, AgentTool] = {}
_toolset_membership: dict[str, set[str]] = {}      # tool_name → set of toolsets
_unsafe_in_channel: dict[str, set[str]] = {}       # tool_name → set of unsafe-in channels
# The names whose tier is ``Tier.HIDDEN`` — Python-callable helpers that
# never appear in any LLM tools array. ``set_tier`` and ``register`` keep it.
_unexposed: set[str] = set()
# ponytail: one lock for register + iterate; split if watcher/request contention shows up
_registry_lock = threading.Lock()
_allowed_tool_names: contextvars.ContextVar[Optional[set[str]]] = contextvars.ContextVar(
    "_allowed_tool_names", default=None,
)


def register(tool: AgentTool, *, toolsets: list[str] = (),
             unsafe_in: list[str] = (), expose: bool = True) -> AgentTool:
    """Register a tool. Same name → overwrite (last import wins).

    `toolsets` lists the named groups this tool belongs to (e.g.
    ["core", "research"]). `unsafe_in` lists channel sources where
    the tool should be hidden by default (e.g. ["wechat"]). The tool's
    tier (``_tier``) is kept; `expose=False` makes it ``Tier.HIDDEN``:
    out of every LLM tools array, still Python-callable and in the
    registry.
    """
    _departed.pop(getattr(tool, "name", None), None)
    if not expose:
        setattr(tool, "_tier", Tier.HIDDEN)
    elif not isinstance(getattr(tool, "_tier", None), Tier):
        setattr(tool, "_tier", tool_tier(tool))
    setattr(tool, "_defer", tool._tier is Tier.DEFERRED)
    with _registry_lock:
        _registry[tool.name] = tool
        if toolsets:
            _toolset_membership.setdefault(tool.name, set()).update(toolsets)
        if unsafe_in:
            _unsafe_in_channel.setdefault(tool.name, set()).update(unsafe_in)
        if tool._tier is Tier.HIDDEN:
            _unexposed.add(tool.name)
        else:
            _unexposed.discard(tool.name)   # re-register as exposed clears prior opt-out
    return tool


def unregister(name: str, *, reason: str = "") -> None:
    """Remove a tool, as when a Program package is reloaded or deleted.

    A conversation that loaded it keeps its definition and is told why a
    call of it fails (``unavailable_tool``); ``reason`` says why."""
    if reason:
        mark_unavailable([name], reason)
    with _registry_lock:
        _registry.pop(name, None)
        _toolset_membership.pop(name, None)
        _unsafe_in_channel.pop(name, None)
        _unexposed.discard(name)


# Programs whose loading was put off until a lookup needs them (a script's
# run defers the owner's; ``registry.ensure_owner_programs``, and the
# ``openprogram.programs`` package defers built-in tool/program loading).
_pending_loader: Optional[Callable[[], None]] = None


def before_lookup(loader: Optional[Callable[[], None]]) -> None:
    """Run ``loader`` before the next registry lookup; ``None`` clears it."""
    global _pending_loader
    _pending_loader = loader


def before_lookup_pending(loader: Optional[Callable[[], None]]) -> bool:
    return _pending_loader is loader


def _load_pending() -> None:
    loader = _pending_loader
    if loader is not None:
        loader()


def get(name: str) -> Optional[AgentTool]:
    _load_pending()
    with _registry_lock:
        return _registry.get(name)


def current_tool(tool: AgentTool) -> AgentTool:
    """``tool`` as it describes itself now: a copy with its ``describe`` hook applied, or ``tool`` itself."""
    describe = getattr(tool, "_describe", None)
    if describe is None:
        return tool
    try:
        fresh = describe() or {}
    except Exception:
        # A failing hook leaves the registered description, which names everything.
        _log.debug("describe hook failed for %s", tool.name, exc_info=True)
        return tool
    if not fresh:
        return tool
    copied = copy.copy(tool)
    if "description" in fresh:
        copied.description = fresh["description"]
    if "parameters" in fresh:
        copied.parameters = fresh["parameters"]
    return copied


def all_tools() -> list[AgentTool]:
    _load_pending()
    with _registry_lock:
        return list(_registry.values())


def unsafe_in_for(tool_name: str) -> set[str]:
    """Read the live unsafe_in metadata for a single function. Looks at
    the in-process channel registry that ``@function(unsafe_in=[...])``
    populates so the answer reflects whatever plugins are loaded right
    now.
    """
    _load_pending()
    return _unsafe_in_channel.get(tool_name, set())


def exposed_names() -> set[str]:
    """Every registered tool name whose tier is not hidden: the universe
    every preset and the per-call cascade filter subsets of, so an MCP
    tool or a newly loaded application entry is visible on registration."""
    _load_pending()
    with _registry_lock:
        return set(_registry.keys()) - _unexposed


def filter_for(*, names: Optional[list[str]] = None,
               toolset: Optional[str] = None,
               source: Optional[str] = None) -> list[AgentTool]:
    """Pick tools by name list, toolset name, or both. Excludes any
    tool flagged unsafe in `source`.
    """
    from openprogram.runtime.permissions.tool_profiles import FORMER_NAMES

    _load_pending()
    with _registry_lock:
        if names is not None:
            current = dict.fromkeys(n if n in _registry else FORMER_NAMES.get(n, n) for n in names)
            candidates = [t for t in (_registry.get(n) for n in current) if t is not None]
        elif toolset is not None:
            candidates = [t for t in _registry.values()
                          if toolset in _toolset_membership.get(t.name, ())]
        else:
            candidates = list(_registry.values())
        if source:
            candidates = [t for t in candidates
                          if source not in _unsafe_in_channel.get(t.name, ())]
        return candidates


def reset_registry() -> None:
    """Test-only — wipe registered tools so test imports are repeatable."""
    with _registry_lock:
        _registry.clear()
        _toolset_membership.clear()
        _unexposed.clear()
        _unsafe_in_channel.clear()
    _allowed_tool_names.set(None)
    _turn_resident_names.set((None, frozenset()))


def snapshot_registry() -> dict:
    """Test-only — capture the full registry state (deep copy) so it can be
    restored later via :func:`restore_registry`. Use this instead of a bare
    :func:`reset_registry` in teardown: reset_registry() empties the shared
    process-wide registry, and since the real tool modules are already
    imported (cached in sys.modules) their ``@function`` decorators won't
    re-fire — leaving every *later*-running test to see an empty registry.
    Snapshot before, restore after, and the isolation stays local."""
    _load_pending()
    with _registry_lock:
        return {
            "registry": dict(_registry),
            "toolset_membership": {k: set(v) for k, v in _toolset_membership.items()},
            "unsafe_in_channel": {k: set(v) for k, v in _unsafe_in_channel.items()},
            "unexposed": set(_unexposed),
        }


def restore_registry(snapshot: dict) -> None:
    """Test-only — put the registry back to a :func:`snapshot_registry` state."""
    with _registry_lock:
        _registry.clear()
        _registry.update(snapshot["registry"])
        _toolset_membership.clear()
        _toolset_membership.update(
            {k: set(v) for k, v in snapshot["toolset_membership"].items()})
        _unsafe_in_channel.clear()
        _unsafe_in_channel.update(
            {k: set(v) for k, v in snapshot["unsafe_in_channel"].items()})
        _unexposed.clear()
        _unexposed.update(snapshot["unexposed"])


# ---------------------------------------------------------------------------
# Approval gate evaluator
# ---------------------------------------------------------------------------

def _evaluate_approval(
    requires_approval: Union[bool, Callable[..., Any], None],
    args: dict[str, Any],
) -> tuple[bool, Optional[str]]:
    """Returns (needs_approval, reason).

    - True → always require approval (reason=None)
    - callable → invoke with **args; bool result, or string reason
      (truthy str = require, return the reason for the UI prompt)
    """
    if requires_approval is None or requires_approval is False:
        return False, None
    if requires_approval is True:
        return True, None
    try:
        verdict = requires_approval(**args)
    except Exception:
        # Conservative: if the gate function blows up, require approval
        return True, "approval gate raised; defaulting to require"
    if verdict is True:
        return True, None
    if verdict is False or verdict is None:
        return False, None
    if isinstance(verdict, str):
        return True, verdict
    return bool(verdict), None


# ---------------------------------------------------------------------------
# Streaming tail accumulator
# ---------------------------------------------------------------------------
#
# Long-running tools emit progress through ``on_update(text)``. Without
# a bound, megabyte-scale streams (a noisy shell command, a browser
# console dump) grow without limit in memory. The accumulator keeps
# at most ``capacity`` characters from the *tail*; head bytes drop
# when capacity overflows. Modelled on claude-code's
# ``EndTruncatingAccumulator`` pattern.

class _TailAccumulator:
    """Bounded ring buffer for streamed progress text.

    ``push(text)`` is O(1) amortised; head bytes are evicted lazily
    when total exceeds capacity. ``dump()`` returns the current
    tail, prefixed with a ``[…N chars dropped…]`` marker when content
    has been evicted.
    """

    __slots__ = ("_capacity", "_buf", "_total", "_dropped")

    def __init__(self, capacity: int) -> None:
        self._capacity = max(MIN_STREAM_CAPACITY_CHARS, capacity)
        self._buf: list[str] = []
        self._total: int = 0
        self._dropped: int = 0

    def push(self, text: str) -> None:
        if not text:
            return
        self._buf.append(text)
        self._total += len(text)
        if self._total <= self._capacity:
            return
        # Evict from the head until under capacity. Amortised O(1):
        # each character is dropped at most once.
        excess = self._total - self._capacity
        i = 0
        while i < len(self._buf) and excess > 0:
            seg = self._buf[i]
            if len(seg) <= excess:
                excess -= len(seg)
                self._dropped += len(seg)
                self._total -= len(seg)
                i += 1
            else:
                self._buf[i] = seg[excess:]
                self._dropped += excess
                self._total -= excess
                excess = 0
        if i:
            del self._buf[:i]

    def dump(self) -> str:
        body = "".join(self._buf)
        if self._dropped <= 0:
            return body
        return f"[…{self._dropped:,} chars dropped from head…]\n{body}"


# ---------------------------------------------------------------------------
# The decorator
# ---------------------------------------------------------------------------

def function(
    fn: Optional[Callable] = None,
    *,
    # Model-facing surface (Claude Code Tool contract)
    name: Optional[str] = None,
    description: Optional[str] = None,
    label: Optional[str] = None,
    parameters: Optional[dict[str, Any]] = None,
    # Result handling
    max_result_weight: Optional[int] = None,
    stream_capacity_chars: Optional[int] = None,
    # Time
    timeout: Optional[float] = None,
    timeout_min: Optional[float] = None,
    timeout_max: Optional[float] = None,
    # Cache
    cache: bool = False,
    cache_ttl: float = 300.0,
    # Gating (declarative; reads consolidated in ``is_available_agent_tool``)
    check_fn: Optional[Callable[[], bool]] = None,
    requires_env: tuple = (),
    can_use: Optional[Callable[[], bool]] = None,
    describe: Optional[Callable[[], dict[str, Any]]] = None,
    requires_approval: Union[bool, Callable[..., Any], None] = None,
    accept_edits_safe: bool = False,   # acceptEdits 档下自动放行（写安全工具）
    # Selection metadata
    toolset: list[str] = (),               # Hermes — TOOLSETS membership
    unsafe_in: list[str] = (),              # OpenClaw — channel blacklist
    expose: bool = True,                    # Layer 2 — False hides from LLM
    # Layer 1 (Claude Code "conditional import") + Layer 6 ("deferred")
    available_if: Optional[Callable[[], bool]] = None,
    defer: bool = False,
    search_hint: Optional[str] = None,
    sends_on_behalf: bool = False,
    register_globally: bool = True,
    # Dispatch-layer sandbox / URL fail-closed. None = infer from
    # path/file_path + tool name. {} / [] = explicit exemption.
    path_params: Optional[dict[str, str]] = None,
    url_params: Optional[list[str]] = None,
):
    """Wrap a plain function as a registered AgentTool.

    Author writes a normal sync/async Python function with type hints
    and a Google-style docstring. The decorator extracts:

      - name: from override or ``fn.__name__``
      - description: from override or first docstring paragraph
      - parameters JSON schema: from override or fn signature +
        docstring "Args:" section

    Runtime extras (declarative kwargs):

      max_result_weight: a smaller bound than the model's for this
        tool's results, as a weight (``state.store.session.weight``: a CJK character
        counts 1, anything else 0.25). The tool itself never cuts: the
        agent loop bounds every result once, to the smaller of this and
        ``spill.result_cap()``, saving the whole text to the
        conversation's ``files/<sha256>.txt`` (the profile's
        ``tool_results/`` outside a conversation) and naming it in the
        result. A larger value has no effect.
      stream_capacity_chars: bound on the streaming on_update tail
        accumulator. Defaults to ``DEFAULT_STREAM_CAPACITY_CHARS``.

      timeout: hard kill after N seconds (``asyncio.wait_for``).
      timeout_min / timeout_max: when set AND the wrapped function
        declares a ``timeout`` parameter, the LLM-passed value is
        clamped into ``[timeout_min, timeout_max]`` and used as both
        the framework's wait_for budget and the function-body value.

      cache + cache_ttl: memoize successful results for this definition.

      check_fn: no-arg callable; returns False to mark the function
        unavailable (e.g. missing optional dep). Distinct from
        ``can_use`` — check_fn is process-level, can_use is session-
        level.
      requires_env: env-var names that must be set for the function
        to be available (e.g. ``("OPENAI_API_KEY",)``).
      can_use: no-arg session-level pre-flight. Returns False to hide
        the function from this session's tool list. Modelled on
        Claude Code's role/policy gating; distinct from ``check_fn``
        (env presence) and ``unsafe_in`` (channel blacklist).
      describe: no-arg callable returning ``description`` and/or
        ``parameters`` as they stand now. The tool list is resolved
        with them each time (``current_tool``), so a tool names only
        what this computer offers at the moment: a target that is not
        configured, or a browser without its extension, is left out
        instead of described and then refused.
      requires_approval: True | False | callable(**args) -> bool|str.
        Read by the dispatcher's approval wrapper.

      toolset / unsafe_in: registry-side metadata. Toolset places this
        function in named presets (research, browser, …); unsafe_in
        drops it when the request came in on a blacklisted channel.

      available_if: no-arg callable evaluated *once at decoration time*.
        Returns False → registration is skipped entirely; the function
        does not enter ``_registry`` and is unreachable for the rest
        of the process. This is the equivalent of Claude Code's
        layer 1 (conditional ``require()`` based on build flag or
        ``USER_TYPE``). Use it for features that should be absent
        from a build, not just hidden — e.g. enterprise-only tools
        in an open build, or test-only fixtures in production.
        Distinct from ``check_fn`` (queried every call) and ``can_use``
        (queried every session); ``available_if`` runs once and the
        decision is permanent for this process.
      defer: when True, the function is registered but its full
        parameters schema is NOT shipped to the LLM in the default
        tools array. Instead it appears in a "deferred catalog"
        passed through the system prompt; the LLM has to call
        ``tool_search(select="<name>,...")`` to bring the schema
        into the next provider request's tools array. Matches Claude Code's
        ``shouldDefer`` flag + ToolSearch flow. Use this for tools
        whose schemas are large (MCP tools, niche helpers) so the
        common-path prompt stays cheap; the LLM still discovers
        them by name from the catalog listing.

      path_params: map of arg name → ``"read"`` / ``"write"``. Checked
        against ``validate_read_path`` / ``validate_write_path`` before
        the body runs. ``None`` falls back to ``path`` / ``file_path``
        plus the tool name (unknown direction → write). ``{}`` exempts.
      url_params: arg names checked with ``normalize_url`` (http/https
        only). ``None`` / ``[]`` means no URL check at dispatch.

    Framework injects three optional kwargs into the wrapped fn if it
    declares them in its signature:

      cancel:    asyncio.Event — set when the user aborts.
      on_update: callable(text) — write a progress line; routed through
        a bounded tail accumulator so unbounded streams don't OOM.
      timeout:   if the LLM passed a value AND timeout_min/timeout_max
        are configured, the framework clamps it and forwards the
        clamped value here.
    """
    if fn is None:
        def _inner(f):
            return function(
                f, name=name, description=description, label=label,
                parameters=parameters,
                max_result_weight=max_result_weight,
                stream_capacity_chars=stream_capacity_chars,
                timeout=timeout, timeout_min=timeout_min,
                timeout_max=timeout_max,
                cache=cache, cache_ttl=cache_ttl,
                check_fn=check_fn, requires_env=requires_env,
                can_use=can_use, describe=describe,
                requires_approval=requires_approval,
                accept_edits_safe=accept_edits_safe,
                toolset=toolset, unsafe_in=unsafe_in, expose=expose,
                available_if=available_if, defer=defer,
                search_hint=search_hint, sends_on_behalf=sends_on_behalf,
                register_globally=register_globally,
                path_params=path_params, url_params=url_params,
            )
        return _inner

    # Layer 1 — conditional import / registration.
    # Evaluated once, here, at decoration time. If the predicate is
    # set and returns falsy (or raises), we short-circuit the entire
    # decorator: no AgentTool is built, no entry lands in _registry,
    # and ``get(name)`` will return None forever in this process.
    # The undecorated function is returned so any module-level
    # ``some_fn = function(...)(impl)`` callers don't get None.
    if available_if is not None:
        try:
            if not available_if():
                return fn
        except Exception:
            return fn

    actual_name = name or fn.__name__
    registration = object() if cache else None
    sig = inspect.signature(fn)
    doc_desc, _ = _parse_docstring(fn.__doc__ or "")
    actual_description = description or doc_desc or fn.__name__
    # Single exit point for a tool's parameter schema — whether hand-written
    # (``parameters=``) or generated from the signature. Widen every optional
    # param (one not in ``required``) to also accept null, so the model can
    # pass ``null`` for "unspecified" without the validator rejecting the whole
    # call. This matches the OpenAI strict / Structured-Outputs convention
    # ("all fields required, optionality via a null type") and covers ALL
    # tools uniformly — including the ~80 hand-written-schema params that the
    # generator path never touched.
    actual_parameters = _widen_optionals_to_null(
        parameters or _build_parameters_schema(fn))
    null_defaults = _null_defaults(fn, sig)
    is_async_fn = inspect.iscoroutinefunction(fn)
    accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    accepted_params = frozenset(
        k for k, p in sig.parameters.items()
        if p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    )
    allowed_schema_params = list((actual_parameters.get("properties") or {}).keys())
    # The cancel event goes to the parameter annotated as one, or an
    # unannotated ``cancel`` or ``signal``; ``cancel: bool`` is an argument.
    cancel_param = cancel_parameter(fn, names=("cancel", "signal"))
    accepts_cancel = cancel_param is not None
    accepts_on_update = "on_update" in sig.parameters and is_injected_parameter(
        "on_update", _resolved_annotations(fn).get("on_update"), _PROGRAM_EXCLUDED_PARAMS)
    accepts_timeout = "timeout" in sig.parameters
    timeout_is_clampable = (
        accepts_timeout
        and (timeout_min is not None or timeout_max is not None)
    )

    async def _execute_bound(call_id: str,
                              args: dict[str, Any],
                              cancel_event,        # asyncio.Event | None
                              on_update_cb) -> AgentToolResult:  # callable | None
        # The public wrapper below binds the id for the complete operation.
        # Keeping the binding outside this body also covers exceptions raised
        # by setup, cache handling, or user code before a normal return.
        def _clear_tool_call(value):
            # Kept as a local identity helper for the early-return branches;
            # cleanup is centralized in the wrapper's finally block.
            return value
        passable_kwargs = dict(args)
        if not accepts_varkw:
            unknown_keys = [k for k in passable_kwargs if k not in accepted_params]
            if unknown_keys:
                hints = []
                for key in unknown_keys[:5]:
                    matches = difflib.get_close_matches(str(key), allowed_schema_params, n=2, cutoff=0.6)
                    if matches:
                        suggested = ", ".join(repr(m) for m in matches)
                        hints.append(f"Unknown parameter {key!r} — did you mean {suggested}?")
                    else:
                        hints.append(f"Unknown parameter {key!r}.")
                if allowed_schema_params:
                    hints.append(f"Allowed parameters: {', '.join(allowed_schema_params[:20])}")
                return _clear_tool_call(AgentToolResult(
                    content=[TextContent(text=f'BAD_ARGUMENT: tool "{actual_name}" does not take '
                                              f'{", ".join(repr(k) for k in unknown_keys)}.\n'
                                              + "\n".join(hints))],
                    is_error=True,
                ))
        # The schema lets null mean "not given" for every optional parameter;
        # one whose type has no None takes its default instead.
        for key, default in null_defaults.items():
            if key in passable_kwargs and passable_kwargs[key] is None:
                passable_kwargs[key] = default
        from openprogram.runtime.jobs.runner import (
            current_job_operation_timeout,
            current_job_operation_timeout_reason,
            record_current_job_activity,
        )
        if accepts_cancel:
            passable_kwargs[cancel_param] = cancel_event

        # Streaming on_update — wrap through a bounded tail buffer so a
        # noisy tool can't grow without limit. The wrapper still forwards
        # text to the dispatcher callback in real time; the accumulator
        # is there as a memory guard, not a queue.
        accumulator = _TailAccumulator(
            stream_capacity_chars
            if stream_capacity_chars is not None
            else DEFAULT_STREAM_CAPACITY_CHARS
        )
        if accepts_on_update:
            loop = asyncio.get_running_loop()

            def _tell(update: str | AgentToolResult) -> None:
                try:
                    on_update_cb(update)
                except Exception:
                    # The caller's progress callback must not break the running tool.
                    _log.debug("tool on_update callback failed", exc_info=True)

            def _on_update(text: str | AgentToolResult) -> None:
                # A result with ``details["progress"]`` says how far the call is; that is no output.
                if isinstance(text, str):
                    accumulator.push(text)
                record_current_job_activity("tool_progress")
                if on_update_cb is None:
                    return
                try:
                    here = asyncio.get_running_loop() is loop
                except RuntimeError:
                    here = False
                if here:
                    _tell(text)
                    return
                # A synchronous tool runs in a thread, and the callback feeds an asyncio queue,
                # which wakes its reader only from the loop's own thread.
                with contextlib.suppress(RuntimeError):  # the loop is closed: nobody listens any more
                    loop.call_soon_threadsafe(_tell, text)
            passable_kwargs["on_update"] = _on_update

        # LLM-controllable timeout — clamp into [timeout_min, timeout_max]
        # and forward the clamped value both to wait_for and to the
        # function body so it can self-manage retries within the budget.
        effective_timeout = timeout
        if timeout_is_clampable and "timeout" in args:
            try:
                requested = float(args["timeout"])
            except (TypeError, ValueError):
                requested = None
            if requested is not None:
                lo = timeout_min if timeout_min is not None else 0.0
                hi = (timeout_max if timeout_max is not None
                      else (timeout if timeout is not None else float("inf")))
                clamped = max(lo, min(hi, requested))
                passable_kwargs["timeout"] = clamped
                effective_timeout = clamped

        try:
            effective_timeout = current_job_operation_timeout(
                effective_timeout,
                preemptibility="async" if is_async_fn else "none",
            )
        except Exception as exc:
            if getattr(exc, "reason_code", None) == "error.nonpreemptible_operation":
                return _clear_tool_call(AgentToolResult(
                    content=[TextContent(text=f"[error] {exc}")],
                    details={"reason_code": exc.reason_code},
                    is_error=True,
                ))
            raise
        record_current_job_activity("operation_start")

        denial = dispatch_sandbox_error(
            actual_name, args,
            path_params=path_params, url_params=url_params,
        )
        if denial is not None:
            return _clear_tool_call(denial)

        # Look up after timeout clamping and sandbox checks, before user code can mutate args.
        if cache:
            cache_key = _cache_key(actual_name, args, registration=registration)
            hit = _cache_get(cache_key)
            if hit is not None:
                return _clear_tool_call(hit)

        try:
            raw = await invoke_callable(
                fn, passable_kwargs,
                timeout=effective_timeout,
                is_async=is_async_fn,
            )
        except asyncio.TimeoutError:
            reason_code = current_job_operation_timeout_reason(effective_timeout)
            return _clear_tool_call(timeout_tool_result(
                actual_name, effective_timeout,
                details={
                    "timeout": True,
                    "reason_code": reason_code or "error.operation_timeout",
                },
            ))
        except asyncio.CancelledError:
            _clear_tool_call(None)
            raise
        except Refused as refused:
            from openprogram.runtime.agent.turns.request import get_turn_request
            return _clear_tool_call(refused.result(mode=getattr(get_turn_request(), "permission_mode", None)))
        except Exception as e:
            return _clear_tool_call(AgentToolResult(
                content=[TextContent(text=f"[error] {type(e).__name__}: {e}")],
                details={"trace": traceback.format_exc()[:2000]},
                is_error=True,
            ))

        result = _normalize_result(
            raw, call_id=call_id,
            cap=max_result_weight,
        )

        if cache and not result.is_error:
            _cache_set(cache_key, result, cache_ttl)

        return _clear_tool_call(result)

    async def _execute(call_id: str,
                       args: dict[str, Any],
                       cancel_event,        # asyncio.Event | None
                       on_update_cb) -> AgentToolResult:  # callable | None
        """Bind the provider id for the whole tool call and always clear it.

        The body may read the id; a node it adds is not the call's record."""
        tool_call_token = _current_tool_call_id.set(call_id)
        identity_token = _tool_call_identity_consumed.set(True)
        try:
            return await _execute_bound(call_id, args, cancel_event, on_update_cb)
        finally:
            _current_tool_call_id.reset(tool_call_token)
            _tool_call_identity_consumed.reset(identity_token)

    agent_tool = _build_and_register_tool(
        name=actual_name,
        description=actual_description,
        parameters=actual_parameters,
        label=label,
        execute=_execute,
        requires_approval=requires_approval,
        accept_edits_safe=accept_edits_safe,
        check_fn=check_fn,
        requires_env=requires_env,
        can_use=can_use,
        describe=describe,
        defer=defer,
        search_hint=search_hint,
        sends_on_behalf=sends_on_behalf,
        toolsets=toolset,
        unsafe_in=unsafe_in,
        expose=expose,
        register_globally=register_globally,
    )
    setattr(agent_tool, "_source_module", fn.__module__)
    # The scheduler and sandbox use the same explicit read/write declarations.
    setattr(agent_tool, "_path_params", dict(path_params) if path_params is not None else None)
    return agent_tool


def _build_and_register_tool(
    *,
    name: str,
    description: str,
    parameters: dict[str, Any],
    label: Optional[str],
    execute: Callable,
    requires_approval: Any = None,
    accept_edits_safe: bool = False,
    check_fn: Optional[Callable[[], bool]] = None,
    requires_env: Any = (),
    can_use: Optional[Callable[[], bool]] = None,
    describe: Optional[Callable[[], dict[str, Any]]] = None,
    defer: bool = False,
    search_hint: Optional[str] = None,
    sends_on_behalf: bool = False,
    toolsets: Any = (),
    unsafe_in: Any = (),
    expose: bool = True,
    register_globally: bool = True,
) -> AgentTool:
    """Single source of truth for "build AgentTool + attach sidecars +
    register".

    Used by both ``@function`` (called inline at the end of the
    decorator body) and ``register_agent_method`` (called
    after the wrapper is constructed). Keeping the construction in one
    place means the sidecar contract — which attrs are required, what
    types they hold — has one definition. Adding a new gating layer
    or sidecar attr in the future only requires editing this helper;
    both registration paths use it.
    """
    agent_tool = AgentTool(
        name=name,
        description=description,
        parameters=parameters,
        label=label or name,
        execute=execute,
    )
    # Dispatcher reads ``_requires_approval`` via ``tool_requires_approval``;
    # the gating triad (_check_fn / _requires_env / _can_use) is read by
    # ``is_available_agent_tool`` for the 4th of the 6 selection layers.
    setattr(agent_tool, "_requires_approval", requires_approval)
    from openprogram.runtime.conversation.checkpoint import _callable_descriptor
    implementation = _callable_descriptor(execute)
    if implementation is not None:
        setattr(agent_tool, "_runtime_implementation", implementation)
    # acceptEdits 档下自动放行的"写安全"工具（read/write/edit 等）。命令类
    # （bash/exec）保持 False，acceptEdits 下仍审批。见 docs/reference/design/runtime/security/permission-decision.html。
    setattr(agent_tool, "_accept_edits_safe", bool(accept_edits_safe))
    setattr(agent_tool, "_check_fn", check_fn)
    setattr(agent_tool, "_requires_env", tuple(requires_env))
    setattr(agent_tool, "_can_use", can_use)
    setattr(agent_tool, "_describe", describe)
    if isinstance(search_hint, str):
        clean_hint = " ".join(search_hint.split()).strip()
        if clean_hint:
            setattr(agent_tool, "_search_hint", clean_hint)
    if sends_on_behalf:
        setattr(agent_tool, "_sends_on_behalf", True)
    # Stream/DAG projections need the function's visibility policy before the
    # body enters. ``@function`` only has a boolean tool exposure switch;
    # false means no persisted node, while the agentic decorator overwrites
    # this with its richer io/llm/full/hidden policy below.
    setattr(agent_tool, "_dag_expose", "full" if expose else "hidden")
    # The exposure tier; ``split_tools_for_dispatch`` reads it to decide
    # whether to ship the full schema in the provider tools array or leave
    # it to be loaded later via ``tool_search``.
    set_tier(agent_tool, Tier.HIDDEN if not expose
             else Tier.DEFERRED if defer else Tier.RESIDENT)

    if register_globally:
        register(agent_tool, toolsets=list(toolsets), unsafe_in=list(unsafe_in),
                 expose=expose)

    return agent_tool


# ---------------------------------------------------------------------------
# Dispatcher hook — read approval policy off a tool
# ---------------------------------------------------------------------------

def tool_requires_approval(t: AgentTool, args: dict[str, Any]) -> tuple[bool, Optional[str]]:
    """Resolve a tool's approval policy for these args. Used by the
    dispatcher right before executing the tool."""
    policy = getattr(t, "_requires_approval", None)
    return _evaluate_approval(policy, args)


#: Why a tool a conversation may have loaded is gone, by name: its MCP server
#: disconnected, its package was removed. Cleared when it registers again.
_departed: dict[str, str] = {}

#: What a call of a loaded tool that is gone says when no reason was kept.
UNAVAILABLE_DEFAULT = "it is no longer available"


def mark_unavailable(names: Any, reason: str) -> None:
    """Record why the tools ``names`` are leaving the registry."""
    for name in names or ():
        if isinstance(name, str) and name:
            _departed[name] = reason


def unavailable_reason(name: str) -> str:
    return _departed.get(name) or UNAVAILABLE_DEFAULT


#: The tools this turn sends with their schema whatever their registered
#: tier (a deferred tool the turn made resident, ``as_resident``): the allowed
#: set they were installed with and their names. Read only while that set is
#: the one in force, so a scope installed any other way never inherits them.
_turn_resident_names: contextvars.ContextVar[tuple[Any, frozenset[str]]] = contextvars.ContextVar(
    "_turn_resident_names", default=(None, frozenset()),
)
