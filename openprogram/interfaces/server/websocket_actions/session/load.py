"""Session hydration: the ``load_session`` action."""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import os
import time
from typing import Any, Callable

from openprogram.host._platform import json_codec
from openprogram.state.store.session.conversation_work import (
    _timing_observer as _lane_timing_observer,
    run_beside_conversation,
    run_for_conversation,
)


_log = logging.getLogger(__name__)
# The conversation a load reads: its store reads run in that conversation's lane.
_loading: contextvars.ContextVar[str | None] = contextvars.ContextVar("loading_session", default=None)

_HISTORY_PAGE_KEYS = ("history_before", "history_after", "history_around", "history_latest", "history_turn")
_SLOW_LOAD_MS = 100.0
#: Optional hook for tests/diagnostics to observe every completed load_session trace.
_on_load_trace: Callable[[dict[str, Any]], None] | None = None
#: In-flight background branch mirror tasks coalesced by ``(loop_id, session_id, head)``.
_mirror_inflight: dict[tuple[int, str, Any], asyncio.Task] = {}
#: In-flight context refresh tasks coalesced by ``(loop_id, session_id, head)``.
_context_inflight: dict[tuple[int, str, Any], asyncio.Task] = {}


class _LoadTrace:
    """Server-side monotonic stage breakdown for one ``load_session`` request.

    Records only non-sensitive timing, counts, sizes, and correlation ids —
    never message bodies, tokens, or real conversation titles.
    """

    __slots__ = (
        "started", "request_id", "protocol", "page", "cold", "stages",
        "snapshot_sent_ms", "lane_wait_ms", "executor_wait_ms", "lane_depth_max",
        "pool_threads_max", "payload_bytes", "turns", "rows", "cancelled", "error",
    )

    def __init__(self, *, request_id: Any, protocol: int, page: bool) -> None:
        self.started = time.monotonic()
        self.request_id = str(request_id)[:64] if request_id is not None else None
        self.protocol = protocol
        self.page = page
        self.cold = False
        self.stages: dict[str, float] = {}
        self.snapshot_sent_ms: float | None = None
        self.lane_wait_ms = 0.0
        self.executor_wait_ms = 0.0
        self.lane_depth_max = 0
        self.pool_threads_max = 0
        self.payload_bytes = 0
        self.turns = 0
        self.rows = 0
        self.cancelled = False
        self.error: str | None = None

    def add_stage(self, name: str, elapsed_s: float) -> None:
        self.stages[name] = round(self.stages.get(name, 0.0) + max(0.0, elapsed_s) * 1000.0, 2)

    def mark_snapshot_sent(self) -> None:
        if self.snapshot_sent_ms is None:
            self.snapshot_sent_ms = round(max(0.0, time.monotonic() - self.started) * 1000.0, 2)

    def on_lane_io(self, lane_wait_s: float, exec_wait_s: float, _work_s: float,
                   lane_depth: int, pool_threads: int) -> None:
        self.lane_wait_ms += max(0.0, lane_wait_s) * 1000.0
        self.executor_wait_ms += max(0.0, exec_wait_s) * 1000.0
        if lane_depth > self.lane_depth_max:
            self.lane_depth_max = lane_depth
        if pool_threads > self.pool_threads_max:
            self.pool_threads_max = pool_threads

    def to_record(self) -> dict[str, Any]:
        total_ms = round(max(0.0, time.monotonic() - self.started) * 1000.0, 2)
        out: dict[str, Any] = {
            "ms": total_ms,
            "snapshot_sent_ms": self.snapshot_sent_ms,
            "protocol": self.protocol,
            "page": self.page,
            "cold": self.cold,
            "stages": dict(self.stages),
            "lane_wait_ms": round(self.lane_wait_ms, 2),
            "executor_wait_ms": round(self.executor_wait_ms, 2),
            "lane_depth_max": self.lane_depth_max,
            "pool_threads_max": self.pool_threads_max,
            "bytes": self.payload_bytes,
            "turns": self.turns,
            "rows": self.rows,
        }
        if self.request_id is not None:
            out["request_id"] = self.request_id
        if self.cancelled:
            out["cancelled"] = True
        if self.error is not None:
            out["error"] = self.error
        return out

    def emit(self) -> None:
        rec = self.to_record()
        hook = _on_load_trace
        if hook is not None:
            try:
                hook(rec)
            except Exception:  # noqa: BLE001 - trace hook must never fail a load
                _log.debug("load_session trace hook failed", exc_info=True)
        detailed = os.environ.get("OPENPROGRAM_PERF_TRACE_LOADS") == "1"
        if not detailed and rec["ms"] < _SLOW_LOAD_MS:
            return
        from openprogram.operations.diagnostics.performance_log import record
        record("ws_load", **rec)


_active_trace: contextvars.ContextVar[_LoadTrace | None] = contextvars.ContextVar(
    "load_session_trace", default=None,
)


def _continued(session_row: dict) -> dict | None:
    """``{"on": …, "from": …}`` of ``operations/own_computers``, None for a conversation that never moved."""
    extra = session_row.get("extra_meta") or {}
    on, origin = (extra.get(name) or session_row.get(name) for name in ("continued_on", "continued_from"))
    if not isinstance(on, dict) and not isinstance(origin, dict):
        return None
    shown = ("computer", "machine_id", "session_id")
    return {"on": {key: on.get(key) or "" for key in shown} if isinstance(on, dict) else None,
            "from": {key: origin.get(key) or "" for key in ("computer", "session_id")} if isinstance(origin, dict) else None}


def _branched_from(session_row: dict) -> dict | None:
    """``{"session_id", "msg_id", "title", "exists", "at_msg_id",
    "msg_preview"}`` for a branched session, else None.

    ``title`` is the source's title now (or "" when it has none or is
    gone); the client prefers its live session list for renames.
    ``exists`` is False once the source was deleted. ``msg_id`` is set
    only for a fork from an earlier message ("Fork from here"), None for a
    whole copy; a fork also names the prompt it branched at
    (``at_msg_id``) and the start of its text (``msg_preview``), both None
    once that prompt is gone.
    """
    lineage = (session_row.get("extra_meta") or {}).get("branched_from") \
        or session_row.get("branched_from")
    if not isinstance(lineage, dict) or not lineage.get("session_id"):
        return None
    source_id = str(lineage["session_id"])
    forked = bool(lineage.get("forked")) and bool(lineage.get("msg_id"))
    title, exists, point = "", False, None
    try:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.record.old_form import is_old
        db = default_db()
        # From the list: to open the source would convert one that waits, however long it is.
        source = db.listed_session(source_id)
        exists = source is not None or db.is_there(source_id)
        title = str((source or {}).get("title") or "")
        if exists and forked and not is_old(db.conversations_path, source_id):
            from openprogram.runtime.context.session_dag.branch_session import fork_point
            point = fork_point(source_id, str(lineage["msg_id"]), store=db)
    except OSError:
        exists = True       # nobody could look: that does not mean it was deleted
    except Exception:  # noqa: BLE001 — the banner falls back to a generic name
        title, exists, point = "", False, None
    return {"session_id": lineage["session_id"],
            "msg_id": lineage.get("msg_id") if forked else None,
            "title": title, "exists": exists,
            "at_msg_id": (point or {}).get("msg_id"),
            "msg_preview": (point or {}).get("preview")}


def _session_todos(session_id: str) -> list:
    try:
        from openprogram.programs.tools.planning.todo import shared as _todos
        return _todos.load(session_id)
    except Exception:
        return []


def _session_research(session_id: str, branch_id: str | None) -> dict | None:
    try:
        from openprogram.programs.tools.knowledge.research import control, state
        item = control.current(session_id, branch_id)
        return state.summary(item) if item else None
    except Exception:  # noqa: BLE001 - the conversation opens without it
        return None


def _session_todo_plans(session_id: str) -> list:
    try:
        from openprogram.programs.tools.planning.todo import shared as _todos
        return _todos.load_all_plans(session_id)
    except Exception:
        return []


async def _session_io(func, *args, **kwargs):
    """Run one bounded session-store read without blocking the WS loop.

    It runs in the loaded conversation's lane: loads waiting on a held
    conversation take at most that lane's threads, never the others'."""
    return await run_for_conversation(_loading.get(), func, *args, **kwargs)


def _check_page_request(cmd: dict) -> None:
    """A page read names exactly one cursor, and every cursor is a row id."""
    from openprogram.interfaces.server.ws_errors import OperationError
    if sum(key in cmd for key in _HISTORY_PAGE_KEYS) != 1:
        raise OperationError("invalid_request", scope="session")
    for key in ("history_before", "history_after", "history_around", "history_turn"):
        value = cmd.get(key)
        if value is not None and not isinstance(value, str):
            raise OperationError("invalid_request", scope="session")


def _create_session_for_load(_s, session_id, *, hydrate_messages: bool):
    try:
        return _s._get_or_create_session(session_id, hydrate_messages=hydrate_messages)
    except TypeError:
        return _s._get_or_create_session(session_id)


async def _find_or_hydrate_session(_s, session_id, *, hydrate_messages: bool = True):
    """The in-memory session, hydrated from SessionDB on a cold load; None when it does not exist."""
    with _s._sessions_lock:
        conv = _s._sessions.get(session_id)
    # Cold load (fresh worker, new browser session, or a session created
    # by the fn-form REST path that never went through a WS chat turn):
    # the conv isn't in the in-memory map yet. If it exists on disk,
    # hydrate it from SessionDB so the full aggregation below runs —
    # otherwise we'd fall to the empty-stub ``else`` and the page would
    # render the Welcome screen for a session that actually has history
    # (e.g. a manually-invoked Agent method's top-level code node).
    if conv is None and session_id:
        trace = _active_trace.get()
        if trace is not None:
            trace.cold = True
        from openprogram.runtime.context.session_database import default_db as _db_probe
        from openprogram.state.store.record.old_form import StillOld
        try:
            _exists = await _session_io(_db_probe().get_session, session_id) is not None
        except StillOld:
            raise       # it is there: the answer says why it cannot be shown
        except OSError as exc:
            raise _read_failed(session_id, exc) from exc     # nobody could see whether it is there: it is not shown as a new one
        except Exception:
            _exists = False
        if _exists:
            conv = await _session_io(
                _create_session_for_load, _s, session_id, hydrate_messages=hydrate_messages,
            )
    return conv


def _read_failed(session_id, exc: Exception):
    """The retryable error for a read that failed; the client keeps its rows and offers a retry."""
    from openprogram.interfaces.server.ws_errors import OperationError
    _log.warning("[load_session] read of %s failed: %r", session_id, exc)
    return OperationError("session_read_failed", scope="session", retryable=True)


def _context_stats_for_load(conv: dict, head_id=None):
    """Current-version context stats, the numbers of the ring: ``(stats, refresh_after_load)``.

    A breakdown not in memory is read from the count stored for ``head_id``
    (``token_accounting.context_record``), so opening a conversation counts
    nothing; only a conversation with no usable stored count is counted
    after the load, once, and stored."""
    # A record saved by an older version carries what the count is made of.
    _stats = {key: value for key, value in (conv.get("_last_context_stats") or {}).items() if key != "breakdown"}
    # The window belongs to the model, not to the saved record: resolve it
    # now, so a record saved with a wrong window (the old 128k default)
    # shows the model's real one, or none when the model is unknown.
    from openprogram.interfaces.server.server_runtime.context_stats import with_window
    from openprogram.interfaces.server import server as _s
    window = _s._conv_context_window(conv)
    # A record that scaled its estimate by a ratio (``calibration``), or
    # whose measurement the window cannot hold, was taken from a count of
    # several summed passes: it is worked out again from the graph.
    stale = ("calibration" in _stats
             or (window and int(_stats.get("total_used") or 0) > window * 1.05))
    if _stats.get("context_usage_version") != 2 or stale:
        conv.pop("_last_context_stats", None)
        conv.pop("_last_context_breakdown", None)
        conv.pop("_chat_usage", None)
        _stats = {}
    if not conv.get("_last_context_breakdown") and head_id:
        from openprogram.runtime.context.token_accounting import context_record
        stored = context_record.at_head(conv["id"], head_id)
        if stored is not None:
            conv["_last_context_breakdown"] = stored
    _bd = conv.get("_last_context_breakdown")
    refresh_context_after_load = not _bd
    if _bd:
        conv["_last_context_breakdown"] = with_window(_bd, window)
        if not _stats:
            used = int(_bd.get("input_used") or 0)
            _stats = {"context_usage_version": 2, "total_used": used, "basis": "estimated", "estimated": used}
    if _stats:
        _stats = conv["_last_context_stats"] = {**with_window(_stats, window), "type": "context_stats"}
    return _stats, refresh_context_after_load


class _SelectionChanged(Exception):
    """A read raced an explicit branch selection; retry its entire snapshot."""


def _load_selection(db, session_id):
    row = db.ensure_branch_config(session_id) if hasattr(db, "ensure_branch_config") else db.get_session(session_id)
    row = row or {}
    return row.get("active_branch_id"), row.get("head_version", 0)


def _capture_load_settings(db, session_id, selection, head):
    from contextlib import nullcontext
    from copy import deepcopy
    pair = db._open(session_id) if hasattr(db, "_open") else None
    lock = db._head_file_lock(pair[0]) if pair else nullcontext()
    with lock:
        row = db.get_session(session_id) or {}
        if selection is not None:
            identity, version = selection
            if row.get("active_branch_id") != identity or (
                row.get("head_version", 0) != version and row.get("head_id") != head
            ):
                raise _SelectionChanged
        return deepcopy(row)


def _resolved_settings(session_id: str, branch_id) -> dict:
    from openprogram.interfaces.server.branch_settings import resolved_settings
    try:
        return resolved_settings(session_id, branch_id)
    except Exception:  # noqa: BLE001 - the controls show the stored values instead
        return {}


async def _send_session_loaded(ws, _s, cmd: dict, conv: dict, session_id, transcript: dict, head, spawned_branch, selection=None):
    """Send the ``session_loaded`` frame: ``transcript``'s fields, settings and run state; returns ``(run_task, refresh_context_after_load)``.

    Every read behind the frame takes the conversation's lock, so the
    frame is built in a worker thread: a conversation held by a turn or a
    cold load delays this read only, never the event loop."""
    trace = _active_trace.get()
    t0 = time.monotonic()
    data, run_task, refresh_context_after_load = await _session_io(
        _session_loaded_data, _s, cmd, conv, session_id, transcript, head, spawned_branch, selection,
    )
    if trace is not None:
        trace.add_stage("payload_ms", time.monotonic() - t0)
    t_encode = time.monotonic()
    payload = json_codec.dumps_text({"type": "session_loaded", "data": data})
    if trace is not None:
        trace.add_stage("encode_ms", time.monotonic() - t_encode)
    t_send = time.monotonic()
    await ws.send_text(payload)
    if trace is not None:
        trace.mark_snapshot_sent()
        trace.add_stage("send_ms", time.monotonic() - t_send)
        trace.payload_bytes = len(payload.encode("utf-8"))
        if "turns" in transcript and isinstance(transcript["turns"], list):
            trace.turns = len(transcript["turns"])
            trace.rows = sum(len(t.get("rows") or ()) for t in transcript["turns"] if isinstance(t, dict))
        elif "messages" in transcript and isinstance(transcript["messages"], list):
            trace.rows = len(transcript["messages"])
    return run_task, refresh_context_after_load


#: What a read always answers with, whatever ``fields`` names: the transcript, and what it is matched by.
_LOADED_ALWAYS = frozenset({"request_id", "action", "id"})


def _session_loaded_data(_s, cmd: dict, conv: dict, session_id, transcript: dict, head, spawned_branch, selection):
    """The ``session_loaded`` frame's data, ``run_task`` and ``refresh_context_after_load``.

    ``fields`` in the command names the fields the client reads beside the
    transcript. The others are neither sent nor worked out where that takes a
    read of its own, and the context is counted only for one that shows it.
    """
    fields = cmd.get("fields")
    named = {*_LOADED_ALWAYS, *transcript, *(f for f in fields if isinstance(f, str))} if isinstance(fields, list) else None

    def reads(name: str) -> bool:
        return named is None or name in named

    from openprogram.runtime.context.session_database import default_db as _ddb
    from openprogram.runtime.conversation.session_settings.session_config import (
        _config_from_row,
        permission_from_config,
        project_defaults,
    )
    from openprogram.host.sandbox import ui_state as _sandbox_ui
    db = _ddb()
    _db_sess = _capture_load_settings(db, session_id, selection, head)
    run_cfg = _config_from_row(_db_sess)
    from openprogram.runtime.permissions.state import permission_state_from_row
    from openprogram.interfaces.server.runtime_management import _provider_info_from_snapshot
    _permission_state = permission_state_from_row(session_id, _db_sess)
    _effective_permission = permission_from_config(
        run_cfg, default=project_defaults(conv["id"]).get("permission_mode"))
    _run_seq = _s._next_run_seq()
    # Before the run, as ``run_state_data`` reads the two.
    from .run_state import restart_undecided_field
    _undecided = restart_undecided_field(session_id)
    # ``run_active`` / ``run_task`` keep meaning the selected branch's turn;
    # ``running_branches`` names every running turn with its branch.
    _run_active = _s._is_selected_run_active(conv["id"])
    _run_task = _s._run_identity(conv["id"]) if _run_active else None
    _running_branches = _s._running_branches(conv["id"])
    _stats, refresh_context_after_load = (
        _context_stats_for_load(conv, _db_sess.get("head_id")) if reads("context_stats") else (None, False))
    from openprogram.interfaces.server.websocket_actions.permissions import _external_permission_preset
    _is_ag, _ag_preset = _external_permission_preset(_db_sess, _db_sess.get("active_branch_id"), {})
    from openprogram.interfaces.server.routes.execution.runtime import build_agent_settings_payload
    _agent_settings = None
    try:
        if reads("agent_settings"):
            _agent_settings = build_agent_settings_payload(
                _s,
                session_id=session_id,
                conv=conv,
                branch_id=_db_sess.get("active_branch_id"),
            )
    except Exception as _e:
        _s._log(f"[load_session] agent_settings snapshot skipped {session_id}: {_e}")
    _branches_payload = None
    try:
        from openprogram.state.store.session.graph.branches import build_branches_payload
        if reads("branches"):
            _branches_payload = build_branches_payload(session_id, include_graph=False)
    except Exception as _e:
        _s._log(f"[load_session] branches snapshot skipped {session_id}: {_e}")
    from openprogram.programs.tools.planning.goal.presentation import history_projection
    from .listing import build_session_row
    tree_data = {}  # tree Context retired — execution trace lives in SessionDB DAG nodes
    data = {
        "request_id": cmd.get("request_id"),
        "action": "load_session",
        "id": conv["id"],
        "summary": build_session_row(session_id) if reads("summary") else None,
        "title": _db_sess.get("title", ""),
        "agent_id": _db_sess.get("agent_id"),
        "active_branch_id": _db_sess.get("active_branch_id"),
        # The branch a person's message last went to.
        "last_branch_id": _db_sess.get("last_branch_id"),
        **transcript,
        # The DAG panel reads the graph from branches_list.
        "graph": [],
        "head_id": head,
        "spawned_branch": spawned_branch,
        # Lineage of a conversation made with "Copy conversation" or
        # "Fork from here": the transcript's "Copied from" / "Branched
        # from" banner.
        "branched_from": _branched_from(_db_sess),
        # It went on at another computer of the person, or came from one.
        "continued": _continued(_db_sess),
        "context_tree": tree_data,
        "provider_info": _provider_info_from_snapshot(_db_sess),
        **({"agent_settings": _agent_settings} if _agent_settings is not None else {}),
        **({"branches": _branches_payload} if _branches_payload is not None else {}),
        "context_stats": _stats or None,
        "channel": _db_sess.get("channel"),
        "account_id": _db_sess.get("account_id"),
        "peer": _db_sess.get("peer"),
        "peer_display": _db_sess.get("peer_display"),
        "source": _db_sess.get("source"),
        # Session goal (/goal) — the composer's GoalChip hydrates
        # from this on load; live changes ride goal_update frames.
        "goal": history_projection((_db_sess.get("extra_meta") or {}).get("goal"), session_id),
        # The research (/research) of the selected branch; live changes ride research_update frames.
        "research": _session_research(session_id, _db_sess.get("active_branch_id")) if reads("research") else None,
        # The task lists drawn under the turns that changed the plan
        # hydrate from these; live changes ride todos_update frames.
        "todos": _session_todos(session_id) if reads("todos") else [],
        "todo_plans": _session_todo_plans(session_id) if reads("todo_plans") else [],
        "settings": {
            "tools_override": run_cfg.tools_override,
            "web_search": run_cfg.web_search,
            "service_tier": _db_sess.get("service_tier"),
            "thinking_effort": run_cfg.thinking_effort,
            "permission_mode": _effective_permission,
            "permission_version": _permission_state["version"],
            "harness": _db_sess.get("harness"),
            "harness_agent": _db_sess.get("harness_agent"),
            "knowledge": _db_sess.get("knowledge"),
            **({"external_permission_preset": _ag_preset} if _is_ag else {}),
            "additional_working_dirs": run_cfg.additional_working_dirs,
            **_sandbox_ui(run_cfg.sandbox_enabled),
            # Each setting as it resolves, where from, and what the
            # branch has when it sets nothing (the menus' "Agent default").
            "resolved": _resolved_settings(session_id, _db_sess.get("active_branch_id")),
        },
        "run_active": _run_active,
        "run_task": _run_task,
        "running_branches": _running_branches,
        "run_seq": _run_seq,
        **_undecided,
        "status": _db_sess.get("status", "idle"),
    }
    if named is not None:
        data = {name: value for name, value in data.items() if name in named}
    return data, _run_task, refresh_context_after_load


def _running_task_snapshot(_s, session_id):
    """``(run_seq, slot, task)``: the selected branch's slot and its running
    task, the durable record first (it reads the conversation's lock)."""
    _followup_seq = _s._next_run_seq()
    with _s._running_tasks_lock:
        task = _s._running_tasks.get(session_id)
        # A reservation's release always sends the clear that names it, so
        # this client can hold it as its running task.
        slot_info = dict(task) if task else None
    return _followup_seq, slot_info, _s._reported_run_task(session_id, slot_info)


async def _send_running_task_state(ws, _s, session_id, _run_task) -> None:
    """Follow up with the live running task, or clear the slot of a turn that ended during the load."""
    # The run guard owns stale runtime and reservation cleanup. A quiet
    # live task must retain its execution identity for reconnect controls.
    _followup_seq, slot_info, task_info = await _session_io(_running_task_snapshot, _s, session_id)
    if slot_info and task_info is not slot_info and slot_info.get("msg_id") == task_info.get("msg_id"):
        # The turn of a retry, an edit or a function run keeps its operation's kind and id.
        task_info = {**task_info, **{key: slot_info[key] for key in ("op_id", "op_kind", "op_version")
                                     if key in slot_info}}
    if _run_task and not task_info:
        # The turn this load reported ended while the load was in
        # flight; its broadcast clear may have reached the client before
        # the running slot did, so close that slot by name here.
        await ws.send_text(json.dumps({
            "type": "running_task_clear",
            "data": {"session_id": session_id, "run_seq": _followup_seq, **{
                key: value for key, value in _run_task.items()
                if value and key in ("msg_id", "execution_id", "op_id")}},
        }))
    if task_info:
        from openprogram.interfaces.server.server_runtime.session_persistence import reply_row_id
        from openprogram.interfaces.server.server_runtime.session_lifecycle import operation_identity

        identity = operation_identity(task_info)
        # Live partial-tree dump retired with the tree-Context
        # event system. The DAG nodes the function has produced so
        # far are already queryable via the GraphStore.
        await ws.send_text(json.dumps({
            "type": "running_task",
            "data": {
                "session_id": session_id,
                "msg_id": task_info["msg_id"],
                "reply_id": reply_row_id(task_info),
                "func_name": task_info["func_name"],
                "execution_id": task_info.get("execution_id"),
                "status_version": identity.get("status_version", task_info.get("status_version")),
                # What the operation is (a reply, /compact, a rewind ...) and
                # the id a Stop of an operation with no execution names.
                "op_kind": identity["op_kind"],
                "op_id": identity.get("op_id"),
                "started_at": task_info["started_at"],
                "display_params": task_info.get("display_params", ""),
                "partial_tree": None,
                "stream_events": task_info.get("stream_events", []),
                "status": task_info.get("status"),
                "reason_code": task_info.get("reason_code"),
                "run_seq": _followup_seq,
            },
        }, default=str))


def _open_waits_for_replay(session_id) -> list[dict]:
    """Read open waits and build their replay frames off the asyncio event loop."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.waits import DurableWaitStore, question_frame_data
    frames: list[dict] = []
    store = default_store()
    for q in DurableWaitStore(store).list_open(session_id=session_id):
        request = dict(q.request)
        execution = store.get_execution(q.execution_id)
        if q.kind == "system_access":
            frames.append({
                "type": "system_access.waiting",
                "data": {
                    "id": q.wait_id,
                    "wait_id": q.wait_id,
                    "kind": q.kind,
                    "session_id": session_id,
                    "execution_id": q.execution_id,
                    "required_capabilities": list(request.get("required_capabilities", [])),
                    "capabilities": list(request.get("capabilities", [])),
                    "wait_generation": q.claim_generation,
                    "expected_version": execution.status_version if execution is not None else 0,
                    "expires_at": q.expires_at,
                    "reason_code": "system_access_required",
                    "live": False,
                },
            })
            continue
        frames.append({
            "type": "question.asked",
            "data": question_frame_data(
                q, session_id=session_id,
                expected_version=execution.status_version if execution is not None else 0,
            ),
        })
    return frames


async def _replay_open_waits(ws, _s, session_id) -> None:
    """Resend the question and system-access frames of waits still open for this session."""
    # Reconnect recovery (user-input-requests.md): a function may be
    # blocked in runtime.ask right now. The live ``question.asked`` frame
    # already fired before this client (re)connected, so its card was
    # never drawn / was lost on refresh — replay any still-pending
    # questions for this session as the SAME frame the live path sends,
    # so the frontend's existing card logic redraws with no extra round trip.
    try:
        frames = await _session_io(_open_waits_for_replay, session_id)
        for frame in frames:
            await ws.send_text(json.dumps(frame, default=str))
    except Exception as e:
        _s._log(f"[load_session] question replay {session_id}: {e}")


async def _after_session_loaded(
    ws, _s, session_id, run_task, refresh_context_after_load: bool,
    *, mirror: tuple[Any, dict, Any, Any] | None = None, head=None,
) -> None:
    """What follows the transcript of a first read: the running task, open waits, deferred mirror, then context stats."""
    trace = _active_trace.get()
    t0 = time.monotonic()
    await _send_running_task_state(ws, _s, session_id, run_task)
    await _replay_open_waits(ws, _s, session_id)
    if trace is not None:
        trace.add_stage("after_replay_ms", time.monotonic() - t0)
    if mirror is not None:
        db, conv, m_head, load_started_head = mirror
        t_m = time.monotonic()
        await _mirror_branch(_s, db, conv, session_id, m_head, load_started_head)
        if trace is not None:
            trace.add_stage("mirror_ms", time.monotonic() - t_m)
    # Cold context accounting is cache warming, not session hydration, and
    # comes last: the controls a running turn or an open question needs
    # never wait for it. refresh_context_stats broadcasts its own
    # context_stats frame when the count is done.
    if refresh_context_after_load:
        t_c = time.monotonic()
        await _coalesced_context_refresh(_s, session_id, head)
        if trace is not None:
            trace.add_stage("context_refresh_ms", time.monotonic() - t_c)


async def _share_read(inflight, key, start) -> None:
    """Keep a read available to other callers even if the first one leaves."""
    task = inflight.get(key)
    if task is None or task.done():
        task = asyncio.create_task(start())
        inflight[key] = task

        def forget(completed: asyncio.Task) -> None:
            if inflight.get(key) is completed:
                inflight.pop(key, None)
            # All waiters may have left. Observe failures even in that case.
            if not completed.cancelled() and completed.exception() is not None:
                _log.debug("Shared session read failed", exc_info=completed.exception())

        task.add_done_callback(forget)
    await asyncio.shield(task)


async def _coalesced_context_refresh(_s, session_id, head) -> None:
    """Coalesce duplicate cold context refreshes for the same session and head."""
    key = (id(asyncio.get_running_loop()), str(session_id or ""), head)
    await _share_read(_context_inflight, key, lambda: run_beside_conversation(
        session_id, _s.refresh_context_stats, session_id,
    ))


def _page_direction(cmd: dict) -> str | None:
    if "history_before" in cmd:
        return "before"
    if "history_after" in cmd:
        return "after"
    return None


async def _read_transcript_page(db, view, cmd: dict, *, fast_continuation: bool):
    """The turns a page request names: ``(turns, window)``."""
    from openprogram.interfaces.server.transcript import publisher, reader
    if "history_turn" in cmd:
        return await _session_io(publisher.read_for_holder, db, view.session_id, view, reader.one_turn, cmd["history_turn"])
    return await _session_io(
        publisher.read_for_holder, db, view.session_id, view, reader.page, fast_continuation=fast_continuation,
        before=cmd.get("history_before"), after=cmd.get("history_after"), around=cmd.get("history_around"),
    )


async def _mirror_branch(_s, db, conv: dict, session_id, head, load_started_head) -> None:
    """Keep the in-memory conversation on the head this read showed, coalesced per ``(session, head)``."""
    with _s._sessions_lock:
        if (_s._sessions.get(session_id) is not conv
                or conv.get("head_id") not in (load_started_head, head)
                or (head == load_started_head and conv.get("messages") and conv.get("_messages_hydrated", True))):
            return
    loop = asyncio.get_running_loop()
    key = (id(loop), str(session_id or ""), head)

    async def _do_mirror() -> None:
        try:
            branch = await _session_io(db.get_branch_outline, session_id, head) or []
        except Exception as exc:  # noqa: BLE001  # the mirror is a cache; the read already succeeded
            _log.warning("[load_session] mirror of %s not refreshed: %r", session_id, exc)
            return
        with _s._sessions_lock:
            if _s._sessions.get(session_id) is conv and conv.get("head_id") in (load_started_head, head):
                conv["messages"] = branch
                conv["head_id"] = head
                conv["_messages_hydrated"] = True

    await _share_read(_mirror_inflight, key, _do_mirror)


async def _serve_transcript(ws, _s, cmd: dict, conv: dict, session_id, is_history_page: bool, load_started_head, end_parking, _attempt=0) -> None:
    """Answer a protocol 3 read: turns and window straight from the store."""
    from openprogram.interfaces.server.transcript import publisher, reader, resume
    from openprogram.interfaces.server.transcript.turn_index import get_view
    from openprogram.interfaces.server.ws_errors import OperationError
    from openprogram.runtime.context.session_database import default_db
    trace = _active_trace.get()
    try:
        since = resume.position_of(cmd["since"]) if cmd.get("since") is not None else None
    except ValueError as exc:
        raise OperationError("invalid_request", scope="session") from exc
    db = default_db()
    t_sel = time.monotonic()
    selection = await _session_io(_load_selection, db, session_id)
    if trace is not None:
        trace.add_stage("selection_ms", time.monotonic() - t_sel)
    publisher.hold(ws, session_id)
    try:
        t_view = time.monotonic()
        view = await _session_io(get_view, db, session_id, load_started_head)
        if trace is not None:
            trace.add_stage("view_ms", time.monotonic() - t_view)
        t_read = time.monotonic()
        # Retain a single cursor hint per socket, never a page or its text.
        # Consume it once. Only a quick, contiguous scroll earns a larger page.
        previous = getattr(ws, "_history_page_hint", None)
        if previous is not None:
            ws._history_page_hint = None
        direction = _page_direction(cmd)
        if is_history_page:
            fast = bool(direction and previous and previous[0] > time.monotonic()
                        and previous[1:] == (session_id, view.revision, direction, cmd["history_" + direction]))
            turns, window = await _read_transcript_page(db, view, cmd, fast_continuation=fast)
        elif since is not None:
            _, window, turns = await _session_io(publisher.read_for_holder, db, session_id, view, resume.read_since, since)
        else:
            turns, window = await _session_io(publisher.read_for_holder, db, session_id, view, reader.first_read)
        if trace is not None:
            trace.add_stage("read_ms", time.monotonic() - t_read)
    except reader.CursorNotOnBranch as exc:
        raise OperationError("cursor_not_on_branch", scope="session", retryable=True) from exc
    except OperationError:
        raise
    except Exception as exc:
        raise _read_failed(session_id, exc) from exc
    if is_history_page:
        t_encode = time.monotonic()
        payload = json_codec.dumps_text({"type": "session_history_page", "data": {
            "id": session_id, "turns": turns, "window": window,
            "request_id": cmd.get("request_id"), "action": "load_session",
        }})
        if trace is not None:
            trace.add_stage("encode_ms", time.monotonic() - t_encode)
        t_send = time.monotonic()
        await ws.send_text(payload)
        if trace is not None:
            trace.add_stage("send_ms", time.monotonic() - t_send)
            trace.payload_bytes = len(payload.encode("utf-8"))
            trace.turns = len(turns)
            trace.rows = sum(len(t.get("rows") or ()) for t in turns if isinstance(t, dict))
        finished = time.monotonic()
        if (direction and window.get(direction) and trace is not None
                and (finished - trace.started) * 1000 < _SLOW_LOAD_MS):
            ws._history_page_hint = (finished + 2.0, session_id, window["revision"], direction, window[direction])
        end_parking()
        return
    # The publisher can advance the shared view after the page's lock is
    # released. Use the head captured with its rows, not that mutable view.
    head = window["head_id"]
    try:
        run_task, refresh_context_after_load = await _send_session_loaded(
            ws, _s, cmd, conv, session_id, {"turns": turns, "window": window}, head, view.spawned_branch, selection,
        )
    except _SelectionChanged:
        if _attempt:
            raise OperationError("session_read_failed", scope="session", retryable=True)
        return await _serve_transcript(ws, _s, cmd, conv, session_id, is_history_page,
                                       conv.get("head_id"), end_parking, _attempt=1)
    end_parking()
    # Defer full-branch in-memory mirroring until after the first-screen
    # snapshot has been sent and row parking released: neither first-screen
    # rendering nor immediate message submission depends on conv["messages"].
    await _after_session_loaded(
        ws, _s, session_id, run_task, refresh_context_after_load,
        mirror=(db, conv, head, load_started_head), head=head,
    )


def _flat_read_snapshot(db, view, byte_limit):
    from copy import deepcopy
    from openprogram.interfaces.server.transcript.flat_rows import flat_rows
    with view.lock:
        rows = flat_rows(db, view, byte_limit=byte_limit)
        return rows, view.head_id, deepcopy(view.spawned_branch)


async def _serve_flat_rows(ws, _s, cmd: dict, conv: dict, session_id, load_started_head, _attempt=0) -> None:
    """Answer a client that reads no turns: the branch as plain rows.

    A reply sink with ``flat_row_byte_limit`` (the HTTP command route) gets
    the newest rows that fit; sockets get the whole branch.
    """
    from openprogram.interfaces.server.transcript.turn_index import get_view
    from openprogram.runtime.context.session_database import default_db
    db = default_db()
    selection = await _session_io(_load_selection, db, session_id)
    try:
        view = await _session_io(get_view, db, session_id, load_started_head)
        rows, head, spawned_branch = await _session_io(_flat_read_snapshot, db, view, getattr(ws, "flat_row_byte_limit", None))
    except Exception as exc:
        raise _read_failed(session_id, exc) from exc
    await _mirror_branch(_s, db, conv, session_id, head, load_started_head)
    try:
        run_task, refresh_context_after_load = await _send_session_loaded(
            ws, _s, cmd, conv, session_id, {"messages": rows}, head, spawned_branch, selection,
        )
    except _SelectionChanged:
        from openprogram.interfaces.server.ws_errors import OperationError
        if _attempt:
            raise OperationError("session_read_failed", scope="session", retryable=True)
        return await _serve_flat_rows(ws, _s, cmd, conv, session_id, conv.get("head_id"), _attempt=1)
    await _after_session_loaded(ws, _s, session_id, run_task, refresh_context_after_load)


async def _send_session_not_found(ws, cmd: dict, session_id) -> None:
    """Tell the client the session does not exist."""
    # No such session: the client drops the row or tab it asked for
    # instead of showing an empty "New conversation" in its place.
    await ws.send_text(json.dumps({
        "type": "operation_error",
        "data": {
            "action": "load_session",
            "code": "session_not_found",
            "session_id": session_id,
            "request_id": cmd.get("request_id"),
        },
    }, default=str))


async def handle_load_session(ws, cmd: dict):
    """Hydrate a session: linear chain under HEAD + full DAG dump + running-task probe."""
    end_parking = _park_read(ws, cmd.get("session_id"))
    session_id = cmd.get("session_id")
    is_history_page = any(key in cmd for key in _HISTORY_PAGE_KEYS)
    protocol = int(getattr(ws, "_history_protocol", 0) or 0)
    trace = _LoadTrace(request_id=cmd.get("request_id"), protocol=protocol, page=is_history_page)
    token = _loading.set(session_id if isinstance(session_id, str) else None)
    trace_token = _active_trace.set(trace)
    obs_token = _lane_timing_observer.set(trace.on_lane_io)
    try:
        await _handle_load_session(ws, cmd, end_parking)
    except asyncio.CancelledError:
        trace.cancelled = True
        raise
    except Exception as exc:
        trace.error = type(exc).__name__
        raise
    finally:
        trace.emit()
        _lane_timing_observer.reset(obs_token)
        _active_trace.reset(trace_token)
        _loading.reset(token)
        end_parking()


def _park_read(ws, session_id):
    """Hold this session's row frames from before the read's first thread hop."""
    park = getattr(ws, "park_read", None)
    if getattr(ws, "_history_protocol", 0) != 3 or not callable(park) or not isinstance(session_id, str):
        return lambda: None
    return park(session_id)


async def _handle_load_session(ws, cmd: dict, end_parking) -> None:
    from openprogram.interfaces.server import server as _s
    trace = _active_trace.get()
    session_id = cmd.get("session_id")
    # A load does not mark the session as viewed: split panes and
    # background loads read sessions nobody is looking at. Only
    # ``mark_session_read`` records the focus that keeps a finishing turn
    # from leaving an unread dot.
    is_history_page = any(key in cmd for key in _HISTORY_PAGE_KEYS)
    if is_history_page:
        _check_page_request(cmd)
    is_protocol_3 = getattr(ws, "_history_protocol", 0) == 3
    t_hyd = time.monotonic()
    conv = await _find_or_hydrate_session(_s, session_id, hydrate_messages=not is_protocol_3)
    if trace is not None:
        trace.add_stage("hydrate_ms", time.monotonic() - t_hyd)
    if conv is None and is_history_page:
        from openprogram.interfaces.server.ws_errors import OperationError
        raise OperationError("invalid_request", scope="session", retryable=True)
    if not conv:
        await _send_session_not_found(ws, cmd, session_id)
        return
    if not is_history_page and not cmd.get("external_refresh"):
        # The follower starts after the first page. Never import all adapters
        # on the loading path or wait for a filesystem scan before replying.
        import sys

        follower = sys.modules.get("openprogram.state.store.session.external_import.live")
        if refresh := getattr(follower, "request_refresh", None):
            refresh(session_id)
    # A chat turn can advance this mirror while the bounded hydration
    # reads run in worker threads. Keep the load payload tied to the
    # captured request, but never let an older load overwrite a newer
    # in-memory head when it returns.
    load_started_head = conv.get("head_id")
    # Hydration is also a recovery boundary.  A worker restart marker can
    # be written during the handoff from a resolved wait to its next
    # continuation; canonical execution state must repair that projection
    # before messages are serialized for the client.
    try:
        from openprogram.runtime.execution.projections.dag import reconcile_session_projection
        if not is_history_page:
            t_rec = time.monotonic()
            await _session_io(
                reconcile_session_projection, session_id
            )
            if trace is not None:
                trace.add_stage("reconcile_ms", time.monotonic() - t_rec)
    except Exception as exc:
        _s._log(f"[load_session] canonical projection repair {session_id}: {exc}")
    if is_protocol_3:
        await _serve_transcript(ws, _s, cmd, conv, session_id, is_history_page, load_started_head, end_parking)
        return
    if is_history_page:
        # Pages are a protocol 3 read; other clients get the whole branch.
        from openprogram.interfaces.server.ws_errors import OperationError
        raise OperationError("invalid_request", scope="session")
    await _serve_flat_rows(ws, _s, cmd, conv, session_id, load_started_head)
