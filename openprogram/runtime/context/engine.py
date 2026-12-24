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
from openprogram.runtime.context.compaction.summarize import Summarizer, default_summarizer
from openprogram.models.providers.shared.message_history import known_messages
from openprogram.state.store.session.reading.one_look import one_reading
from openprogram.runtime.context.request_history import history_tokens
from openprogram.runtime.context.token_accounting.tokens import estimate_history_tokens, real_context_window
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
        if system_prompt is None:
            system_prompt = self._build_system_prompt(agent, tools=tools)

        # Compact large L1 <repo-map> sections when targeting small context windows
        ctx_win = real_context_window(model)
        if ctx_win <= 16_384 and "<repo-map>" in system_prompt and "</repo-map>" in system_prompt:
            start_idx = system_prompt.find("<repo-map>")
            end_idx = system_prompt.find("</repo-map>", start_idx)
            if start_idx >= 0 and end_idx > start_idx:
                inner_map = system_prompt[start_idx + len("<repo-map>") : end_idx].strip()
                if len(inner_map) > 1600:
                    compact_map = inner_map[:1600].rsplit("\n", 1)[0].strip() + "\n..."
                    system_prompt = (
                        system_prompt[: start_idx + len("<repo-map>")]
                        + "\n"
                        + compact_map
                        + "\n"
                        + system_prompt[end_idx:]
                    )
                    decision.append("trim:repo_map_small_window")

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
            context_window=real_context_window(model),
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
    ) -> tuple[Any, CompactResult | None]:
        """Select fork source when appropriate and run ``self.summarizer.summarise``."""
        fork = None
        if trigger != "reactive":
            from openprogram.runtime.context.compaction.fork import fork_source
            from openprogram.runtime.context.compaction.prompts import FORK_SUMMARY_PROMPT
            cap = int(getattr(self.summarizer, "max_summary_tokens", 0) or 20_000)
            covered_for_fork = covered_chain_ids(history[:cut_idx]) if cut_idx > 0 else ()
            fork = fork_source(
                session_id,
                getattr(view, "rendered_ids", None) or (),
                model,
                prompt=FORK_SUMMARY_PROMPT,
                output_tokens=min(cap, int(getattr(model, "max_tokens", 0) or cap)),
                covered_ids=covered_for_fork,
            )

        try:
            summary = await self.summarizer.summarise(
                messages=history,
                model=model,
                previous_summary=None,
                cancel_event=cancel_event,
                keep_recent_tokens=keep_recent_tokens,
                context_window=window,
                **({"fork": fork} if fork is not None else {}),
            )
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

        summary, early = await self._run_compaction_summary(
            session_id=session_id, history=history, view=view, model=model, window=window,
            trigger=trigger, cut_idx=cut, keep_recent_tokens=keep_recent_tokens, cancel_event=cancel_event,
            held_as=held_as, default_hold=default_hold, started=started,
            tokens_before=tokens_before, reason=reason,
        )
        if early is not None:
            return self._finish_compaction(
                on_event, session_id=session_id, user_initiated=user_initiated,
                result=early, trigger=trigger,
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

    def _build_system_prompt(self, agent: Any, *, tools: Any = None) -> str:
        from openprogram.runtime.context.prompt_assembly.components import build_system_prompt
        return build_system_prompt(agent, tools=tools)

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

        omitted = False
        if tail_tokens is not None:
            from openprogram.runtime.context.session_dag.tail import bounded_tail
            read_ids, omitted = bounded_tail(graph, read_ids, tail_tokens)

        session_directory = resolve_session_directory(db, session_id)
        messages = render_dag_messages(graph, read_ids, session_directory,
                                       reasoning_for=model, audience=audience)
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
]
