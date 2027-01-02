"""Turn finalization — phase 6 bookkeeping.

Extracted from dispatcher/__init__.py (dispatcher-split step 4). After the
assistant message is persisted, ``finalize_turn`` runs the best-effort
turn-end bookkeeping, each sub-step independently guarded so a failure
never breaks the turn:

  6.   session head_id / last_prompt_tokens / model
  6.4  feed real provider usage back into the context engine
  6.5  auto-title on the first text turn
  6.5a sort the turn's message into a topic, in the background
  6.8  git-commit the turn (git-as-truth)
  6.9  project auto-commit (entity layer)
  6.95 evict old per-turn file-backup snapshots

Designed to take the resolved agent profile + context window as explicit
args (``agent_profile`` / ``ctx_win``), which the dispatcher resolves
under its test-patch seam and hands down — so this module never calls a
test-patched helper (_load_agent_profile / _resolve_model). It depends
only on ``titles._maybe_auto_title`` at module scope; everything heavy is
pulled in via in-function local imports. See
docs/design/runtime/dispatcher-split.md.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from openprogram.runtime.conversation.turn_runtime.preparation import is_runtime_prompt
from openprogram.runtime.conversation.turn_runtime.titles import (
    _maybe_auto_title,
    maybe_auto_name_branch,
)

_log = logging.getLogger(__name__)

# Rows kept in the persisted per-turn file summary; matches the chat card cap.
_CARD_FILES = 20


def persist_turn_file_summary(
    session_id: str, assistant_msg_id: str,
) -> Optional[dict]:
    """Persist the committed journal summary on the assistant node."""
    try:
        from openprogram.state.store import default_store
        from openprogram.state.store.snapshot.checkpoint import CheckpointStore

        store = default_store()
        from openprogram.state.store.document_history import DocumentHistory
        try:
            DocumentHistory().register_model_turn(session_id, assistant_msg_id, session_store=store)
        except Exception:
            _log.warning("model document index repair failed for %s", session_id, exc_info=True)
        mutations = CheckpointStore(
            store._session_dir(session_id),
        ).list_file_history(assistant_msg_id)
        if not mutations:
            return None
        files = []
        for mutation in mutations:
            stats = mutation.get("stats") or {}
            files.append({
                "path": mutation.get("path", ""),
                "op": mutation.get("operation", "modify"),
                "added": stats.get("added"),
                "removed": stats.get("removed"),
                "binary": bool(stats.get("binary")),
                "diff_state": mutation.get("diff_state", "available"),
                "recoverability": mutation.get("recoverability", "exact"),
                "unavailable_reason": mutation.get("unavailable_reason"),
            })
        known_added = [row["added"] for row in files if row["added"] is not None]
        known_removed = [row["removed"] for row in files if row["removed"] is not None]
        summary = {
            "version": 2,
            # Transcript payload stays bounded at the chat card's row cap
            # (MAX_CARD_FILES in turn-files-presentation.ts) so the card can
            # expand without a request. Review pages the complete journal.
            "files": files[:_CARD_FILES],
            "file_count": len(files),
            "added": sum(known_added) if len(known_added) == len(files) else None,
            "removed": sum(known_removed) if len(known_removed) == len(files) else None,
            "recoverability": (
                "exact"
                if all(row["recoverability"] == "exact" for row in files)
                else "unavailable"
            ),
        }
        store.merge_node_metadata(session_id, assistant_msg_id, {"turn_files": summary})
        return summary
    except Exception:
        _log.warning(
            "turn mutation summary not persisted for session %s turn %s",
            session_id,
            assistant_msg_id,
            exc_info=True,
        )
        return None


def record_left_running(session_id: str, *, last: bool = False) -> None:
    """Record what commands and outside agents that outlived their turn changed since then.

    ``last``: the conversation's next turn starts, and an outside agent's
    earlier work is over.
    """
    from openprogram.state.store.snapshot.checkpoint.helpers import record_left_running as record

    for turn_id in record(session_id, last=last):
        persist_turn_file_summary(session_id, turn_id)


def _person_talked(req: Any) -> bool:
    """The conversation's own turn, and somebody typed it or said it to Live Control."""
    from openprogram.runtime.permissions.identity import LIVE_CONTROL

    return bool(req.advance_head and getattr(req, "speaker_kind", None) in ("owner", "human")
                and not getattr(req, "quiet_finish", False)
                and getattr(req, "automation", None) in (None, "", LIVE_CONTROL)
                # A process-exit notice keeps the speaker of the chat before it.
                and not is_runtime_prompt(req))


def model_that_answered(req: "Any") -> Optional[str]:
    """``provider/model`` the turn ended on: the one it was given, or the backup that answered when that failed."""
    switch = getattr(req, "model_switch", None)
    return switch["answered"] if switch else req.model_override


def _tell_auto(req: "Any", status: Optional[str]) -> None:
    """A turn on Auto ended: its outcome counts in the next choice of a model."""
    from openprogram.models.listing.auto_model import turn_ended
    on_auto = bool(getattr(req, "auto_choice", None))
    switch = getattr(req, "model_switch", None) if on_auto else None
    turn_ended(req.session_id, answered=None if status == "cancelled" else status != "error",
               model=req.model_override if on_auto else None, by=switch["answered"] if switch else None,
               branch_id=getattr(req, "branch_id", None))


def finalize_turn(
    *,
    db,
    req: "Any",
    session: dict,
    usage: dict,
    assistant_msg: dict,
    assistant_msg_id: str,
    _project_baseline,
    agent_profile: Optional[dict],
    ctx_win: Optional[int],
    on_event,
    head_id: Optional[str] = None,
) -> None:
    """Run the phase-6 turn-finalization bookkeeping. All side effects. It
    raises when the session's final fields were not saved; every other
    sub-step is best-effort, and the next turn re-derives anything skipped.

    ``agent_profile`` / ``ctx_win`` are pre-resolved by the caller (under
    its test-patch seam) for the 6.4 usage-feedback step; when either is
    None that step is skipped, matching the old inline behavior where a
    failed resolve fell through the try/except.
    """
    _tell_auto(req, assistant_msg.get("status"))
    # 6. Update session bookkeeping (head_id, token tracking, model).
    # ``head_id`` is decided by the TurnWriter (turn_writer.py) — None
    # on a spawned turn, which update_session treats as "don't touch".
    # This step used to move the head unconditionally and was the last
    # unguarded mover (context/compaction.md §5).
    # A background turn (an always-on check-in on a side branch) may run
    # on another model and context; the conversation keeps its own.
    background = bool(getattr(req, "background", False))
    # A turn on a branch that is not selected leaves the conversation's
    # head, token count, model, title and topics alone too
    # (``owns_conversation_effects``, frozen at admission). Every turn but a
    # background one records its occupancy on its own branch.
    from openprogram.runtime.conversation.turn_runtime.turn_writer import beside_conversation
    beside = beside_conversation(req)
    prompt_tokens = int(usage.get("context_tokens") or 0)
    if not beside:
        # The conversation's own fields are its selected branch's: written
        # only while that is still this turn's branch. A turn the person
        # switched away from keeps its tokens on its own record (below).
        from openprogram.state.store.session.branch_config import BranchConfigConflict
        from openprogram.runtime.conversation.turn_runtime.turn_writer import TurnWriter
        try:
            db.update_session(
                req.session_id,
                head_id=head_id,
                last_prompt_tokens=prompt_tokens,
                model=model_that_answered(req) or session.get("model"),
                **TurnWriter(db, req).on_own_branch(),
            )
        except BranchConfigConflict:
            pass
    record_branch = getattr(db, "update_branch_fields", None)
    if not background and getattr(req, "branch_id", None) and record_branch is not None:
        try:
            record_branch(req.session_id, req.branch_id, last_prompt_tokens=prompt_tokens)
        except Exception:
            _log.warning("branch token count not recorded for session %s",
                         req.session_id, exc_info=True)

    # 6.4. Feed real provider usage back into the context engine so
    # subsequent prepare() calls budget against true numbers instead of
    # our estimate. The engine is re-resolved here (cheap registry
    # lookup) because _run_loop_blocking's local _ctx_engine is out of
    # scope — and we pass a lightweight prep-equivalent so the engine can
    # still decide whether to emit a recommendation event. ``agent_profile``
    # / ``ctx_win`` are pre-resolved by the caller under its test-patch
    # seam (so this module never calls _load_agent_profile / _resolve_model
    # directly); when either is None — resolution failed at the call site —
    # we skip, matching the old inline try/except fall-through.
    try:
        if agent_profile is not None and ctx_win is not None and not background:
            from openprogram.runtime.context import resolve_engine_for as _resolve_eng
            from openprogram.runtime.context.types import (
                BudgetAllocation as _BA, TurnPrep as _TurnPrep,
            )
            _engine = _resolve_eng(agent_profile)
            _shim_prep = _TurnPrep(
                system_prompt="",
                budget=_BA(context_window=ctx_win),
            )
            # The tracker files the figures under the turn's own branch.
            _engine.after_turn(
                req.session_id,
                usage=usage,
                prep=_shim_prep,
                on_event=on_event,
            )
    except Exception:
        # The next prepare() budgets against our own estimate instead of
        # the provider's count. Worth seeing: a persistent failure here
        # means every later turn is budgeted on an estimate.
        _log.warning("provider usage not fed back for session %s",
                     req.session_id, exc_info=True)

    # 6.5. Auto-title: background LLM generation at turn thresholds.
    _assistant_text = assistant_msg.get("content") or ""
    if not beside:
        _maybe_auto_title(db, req.session_id, session, req.user_text, _assistant_text)
        try:
            from openprogram.runtime.conversation.topics import sort_after_turn

            sort_after_turn(req.session_id)
        except Exception:
            _log.warning("topic sorting not started for %s", req.session_id, exc_info=True)

    # 6.5b. Auto-name the current branch (DAG badge). Bumps the branch's
    # own turn counter and, at thresholds, spawns a background LLM rename
    # unless the user locked the name. head_id was just set to
    # assistant_msg_id above. The branch's entry first moves off the tip
    # this turn extended, so its name, lock and counter follow the
    # branch. Best-effort. See branch-naming.md.
    # A background turn's branch is hidden when it ends; it gets no name.
    try:
        if not background:
            db.carry_branch_entry(req.session_id, assistant_msg_id)
    except Exception:
        _log.debug("branch entry not carried for session %s",
                   req.session_id, exc_info=True)
    try:
        if not background:
            maybe_auto_name_branch(db, req.session_id, assistant_msg_id)
    except Exception:
        # The branch keeps its current badge; the next turn tries again.
        _log.debug("branch auto-name skipped for session %s",
                   req.session_id, exc_info=True)

    # 6.5c. The user talked: an always-on conversation looks back soon.
    if not beside and _person_talked(req):
        try:
            from openprogram.runtime.conversation.always_on import runtime as always_on_runtime
            always_on_runtime.note_user_turn(req.session_id)
        except Exception:
            _log.debug("always-on wake not reset for session %s", req.session_id, exc_info=True)

    # 6.6. Compaction itself is not run here. Auto-compact happens
    # before the next model call; clients invoke ``trigger_compaction``
    # for a manual compact. after_turn only feeds usage back.

    # 6.9. Project auto-commit (entity layer, half 2): if this session is
    # bound to a real project directory and the agent edited files there,
    # commit them to the project's own git as an attributable agent
    # commit — so the user gets a `git log` / `git revert`-able record of
    # what changed. Refuses (and warns via on_event) when the user has
    # pre-existing uncommitted work, per Strategy A. Off unless opted in
    # (config ``project_auto_commit`` / env). Best-effort.
    try:
        from openprogram.state import project_commit as _pc
        _commit_sha = _pc.commit_turn_changes(
            req.session_id, req.user_text or "",
            _project_baseline, branch_id=getattr(req, "branch_id", None), on_event=on_event,
        )
        # Record turn → project-commit sha on the assistant node so a
        # later revert_turn knows which git commit this turn produced
        # (and in which repo), enabling a git-aware undo on top of the
        # file-snapshot restore. Only a real sha is stamped — None /
        # SKIPPED_DIRTY / autoinit-blocked leave no pointer.
        if isinstance(_commit_sha, str) and len(_commit_sha) >= 7:
            try:
                _proj = _pc._project_for(req.session_id)
                if _proj is not None:
                    from openprogram.state.store import default_store
                    default_store().merge_node_metadata(req.session_id, assistant_msg_id, {
                        "project_commit": {"repo": _proj.path, "sha": _commit_sha},
                    })
            except Exception:
                # Without the stamp a later revert_turn falls back to the
                # file-snapshot restore instead of a git-aware undo.
                _log.warning("project-commit stamp not written for %s turn %s",
                             req.session_id, assistant_msg_id, exc_info=True)
    except Exception:
        # Opt-in feature; the edits are still on disk and in the session
        # repo, they just did not land in the project's own git.
        _log.warning("project auto-commit failed for session %s",
                     req.session_id, exc_info=True)

    # 6.92. Persist the exact committed mutation summary with the turn.
    persist_turn_file_summary(req.session_id, assistant_msg_id)

    # 6.95. Evict old per-turn file-backup snapshots beyond the soft cap.
    # The snapshots (checkpoints/<turn>/) are full copies written before
    # each edit; without this they grow unbounded. Cap is per-session and
    # generous (gc.MAX_TURNS); we run it every turn-end since it's a cheap
    # mtime sort + rmtree of only the excess. Best-effort.
    _evict_old_snapshots(req.session_id)


def _evict_old_snapshots(session_id: str) -> None:
    """Drop per-turn snapshots beyond the soft cap. Best-effort."""
    try:
        from openprogram.state.store import default_store
        from openprogram.state.store.snapshot.checkpoint import gc_evict_old
        gc_evict_old(default_store()._session_dir(session_id))
    except Exception:
        _log.debug(
            "snapshot eviction failed for session %s", session_id, exc_info=True,
        )


def finalize_error_turn(
    *,
    db,
    req: "Any",
    session: dict,
    assistant_msg_id: str,
    _project_baseline,
    on_event,
    error_text: Optional[str] = None,
) -> None:
    """Terminate a turn that raised, so failure is a recorded state.

    An error node is a legitimate terminal node: it stays on the branch as
    head. The success-path steps that
    depend on a completed assistant reply (usage feedback,
    auto-title) are meaningless here and skipped; the steps that
    keep the record whole — project commit, file summary, snapshot
    eviction — all run. A retry then forks from this node's predecessor and
    the failed line stays visible without entering the retry's context.
    """
    _tell_auto(req, "error")
    # Project auto-commit: the agent may well have edited files before
    # failing, and those edits are just as real as a successful turn's.
    try:
        from openprogram.state import project_commit as _pc
        _pc.commit_turn_changes(
            req.session_id, req.user_text or "",
            _project_baseline, branch_id=getattr(req, "branch_id", None), on_event=on_event,
        )
    except Exception:
        _log.debug(
            "project auto-commit failed for errored turn in session %s",
            req.session_id, exc_info=True,
        )

    persist_turn_file_summary(req.session_id, assistant_msg_id)

    _evict_old_snapshots(req.session_id)
