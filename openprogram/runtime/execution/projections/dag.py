"""Execution-DAG: reconstruction, live streaming, run-state repair.

Three concerns, all over the flat DAG that ``Agent method`` and
the runtime write into SessionDB as a ``/run`` executes:

  ``build_exec_dag()`` — turn a run's DAG subtree into the TNode dict
      the inline Execution DAG renders (``web/.../execution-dag.tsx``).
  ``live_progress()``  — context manager: while a run executes, read
      the DAG again whenever the conversation's nodes are written and push
      ``tree_update`` + ``branches_list`` envelopes so the UI fills in
      node by node instead of only after the run ends.
  ``reconcile_interrupted_runs()`` — on worker startup, flip nodes left
      frozen at ``status="running"`` (their executing process died) to
      ``error``, so the UI shows a failed run, not an eternal spinner.

This replaces the retired tree-Context event
pipeline (commit "cut over to DAG, drop tree-Context event pipeline").
That pipeline forwarded partial trees live; dropping it left a run
showing nothing but a spinner until completion. The live view reads
the DAG — the single source of truth — when a node write announces a
change, rather than re-introducing an event system for partial trees. Frames reach the clients through
:mod:`openprogram.runtime.interface_link`, or through ``on_event`` in an
agentic subprocess.
"""
from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from typing import Optional

from openprogram.state.store.session.nodes import WITHIN_CALL

from .. import hooks
import logging

_log = logging.getLogger(__name__)


def _without_control_subtrees(nodes: list) -> list:
    hidden_ids = {
        n.id for n in nodes
        if (n.metadata or {}).get("execution_control")
    }
    changed = True
    while changed:
        before = len(hidden_ids)
        hidden_ids.update(n.id for n in nodes if n.caller in hidden_ids)
        changed = len(hidden_ids) != before
    return [n for n in nodes if n.id not in hidden_ids]


# Tree reconstruction

def _kids_by_caller(nodes: list) -> dict[str, list]:
    """Each node's children, by the sub-call edge.

    What ran inside a call of the model (``nodes.WITHIN_CALL``) is stored
    under the model's node and shown under that call, once the call has a node.
    """
    calls = {
        (n.caller, n.metadata["tool_call_id"]): n.id
        for n in nodes if n.is_code() and (n.metadata or {}).get("tool_call_id")
    }
    kids: dict[str, list] = {}
    for n in nodes:
        if n.caller:
            within = (n.metadata or {}).get(WITHIN_CALL)
            kids.setdefault(calls.get((n.caller, within), n.caller), []).append(n)
    return kids


def _exec_tnode(n, kids: dict[str, list]) -> dict | None:
    """Turn one DAG node into the TNode dict the Execution DAG renders,
    recursing into its ``kids`` (children grouped by ``caller`` —
    the sub-call edge, which is what nesting means here).

    Shared by :func:`build_exec_dag` (locate by ``(name, caller)``)
    and :func:`build_exec_dag_by_id` (locate by the node's own id) so
    both produce byte-identical tree shapes.
    """
    meta = n.metadata or {}
    expose = str(meta.get("expose") or "full")
    # Older records can contain a hidden node even though current writers do
    # not create one. Suppress it at the projection boundary as a second
    # protection against exposing its name or lifecycle state.
    if expose == "hidden":
        return None
    status = meta.get("status") or "completed"
    tn: dict = {
        "path": n.id,
        "name": n.name or (n.role or "node"),
        "status": status,
        "expose": expose,
    }
    dur = meta.get("duration_seconds")
    if dur is not None:
        try:
            tn["duration_ms"] = int(float(dur) * 1000)
        except (TypeError, ValueError):
            pass
    if status == "error":
        tn["error"] = str(n.output or meta.get("error") or "")
    elif status == "interrupted":
        tn["error"] = str(meta.get("error") or n.output or "")
    if n.is_llm():
        # Runtime stores the prompt preview separately from system input.
        # Both tree summaries and details consume output; keep raw_reply for
        # older clients and preserve structured content with JSON encoding.
        tn["node_type"] = "exec"
        inp = n.input
        params = dict(inp) if isinstance(inp, dict) else {}
        content = meta.get("prompt_text")
        if content is None:
            content = (
                json.dumps(inp, default=str, ensure_ascii=False)
                if isinstance(inp, (list, dict)) else str(inp or "")
            )
        if content:
            params["_content"] = content
        tn["params"] = params
        out = n.output
        tn["output"] = (
            "" if out is None else out if isinstance(out, str)
            else json.dumps(out, default=str, ensure_ascii=False)
        )
        tn["raw_reply"] = tn["output"]
        # execution_stream.v1 preview (not authoritative final output).
        stream = meta.get("stream")
        if isinstance(stream, dict):
            tn["stream_revision"] = stream.get("revision")
            tn["stream_generation"] = stream.get("generation")
            tn["stream_phase"] = stream.get("phase")
            tn["stream_preview"] = stream.get("preview_text") or ""
            tn["stream_reasoning"] = stream.get("preview_reasoning") or ""
            snapshot = stream.get("snapshot")
            if isinstance(snapshot, dict):
                attempts = snapshot.get("attempts")
                if isinstance(attempts, list):
                    tn["stream_attempts"] = attempts
                tn["stream_snapshot"] = snapshot
            elif isinstance(stream.get("attempts"), list):
                # Older checkpoints only had attempt summaries. Keep them so
                # the UI can label the fallback rather than inventing blocks.
                tn["stream_attempts"] = stream.get("attempts")
            if (
                status == "running"
                and not (tn.get("output") or "").strip()
                and tn["stream_preview"]
            ):
                # Placeholder for clients that have not subscribed to
                # execution_stream yet — full fidelity still via reducer.
                tn["raw_reply"] = tn["stream_preview"]
        # Before execution_stream.v1, exec nodes persisted an ordered block
        # projection directly on metadata. Preserve it as a legacy fallback;
        # the frontend normalizes it into one attempt and keeps tool refs.
        if isinstance(meta.get("blocks"), list):
            tn["stream_blocks"] = meta["blocks"]
    else:
        if isinstance(n.input, dict):
            tn["params"] = {k: v for k, v in n.input.items()
                            if k not in ("runtime", "callback")}
        out = n.output
        tn["output"] = (out if isinstance(out, str)
                        else json.dumps(out, default=str,
                                        ensure_ascii=False))
    child_nodes = sorted(kids.get(n.id, []), key=lambda x: x.seq)
    if n.is_code():
        if expose == "io":
            child_nodes = []
        elif expose == "llm":
            child_nodes = [c for c in child_nodes if c.is_llm()]
    children = []
    for child in child_nodes:
        projected = _exec_tnode(child, kids)
        if projected is not None:
            children.append(projected)
    if children:
        tn["children"] = children
    return tn


def build_exec_dag_by_id(session_id: str,
                          root_node_id: str) -> Optional[dict]:
    """Reconstruct a single call's execution DAG, rooted at the node
    whose id is ``root_node_id`` (not by ``(name, predecessor)``).

    Used by the refresh-rebuild path: a manually-invoked
    Agent method persists as a top-level code node with
    ``caller="ROOT"``. Calling the same function twice in one session
    yields two such nodes — both ``ROOT``-anchored, so the name-based
    :func:`build_exec_dag` ("last match wins") would resolve both cards
    to the most recent invocation's subtree. Anchoring on the node's own
    id gives each card its own subtree. Returns None if the id is unknown.
    """
    try:
        from openprogram.runtime.context.session_database import default_db
        nodes_list = _without_control_subtrees(
            default_db().get_nodes(session_id),
        )
    except Exception:
        return None
    nodes = sorted(nodes_list, key=lambda n: n.seq)
    by_id = {n.id: n for n in nodes}
    root = by_id.get(root_node_id)
    if root is None:
        return None
    kids = _kids_by_caller(nodes)
    return _exec_tnode(root, kids)


def build_exec_dags_by_id(session_id: str, root_node_ids: list[str]) -> dict[str, dict]:
    """:func:`build_exec_dag_by_id` for several roots, over one pass of the session."""
    if not root_node_ids:
        return {}
    try:
        from openprogram.runtime.context.session_database import default_db
        nodes_list = _without_control_subtrees(default_db().get_nodes(session_id))
    except Exception:
        return {}
    nodes = sorted(nodes_list, key=lambda n: n.seq)
    by_id = {n.id: n for n in nodes}
    kids = _kids_by_caller(nodes)
    return {root: _exec_tnode(by_id[root], kids) for root in root_node_ids if root in by_id}


def build_exec_dag(session_id: str, func_name: str,
                    user_turn_id: str) -> Optional[dict]:
    """Reconstruct a run's execution DAG from its DAG nodes.

    Returns a TNode dict rooted at the ``func_name`` call this run
    triggered, with its nested function / LLM calls as children.

    Works both *after* a run (the top ``func_name`` node is persisted)
    and *mid-run*: the ``Agent method`` wrapper persists a node
    only on return, so while the top function is still looping its node
    does not exist yet — but its nested calls (``gui_step`` etc.) are
    already persisted, pointing at the top node's allocated-but-
    unwritten id. In that case a synthetic ``running`` root is returned.
    None if the run left no nodes at all.
    """
    try:
        from openprogram.runtime.context.session_database import default_db
        nodes_list = _without_control_subtrees(
            default_db().get_nodes(session_id),
        )
    except Exception:
        return None
    nodes = sorted(nodes_list, key=lambda n: n.seq)
    by_id = {n.id: n for n in nodes}
    kids = _kids_by_caller(nodes)

    # Root: the func_name code call this run's user turn triggered.
    # Last match wins so a re-run picks the most recent invocation.
    root = None
    for n in nodes:
        if n.is_code() and n.name == func_name and n.caller == user_turn_id:
            root = n

    if root is not None:
        return _exec_tnode(root, kids)

    # Mid-run: the top func_name node isn't persisted yet. Its direct
    # children already carry its allocated id in ``caller`` — so they
    # look like orphans (caller → an id not in the graph). Collect
    # them, but only ones created at/after this run's user turn, so
    # stale orphans from old deleted branches aren't swept in.
    turn = by_id.get(user_turn_id)
    floor = (turn.created_at or 0.0) if turn else 0.0
    orphan_children = [
        n for n in nodes
        if n.caller and n.caller not in by_id
        and not n.is_user()
        and (n.created_at or 0.0) >= floor
    ]
    if not orphan_children:
        return None
    children = []
    for child in sorted(orphan_children, key=lambda x: x.seq):
        projected = _exec_tnode(child, kids)
        if projected is not None:
            children.append(projected)
    return {
        "path": user_turn_id + "_run",
        "name": func_name,
        "status": "running",
        "children": children,
    }


# Live progress streaming

def _graph_push_val(n: dict, key: str):
    v = n.get(key)
    return "" if v is None else v


def _graph_push_signature(graph, head=None) -> str:
    """Cheap ``branches_list`` fingerprint.

    Matches the frontend ``graphInputSignature`` structural fields
    (paint-gate.ts). preview / content / output are omitted — glyphs
    don't read them, so a token-only change must not push the whole graph.
    """
    if not isinstance(graph, list) or not graph:
        return f"0|{head or ''}"
    tail = [n.get("id") for n in graph[-8:] if isinstance(n, dict)]
    rows = []
    for n in graph:
        if not isinstance(n, dict):
            continue
        covers = n.get("covers_ids")
        spawned = n.get("spawned_from")
        rows.append((
            _graph_push_val(n, "id"),
            _graph_push_val(n, "predecessor"),
            _graph_push_val(n, "role"),
            _graph_push_val(n, "display"),
            _graph_push_val(n, "status"),
            _graph_push_val(n, "function"),
            _graph_push_val(n, "caller"),
            _graph_push_val(n, "source"),
            _graph_push_val(n, "name"),
            "+".join(map(str, covers)) if isinstance(covers, (list, tuple)) else "",
            _graph_push_val(n, "created_at"),
            _graph_push_val(n, "_tier"),
            _graph_push_val(n, "_lane"),
            bool(n.get("_runNode")),
            bool(n.get("is_error")),
            bool(n.get("is_named")),
            _graph_push_val(n, "branch_name"),
            bool(n.get("superseded_summary")),
            _graph_push_val(n, "attach_ref"),
            _graph_push_val(n, "attach_label"),
            (spawned.get("label") or "") if isinstance(spawned, dict) else "",
            bool(n.get("spawn_remote")),
            _graph_push_val(n, "spawn_remote_session"),
            _graph_push_val(n, "spawn_remote_id"),
            bool(n.get("spawn_out")),
            _graph_push_val(n, "spawn_out_session"),
            _graph_push_val(n, "spawn_out_head"),
        ))
    return json.dumps(
        (len(graph), tail, rows, head or ""),
        default=str, separators=(",", ":"),
    )


#: The least time between two reads of a run's DAG once its first tree went
#: out; node writes within it go out together.
LIVE_MIN_GAP_SECONDS = 1.0
#: Before the first tree, writes within this long go out together.
LIVE_FIRST_GAP_SECONDS = 0.1
#: With no write announced, the DAG is read again only this often.
LIVE_RESYNC_SECONDS = 60.0

_watched_lock = threading.Lock()
_watched_sessions: dict[str, int] = {}


def _watch_session_files(session_id: str) -> Optional[list]:
    """In the Worker, announce writes another process (an Agent method
    run's forked child) makes to the conversation's logs; what this process
    writes is announced by the log itself. Returns what to unwatch."""
    from openprogram.host._platform import changes
    if not changes.file_events_available():
        return None
    try:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.session.files.session_log import (
            AGENT_LOG_DIRECTORY, MAIN_LOG, RECORDS_TOPIC,
        )
        pair = default_db()._open(session_id)  # noqa: SLF001
        if pair is None:
            return None
        root = pair[0].path
    except Exception:
        _log.debug("session logs of %s not watched", session_id, exc_info=True)
        return None
    with _watched_lock:
        count = _watched_sessions.get(session_id, 0)
        _watched_sessions[session_id] = count + 1
    if count == 0:
        changes.watch(root, RECORDS_TOPIC, names={MAIN_LOG}, key=lambda _p: session_id)
        changes.watch(root / AGENT_LOG_DIRECTORY, RECORDS_TOPIC, key=lambda _p: session_id)
    return [root, root / AGENT_LOG_DIRECTORY]


def _unwatch_session_files(session_id: str, paths: Optional[list]) -> None:
    if not paths:
        return
    from openprogram.host._platform import changes
    from openprogram.state.store.session.files.session_log import RECORDS_TOPIC
    with _watched_lock:
        count = _watched_sessions.get(session_id, 1) - 1
        if count > 0:
            _watched_sessions[session_id] = count
            return
        _watched_sessions.pop(session_id, None)
    for path in paths:
        changes.unwatch(path, RECORDS_TOPIC)


def _poll(session_id: str, msg_id: str, func_name: str,
          stop: threading.Event,
          on_event=None, wake: Optional[threading.Event] = None) -> None:
    """Push two live streams until ``stop`` is set: ``tree_update``
    (inline Execution DAG) and ``branches_list`` (right-rail History
    graph). The DAG is read once at the start and again when the
    conversation's nodes are written (``RECORDS_TOPIC``), at most every
    ``LIVE_MIN_GAP_SECONDS``. Both streams are signature-deduped. Nothing
    in either is read from the clock (a node's duration is stored when it
    ends), so no tick is needed to advance anything shown.

    ``on_event`` (optional) routes envelopes through a caller-provided
    callback instead of importing the worker's ``_broadcast_*``. This
    is what lets the Agent method subprocess push live progress
    to clients: the parent worker registers ``on_event`` to drain the
    subprocess's mp.Queue and re-broadcast, so the subprocess just
    drops envelopes onto the queue and the parent does the actual
    fanout. In-process callers (no subprocess) leave ``on_event`` None
    and we broadcast directly — same UX, no extra hop.
    """
    from openprogram.runtime import interface_link
    from openprogram.state.store.session.graph.branches import build_branches_payload

    state = {"last_tree": None, "last_graph": None, "shim": None}
    # streaming-resume: also patch the persisted placeholder reply with
    # the latest tree so a mid-run page refresh sees the in-progress
    # Execution DAG, not an empty ``paper_agent()`` shell. The reply
    # placeholder lives at ``msg_id + "_reply"`` (see websocket_actions/chat/turn.py).
    _placeholder_id = msg_id + "_reply"

    def _tick(force: bool) -> None:
        """One poll: build the DAG + branches and push whatever changed.

        ``force`` bypasses the signature dedup so the final flush always
        emits — the loop stops the instant the function returns, so the
        last in-loop tick usually predates the terminal node write that
        flips the run's root to ``completed``. Without a forced flush at
        ``__exit__`` the card never receives the completed tree and spins
        forever (Bug 6). With it, the SAME ``tree_update`` channel that
        filled the card live delivers the terminal tree, so the card
        flips to done in place — no second envelope, no duplicate row.
        """
        try:
            # On the final flush the terminal code node was just written
            # by the Agent method subprocess straight to git; the
            # parent worker's cached SessionMemoryIndex hasn't observed
            # it, so a plain build would re-read the stale running tree.
            # Drop the cache first so the forced flush reflects the
            # on-disk completed state.
            if force:
                try:
                    from openprogram.runtime.context.session_database import default_db
                    default_db().invalidate_cache(session_id)
                except Exception:
                    # Build anyway; the tree may still show the stale running state.
                    _log.warning("session cache not invalidated for %s", session_id, exc_info=True)
            tree = build_exec_dag(session_id, func_name, msg_id)
            if tree is not None:
                sig = json.dumps(tree, default=str, sort_keys=True)
                if force or sig != state["last_tree"]:
                    state["last_tree"] = sig
                    # Standalone function calls have no assistant caller.
                    # Address their existing code node instead of sending an
                    # empty message id that the transcript reducer discards.
                    frame_msg_id = msg_id or tree["path"]
                    if on_event is not None:
                        try:
                            on_event({
                                "type": "chat_response",
                                "data": {
                                    "type": "tree_update",
                                    "session_id": session_id,
                                    "msg_id": frame_msg_id,
                                    "tree": tree,
                                    "function": func_name,
                                },
                            })
                        except Exception:
                            # Caller-supplied callback: a failing consumer must not stop the poller.
                            _log.warning("tree update not delivered for session %s", session_id, exc_info=True)
                    else:
                        interface_link.broadcast_chat_response(session_id, frame_msg_id, {
                            "type": "tree_update",
                            "tree": tree,
                            "function": func_name,
                        })
                    # Throttled persist: write the latest tree onto the
                    # placeholder so a refresh-after-crash also recovers
                    # the partial view. Cheap — the index is in memory,
                    # write touches one JSON file + git add (commit
                    # happens at turn end). On the forced final flush the
                    # tree's root already carries ``status=completed``,
                    # so a refresh after the run also shows it done.
                    try:
                        if state["shim"] is None:
                            from openprogram.state.store import SessionNodeWriter
                            from openprogram.runtime.context.session_database import default_db
                            state["shim"] = SessionNodeWriter(
                                default_db(), session_id)
                        _root_status = (tree.get("status")
                                        if isinstance(tree, dict) else None)
                        state["shim"].update(
                            _placeholder_id,
                            metadata={
                                "status": _root_status or "running",
                                "context_tree": tree,
                                "last_update_at": time.time(),
                            },
                        )
                    except Exception:
                        # The live push already went out; only refresh recovery is affected.
                        _log.warning("tree not persisted on placeholder %s", _placeholder_id, exc_info=True)
        except Exception:
            # Poller thread: the next tick retries.
            _log.warning("execution tree push failed for session %s", session_id, exc_info=True)
        try:
            payload = build_branches_payload(session_id)
            gsig = _graph_push_signature(
                payload.get("graph"), payload.get("active"))
            if force or gsig != state["last_graph"]:
                state["last_graph"] = gsig
                if on_event is not None:
                    try:
                        on_event({"type": "branches_list", "data": payload})
                    except Exception:
                        # Caller-supplied callback: a failing consumer must not stop the poller.
                        _log.warning("branches list not delivered for session %s", session_id, exc_info=True)
                else:
                    interface_link.broadcast({"type": "branches_list", "data": payload})
        except Exception:
            # Poller thread: the next tick retries.
            _log.warning("branches push failed for session %s", session_id, exc_info=True)

    from openprogram.host._platform import changes
    from openprogram.state.store.session.files.session_log import RECORDS_TOPIC

    wake = wake if wake is not None else threading.Event()
    me = threading.current_thread()

    def on_records(keys: tuple[str, ...]) -> None:
        # Not for this loop's own write of the tree onto the placeholder.
        if threading.current_thread() is not me and (not keys or session_id in keys):
            wake.set()

    unsubscribe = changes.subscribe(RECORDS_TOPIC, on_records)
    watched = _watch_session_files(session_id)
    try:
        wake.clear()
        _tick(force=False)
        last = time.monotonic()
        while not stop.is_set():
            wake.wait(LIVE_RESYNC_SECONDS)
            if stop.is_set():
                break
            gap = LIVE_MIN_GAP_SECONDS if state["last_tree"] is not None else LIVE_FIRST_GAP_SECONDS
            if stop.wait(max(0.0, gap - (time.monotonic() - last))):
                break
            wake.clear()
            _tick(force=False)
            last = time.monotonic()
    finally:
        unsubscribe()
        _unwatch_session_files(session_id, watched)
    # Final flush after stop: emit the terminal tree (root flipped to
    # completed) through the same channel so the card finalizes.
    _tick(force=True)


@contextmanager
def live_progress(session_id: str, msg_id: str, func_name: str, on_event=None):
    """Stream a run's progress to the UI for the duration of the block.

    Usage::

        with live_progress(session_id, msg_id, func_name):
            result = loaded_func(**call_kwargs)

    A daemon thread starts on enter and stops on exit (success or
    exception); it reads the DAG when the conversation's nodes are
    written, so a long ``Agent method`` run shows its Execution DAG +
    History graph filling in live.
    """
    stop = threading.Event()
    wake = threading.Event()
    thread = threading.Thread(
        target=_poll, args=(session_id, msg_id, func_name, stop, on_event, wake),
        daemon=True, name=f"live-progress-{session_id}")
    thread.start()
    try:
        yield
    finally:
        stop.set()
        wake.set()
        # Wait (bounded) for the poller's forced final flush to emit the
        # terminal tree before we return. In the Agent method
        # subprocess the process exits right after this block; without
        # the join the daemon poller is killed mid-flush and the
        # completed tree never reaches the queue, so the card stays
        # running (Bug 6). The flush is one DAG build + one envelope —
        # fast — but cap the wait so a wedged build can't hang turn end.
        thread.join(timeout=5.0)


# Interrupted-run repair

_RESTART_ERROR = "Worker restarted before this turn finished"
_RESTART_OUTPUT = "[interrupted] worker restarted mid-turn"
_ACTIVE_CANONICAL_STATUSES = {
    "queued", "running", "pausing", "paused", "cancelling",
    "reconciliation_required",
}
_CURRENT_CANONICAL_STATUSES = {
    "queued", "running", "pausing", "cancelling",
}


def _canonical_anchors(executions, session_id: str) -> dict[str, object]:
    """Map persisted assistant anchors to their newest canonical execution."""
    anchors: dict[str, object] = {}
    try:
        records = executions.list_for_session(session_id)
        records = sorted(
            records,
            key=lambda item: (item.updated_at, item.created_at, item.status_version),
            reverse=True,
        )
        for execution in records:
            source = executions.get_execution_input(execution.execution_id)
            assistant_id = source.assistant_message_id if source else None
            if execution.parent_execution_id:
                parent = executions.get_execution_input(execution.parent_execution_id)
                if parent is not None and parent.assistant_message_id == assistant_id:
                    continue
            if assistant_id and assistant_id not in anchors:
                anchors[assistant_id] = execution
    except Exception:
        return {}
    return anchors


def _failure_still_owed(executions, execution) -> bool:
    """A failure ``event_effects.settle_ending`` is about to write with its
    cause; closing the row here first would leave the cause out."""
    return (execution.status.value == "failed"
            and executions.ending_owed(execution.execution_id) is not None)


def _repair_canonical_node(node, execution, shim) -> bool:
    """Project canonical lifecycle state over an obsolete restart marker."""
    from ..event_effects import OPEN_ROW_STATUSES, row_status_of_ended

    canonical = getattr(getattr(execution, "status", None), "value", None)
    meta = node.metadata or {}
    synthetic_error = meta.get("error") == _RESTART_ERROR
    synthetic_output = node.output == _RESTART_OUTPUT
    synthetic_marker = synthetic_error or synthetic_output
    target = {
        "queued": "running",
        "running": "running",
        "pausing": "running",
        "paused": "paused",
        "cancelling": "cancelling",
    }.get(canonical) or row_status_of_ended(canonical)
    if target is None or target == "interrupted":
        # A real canonical interruption remains an interruption. It does not
        # authorize deleting the evidence written by the interruption path.
        return False
    if canonical in _ACTIVE_CANONICAL_STATUSES:
        if meta.get("status") == "interrupted" and not synthetic_marker:
            return False
        if meta.get("status") in {"completed", "error", "cancelled"}:
            return False
    elif not synthetic_marker and meta.get("status") not in OPEN_ROW_STATUSES:
        # Preserve real terminal results; an ended execution's unfinished
        # node still needs its final status even without a restart marker.
        return False
    patch = {}
    if meta.get("status") != target:
        patch["status"] = target
    reason = getattr(execution, "reason_code", None)
    if synthetic_error:
        patch.update(error=None, error_type=None, interrupted_at=None)
    elif target == "error" and "status" in patch and not meta.get("error"):
        patch["error"] = reason
    if target == "paused" and isinstance(reason, str) and reason and meta.get("pause_reason") != reason:
        patch["pause_reason"] = reason
    elif target != "paused" and meta.get("pause_reason"):
        patch["pause_reason"] = None
    if not patch and not synthetic_output:
        return False
    fields = {"metadata": patch} if patch else {}
    if synthetic_output:
        fields["output"] = ""
    try:
        shim.update(node.id, **fields)
    except Exception:
        return False
    return True


def _close_stale_attach(node, session_id: str, shim) -> bool:
    """Close a running attach row whose job can no longer end it."""
    meta = node.metadata or {}
    attach = meta.get("attach")
    if (meta.get("function") != "attach" or not isinstance(attach, dict)
            or attach.get("status") not in {"pending", "queued", "running"}):
        return False
    job_id = attach.get("job_id")
    records = hooks.job_records()
    job = records.load(attach.get("session_id") or session_id, job_id) if job_id else None
    if job is not None and not records.is_terminal(job):
        return False
    status = job.status.value if job is not None else "errored"
    closed = {**attach, "status": status}
    if job is not None and job.head_id:
        closed["head_id"] = job.head_id
    fields = {"metadata": {"attach": closed, "is_error": status != "completed"}}
    if node.output == "(running)":
        fields["output"] = (job.result_text or job.error if job is not None else None) or _RESTART_OUTPUT
    try:
        shim.update(node.id, **fields)
    except Exception:
        return False
    return True


def reconcile_session_projection(session_id: str) -> int:
    """Repair one session's stale restart projection during hydration."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.execution import default_store as execution_store
    from openprogram.state.store import SessionNodeWriter

    executions = execution_store()
    if not _canonical_anchors(executions, session_id):
        return 0
    store = default_db()
    with hooks.session_goals().owner(store, session_id) as acquired:
        if not acquired:
            return 0
        anchors = _canonical_anchors(executions, session_id)
        if not anchors:
            return 0
        shim = SessionNodeWriter(store, session_id)
        fixed = 0
        if hasattr(store, "get_node"):
            for anchor_id, execution in anchors.items():
                node = store.get_node(session_id, anchor_id)
                if node is not None and not _failure_still_owed(executions, execution):
                    fixed += int(_repair_canonical_node(node, execution, shim))
        else:
            for node in store.get_nodes(session_id):
                execution = anchors.get(node.id)
                if execution is not None and not _failure_still_owed(executions, execution):
                    fixed += int(_repair_canonical_node(node, execution, shim))
        canonical_paused = any(
            getattr(getattr(item, "status", None), "value", None)
            in {"paused", "reconciliation_required"}
            for item in anchors.values()
        ) and not any(
            getattr(getattr(item, "status", None), "value", None)
            in _CURRENT_CANONICAL_STATUSES
            for item in anchors.values()
        )
        session = store.get_session(session_id) or {}
        if canonical_paused and session.get("status") in {
            "running", "cancelling", "interrupted",
        }:
            store.update_session(session_id, status="idle")
            fixed += 1
        return fixed

#: Where a finished restart pass records when it began and which sessions it
#: left with something open, beside the store's other index files.
_RECONCILED_FILE = ".restart-reconciled.json"
#: A log written this close before a pass began counts as written after it.
_RECONCILED_MARGIN_SECS = 5.0


def _last_reconciled(store) -> tuple[float, set[str]]:
    try:
        data = json.loads((store.root_path / _RECONCILED_FILE).read_text(encoding="utf-8"))
        return float(data["started"]), set(data.get("open") or [])
    except (OSError, ValueError, KeyError, TypeError):
        return 0.0, set()


def _record_reconciled(store, started: float, still_open: set[str]) -> None:
    from openprogram.state.store.session.files.atomic_file import atomic_write_text

    try:
        atomic_write_text(store.root_path / _RECONCILED_FILE,
                          json.dumps({"started": started, "open": sorted(still_open)}))
    except OSError:
        # Without the record the next start reads every session, as before.
        _log.warning("restart reconciliation was not recorded", exc_info=True)


def _written_since(store, session_id: str, moment: float) -> bool:
    """Whether any log of the session was written after ``moment``."""
    import os
    from openprogram.host._platform.filesystem import filesystem_path
    from openprogram.state.store.session.files.session_state_file import _log_files

    try:
        logs = _log_files(store._session_dir(session_id))  # noqa: SLF001
    except Exception:
        return True
    for log in logs:
        try:
            if os.stat(filesystem_path(log)).st_mtime >= moment:
                return True
        except OSError:
            continue
    return False


def _is_imported_node(meta: dict) -> bool:
    """Whether a node belongs to a mirrored external-app turn rather than a Worker run."""
    return bool(meta.get("source") == "import" or meta.get("imported_from"))


def _has_open_work(nodes) -> bool:
    """Whether a session's nodes still show a run or an attached job in progress."""
    for node in nodes:
        meta = node.metadata or {}
        if not _is_imported_node(meta) and meta.get("status") in {"running", "cancelling"}:
            return True
        attach = meta.get("attach")
        if (meta.get("function") == "attach" and isinstance(attach, dict)
                and attach.get("status") in {"pending", "queued", "running"}):
            return True
    return False


def reconcile_interrupted_runs(*, left_before: float | None = None) -> int:
    """Finish durable cancellations and mark abandoned runs interrupted.

    Two writers stamp ``status="running"``:
      * ``Agent method`` on entry (FunctionCall sub-call nodes),
        flipping to ``success`` / ``error`` in its ``finally``.
      * The chat dispatcher on assistant placeholder insert (step 3b),
        flipping to ``completed`` / ``error`` / ``cancelled`` at turn
        end.
    If the worker process dies before either path's terminal flip runs
    (SIGKILL, crash, restart), the node is frozen at ``running`` and
    the UI spins forever waiting on a terminal event nobody will fire.

    Call once on worker startup: what was opened before this worker came up
    (``left_before``, its start) and still reads ``running`` is a zombie from
    a dead process. The pass runs beside the turns that go on meanwhile, so
    what was opened or taken up again since is left alone. We tag
    these as ``interrupted`` rather than ``error`` so the UI can
    distinguish "the model / network blew up" (red) from "the worker
    got restarted mid-turn" (amber). We also stuff a short marker
    into ``output`` so an otherwise-empty assistant bubble doesn't
    render as a silent ghost — the user sees explicitly what
    happened.

    Returns the count fixed.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store import SessionNodeWriter

    store = default_db()
    session_goals = hooks.session_goals()
    fixed = 0
    # Walk every session's nodes; the in-memory index already knows
    # them. For any node whose metadata.status == "running", flip to
    # "interrupted" via SessionNodeWriter.update which rewrites the
    # on-disk JSON.
    # A session is read whole to look at its nodes, so only those that can
    # hold something a dead worker left are read: the ones whose logs were
    # written since the last finished pass began (every node, run row and
    # goal state is a line of them), the ones that pass left with work open,
    # and the ones whose row says running. Reading all of them took a Worker
    # to 700 MB in its first seconds. Each one read is let go again.
    started = time.time()
    last_started, left_open = _last_reconciled(store)
    try:
        from openprogram.runtime.execution import default_store as _executions
        left_open |= set(_executions().tables.log.active_sessions())
    except Exception:
        # The marker list is one of several reasons to read a session.
        _log.debug("unfinished-session markers were not read", exc_info=True)
    since = last_started - _RECONCILED_MARGIN_SECS
    still_open: set[str] = set()
    for sess in store.list_sessions(limit=10**9, include_archived=True):
        sid = sess["id"]
        if (last_started and sid not in left_open
                and (sess.get("status") or "") not in {"running", "cancelling"}
                and not _written_since(store, sid, since)):
            continue
        with store.passing_through(sid), session_goals.owner(store, sid) as acquired:
            if not acquired:
                still_open.add(sid)
                continue
            shim = SessionNodeWriter(store, sid)
            # A durable approval has ended its process intentionally. Restart
            # must not turn its resumable assistant node into an interruption.
            from openprogram.runtime.execution import default_store as execution_store
            from openprogram.runtime.execution.waits import DurableWaitStore
            executions = execution_store()
            canonical_anchors = _canonical_anchors(executions, sid)
            waiting_nodes = set()
            for wait in DurableWaitStore(executions).list_open(session_id=sid):
                source = executions.get_execution_input(wait.execution_id)
                if source and source.assistant_message_id:
                    waiting_nodes.add(source.assistant_message_id)
            session_fixed_before = fixed
            session_mutated = False
            nodes = store.get_nodes(sid)
            for node in nodes:
                meta = node.metadata or {}
                status = meta.get("status")
                try:
                    fixed += int(_close_stale_attach(node, sid, shim))
                except Exception:
                    # The job store could not answer; the next start retries.
                    _log.warning("attach row %s not reconciled", node.id, exc_info=True)
                canonical = canonical_anchors.get(node.id)
                if canonical is not None:
                    if _failure_still_owed(executions, canonical):
                        continue
                    repaired = _repair_canonical_node(node, canonical, shim)
                    fixed += int(repaired)
                    canonical_status = getattr(
                        getattr(canonical, "status", None), "value", None,
                    )
                    if canonical_status in _ACTIVE_CANONICAL_STATUSES:
                        continue
                    if repaired and canonical_status in {
                        "completed", "failed", "cancelled",
                    }:
                        continue
                if node.id in waiting_nodes:
                    continue
                if status not in {"running", "cancelling"}:
                    continue
                if _is_imported_node(meta):
                    continue
                if left_before is not None and (meta.get("resumed_at") or node.created_at or 0) >= left_before:
                    continue
                if status == "cancelling":
                    try:
                        from ..run_control.owners import owner_is_alive, resume_cancel
                        if owner_is_alive(node.id):
                            resume_cancel(node.id)
                            session_mutated = True
                            continue
                    except Exception:
                        # Without a live owner check the node is reconciled as cancelled.
                        _log.warning("owner check failed for cancelling node %s", node.id, exc_info=True)
                    new_meta = dict(meta)
                    new_meta["status"] = "cancelled"
                    new_meta.setdefault("finished_at", time.time())
                    output = node.output
                    try:
                        shim.update(node.id, output=output, metadata=new_meta)
                        fixed += 1
                    except Exception:
                        continue
                    continue
                new_meta = dict(meta)
                new_meta["status"] = "interrupted"
                new_meta.setdefault("error", _RESTART_ERROR)
                new_meta["interrupted_at"] = time.time()
                output = node.output
                if not output:
                    output = _RESTART_OUTPUT
                try:
                    shim.update(node.id, output=output, metadata=new_meta)
                    fixed += 1
                except Exception:
                    continue
            # The SESSION ROW carries its own status, stamped "running" by
            # the dispatcher (dispatcher/__init__.py step 3b) and cleared at
            # turn end. A killed worker never runs that clear, so the row
            # stays "running" forever and session_loaded.data.status pins
            # the chat container at data-run-active="true" — the composer
            # stays locked with no way back short of editing state on disk.
            # Reset it independently of the node loop: a worker killed
            # between the status write and the placeholder insert leaves a
            # running ROW with no running NODE.
            # Session work that cannot continue in a new worker (a Workflow
            # Goal whose lease belonged to the previous one) gets an explicit
            # recoverable pause from its engine. The session owner lock above
            # excludes a live sibling controller throughout reconciliation,
            # including node/row writes.
            try:
                fixed += int(session_goals.pause_for_restart(store, sid))
            except Exception:
                # Reconciliation of the remaining rows continues.
                _log.warning("session goals not paused for restart in %s", sid, exc_info=True)
            session_status = sess.get("status") or ""
            canonical_active = any(
                getattr(getattr(item, "status", None), "value", None)
                in _ACTIVE_CANONICAL_STATUSES
                for item in canonical_anchors.values()
            )
            canonical_paused = any(
                getattr(getattr(item, "status", None), "value", None)
                in {"paused", "reconciliation_required"}
                for item in canonical_anchors.values()
            ) and not any(
                getattr(getattr(item, "status", None), "value", None)
                in _CURRENT_CANONICAL_STATUSES
                for item in canonical_anchors.values()
            )
            if canonical_paused and session_status in {
                "running", "cancelling", "interrupted",
            }:
                # The legacy session row has no paused state.  Keep it out of
                # the running spinner while the canonical wait projection is
                # paused and the system-access card is authoritative.
                try:
                    store.update_session(sid, status="idle")
                    fixed += 1
                except Exception:
                    # Reconciliation continues; the row is retried on the next start.
                    _log.warning("session %s status not reset to idle", sid, exc_info=True)
            elif session_status in {"running", "cancelling"} and not canonical_active:
                try:
                    store.update_session(
                        sid,
                        status=(
                            "cancelled"
                            if session_status == "cancelling"
                            else "interrupted"
                        ),
                    )
                    fixed += 1
                except Exception:
                    # Reconciliation continues; the row is retried on the next start.
                    _log.warning("session %s running status not cleared", sid, exc_info=True)
            try:
                final_nodes = (
                    store.get_nodes(sid)
                    if (fixed != session_fixed_before or session_mutated)
                    else nodes
                )
                if canonical_active or waiting_nodes or _has_open_work(final_nodes):
                    still_open.add(sid)
            except Exception:
                still_open.add(sid)
    _record_reconciled(store, started, still_open)
    return fixed


# Session-level DAG (dag/overview.md step 8)

def build_session_dag(session_id: str) -> Optional[dict]:
    """Build a TNode tree of the entire session's session DAG.

    ROOT
      ├─ user  "hello"
      ├─ llm   "hi, let me search"
      │   └─ code  search(...)
      ├─ user  "thanks"
      └─ llm   "you're welcome"

    Returns a ROOT TNode with user/llm/code nodes as children.
    Tool calls (code nodes whose ``caller`` points at an llm node)
    are nested under their parent llm node.
    """
    try:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
        nodes_list = db.get_nodes(session_id)
    except Exception:
        return None
    if not nodes_list:
        return None

    nodes = sorted(nodes_list, key=lambda n: n.seq)
    by_id = {n.id: n for n in nodes}

    def _to_tnode(n) -> dict:
        meta = n.metadata or {}
        status = meta.get("status") or "completed"
        tn: dict = {
            "path": n.id,
            "name": n.name or n.role or "node",
            "status": status,
            "node_type": n.role,
        }
        if n.is_user():
            tn["output"] = str(n.output or "")[:200]
        elif n.is_llm():
            tn["output"] = str(n.output or "")[:200]
            usage = meta.get("usage")
            if usage:
                tn["usage"] = usage
        elif n.is_code():
            if isinstance(n.input, dict):
                tn["params"] = {k: v for k, v in n.input.items()
                                if k not in ("runtime", "callback")}
            out = n.output
            tn["output"] = (out if isinstance(out, str)
                            else json.dumps(out, default=str,
                                            ensure_ascii=False)
                            if out is not None else "")[:200]
        dur = meta.get("duration_seconds")
        if dur is not None:
            try:
                tn["duration_ms"] = int(float(dur) * 1000)
            except (TypeError, ValueError):
                pass
        st = meta.get("started_at")
        if st:
            tn["start_time"] = st
        et = meta.get("completed_at") or meta.get("ended_at")
        if et:
            tn["end_time"] = et
        if status == "error":
            tn["error"] = str(n.output or meta.get("error") or "")[:300]
        return tn

    # Group code nodes under their parent llm node
    code_by_caller: dict[str, list] = {}
    for n in nodes:
        if n.is_code() and n.caller and n.caller in by_id:
            code_by_caller.setdefault(n.caller, []).append(n)

    children = []
    for n in nodes:
        if n.is_code() and n.caller and n.caller in by_id:
            continue  # nested under parent
        tn = _to_tnode(n)
        sub = code_by_caller.get(n.id, [])
        if sub:
            tn["children"] = [_to_tnode(c) for c in
                              sorted(sub, key=lambda x: x.seq)]
        children.append(tn)

    return {
        "path": "ROOT",
        "name": session_id,
        "status": "completed",
        "node_type": "root",
        "children": children,
    }
