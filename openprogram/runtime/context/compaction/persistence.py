"""Persister — write compaction results back to SessionDB as DAG nodes.

OpenProgram's distinguishing feature vs the reference platforms: a
compaction is a real *commit* in the message DAG. The summary is an
ordinary ``role=llm`` node that stands in for the range it replaces::

    parent ─┬─ covered[0] ── ... ── covered[-1] ── kept_tail ── HEAD
            └─ summary_node   (metadata.covers_ids = covered ids)

The summary node's ``predecessor`` is the predecessor of the FIRST node
it covers, so it sits exactly where the covered segment began.
``metadata.covers_ids`` records the exact chain nodes it replaces — ids,
not a seq interval, because seqs of sibling branches interleave
(context/compaction.md §2). ``render_context`` substitutes the segment
with the summary on any chain that contains it (§3); the graph folds the
same ids behind the capsule (dag/rendering.md §9).

Nothing is cloned, nothing is deleted, and HEAD does not move: the
append rule only advances head on chain extension, and a summary is a
mid-chain splice. The pre-compaction view stays reachable by ignoring
the summary.

This module owns just the DB-write side of that contract. Decisions
about *when* to compact and *what* the summary text contains live in
the engine and summarizer respectively.
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import Any, Optional

from openprogram.state.store.session.reading.parts import fact_of

_log = logging.getLogger(__name__)

# Summary nodes are llm-role nodes (a model wrote them) and carry this name
# so renderers/UI can recognise them without an id prefix sniff.
SUMMARY_NODE_NAME = "context/summary"

# What a summary's text starts with. One written as user input
# (``render_role: "user"``) says what it is to the model reading it, as
# Codex and Pi do; an older one, rendered as the assistant's, kept the bracket.
SUMMARY_PREFIX = "The earlier part of this conversation was compacted into this summary:\n"
LEGACY_SUMMARY_PREFIX = "[Previous conversation summary]\n"


def summary_content(summary_text: str, render_role: str | None) -> str:
    """The stored text of a summary node rendered as ``render_role``."""
    prefix = SUMMARY_PREFIX if render_role == "user" else LEGACY_SUMMARY_PREFIX
    return prefix + summary_text


def covered_chain_ids(covered: list[dict]) -> list[str]:
    """The chain-node ids a new summary replaces, expressed in real turns.

    ``covered`` is the head slice of the RENDERED history
    (context/compaction.md §4): when the session was compacted before,
    its first element is the previous summary. Coverage is always stated
    over the underlying conversation, so a covered summary contributes
    its own ``covers_ids`` — the new segment extends the old one — and
    is itself never named (the newer summary takes its place).
    """
    out: list[str] = []
    for m in covered:
        if not isinstance(m, dict):
            continue
        mid = m.get("id")
        if not mid:
            continue
        # A history message made from a node can keep its facts in ``metadata``.
        nested = m.get("metadata")
        prev = fact_of(m, "covers_ids") or (nested.get("covers_ids") if isinstance(nested, dict) else None)
        if isinstance(prev, (list, tuple)) and prev:
            out.extend(str(x) for x in prev if str(x) not in out)
        elif str(mid) not in out:
            out.append(str(mid))
    return out


def rendered_history(db, session_id: str,
                     head_id: str | None = None) -> list[dict]:
    """The message-dict view of what the model reads on the active
    branch (or the branch ending at ``head_id``): the summary in effect
    first (when its segment applies), then the kept turns
    (context/compaction.md §4 step 1).

    Which summary is in effect is ``active_summary_for_chain``, the
    same rule ``render_context`` applies, so this view and the rendered
    request never disagree about it.

    This is what compaction must consume as its input. Feeding the raw
    ``get_branch`` walk re-summarises turns the previous summary
    already ate and produces a second summary with duplicate coverage.
    """
    return db.history_in_effect(session_id, head_id)


class Persister:
    """Writes summary nodes to SessionDB."""

    def insert_summary_node(self,
                            session_id: str,
                            *,
                            summary_text: str,
                            cut_idx: int,
                            history: list[dict],
                            facts: Optional[dict] = None,
                            context_window: int = 0,
                            restored_state: str = "",
                            restored_files: Optional[dict] = None,
                            db: Any = None,
                            ) -> Optional[str]:
        """Insert the summary node covering ``history[:cut_idx]``.
        Returns the new summary id (or None on failure).

        ``facts`` are what the compaction knows when it writes: its trigger,
        model, occupancy before and after, covered count and time. They go
        into the node in the same write, so the node is complete the
        moment it exists. So do the deferred tools the covered turns had
        loaded (``carried_tools.carried_tool_names``), cut to what fits
        ``context_window``.

        The summary takes the predecessor of ``history[0]`` (the first
        covered node) and records ``metadata.covers_ids``. The kept tail
        is left completely untouched — its rows keep their ids, their
        predecessors and their timestamps — and HEAD stays where it is:
        the append rule ignores mid-chain splices.

        Crash safety: the summary insert is one write. Before it the
        previous view stands; after it the node carries everything its row
        and the transcript marker show.
        """
        if not summary_text or cut_idx <= 0 or cut_idx >= len(history):
            return None

        if db is None:
            from openprogram.runtime.context import session_database
            db = session_database.turn_store(session_id)

        covered = history[:cut_idx]
        first = covered[0]
        covers_ids = covered_chain_ids(covered)
        if not covers_ids:
            return None

        from openprogram.runtime.context.compaction.carried_tools import (
            CARRIED_TOOL_NAMES, CARRIED_TOOL_RECORDS, carried_tool_names, first_records,
        )
        try:
            calls = db.graph(session_id).below(covers_ids)
            carried = carried_tool_names(calls, covers_ids, context_window)
            records = first_records(calls, carried)
        except Exception:
            _log.warning("could not read the tools the covered turns loaded", exc_info=True)
            carried, records = [], {}

        summary_id = "summary_" + uuid.uuid4().hex[:10]
        # Order the summary immediately before the first node it covers
        # so chronological reads place the recap where the range began.
        first_ts = float(first.get("timestamp") or time.time())

        summary_row = {
            "id": summary_id,
            "role": "llm",
            # _msg_to_node's llm branch reads Call.name off ``token_model``.
            "token_model": SUMMARY_NODE_NAME,
            "content": summary_content(summary_text, (facts or {}).get("render_role")),
            # Splice in at the position of the range being replaced.
            "predecessor": first.get("predecessor") or None,
            "timestamp": first_ts - 1e-6,
            "type": "compactionSummary",
            "source": "compaction",
            "extra": {
                **(facts or {}),
                "compaction": True,
                "covers_ids": covers_ids,
                CARRIED_TOOL_NAMES: carried,
                **({CARRIED_TOOL_RECORDS: records} if records else {}),
                "predecessor": first.get("predecessor") or None,
                **({"restored_state": restored_state} if restored_state else {}),
                **({"restored_files": restored_files} if restored_files else {}),
            },
        }

        from openprogram.state.memory.policy import node_policy, from_snapshot, restrict_history
        policies = [node_policy(row) for row in covered if node_policy(row)]
        if policies:
            summary_row["memory_policy"] = restrict_history(from_snapshot(policies[-1]), covered).snapshot()
        # HEAD stays, so the count stored for it would pass for the shorter
        # context's. Dropped first: ending between the two only costs a count.
        from openprogram.runtime.context.token_accounting import context_record
        context_record.forget(session_id, db=db)
        try:
            db.append_message(session_id, summary_row)
        except Exception:
            return None
        return summary_id

    def insert_epoch_node(
        self,
        session_id: str,
        *,
        payload: Any,
        cut_idx: int | None = None,
        history: list[dict] | None = None,
        covers_ids: list[str] | None = None,
        predecessor: str | None = None,
        first_timestamp: float | None = None,
        facts: Optional[dict] = None,
        context_window: int = 0,
        restored_state: str = "",
        restored_files: Optional[dict] = None,
        memory_readable: Optional[bool] = None,
        db: Any = None,
    ) -> Optional[str]:
        """Insert a ``schema_version=2`` CLM-Epoch summary node into SessionDB.

        Writes an append-only ``kind='summary'``, ``name='context/summary'``
        node with contiguous ``first..last`` and ``covers_ids`` so
        ``Conversation.summary_on()``, ``active_summary_for_chain()``, rewind
        fallback, and multi-branch isolation work seamlessly alongside legacy
        v1 summaries.

        Callers may specify either ``(history, cut_idx)`` (identical to
        :meth:`insert_summary_node`) or explicit ``covers_ids`` (with optional
        ``predecessor`` / ``first_timestamp`` for intra-turn epoch commits).
        """
        from openprogram.runtime.context.compaction.epoch import (
            EpochPayload,
            effective_epoch_memory_policy,
            render_epoch_v2,
            strip_memory_context,
        )

        if db is None:
            from openprogram.runtime.context import session_database
            db = session_database.turn_store(session_id)

        covered: list[dict] = []
        resolved_covers: list[str] = []
        resolved_pred = predecessor
        resolved_first_ts = first_timestamp

        if covers_ids is not None:
            resolved_covers = list(dict.fromkeys(str(x) for x in covers_ids if x))
            if not resolved_covers:
                return None
            if history:
                by_id = {str(m.get("id")): m for m in history if isinstance(m, dict) and m.get("id")}
                covered = [by_id[cid] for cid in resolved_covers if cid in by_id]
                first_row = by_id.get(resolved_covers[0])
                if first_row is not None:
                    if resolved_pred is None:
                        resolved_pred = first_row.get("predecessor") or None
                    if resolved_first_ts is None and first_row.get("timestamp") is not None:
                        resolved_first_ts = float(first_row["timestamp"])
            if resolved_pred is None or resolved_first_ts is None:
                try:
                    graph = db.graph(session_id)
                    first_node = graph.nodes.get(resolved_covers[0])
                    if first_node is not None:
                        if resolved_pred is None:
                            resolved_pred = first_node.predecessor or None
                        if resolved_first_ts is None and first_node.created_at:
                            resolved_first_ts = float(first_node.created_at)
                except Exception:
                    _log.debug("could not resolve first epoch node metadata", exc_info=True)
        else:
            if not history or cut_idx is None or cut_idx <= 0 or cut_idx >= len(history):
                return None
            covered = history[:cut_idx]
            first = covered[0]
            resolved_covers = covered_chain_ids(covered)
            if not resolved_covers:
                return None
            if resolved_pred is None:
                resolved_pred = first.get("predecessor") or None
            if resolved_first_ts is None:
                resolved_first_ts = float(first.get("timestamp") or time.time())

        if resolved_first_ts is None:
            resolved_first_ts = time.time()

        from openprogram.runtime.context.compaction.carried_tools import (
            CARRIED_TOOL_NAMES, CARRIED_TOOL_RECORDS, carried_tool_names, first_records,
        )
        try:
            graph = db.graph(session_id)
            calls = list(graph.below(resolved_covers))
            seen_call_ids = {c.id for c in calls}
            for cid in resolved_covers:
                node = graph.nodes.get(cid)
                if node is not None and node.is_code() and node.id not in seen_call_ids:
                    calls.append(node)
                    seen_call_ids.add(node.id)
            carried = carried_tool_names(calls, resolved_covers, context_window)
            records = first_records(calls, carried)
        except Exception:
            _log.warning("could not read the tools the covered turns loaded", exc_info=True)
            carried, records = [], {}

        summary_id = "summary_" + uuid.uuid4().hex[:10]
        epoch_payload = EpochPayload.from_node(payload, epoch_id=summary_id)
        epoch_attrs = epoch_payload.to_attrs()
        if facts:
            for key, value in facts.items():
                if key not in ("schema_version", "covers_ids", "compaction"):
                    epoch_attrs[key] = value
            if "tokens_saved" not in facts and ("tokens_before" in facts or "tokens_after" in facts):
                tb = max(0, int(epoch_attrs.get("tokens_before") or 0))
                ta = max(0, int(epoch_attrs.get("tokens_after") or 0))
                epoch_attrs["tokens_saved"] = max(0, tb - ta)
        if restored_state:
            epoch_attrs["restored_state"] = restored_state
        if memory_readable is False:
            epoch_attrs["working_state"] = strip_memory_context(str(epoch_attrs.get("working_state") or ""))
            if epoch_attrs.get("restored_state"):
                epoch_attrs["restored_state"] = strip_memory_context(str(epoch_attrs["restored_state"]))
        if restored_files is not None:
            epoch_attrs["restored_files"] = restored_files
        epoch_attrs["summarised_count"] = int(epoch_attrs.get("summarised_count") or len(resolved_covers))
        epoch_attrs["render_role"] = "user"
        epoch_attrs["compaction"] = True
        epoch_attrs["covers_ids"] = resolved_covers
        epoch_attrs[CARRIED_TOOL_NAMES] = carried
        if records:
            epoch_attrs[CARRIED_TOOL_RECORDS] = records
        epoch_attrs["predecessor"] = resolved_pred or None

        mem_policy = effective_epoch_memory_policy(
            covered,
            explicit_policy=epoch_attrs.get("memory_policy"),
            memory_readable=memory_readable,
        )
        if mem_policy is not None:
            epoch_attrs["memory_policy"] = mem_policy

        rendered_fallback = render_epoch_v2(epoch_attrs, epoch_id=summary_id)

        summary_row: dict[str, Any] = {
            "id": summary_id,
            "role": "llm",
            "token_model": SUMMARY_NODE_NAME,
            "content": rendered_fallback,
            "predecessor": resolved_pred or None,
            "timestamp": resolved_first_ts - 1e-6,
            "type": "compactionSummary",
            "source": "compaction",
            "extra": epoch_attrs,
        }
        if mem_policy is not None:
            summary_row["memory_policy"] = mem_policy

        from openprogram.runtime.context.token_accounting import context_record
        context_record.forget(session_id, db=db)
        try:
            db.append_message(session_id, summary_row)
        except Exception:
            _log.warning("failed to persist CLM epoch summary node %s", summary_id, exc_info=True)
            return None
        return summary_id


default_persister = Persister()
