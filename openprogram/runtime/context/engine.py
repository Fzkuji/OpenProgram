"""ContextEngine — lifecycle orchestrator.

Composes the single-responsibility components into one production
pipeline. Replaces the old monolithic engine.

Lifecycle (every method optional in the ABC, default-impl supplies all):

    on_session_start(session_id)
        Called when a session is first loaded or created. Engines that
        keep per-session state (UsageTracker) hydrate from DB here.

    ingest(session_id, message)
        Called when a message lands in the DB. Default-impl no-ops —
        SessionDB is the canonical store. Custom engines can use this
        to maintain incremental indexes (e.g. a vector store for
        retrieval-augmented context).

    prepare(agent, session, history, model)
        Called BEFORE every LLM exec. Returns TurnPrep with the
        ready-to-send messages, system prompt, and a budget breakdown.

    should_auto_compact(prep) -> bool
        Cheap check the dispatcher uses to decide whether to fire
        compact() before the LLM call.

    compact(agent, session_id, model, ...)
        Either auto (inline) or manual (/compact). Persists the
        summary as a DAG node.

    after_turn(session_id, usage)
        Called AFTER each LLM exec with the provider's real usage
        dict. UsageTracker swaps in the real numbers; the engine can
        emit a recommend event if budget is rising fast.

    on_session_end(session_id)
        Called when a session is closed (CLI exit, /reset, gateway
        ttl). Frees in-memory state.

Subclassing: override the method whose behaviour you want different.
The default impl is structured so each step calls one helper —
``_build_messages_from_dag``, ``_build_system_prompt`` — that
subclasses commonly want to override on its own.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any, Callable, Optional

from openprogram.runtime.context import session_database
from openprogram.runtime.context.content import select_history
from openprogram.runtime.context.model import Context
from openprogram.runtime.context.token_accounting.budget import BudgetAllocator, default_allocator
from openprogram.runtime.context.compaction.persistence import Persister, covered_chain_ids, default_persister
from openprogram.runtime.context.compaction.summarize import (
    Summarizer,
    _accepts_kwarg,
    default_summarizer,
)
from openprogram.models.providers.shared.message_history import known_messages
from openprogram.state.store.session.reading.one_look import one_reading
from openprogram.runtime.context.request_history import history_tokens
from openprogram.runtime.context.token_accounting.tokens import (
    _text_tokens,
    estimate_history_tokens,
    real_context_window,
)
from openprogram.runtime.events.turn_performance import timed_compaction
from openprogram.runtime.context.types import (
    CompactResult,
    TurnPrep,
    UsageState,
)
from openprogram.runtime.context.token_accounting.usage import UsageTracker, default_tracker as _usage_tracker


_log = logging.getLogger(__name__)

EventCallback = Callable[[dict], None]


# ---------------------------------------------------------------------------
# Abstract base class
# ---------------------------------------------------------------------------

class ContextEngine:
    """The pluggable contract. Subclasses override what they need; the
    default impl satisfies every method."""

    name: str = "abstract"

    # ---- Session lifecycle --------------------------------------------

    def on_session_start(self, session_id: str) -> None:
        pass

    def on_session_end(self, session_id: str) -> None:
        pass

    # ---- Per-message ingest -------------------------------------------

    def ingest(self, session_id: str, message: dict) -> None:
        pass

    # ---- Per-turn prepare ---------------------------------------------

    def prepare(self, *,
                agent: Any,
                session: dict,
                history: list[dict],
                model: Any,
                tools: list[Any] | None = None,
                system_prompt: Optional[str] = None,
                tail_tokens: int | None = None,
                clean_history: bool = False,
                head_id: Optional[str] = None,
                audience: str = "own_prompt",
                exclude_live_prompt: bool = True,
                ) -> TurnPrep:
        raise NotImplementedError

    def should_auto_compact(self, prep: TurnPrep) -> bool:
        return False

    # ---- Compaction ----------------------------------------------------

    async def compact(self, *,
                      agent: Any,
                      session_id: str,
                      model: Any,
                      on_event: Optional[EventCallback] = None,
                      previous_summary: Optional[str] = None,
                      user_initiated: bool = False,
                      cancel_event: Optional[threading.Event] = None,
                      keep_recent_tokens: Optional[int] = None,
                      head_id: Optional[str] = None,
                      trigger: Optional[str] = None,
                      ) -> CompactResult:
        raise NotImplementedError

    # ---- Post-turn -----------------------------------------------------

    def after_turn(self,
                   session_id: str,
                   *,
                   usage: dict | None,
                   prep: Optional[TurnPrep] = None,
                   on_event: Optional[EventCallback] = None,
                   ) -> None:
        pass


# ---------------------------------------------------------------------------
# Default implementation — composes the components
# ---------------------------------------------------------------------------

_NO_REDUCTION = "Summary does not reduce context; history unchanged"
_CANCELLED = "Compaction cancelled; history unchanged"


def _turn_branch(session_id: str) -> Optional[str]:
    """The branch of the turn running this compaction, when it is one of
    this conversation's turns."""
    try:
        from openprogram.state.facts import execution as execution_facts
        return execution_facts.turn_branch(session_id)
    except Exception:
        return None


def _model_name(model: Any) -> str:
    """``provider/id`` of the model a summary was written with."""
    model_id = getattr(model, "id", None) or (str(model) if model else "")
    provider = getattr(model, "provider", None)
    return f"{provider}/{model_id}" if provider and model_id else model_id


async def _pre_compact_gate(session_id: str, tokens: int, user_initiated: bool) -> str | None:
    """Ask the ``context.pre_compact`` gates (Claude Code's PreCompact hooks)
    whether this compaction may run; the deny reason, or None to go ahead.
    The gates may run commands, so they are asked off the event loop."""
    from openprogram.runtime.events import get_event_bus, make_event

    event = make_event(
        "context.pre_compact",
        "system",
        {"session_id": session_id, "tokens": tokens,
         "trigger": "manual" if user_initiated else "auto"},
        metadata={"session": session_id},
    )
    outcome = await asyncio.to_thread(get_event_bus().emit_gate, event, 15.0)
    if outcome.allowed:
        return None
    return "Compaction refused by a hook: " + ("; ".join(outcome.reasons) or "no reason given")


def _compaction_audience() -> str:
    """Whom a compaction's input is rendered for: the own-prompt audience,
    without recalled memory while memory is off, so the summary does not
    carry it on (``turn_context.without_recall``). Earlier turns keep what
    they were sent until then."""
    from openprogram.runtime.context.prompt_assembly.turn_context import OWN_PROMPT, without_recall
    from openprogram.runtime.context.scope import memory_readable
    return OWN_PROMPT if memory_readable() else without_recall(OWN_PROMPT)


class DefaultContextEngine(ContextEngine):
    """Production engine. Auto-compact and manual compact with full lifecycle.

    Automatic compaction runs before the next LLM call once the prompt and
    the reply's reserve reach ``context.auto_compact_percent`` of the
    window (80 by default) or ``context.auto_compact_token_limit`` tokens
    (400,000 by default), read at each decision so a change applies live; a
    constructor ``auto_compact_pct`` overrides both.
    """

    name = "default"

    def __init__(self,
                 *,
                 usage_tracker: UsageTracker | None = None,
                 budget_allocator: BudgetAllocator | None = None,
                 summarizer: Summarizer | None = None,
                 persister: Persister | None = None,
                 auto_compact_pct: float | None = None,
                 ):
        self.usage = usage_tracker or _usage_tracker
        self.budgets = budget_allocator or default_allocator
        self.summarizer = summarizer or default_summarizer
        self.persister = persister or default_persister
        self._auto_compact_pct = auto_compact_pct
        self._ingest_spill_meta: dict[str, dict[str, Any]] = {}

    # ---- Lifecycle -----------------------------------------------------

    def on_session_start(self, session_id: str) -> None:
        # Pre-warm the usage cache so the first prepare() doesn't pay
        # the DB-read cost.
        self.usage.get(session_id)

    def on_session_end(self, session_id: str) -> None:
        self._ingest_spill_meta.pop(session_id, None)
        self.usage.on_session_end(session_id)

    def ingest(self, session_id: str, message: dict) -> None:
        if not isinstance(message, dict):
            return None
        edited_paths: list[str] = []
        content = message.get("content")
        role = str(message.get("role") or "").strip().lower()
        # Notify RepoCodeIndex incrementally when file-edit tool results/calls land in context.
        for call in (message.get("tool_calls") or ()) if isinstance(message.get("tool_calls"), list) else ():
            if not isinstance(call, dict):
                continue
            cname = str(call.get("name") or "").strip().lower()
            args = call.get("arguments")
            if cname in {"edit", "write", "apply_patch"} and isinstance(args, dict):
                p = args.get("path") or args.get("file_path") or args.get("filePath") or args.get("target_file")
                if isinstance(p, str) and p.strip():
                    edited_paths.append(p.strip())
        if role in {"tool", "toolresult"}:
            p = message.get("path") or message.get("file_path")
            if isinstance(p, str) and p.strip():
                edited_paths.append(p.strip())
        if edited_paths:
            try:
                from openprogram.host._platform.filesystem import drive_path
                from openprogram.state.code_index import notify_repo_files_changed

                notify_repo_files_changed([drive_path(path) for path in edited_paths])
            except Exception as exc:
                import logging

                logging.getLogger(__name__).debug("context ingest code index notify skipped: %s", exc)
        # Track oversized tool results internally without mutating outbound message dicts.
        text_len = len(content) if isinstance(content, str) else len(str(content or ""))
        if text_len > 8192 and role in {"tool", "toolresult"}:
            meta = self._ingest_spill_meta.setdefault(
                session_id,
                {"spill_candidates": 0, "max_char_len": 0},
            )
            meta["spill_candidates"] += 1
            meta["max_char_len"] = max(meta["max_char_len"], text_len)
            while len(self._ingest_spill_meta) > 512:
                self._ingest_spill_meta.pop(next(iter(self._ingest_spill_meta)), None)
        return None

    # ---- Prepare -------------------------------------------------------

    def prepare(self, *,
                agent: Any,
                session: dict,
                history: list[dict],
                model: Any,
                tools: list[Any] | None = None,
                system_prompt: Optional[str] = None,
                tail_tokens: int | None = None,
                clean_history: bool = False,
                head_id: Optional[str] = None,
                audience: str = "own_prompt",
                exclude_live_prompt: bool = True,
                ) -> TurnPrep:
        decision: list[str] = []
        session_id = (session or {}).get("id") or ""

        # 2-3. Build the LLM input from the DAG — render_context +
        #    render_dag_messages, the same pipeline runtime.exec uses.
        #    ONE pipeline: there is no fallback. A render failure is a
        #    real failure and must surface as a failed turn rather than
        #    silently degrading to a differently-shaped prompt, which is
        #    invisible in production and impossible to debug after the
        #    fact (dag/overview.md §8).
        compacted_history = history
        n_redacted = 0
        tokens_freed = 0
        shown: dict = {}
        agent_messages = self._build_messages_from_dag(
            session_id=session_id,
            history=history,
            model=model,
            tail_tokens=tail_tokens,
            clean_history=clean_history,
            head_id=head_id,
            shown=shown,
            audience=audience,
            exclude_live_prompt=exclude_live_prompt,
        )
        agent_messages = known_messages(agent_messages)
        decision.append("input:dag render")

        # dag/overview.md §7: the caller (dispatcher) assembled the wire
        # prompt already — budget THAT string, never a second assembly.
        # Standalone callers that pass nothing get one built here.
        window = real_context_window(model)
        if system_prompt is None:
            system_prompt = self._build_system_prompt(agent, tools=tools, context_window=window)

        # 4. Allocate budget.
        from openprogram.models.providers.shared.tool_loads import loaded_tools
        from openprogram.runtime import program_host
        provider_tools, _deferred_catalog = program_host.host().split_tools_for_dispatch(
            tools or [], loaded_tools(agent_messages))
        # The history is priced as the request carries it: the rendered
        # messages, with each reply's tool calls and results. The stored
        # rows hold a reply's text only, and a conversation whose replies
        # are mostly tool work (one imported from another agent, its calls
        # kept in the reply) measured a fifth of what was sent, so the
        # turn never compacted and its request was refused as too large.
        budget = self.budgets.allocate(
            context_window=window,
            system_prompt=system_prompt,
            history=agent_messages,
            tools=provider_tools,
            history_tokens=history_tokens(agent_messages),
        )

        # 5. The size by the one rule (``token_accounting.measure``): the
        #    provider's last count of this conversation's request on this
        #    model plus the estimated change since, else the estimate.
        usage = self.usage.get(session_id) if session_id else UsageState()
        from openprogram.runtime.context.token_accounting import measure
        anchor = measure.latest(session_id, model)
        if anchor is not None:
            measure.apply(budget, anchor)
            decision.append("size:anchor+delta")
        else:
            decision.append("size:estimate")

        return TurnPrep(
            system_prompt=system_prompt,
            agent_messages=agent_messages,
            history_dicts=compacted_history,
            budget=budget,
            usage=usage,
            tool_results_redacted=n_redacted,
            tokens_freed_by_microcompact=tokens_freed,
            section_notes=dict(shown.get("section_notes") or {}),
            turn_view=shown.get("turn_view"),
            decision_path=decision,
        )

    @property
    def auto_compact_pct(self) -> float:
        """The share of the window automatic compaction runs at."""
        if self._auto_compact_pct is not None:
            return self._auto_compact_pct
        from openprogram.state.settings import setting_value
        return setting_value("context.auto_compact_percent") / 100

    def should_auto_compact(self, prep: TurnPrep) -> bool:
        if prep.budget_pct >= self.auto_compact_pct:
            return True
        if self._auto_compact_pct is not None:
            return False
        from openprogram.state.settings import setting_value
        limit = setting_value("context.auto_compact_token_limit")
        return bool(limit) and round(prep.budget_pct * prep.context_window) >= limit

    # ---- Compaction ----------------------------------------------------

    @staticmethod
    def _compact_no_op(
        tokens_before: int,
        started: float,
        reason: str,
        extra: str | None = None,
        *,
        held: bool = False,
        nothing_to_cut: bool = False,
    ) -> CompactResult:
        return CompactResult(
            ok=True,
            no_op=True,
            held=held,
            nothing_to_cut=nothing_to_cut,
            tokens_before=tokens_before,
            tokens_after=tokens_before,
            duration_ms=int((time.time() - started) * 1000),
            reason=reason,
            error=extra,
        )

    def _finish_compaction(
        self,
        on_event: Optional[EventCallback],
        *,
        session_id: str,
        user_initiated: bool,
        result: CompactResult,
        trigger: str,
    ) -> CompactResult:
        self._emit_compaction_finished(
            on_event,
            session_id=session_id,
            user_initiated=user_initiated,
            result=result,
            trigger=trigger,
        )
        return result

    @staticmethod
    def _emit_compaction_started(
        on_event: Optional[EventCallback],
        *,
        session_id: str,
        user_initiated: bool,
        trigger: str,
        tokens_before: int,
    ) -> None:
        if on_event:
            on_event({"type": "chat_response", "data": {
                "type": "compaction_started",
                "session_id": session_id,
                "user_initiated": user_initiated,
                # manual, auto, mid_turn, reactive or model_downshift.
                "trigger": trigger,
                "tokens_before": tokens_before,
            }})

    @staticmethod
    def _clm_settings() -> Any:
        """Read live CLM-Epoch compaction settings lazily."""
        from openprogram.state.settings import clm_compaction_settings
        return clm_compaction_settings()

    @staticmethod
    def _effective_memory_readable(graph: Any, head_id: Optional[str]) -> bool:
        """Monotonic memory-readability check combining scope and persisted policy."""
        from openprogram.runtime.context.scope import memory_readable
        if not memory_readable():
            return False
        if graph is None or not head_id or head_id not in getattr(graph, "nodes", {}):
            return True
        from openprogram.state.store.session.reading.summaries import active_summary_for_chain
        from openprogram.state.store.session.reading.visibility import render_spine
        active = active_summary_for_chain(graph, render_spine(graph, head_id))
        if active is not None:
            mp = (getattr(active, "metadata", None) or {}).get("memory_policy")
            if isinstance(mp, dict) and mp.get("mode") == "off":
                return False
        head_mp = (graph.nodes[head_id].metadata or {}).get("memory_policy")
        if isinstance(head_mp, dict) and head_mp.get("mode") == "off":
            return False
        return True

    @staticmethod
    def _load_clm_stage(
        db: Any,
        session_id: str,
        *,
        branch: Optional[str],
        graph: Any,
        head_id: Optional[str],
        mem_ok: bool,
    ) -> tuple[str, str, Any]:
        """Load branch- and epoch-anchored staged pins/notes/prunes safely."""
        from openprogram.runtime.context.compaction.staging import (
            get_stage,
            resolve_branch_and_anchor,
        )
        resolved_branch, resolved_head, prev_anchor, loaded_graph = resolve_branch_and_anchor(
            db, session_id, branch_id=branch, head_id=head_id, graph=graph,
        )
        stage = get_stage(
            session_id,
            branch_id=resolved_branch,
            head_id=resolved_head,
            epoch_anchor=prev_anchor,
            filter_to_chain=True,
            memory_readable=mem_ok,
            graph=loaded_graph,
            db=db,
        )
        return resolved_branch, prev_anchor, stage

    @staticmethod
    def _summary_cap(clm_cfg: Any, staged_notes: str) -> int:
        """Tokens the summary may take of the working state, leaving room for
        the staged notes that ``_merge_staged_notes`` adds to it."""
        cap = int(clm_cfg.clm_max_working_state_tokens)
        return max(cap // 2, cap - _text_tokens(staged_notes))

    @staticmethod
    def _merge_staged_notes(working_state: str, stage: Any) -> str:
        """Guarantee model-staged notes are preserved even if fallback summary omits them."""
        ws = str(working_state or "").strip()
        if stage is None or not getattr(stage, "notes", ()):
            return ws
        staged_md = stage.render_notes_markdown()
        if not staged_md:
            return ws
        if not ws:
            return staged_md
        missing_notes = [n for n in stage.notes if n.text and n.text not in ws]
        if not missing_notes:
            return ws
        from openprogram.runtime.context.compaction.staging import StageManifest
        subset = StageManifest(
            branch_id=stage.branch_id,
            epoch_anchor=stage.epoch_anchor,
            notes=tuple(missing_notes),
        )
        extra = subset.render_notes_markdown()
        return f"{ws}\n\n{extra}" if extra else ws

    def _select_fork_source(
        self,
        *,
        session_id: str,
        history: list[dict],
        view: Any,
        model: Any,
        trigger: str,
        cut_idx: int,
        clm_mode: bool = False,
        staged_notes: str = "",
        max_output_tokens: Optional[int] = None,
    ) -> Any:
        if trigger == "reactive":
            return None
        from openprogram.runtime.context.compaction.fork import fork_source
        from openprogram.runtime.context.compaction.prompts import (
            CLM_FORK_WORKING_STATE_PROMPT,
            FORK_SUMMARY_PROMPT,
        )
        cap = int(getattr(self.summarizer, "max_summary_tokens", 0) or 20_000)
        if clm_mode and max_output_tokens and int(max_output_tokens) > 0:
            cap = min(cap, int(max_output_tokens))
        covered_for_fork = covered_chain_ids(history[:cut_idx]) if cut_idx > 0 else ()
        fork_prompt = CLM_FORK_WORKING_STATE_PROMPT if clm_mode else FORK_SUMMARY_PROMPT
        if clm_mode and staged_notes and staged_notes.strip():
            fork_prompt = (
                fork_prompt
                + "\n\n<staged-notes>\n"
                + staged_notes.strip()
                + "\n</staged-notes>"
            )
        return fork_source(
            session_id,
            getattr(view, "rendered_ids", None) or (),
            model,
            prompt=fork_prompt,
            output_tokens=min(cap, int(getattr(model, "max_tokens", 0) or cap)),
            covered_ids=covered_for_fork,
        )

    async def _run_compaction_summary(
        self,
        *,
        session_id: str,
        history: list[dict],
        view: Any,
        model: Any,
        window: int,
        trigger: str,
        cut_idx: int,
        keep_recent_tokens: Optional[int],
        cancel_event: Optional[threading.Event],
        held_as: Any,
        default_hold: Any,
        started: float,
        tokens_before: int,
        reason: str,
        clm_mode: bool = False,
        staged_notes: str = "",
        max_working_state_tokens: Optional[int] = None,
    ) -> tuple[Any, CompactResult | None]:
        """Select fork source when appropriate and run ``self.summarizer.summarise``."""
        fork = self._select_fork_source(
            session_id=session_id,
            history=history,
            view=view,
            model=model,
            trigger=trigger,
            cut_idx=cut_idx,
            clm_mode=clm_mode,
            staged_notes=staged_notes,
            max_output_tokens=max_working_state_tokens,
        )

        summarise_kwargs: dict[str, Any] = {
            "messages": history,
            "model": model,
            "previous_summary": None,
            "cancel_event": cancel_event,
            "keep_recent_tokens": keep_recent_tokens,
            "context_window": window,
        }
        if fork is not None:
            summarise_kwargs["fork"] = fork
        if clm_mode:
            if _accepts_kwarg(self.summarizer.summarise, "clm_mode"):
                summarise_kwargs["clm_mode"] = True
                if _accepts_kwarg(self.summarizer.summarise, "staged_notes"):
                    summarise_kwargs["staged_notes"] = staged_notes
                if (
                    max_working_state_tokens
                    and _accepts_kwarg(self.summarizer.summarise, "max_tokens_override")
                ):
                    summarise_kwargs["max_tokens_override"] = int(max_working_state_tokens)

        try:
            summary = await self.summarizer.summarise(**summarise_kwargs)
        except asyncio.CancelledError:
            # A Stop closed the summary stream: the turn ends as stopped,
            # not as a failed compaction, and nothing counts toward the hold.
            if cancel_event is not None and cancel_event.is_set():
                return None, self._compact_no_op(tokens_before, started, reason, _CANCELLED)
            raise
        except Exception as error:
            default_hold.failed(held_as, f"{type(error).__name__}: {error}")
            raise

        if cancel_event is not None and cancel_event.is_set():
            return None, self._compact_no_op(tokens_before, started, reason, _CANCELLED)
        if summary.cut_idx <= 0 or summary.summarised_count == 0 or not summary.summary_text:
            if summary.error:
                default_hold.failed(held_as, summary.error)
            return None, self._compact_no_op(tokens_before, started, reason, summary.error)
        return summary, None

    def _validate_clm_epoch_candidate(
        self,
        *,
        db: Any,
        session_id: str,
        model: Any,
        view: Any,
        history: list[dict],
        summary: Any,
        stage: Any,
        clm_cfg: Any,
        mem_ok: bool,
        trigger: str,
        started: float,
        tokens_before: int,
        reason: str,
        held_as: Any,
        default_hold: Any,
    ) -> tuple[list[str], dict, int, Any, CompactResult | None]:
        """Assemble and validate a schema_version=2 Epoch candidate for harness fallback."""
        if not view.unchanged(db, session_id):
            return [], {}, 0, None, self._compact_no_op(
                tokens_before, started, reason,
                "Context changed during compaction; retry with current history",
            )
        if not 0 < summary.cut_idx < len(history):
            return [], {}, 0, None, self._compact_no_op(
                tokens_before, started, reason, "Invalid compaction range",
            )

        from openprogram.runtime.context.compaction.epoch import (
            EpochPayload,
            assemble_epoch_payload,
            find_previous_epoch,
            render_candidate_epoch_messages,
            validate_epoch_commit,
        )

        covered_rows = history[:summary.cut_idx]
        covers = covered_chain_ids(covered_rows)
        restored = self._restored_state(session_id, view, covers)
        merged_ws = self._merge_staged_notes(summary.summary_text, stage)
        pin_requests = stage.to_pin_requests() if stage is not None else ()
        prev_epoch = find_previous_epoch(view.graph, covers)
        covered_tokens = sum(int(row.get("_context_tokens") or 0) for row in covered_rows)

        current_policy = None
        try:
            from openprogram.state.memory.policy import current as current_memory_policy
            current_policy = current_memory_policy()
        except Exception:
            current_policy = None

        payload, _rejected_pins = assemble_epoch_payload(
            graph=view.graph,
            head_id=view.head_id,
            covers_ids=covers,
            working_state=merged_ws,
            pin_requests=pin_requests,
            previous_epoch=prev_epoch,
            restored_state=restored.get("restored_state") or "",
            restored_files=restored.get("restored_files"),
            compaction_mode="harness_summary",
            trigger=trigger,
            model=_model_name(model),
            authored_by="summarizer",
            caller_authority=None,
            covered_rows=covered_rows,
            tokens_before=tokens_before,
            tokens_after=0,
            memory_readable=mem_ok,
            current_memory_policy=current_policy,
            max_working_state_tokens=clm_cfg.clm_max_working_state_tokens,
            max_pinned_tokens=clm_cfg.clm_max_pinned_tokens,
            max_index_epochs=clm_cfg.clm_max_index_epochs,
            rollup_batch_size=clm_cfg.clm_rollup_batch_size,
            truncate_working_state=False,
        )

        first_pred = covered_rows[0].get("predecessor") or None
        candidate_msgs = render_candidate_epoch_messages(
            view.graph,
            view.head_id,
            payload,
            covers,
            predecessor=first_pred,
            audience=view.audience,
            reasoning_for=view.reasoning_for,
        )
        before_render = estimate_history_tokens(view.messages)
        after_render = estimate_history_tokens(candidate_msgs)
        saved = before_render - after_render
        tokens_after = max(0, tokens_before - saved)

        attrs_with_counts = payload.to_attrs()
        attrs_with_counts["tokens_before"] = tokens_before
        attrs_with_counts["tokens_after"] = tokens_after
        attrs_with_counts["tokens_saved"] = max(0, saved)
        measured_payload = EpochPayload.from_node(attrs_with_counts)

        # Harness fallback has already waited until the hard threshold; require
        # genuine shrinkage without discarding valid reductions on small windows.
        harness_min_saved = min(
            int(clm_cfg.clm_min_saved_tokens),
            max(1, int(covered_tokens * 0.10)),
        )
        gate = validate_epoch_commit(
            measured_payload,
            caller_authority=None,
            branch_requires_owner=False,
            tokens_before=before_render,
            tokens_after=after_render,
            covered_tokens=covered_tokens,
            covers_ids=covers,
            trigger=trigger,
            chain_unchanged=True,
            memory_readable=mem_ok,
            max_working_state_tokens=clm_cfg.clm_max_working_state_tokens,
            max_pinned_tokens=clm_cfg.clm_max_pinned_tokens,
            min_saved_tokens=harness_min_saved,
            min_saved_ratio=0.0,
        )
        if not gate.allowed:
            err = _NO_REDUCTION if saved <= 0 else gate.message
            default_hold.failed(held_as, err)
            return [], {}, 0, None, self._compact_no_op(tokens_before, started, reason, err)
        return covers, restored, saved, measured_payload, None

    def _persist_clm_epoch_outcome(
        self,
        *,
        db: Any = None,
        session_id: str,
        model: Any,
        history: list[dict],
        summary: Any,
        covers: list[str],
        restored: dict,
        saved: int,
        payload: Any,
        stage: Any,
        resolved_branch: str,
        prev_anchor: str,
        head_id: Optional[str],
        mem_ok: bool,
        window: int,
        trigger: str,
        reason: str,
        user_initiated: bool,
        tokens_before: int,
        started: float,
        held_as: Any,
        default_hold: Any,
        branch: Optional[str],
        on_event: Optional[EventCallback],
    ) -> CompactResult:
        """Persist a schema_version=2 Epoch node, clear stage atomically, and emit events."""
        covered_count = len(covers)
        tokens_after = max(0, tokens_before - saved)
        staged_prunes_count = len(getattr(stage, "prunes", ()) or ())
        summary_id = self.persister.insert_epoch_node(
            session_id,
            payload=payload,
            cut_idx=summary.cut_idx,
            history=history,
            facts={
                "trigger": trigger,
                "model": _model_name(model),
                "tokens_before": tokens_before,
                "tokens_after": tokens_after,
                "tokens_saved": max(0, saved),
                "summarised_count": covered_count,
                "staged_prunes_count": staged_prunes_count,
                "compacted_at": time.time(),
                "render_role": "user",
            },
            context_window=window,
            restored_state=restored.get("restored_state") or "",
            restored_files=restored.get("restored_files"),
            memory_readable=mem_ok,
            db=db,
        )
        if not summary_id:
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=user_initiated,
                result=self._compact_no_op(
                    tokens_before, started, reason, "insert_epoch_node returned None",
                ),
                trigger=trigger,
            )

        # Clear staged pins/notes/prunes atomically only after epoch persistence succeeds.
        try:
            from openprogram.runtime.context.compaction.staging import clear_stage
            clear_stage(
                session_id,
                branch_id=resolved_branch,
                head_id=head_id,
                epoch_anchor=prev_anchor,
                db=db,
            )
        except Exception:
            _log.warning("failed to clear CLM stage after epoch %s", summary_id, exc_info=True)

        default_hold.done(held_as)
        if user_initiated:
            default_hold.clear_for(session_id, model)
        from openprogram.runtime.context.token_accounting import measure
        measure.forget(session_id, branch_id=branch)
        from openprogram.runtime.context.compaction import fork
        fork.forget(session_id, anchor_ids=[row.get("id") for row in history])
        from openprogram.models.usage.prefix_fingerprint import expect_clm_epoch_commit
        expect_clm_epoch_commit(session_id)

        self.usage.record_compaction(session_id)

        result = self._finish_compaction(
            on_event,
            session_id=session_id,
            user_initiated=user_initiated,
            result=CompactResult(
                ok=True,
                summary_text=summary.summary_text,
                summary_id=summary_id,
                summarised_count=covered_count,
                summarised_tokens=summary.summarised_tokens,
                tokens_before=tokens_before,
                tokens_after=tokens_after,
                duration_ms=int((time.time() - started) * 1000),
                used_previous_summary=any(m.get("covers_ids") for m in history[:summary.cut_idx]),
                reason=("manual" if user_initiated
                        else ("recovered" if summary.fell_back_to_structural else "auto")),
                error=summary.error,
                fell_back_to_structural=summary.fell_back_to_structural,
            ),
            trigger=trigger,
        )

        if result.ok:
            from openprogram.state.memory.writing import note_compacted
            note_compacted(session_id)
        from openprogram.runtime.events import emit_safe
        emit_safe("context.compacted", "system",
                  {"ok": result.ok,
                   "tokens_before": result.tokens_before,
                   "tokens_after": result.tokens_after,
                   "reason": result.reason,
                   "trigger": "manual" if result.reason == "manual" else "auto",
                   "schema_version": 2,
                   "compaction_mode": "harness_summary"},
                  {"session": session_id})
        return result

    def _validate_compaction_reduction(
        self,
        *,
        db: Any,
        session_id: str,
        view: Any,
        history: list[dict],
        summary: Any,
        started: float,
        tokens_before: int,
        reason: str,
        held_as: Any,
        default_hold: Any,
    ) -> tuple[list[str], dict, int, CompactResult | None]:
        """Verify the branch did not move and the summary strictly shrinks the render."""
        if not view.unchanged(db, session_id):
            return [], {}, 0, self._compact_no_op(
                tokens_before, started, reason,
                "Context changed during compaction; retry with current history",
            )
        if not 0 < summary.cut_idx < len(history):
            return [], {}, 0, self._compact_no_op(
                tokens_before, started, reason, "Invalid compaction range",
            )
        covers = covered_chain_ids(history[:summary.cut_idx])
        restored = self._restored_state(session_id, view, covers)
        candidate = view.candidate_messages(
            summary.summary_text, summary.cut_idx, restored.get("restored_state") or "",
        )
        saved = estimate_history_tokens(view.messages) - estimate_history_tokens(candidate)
        if saved <= 0:
            default_hold.failed(held_as, _NO_REDUCTION)
            return [], {}, 0, self._compact_no_op(tokens_before, started, reason, _NO_REDUCTION)
        return covers, restored, saved, None

    def _persist_compaction_outcome(
        self,
        *,
        db: Any = None,
        session_id: str,
        model: Any,
        history: list[dict],
        summary: Any,
        covers: list[str],
        restored: dict,
        saved: int,
        window: int,
        trigger: str,
        reason: str,
        user_initiated: bool,
        tokens_before: int,
        started: float,
        held_as: Any,
        default_hold: Any,
        branch: str,
        on_event: Optional[EventCallback],
    ) -> CompactResult:
        """Write the summary node, reset holds/anchors, record usage, and emit events."""
        covered_count = len(covers)
        tokens_after = max(0, tokens_before - saved)
        summary_id = self.persister.insert_summary_node(
            session_id,
            summary_text=summary.summary_text,
            cut_idx=summary.cut_idx,
            history=history,
            facts={
                "trigger": trigger,
                "model": _model_name(model),
                "tokens_before": tokens_before,
                "tokens_after": tokens_after,
                "summarised_count": covered_count,
                "compacted_at": time.time(),
                # Given to the model as context, not as its own words
                # (Codex, Pi, OpenCode, Claude Code all do).
                "render_role": "user",
            },
            context_window=window,
            db=db,
            **restored,
        )
        if not summary_id:
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=user_initiated,
                result=self._compact_no_op(
                    tokens_before, started, reason, "insert_summary_node returned None",
                ),
                trigger=trigger,
            )
        default_hold.done(held_as)
        if user_initiated:
            default_hold.clear_for(session_id, model)
        from openprogram.runtime.context.token_accounting import measure
        measure.forget(session_id, branch_id=branch)
        # The chain's last request holds what the summary now stands in for.
        from openprogram.runtime.context.compaction import fork
        fork.forget(session_id, anchor_ids=[row.get("id") for row in history])
        from openprogram.models.usage.prefix_fingerprint import expect_break
        expect_break(session_id, "compaction")

        self.usage.record_compaction(session_id)

        result = self._finish_compaction(
            on_event,
            session_id=session_id,
            user_initiated=user_initiated,
            result=CompactResult(
                ok=True,
                summary_text=summary.summary_text,
                summary_id=summary_id,
                summarised_count=covered_count,
                summarised_tokens=summary.summarised_tokens,
                tokens_before=tokens_before,
                tokens_after=tokens_after,
                duration_ms=int((time.time() - started) * 1000),
                used_previous_summary=any(m.get("covers_ids") for m in history[:summary.cut_idx]),
                reason=("manual" if user_initiated
                        else ("recovered" if summary.fell_back_to_structural else "auto")),
                error=summary.error,
                fell_back_to_structural=summary.fell_back_to_structural,
            ),
            trigger=trigger,
        )

        # 事件层 tap（懒 import 防循环）。emit_safe 自己吞异常，无需再包一层。
        if result.ok:
            # The summarised turns leave the model's view: memory writes
            # them from the next turn on (memory.writer.trigger).
            from openprogram.state.memory.writing import note_compacted
            note_compacted(session_id)
        from openprogram.runtime.events import emit_safe
        emit_safe("context.compacted", "system",
                  {"ok": result.ok,
                   "tokens_before": result.tokens_before,
                   "tokens_after": result.tokens_after,
                   "reason": result.reason,
                   "trigger": "manual" if result.reason == "manual" else "auto"},
                  {"session": session_id})
        return result

    @timed_compaction
    async def compact(self, *,
                      agent: Any,
                      session_id: str,
                      model: Any,
                      on_event: Optional[EventCallback] = None,
                      previous_summary: Optional[str] = None,
                      user_initiated: bool = False,
                      cancel_event: Optional[threading.Event] = None,
                      keep_recent_tokens: Optional[int] = None,
                      head_id: Optional[str] = None,
                      trigger: Optional[str] = None,
                      ) -> CompactResult:
        """Summarise the older part of one chain into a summary node.

        ``head_id`` is the tip of the chain to compact; the caller names it,
        so a compaction never lands on a branch it did not read (``None``
        reads the session's head once, when the view is loaded).
        ``cancel_event`` stops the summary request mid-stream; nothing is
        written then. ``trigger`` names why it ran (``manual``, ``auto``,
        ``reactive``) on the node; it defaults from ``user_initiated``.
        """
        started = time.time()
        reason = "auto" if not user_initiated else "manual"
        trigger = trigger or reason
        # Asked before the chain is read: a turn over the threshold asks after
        # each of its steps, and rendering a long chain is most of the work.
        from openprogram.runtime.context.compaction.hold import default_hold, hold_key
        branch = _turn_branch(session_id)
        held_as = hold_key(session_id, model, branch)
        held = None if (user_initiated or trigger == "reactive") else default_hold.held(held_as)
        if held is not None:
            result = self._compact_no_op(0, started, reason, held, held=True)
            if trigger == "mid_turn":
                return result  # nothing started, and the next step asks again
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=user_initiated,
                result=result, trigger=trigger,
            )

        db = session_database.turn_store(session_id)
        # §4 step 1: compaction consumes the RENDERED view — active
        # summary first, then the kept turns — so a re-compaction eats
        # "previous summary + more turns" instead of re-summarising raw
        # turns the previous summary already covers.
        from openprogram.runtime.context.compaction.view import load_compaction_view
        view = load_compaction_view(db, session_id, head_id, audience=_compaction_audience())
        history = view.history
        tokens_before = self._occupancy_tokens(session_id, history, head_id=view.head_id, model=model)
        _ = previous_summary  # Active branch summary is already embedded in rendered history.

        cancelled = cancel_event is not None and cancel_event.is_set()
        if len(history) < 4 or cancelled:
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=user_initiated,
                result=self._compact_no_op(tokens_before, started, reason, nothing_to_cut=not cancelled),
                trigger=trigger,
            )

        window = real_context_window(model) or 0
        cut = self.summarizer.find_cut_index(
            history, keep_recent_tokens=keep_recent_tokens, context_window=window,
        )
        if cut <= self.summarizer.protect_first_n:
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=user_initiated,
                result=self._compact_no_op(tokens_before, started, reason, nothing_to_cut=True),
                trigger=trigger,
            )

        denied = await _pre_compact_gate(session_id, tokens_before, user_initiated)
        if denied is not None:
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=user_initiated,
                result=self._compact_no_op(tokens_before, started, reason, denied),
                trigger=trigger,
            )

        self._emit_compaction_started(
            on_event, session_id=session_id, user_initiated=user_initiated,
            trigger=trigger, tokens_before=tokens_before,
        )

        clm_cfg = self._clm_settings()
        use_clm_v2 = (
            clm_cfg.compaction_mode in ("clm_epoch", "clm_immediate")
            and getattr(view, "graph", None) is not None
        )
        resolved_branch = branch or "main"
        prev_anchor = "root"
        stage = None
        staged_notes = ""
        mem_ok = True
        if use_clm_v2:
            mem_ok = self._effective_memory_readable(view.graph, view.head_id)
            try:
                resolved_branch, prev_anchor, stage = self._load_clm_stage(
                    db, session_id, branch=branch, graph=view.graph,
                    head_id=view.head_id, mem_ok=mem_ok,
                )
                staged_notes = stage.render_notes_markdown() if stage is not None else ""
            except Exception:
                _log.warning("CLM stage load skipped during fallback compaction for %s",
                             session_id, exc_info=True)

        summary, early = await self._run_compaction_summary(
            session_id=session_id, history=history, view=view, model=model, window=window,
            trigger=trigger, cut_idx=cut, keep_recent_tokens=keep_recent_tokens, cancel_event=cancel_event,
            held_as=held_as, default_hold=default_hold, started=started,
            tokens_before=tokens_before, reason=reason,
            clm_mode=use_clm_v2, staged_notes=staged_notes,
            max_working_state_tokens=self._summary_cap(clm_cfg, staged_notes) if use_clm_v2 else None,
        )
        if early is not None:
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=user_initiated,
                result=early, trigger=trigger,
            )

        if use_clm_v2:
            covers, restored, saved, payload, invalid = self._validate_clm_epoch_candidate(
                db=db, session_id=session_id, model=model, view=view, history=history,
                summary=summary, stage=stage, clm_cfg=clm_cfg, mem_ok=mem_ok,
                trigger=trigger, started=started, tokens_before=tokens_before,
                reason=reason, held_as=held_as, default_hold=default_hold,
            )
            if invalid is not None:
                return self._finish_compaction(
                    on_event, session_id=session_id, user_initiated=user_initiated,
                    result=invalid, trigger=trigger,
                )
            return self._persist_clm_epoch_outcome(
                db=db, session_id=session_id, model=model, history=history, summary=summary,
                covers=covers, restored=restored, saved=saved, payload=payload, stage=stage,
                resolved_branch=resolved_branch, prev_anchor=prev_anchor, head_id=view.head_id,
                mem_ok=mem_ok, window=window, trigger=trigger, reason=reason,
                user_initiated=user_initiated, tokens_before=tokens_before, started=started,
                held_as=held_as, default_hold=default_hold, branch=branch, on_event=on_event,
            )

        covers, restored, saved, invalid = self._validate_compaction_reduction(
            db=db, session_id=session_id, view=view, history=history, summary=summary,
            started=started, tokens_before=tokens_before, reason=reason,
            held_as=held_as, default_hold=default_hold,
        )
        if invalid is not None:
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=user_initiated,
                result=invalid, trigger=trigger,
            )

        return self._persist_compaction_outcome(
            db=db, session_id=session_id, model=model, history=history, summary=summary,
            covers=covers, restored=restored, saved=saved, window=window, trigger=trigger,
            reason=reason, user_initiated=user_initiated, tokens_before=tokens_before,
            started=started, held_as=held_as, default_hold=default_hold, branch=branch,
            on_event=on_event,
        )

    def _prepare_intra_turn_context(
        self,
        *,
        db: Any,
        session_id: str,
        head_id: Optional[str],
        branch_id: Optional[str],
        model: Any,
        trigger: str,
    ) -> tuple[Any, Any, Any, Any, bool, str, str, Any, str]:
        """Sync setup for ``compact_intra_turn`` (avoids async-loop import hits)."""
        from openprogram.runtime.context.compaction.hold import default_hold, hold_key
        from openprogram.state.store.session.session_node_writer import SessionNodeWriter

        clm_cfg = self._clm_settings()
        held_as = hold_key(session_id, model, branch_id)
        held = None if trigger == "reactive" else default_hold.held(held_as)
        graph = SessionNodeWriter(db, session_id).load()
        mem_ok = self._effective_memory_readable(graph, head_id)
        resolved_branch, prev_anchor, stage = self._load_clm_stage(
            db, session_id, branch=branch_id, graph=graph, head_id=head_id, mem_ok=mem_ok,
        )
        staged_notes = stage.render_notes_markdown() if stage is not None else ""
        return (
            clm_cfg, default_hold, held_as, held,
            mem_ok, resolved_branch, prev_anchor, stage, staged_notes,
        )

    def _persist_intra_turn_epoch(
        self,
        *,
        db: Any,
        session_id: str,
        model: Any,
        head_id: Optional[str],
        covers_ids: list[str],
        predecessor: Optional[str],
        previous_epoch: Any,
        summary_text: str,
        cut_tokens: int,
        tokens_before: int,
        stage: Any,
        clm_cfg: Any,
        mem_ok: bool,
        resolved_branch: str,
        prev_anchor: str,
        branch_id: Optional[str],
        trigger: str,
        started: float,
        held_as: Any,
        default_hold: Any,
        on_event: Optional[EventCallback],
    ) -> CompactResult:
        """Assemble, validate, and persist an intra-turn Epoch v2 node."""
        from openprogram.runtime.context.compaction.epoch import (
            EpochPayload,
            assemble_epoch_payload,
            render_epoch_v2,
            validate_epoch_commit,
        )
        from openprogram.runtime.context.compaction.restore import restored as build_restored
        from openprogram.runtime.context.compaction.staging import clear_stage
        from openprogram.runtime.context.token_accounting import measure
        from openprogram.runtime.context.token_accounting.tokens import _text_tokens
        from openprogram.state.store.session.session_node_writer import SessionNodeWriter

        graph = SessionNodeWriter(db, session_id).load()
        window = real_context_window(model) or 0
        merged_ws = self._merge_staged_notes(summary_text, stage)
        pin_requests = stage.to_pin_requests() if stage is not None else ()

        restored_text, restored_files = "", None
        try:
            restored_text, restored_files = build_restored(session_id, graph, head_id, covers_ids)
        except Exception:
            _log.warning("restored state left out of intra-turn epoch for %s", session_id, exc_info=True)

        current_policy = None
        try:
            from openprogram.state.memory.policy import current as current_memory_policy
            current_policy = current_memory_policy()
        except Exception:
            current_policy = None

        payload, _rejected = assemble_epoch_payload(
            graph=graph,
            head_id=head_id,
            covers_ids=covers_ids,
            working_state=merged_ws,
            pin_requests=pin_requests,
            previous_epoch=previous_epoch,
            restored_state=restored_text,
            restored_files=restored_files,
            compaction_mode="harness_summary",
            trigger=trigger,
            model=_model_name(model),
            authored_by="summarizer",
            caller_authority=None,
            tokens_before=tokens_before,
            tokens_after=0,
            memory_readable=mem_ok,
            current_memory_policy=current_policy,
            max_working_state_tokens=clm_cfg.clm_max_working_state_tokens,
            max_pinned_tokens=clm_cfg.clm_max_pinned_tokens,
            max_index_epochs=clm_cfg.clm_max_index_epochs,
            rollup_batch_size=clm_cfg.clm_rollup_batch_size,
            truncate_working_state=False,
        )

        rendered_epoch_tokens = _text_tokens(render_epoch_v2(payload, epoch_id="intra_turn_candidate"))
        saved = cut_tokens - rendered_epoch_tokens
        tokens_after = max(0, tokens_before - max(0, saved))

        attrs_with_counts = payload.to_attrs()
        attrs_with_counts["tokens_before"] = tokens_before
        attrs_with_counts["tokens_after"] = tokens_after
        attrs_with_counts["tokens_saved"] = max(0, saved)
        measured_payload = EpochPayload.from_node(attrs_with_counts)

        harness_min_saved = min(
            int(clm_cfg.clm_min_saved_tokens),
            max(1, int(cut_tokens * 0.10)),
        )
        gate = validate_epoch_commit(
            measured_payload,
            caller_authority=None,
            branch_requires_owner=False,
            tokens_before=cut_tokens,
            tokens_after=rendered_epoch_tokens,
            covered_tokens=cut_tokens,
            covers_ids=covers_ids,
            trigger=trigger,
            chain_unchanged=True,
            memory_readable=mem_ok,
            max_working_state_tokens=clm_cfg.clm_max_working_state_tokens,
            max_pinned_tokens=clm_cfg.clm_max_pinned_tokens,
            min_saved_tokens=harness_min_saved,
            min_saved_ratio=0.0,
        )
        if not gate.allowed:
            err = _NO_REDUCTION if saved <= 0 else gate.message
            default_hold.failed(held_as, err)
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=False,
                result=self._compact_no_op(tokens_before, started, "auto", err),
                trigger=trigger,
            )

        summary_id = self.persister.insert_epoch_node(
            session_id,
            payload=measured_payload,
            covers_ids=covers_ids,
            predecessor=predecessor,
            facts={
                "trigger": trigger,
                "scope": "intra_turn",
                "model": _model_name(model),
                "tokens_before": tokens_before,
                "tokens_after": tokens_after,
                "tokens_saved": max(0, saved),
                "summarised_count": len(covers_ids),
                "staged_prunes_count": len(getattr(stage, "prunes", ()) or ()),
                "compacted_at": time.time(),
                "render_role": "user",
            },
            context_window=window,
            restored_state=restored_text,
            restored_files=restored_files,
            memory_readable=mem_ok,
            db=db,
        )
        if not summary_id:
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=False,
                result=self._compact_no_op(
                    tokens_before, started, "auto", "insert_epoch_node returned None",
                ),
                trigger=trigger,
            )

        try:
            clear_stage(
                session_id,
                branch_id=resolved_branch,
                head_id=head_id,
                epoch_anchor=prev_anchor,
                db=db,
            )
        except Exception:
            _log.warning("failed to clear CLM stage after intra-turn epoch %s", summary_id, exc_info=True)

        default_hold.done(held_as)
        measure.forget(session_id, branch_id=branch_id)
        from openprogram.runtime.context.compaction import fork
        fork.forget(session_id, anchor_ids=covers_ids)
        from openprogram.models.usage.prefix_fingerprint import expect_clm_epoch_commit
        expect_clm_epoch_commit(session_id)
        self.usage.record_compaction(session_id)

        result = self._finish_compaction(
            on_event,
            session_id=session_id,
            user_initiated=False,
            result=CompactResult(
                ok=True,
                summary_text=merged_ws,
                summary_id=summary_id,
                summarised_count=len(covers_ids),
                summarised_tokens=cut_tokens,
                tokens_before=tokens_before,
                tokens_after=tokens_after,
                duration_ms=int((time.time() - started) * 1000),
                used_previous_summary=previous_epoch is not None,
                reason="auto",
            ),
            trigger=trigger,
        )
        if result.ok:
            from openprogram.state.memory.writing import note_compacted
            note_compacted(session_id)
        from openprogram.runtime.events import emit_safe
        emit_safe("context.compacted", "system",
                  {"ok": result.ok,
                   "tokens_before": result.tokens_before,
                   "tokens_after": result.tokens_after,
                   "reason": result.reason,
                   "trigger": trigger,
                   "scope": "intra_turn",
                   "schema_version": 2,
                   "compaction_mode": "harness_summary"},
                  {"session": session_id})
        return result

    async def compact_intra_turn(
        self,
        *,
        session_id: str,
        model: Any,
        cut_messages: list[Any],
        covers_ids: list[str],
        head_id: Optional[str],
        predecessor: Optional[str] = None,
        previous_epoch: Any = None,
        previous_summary_text: Optional[str] = None,
        tokens_before: int = 0,
        branch_id: Optional[str] = None,
        trigger: str = "mid_turn",
        on_event: Optional[EventCallback] = None,
        cancel_event: Optional[threading.Event] = None,
        db: Any = None,
    ) -> CompactResult:
        """Compact completed earlier tool rounds inside one active turn into a
        durable ``schema_version=2`` Epoch node with explicit ``covers_ids``."""
        started = time.time()
        if not cut_messages or not covers_ids:
            return self._compact_no_op(tokens_before, started, "auto", nothing_to_cut=True)
        if cancel_event is not None and cancel_event.is_set():
            return self._compact_no_op(tokens_before, started, "auto", _CANCELLED)

        store = db if db is not None else session_database.turn_store(session_id)
        (
            clm_cfg, default_hold, held_as, held,
            mem_ok, resolved_branch, prev_anchor, stage, staged_notes,
        ) = self._prepare_intra_turn_context(
            db=store,
            session_id=session_id,
            head_id=head_id,
            branch_id=branch_id,
            model=model,
            trigger=trigger,
        )
        if clm_cfg.compaction_mode == "classic":
            return self._compact_no_op(tokens_before, started, "auto", nothing_to_cut=True)
        if held is not None:
            return self._compact_no_op(tokens_before, started, "auto", held, held=True)

        cut_tokens = estimate_history_tokens(cut_messages)
        if previous_summary_text and previous_summary_text.strip():
            cut_tokens += _text_tokens(previous_summary_text)
        self._emit_compaction_started(
            on_event, session_id=session_id, user_initiated=False,
            trigger=trigger, tokens_before=tokens_before or cut_tokens,
        )
        intra_kwargs: dict[str, Any] = {
            "messages": cut_messages,
            "model": model,
            "previous_summary": previous_summary_text,
            "staged_notes": staged_notes,
            "cancel_event": cancel_event,
        }
        if _accepts_kwarg(self.summarizer.summarise_intra_turn, "max_tokens_override"):
            intra_kwargs["max_tokens_override"] = self._summary_cap(clm_cfg, staged_notes)
        try:
            summary_text = await self.summarizer.summarise_intra_turn(**intra_kwargs)
        except asyncio.CancelledError:
            if cancel_event is not None and cancel_event.is_set():
                return self._finish_compaction(
                    on_event, session_id=session_id, user_initiated=False,
                    result=self._compact_no_op(tokens_before, started, "auto", _CANCELLED),
                    trigger=trigger,
                )
            raise
        except Exception as error:
            default_hold.failed(held_as, f"{type(error).__name__}: {error}")
            raise

        if cancel_event is not None and cancel_event.is_set():
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=False,
                result=self._compact_no_op(tokens_before, started, "auto", _CANCELLED),
                trigger=trigger,
            )
        if not summary_text or not summary_text.strip():
            err = "Intra-turn summary was empty"
            default_hold.failed(held_as, err)
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=False,
                result=self._compact_no_op(tokens_before, started, "auto", err),
                trigger=trigger,
            )

        return self._persist_intra_turn_epoch(
            db=store,
            session_id=session_id,
            model=model,
            head_id=head_id,
            covers_ids=covers_ids,
            predecessor=predecessor,
            previous_epoch=previous_epoch,
            summary_text=summary_text,
            cut_tokens=cut_tokens,
            tokens_before=tokens_before or cut_tokens,
            stage=stage,
            clm_cfg=clm_cfg,
            mem_ok=mem_ok,
            resolved_branch=resolved_branch,
            prev_anchor=prev_anchor,
            branch_id=branch_id,
            trigger=trigger,
            started=started,
            held_as=held_as,
            default_hold=default_hold,
            on_event=on_event,
        )

    @staticmethod
    def _restored_state(session_id: str, view: Any, covers: list[str]) -> dict:
        """The working state written after the summary and the file lists
        kept with it (compaction/restore.py). A summary is worth keeping
        without them, so a failure leaves them out."""
        try:
            from openprogram.runtime.context.compaction.restore import restored
            text, files = restored(session_id, view.graph, view.head_id, covers)
            return {"restored_state": text, "restored_files": files}
        except Exception:
            _log.warning("restored state left out of the summary for %s", session_id, exc_info=True)
            return {}

    # ---- Post-turn -----------------------------------------------------

    def after_turn(self,
                   session_id: str,
                   *,
                   usage: dict | None,
                   prep: Optional[TurnPrep] = None,
                   on_event: Optional[EventCallback] = None,
                   ) -> None:
        # Feed real numbers back into the tracker.
        # prep/on_event stay on the dispatcher contract; they are unused here.
        _ = (prep, on_event)
        self.usage.record_turn(session_id, usage=usage)

    # ---- Internals -----------------------------------------------------

    def _build_system_prompt(self, agent: Any, *, tools: Any = None, context_window: int | None = None) -> str:
        from openprogram.runtime.context.prompt_assembly.components import build_system_prompt
        return build_system_prompt(agent, tools=tools, context_window=context_window)

    @staticmethod
    def _resolve_dag_head(
        db: Any,
        graph: Any,
        *,
        session_id: str,
        history: list[dict],
        head_id: Optional[str],
        exclude_live_prompt: bool,
    ) -> Optional[str]:
        """Resolve which node id to render history from, excluding the live turn."""
        if not exclude_live_prompt:
            return head_id
        session = db.get_session(session_id) or {}
        tip = head_id or session.get("head_id")
        if not tip or tip in graph.retracted:
            tip = next((row["id"] for row in reversed(history or []) if row.get("id")), None)
        seen: set[str] = set()
        while tip and tip not in seen:
            seen.add(tip)
            n = graph.nodes.get(tip)
            if n is None:
                return None
            if n.is_user():
                return n.predecessor   # render from before the live prompt
            if (
                n.is_llm()
                and not (n.output or "").strip()
                and (n.metadata or {}).get("function") != "attach"
                and not any(call.is_code() and call.id not in graph.retracted for call in graph.called_by(tip))
            ):
                tip = n.predecessor    # in-flight assistant placeholder
                continue
            return tip                 # completed reply — nothing to exclude
        return None

    @one_reading()
    def _build_messages_from_dag(
        self,
        *,
        session_id: str,
        history: list[dict],
        model: Any,
        tail_tokens: int | None = None,
        clean_history: bool = False,
        head_id: Optional[str] = None,
        shown: Optional[dict] = None,
        audience: str = "own_prompt",
        exclude_live_prompt: bool = True,
    ) -> list:
        """Build provider Message[] via render_context + render_dag_messages —
        the SAME context pipeline runtime.exec uses (dag/overview.md
        step 4). Chat thus reads context from the one DAG, frame=-1
        (top-level: all in-frame → full accumulation).

        The engine does exactly what §6 leaves it: resolve the head,
        call render_context, hand the result to render_dag_messages.
        Branch isolation is render_context's own walk — no set
        intersection, no caller-based re-admission patch here.

        The one thing still resolved locally is WHICH head to render
        from. agent_loop re-adds the just-persisted user message as the
        live prompt, so rendering from the literal branch tip would feed
        the model that message twice. The tip at prepare() time is the
        in-flight assistant PLACEHOLDER (dispatcher step 3b writes it and
        moves head before the loop runs), giving the shape
        ``[..., userN, placeholderN]``; walk back past the placeholder
        and past userN, and render from what precedes them. See
        test_retry_branch_isolation.py.

        ``tail_tokens`` bounds the rendered conversation to the summary and
        the latest steps (context/session_dag/tail.py), for a turn that must stay small
        without compacting.

        ``head_id`` is the tip of the branch a turn runs on when that is not
        the selected branch (a turn beside it); otherwise the selected
        branch's tip is read.

        ``clean_history`` is a run that starts from nothing (a scheduled
        task, a clean Job or sub-agent): the conversation it sits in is not
        its context.

        ``shown``, when given, receives what the render shows that the
        caller decides on: ``section_notes``, the last note of each section
        in it, and ``turn_view``, what it shows of earlier dates, plan-mode
        and Goal notes and todo use (``context.prompt_assembly.turn_context``).

        ``audience`` is who the request is for (``context.prompt_assembly.turn_context``): a
        conversation turn's own request shows the section notes beside
        earlier messages; the default, a call with its own prompt, does not.

        Raises on failure → prepare() catches and falls back to _assemble.
        """
        if clean_history:
            return []
        if not session_id:
            raise RuntimeError("dag render path requires session_id")
        from openprogram.state.store.session.reading.visibility import render_context
        from openprogram.runtime.context.session_dag.render import (
            active_epoch_media_ids,
            prune_abandoned_turns,
            render_dag_messages,
            resolve_session_directory,
        )
        from openprogram.state.store.session.session_node_writer import SessionNodeWriter, load_unfrozen

        db = session_database.turn_store(session_id)
        # Read once, here: a copy of every node costs as much as the render.
        graph = load_unfrozen(SessionNodeWriter(db, session_id))
        head_id = self._resolve_dag_head(
            db, graph, session_id=session_id, history=history,
            head_id=head_id, exclude_live_prompt=exclude_live_prompt,
        )

        read_ids = (
            render_context(graph, head_id=head_id, frame_entry_seq=-1)
            if head_id and head_id in graph.nodes else []
        )

        active_context = Context.current()
        if active_context is not None:
            read_ids = select_history(active_context, graph, read_ids)

        # Drop abandoned empty assistant turns while preserving tool-owning or attach nodes.
        read_ids = prune_abandoned_turns(graph, read_ids)

        # Substitute persisted intra-turn Epoch v2 nodes for covered tool-call
        # nodes so Turn 2+ and resumed turns never re-flood compacted tool rounds.
        read_ids = _apply_intra_turn_epochs(graph, read_ids)

        omitted = False
        if tail_tokens is not None:
            from openprogram.runtime.context.session_dag.tail import bounded_tail
            read_ids, omitted = bounded_tail(graph, read_ids, tail_tokens)

        session_directory = resolve_session_directory(db, session_id)
        pinned_media, media_aged_now = active_epoch_media_ids(graph, read_ids)
        if media_aged_now:
            try:
                from openprogram.models.usage.prefix_fingerprint import expect_break

                expect_break(session_id, "media_aged")
            except Exception:
                _log.debug("media_aged break not announced for %s", session_id, exc_info=True)
        messages = render_dag_messages(graph, read_ids, session_directory,
                                       reasoning_for=model, audience=audience,
                                       pinned_media_ids=pinned_media)
        if shown is not None:
            from openprogram.runtime.context.prompt_assembly.turn_context import last_sections, turn_view
            shown["section_notes"] = last_sections(graph, read_ids, audience)
            shown["turn_view"] = turn_view(graph, read_ids)
        if omitted:
            messages = self._with_omitted_note(graph, read_ids, messages)
        return messages

    @staticmethod
    def _with_omitted_note(graph: Any, read_ids: list[str], messages: list) -> list:
        """Say that older messages were left out, right before the kept tail.

        A summary renders first as one assistant message, so the note goes
        after it. Being a user message, it also keeps a tail that starts on
        a reply from opening the request with an assistant message.
        """
        import time

        from openprogram.models.providers.types import TextContent, UserMessage
        from openprogram.state.store.session.reading.summaries import is_summary
        from openprogram.runtime.context.session_dag.tail import OMITTED_NOTE

        first = read_ids[0] if read_ids else None
        position = 1 if (first in graph.nodes
                         and is_summary(graph.nodes[first])) else 0
        note = UserMessage(
            role="user",
            content=[TextContent(type="text", text=OMITTED_NOTE)],
            timestamp=int(time.time() * 1000),
        )
        return [*messages[:position], note, *messages[position:]]

    def _estimate(self, history: list[dict]) -> int:
        from openprogram.runtime.context.token_accounting.tokens import estimate_history_tokens
        return estimate_history_tokens(history)

    def _occupancy_tokens(self, session_id: str, history: list[dict],
                          *, head_id: Optional[str] = None, model: Any = None) -> int:
        """Same total the ring and /context panel use for the chain ending
        at ``head_id`` (rendered view): its estimate plus the conversation's
        last count's difference on ``model`` (``token_accounting.measure``)."""
        try:
            from openprogram.runtime.context.token_accounting import measure
            from openprogram.runtime.context.token_accounting.session_stats import estimate_total_used
            total, _ = estimate_total_used(session_id, head_id)
            if total > 0:
                return measure.request_size(int(total), measure.latest(session_id, model))
        except Exception:
            _log.debug(
                "occupancy estimate fell back to history tokens",
                exc_info=True,
            )
        return self._estimate(history)

    def _emit_compaction_finished(
        self,
        on_event: Optional[EventCallback],
        *,
        session_id: str,
        user_initiated: bool,
        result: CompactResult,
        trigger: Optional[str] = None,
    ) -> None:
        if not on_event:
            return
        on_event({"type": "chat_response", "data": {
            "type": "compaction_failed" if (result.error and not result.held) else "compaction_finished",
            "error": result.error,
            "session_id": session_id,
            "user_initiated": user_initiated,
            "trigger": trigger,
            # A stop is not a failure; the surfaces word it differently.
            "cancelled": result.error == _CANCELLED,
            "held": result.held,
            "no_op": result.no_op,
            "summary_id": result.summary_id,
            "summarised_count": result.summarised_count,
            "summarised_tokens": result.summarised_tokens,
            "tokens_before": result.tokens_before,
            "tokens_after": result.tokens_after,
            "duration_ms": result.duration_ms,
            "fell_back_to_structural": result.fell_back_to_structural,
            "used_previous_summary": result.used_previous_summary,
        }})


# ---------------------------------------------------------------------------
# Plugin registry — config-driven engine selection (Hermes-style)
# ---------------------------------------------------------------------------

CONTEXT_ENGINE_REGISTRY: dict[str, ContextEngine] = {}


def register_engine(engine: ContextEngine) -> ContextEngine:
    CONTEXT_ENGINE_REGISTRY[engine.name] = engine
    return engine


def get_engine(name: str | None = None) -> ContextEngine:
    if name and name in CONTEXT_ENGINE_REGISTRY:
        return CONTEXT_ENGINE_REGISTRY[name]
    return default_engine


def resolve_engine_for(agent: Any) -> ContextEngine:
    """The engine for ``agent``: its ``context_engine`` attribute, else
    ``context.engine`` of the configuration file, else ``default_engine``.

    A saved Agent has no such field, and a turn passes the Agent's profile as
    a dict, so in a chat only the configuration file chooses.
    """
    requested = getattr(agent, "context_engine", None)
    if not requested:
        try:
            from openprogram.state.user.config import read_config
            requested = (read_config().get("context") or {}).get("engine")
        except Exception:
            requested = None
    return get_engine(requested)


def _apply_intra_turn_epochs(graph: Any, read_ids: list[str]) -> list[str]:
    """Replace covered completed-round ``ROLE_CODE`` nodes in ``read_ids`` with
    the active persisted ``scope="intra_turn"`` Epoch v2 node right before the
    owning reply.

    Branch isolation, rewind, and supersession by a later cross-turn epoch hold
    automatically because an intra-turn epoch activates only when every node in
    its ``covers_ids`` (and its owning reply) is still present in ``read_ids``.
    """
    if not read_ids or graph is None:
        return read_ids
    summaries = graph.summaries()
    if not summaries:
        return read_ids
    retracted = set(getattr(graph, "retracted", ()) or ())
    intra = [
        node for node in summaries
        if node.id not in retracted
        and (node.metadata or {}).get("scope") == "intra_turn"
        and (node.metadata or {}).get("schema_version") == 2
    ]
    if not intra:
        return read_ids

    from openprogram.state.store.session.reading.summaries import summary_covers_ids

    read_set = set(read_ids)
    # Pick at most one winning intra-turn epoch per owning reply: highest
    # coverage count, tie-broken by latest seq.
    winners: dict[str, tuple[tuple[int, int], Any, list[str]]] = {}
    for epoch_node in intra:
        covers = summary_covers_ids(epoch_node)
        if not covers or not all(cid in read_set for cid in covers):
            continue
        owners: set[str] = set()
        for cid in covers:
            covered_node = graph.nodes.get(cid)
            if covered_node is not None and covered_node.is_code() and covered_node.caller:
                owners.add(covered_node.caller)
        if len(owners) != 1:
            continue
        owner_id = next(iter(owners))
        if owner_id not in read_set:
            continue
        key = (len(covers), int(getattr(epoch_node, "seq", 0) or 0))
        prev = winners.get(owner_id)
        if prev is None or key > prev[0]:
            winners[owner_id] = (key, epoch_node, covers)

    if not winners:
        return read_ids

    drop_ids: set[str] = set()
    insert_before: dict[str, str] = {}
    for owner_id, (_key, epoch_node, covers) in winners.items():
        drop_ids.update(covers)
        insert_before[owner_id] = epoch_node.id

    out: list[str] = []
    for nid in read_ids:
        if nid in drop_ids:
            continue
        if nid in insert_before and insert_before[nid] not in read_set:
            out.append(insert_before[nid])
        out.append(nid)
    return out


# Module-level singleton + register
default_engine: ContextEngine = DefaultContextEngine()
register_engine(default_engine)


__all__ = [
    "ContextEngine",
    "DefaultContextEngine",
    "default_engine",
    "register_engine",
    "get_engine",
    "resolve_engine_for",
    "CONTEXT_ENGINE_REGISTRY",
    "_apply_intra_turn_epochs",
]
