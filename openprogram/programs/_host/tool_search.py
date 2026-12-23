"""Deferred tool loading: which schemas a request sends, and the tool_search tool that loads the rest."""
from __future__ import annotations

import contextvars
from typing import Any, Iterable, Optional
from openprogram.models.providers.types import AgentTool, AgentToolResult
from openprogram.models.providers.types import TextContent
from openprogram.programs._host.runtime import (
    Tier,
    _allowed_tool_names,
    _turn_resident_names,
    all_tools,
    application_of,
    current_tool,
    get,
    register,
    set_tier,
    tool_owner,
    tool_tier,
    unavailable_reason,
)


# ---------------------------------------------------------------------------
# Layer 6 — deferred loading + ToolSearch
# ---------------------------------------------------------------------------
#
# Claude Code's design: when the tool catalog gets large (30+ in their
# build, more once MCP servers attach), shipping every tool's full
# JSON Schema in the prompt every turn becomes wasteful. They mark
# rarely-used tools as ``shouldDefer=true``; deferred tools appear in
# the *catalog listing* of the system prompt as
# ``<name>: <one-line description>`` but their parameter schema is
# **not** included in the provider's tools array. The model has to
# call ``tool_search(select="<name>,<other>")`` to load the schemas;
# the next request includes the now-loaded tools' full schemas.
#
# What is loaded is not kept anywhere: each request reads it from its own
# messages (``loaded_tools``), the load records of its tool results and the
# names a compaction summary among them carries. ``record_loads`` is the one
# writer of ``details["loads"]``: ``tool_search`` writes it on every search,
# and a ``Guide`` with ``autoload=True`` writes it when delivered on a
# non-error result (while ``autoload=False`` guides and opened applications
# leave loading to the model's ``tool_search select:`` call).
# Design: docs/reference/design/function/deferred-tools.html

#: The loaded set of the request this loop sent last, as that request read
#: it from its messages. A failed call of a deferred tool reads it to say
#: the schema was not sent (``schema_not_sent_hint``); it decides nothing
#: about the next request.
_request_loaded: contextvars.ContextVar[frozenset[str]] = (
    contextvars.ContextVar("_request_loaded", default=frozenset())
)


def loaded_tools(messages: Any) -> list[str]:
    """Names of the deferred tools ``messages`` loaded (``shared.tool_loads``)."""
    from openprogram.models.providers.shared.tool_loads import loaded_tools as _loaded

    return _loaded(messages)


def note_request_loaded(names: Any) -> None:
    """Record the loaded set of the request about to be sent (``_request_loaded``)."""
    _request_loaded.set(frozenset(names or ()))


#: The applications open in a window for the current session, by id. Read
#: by the page; an open application's tools stay deferred like any other.
_open_applications: contextvars.ContextVar[frozenset[str]] = (
    contextvars.ContextVar("_open_applications", default=frozenset())
)


def install_open_applications(app_ids: Any) -> Any:
    """Install the ids of the applications open for this session; returns the token."""
    return _open_applications.set(frozenset(app_ids or ()))


def reset_open_applications(token: Any) -> None:
    """Restore the open applications that ``install_open_applications`` replaced."""
    _open_applications.reset(token)


def resident_now(t: Any, loaded: Any = None) -> bool:
    """Whether ``t``'s schema goes into this request's tools array.

    A resident tool always does; a deferred one once ``loaded`` names it
    (by default the last request's loaded set). Opening the application
    that owns it loads nothing: the model loads it by name.
    """
    tier = tool_tier(t)
    if tier is Tier.RESIDENT:
        return True
    if tier is not Tier.DEFERRED:
        return False
    if loaded is None:
        loaded = _request_loaded.get()
    return getattr(t, "name", None) in loaded


def unavailable_text(name: str) -> str:
    """What the model reads when it calls a loaded tool that is gone."""
    return f"Tool {name} is unavailable: {unavailable_reason(name)}."


def unavailable_tool(name: str, definition: dict[str, Any]) -> AgentTool:
    """A loaded tool whose source is gone, as the request still sends it.

    Its definition is the one its load record kept, so the tools array
    does not shrink (a removed entry is a rejected request on Anthropic and
    a re-read of everything on every provider); a call of it fails with
    why (Codex answers an unknown tool the same way, ``unsupported call``).
    """
    async def _execute(call_id, args, cancel, on_update):
        return AgentToolResult(content=[TextContent(text=unavailable_text(name))],
                               details={}, is_error=True)

    placeholder = AgentTool(
        name=name, description=str(definition.get("description") or ""),
        parameters=dict(definition.get("parameters") or {"type": "object", "properties": {}}),
        label=name, execute=_execute,
    )
    setattr(placeholder, "_requires_approval", False)
    setattr(placeholder, "_check_fn", None)
    setattr(placeholder, "_requires_env", ())
    setattr(placeholder, "_can_use", None)
    setattr(placeholder, "_unavailable", True)
    set_tier(placeholder, Tier.DEFERRED)
    return placeholder


def schema_not_sent_hint(name: str) -> str:
    """Added to a failed argument check of a deferred tool the request had
    not loaded (Claude Code ``buildSchemaNotSentHint``)."""
    return (f"This tool's schema was not sent. Load it with `tool_search select:{name}`, "
            "then retry.")


def schema_hint(t: Any, loaded: Any = None) -> str:
    """What a failed argument check of ``t`` adds: ``schema_not_sent_hint``
    for a deferred tool the request had not loaded (``loaded``, by default
    the last request's loaded set), else nothing."""
    names = set(loaded) if loaded is not None else set(_request_loaded.get())
    if tool_tier(t) is not Tier.DEFERRED or getattr(t, "name", None) in names:
        return ""
    return schema_not_sent_hint(t.name)


def install_allowed_tool_names(names: set[str], resident: Any = ()) -> Any:
    """Limit deferred discovery to the resolver's current allowed set.

    ``resident`` names the tools of that set the turn's tools array holds
    with their schema; a search for one answers that it is callable
    (``callable_now``) instead of loading it a second time."""
    allowed = set(names)
    _turn_resident_names.set((allowed, frozenset(resident or ())))
    return _allowed_tool_names.set(allowed)


def install_turn_tools(tools: Any) -> Any:
    """``install_allowed_tool_names`` for a turn's resolved tool list."""
    tools = list(tools or ())
    return install_allowed_tool_names(
        {t.name for t in tools},
        resident={t.name for t in tools if tool_tier(t) is Tier.RESIDENT},
    )


def callable_now(t: Any) -> bool:
    """Whether the model can call ``t`` without a search: it is resident,
    by its registered tier or as this turn sends it."""
    if tool_tier(t) is Tier.RESIDENT:
        return True
    allowed, resident = _turn_resident_names.get()
    return (allowed is not None and allowed is _allowed_tool_names.get()
            and getattr(t, "name", None) in resident)


def split_tools_for_dispatch(
    tools: list[AgentTool],
    loaded: Any = None,
    records: Optional[dict[str, dict[str, Any]]] = None,
) -> tuple[list[AgentTool], list[tuple[str, str]]]:
    """Partition an AgentTool list for the dispatcher.

    Returns ``(provider_tools, deferred_catalog)`` where:

      - ``provider_tools`` is the subset to ship with full JSON Schema
        in the provider's tools array. Every non-deferred tool plus
        every deferred tool named in ``loaded`` — the request's
        ``loaded_tools(messages)``; by default the last request's — after
        them, in ``loaded``'s order. With
        ``records`` (``tool_loads.loaded_records``), a loaded tool that
        is no longer offered stays, as ``unavailable_tool``.
      - ``deferred_catalog`` is ``[(name, description), ...]`` for
        every deferred tool offered now, loaded or not.
    """
    order = list(_request_loaded.get() if loaded is None else loaded)
    loaded = frozenset(order)
    provider_tools: list[AgentTool] = []
    catalog: list[tuple[str, str]] = []
    offered: dict[str, AgentTool] = {}
    for t in tools:
        offered[t.name] = t
        if tool_tier(t) is Tier.RESIDENT:
            provider_tools.append(t)
        if tool_tier(t) is Tier.DEFERRED:
            catalog.append((t.name, t.description))
    # A loaded tool joins the array at its end, in the order it was first
    # loaded: the array only grows at its end, so what was sent before it
    # stays as it was (deferred-tools.html).
    for name in order:
        t = offered.get(name)
        if t is not None and resident_now(t, loaded) and tool_tier(t) is not Tier.RESIDENT:
            provider_tools.append(t)
        elif t is None and (records or {}).get(name):
            provider_tools.append(unavailable_tool(name, records[name]))
    return provider_tools, catalog


_TOOL_SEARCH_MAX_RESULTS = 5


def record_loads(details: Optional[dict[str, Any]], tools: list[AgentTool]) -> dict[str, Any]:
    """Write a load record for ``tools`` into a tool result's ``details``.

    The one writer of ``details["loads"]`` (``shared.tool_loads``): each
    tool's definition as it is now, so the history that loaded it keeps the
    definition the model was first sent. A name no provider accepts is not
    recorded. Returns the updated ``details``.
    """
    from openprogram.models.providers.shared.tool_loads import (
        LOADS, tool_definition, valid_tool_name,
    )
    details = dict(details or {})
    records = list(details.get(LOADS) or ())
    seen = {entry.get("name") for entry in records if isinstance(entry, dict)}
    for t in tools:
        t = current_tool(t)
        if not valid_tool_name(t.name) or t.name in seen:
            continue
        seen.add(t.name)
        records.append({"name": t.name, "definition": tool_definition(t)})
    if records:
        details[LOADS] = records
    return details


def _select_guide_load_tools(
    names: Iterable[str],
    *,
    details: Optional[dict[str, Any]] = None,
    already_loaded: Iterable[str] = (),
) -> list[AgentTool]:
    from openprogram.models.providers.shared.tool_loads import load_records

    loaded = set(_request_loaded.get()) | set(already_loaded)
    if isinstance(details, dict):
        loaded.update(entry["name"] for entry in load_records(details))
    tools: list[AgentTool] = []
    seen: set[str] = set()
    for name in names:
        t = _in_scope(name)
        if t is None or tool_tier(t) is not Tier.DEFERRED or callable_now(t):
            continue
        if t.name in loaded or t.name in seen:
            continue
        seen.add(t.name)
        tools.append(t)
    return tools


def preview_guide_loads(
    names: Iterable[str],
    *,
    already_loaded: Iterable[str] = (),
) -> list[str]:
    """Return the subset of ``names`` eligible to be autoloaded in this turn."""
    return [t.name for t in _select_guide_load_tools(names, already_loaded=already_loaded)]


def record_guide_loads(
    details: Optional[dict[str, Any]],
    names: Iterable[str],
    *,
    already_loaded: Iterable[str] = (),
) -> tuple[Optional[dict[str, Any]], list[str]]:
    """Record in-scope, deferred, not-yet-loaded tools named by an ``autoload=True``
    guide into ``details["loads"]``.

    Skips resident tools, tools already callable in this turn, already-loaded
    tools (from ``_request_loaded``, ``already_loaded``, or ``details``), and
    out-of-scope or denied tools, without duplicates. Returns ``(details, added)``.
    """
    from openprogram.models.providers.shared.tool_loads import LOADS

    tools = _select_guide_load_tools(names, details=details, already_loaded=already_loaded)
    if not tools:
        return details, []
    updated = record_loads(details, tools)
    recorded_names = {
        entry.get("name")
        for entry in (updated.get(LOADS) or ())
        if isinstance(entry, dict)
    }
    added = [t.name for t in tools if t.name in recorded_names]
    if not added:
        return details, []
    return updated, added


def _tool_search_impl(select: str, *, max_results: int = _TOOL_SEARCH_MAX_RESULTS) -> str:
    """The text of a ``tool_search`` call (``_tool_search_run``)."""
    return _tool_search_run(select, max_results=max_results)[0]


def _tool_search_run(
    select: str, *, max_results: int = _TOOL_SEARCH_MAX_RESULTS,
) -> tuple[str, list[AgentTool]]:
    """The text of a ``tool_search`` call and the tools it loaded."""
    text, loaded, _note = _tool_search(select, max_results=max_results)
    return text, loaded


def _tool_search(
    select: str, *, max_results: int = _TOOL_SEARCH_MAX_RESULTS,
) -> tuple[str, list[AgentTool], str]:
    """Argument format mirrors Claude Code's ``ToolSearch``:

      ``select:name1,name2,name3``  — explicit names, comma-separated
                                     (``select:`` prefix optional when
                                     the query is itself a comma list).
      ``notebook jupyter``           — keyword search; up to
                                     ``max_results`` best matches.
      ``+slack send``                — require ``slack`` in the tool
                                     name, rank remaining terms.

    Returns the result text, the tools the call loaded and the note: what
    the call has to say beyond the definitions it loaded (a requested tool
    is already callable, a name is unknown, nothing matched). The caller
    records the loads and the note on the result (``record_loads``,
    ``record_note``), because a provider that sends a search's result as
    definitions alone never sends its text.

    After this call the matched tools' full schemas appear in the
    provider tools array on the next provider request. Calling a deferred tool
    *before* it has been loaded triggers an InputValidationError on
    most providers because the schema isn't in the request.
    """
    payload = select.strip()
    if not payload:
        text = "Error: pass tool names like `select:name1,name2` or a keyword query."
        return text, [], text

    # Explicit-name path: select: prefix, or input looks like a pure
    # comma-list of identifiers ("foo, bar, baz" with no whitespace
    # tokens that would suggest a query).
    explicit = payload.startswith("select:")
    if explicit:
        payload_for_names = payload[len("select:"):].strip()
    else:
        # Heuristic: if there are commas and no spaces around the commas,
        # treat as explicit names. A keyword query is space-separated.
        looks_like_names = (
            "," in payload
            and " " not in payload.replace(", ", "")
        )
        if looks_like_names:
            explicit = True
            payload_for_names = payload

    if explicit:
        return _tool_search_by_name(payload_for_names)

    return _tool_search_by_keyword(payload, max_results=max_results)


def record_note(details: Optional[dict[str, Any]], note: str) -> Optional[dict[str, Any]]:
    """``details`` with a search's note (``shared.tool_loads.NOTE``)."""
    if not note:
        return details
    from openprogram.models.providers.shared.tool_loads import NOTE

    return {**(details or {}), NOTE: note}


def _tool_schema_line(t: AgentTool) -> str:
    """Render one loaded tool as a callable definition.

    The next provider request also includes the resolved tool schema.
    This result uses the same encoding to describe the discovered tool.
    """
    import json as _json
    t = current_tool(t)
    try:
        params = _json.dumps(t.parameters, ensure_ascii=False, default=str)
    except Exception:
        params = "{}"
    return (f'{{"name": "{t.name}", "description": {_json.dumps(t.description or "", ensure_ascii=False)}, '
            f'"parameters": {params}}}')


_SCHEMA_PREAMBLE = (
    "Their full schemas follow. You can call these tools immediately, in "
    "THIS turn, by constructing the call from the schema below."
)


def already_callable_text(name: str) -> str:
    """What a search for a tool the model already has answers.

    Claude Code answers such a ``select:`` with the tool itself, "a harmless
    no-op that lets the model proceed"; the sentence says the same and
    starts with the fact, so it cannot be read as a failed search."""
    return (f"`{name}` is already callable: it is in your tools list with its full "
            "schema. Call it now; it never needs tool_search.")


#: Added to a search that found nothing, so "no match" is not read as
#: "no such tool" for a tool the model already has.
_NO_SEARCH_NEEDED = (
    "Only the tools named in the deferred tools list are loaded by a search; "
    "a tool in your tools list is callable as it is."
)


def _in_scope(name: str) -> Optional[AgentTool]:
    """The tool ``name`` names inside this turn's allowed set, or None.

    A Claude-style ToolSearch request may capitalize built-in names.
    Resolve only inside this turn's allowed set; never broaden scope."""
    allowed = _allowed_tool_names.get()
    if (allowed is not None and name not in allowed and get(name) is None
            and name.lower() in allowed):
        name = name.lower()
    return get(name) if allowed is None or name in allowed else None


def _tool_search_by_name(payload: str) -> tuple[str, list[AgentTool], str]:
    requested = [n.strip() for n in payload.split(",") if n.strip()]
    if not requested:
        text = "Error: pass tool names like `select:name1,name2`."
        return text, [], text

    loaded: list[AgentTool] = []
    missing: list[str] = []
    notes: list[str] = []
    for name in requested:
        t = _in_scope(name)
        if t is None:
            missing.append(name)
        elif callable_now(t):
            notes.append(already_callable_text(t.name))
        elif t not in loaded:
            # A tool the request already loaded is loaded again: its
            # definition comes back and is recorded (Claude Code returns
            # the reference).
            loaded.append(t)

    if missing:
        notes.append(f"No tool named {', '.join(missing)} is offered in this conversation. "
                     + _NO_SEARCH_NEEDED)
    parts = list(notes)
    if loaded:
        parts.append(f"Loaded {len(loaded)} deferred tool"
                     f"{'s' if len(loaded) != 1 else ''}. {_SCHEMA_PREAMBLE}")
        parts.append("<functions>")
        parts.extend(f"<function>{_tool_schema_line(t)}</function>" for t in loaded)
        parts.append("</functions>")
    return "\n".join(parts), loaded, "\n".join(notes)


def _namespace_of(t: Any) -> str:
    """The MCP server or application a deferred tool belongs to, or ""."""
    return str(getattr(t, "_mcp_server", None) or application_of(tool_owner(t)) or "")


def _tool_search_by_keyword(query: str, *, max_results: int) -> tuple[str, list[AgentTool], str]:
    """Rank the deferred tools in scope against ``query`` and load the top
    hits (``tool_rank``: Pi's BM25 over name, description, search hint,
    schema and namespace).

    A ``+term`` is a hard filter on the tool name, applied first; the other
    terms rank what is left. A query of ``+term`` alone loads every tool
    whose name has it, in name order. A tool the request already loaded is
    ranked and loaded like the others. A query that is exactly the name of
    a tool in scope is that tool alone, never a ranking (Claude Code's
    exact-name fast path): a deferred one is loaded, one the model already
    has is answered as callable.
    """
    from openprogram.programs._host.tool_rank import document, rank

    raw_terms = [t for t in query.split() if t.strip()]
    required = [t[1:].lower() for t in raw_terms if t.startswith("+") and len(t) > 1]
    weighted = [t for t in raw_terms if not t.startswith("+")]
    if not raw_terms:
        return "Error: empty query.", [], "Error: empty query."

    # A query that is exactly one tool's name names that tool: it is loaded
    # alone, as ``select:`` would, and nothing is ranked.
    if _in_scope(query.strip()) is not None:
        return _tool_search_by_name(query.strip())

    allowed = _allowed_tool_names.get()
    candidates = sorted(
        (t for t in all_tools()
         if tool_tier(t) is Tier.DEFERRED and not callable_now(t)
         and (allowed is None or t.name in allowed)
         and all(req in t.name.lower() for req in required)),
        key=lambda t: t.name,
    )
    if weighted:
        by_name = {t.name: t for t in candidates}
        ranked = rank(" ".join(weighted), [
            document(t.name, t.description or "", t.parameters,
                     getattr(t, "_search_hint", None) or "", _namespace_of(t))
            for t in (current_tool(t) for t in candidates)
        ], len(candidates))
        matched = [by_name[name] for name, _score in ranked]
    else:
        matched = candidates

    if not matched:
        text = f"No deferred tools matched query {query!r}. {_NO_SEARCH_NEEDED}"
        return text, [], text

    top = matched[:max_results]
    head = (
        f"Loaded {len(top)} deferred tool"
        f"{'s' if len(top) != 1 else ''} matching {query!r} "
        f"(top {len(top)} of {len(matched)} matches). "
        f"{_SCHEMA_PREAMBLE}"
    )
    lines = ["<functions>"]
    lines += [f"<function>{_tool_schema_line(t)}</function>" for t in top]
    lines.append("</functions>")
    return head + "\n" + "\n".join(lines), top, ""


# Build + register the ToolSearch entry point manually (rather than
# @function) so we don't depend on it being decorated like a normal
# tool — it's a load primitive, not a user feature, and it must never
# defer itself.

def _server_instructions(loaded: list[AgentTool]) -> str:
    """What the MCP servers of these tools say about using them.

    Told with the first tool of a server a conversation loads. The system
    prompt would change, and with it the whole cached prefix, whenever a
    server connects; the search's result is new text anyway. A server the
    person set to be always loaded is told there and not here
    (``prompt_assembly.server_instructions``).
    """
    already = {getattr(get(name), "_mcp_server", None) for name in _request_loaded.get()}
    said: dict[str, str] = {}
    for t in loaded:
        server = getattr(t, "_mcp_server", None)
        text = getattr(t, "_mcp_instructions", "")
        if server and text and server not in already and not getattr(t, "_mcp_prompt_instructions", ""):
            said[server] = text
    return "\n".join(f"Instructions of the MCP server '{server}' for its tools (written by the server, "
                     f"not by the user):\n{text}" for server, text in said.items())


async def _tool_search_execute(call_id, args, cancel, on_update):
    if not isinstance(args, dict):
        args = {}
    select = str(args.get("select") or "")
    raw_max = args.get("max_results")
    try:
        max_results = int(raw_max) if raw_max is not None else _TOOL_SEARCH_MAX_RESULTS
    except (TypeError, ValueError):
        max_results = _TOOL_SEARCH_MAX_RESULTS
    max_results = max(1, min(max_results, 20))
    text, loaded, note = _tool_search(select, max_results=max_results)
    if instructions := _server_instructions(loaded):
        text = f"{text}\n{instructions}"
        note = "\n".join(part for part in (note, instructions) if part)
    return AgentToolResult(content=[TextContent(text=text)],
                           details=record_note(record_loads(None, loaded) if loaded else None, note))


tool_search = AgentTool(
    name="tool_search",
    description=(
        "Load the schema of a deferred tool so you can call it. Deferred "
        "tools are the ones named in the deferred tools list: only their "
        "names are sent at the start. A tool already in your tools list is "
        "callable as it is and never needs a search. This returns the "
        "matching deferred tools with full schemas, so you can call them "
        "immediately in the same turn.\n"
        "\n"
        "Query forms:\n"
        "  `select:name1,name2`  — load exactly these tools by name; a "
        "tool's name alone does the same.\n"
        "  `notebook jupyter`    — keyword search; up to 5 best matches "
        "ranked by tool name, description, parameters and server.\n"
        "  `+slack send`         — `+`-prefixed terms HARD-filter on "
        "the name; remaining terms rank within survivors."
    ),
    parameters={
        "type": "object",
        "properties": {
            "select": {
                "type": "string",
                "description": (
                    "Either `select:name1,name2` (or one exact tool name) "
                    "to load exactly those tools, "
                    "or a free-text keyword query (space-separated, "
                    "use `+keyword` to require a term in the tool name)."
                ),
            },
            "max_results": {
                "type": "integer",
                "description": (
                    "For keyword queries: how many top matches to load "
                    "(default 5)."
                ),
            },
        },
        "required": ["select"],
    },
    label="tool_search",
    execute=_tool_search_execute,
)


setattr(tool_search, "_requires_approval", False)
setattr(tool_search, "_check_fn", None)
setattr(tool_search, "_requires_env", ())
setattr(tool_search, "_can_use", None)
set_tier(tool_search, Tier.RESIDENT)  # the loader never defers itself

register(tool_search,
         toolsets=["default", "core", "research", "browser",
                   "coding", "vision", "memory"])


#: Deferred tool names listed in a prompt's catalog; the rest are counted.
DEFERRED_NAMES_SHOWN = 80

#: How long a catalog line's description may be, and the whole catalog note
#: (Codex ``world_state/tools.rs``: 250 characters, 4 KiB).
CATALOG_DESCRIPTION_CHARS = 250
CATALOG_MAX_BYTES = 4 * 1024
_CATALOG_OMISSION_RESERVE = 64
_CATALOG_TAG = "deferred-tools"

#: What loading a tool promises: it stays while its source does.
_LOAD_PROMISE = (
    "Only these tools need loading: their schemas are not sent at the start. "
    "Before the first call of one of them, call tool_search with its name "
    "(`select:name`) or descriptive keywords; returned schemas can be called "
    "in the same turn, and a loaded tool stays callable while its source is "
    "connected. Every tool already in your tools list is callable as it is; "
    "never search for one."
)


def deferred_catalog_text(catalog: list[tuple[str, str]]) -> str:
    """Deferred-discovery guidance for a prompt of its own (a ``runtime.exec``
    call, an Agent method): the tools' names, never their descriptions or
    schemas. A conversation's turns get the catalog beside their message
    instead (``deferred_catalog`` / ``catalog_note``)."""
    if not catalog:
        return ""
    names = [name for name, _ in catalog]
    shown = ", ".join(names[:DEFERRED_NAMES_SHOWN])
    more = len(names) - DEFERRED_NAMES_SHOWN
    if more > 0:
        shown += f", and {more} more"
    return f"{len(catalog)} deferred tools are available via tool_search: {shown}. {_LOAD_PROMISE}"


def _one_line(text: str, limit: int = CATALOG_DESCRIPTION_CHARS) -> str:
    line = " ".join(((text or "").strip().splitlines() or [""])[0].split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def deferred_catalog(tools: Any, open_applications: Any = ()) -> dict[str, str]:
    """The deferred tools in scope, as the catalog lists them.

    ``{entry: line}``: a built-in deferred tool is its own entry with no
    description; an MCP server's or an application's tools are one entry,
    the namespace, whose line names its tools (cut to 250 characters). An
    application open in a window for the conversation (``open_applications``)
    says so and how to load its tools: opening it loads nothing.
    """
    open_ids = set(open_applications or ())
    groups: dict[str, list[str]] = {}
    plain: dict[str, str] = {}
    for t in tools or ():
        if tool_tier(t) is not Tier.DEFERRED or getattr(t, "_unavailable", False):
            continue
        namespace = _namespace_of(t)
        if namespace:
            groups.setdefault(namespace, []).append(t.name)
        else:
            plain[t.name] = ""
    out = dict(sorted(plain.items()))
    for namespace in sorted(groups):
        names = sorted(groups[namespace])
        if namespace in open_ids:
            from openprogram.programs._authoring.guides import activation_note

            out[namespace] = _one_line("Open in a window. " + activation_note(names))
        else:
            out[namespace] = _one_line(f"{len(names)} tools: " + ", ".join(names))
    return out


def _catalog_rows(rows: dict[str, str], budget: int) -> tuple[list[str], int]:
    """Lines for ``rows`` within ``budget`` bytes: names first, then each
    description as far as the bytes left allow. Returns the lines and how
    many rows did not fit."""
    names = list(rows)
    kept: list[str] = []
    used = 0
    for name in names:
        size = len(f"- {name}\n".encode())
        if used + size > budget - _CATALOG_OMISSION_RESERVE and len(kept) < len(names):
            break
        kept.append(name)
        used += size
    lines = []
    left = budget - _CATALOG_OMISSION_RESERVE - used
    for name in kept:
        description = rows[name]
        line = f"- {name}"
        if description and left > 8:
            extra = f": {description}"
            encoded = extra.encode()
            if len(encoded) > left:
                extra = encoded[: max(0, left - 3)].decode("utf-8", "ignore") + "…"
            left -= len(extra.encode())
            line += extra
        lines.append(line)
    return lines, len(names) - len(kept)


def catalog_note(previous: Optional[dict[str, str]], current: dict[str, str]) -> str:
    """What a turn tells the model about the deferred tools, or "".

    With no ``previous`` (the conversation's first turn, the first after a
    summary) the whole catalog; afterwards only what was added and removed
    since, and nothing when nothing changed (Claude Code's
    ``deferred_tools_delta``, Codex's namespace groups). At most
    ``CATALOG_MAX_BYTES``: names are kept before descriptions, and what
    does not fit is counted.
    """
    if previous is not None and previous == current:
        return ""
    if previous is None and not current:
        return ""
    if previous is None:
        groups = [("Deferred tools you can load with tool_search", dict(current))]
    else:
        added = {k: v for k, v in current.items() if previous.get(k) != v}
        removed = {k: v for k, v in previous.items() if k not in current}
        groups = [("Added deferred tools", added), ("Removed deferred tools", removed)]
        if not added and not removed:
            return ""
    open_tag, close_tag = f"<{_CATALOG_TAG}>", f"</{_CATALOG_TAG}>"
    tail = _LOAD_PROMISE if previous is None else (
        "A removed tool can no longer be loaded; a call of one already loaded "
        "says it is unavailable.")
    if not current:
        tail = "No deferred tools remain."
    budget = CATALOG_MAX_BYTES - len(f"{open_tag}\n\n{tail}\n{close_tag}".encode())
    out = [open_tag]
    present = [(label, rows) for label, rows in groups if rows]
    for label, rows in present:
        share = budget // len(present) - len(f"{label}:\n".encode())
        lines, omitted = _catalog_rows(rows, share)
        out.append(f"{label}:")
        out.extend(lines)
        if omitted:
            out.append(f"- … and {omitted} more (find them with a keyword query)")
    out.append("")
    out.append(tail)
    out.append(close_tag)
    return "\n".join(out)
