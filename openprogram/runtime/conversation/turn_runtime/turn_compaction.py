"""Durable compaction a running turn asks for between two of its requests.

The agent loop calls it (``AgentLoopConfig.compact_turn``) at a step
boundary when the next request would pass the automatic threshold
(``mid_turn``), and after the provider reported a context overflow
(``reactive``).

In ``classic`` mode, compaction covers the history before this turn's message
and leaves the turn's own steps raw (context/compaction.html, "Reactive" and
"Mid-turn").

In ``clm_epoch`` and ``clm_immediate`` modes, :class:`TurnCompaction` also
provides:

* :meth:`consume_pending_swap` — 0-extra-LLM-call live ``context.messages``
  hot-swap immediately after the model commits an Epoch v2 node via
  ``context_manage(action="commit_epoch")`` (plus immediate lossless prune
  swaps on ``stage_prune`` in ``clm_immediate`` mode).
* :meth:`budget_cue` — cache-safe, append-only, one-shot-per-band soft budget
  cues at 65% (``soft_warn``) and 85% / urgent (``soft_commit``) using
  :func:`openprogram.runtime.context.token_accounting.tuning.clm_budget_snapshot`.
* Intra-turn completed-round compaction — when pre-turn history is absent or
  uncuttable (``self._uncuttable``) and a single long tool-loop turn grows
  past budget, older completed ``(AssistantMessage, ToolResultMessage...)``
  rounds are folded into a durable ``schema_version=2`` Epoch node with
  explicit ``covers_ids`` while preserving the opening user message and latest
  active round(s) intact.
"""
from __future__ import annotations

import logging
import sys
import threading
import time
from collections.abc import Iterable
from types import SimpleNamespace
from typing import Any, Callable, Optional

_log = logging.getLogger(__name__)


def _clm_settings() -> Any:
    """Read live CLM compaction settings lazily."""
    from openprogram.state.settings import clm_compaction_settings
    return clm_compaction_settings()


def _below_any_soft_threshold(
    total_used: int,
    window: int,
    *,
    auto_compact_pct: Optional[float] = None,
) -> bool:
    """Fast pure-arithmetic lower bound below every valid soft-warn/urgent limit.

    Valid config enforces ``auto_compact_percent >= 50``,
    ``auto_compact_token_limit in {0, >=100_000}``, ``clm_soft_warn_ratio >= 0.30``,
    and ``intra_turn_urgent >= 0.50 * hard_compact``.  When ``total_used`` is
    strictly below ``0.30`` of the minimum possible hard limit, the occupancy
    band is guaranteed to be ``normal`` and non-urgent without reading config
    or importing ``tuning``.
    """
    if window <= 0 or total_used <= 0:
        return True
    if auto_compact_pct is not None:
        min_hard = int(window * max(0.0, min(1.0, float(auto_compact_pct))))
    else:
        min_hard = min(window // 2, 100_000)
    return total_used < int(min_hard * 0.30)


def _format_k(tokens: int) -> str:
    if tokens >= 1_000:
        return f"{round(tokens / 1_000):,}K"
    return f"{tokens:,}"


def format_budget_cue(
    snapshot: Any,
    *,
    context_manage_loaded: bool = False,
) -> tuple[Optional[str], Optional[str]]:
    """Format a concise, cache-safe trailing budget cue for ``snapshot``.

    Returns ``(band_key, cue_text)`` where ``band_key`` is ``"soft_warn"`` or
    ``"soft_commit"``, or ``(None, None)`` when occupancy is ``normal``
    (``< 65%`` and not urgent), ensuring 0 extra tokens on normal turns.
    """
    if snapshot is None or int(getattr(snapshot, "hard_compact", 0) or 0) <= 0:
        return None, None
    band = getattr(snapshot, "band", "normal")
    urgent = bool(getattr(snapshot, "urgent", False))
    if band == "normal" and not urgent:
        return None, None

    used = max(0, int(getattr(snapshot, "tokens", 0) or 0))
    hard = max(1, int(getattr(snapshot, "hard_compact", 1) or 1))
    pct = max(1, round((used / hard) * 100.0))
    used_k = _format_k(used)
    hard_k = _format_k(hard)
    discover = "" if context_manage_loaded else ' (load via tool_search("select:context_manage") first)'

    if band in ("soft_commit", "hard_compact") or urgent:
        urgent_tag = "; headroom low" if urgent else ""
        text = (
            f"[Context budget: ~{used_k} / {hard_k} tokens ({pct}% of compaction limit{urgent_tag}). "
            f'Strongly recommend calling context_manage(action="commit_epoch", ...) now{discover} '
            "to curate working_state, pin exact node_ids verbatim, and preserve RULED OUT "
            '("do not retry") paths, verified values, commands tried, and next step before '
            "automatic fallback compaction runs.]"
        )
        return "soft_commit", text

    if band == "soft_warn":
        text = (
            f"[Context budget: ~{used_k} / {hard_k} tokens ({pct}% of compaction limit). "
            "No action needed mid-step. When you finish this unit of work, use context_manage "
            f"(pin/note/commit_epoch{discover}) to keep critical node_ids verbatim and compact "
            'settled spans; preserve RULED OUT ("do not retry") paths, verified values, and next step.]'
        )
        return "soft_warn", text

    return None, None


def cross_turn_budget_cue(
    prep: Any,
    *,
    turn_view: Optional[dict] = None,
    loaded_names: Optional[Iterable[str]] = None,
) -> tuple[Optional[str], Optional[str]]:
    """Compute a one-shot cross-turn CLM budget cue for ``prep`` if applicable.

    Returns ``(band_key, cue_text)`` or ``(None, None)`` when ``classic`` mode
    is active, occupancy is ``normal``/``hard_compact``, or the band was
    already cued on the active epoch.
    """
    if prep is None or getattr(prep, "budget", None) is None:
        return None, None
    budget = prep.budget
    window = int(getattr(budget, "context_window", 0) or 0)
    if window <= 0:
        return None, None
    total_used = int(getattr(budget, "input_used", 0) or 0) + int(getattr(budget, "output_reserve", 0) or 0)
    if _below_any_soft_threshold(total_used, window):
        return None, None
    clm_cfg = _clm_settings()
    if clm_cfg.compaction_mode == "classic":
        return None, None

    from openprogram.runtime.context.token_accounting.tuning import clm_budget_snapshot
    snapshot = clm_budget_snapshot(
        total_used,
        window,
        warn_ratio=clm_cfg.clm_soft_warn_ratio,
        commit_ratio=clm_cfg.clm_soft_commit_ratio,
    )
    if snapshot.band not in ("soft_warn", "soft_commit"):
        return None, None

    already = set((turn_view or {}).get("clm_budget_bands") or ())
    if snapshot.band in already or (snapshot.band == "soft_warn" and "soft_commit" in already):
        return None, None

    if loaded_names is None:
        from openprogram.models.providers.shared.tool_loads import loaded_tools
        loaded_set = set(loaded_tools(getattr(prep, "agent_messages", None) or ()))
    else:
        loaded_set = set(loaded_names)
    return format_budget_cue(snapshot, context_manage_loaded="context_manage" in loaded_set)


def _message_text(msg: Any) -> str:
    content = getattr(msg, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if getattr(block, "type", None) == "text":
                parts.append(str(getattr(block, "text", "") or ""))
        return "\n".join(parts)
    return ""


def _is_synthetic_user(msg: Any) -> bool:
    return getattr(msg, "role", None) == "user" and bool(getattr(msg, "synthetic_note", False))


def _is_intra_turn_epoch_msg(msg: Any) -> bool:
    if getattr(msg, "role", None) != "user":
        return False
    text = _message_text(msg)
    return "<epoch-header " in text and "<working-context " in text


def _collect_carried_tools(messages: list[Any]) -> list[dict[str, Any]]:
    """Extract loaded deferred tool records from ``messages`` in first-load order."""
    from openprogram.models.providers.shared.tool_loads import load_records, valid_tool_name

    seen: dict[str, dict[str, Any]] = {}
    for msg in messages:
        existing_carried = getattr(msg, "carried_tools", None)
        if isinstance(existing_carried, list):
            for item in existing_carried:
                if isinstance(item, dict) and valid_tool_name(item.get("name")):
                    seen.setdefault(item["name"], dict(item))
        if getattr(msg, "role", None) == "toolResult" and not getattr(msg, "is_error", False):
            for entry in load_records(getattr(msg, "details", None)):
                name = entry["name"]
                if valid_tool_name(name):
                    seen.setdefault(name, {"name": name, "definition": entry["definition"]})
    return list(seen.values())


def _split_intra_turn_own(
    own: list[Any],
) -> tuple[list[Any], Optional[str], list[list[Any]], list[Any]]:
    """Split ``own`` (current turn's messages) into:

    * ``opening``: opening user message(s) before the first assistant message;
    * ``prior_epoch_text``: text of any prior intra-turn epoch message in ``own``;
    * ``rounds``: list of whole completed ``(AssistantMessage, ToolResultMessage...)``
      rounds (preserving any leading synthetic notes and mid-turn steering user
      messages at their exact chronological position before the round they
      precede);
    * ``trailing``: any unpaired tail messages after the last completed round.
    """
    from openprogram.models.providers.types import ToolCall

    opening: list[Any] = []
    prior_epoch_text: Optional[str] = None
    idx = 0
    n = len(own)
    while idx < n and getattr(own[idx], "role", None) != "assistant":
        msg = own[idx]
        if _is_intra_turn_epoch_msg(msg):
            prior_epoch_text = _message_text(msg)
        else:
            opening.append(msg)
        idx += 1

    rounds: list[list[Any]] = []
    trailing: list[Any] = []

    while idx < n:
        pending_leading: list[Any] = []
        while idx < n and getattr(own[idx], "role", None) == "user":
            msg = own[idx]
            if _is_intra_turn_epoch_msg(msg):
                prior_epoch_text = _message_text(msg)
            else:
                # Attach both synthetic notes and mid-turn steering user
                # messages to the exact round they precede so timeline order is
                # never teleported across rounds.
                pending_leading.append(msg)
            idx += 1
        if idx >= n:
            trailing.extend(pending_leading)
            break
        msg = own[idx]
        if getattr(msg, "role", None) != "assistant":
            trailing.extend(pending_leading)
            trailing.append(msg)
            idx += 1
            continue

        content = getattr(msg, "content", None) or []
        tc_ids = [
            str(block.id)
            for block in (content if isinstance(content, list) else ())
            if isinstance(block, ToolCall) and getattr(block, "id", None)
        ]
        j = idx + 1
        results: list[Any] = []
        while j < n and getattr(own[j], "role", None) == "toolResult":
            results.append(own[j])
            j += 1
        tr_ids = [str(getattr(r, "tool_call_id", "") or "") for r in results]

        if tc_ids and len(results) == len(tc_ids) and set(tc_ids) == set(tr_ids):
            rounds.append([*pending_leading, msg, *results])
            idx = j
        elif not tc_ids and not results:
            # Completed non-tool assistant step (e.g. length continuation) — keep
            # parsing subsequent tool rounds cleanly instead of aborting early.
            rounds.append([*pending_leading, msg])
            idx = j
        else:
            trailing.extend(pending_leading)
            trailing.extend(own[idx:])
            break

    return opening, prior_epoch_text, rounds, trailing


def _extract_previous_working_state(
    prev_epoch: Any,
    prior_epoch_text: Optional[str],
) -> Optional[str]:
    """Return plain Markdown working-state text for incremental intra-turn
    summarization without leaking the 6-zone XML epoch envelope."""
    if prev_epoch is not None:
        from openprogram.runtime.context.compaction.epoch import EpochPayload, is_epoch_v2
        if is_epoch_v2(prev_epoch):
            return EpochPayload.from_node(prev_epoch).working_state
        return str(getattr(prev_epoch, "output", "") or "") or None
    if prior_epoch_text and "<epoch-header " not in prior_epoch_text:
        return prior_epoch_text
    return None


class TurnCompaction:
    """The ``compact_turn`` callback of one conversation turn."""

    def __init__(self, *, engine, req, db, agent_profile, model, tools,
                 system_prompt: str, render_kwargs: dict, turn_tip: str,
                 prefix_len: int, on_event: Callable[[dict], None],
                 cancel_event: Optional[threading.Event],
                 initial_cued_bands: Iterable[str] = ()):
        self.engine = engine
        self.req = req
        self.db = db
        self.agent_profile = agent_profile
        self.model = model
        self.tools = tools
        self.system_prompt = system_prompt
        self.render_kwargs = {k: v for k, v in render_kwargs.items() if k != "head_id"}
        self.turn_tip = turn_tip
        # Where this turn's own messages start in the loop's list: what came
        # before is the rendered history the turn was sent with.
        self.prefix_len = prefix_len
        self.on_event = on_event
        self.cancel_event = cancel_event
        # The history a mid-turn compaction found nothing to cut in. It stays
        # as it was while the turn's own steps grow.
        self._uncuttable: Optional[tuple] = None
        # Bands already cued in the active epoch (one-shot per band).
        self._cued_bands: set[str] = set(initial_cued_bands or ())
        # Recent positive per-step token growths for adaptive burst margin.
        self._recent_step_tokens: list[int] = []
        self._last_measured_tokens: Optional[int] = None
        # Completed intra-turn code node IDs covered by earlier intra-turn epochs.
        self._intra_turn_covers_ids: list[str] = []
        self._last_intra_turn_epoch_id: Optional[str] = None
        # Deferred tools loaded in earlier compacted intra-turn rounds (first-load order).
        self._intra_turn_carried_tools: list[dict[str, Any]] = []
        # Node IDs already pruned live in clm_immediate mode.
        self._applied_immediate_prunes: set[str] = set()
        # Per-step budget memoization so should_bypass_cooldown / over_threshold
        # / budget_cue share one allocation per step.
        self._step_budget_cache: Optional[tuple[tuple[int, int, int], Any, set[str]]] = None

    @property
    def anchor_id(self) -> Optional[str]:
        """This turn's message: the requests the turn sends are recorded
        under it, for a compaction to fork (``compaction/fork.py``)."""
        return getattr(self.req, "user_msg_id", None)

    @property
    def branch_id(self) -> Optional[str]:
        """The branch the turn runs on: the one frozen at admission, the
        selected one for a request admitted without it. Its requests replace
        the branch's earlier ones (``compaction/fork.py``)."""
        frozen = getattr(self.req, "branch_id", None)
        if frozen is not None or self.db is None:
            return frozen
        return (self.db.get_session(self.req.session_id) or {}).get("active_branch_id")

    def _reset_epoch_tracking(self) -> None:
        self._cued_bands.clear()
        self._recent_step_tokens.clear()
        self._last_measured_tokens = None
        self._step_budget_cache = None

    def _pre_turn_head(self) -> Optional[str]:
        """The tip of the branch before this turn's message."""
        if self.db is None:
            return None
        user_id = getattr(self.req, "user_msg_id", None)
        ids = self.db.get_branch_ids(self.req.session_id, self.turn_tip)
        if user_id in ids:
            index = ids.index(user_id)
            return ids[index - 1] if index > 0 else None
        return None

    def _history_key(self, head: str) -> tuple:
        """The history before the turn as a compaction reads it: its tip and
        the summaries of the conversation."""
        from openprogram.runtime.context.compaction.persistence import SUMMARY_NODE_NAME
        return (head, *(node.id for node in self.db.graph(self.req.session_id).named(SUMMARY_NODE_NAME)))

    def _measure_budget(self, messages: list) -> tuple[Any, set[str]]:
        """Allocate and anchor-adjust the live budget for ``messages``."""
        cache_key = (
            len(messages),
            id(messages[0]) if messages else 0,
            id(messages[-1]) if messages else 0,
        )
        cached = self._step_budget_cache
        if cached is not None and cached[0] == cache_key:
            return cached[1], cached[2]

        from openprogram.models.providers.shared.tool_loads import loaded_tools
        from openprogram.runtime import program_host
        from openprogram.runtime.context.request_history import history, history_tokens
        from openprogram.runtime.context.token_accounting import measure
        from openprogram.runtime.context.token_accounting.tokens import real_context_window

        budgets = getattr(self.engine, "budgets", None)
        if budgets is None:
            return None, set()
        known = history(messages)
        loaded = set(loaded_tools(known))
        provider_tools, _ = program_host.host().split_tools_for_dispatch(
            list(self.tools or []), loaded,
        )
        budget = measure.apply(budgets.allocate(
            context_window=real_context_window(self.model),
            system_prompt=self.system_prompt or "",
            history=messages,
            tools=provider_tools,
            history_tokens=history_tokens(known),
        ), measure.latest(self.req.session_id, self.model))
        self._step_budget_cache = (cache_key, budget, loaded)
        return budget, loaded

    def _record_step_growth(self, total_used: int) -> None:
        if self._last_measured_tokens is not None:
            delta = max(0, total_used - self._last_measured_tokens)
            self._recent_step_tokens.append(delta)
            if len(self._recent_step_tokens) > 3:
                del self._recent_step_tokens[:-3]
        self._last_measured_tokens = total_used

    def budget_snapshot(
        self,
        messages: list,
        *,
        record_step: bool = False,
        clm_cfg: Any = None,
    ) -> tuple[Any, set[str]]:
        """Compute Slice E's ``CLMBudgetSnapshot`` for live ``messages``."""
        budget, loaded = self._measure_budget(messages)
        if budget is None or int(getattr(budget, "context_window", 0) or 0) <= 0:
            return None, loaded
        total_used = int(budget.input_used) + int(budget.output_reserve)
        if record_step:
            self._record_step_growth(total_used)
        from openprogram.runtime.context.token_accounting.tuning import clm_budget_snapshot
        extra: dict[str, Any] = {}
        if clm_cfg is not None:
            extra["warn_ratio"] = clm_cfg.clm_soft_warn_ratio
            extra["commit_ratio"] = clm_cfg.clm_soft_commit_ratio
        snap = clm_budget_snapshot(
            total_used,
            int(budget.context_window),
            recent_step_tokens=self._recent_step_tokens,
            auto_compact_pct=getattr(self.engine, "_auto_compact_pct", None),
            **extra,
        )
        return snap, loaded

    def over_threshold(self, messages: list) -> bool:
        """Whether a request with ``messages`` passes the automatic threshold."""
        budget, _loaded = self._measure_budget(messages)
        if budget is None:
            return False
        return bool(self.engine.should_auto_compact(SimpleNamespace(
            budget_pct=budget.input_used_pct, context_window=budget.context_window)))

    def should_bypass_cooldown(self, messages: list) -> bool:
        """Whether urgent intra-turn pressure or ``clm_immediate`` should bypass
        the 6-round mid-turn compaction cooldown."""
        budget, _loaded = self._measure_budget(messages)
        if budget is None or int(getattr(budget, "context_window", 0) or 0) <= 0:
            return False
        total_used = int(budget.input_used) + int(budget.output_reserve)
        if _below_any_soft_threshold(
            total_used,
            int(budget.context_window),
            auto_compact_pct=getattr(self.engine, "_auto_compact_pct", None),
        ):
            return False
        clm_cfg = _clm_settings()
        if clm_cfg.compaction_mode == "classic":
            return False
        snapshot, _loaded = self.budget_snapshot(messages, clm_cfg=clm_cfg)
        if snapshot is None:
            return False
        if clm_cfg.compaction_mode == "clm_immediate":
            return snapshot.band in ("soft_commit", "hard_compact") or snapshot.urgent
        # In clm_epoch mode, preserve the spaced 6-round cooldown near hard_compact
        # for prefix cache reuse, bypassing only when a burst approaches the actual
        # context window ceiling (>= 90% of window or >= hard + safety margin).
        burst_ceiling = max(
            snapshot.hard_compact + snapshot.safety_margin,
            int(snapshot.window * 0.90),
        )
        return snapshot.tokens >= burst_ceiling

    def budget_cue(self, messages: list) -> Optional[str]:
        """Return a one-shot trailing soft budget cue (65% / 85%) or ``None``.

        Never mutates earlier messages; the caller appends the returned string
        as an unshown trailing runtime note so KV prefix cache stays intact.
        """
        budget, _loaded = self._measure_budget(messages)
        if budget is None or int(getattr(budget, "context_window", 0) or 0) <= 0:
            return None
        total_used = int(budget.input_used) + int(budget.output_reserve)
        self._record_step_growth(total_used)
        if _below_any_soft_threshold(
            total_used,
            int(budget.context_window),
            auto_compact_pct=getattr(self.engine, "_auto_compact_pct", None),
        ):
            return None
        clm_cfg = _clm_settings()
        if clm_cfg.compaction_mode == "classic":
            return None
        snapshot, loaded = self.budget_snapshot(messages, record_step=False, clm_cfg=clm_cfg)
        if snapshot is None:
            return None
        band_key, cue_text = format_budget_cue(
            snapshot,
            context_manage_loaded="context_manage" in loaded,
        )
        if not band_key or not cue_text or band_key in self._cued_bands:
            return None
        self._cued_bands.add(band_key)
        if band_key == "soft_commit":
            self._cued_bands.add("soft_warn")
        return cue_text

    def _apply_clm_immediate_prunes(self, messages: list, branch: str) -> Optional[list]:
        """In ``clm_immediate`` mode, immediately replace newly staged pruned
        tool outputs in live ``messages`` with lossless archive pointers."""
        from openprogram.models.providers.types import TextContent
        from openprogram.runtime.context.compaction.staging import get_stage

        stage = get_stage(
            self.req.session_id,
            branch_id=branch,
            head_id=self.turn_tip,
            filter_to_chain=True,
            db=self.db,
        )
        new_prunes = [p for p in stage.prunes if p.node_id not in self._applied_immediate_prunes]
        if not new_prunes:
            return None
        graph = self.db.graph(self.req.session_id)
        tcid_to_prune: dict[str, tuple[str, str]] = {}
        for prune in new_prunes:
            node = graph.nodes.get(prune.node_id)
            if node is None:
                continue
            tcid = str((node.metadata or {}).get("tool_call_id") or "")
            if tcid:
                tcid_to_prune[tcid] = (prune.node_id, prune.reason)
        if not tcid_to_prune:
            return None

        replaced_any = False
        out: list[Any] = []
        for msg in messages:
            if getattr(msg, "role", None) == "toolResult":
                tcid = str(getattr(msg, "tool_call_id", "") or "")
                if tcid in tcid_to_prune:
                    nid, reason = tcid_to_prune[tcid]
                    reason_str = f" ({reason})" if reason else ""
                    pointer = (
                        f"[Pruned in clm_immediate mode: node={nid}{reason_str}; "
                        f'full output archived in record.sqlite — retrieve via '
                        f'context_manage(action="expand", target="{nid}").]'
                    )
                    if len(_message_text(msg)) > len(pointer):
                        msg = msg.model_copy(update={"content": [TextContent(type="text", text=pointer)]})
                        replaced_any = True
                    self._applied_immediate_prunes.add(nid)
            out.append(msg)

        if not replaced_any:
            return None
        try:
            from openprogram.models.usage.prefix_fingerprint import expect_clm_epoch_commit
            expect_clm_epoch_commit(self.req.session_id)
        except Exception:
            _log.debug("expect_clm_epoch_commit skipped after clm_immediate prune", exc_info=True)
        return out

    def consume_pending_swap(self, messages: list) -> Optional[list]:
        """Hot-swap live ``messages`` with 0 extra LLM calls when the model
        proactively called ``context_manage(action="commit_epoch")`` (or
        applied immediate prunes in ``clm_immediate`` mode)."""
        if self.db is None:
            return None
        # Zero-import fast path: pending commits and mid-epoch stage_prune
        # calls only exist once ``compaction.staging`` has been loaded.
        staging_mod = sys.modules.get("openprogram.runtime.context.compaction.staging")
        if staging_mod is None:
            return None
        clm_cfg = _clm_settings()
        if clm_cfg.compaction_mode == "classic":
            return None

        branch = self.branch_id or staging_mod.DEFAULT_BRANCH_ID
        pending = staging_mod.consume_pending_epoch_commit(self.req.session_id, branch)
        if pending is None:
            if clm_cfg.compaction_mode == "clm_immediate":
                return self._apply_clm_immediate_prunes(messages, branch)
            return None

        self._uncuttable = None
        self._reset_epoch_tracking()

        head = self._pre_turn_head()
        pre_ids = set(self.db.get_branch_ids(self.req.session_id, head)) if head else set()
        covers_set = set(pending.covers_ids or ())

        if head and covers_set and covers_set.issubset(pre_ids):
            from openprogram.runtime.context.compaction.persistence import rendered_history
            prep = self.engine.prepare(
                agent=self.agent_profile,
                session=self.db.get_session(self.req.session_id) or {},
                history=rendered_history(self.db, self.req.session_id, head),
                model=self.model,
                tools=self.tools,
                system_prompt=self.system_prompt,
                head_id=head,
                exclude_live_prompt=False,
                **self.render_kwargs,
            )
            prefix = list(prep.agent_messages)
            own = list(messages[self.prefix_len:])
            self.prefix_len = len(prefix)
            rebuilt = [*prefix, *own]
        else:
            # Intra-turn or full-chain commit (e.g. keep_recent_turns=0 covering
            # u_cur, or Turn 1 with head=None): preserve uncovered pre-turn
            # messages and uncovered intra-turn rounds while avoiding stacked
            # duplicate <epoch-header> messages on later intra-turn compactions.
            from openprogram.models.providers.types import TextContent, ToolCall, UserMessage
            from openprogram.runtime.context.compaction.carried_tools import carried_tools
            from openprogram.runtime.context.compaction.epoch import render_epoch_v2
            from openprogram.runtime.context.session_dag.render import (
                render_dag_messages,
                resolve_session_directory,
            )
            from openprogram.state.store.session.reading.visibility import render_context

            epoch_node = self.db.get_node(self.req.session_id, pending.epoch_id)
            if epoch_node is None:
                return None
            graph = self.db.graph(self.req.session_id)
            carried = carried_tools(graph, epoch_node) or _collect_carried_tools(messages) or None
            epoch_msg = UserMessage(
                role="user",
                content=[TextContent(type="text", text=render_epoch_v2(epoch_node))],
                carried_tools=carried,
                timestamp=int((epoch_node.created_at or time.time()) * 1000),
            )
            if carried:
                by_name = {item["name"]: item for item in self._intra_turn_carried_tools if item.get("name")}
                for item in carried:
                    name = item.get("name")
                    if name and name not in by_name:
                        by_name[name] = item
                        self._intra_turn_carried_tools.append(item)

            # Preserve uncovered pre-turn messages (never discard uncovered prefix!).
            kept_prefix: list[Any] = []
            if head:
                if pre_ids.isdisjoint(covers_set):
                    kept_prefix = list(messages[:self.prefix_len])
                elif not pre_ids.issubset(covers_set):
                    full_pre_ids = render_context(graph, head_id=head, frame_entry_seq=-1)
                    covered_sub = set(covers_set)
                    try:
                        covered_sub.update(child.id for child in graph.below(list(covers_set)))
                    except Exception:
                        _log.debug("could not expand covered pre-turn subtree", exc_info=True)
                    uncovered_pre_ids = [nid for nid in full_pre_ids if nid not in covered_sub]
                    if uncovered_pre_ids:
                        session_dir = resolve_session_directory(self.db, self.req.session_id)
                        kept_prefix = render_dag_messages(
                            graph,
                            uncovered_pre_ids,
                            session_dir,
                            reasoning_for=self.model,
                            audience=self.render_kwargs.get("audience", "own_prompt"),
                        )

            own = list(messages[self.prefix_len:])
            opening, _prior, rounds, trailing = _split_intra_turn_own(own)

            # Identify tool_call_ids explicitly covered by the committed epoch so
            # uncovered intra-turn rounds stay intact (always keeping rounds[-1]
            # for the context_manage call/receipt pair).
            covered_tc_ids: set[str] = set()
            covered_code_ids: list[str] = []
            for cid in covers_set:
                node = graph.nodes.get(cid)
                if node is not None and node.is_code():
                    covered_code_ids.append(cid)
                    tcid = str((node.metadata or {}).get("tool_call_id") or "")
                    if tcid:
                        covered_tc_ids.add(tcid)

            kept_rounds: list[list[Any]] = []
            last_idx = len(rounds) - 1
            for r_idx, rnd in enumerate(rounds):
                if r_idx == last_idx:
                    kept_rounds.append(rnd)
                    continue
                rnd_tc_ids = {
                    str(block.id)
                    for m in rnd
                    if getattr(m, "role", None) == "assistant"
                    for block in (getattr(m, "content", None) or ())
                    if isinstance(block, ToolCall) and getattr(block, "id", None)
                }
                if not rnd_tc_ids or rnd_tc_ids.isdisjoint(covered_tc_ids):
                    kept_rounds.append(rnd)

            kept_tail = [msg for rnd in kept_rounds for msg in rnd]
            kept_tail.extend(trailing)

            user_id = getattr(self.req, "user_msg_id", None)
            self._last_intra_turn_epoch_id = pending.epoch_id
            if covered_code_ids:
                self._intra_turn_covers_ids = list(
                    dict.fromkeys([*self._intra_turn_covers_ids, *covered_code_ids])
                )
            # Keep epoch_msg inside ``own`` (after kept_prefix) so a subsequent
            # intra-turn compaction folds it via _split_intra_turn_own instead
            # of stacking a duplicate <epoch-header>.
            self.prefix_len = len(kept_prefix)
            if user_id and user_id not in covers_set:
                rebuilt = [*kept_prefix, *opening, epoch_msg, *kept_tail]
            else:
                rebuilt = [*kept_prefix, epoch_msg, *kept_tail]

        try:
            usage = getattr(self.engine, "usage", None)
            if usage is not None:
                usage.record_compaction(self.req.session_id)
        except Exception:
            _log.debug("usage.record_compaction skipped after pending swap", exc_info=True)
        try:
            if self.on_event is not None:
                self.on_event({"type": "chat_response", "data": {
                    "type": "compaction_finished",
                    "session_id": self.req.session_id,
                    "user_initiated": False,
                    "trigger": "clm_self",
                    "no_op": False,
                    "summary_id": pending.epoch_id,
                    "summarised_count": len(pending.covers_ids),
                    "tokens_before": pending.tokens_before,
                    "tokens_after": pending.tokens_after,
                }})
        except Exception:
            _log.debug("on_event skipped after pending swap", exc_info=True)
        return rebuilt

    def _ensure_intra_turn_covers(self, cut_rounds: list[list[Any]]) -> tuple[list[str], Any, Optional[str]]:
        """Resolve (and idempotently persist if needed) immutable ``ROLE_CODE``
        node IDs for every completed tool call in ``cut_rounds``."""
        from openprogram.models.providers.types import ToolCall
        from openprogram.runtime.conversation.turn_runtime.call_records import record_call
        from openprogram.state.store.session.reading.summaries import active_summary_for_chain
        from openprogram.state.store.session.reading.visibility import render_spine
        from openprogram.state.store.session.session_node_writer import SessionNodeWriter

        graph = SessionNodeWriter(self.db, self.req.session_id).load()
        reply_id = self.turn_tip
        if not reply_id or reply_id not in graph.nodes:
            return [], None, None

        existing_by_tcid: dict[str, str] = {}
        for child in graph.called_by(reply_id):
            if child.is_code() and child.id not in graph.retracted:
                tcid = str((child.metadata or {}).get("tool_call_id") or "")
                if tcid:
                    existing_by_tcid.setdefault(tcid, child.id)

        new_code_ids: list[str] = []
        for rnd in cut_rounds:
            assistant_msg = next((m for m in rnd if getattr(m, "role", None) == "assistant"), None)
            if assistant_msg is None:
                continue
            results_by_id = {
                str(getattr(m, "tool_call_id", "") or ""): m
                for m in rnd
                if getattr(m, "role", None) == "toolResult"
            }
            content = getattr(assistant_msg, "content", None) or []
            for block in (content if isinstance(content, list) else ()):
                if not isinstance(block, ToolCall) or not block.id:
                    continue
                tcid = str(block.id)
                if tcid in existing_by_tcid:
                    new_code_ids.append(existing_by_tcid[tcid])
                    continue
                tr = results_by_id.get(tcid)
                result_text = _message_text(tr) if tr is not None else ""
                details = getattr(tr, "details", None) if tr is not None else None
                is_err = bool(getattr(tr, "is_error", False)) if tr is not None else False
                node_id = f"{reply_id}_t_{tcid}"
                record_call(
                    self.db,
                    self.req,
                    reply_id,
                    tcid,
                    name=str(block.name or "tool"),
                    sent=block.arguments,
                    result=result_text,
                    programs={},
                    is_error=is_err,
                    outcome="completed",
                    details=details if isinstance(details, dict) else None,
                    node_id=node_id,
                )
                existing_by_tcid[tcid] = node_id
                new_code_ids.append(node_id)

        covers_ids = list(dict.fromkeys([*self._intra_turn_covers_ids, *new_code_ids]))
        if not covers_ids:
            return [], None, None

        prev_epoch = None
        if self._last_intra_turn_epoch_id:
            prev_epoch = graph.nodes.get(self._last_intra_turn_epoch_id)
        if prev_epoch is None:
            pre_head = self._pre_turn_head()
            if pre_head and pre_head in graph.nodes:
                prev_epoch = active_summary_for_chain(graph, render_spine(graph, pre_head))
        predecessor = getattr(self.req, "user_msg_id", None) or self._pre_turn_head()
        return covers_ids, prev_epoch, predecessor

    def _build_intra_turn_epoch_message(
        self,
        epoch_id: str,
        cut_messages: list[Any],
    ) -> Any:
        """Render the persisted intra-turn Epoch v2 node as a ``UserMessage``."""
        from openprogram.models.providers.types import TextContent, UserMessage
        from openprogram.runtime.context.compaction.epoch import render_epoch_v2

        node = self.db.get_node(self.req.session_id, epoch_id)
        if node is None:
            return None
        newly_carried = _collect_carried_tools(cut_messages)
        if newly_carried:
            by_name = {item["name"]: item for item in self._intra_turn_carried_tools if item.get("name")}
            for item in newly_carried:
                name = item.get("name")
                if name and name not in by_name:
                    by_name[name] = item
                    self._intra_turn_carried_tools.append(item)
        carried = list(self._intra_turn_carried_tools) or None
        return UserMessage(
            role="user",
            content=[TextContent(type="text", text=render_epoch_v2(node))],
            carried_tools=carried,
            timestamp=int((node.created_at or time.time()) * 1000),
        )

    async def _compact_intra_turn_rounds(
        self,
        messages: list,
        trigger: str,
    ) -> Optional[list]:
        """Compact older completed tool-loop rounds inside the active turn into
        a durable Epoch v2 node with explicit ``covers_ids``."""
        if self.db is None:
            return None
        if self.cancel_event is not None and self.cancel_event.is_set():
            return None
        compact_intra = getattr(self.engine, "compact_intra_turn", None)
        if not callable(compact_intra):
            return None

        prefix = list(messages[:self.prefix_len])
        own = list(messages[self.prefix_len:])
        if not own:
            return None

        opening, prior_epoch_text, rounds, trailing = _split_intra_turn_own(own)
        keep_recent = 1 if trigger == "reactive" else 2
        if len(rounds) <= keep_recent:
            if len(rounds) == 2 and trigger == "mid_turn":
                keep_recent = 1
            else:
                return None

        cut_rounds = rounds[:-keep_recent]
        kept_rounds = rounds[-keep_recent:]
        cut_messages = [msg for rnd in cut_rounds for msg in rnd]
        kept_messages = [msg for rnd in kept_rounds for msg in rnd]

        covers_ids, prev_epoch, predecessor = self._ensure_intra_turn_covers(cut_rounds)
        if not covers_ids:
            return None

        # Pass plain Markdown working_state (never the 6-zone XML envelope) into
        # summarise_intra_turn so prior epoch framing does not leak into prompts.
        prev_summary_ws = _extract_previous_working_state(prev_epoch, prior_epoch_text)

        snapshot, _loaded = self.budget_snapshot(messages)
        tokens_before = int(snapshot.tokens) if snapshot is not None else 0

        try:
            result = await compact_intra(
                session_id=self.req.session_id,
                model=self.model,
                cut_messages=cut_messages,
                covers_ids=covers_ids,
                head_id=self.turn_tip,
                predecessor=predecessor,
                previous_epoch=prev_epoch,
                previous_summary_text=prev_summary_ws,
                tokens_before=tokens_before,
                branch_id=self.branch_id,
                trigger=trigger,
                on_event=self.on_event,
                cancel_event=self.cancel_event,
                db=self.db,
            )
        except Exception as error:  # noqa: BLE001 - the turn goes on without it
            _log.warning("intra-turn %s compaction failed for session %s",
                         trigger, self.req.session_id, exc_info=True)
            self._report_failed(error, trigger)
            return None

        summary_id = getattr(result, "summary_id", None)
        if not summary_id:
            return None

        epoch_msg = self._build_intra_turn_epoch_message(summary_id, cut_messages)
        if epoch_msg is None:
            return None

        self._intra_turn_covers_ids = list(covers_ids)
        self._last_intra_turn_epoch_id = summary_id
        self._reset_epoch_tracking()
        return [*prefix, *opening, epoch_msg, *kept_messages, *trailing]

    def _report_failed(self, error: Exception, trigger: str) -> None:
        """End the "compacting" state that ``compaction_started`` began."""
        if self.on_event is not None:
            self.on_event({"type": "chat_response", "data": {
                "type": "compaction_failed", "session_id": self.req.session_id,
                "user_initiated": False, "trigger": trigger,
                "error": f"{type(error).__name__}: {error}",
            }})

    async def __call__(self, messages: list, trigger: str) -> Optional[list]:
        if trigger == "mid_turn":
            over = self.over_threshold(messages)
            if not over:
                budget, _loaded = self._measure_budget(messages)
                if budget is None or int(getattr(budget, "context_window", 0) or 0) <= 0:
                    return None
                total_used = int(budget.input_used) + int(budget.output_reserve)
                if _below_any_soft_threshold(
                    total_used,
                    int(budget.context_window),
                    auto_compact_pct=getattr(self.engine, "_auto_compact_pct", None),
                ):
                    return None
                clm_cfg = _clm_settings()
                if clm_cfg.compaction_mode == "classic":
                    return None
                snapshot, _loaded = self.budget_snapshot(messages, clm_cfg=clm_cfg)
                if snapshot is None:
                    return None
                if clm_cfg.compaction_mode == "clm_immediate":
                    if snapshot.band not in ("soft_commit", "hard_compact") and not snapshot.urgent:
                        return None
                elif snapshot.band != "hard_compact":
                    return None
            else:
                clm_cfg = _clm_settings()
        else:
            clm_cfg = _clm_settings()
        is_clm = clm_cfg.compaction_mode != "classic"

        head = self._pre_turn_head()
        history_key = self._history_key(head) if (head and trigger == "mid_turn") else None
        pre_turn_skipped = (not head) or (history_key is not None and history_key == self._uncuttable)

        rebuilt_after_pre: Optional[list] = None
        if not pre_turn_skipped:
            try:
                result = await self.engine.compact(
                    agent=self.agent_profile,
                    session_id=self.req.session_id,
                    model=self.model,
                    on_event=self.on_event,
                    user_initiated=False,
                    head_id=head,
                    cancel_event=self.cancel_event,
                    trigger=trigger,
                )
            except Exception as error:  # noqa: BLE001 - the turn goes on without it
                _log.warning("%s compaction failed for session %s", trigger,
                             self.req.session_id, exc_info=True)
                self._report_failed(error, trigger)
                return None
            if getattr(result, "summary_id", None):
                from openprogram.runtime.context.compaction.persistence import rendered_history
                prep = self.engine.prepare(
                    agent=self.agent_profile,
                    session=self.db.get_session(self.req.session_id) or {},
                    history=rendered_history(self.db, self.req.session_id, head),
                    model=self.model,
                    tools=self.tools,
                    system_prompt=self.system_prompt,
                    head_id=head,
                    exclude_live_prompt=False,
                    **self.render_kwargs,
                )
                prefix = list(prep.agent_messages)
                own = list(messages[self.prefix_len:])
                self.prefix_len = len(prefix)
                self._reset_epoch_tracking()
                rebuilt_after_pre = [*prefix, *own]
                # If pre-turn compaction brought the turn back under budget, we're done.
                if not is_clm or not self.over_threshold(rebuilt_after_pre):
                    return rebuilt_after_pre
            else:
                if history_key is not None and getattr(result, "nothing_to_cut", False):
                    self._uncuttable = history_key
                elif not is_clm or getattr(result, "held", False):
                    return None
                elif self.cancel_event is not None and self.cancel_event.is_set():
                    return None

        if not is_clm:
            return rebuilt_after_pre

        target_messages = rebuilt_after_pre if rebuilt_after_pre is not None else messages
        intra = await self._compact_intra_turn_rounds(target_messages, trigger)
        return intra if intra is not None else rebuilt_after_pre


def turn_compaction_for(req, **kwargs: Any) -> Optional[TurnCompaction]:
    """The callback for a turn that reads its own branch's whole history.

    A background check-in reads a bounded tail and a clean run no history:
    neither has a history of its own to compact, so their overflow ends the
    turn and the failure path records why.
    """
    if getattr(req, "background", False) or getattr(req, "history_override", None) is not None:
        return None
    if not kwargs.get("turn_tip"):
        return None
    return TurnCompaction(req=req, **kwargs)


__all__ = [
    "TurnCompaction",
    "cross_turn_budget_cue",
    "format_budget_cue",
    "turn_compaction_for",
]
