"""Single source of truth for "how full is this session's context right now".

Both readers of context occupancy go through here:

- the composer's progress ring (pushed over WS as ``context_stats``), and
- the ``/context`` breakdown panel (``GET /api/sessions/{id}/context``).

They therefore always show the same number.

Two bases produce that number:

``measured``
    A real request just finished. ``total_used`` is what the provider
    billed for that call's prompt (``input_tokens + cache_read``) — the
    ground truth for the graph as it stood at request time.

``estimated``
    The graph changed since the last request (compaction landed, model
    switched, a branch was checked out or deleted). ``total_used`` is
    recomputed from the current *rendered* view with the local
    tokenizer, so the ring moves the moment the graph moves instead of
    lagging a request behind.

The history this module counts is always ``rendered_history`` (active
summary + uncovered tail) — the view the next model call actually
reads. Occupancy must not walk the raw ``get_branch``, which keeps covered
turns for the transcript.

A measured reading also calibrates the estimator: ``calibration`` records
measured/estimated for the same graph, which tells a reader how far the
local estimate drifts from what the provider charges.
"""
from __future__ import annotations

import copy
import json
import logging
import re
import threading
from typing import Callable, Optional

from openprogram.runtime.context.session_dag.render import with_turn_block
from openprogram.state.store.session.reading.one_look import one_reading

_log = logging.getLogger(__name__)


def _bare_profile(agent_id: str) -> dict:
    return {"id": agent_id}


# How an agent id becomes its saved profile. The conversation package,
# which owns agent profiles, registers its loader on import; until then a
# profile is just its id.
_profile_loader: Callable[[str], dict] = _bare_profile


def set_agent_profile_loader(loader: "Callable[[str], dict] | None") -> None:
    """Register how breakdowns load an agent's profile (``None`` resets)."""
    global _profile_loader
    _profile_loader = loader or _bare_profile


def load_agent_profile(agent_id: str) -> dict:
    """The agent's saved profile, through the registered loader."""
    return _profile_loader(agent_id)


def model_ref_window(model: Optional[str], provider: Optional[str] = None) -> Optional[int]:
    """Context window of the model a stored reference names, or ``None``.

    ``model`` is ``provider/model``, ``provider:model`` or a bare id under
    ``provider`` (``catalog.models.split_model_ref``). The window is the
    one compaction reads for the same Model; an unresolvable reference is
    ``None``, never a default.
    """
    if not model:
        return None
    try:
        from openprogram.models.providers.catalog.models import find_model_ref
        from openprogram.runtime.context.token_accounting.tokens import known_context_window
        return known_context_window(find_model_ref(model, provider))
    except Exception:
        _log.debug("model window not resolved for %r", model, exc_info=True)
        return None


def session_model(sess: dict):
    """The Model a session row's next request goes to (the same choice as
    :func:`session_model_window`), or ``None`` when it does not resolve."""
    from openprogram.models.auto_ref import is_auto_pick
    from openprogram.models.providers.catalog.models import find_model_ref

    extra = sess.get("extra_meta") or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except ValueError:
            extra = {}
    if not isinstance(extra, dict):
        extra = {}
    fallback = sess.get("provider_name") or None
    for model, provider in (
        (sess.get("model_override") or extra.get("model_override"),
         sess.get("provider_override") or extra.get("provider_override") or fallback),
        (sess.get("model"), fallback),
    ):
        if model and not is_auto_pick(provider, model):
            try:
                return find_model_ref(model, provider)
            except Exception:
                _log.debug("model not resolved for %r", model, exc_info=True)
                return None
    return None


def session_model_window(sess: dict) -> tuple[str, Optional[int]]:
    """``(model id, window)`` for a session row.

    The branch's own pick (``provider_override`` / ``model_override``)
    first, then the model its last turn ran (``model``, written as
    ``provider/model``). The first one named decides (Auto names none); the
    id is bare and the window is ``None`` when that model does not resolve.
    """
    from openprogram.models.auto_ref import is_auto_pick
    from openprogram.models.providers.catalog.models import split_model_ref

    extra = sess.get("extra_meta") or {}
    if isinstance(extra, str):
        try:
            extra = json.loads(extra)
        except ValueError:
            extra = {}
    if not isinstance(extra, dict):
        extra = {}
    fallback = sess.get("provider_name") or None
    candidates = (
        (sess.get("model_override") or extra.get("model_override"),
         sess.get("provider_override") or extra.get("provider_override") or fallback),
        (sess.get("model"), fallback),
    )
    for model, provider in candidates:
        if model and not is_auto_pick(provider, model):
            return (split_model_ref(model, provider)[1] or "",
                    model_ref_window(model, provider))
    return "", None


BREAKDOWN_CATEGORY_KEYS = (
    "system_prompt",
    "tools_schema",
    "tools_deferred_catalog",
    "mcp_tools",
    "mcp_tools_deferred",
    "memory",
    "skills",
    "messages",
    "unclassified",
)


class _Flight:
    """One breakdown being computed, and the callers waiting for it."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Optional[dict] = None


_flights: dict[tuple, _Flight] = {}
_flights_lock = threading.Lock()


def compute_breakdown(
    session_id: str,
    head_id: Optional[str] = None,
    *,
    context_window: Optional[int] = None,
) -> dict:
    """:func:`_compute_breakdown`, computed once for callers that ask at the same time.

    Opening a conversation asks three times at once (the panel twice and the
    ring), and each computation renders and counts the whole branch: side by
    side they took a second, and held up every other request of the page.
    """
    from openprogram.runtime.context.session_database import default_db

    head = head_id or (default_db().get_session(session_id) or {}).get("head_id")
    key = (session_id, head, context_window)
    with _flights_lock:
        flight = _flights.get(key)
        leads = flight is None
        if leads:
            flight = _flights[key] = _Flight()
    if not leads:
        flight.done.wait()
        if flight.result is not None:
            return copy.deepcopy(flight.result)
        # The computation this one waited for failed; it computes its own.
        return _compute_breakdown(session_id, head_id, context_window=context_window)
    try:
        result = _compute_breakdown(session_id, head_id, context_window=context_window)
        flight.result = copy.deepcopy(result)
        return result
    finally:
        with _flights_lock:
            _flights.pop(key, None)
        flight.done.set()


@one_reading()
def breakdown_key(session_id: str, head_id: str, context_window: Optional[int] = None):
    """What :func:`compute_breakdown` reads for a branch, compared by value.

    Equal keys mean an equal count: the nodes the branch renders (its active
    summary among them) with the stamp of their last change, the prompt and
    tool records, and the model whose replies carry reasoning. No text is read
    for it. ``None`` when the prompt or the tools are not recorded: the count
    then reads the current settings.
    """
    from openprogram.runtime.context.prompt_assembly import system_prompt_node, tool_snapshot_node
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.nodes import changed_at
    from openprogram.state.store.session.reading.visibility import render_context
    from openprogram.state.store.session.session_node_writer import SessionNodeWriter

    try:
        db = default_db()
        graph = SessionNodeWriter(db, session_id).load(frozen=False)
        prompts = [n.id for n in graph.named(system_prompt_node.NODE_NAME)]
        tools = [n.id for n in graph.named(tool_snapshot_node.NODE_NAME)]
        if not head_id or not prompts or not tools:
            return None
        rendered = render_context(graph, head_id=head_id, frame_entry_seq=-1)
        model = session_model(db.get_session(session_id) or {})
        return (head_id, int(context_window or 0),
                f"{getattr(model, 'provider', '')}/{getattr(model, 'id', '')}",
                tuple(prompts), tuple(tools),
                tuple((nid, changed_at(graph.nodes[nid])) for nid in rendered))
    except (AttributeError, KeyError, TypeError):
        _log.debug("context count of %s not reusable", session_id, exc_info=True)
        return None


def _append_extra_block_texts(
    message: dict,
    content: str,
    parts: list[str],
    session_id: Optional[str],
) -> None:
    """Append thinking, text, and tool call/result block strings for token estimation."""
    from openprogram.state.store.session.reading.parts import Part, calls_of, parts_of

    held = parts_of(message)
    if message.get("role") != "tool" and not any(part.call for part in held):
        held += [Part("call", call=call) for call in calls_of(message)]
    for part in held:
        # blocks.text 与顶层 content 常常重复，只在 content 为空时补，避免重复计数。
        if part.type == "thinking" or (part.type == "text" and not content):
            parts.append(part.text or "")
        if (call := part.call) is None:
            continue
        try:
            parts.append(json.dumps({"tool": call.name, "input": call.seen_input, "result": call.seen_output,
                                     "is_error": call.error}, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            _log.debug("tool call not counted for session %s", session_id, exc_info=True)


def _extract_branch_message_texts(
    branch: list,
    audience: str,
    has_tool_snapshot: bool,
    latest_system: str,
    session_id: Optional[str],
    *,
    texts: bool = True,
) -> tuple[list[dict], list, str]:
    """Render message text payloads and recover fallback tools/system prompt from branch extras.

    The texts are the estimate for a conversation whose rendered view cannot
    be loaded. With ``texts=False`` they are not built (the result's first
    item is empty) and a message's ``extra``, which holds every tool result
    of its turn, is parsed only when it can name the tools or the prompt
    still looked for.
    """
    from openprogram.runtime.context.prompt_assembly.turn_context import block as _turn_block

    from openprogram.state.store.session.reading.parts import fact_of, parsed_once

    msgs: list[dict] = []
    latest_tools: list = []
    for m in branch:
        with parsed_once():
            if not has_tool_snapshot:
                latest_tools = fact_of(m, "tools_available") or latest_tools
            latest_system = latest_system or fact_of(m, "system_prompt") or ""
            if not texts:
                continue
            content = m.get("content") or ""
            if m.get("role") == "user":
                content = with_turn_block(content, _turn_block(m, audience))
            parts = [content]
            _append_extra_block_texts(m, content, parts, session_id)
            content = "\n".join(p for p in parts if p)
        msgs.append({
            "role": m.get("role") or "",
            "content": content,
            "metadata": {},
        })
    return msgs, latest_tools, latest_system


def _fallback_tools_and_prompt(
    sess: dict,
    *,
    has_tool_snapshot: bool,
    latest_tools: list,
    latest_system: str,
) -> tuple[list, str, object | None]:
    """Resolve tools and rebuild system prompt when recorded snapshots are absent."""
    try:
        from openprogram.runtime import program_host
        _agent_tools = program_host.host().agent_tools
        if has_tool_snapshot:
            tools = []
        elif latest_tools:
            tools = _agent_tools(names=list(latest_tools), live_descriptions=False)
        else:
            tools = _agent_tools(toolset="full", live_descriptions=False)
    except Exception:
        tools = []

    agent_view = None
    if not latest_system:
        try:
            from openprogram.runtime.context.prompt_assembly.components import build_system_prompt

            class _AgentView:
                def __init__(self, d):
                    self.__dict__.update(d)

            prof = load_agent_profile(sess.get("agent_id") or "main")
            if isinstance(prof, dict):
                latest_system = build_system_prompt(_AgentView(prof))
                agent_view = _AgentView(prof)
        except Exception:
            latest_system = ""
    return tools, latest_system, agent_view


@one_reading()
def _compute_breakdown(
    session_id: str,
    head_id: Optional[str] = None,
    *,
    context_window: Optional[int] = None,
) -> dict:
    """Per-category input-token breakdown for a session branch.

    Storage rule: the live compute stays the source of truth. Callers that
    already run this on a graph change (the ring refresh) should persist the
    returned snapshot so the /context panel can paint without recomputing.

    ``head_id`` is the DAG branch tip the user is looking at; a session can
    hold several branches, so the caller passes the current head and the
    breakdown describes that branch. ``None`` falls back to the session's
    global head.
    """
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    from openprogram.runtime.context.compaction.persistence import rendered_history
    branch = rendered_history(db, session_id, head_id) or []
    sess = db.get_session(session_id) or {}
    from openprogram.runtime.context.prompt_assembly.system_prompt_node import (
        latest_recorded_prompt,
        latest_recorded_sections,
    )
    from openprogram.runtime.context.prompt_assembly.tool_snapshot_node import (
        latest_recorded_tool_snapshot,
    )
    latest_system = latest_recorded_prompt(db, session_id, head_id) or ""
    recorded_sections = (
        latest_recorded_sections(db, session_id, head_id) if latest_system else None
    )
    tool_snapshot = latest_recorded_tool_snapshot(db, session_id, head_id)
    has_tool_snapshot = tool_snapshot is not None
    recorded_tool_rows = list((tool_snapshot or {}).get("tools") or [])

    from openprogram.runtime.context.prompt_assembly.turn_context import conversation_audience
    audience = conversation_audience(next(
        (bool(m.get("memory_map_notes")) for m in reversed(branch)
         if isinstance(m, dict) and m.get("role") == "user"), False))

    # The rendered view below is what gets counted; the texts of the stored
    # messages stand in for it only when it cannot be loaded.
    recorded_system = latest_system
    msgs, latest_tools, latest_system = _extract_branch_message_texts(
        branch, audience, has_tool_snapshot, latest_system, session_id, texts=False,
    )
    model_id, row_window = session_model_window(sess)
    ctx_window = int(context_window or 0) or row_window or 0

    from openprogram.state.store.project.current import current_project, for_project
    project = current_project(session_id)
    with for_project(project.id if project else None):
        tools, latest_system, agent_view = _fallback_tools_and_prompt(
            sess,
            has_tool_snapshot=has_tool_snapshot,
            latest_tools=latest_tools,
            latest_system=latest_system,
        )

    message_rows: list[dict] = []
    try:
        from openprogram.runtime.context.compaction.view import load_compaction_view
        view = load_compaction_view(db, session_id, head_id, audience=audience,
                                    reasoning_for=session_model(sess), frozen=False)
        msgs = view.messages
        message_rows = view.history
    except (AttributeError, KeyError, TypeError):
        _log.debug("DAG view unavailable; using legacy message estimate", exc_info=True)
        msgs = _extract_branch_message_texts(
            branch, audience, has_tool_snapshot, recorded_system, session_id,
        )[0]

    bd = _classify(
        session_id=session_id, sess=sess, model_id=model_id,
        latest_system=latest_system, recorded_sections=recorded_sections,
        agent_view=agent_view, msgs=msgs, message_rows=message_rows,
        branch=branch, tools=tools, latest_tools=latest_tools,
        has_tool_snapshot=has_tool_snapshot,
        recorded_tool_rows=recorded_tool_rows, ctx_window=ctx_window,
    )
    cache_stats = _cache_stats_from_branch(branch)
    if cache_stats:
        bd.update(cache_stats)
    return bd


def _classify_skills(latest_system: str, count_fn: Callable[[str], int], session_id: Optional[str] = None) -> tuple[int | None, list[dict]]:
    """Measure available-skills index block and per-skill entries in ``latest_system``."""
    try:
        from openprogram.runtime import extension_link
        from openprogram.state.store.project.current import current_folder
        _sl = extension_link.skills()
        sk_items = []
        skill_match = re.search(
            r"<available_skills>[\s\S]*?</available_skills>",
            latest_system,
        )
        skill_block = skill_match.group(0) if skill_match else ""
        for s in (_sl.list_skills(current_folder(session_id)) if skill_block and _sl is not None else []):
            name = getattr(s, "name", "") or ""
            if name not in skill_block:
                continue
            desc = (getattr(s, "description", "") or "").splitlines()
            line = f"{name}: {desc[0] if desc else ''}"
            sk_items.append({
                "name": name,
                "source": getattr(s, "source", "") or "",
                "tokens": count_fn(line),
            })
        sk_items.sort(key=lambda x: -x["tokens"])
        return count_fn(skill_block), sk_items
    except Exception:
        return None, []


def _partition_tool_tokens(
    *,
    has_tool_snapshot: bool,
    recorded_tool_rows: list,
    tools: list,
    bd_tools: list,
) -> tuple[list[dict] | None, int, int, int, int, list[dict]]:
    """Normalize tool rows and partition tokens into built-in vs MCP loaded/deferred."""
    updated_tools: list[dict] | None = None
    if has_tool_snapshot:
        tool_rows = [
            {
                "name": str(row.get("name") or ""),
                "tokens": max(0, int(row.get("tokens") or 0)),
                "deferred": bool(row.get("deferred")),
                "server": str(row.get("server") or ""),
            }
            for row in recorded_tool_rows if isinstance(row, dict)
        ]
        updated_tools = [
            {key: row[key] for key in ("name", "tokens", "deferred")}
            for row in tool_rows
        ]
    else:
        tool_rows = [
            {**row, "server": str(getattr(tool, "_mcp_server", None) or "")}
            for tool, row in zip(tools, list(bd_tools or []))
        ]

    system_loaded = 0
    system_deferred = 0
    mcp_loaded = 0
    mcp_deferred = 0
    mcp_items = []
    for row in tool_rows:
        tokens = int(row.get("tokens") or 0)
        deferred = bool(row.get("deferred"))
        server = row.get("server") or ""
        if server:
            if deferred:
                mcp_deferred += tokens
            else:
                mcp_loaded += tokens
            mcp_items.append({
                "server": str(server),
                "name": row.get("name") or "",
                "tokens": tokens,
                "deferred": deferred,
            })
        elif deferred:
            system_deferred += tokens
        else:
            system_loaded += tokens
    mcp_items.sort(key=lambda x: -x["tokens"])
    return updated_tools, system_loaded, system_deferred, mcp_loaded, mcp_deferred, mcp_items


def _classify(
    *,
    session_id: Optional[str],
    sess: dict,
    model_id: str,
    latest_system: str,
    recorded_sections: Optional[list],
    agent_view,
    msgs: list,
    message_rows: list,
    branch: list,
    tools: list,
    latest_tools: list,
    has_tool_snapshot: bool,
    recorded_tool_rows: list,
    ctx_window: int,
) -> dict:
    """Categories and detail rows for one prompt, history and toolset."""
    from openprogram.runtime.context.token_accounting.breakdown import compute_call_breakdown
    from openprogram.runtime.context.token_accounting.tokens import _text_tokens

    bd = compute_call_breakdown(
        system_prompt=latest_system,
        history=msgs,
        tools=tools,
        context_window=ctx_window,
    )
    bd["session_id"] = session_id
    bd["model"] = model_id
    # 0 means the model's window is unknown: no limit is shown.
    bd["context_window"] = ctx_window or None
    bd["tools_source"] = (
        "recorded_snapshot" if has_tool_snapshot else
        ("recorded" if latest_tools else "session_default")
    )

    def _t(s: str) -> int:
        return _text_tokens(s or "")

    skills_tokens, sk_items = _classify_skills(latest_system, _t, session_id)
    bd["skills_detail"] = sk_items
    if skills_tokens is not None:
        bd["skills"] = skills_tokens

    sections = _prompt_sections(
        latest_system, recorded_sections, agent_view,
        sess.get("agent_id") or "main",
    )
    memory_block = "\n\n".join(
        block for name, block in sections if name == "memory")
    bd["memory"] = _t(memory_block)
    bd["memory_detail"] = _memory_files(session_id, memory_block, _t)

    updated_tools, system_loaded, system_deferred, mcp_loaded, mcp_deferred, mcp_items = (
        _partition_tool_tokens(
            has_tool_snapshot=has_tool_snapshot,
            recorded_tool_rows=recorded_tool_rows,
            tools=tools,
            bd_tools=bd.get("tools") or [],
        )
    )
    if updated_tools is not None:
        bd["tools"] = updated_tools
    bd["mcp_detail"] = mcp_items
    bd["tools_schema"] = system_loaded
    bd["tools_deferred_catalog"] = system_deferred
    bd["mcp_tools"] = mcp_loaded
    bd["mcp_tools_deferred"] = mcp_deferred

    # Only subtract deferred catalog tokens when ``<deferred-tools`` actually sits in ``latest_system``.
    full_system = int(bd.get("system_prompt") or 0)
    catalog_in_system = "<deferred-tools" in latest_system
    deferred_in_system = (system_deferred + mcp_deferred) if catalog_in_system else 0
    nested_system = (
        int(bd.get("skills") or 0)
        + int(bd.get("memory") or 0)
        + deferred_in_system
    )
    bd["system_prompt"] = max(0, full_system - nested_system)
    bd["system_detail"] = _system_rows(
        sections, _t,
        nested={"capabilities": int(bd.get("skills") or 0) + deferred_in_system},
    )
    _describe_tools(bd.get("tools") or [], mcp_items, tools)
    bd["messages_detail"] = _message_detail(message_rows, branch)

    bd["unclassified"] = 0
    bd["input_used"] = sum(
        int(bd.get(key) or 0) for key in BREAKDOWN_CATEGORY_KEYS
    )
    bd["input_used_pct"] = (
        round(bd["input_used"] / ctx_window, 4) if ctx_window else None
    )
    bd["free_space"] = max(0, ctx_window - bd["input_used"]) if ctx_window else None

    return bd


def compute_draft_breakdown(
    agent_id: str = "main",
    provider: str = "",
    model: str = "",
    *,
    channel: str = "web",
    project_id: str = "",
) -> dict:
    """What a new chat would send before its first message: the agent's
    system prompt and toolset against the selected model's window.

    ``project_id`` is the project the chat will belong to; its memory and
    skills are added to the ones every chat has, as it will be once the chat exists.
    """
    from openprogram.state.store.project.current import for_project

    with for_project(project_id or None):
        return _draft_breakdown(agent_id, provider, model, channel)


def _draft_breakdown(agent_id: str, provider: str, model: str, channel: str) -> dict:
    from openprogram.runtime.context.prompt_assembly.components import build_system_prompt

    try:
        from openprogram.runtime import program_host
        tools = program_host.host().agent_tools(toolset="full")
    except Exception:
        tools = []
    profile = load_agent_profile(agent_id or "main")
    agent_view = type("_AgentView", (), dict(profile or {}))()
    from openprogram.runtime import extension_link
    tools = extension_link.ready_skill_tool(tools, agent_view)
    latest_system = build_system_prompt(agent_view, channel=channel, tools=tools)
    window = model_ref_window(model, provider) if provider and model else None
    bd = _classify(
        session_id=None, sess={"agent_id": agent_id}, model_id=model,
        latest_system=latest_system, recorded_sections=None,
        agent_view=agent_view, msgs=[], message_rows=[], branch=[],
        tools=tools, latest_tools=[], has_tool_snapshot=False,
        recorded_tool_rows=[], ctx_window=window or 0,
    )
    bd["basis"] = "estimated"
    bd["draft"] = True
    clm = clm_telemetry(None, None)
    if clm is not None:
        bd["clm"] = clm
    return bd


def _prompt_sections(
    text: str,
    recorded: Optional[list],
    agent_view,
    agent_id: str,
) -> list[tuple[str, str]]:
    """``(component, block)`` pairs for a system prompt."""
    from openprogram.runtime.context.prompt_assembly.components import (
        prompt_sections, split_sections,
    )

    if not text:
        return []
    known = recorded or prompt_sections(text)
    if known:
        return split_sections(text, known)
    # No lengths on record: build the prompt now and find each block in
    # the recorded text. A block that has changed since is left in
    # ``other``.
    try:
        from openprogram.runtime.context.prompt_assembly.components import assemble_sections

        if agent_view is None:
            profile = load_agent_profile(agent_id)
            agent_view = type("_AgentView", (), dict(profile or {}))()
        fresh = assemble_sections(agent_view, ["L0", "L1"])
    except Exception:
        _log.debug("system prompt sections unavailable", exc_info=True)
        fresh = []
    out: list[tuple[str, str]] = []
    rest = text
    for name, block in fresh:
        if block and block in rest:
            out.append((name, block))
            rest = rest.replace(block, "", 1)
    # Memory is fenced, so it is found even when its text has changed.
    for fenced in re.findall(r"<memory-context>[\s\S]*?</memory-context>", rest):
        out.append(("memory", fenced))
        rest = rest.replace(fenced, "", 1)
    rest = rest.strip()
    if rest:
        out.append(("other", rest))
    return out


def _system_rows(sections, count, *, nested: dict) -> list[dict]:
    """Rows of the System prompt category. Memory has a category of its
    own, and the skills index and deferred-tool catalog inside
    ``capabilities`` have theirs, so those tokens leave these rows."""
    totals: dict[str, int] = {}
    texts: dict[str, list[str]] = {}
    for name, block in sections:
        if name == "memory":
            continue
        totals[name] = totals.get(name, 0) + count(block)
        texts.setdefault(name, []).append(block)
    rows = []
    for name, tokens in totals.items():
        tokens = max(0, tokens - int(nested.get(name) or 0))
        if tokens > 0:
            rows.append({"name": name, "tokens": tokens,
                         "text": _preview("\n\n".join(texts[name]))})
    return rows


#: How much of a block the panel shows when a row is opened.
PREVIEW_CHARS = 4_000


def _preview(text: str) -> str:
    text = (text or "").strip()
    return text if len(text) <= PREVIEW_CHARS else text[:PREVIEW_CHARS].rstrip() + "\n…"


def _describe_tools(rows: list, mcp_rows: list, tools: list) -> None:
    """Give tool rows the first line of their description."""
    by_name = {getattr(t, "name", ""): t for t in tools or []}
    missing = [r.get("name") for r in [*rows, *mcp_rows]
               if r.get("name") and r.get("name") not in by_name]
    if missing:
        try:
            from openprogram.runtime import program_host
            by_name.update({getattr(t, "name", ""): t
                            for t in program_host.host().agent_tools(names=list(dict.fromkeys(missing)))})
        except Exception:
            _log.debug("tool descriptions unavailable", exc_info=True)
    for row in [*rows, *mcp_rows]:
        tool = by_name.get(row.get("name"))
        text = (getattr(tool, "description", "") or "").strip() if tool else ""
        if text:
            row["description"] = text.splitlines()[0][:200]


#: Largest messages the Messages detail lists.
TOP_MESSAGES = 8


def _message_detail(rows: list[dict], branch: list[dict]) -> dict:
    """Messages by kind, and the largest ones with a line of their text."""
    visible = {m.get("id"): (m.get("content") or "") for m in branch or []}
    groups: dict[str, dict] = {}
    items = []
    for row in rows or []:
        tokens = max(0, int(row.get("_context_tokens") or 0))
        if not tokens:
            continue
        kind = _message_kind(row)
        group = groups.setdefault(kind, {"kind": kind, "tokens": 0, "count": 0})
        group["tokens"] += tokens
        group["count"] += 1
        text = " ".join(str(visible.get(row.get("id")) or "").split())
        items.append({"id": row.get("id") or "", "kind": kind,
                      "tokens": tokens, "preview": text[:120]})
    items.sort(key=lambda item: -item["tokens"])
    return {
        "groups": sorted(groups.values(), key=lambda g: -g["tokens"]),
        "top": items[:TOP_MESSAGES],
    }


def _message_kind(row: dict) -> str:
    from openprogram.runtime.context.compaction.persistence import SUMMARY_NODE_NAME

    if (row.get("name") or "") == SUMMARY_NODE_NAME:
        return "summary"
    role = row.get("role") or ""
    return role if role in ("user", "assistant") else "other"


def _unfence(text: str) -> str:
    """The recalled text inside a ``<memory-context>`` fence."""
    text = re.sub(r"</?memory-context>", "", text)
    return re.sub(r"\[System note:[^\]]*\]", "", text).strip()


def _memory_files(session_id: Optional[str], block: str, count) -> list[dict]:
    """The memory block as files: one ``MEMORY.md`` per workspace (its map,
    then its core), counted from the recorded text."""
    if not block:
        return []
    fences = re.findall(r"<memory-context>[\s\S]*?</memory-context>", block) or [block]
    try:
        from openprogram.state.memory import store
        from openprogram.state.memory.project_layer import read_layers

        # Injected in the read order: the project's first.
        layers = read_layers(session_id, personal=store.root()).layers
    except Exception:
        _log.debug("memory layers unavailable", exc_info=True)
        layers = []
    named = len(layers) == len(fences) and len(layers) > 1
    return [
        {"path": (f"{layers[i].name}/" if named else "") + "MEMORY.md",
         "tokens": count(fence), "text": _preview(_unfence(fence))}
        for i, fence in enumerate(fences)
    ]


def clm_telemetry(
    session_id: Optional[str],
    head_id: Optional[str] = None,
    *,
    db=None,
    graph=None,
) -> Optional[dict]:
    """Current CLM-Epoch compaction telemetry for ``session_id`` (or draft defaults)."""
    try:
        from openprogram.state.settings import clm_compaction_settings

        cfg = clm_compaction_settings()
    except Exception:
        _log.debug("CLM compaction settings unavailable", exc_info=True)
        return None

    telemetry: dict = {
        "mode": str(cfg.compaction_mode),
        "epoch_seq": 0,
        "archived_epochs": 0,
        "working_state_tokens": 0,
        "working_state_cap": int(cfg.clm_max_working_state_tokens),
        "pinned_tokens": 0,
        "pinned_cap": int(cfg.clm_max_pinned_tokens),
        "pinned_count": 0,
        "directives_count": 0,
        "staged_pins": 0,
        "staged_notes": 0,
        "staged_prunes": 0,
        "soft_warn_pct": round(float(cfg.clm_soft_warn_ratio) * 100, 1),
        "soft_commit_pct": round(float(cfg.clm_soft_commit_ratio) * 100, 1),
    }
    if not session_id:
        return telemetry

    try:
        if db is None:
            from openprogram.runtime.context.session_database import default_db

            db = default_db()
        from openprogram.runtime.context.compaction.epoch import EpochPayload, is_epoch_v2
        from openprogram.runtime.context.compaction.staging import get_stage
        from openprogram.runtime.context.token_accounting.tokens import _text_tokens
        from openprogram.state.store.session.reading.summaries import (
            active_summary_for_chain,
        )
        from openprogram.state.store.session.reading.visibility import (
            render_spine,
        )
        from openprogram.state.store.session.session_node_writer import SessionNodeWriter

        sess = db.get_session(session_id) or {}
        resolved_head = head_id or sess.get("head_id") or None
        loaded_graph = graph
        if loaded_graph is None and resolved_head:
            try:
                loaded_graph = SessionNodeWriter(db, session_id).load(frozen=False)
            except Exception:
                loaded_graph = None
        epoch_anchor: Optional[str] = None
        if loaded_graph is not None and resolved_head and resolved_head in loaded_graph.nodes:
            spine = render_spine(loaded_graph, resolved_head)
            active_sum = active_summary_for_chain(loaded_graph, spine)
            epoch_anchor = active_sum.id if active_sum is not None else "root"
            if active_sum is not None and is_epoch_v2(active_sum):
                payload = EpochPayload.from_node(active_sum)
                telemetry["epoch_seq"] = max(0, int(payload.epoch_seq or 0))
                telemetry["archived_epochs"] = len(payload.epoch_index)
                telemetry["working_state_tokens"] = _text_tokens(payload.working_state or "")
                telemetry["pinned_tokens"] = sum(
                    _text_tokens(pin.excerpt or "") for pin in payload.pinned_items
                )
                telemetry["pinned_count"] = len(payload.pinned_items)
                telemetry["directives_count"] = len(payload.verified_directives)
        try:
            stage = get_stage(
                session_id,
                head_id=resolved_head,
                epoch_anchor=epoch_anchor,
                graph=loaded_graph,
                db=db,
            )
            telemetry["staged_pins"] = len(stage.pins)
            telemetry["staged_notes"] = len(stage.notes)
            telemetry["staged_prunes"] = len(stage.prunes)
        except Exception:
            _log.debug("CLM stage unavailable for %s", session_id, exc_info=True)
    except Exception:
        _log.debug("CLM telemetry unavailable for %s", session_id, exc_info=True)
    return telemetry


def _cache_stats_from_branch(branch: list) -> dict:
    """Cumulative prompt-cache read metrics derived from already-loaded branch
    rows, with zero extra SQLite reads."""
    if not branch:
        return {}
    input_total = 0
    cache_read_total = 0
    cache_write_total = 0
    for m in branch:
        if not isinstance(m, dict) or m.get("role") != "assistant":
            continue
        input_total += max(0, int(m.get("input_tokens") or 0))
        cache_read_total += max(0, int(m.get("cache_read_tokens") or 0))
        cache_write_total += max(0, int(m.get("cache_write_tokens") or 0))
    denom = input_total + cache_read_total + cache_write_total
    if denom <= 0:
        return {}
    return {
        "cache_read_total": cache_read_total,
        "cache_hit_rate": round(max(0.0, min(1.0, cache_read_total / denom)), 4),
    }


def estimate_total_used(session_id: str, head_id: Optional[str] = None) -> tuple[int, int]:
    """``(total_used, context_window)`` for the branch as it stands now."""
    bd = compute_breakdown(session_id, head_id)
    return int(bd.get("input_used") or 0), int(bd.get("context_window") or 0)


def build_stats(
    session_id: str,
    *,
    head_id: Optional[str] = None,
    measured_total: Optional[int] = None,
    window: Optional[int] = None,
    estimated_total: Optional[int] = None,
    request_input_estimate: Optional[int] = None,
    offset: Optional[int] = None,
    breakdown: Optional[dict] = None,
) -> dict:
    """The one context-occupancy record both frontends read.

    ``measured_total`` is the provider-billed prompt size of a request
    that just completed. A plausible one (``token_accounting.measure``)
    selects the ``measured`` basis and records ``offset``: the count less
    the request's own estimate. Otherwise the basis is ``estimated``: the
    estimate plus the last ``offset`` of the same model, never scaled by a
    ratio (a count of several summed passes once read 3.95 times the
    estimate and the ring stayed red after the conversation was small).

    ``window`` is the window of the model the caller resolved now (the
    turn's Model, or the session's current model); without one the
    session row's model decides. It is never read back from an earlier
    record, and ``None`` means unknown: the reader shows no limit.

    ``breakdown`` is a :func:`compute_breakdown` result that still holds
    (:func:`breakdown_key`); the conversation is then not counted again.
    """
    from openprogram.runtime.context.token_accounting import measure

    if estimated_total is None:
        if breakdown is None:
            breakdown = compute_breakdown(session_id, head_id, context_window=window)
        estimated = int(breakdown.get("input_used") or 0)
        est_window = int(breakdown.get("context_window") or 0)
    else:
        breakdown = None
        estimated = int(estimated_total)
        est_window = int(window or 0)
    window = int(window or 0) or est_window or None

    paired_estimate = int(request_input_estimate or 0)
    # Checked against the request's own estimate only: mid-turn the graph
    # does not hold the turn's rounds yet, so its estimate is no yardstick.
    if measured_total and measure.plausible(int(measured_total), paired_estimate, window):
        total_used = int(measured_total)
        basis = "measured"
    else:
        anchor = (measure.Anchor(measured=int(offset), estimate=0)
                  if offset is not None and (not window or abs(int(offset)) <= window) else None)
        total_used = measure.request_size(estimated, anchor)
        basis = "estimated"

    stats = {
        "window": window,
        "total_used": total_used,
        "basis": basis,
        "estimated": estimated,
    }
    if basis == "measured" and paired_estimate > 0:
        stats["offset"] = total_used - paired_estimate
    elif basis == "estimated" and offset is not None and total_used != estimated:
        stats["offset"] = int(offset)
    if breakdown is not None:
        stats["_breakdown"] = breakdown
    return stats


def _scale_categories(values: dict[str, int], target: int) -> dict[str, int]:
    """Scale positive category estimates to an exact integer ``target``."""
    source = sum(values.values())
    if source <= 0 or source == target:
        return dict(values)
    raw = {key: value * target / source for key, value in values.items()}
    scaled = {key: int(value) for key, value in raw.items()}
    remainder = target - sum(scaled.values())
    if remainder > 0:
        order = sorted(
            values,
            key=lambda key: (raw[key] - scaled[key], values[key]),
            reverse=True,
        )
        for key in order[:remainder]:
            scaled[key] += 1
    return scaled


#: Detail lists whose rows divide one category between them.
_DETAIL_OF = {
    "system_detail": "system_prompt",
    "memory_detail": "memory",
    "skills_detail": "skills",
}


def finalize_breakdown(breakdown: dict, occupancy: dict, *,
                       running_turn: bool = False,
                       request_estimate: Optional[int] = None) -> dict:
    """Merge one local breakdown with the matching occupancy snapshot.

    Provider usage owns the headline total. Locally reconstructable rows keep
    their estimates; a positive provider residual is explicit. If the local
    estimate is higher, rows are proportionally calibrated so displayed rows
    still add up to the provider total without inventing a negative category.

    ``running_turn`` marks a total measured by a request inside a turn that
    is still running: that turn's own rounds, which the graph does not
    hold yet, count under Conversation as ``turn``. Their size is the
    request's own estimate (``request_estimate``) less the graph's; the
    rest of the residual (provider-side prompt, estimator error) stays
    unclassified, as it does once the turn ends.
    """
    result = dict(breakdown)
    result.update(occupancy)
    values = {
        key: max(0, int(breakdown.get(key) or 0))
        for key in BREAKDOWN_CATEGORY_KEYS
        if key != "unclassified"
    }
    classified_estimate = sum(values.values())
    total = max(0, int(result.get("total_used") or classified_estimate))
    scale = 1.0
    if classified_estimate > total:
        scale = total / classified_estimate if classified_estimate else 1.0
        values = _scale_categories(values, total)

    result.update(values)
    # A category's detail rows add up to the category as shown.
    for detail, key in _DETAIL_OF.items():
        rows = breakdown.get(detail)
        if not isinstance(rows, list) or not rows:
            continue
        scaled = _scale_categories(
            {i: max(0, int(row.get("tokens") or 0)) for i, row in enumerate(rows)},
            values.get(key, 0),
        )
        result[detail] = [
            {**row, "tokens": scaled[i]} for i, row in enumerate(rows)
        ]
    # Tool rows split four categories: built-in loaded / on demand, MCP
    # loaded / on demand.
    mcp_rows = [r for r in breakdown.get("mcp_detail") or [] if isinstance(r, dict)]
    mcp_names = {r.get("name") for r in mcp_rows}
    tool_rows = [r for r in breakdown.get("tools") or []
                 if isinstance(r, dict) and r.get("name") not in mcp_names]
    for rows_key, rows, loaded_key, deferred_key in (
        ("tools", tool_rows, "tools_schema", "tools_deferred_catalog"),
        ("mcp_detail", mcp_rows, "mcp_tools", "mcp_tools_deferred"),
    ):
        if not rows:
            continue
        scaled_rows = {}
        for deferred, key in ((False, loaded_key), (True, deferred_key)):
            part = {i: max(0, int(r.get("tokens") or 0))
                    for i, r in enumerate(rows) if bool(r.get("deferred")) == deferred}
            scaled_rows.update(_scale_categories(part, values.get(key, 0)) if part else {})
        result[rows_key] = [{**r, "tokens": scaled_rows.get(i, r.get("tokens"))}
                            for i, r in enumerate(rows)]
    detail = breakdown.get("messages_detail")
    if isinstance(detail, dict) and detail.get("groups"):
        source = sum(int(g.get("tokens") or 0) for g in detail["groups"])
        ratio = values.get("messages", 0) / source if source else 0
        result["messages_detail"] = {
            "groups": [{**g, "tokens": round(int(g.get("tokens") or 0) * ratio)}
                       for g in detail["groups"]],
            "top": [{**m, "tokens": round(int(m.get("tokens") or 0) * ratio)}
                    for m in detail.get("top") or []],
        }
    # Mid-turn, the request just measured carries the turn's own rounds
    # (replies, tool calls and results), which reach the graph only when
    # the turn ends. That growth is conversation, not unclassified.
    growth = (min(max(0, total - sum(values.values())),
                  max(0, int(request_estimate or 0) - classified_estimate))
              if running_turn else 0)
    if growth:
        values["messages"] = values.get("messages", 0) + growth
        result["messages"] = values["messages"]
        shown = result.get("messages_detail")
        shown = shown if isinstance(shown, dict) else {}
        result["messages_detail"] = {
            **shown,
            "groups": [{"kind": "turn", "tokens": growth, "count": 0},
                       *(shown.get("groups") or [])],
            "top": list(shown.get("top") or []),
        }
    for key in ("history_by_role", "history_by_turn"):
        split = breakdown.get(key)
        if isinstance(split, dict) and split:
            costs = _scale_categories(split, values.get("messages", 0) - growth)
            if growth:
                costs["other"] = costs.get("other", 0) + growth
            result[key] = costs
    result["classified_estimate"] = classified_estimate
    result["classified_used"] = sum(values.values())
    result["classification_scale"] = round(scale, 6)
    result["unclassified"] = max(0, total - result["classified_used"])
    result["input_used"] = classified_estimate
    # The occupancy's window is the one resolved now; a snapshot's own
    # ``context_window`` is only what it was computed against.
    window = int((occupancy.get("window") if "window" in occupancy
                  else breakdown.get("context_window")) or 0)
    result["window"] = result["context_window"] = window or None
    result["free_space"] = max(0, window - total) if window else None
    result["input_used_pct"] = round(total / window, 4) if window else None
    return result
