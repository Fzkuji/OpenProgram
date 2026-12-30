"""Read-only catalog endpoints: DAG tree, token stats, programs meta.

These routes are mostly thin DB wrappers (SessionDB + ENABLED_MODELS registry)
plus a ``_discover_functions`` server-helper call.
"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import logging
import threading
import time
from typing import Optional

from fastapi import Request
from fastapi.responses import JSONResponse
from openprogram.host import runtime_facts
from openprogram.interfaces.server.rbac import (
    authorize_session_request,
    require_owner_route,
    require_route_scope,
    resolve_project_workspace_id,
)
from openprogram.state.authority import SCOPED_SPEAKER_KINDS, authority_has_scope
from openprogram.state.store.session.conversation_work import run_beside_conversation, run_for_conversation

_log = logging.getLogger(__name__)


def _coverage_nodes(db, session_id: str, node_ids: list) -> list:
    """Per-node context coverage for ``node_ids``, in the same order.

    ``[{"node_id", "in_context", "aged", "spilled"}]``. ``aged`` is
    always false: the render never shortens an old result (only
    compaction replaces it), and the key stays for the client. ``spilled`` reads the
    ``metadata.spilled`` blob ``spill_if_large`` wrote at record time.
    Falls back to flags-off (still ``in_context``) when the graph can't
    be loaded: coverage is a highlight, never a reason to 500.
    """
    if not node_ids:
        return []
    aged: set = set()
    spilled: set = set()
    try:
        from openprogram.state.store.session.session_node_writer import SessionNodeWriter, load_unfrozen

        graph = load_unfrozen(SessionNodeWriter(db, session_id))
        spilled = {
            nid for nid in node_ids
            if nid in graph.nodes
            and isinstance((graph.nodes[nid].metadata or {}).get("spilled"), dict)
        }
    except Exception:
        # Aged/spilled markers are display hints; the tree renders without
        # them.
        _log.debug(
            "aged/spilled node ids unavailable for session %s", session_id, exc_info=True)
    return [
        {
            "node_id": nid,
            "in_context": True,
            "aged": nid in aged,
            "spilled": nid in spilled,
        }
        for nid in node_ids
    ]


def _with_code_nodes(db, session_id: str, head_id, node_ids: list) -> list:
    """``node_ids`` plus the code nodes the next request carries under them.

    ``rendered_history`` walks the predecessor chain, so it lists the
    conversation turns only — the tool calls a reply made hang off it by
    ``caller`` and never appear. The real render reads them too
    (``render_context``, the walk ``engine.py`` feeds the model), so the
    graph drew every opened call as out of context, and the ``aged``
    flag — a code-node fact — could never be set. Calls are admitted
    when ``render_context`` reads them AND their conversation owner is
    in ``node_ids``, which keeps the compaction view's cut: a call under
    a covered turn stays out with its turn. Order follows ``node_ids``,
    each call right after its owner.
    """
    if not node_ids:
        return node_ids
    try:
        from openprogram.state.store.session.reading.visibility import render_context
        from openprogram.state.store.session.session_node_writer import SessionNodeWriter, load_unfrozen

        graph = load_unfrozen(SessionNodeWriter(db, session_id))
        head = head_id if head_id in graph.nodes else node_ids[-1]
        if head not in graph.nodes:
            return node_ids
        reads = render_context(graph, head_id=head, frame_entry_seq=-1)
    except Exception:
        return node_ids
    spine = set(node_ids)

    def _owner(nid: str):
        seen: set = set()
        cur = graph.nodes.get(nid)
        while cur is not None and cur.caller and cur.caller != "ROOT" \
                and cur.id not in seen:
            seen.add(cur.id)
            if cur.caller in spine:
                return cur.caller
            cur = graph.nodes.get(cur.caller)
        return None

    calls: dict = {}
    for nid in reads:
        node = graph.nodes.get(nid)
        if nid in spine or node is None or not node.is_code():
            continue
        owner = _owner(nid)
        if owner is not None:
            calls.setdefault(owner, []).append(nid)
    out: list = []
    for nid in node_ids:
        out.append(nid)
        out.extend(calls.get(nid, ()))
    return out


def register(app):
    @app.get("/api/programs")
    async def get_functions(request: Request):
        _, _, auth_err = require_route_scope(request, "chat:read")
        if auth_err is not None:
            return auth_err
        from openprogram.interfaces.server import server as _s
        # Discovery reads and parses Program sources; off the event loop so
        # every other request keeps answering meanwhile.
        return JSONResponse(content=await asyncio.to_thread(_s._discover_functions))

    @app.get("/api/tools")
    def get_tools(request: Request):
        _, _, auth_err = require_route_scope(request, "chat:read")
        if auth_err is not None:
            return auth_err
        """The regular (non-agentic) built-in tools — bash, file edits,
        web search, … Each carries a ``disabled`` flag so the Functions
        page can render a per-tool on/off switch: a disabled tool is
        filtered out of every LLM toolset (agent_tools() honours
        ``tools.disabled``), so the model never sees it. Toggle via
        ``POST /api/settings {key:"tools.disabled.<name>", value:<on>}``."""
        runtime_facts.load_programs()
        from openprogram.programs import agent_tools
        from openprogram.state.memory.tool_names import MEMORY_TOOL_NAMES
        from openprogram.programs.tools.disabled import read_disabled_tools
        disabled = read_disabled_tools()
        _TOOL_MODULE_GROUPS = (
            ("openprogram.programs.tools.files.worktree", "worktree"),
            ("openprogram.programs.tools.files", "file"),
            ("openprogram.programs.tools.knowledge.memory", "memory"),
            ("openprogram.programs.tools.knowledge", "agents"),
            ("openprogram.programs.tools.web", "web"),
            ("openprogram.programs.tools.planning", "planning"),
            ("openprogram.programs.tools.agents", "agents"),
            ("openprogram.programs.tools.jobs", "jobs"),
            ("openprogram.programs.tools.code", "code"),
            ("openprogram.programs.tools.runtime.mcp_meta", "mcp"),
            ("openprogram.programs.tools.runtime", "runtime"),
            ("openprogram.programs.tools.system", "runtime"),
            ("openprogram.programs.tools.interaction", "interaction"),
            ("openprogram.programs.tools.computer_use", "interaction"),
        )
        _TOOL_GROUPS = {
            "tool_search": "mcp",
            "mixture_of_agents": "agents",
        }

        def _tool_group(tool) -> str:
            if getattr(tool, "_mcp_server", None):
                return "connected"
            if tool.name in MEMORY_TOOL_NAMES:
                return "memory"
            mod = str(getattr(tool, "_source_module", "") or "")
            for prefix, grp in _TOOL_MODULE_GROUPS:
                if mod == prefix or mod.startswith(prefix + "."):
                    return grp
            return _TOOL_GROUPS.get(tool.name, "other")

        out = []
        for t in agent_tools(toolset="full", include_disabled=True):
            if getattr(t, "_is_agent_method", False):
                continue
            desc = (t.description or "").strip().split("\n")[0]
            mcp_server = getattr(t, "_mcp_server", None)
            out.append({
                "name": t.name,
                "description": desc,
                "disabled": t.name in disabled,
                "group": _tool_group(t),
                "source": "mcp" if mcp_server else "builtin",
                "server": mcp_server,
            })
        out.sort(key=lambda r: r["name"])
        return JSONResponse(content=out)

    # Tool profiles
    # A profile = a named tool set the user configures on the Functions
    # page and selects in the chat composer. "full" = all exposed
    # tools (immutable). New profile = copy of default; user removes
    # tools they don't need for that scenario.

    def _all_tool_names() -> list[str]:
        """Every exposed tool name — leaf tools AND agentic programs.
        Profiles cover everything the model can use."""
        runtime_facts.load_programs()
        from openprogram.programs._host.runtime import exposed_names
        return sorted(exposed_names())

    def _builtin_tool_names() -> list[str]:
        """Only non-agentic (built-in) tools."""
        from openprogram.programs import agent_tools
        return sorted(
            t.name for t in agent_tools(toolset="full", include_disabled=True)
            if not getattr(t, "_is_agent_method", False)
        )

    # These two profiles always exist with this content.
    def _ensure_defaults(data: dict) -> dict:
        """Ensure the two immutable profiles exist with correct content."""
        profiles = data.setdefault("profiles", {})
        profiles["FULL"] = _all_tool_names()
        profiles["BUILT-IN"] = _builtin_tool_names()
        data.setdefault("active", "FULL")
        return data

    def _load_profiles() -> dict:
        runtime_facts.load_programs()
        from openprogram.programs._host.meta_storage import load_functions_meta

        return load_functions_meta({"profiles": {}, "active": "FULL"})

    def _save_profiles(data: dict):
        from openprogram.programs._host.meta_storage import save_functions_meta

        _ensure_defaults(data)
        save_functions_meta(data)

    @app.get("/api/tool-profiles")
    def get_tool_profiles(request: Request):
        """All profiles + which is active."""
        _, _, auth_err = require_route_scope(request, "chat:read")
        if auth_err is not None:
            return auth_err
        data = _load_profiles()
        _ensure_defaults(data)
        return JSONResponse(content=data)

    @app.post("/api/tool-profiles")
    def save_tool_profiles(request: Request, body: dict = None):
        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        _save_profiles(body or {})
        return JSONResponse(content={"ok": True})

    # The session reads below take the conversation's lock, which a turn or a
    # cold load can hold for a while: they run in a worker thread so a held
    # conversation delays its own request, never the event loop.
    def _known_conversation(session_id: str) -> bool:
        """Whether ``session_id`` names a conversation, as ``load_session``
        decides it: one the server holds (a draft's first Send is held
        before the store writes it) or one the store has. A deleted id and
        one nobody created are not conversations."""
        from openprogram.interfaces.server import server as _s
        from openprogram.runtime.context.session_database import default_db

        with _s._sessions_lock:
            if session_id in _s._sessions:
                return True
        return default_db().get_session(session_id) is not None

    async def _conversation_read(session_id: str, fn, *args, counting: bool = False) -> JSONResponse:
        """``fn(*args)`` as the answer of a read of ``session_id``, or 404
        ``session_not_found`` when there is no such conversation: every
        read below would otherwise describe an empty conversation.
        ``counting``: the read counts what the context holds, which takes
        seconds in a long conversation, so it runs beside the lane that
        opening the conversation and paging through it use."""
        def read():
            if not _known_conversation(session_id):
                return None
            return {"body": fn(*args)}

        run = run_beside_conversation if counting else run_for_conversation
        found = await run(session_id, read)
        if found is None:
            return JSONResponse(content={"error": "session_not_found"}, status_code=404)
        return JSONResponse(content=found["body"])

    @app.get("/api/sessions/{session_id}/branches/tokens")
    async def get_branches_tokens(session_id: str, request: Request):
        """Lightweight token summary for every branch tip in this session."""
        _, auth_err = await asyncio.to_thread(authorize_session_request, request, session_id, "chat:read")
        if auth_err is not None:
            return auth_err
        return await _conversation_read(session_id, _branches_tokens, session_id, counting=True)

    def _branches_tokens(session_id: str) -> dict:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS

        db = default_db()
        branches = db.list_branches(session_id)
        out: list[dict] = []
        for b in branches:
            head_id = b.get("id") or b.get("head_msg_id")
            if not head_id:
                continue
            stats = db.get_branch_token_stats(session_id, head_id=head_id)
            window = stats.get("context_window") or 0
            mid = stats.get("model")
            if not window and mid:
                cands = [v for v in ENABLED_MODELS.values() if v.id == mid]
                if mid in ENABLED_MODELS:
                    cands.insert(0, ENABLED_MODELS[mid])
                if cands:
                    window = max(
                        int(getattr(c, "context_window", 0) or 0)
                        for c in cands
                    )
            pct = (stats["current_tokens"] / window) if window else 0.0
            out.append({
                "head_id": head_id,
                "current_tokens": stats["current_tokens"],
                "context_window": window,
                "pct_used": pct,
                "cache_hit_rate": stats.get("cache_hit_rate", 0.0),
                "cache_read_total": stats.get("cache_read_total", 0),
                "model": mid,
            })
        return {"branches": out}

    @app.get("/api/sessions/{session_id}/tokens")
    async def get_session_tokens(session_id: str, request: Request,
                                 head_id: str | None = None,
                                 model: str | None = None,
                                 provider: str | None = None):
        _, auth_err = await asyncio.to_thread(authorize_session_request, request, session_id, "chat:read")
        if auth_err is not None:
            return auth_err
        return await _conversation_read(
            session_id, _session_tokens, session_id, head_id, model, provider, counting=True)

    def _session_tokens(session_id: str, head_id: str | None, model: str | None,
                        provider: str | None) -> dict:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.models.providers.catalog.enabled_models import ENABLED_MODELS

        model_obj = None
        if model:
            key = f"{provider}/{model}" if provider else None
            model_obj = (ENABLED_MODELS.get(key) if key else None) or ENABLED_MODELS.get(model)
            if model_obj is None:
                for v in ENABLED_MODELS.values():
                    if v.id == model:
                        model_obj = v
                        break

        stats = default_db().get_branch_token_stats(
            session_id, head_id=head_id, model=model_obj,
        )

        if not stats["context_window"] and stats.get("model"):
            mid = stats["model"]
            candidates = [ENABLED_MODELS.get(mid)] if mid in ENABLED_MODELS else []
            candidates.extend(v for v in ENABLED_MODELS.values() if v.id == mid)
            candidates = [c for c in candidates if c is not None]
            if candidates:
                m = max(
                    candidates,
                    key=lambda c: int(getattr(c, "context_window", 0) or 0),
                )
                stats["context_window"] = int(getattr(m, "context_window", 0) or 0)
                if stats["context_window"]:
                    stats["pct_used"] = (
                        stats["current_tokens"] / stats["context_window"]
                    )

        return stats

    @app.get("/api/sessions/{session_id}/context-range")
    async def get_context_range(session_id: str, request: Request, head_id: str | None = None):
        """Node ids the next chat message's LLM call will carry as context."""
        _, auth_err = await asyncio.to_thread(authorize_session_request, request, session_id, "chat:read")
        if auth_err is not None:
            return auth_err
        return await _conversation_read(session_id, _context_range, session_id, head_id, counting=True)

    def _context_range(session_id: str, head_id: str | None) -> dict:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.context.compaction.persistence import rendered_history

        db = default_db()
        # The COMPACTED view, exactly what the dispatcher feeds the
        # engine: active summary standing in for its covered segment,
        # then the kept turns. The raw get_branch walk would paint the
        # covered turns white as if the next request still carried them.
        branch = rendered_history(db, session_id, head_id)
        node_ids = _with_code_nodes(
            db, session_id, head_id,
            [m["id"] for m in branch if m.get("id")],
        )
        return {
            "session_id": session_id,
            "node_ids": node_ids,
            "count": len(node_ids),
            "nodes": _coverage_nodes(db, session_id, node_ids),
        }

    _draft_cache: OrderedDict[tuple[str, str, str, str], tuple[float, dict]] = OrderedDict()
    _draft_cache_lock = threading.Lock()
    _DRAFT_CACHE_TTL_S = 3.0
    _DRAFT_CACHE_MAX = 32

    def _figures(breakdown: dict) -> dict:
        """The numbers of the composer's ring, without what the count is made of."""
        return {key: breakdown[key] for key in (
            "total_used", "window", "context_window", "basis", "estimated", "model", "error",
            "cache_read", "cache_create", "cache_read_total", "cache_hit_rate", "last_turn_hit_rate",
        ) if key in breakdown}

    @app.get("/api/context/draft")
    async def get_draft_context(
        request: Request,
        provider: str = "", model: str = "", agent_id: str = "main",
        project_id: str = "", figures: bool = False,
    ):
        """The /context breakdown of a chat that has no session yet: the
        agent's system prompt and tools against the selected model, with
        the selected project's memory. ``figures``: only its numbers."""
        shown = _figures if figures else (lambda breakdown: breakdown)
        from openprogram.runtime.context.token_accounting import session_stats as _cs

        actor, _, auth_err = require_route_scope(request, "chat:read")
        if auth_err is not None:
            return auth_err
        if project_id and isinstance(actor, dict) and actor.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
            eff_ws = resolve_project_workspace_id(project_id)
            if not authority_has_scope(actor, "chat:read", workspace_id=eff_ws):
                return JSONResponse({"error": "forbidden"}, status_code=403)

        resolved_agent = agent_id or "main"
        cache_key = (resolved_agent, provider, model, project_id)
        now = time.monotonic()
        with _draft_cache_lock:
            hit = _draft_cache.get(cache_key)
            if hit is not None and now - hit[0] < _DRAFT_CACHE_TTL_S:
                _draft_cache.move_to_end(cache_key)
                return JSONResponse(content=shown(hit[1]))
        try:
            bd = await asyncio.to_thread(
                _cs.compute_draft_breakdown, resolved_agent, provider, model,
                project_id=project_id,
            )
        except Exception as e:
            return JSONResponse(
                status_code=200,
                content={"error": f"{type(e).__name__}: {e}", "tools": []},
            )
        window = int(bd.get("context_window") or 0) or None
        payload = _cs.finalize_breakdown(bd, {
            "total_used": int(bd.get("input_used") or 0),
            "window": window,
            "basis": "estimated",
        })
        with _draft_cache_lock:
            _draft_cache[cache_key] = (time.monotonic(), payload)
            _draft_cache.move_to_end(cache_key)
            while len(_draft_cache) > _DRAFT_CACHE_MAX:
                _draft_cache.popitem(last=False)
        return JSONResponse(content=shown(payload))

    @app.get("/api/sessions/{session_id}/context")
    async def get_session_context(session_id: str, request: Request, head_id: str | None = None, figures: bool = False):
        """Per-category input-token breakdown for the session (Claude Code /context); with ``figures`` only its numbers.

        The breakdown itself is recomputed live by
        ``openprogram.runtime.context.token_accounting.session_stats``; the ``total_used`` /
        ``window`` / ``basis`` triple on top of it is the same record the
        composer ring reads, so panel and ring never disagree.
        """
        _, auth_err = await asyncio.to_thread(authorize_session_request, request, session_id, "chat:read")
        if auth_err is not None:
            return auth_err
        read = (
            (lambda: _figures(_session_context(session_id, head_id, include_clm=False)))
            if figures
            else (lambda: _session_context(session_id, head_id))
        )
        return await _conversation_read(session_id, read, counting=True)

    def _stored_context(session_id: str, head_id: str | None) -> dict | None:
        """The breakdown of a conversation this process has not opened yet, from
        the count stored for its head. A page asks for it beside opening the
        conversation, so either may come first."""
        from openprogram.interfaces.server import server as _s
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.context.token_accounting import context_record, session_stats as _cs

        row = default_db().get_session(session_id) or {}
        if head_id not in (None, row.get("head_id")):
            return None
        breakdown = context_record.at_head(session_id, row.get("head_id"))
        if breakdown is None:
            return None
        return _cs.finalize_breakdown(breakdown, _s.session_context_stats(
            session_id, estimated_total=int(breakdown.get("input_used") or 0),
            window=_cs.session_model_window(row)[1]))

    def _session_context(session_id: str, head_id: str | None, *, include_clm: bool = True) -> dict:
        from openprogram.runtime.context.token_accounting import session_stats as _cs
        from openprogram.interfaces.server import server as _s

        try:
            conv = _s._sessions.get(session_id) or {}
            if not conv and (known := _stored_context(session_id, head_id)) is not None:
                if include_clm:
                    clm = _cs.clm_telemetry(session_id, head_id or known.get("head_id"))
                    if clm is not None:
                        known = {**known, "clm": clm}
                return known
            stored = conv.get("_last_context_breakdown")
            same_head = bool(stored) and head_id in (None, stored.get("head_id"))
            same_rev = bool(stored) and int(stored.get("_context_rev") or 0) == int(
                conv.get("_context_rev") or 0
            )
            if same_head and same_rev:
                # The snapshot's rows are reused; its window is not — the
                # window is resolved from the session's model now, so one
                # saved with a wrong window cannot stick.
                occupancy = _s.session_context_stats(
                    session_id,
                    head_id=head_id,
                    estimated_total=int(stored.get("input_used") or 0),
                )
                refreshed = dict(stored)
                if include_clm:
                    clm = _cs.clm_telemetry(session_id, head_id or stored.get("head_id"))
                    if clm is not None:
                        refreshed["clm"] = clm
                return _cs.finalize_breakdown(refreshed, occupancy)
            head = _s._selected_head(session_id)
            rev = int(conv.get("_context_rev") or 0)
            from openprogram.runtime.context.session_database import default_db
            read_node = getattr(default_db(), "get_node", None)
            node = read_node(session_id, head) if read_node and head and head_id in (None, head) else None
            settled = node is not None and (node.metadata or {}).get("status") != "running"
            bd = _cs.compute_breakdown(
                session_id,
                head_id or head,
                context_window=_s._conv_context_window(conv, head_id),
            )
            from openprogram.interfaces.server.server_runtime.context_stats import _branch_at_head
            if _branch_at_head(conv, head_id) is not None:
                # A branch that is not selected: the model named beside
                # the window is that branch's too.
                bd["model"] = _s._conv_model(conv, head_id)[1] or ""
            # Kept for the next read when it still describes the selected
            # branch: nothing moved while it was counted, and the head is not
            # a reply still being written, which grows under the same id.
            settled = settled and _s._selected_head(session_id) == head
            with _s._sessions_lock:
                if (settled and _s._sessions.get(session_id) is conv
                        and int(conv.get("_context_rev") or 0) == rev):
                    conv["_last_context_breakdown"] = {**bd, "head_id": head, "_context_rev": rev}
        except Exception as e:
            return {"error": f"{type(e).__name__}: {e}", "tools": []}
        occupancy = _s.session_context_stats(
            session_id,
            head_id=head_id,
            estimated_total=int(bd.get("input_used") or 0),
            window=int(bd.get("context_window") or 0) or None,
        )
        if include_clm:
            clm = _cs.clm_telemetry(session_id, head_id or head)
            if clm is not None:
                bd = {**bd, "clm": clm}
        return _cs.finalize_breakdown(bd, occupancy)

    @app.get("/api/sessions/{session_id}/dag")
    async def get_session_dag(
        session_id: str,
        request: Request,
        root_node_id: Optional[str] = None,
        head_id: Optional[str] = None,
        include_full_io: bool = False,
    ):
        """Session or single-run execution DAG as a TNode tree."""
        _, auth_err = await asyncio.to_thread(authorize_session_request, request, session_id, "chat:read")
        if auth_err is not None:
            return auth_err
        if root_node_id or include_full_io:
            from openprogram.runtime.execution.projections.dag import build_run_dag_payload
            return await _conversation_read(
                session_id,
                lambda: build_run_dag_payload(session_id, root_node_id=root_node_id, head_id=head_id),
            )
        from openprogram.runtime.execution.projections.dag import build_session_dag
        return await _conversation_read(
            session_id, lambda: {"tree": build_session_dag(session_id)})

    @app.get("/api/programs/meta")
    def get_programs_meta(request: Request):
        _, _, auth_err = require_route_scope(request, "chat:read")
        if auth_err is not None:
            return auth_err
        from openprogram.programs._host.meta_storage import load_programs_meta

        return JSONResponse(content=load_programs_meta({"favorites": [], "folders": {}}))

    @app.post("/api/programs/meta")
    def save_programs_meta(request: Request, body: dict = None):
        _, auth_err = require_owner_route(request, "system:reload")
        if auth_err is not None:
            return auth_err
        from openprogram.programs._host.meta_storage import save_programs_meta as save

        save(body or {})
        return JSONResponse(content={"ok": True})
