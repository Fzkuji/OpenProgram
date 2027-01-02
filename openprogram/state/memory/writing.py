"""Turn conversation into memory, once there is enough of it.

Folding turns into topic files costs a model call, so it waits until a
batch has gathered rather than a call per turn. By default (``auto``) a
live conversation is written when its context is compacted, after
``memory.writer.trigger_turns`` messages or once
``memory.writer.trigger_tokens`` gather, and an idle one after
``memory.writer.idle_minutes``. ``memory.writer.trigger`` at
``compaction`` waits for the first of these, at ``tokens`` for the third.

The conversation is read back from the session store rather than
accumulated in memory. That store is durable and ordered, the nodes
themselves record which memory workspace has written them, and it is what
every Topic footnote cites: memory keeps no copy of the conversation.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from pathlib import Path
from threading import Lock
from typing import Any, TYPE_CHECKING

from .backend import MemoryWriteFailureCode, WriteFailure, sanitize_context
from .management import load_memory_config, organize_topics
from .management.agent import _run_agent
from .management.api import (
    changed_files_from_audit,
    extract_facts,
    render_writer_task,
    resolve_writer_agent,
    trim_sessions_to_facts,
)
from .management.transaction import (
    BatchCommit,
    TransactionError,
    git_commit_state,
    session_write_lock,
    workspace_write_lock,
)
from .runtime.batch_sources import (
    BatchSources,
    marked_ids as _marked_ids,
    partially_marked_workspaces,
    pending_turns,
)
from .runtime.online import OnlineMemoryRuntime
from .runtime.state import ChatTurn
from .chat_references import observed_at
from .policy import source_matches_execution
from .waiting_turns import (
    IMPORTED_SOURCE,
    WRITTEN_NODE_MARKER as WRITTEN_NODE_MARKER,
    scheduled_branch as _scheduled_branch,
    turn_source,
)

if TYPE_CHECKING:
    from .writer_agent import MemoryWriterAgent

logger = logging.getLogger(__name__)


class _PendingCompactions:
    """An empty pass may retire only the compaction that started it."""

    def __init__(self) -> None:
        self._requests: dict[str, object] = {}
        self._lock = Lock()

    def note(self, session_id: str) -> None:
        with self._lock:
            self._requests[session_id] = object()

    def ticket(self, session_id: str) -> object | None:
        with self._lock:
            return self._requests.get(session_id)

    def discard(self, session_id: str, ticket: object | None = None) -> None:
        with self._lock:
            if ticket is None or self._requests.get(session_id) is ticket:
                self._requests.pop(session_id, None)


# The idle watcher handles conversations still owed a write after restart.
_compacted = _PendingCompactions()


class _LiveTurnTracker:
    """Lightweight per-session turn cadence counter for ``auto`` mode.

    Avoids scanning the session store on every single turn of a fresh or
    long conversation; once ``cadence`` live exchanges gather (e.g. 6
    exchanges ~= 12 user+assistant turns), the tracker stays armed until
    :meth:`reset` fires on an actual write, force flush, or compaction so
    sub-threshold checks re-check promptly on the next turn.
    """

    _MAX_SESSIONS = 4_096

    def __init__(self) -> None:
        self._counts: dict[str, int] = {}
        self._lock = Lock()

    def hit(self, session_id: str, cadence: int) -> bool:
        if not session_id or cadence <= 1:
            return True
        with self._lock:
            count = self._counts.pop(session_id, 0) + 1
            if len(self._counts) >= self._MAX_SESSIONS:
                self._counts.pop(next(iter(self._counts)), None)
            self._counts[session_id] = min(count, cadence)
            return count >= cadence

    def reset(self, session_id: str) -> None:
        if not session_id:
            return
        with self._lock:
            self._counts.pop(session_id, None)


_live_turns = _LiveTurnTracker()


def note_compacted(session_id: str) -> None:
    """Record that ``session_id`` was compacted: its turns are now due."""
    if session_id:
        _compacted.note(session_id)
        _live_turns.reset(session_id)


def write_due(session_id: str) -> bool:
    return _compacted.ticket(session_id) is not None


def live_turn_due(session_id: str, *, turn_threshold: int) -> bool:
    """O(1) cadence gate for live uncompacted turns in ``auto`` mode."""
    if turn_threshold <= 0:
        return True
    cadence = max(1, (turn_threshold + 1) // 2)
    return _live_turns.hit(session_id, cadence)


def tokens_gathered(session_id: str, *, token_threshold: int) -> bool:
    """Whether the messages since the last written one can reach ``token_threshold``.

    Read from the branch's end and only as far as that takes, so it holds
    after a restart and costs what is unwritten. It lets the write count
    exactly: tool digests, which add at most ``_TOOL_DIGEST_BATCH_CHARS``,
    are allowed for here and not read.
    """
    from openprogram.state.store.current import current_store

    imported = load_memory_config().writer_imported_sessions
    counter = _counter()
    missing = token_threshold - _TOOL_DIGEST_BATCH_CHARS
    for row in current_store().iter_branch_back(session_id):
        if row.get(WRITTEN_NODE_MARKER) or (not imported and row.get("source") == IMPORTED_SOURCE):
            return False
        source = turn_source(row)
        if source is not None:
            missing -= counter(source.text)
        if missing <= 0:
            return True
    return False


def is_trivial_batch(batch: Sequence[ChatTurn]) -> bool:
    """Whether a short batch holds only greeting/filler exchanges with no
    substantive content worth a background LLM extraction call.

    Only applies to tiny batches (at most 1 user message and at most 2
    messages total) whose user text reduces to zero content terms (e.g.
    ``"hi"``, ``"hello"``, ``"你好"``, ``"ok"``, ``"谢谢"``) and has no
    lengthy substantive assistant reply.
    """
    if not batch or len(batch) > 2:
        return False
    users = [turn for turn in batch if turn.role == "user"]
    if len(users) != 1:
        return False
    user_text = users[0].content.strip()
    if len(user_text) > 80:
        return False
    from .retrieval.words import content_terms

    if content_terms(user_text):
        return False
    assistants = [turn for turn in batch if turn.role == "assistant"]
    if assistants and len(assistants[0].content.strip()) > 240:
        return False
    return True


def _agent(
    model: str | None = None,
    *,
    session_model: str | None = None,
    prefer_fast: bool = False,
) -> MemoryWriterAgent:
    """A detached writer on the model this write should use.

    ``model`` (an explicit request), then ``memory.writer.extract_model``
    (for ``prefer_fast=True``), then ``memory.writer.model`` win. When
    ``prefer_fast=True`` with no explicit override, prefers the cheapest ready
    ``fast``-tier model and falls back cleanly to ``session_model``.
    """
    return resolve_writer_agent(
        model, session_model=session_model, prefer_fast=prefer_fast,
    )


def chat_model(messages: list[dict[str, Any]]) -> str | None:
    """``provider/model`` of the newest assistant reply in ``messages``."""
    for message in reversed(messages):
        if message.get("role") != "assistant":
            continue
        provider = str(message.get("provider") or "").strip()
        model = str(message.get("model") or "").strip()
        if provider and model:
            return model if model.startswith(provider + "/") else f"{provider}/{model}"
    return None


def _counter() -> Callable[[str], int]:
    from .runtime.tokenization import TokenCounter

    return TokenCounter.resolve(requested_model="claude").count


_TOOL_DIGEST_TURN_CHARS = 400
_TOOL_DIGEST_BATCH_CHARS = 2_000
_SKIP_DIGEST_TOOLS = frozenset({
    "memory_search", "memory_get", "memory_update", "memory_save",
    "memory_forget", "tool_search",
})


def _safe_digest_piece(text: str, limit: int = 120) -> str:
    """Sanitize and bound one tool-digest snippet, dropping any secret material."""
    cleaned = " ".join(sanitize_context(str(text or "")).split())
    if not cleaned:
        return ""
    try:
        from openprogram.state.safeguards.taint_ledger import contains_secret_material

        if contains_secret_material(cleaned):
            return ""
    except Exception as exc:  # noqa: BLE001
        logger.debug("memory digest: secret filter unavailable, dropping snippet: %s", exc)
        return ""
    if len(cleaned) > limit:
        cleaned = cleaned[: max(0, limit - 1)].rstrip() + "…"
    return cleaned


def _tool_outcome_digest(message: dict[str, Any], *, max_chars: int) -> str:
    """Compact sanitized summary of files edited and tool outcomes for an assistant turn.

    Reads reply calls exclusively via ``session/reading/parts.calls_of`` so
    storage-format details stay encapsulated.
    """
    if message.get("role") != "assistant" or max_chars <= 0:
        return ""
    pieces: list[str] = []
    turn_files = message.get("turn_files")
    if isinstance(turn_files, dict):
        file_items: list[str] = []
        for entry in (turn_files.get("files") or ())[:8]:
            if not isinstance(entry, dict):
                continue
            path = _safe_digest_piece(str(entry.get("path") or ""), 80)
            op = str(entry.get("op") or "modify").strip()
            if path:
                file_items.append(f"{path} ({op})")
        if file_items:
            pieces.append("files: " + ", ".join(file_items))

    try:
        from openprogram.state.store.session.reading.parts import calls_of

        calls = calls_of(message)
    except Exception:  # noqa: BLE001
        calls = []
    for call in calls[:6]:
        name = str(getattr(call, "name", "") or "").strip()
        if not name or name in _SKIP_DIGEST_TOOLS:
            continue
        arg_hint = ""
        seen_in = getattr(call, "seen_input", None)
        if isinstance(seen_in, dict):
            for key in ("file_path", "path", "command", "cmd", "query", "url", "title"):
                val = seen_in.get(key)
                if isinstance(val, str) and val.strip():
                    arg_hint = _safe_digest_piece(val, 60)
                    if arg_hint:
                        break
        status = "error" if getattr(call, "error", False) else "ok"
        out_hint = ""
        seen_out = getattr(call, "seen_output", None)
        if isinstance(seen_out, str) and seen_out.strip() and (
            status == "error" or name in ("ask_user", "ask_user_question")
        ):
            out_hint = _safe_digest_piece(seen_out, 80)
        entry_txt = f"{name}({arg_hint})" if arg_hint else name
        if status == "error":
            entry_txt += f" [error: {out_hint}]" if out_hint else " [error]"
        elif out_hint:
            entry_txt += f" -> {out_hint}"
        pieces.append(entry_txt)

    if not pieces:
        return ""
    joined = "; ".join(pieces)
    if len(joined) > max_chars:
        joined = joined[: max(0, max_chars - 1)].rstrip() + "…"
    return f"\n[Tool outcomes: {joined}]"


def _records(
    session_id: str, messages: list[dict[str, Any]]
) -> list[ChatTurn]:
    """Conversation turns as a write reads them, in session order.

    The words that may become memory (``waiting_turns.turn_source``), from
    turns this execution's memory policy covers, enriched with bounded,
    sanitized tool-outcome digests on assistant turns.
    """
    imported = load_memory_config().writer_imported_sessions
    rows: list[ChatTurn] = []
    digest_budget = _TOOL_DIGEST_BATCH_CHARS
    for index, message in enumerate(messages):
        if message.get("session_id") and message["session_id"] != session_id:
            raise TransactionError("SOURCE_NOT_ALLOWED", "memory source belongs to another session")
        if not imported and message.get("source") == IMPORTED_SOURCE:
            # Another tool's history, brought in to be read here. Writing
            # it is a setting (memory.writer.imported_sessions).
            continue
        source = turn_source(message)
        if source is None or not source_matches_execution(message):
            continue
        content = source.text
        if message.get("role") == "assistant" and digest_budget > 0:
            digest = _tool_outcome_digest(
                message, max_chars=min(_TOOL_DIGEST_TURN_CHARS, digest_budget),
            )
            if digest:
                content = content + digest
                digest_budget = max(0, digest_budget - len(digest))
        authority = source.authority
        rows.append(ChatTurn(
            session_id=session_id or "session",
            message_id=source.message_id,
            ordinal=index,
            role=message["role"],
            content=content,
            timestamp=observed_at(message.get("timestamp")),
            speaker_id=authority.get("speaker_id", message.get("speaker_id")),
            speaker_display=authority.get(
                "speaker_display", message.get("speaker_display")
            ),
            from_owner=not authority or authority.get("authority_tier") == "owner",
        ))
    return rows


def _first_batch(
    records: list[ChatTurn], counter: Any, threshold: int, *, start: int = 0,
) -> list[ChatTurn]:
    """The leading turns that together reach the threshold.

    The threshold says when writing is worth doing, not how much to write
    at once. A session running all day arrives with far more backlog than
    one model call can hold.
    """
    total = 0
    for index in range(start, len(records)):
        total += counter(records[index].content)
        if total >= threshold:
            return records[start:index + 1]
    return records[start:]


def _layer_banner(*, project_name: str | None) -> str:
    if project_name:
        return (
            f"Workspace scope: PROJECT memory for `{project_name}`. Record only "
            "project-specific architecture, decisions, conventions, and project-wide "
            "standing rules (in `topics/core.md`). Do NOT write personal cross-project "
            "preferences or personal life facts here."
        )
    return (
        "Workspace scope: PERSONAL memory (shared across all projects). Record only "
        "the user's identity, cross-project style/workflow rules (in `topics/core.md`), "
        "personal life, people, and general preferences."
    )


def _run_write_phase_two(
    memory_dir: str | Path,
    *,
    agent: Any,
    sessions: list[dict[str, Any]],
    facts: list[dict[str, Any]] | None,
    config: Any = None,
    batch_commit: BatchCommit | None = None,
    layer_context: str = "",
) -> list[str] | None:
    """Run Phase-2 writer on ``sessions``, trimming to cited ±1 turns when ``facts`` exist."""
    writer_sessions = (
        trim_sessions_to_facts(sessions, facts)
        if facts else sessions
    )
    allowed_refs = {
        ref for session in writer_sessions for ref in session.get("refs") or ()
    }
    if batch_commit is not None:
        batch_commit.validate()
    audit = _run_agent(
        memory_dir,
        agent=agent,
        task=render_writer_task(
            writer_sessions,
            memory_dir=memory_dir,
            facts=facts,
            layer_context=layer_context,
        ),
        config=config,
        stage="write",
        allowed_new_source_refs=allowed_refs,
        batch_commit=batch_commit,
    )
    changed = _changed_files(audit)
    if not changed:
        return [] if _declined(audit) else None
    return changed


def write_batch(
    memory_dir: str | Path,
    *,
    agent: Any,
    observation_date: str,
    turns: list[tuple[str, str]],
    refs: list[str],
    config: Any = None,
    batch_commit: BatchCommit | None = None,
    extract_agent: Any = None,
    project_name: str | None = None,
    layer_context: str = "",
) -> list[str] | None:
    """Write one batch in two phases. The changed topic files, ``[]`` when
    the batch holds nothing worth keeping, None when it is still owed.

    Phase one reads the conversation alone (on the fast extraction model when
    available) and lists what is worth keeping, without tools or the workspace.
    Nothing listed ends the batch there. Otherwise phase two is handed those
    facts plus only the cited turns (±1 adjacent turn) instead of the entire
    raw transcript; an unreadable phase-one reply falls back to the full
    conversation.
    """
    sessions = [{
        "observation_date": observation_date, "turns": turns, "refs": refs,
    }]
    extract_kwargs: dict[str, Any] = {
        "agent": extract_agent or agent,
        "sessions": sessions,
        "config": config,
    }
    if project_name:
        extract_kwargs["project_name"] = project_name
    facts = extract_facts(memory_dir, **extract_kwargs)
    if facts == []:
        return []
    return _run_write_phase_two(
        memory_dir,
        agent=agent,
        sessions=sessions,
        facts=facts,
        config=config,
        batch_commit=batch_commit,
        layer_context=layer_context,
    )


def write_session(
    session_id: str,
    messages: list[dict[str, Any]],
    *,
    token_threshold: int,
    turn_threshold: int = 0,
    force: bool = False,
    model: str | None = None,
) -> bool:
    """Write a session's unwritten turns. True when something was written.

    Returns False without calling a model when the session holds nothing
    new, or when the batch is below the threshold. Both are ordinary.
    """
    from openprogram.state.facts import model as model_facts

    # Counted as the models layer's ``CALL_KIND_MEMORY``.
    with model_facts.usage_scope(call_kind="memory", session_id=session_id):
        return _write_session(
            session_id, messages,
            token_threshold=token_threshold,
            turn_threshold=turn_threshold,
            force=force,
            model=model,
        )


def _write_session(
    session_id: str,
    messages: list[dict[str, Any]],
    *,
    token_threshold: int,
    turn_threshold: int,
    force: bool,
    model: str | None,
) -> bool:
    from . import store

    records = _records(session_id, messages)
    if not records:
        return False

    root = store.ensure()
    workspace_id = store.workspace_id()
    from openprogram.state.store.current import current_store
    db = current_store()
    counter = _counter()
    memory_config = load_memory_config()
    runtime = OnlineMemoryRuntime(
        root, token_counter=counter, token_threshold=token_threshold,
        turn_threshold=turn_threshold,
        memory_config=memory_config,
    )
    pending = pending_turns(records, messages, workspace_id)
    if not pending:
        return False

    agent = None
    extract_agent_cached = None

    def get_extract_agent():
        nonlocal extract_agent_cached
        if extract_agent_cached is None:
            try:
                extract_agent_cached = _agent(
                    model, session_model=chat_model(messages), prefer_fast=True,
                )
            except TypeError:
                # Tests often monkeypatch ``writing._agent`` with a 1-arg lambda.
                extract_agent_cached = _agent(model, session_model=chat_model(messages))
        return extract_agent_cached

    def get_agent():
        nonlocal agent
        if agent is None:
            # Reuse the extract agent when no distinct extract/fast model was used.
            if (
                extract_agent_cached is not None
                and not memory_config.writer_extract_model
                and not getattr(extract_agent_cached, "used_fast_tier", False)
            ):
                agent = extract_agent_cached
            else:
                agent = _agent(model, session_model=chat_model(messages))
        return agent

    from . import project_layer

    active_project = project_layer.active_root()
    active_project_name = (
        project_layer.project_name(session_id)
        if active_project is not None else None
    )
    dual_layer_enabled = active_project is not None and memory_config.project_writes

    def commit_repair(target_dir: Path) -> Callable[[], None]:
        return lambda: git_commit_state(target_dir, "memory: verify batch")

    def writer(commit: BatchCommit, batch: tuple[ChatTurn, ...]) -> list[str] | None:
        observed = next(
            (
                record.timestamp[:10]
                for record in reversed(batch) if record.timestamp
            ),
            "undated",
        )
        turns = [(r.speaker_label, r.content) for r in batch]
        refs = [r.ref for r in batch]
        sessions = [{"observation_date": observed, "turns": turns, "refs": refs}]

        if not dual_layer_enabled:
            ext = get_extract_agent()
            try:
                facts = extract_facts(
                    commit.memory_dir,
                    agent=ext,
                    sessions=sessions,
                    config=memory_config,
                )
            except TypeError:
                facts = extract_facts(
                    commit.memory_dir, agent=ext, sessions=sessions,
                )
            if facts == []:
                return []
            changed = _run_write_phase_two(
                commit.memory_dir,
                agent=get_agent(),
                sessions=sessions,
                facts=facts,
                config=memory_config,
                batch_commit=commit,
                layer_context=_layer_banner(project_name=None),
            )
            if not changed:
                return changed
            if memory_config.writer_verify:
                from .management.verification import verify_after_write

                changed = sorted({*changed, *verify_after_write(
                    commit.memory_dir, agent=get_agent(),
                    observation_date=observed, turns=turns, refs=refs,
                    batch_commit=BatchCommit(
                        root, commit.validate, commit_repair(root),
                    ),
                )})
            return changed

        # Dual-layer project write: run Phase 1 once with scope classification
        # and dispatch Phase 2 only to non-empty partitions (project / personal).
        proj_label = active_project_name or root.parent.name
        extract_kwargs: dict[str, Any] = {
            "agent": get_extract_agent(),
            "sessions": sessions,
            "config": memory_config,
            "project_name": proj_label,
        }
        try:
            facts = extract_facts(commit.memory_dir, **extract_kwargs)
        except TypeError:
            extract_kwargs.pop("project_name", None)
            facts = extract_facts(commit.memory_dir, **extract_kwargs)

        if facts == []:
            return []
        if facts is None:
            # Unreadable extraction falls back to single-target project write.
            changed = _run_write_phase_two(
                commit.memory_dir,
                agent=get_agent(),
                sessions=sessions,
                facts=None,
                config=memory_config,
                batch_commit=commit,
                layer_context=_layer_banner(project_name=proj_label),
            )
            if not changed:
                return changed
            if memory_config.writer_verify:
                from .management.verification import verify_after_write

                changed = sorted({*changed, *verify_after_write(
                    commit.memory_dir, agent=get_agent(),
                    observation_date=observed, turns=turns, refs=refs,
                    batch_commit=BatchCommit(
                        root, commit.validate, commit_repair(root),
                    ),
                )})
            return changed

        personal_facts = [
            f for f in facts if str(f.get("scope") or "").lower() == "personal"
        ]
        project_facts = [
            f for f in facts if str(f.get("scope") or "").lower() != "personal"
        ]
        already_done = sources.already_marked_workspaces(batch, messages)

        if not personal_facts:
            # Single-scope project batch (common case): 0 extra LLM calls.
            if workspace_id in already_done:
                # Project leg already committed on a prior attempt; finalize
                # the receipt without duplicating writes or bumping counters.
                sources.mark(batch, completed_workspaces=tuple(sorted(already_done)))
                commit._accepted = True
                commit._finished = True
                return []
            changed = _run_write_phase_two(
                commit.memory_dir,
                agent=get_agent(),
                sessions=sessions,
                facts=project_facts,
                config=memory_config,
                batch_commit=commit,
                layer_context=_layer_banner(project_name=proj_label),
            )
            if not changed:
                return changed
            if memory_config.writer_verify:
                from .management.verification import verify_after_write

                changed = sorted({*changed, *verify_after_write(
                    commit.memory_dir, agent=get_agent(),
                    observation_date=observed, turns=turns, refs=refs,
                    batch_commit=BatchCommit(
                        root, commit.validate, commit_repair(root),
                    ),
                )})
            return changed

        # Personal-only or mixed dual-layer batch.
        all_changed: list[str] = []
        completed_ids: list[str] = list(already_done)
        batch_tokens = sum(counter(r.content) for r in batch)

        if project_facts and workspace_id not in already_done:
            def _record_project_history() -> None:
                from .runtime.state import RuntimeStateStore

                try:
                    git_commit_state(
                        root, f"memory: write {_session_label(db, session_id)} ({len(batch)} turns)",
                    )
                finally:
                    p_store = RuntimeStateStore(root)
                    p_state = p_store.load()
                    p_state.local_batches += 1
                    p_state.local_tokens += batch_tokens
                    p_state.write_commits_since_global += 1
                    p_store.save(p_state)

            partial_commit = BatchCommit(
                root,
                commit.validate,
                _record_project_history,
                mark=lambda: sources.mark_partial_workspace(batch, workspace_id),
            )
            proj_changed = _run_write_phase_two(
                root,
                agent=get_agent(),
                sessions=sessions,
                facts=project_facts,
                config=memory_config,
                batch_commit=partial_commit,
                layer_context=_layer_banner(project_name=proj_label),
            )
            if proj_changed is None:
                return None
            if proj_changed:
                all_changed.extend(proj_changed)
            else:
                partial_commit.finish()
            completed_ids.append(workspace_id)

        # Dispatch personal facts to personal memory workspace.
        with project_layer.use_personal(write=True) as personal_root:
            personal_ws_id = store.workspace_id()
            if personal_ws_id not in already_done:
                def _record_personal_history() -> None:
                    from .runtime.state import RuntimeStateStore

                    try:
                        git_commit_state(
                            personal_root,
                            f"memory: write {_session_label(db, session_id)} ({len(batch)} turns)",
                        )
                    finally:
                        p_store = RuntimeStateStore(personal_root)
                        p_state = p_store.load()
                        p_state.local_batches += 1
                        p_state.local_tokens += batch_tokens
                        p_state.write_commits_since_global += 1
                        p_store.save(p_state)

                personal_commit = BatchCommit(
                    personal_root,
                    sources.validate_secondary,
                    _record_personal_history,
                    mark=lambda: sources.mark_partial_workspace(batch, personal_ws_id),
                )
                pers_changed = _run_write_phase_two(
                    personal_root,
                    agent=get_agent(),
                    sessions=sessions,
                    facts=personal_facts,
                    config=memory_config,
                    batch_commit=personal_commit,
                    layer_context=_layer_banner(project_name=None),
                )
                if pers_changed is None:
                    return None
                if pers_changed:
                    all_changed.extend(pers_changed)
                    from .runtime.writer_status import record_success

                    record_success(personal_root)
                else:
                    personal_commit.finish()
                completed_ids.append(personal_ws_id)

        # Finalize the primary project receipt so neither layer re-processes this batch.
        # Mark commit finished so OnlineMemoryRuntime.process() does not double-bump
        # project RuntimeStateStore counters (especially on personal-only batches).
        sources.mark(batch, completed_workspaces=tuple(completed_ids))
        commit._accepted = True
        commit._finished = True
        return all_changed

    # Reserve only this session across model calls. Another session's
    # writer or an interactive edit needs the workspace only briefly.
    with session_write_lock(root, session_id):
        start = 0
        while start < len(pending):
            offer = _first_batch(pending, counter, token_threshold, start=start)
            with workspace_write_lock(root, timeout_s=1.0):
                sources = BatchSources(db, session_id, workspace_id, messages, offer)
                selected = sources.select(offer)
            if selected:
                break
            # An older snapshot may include whole batches already committed.
            start += len(offer)
        else:
            return False
        if force and is_trivial_batch(selected) and len(pending) == len(selected):
            # Trivial 1-turn greeting/acknowledgement on idle flush: mark as
            # handled without invoking an LLM or bumping organize counters.
            BatchCommit(
                root, sources.validate, lambda: None,
                mark=lambda: sources.mark(tuple(selected)),
            ).finish()
            return True
        if not force and is_trivial_batch(selected):
            return False
        wrote = runtime.process(
            selected,
            writer,
            validate=sources.validate,
            mark=sources.mark,
            force=force,
            history_message=f"memory: write {_session_label(db, session_id)}",
        )
    if wrote:
        _live_turns.reset(session_id)
        from .runtime.writer_status import record_success

        record_success(root)
    return wrote


def _branch(session_id: str) -> list[dict[str, Any]]:
    from openprogram.state.store.current import current_store

    return current_store().get_branch(session_id) or []


def _pending(
    session_id: str, messages: list[dict[str, Any]]
) -> list[ChatTurn]:
    """What this session still owes memory."""
    from . import store

    records = _records(session_id, messages)
    if not records:
        return []
    return pending_turns(records, messages, store.workspace_id())


def _eligible_session_branches(
    db: Any,
    session_id: str,
    fallback: list[dict[str, Any]] | None,
) -> list[tuple[str | None, list[dict[str, Any]]]]:
    """Active/selected branch only (``head_id``) by default.

    Mutually-exclusive unarchived retry/sibling forks are excluded so
    discarded branches never overwrite active-branch decisions or create
    phantom pending-turn drift in ``waiting_counts``. If ``head_id`` itself
    ends in a scheduled task run, falls back to the newest non-scheduled,
    non-archived branch (e.g. a branch where the owner replied to a task).
    """
    from openprogram.state.store.session.session_store.branches import live_heads

    session = db.get_session(session_id)
    head = (session or {}).get("head_id")
    if head:
        rows = db.get_branch(session_id, head) or []
        if rows:
            if not _scheduled_branch(rows):
                return [(head, rows)]
            # Head is a scheduled run; check if the owner replied on another live branch.
            for tip in live_heads(None, db.list_branches(session_id)):
                if tip == head:
                    continue
                alt = db.get_branch(session_id, tip) or []
                if alt and not _scheduled_branch(alt):
                    return [(tip, alt)]
            return []
    rows = db.get_branch(session_id) or []
    if rows:
        return [] if _scheduled_branch(rows) else [(rows[-1].get("id"), rows)]
    if fallback is not None and not _scheduled_branch(fallback):
        return [(None, fallback)]
    return []


def _force_branches(
    session_id: str,
    fallback: list[dict[str, Any]] | None,
) -> tuple[Any, list[tuple[str | None, list[dict[str, Any]]]]]:
    from openprogram.state.store.current import current_store

    db = current_store()
    return db, _eligible_session_branches(db, session_id, fallback)


def _write_workspace(
    session_id: str,
    messages: list[dict[str, Any]] | None = None,
    *,
    token_threshold: int,
    turn_threshold: int = 0,
    force: bool = False,
    due: bool = False,
    wrote_any: list[bool] | None = None,
    preloaded_branches: tuple[Any, list[tuple[str | None, list[dict[str, Any]]]]] | None = None,
) -> WriteFailure | None:
    """Fold a session's conversation into memory. Nothing back on success.

    ``due`` (a compacted conversation) makes the per-turn call write one
    batch however small, and forget the conversation once nothing is left.

    Unforced, this is the after-every-turn call: one pass, which writes
    only if the session has crossed the threshold. Having written
    nothing because there is not yet enough is the ordinary outcome and
    not something to report.

    Forced, it is the session-boundary call, and it gets written however
    little there is: the threshold keeps short exchanges from each
    costing a call, and once a session is over there is no later batch
    to join. The threshold still bounds one call's worth, so a day-long
    session takes several passes — hence the loop. Stopping after the
    first pass would strand the rest for good, because the caller marks
    the session done on the way out.

    A ``WriteFailure`` means turns are still unwritten. Whatever
    ``write_session`` raises travels up to the backend, which is where
    a transaction code becomes retryable or not.
    """
    from . import is_enabled

    if not is_enabled():
        return None
    if not session_id:
        return WriteFailure(
            "no session id", retryable=False,
            reason_code=MemoryWriteFailureCode.MISSING_SESSION_ID,
        )
    from . import store

    if force:
        db, branches = (
            preloaded_branches
            if preloaded_branches is not None
            else _force_branches(session_id, messages)
        )
        candidates = [row for _, branch in branches for row in branch]
        rows = candidates
    else:
        db, branches = None, []
        rows = messages if messages is not None else _branch(session_id)
        candidates = rows
    if not _records(session_id, candidates):
        return None
    store.ensure()
    if not force:
        wrote = write_session(
            session_id, rows,
            token_threshold=token_threshold,
            turn_threshold=turn_threshold,
            force=due,
        )
        if wrote_any is not None:
            wrote_any.append(bool(wrote))
        return None
    for branch_index, (head, branch_rows) in enumerate(branches):
        if branch_index > 0 and head is not None:
            # Earlier branches may have marked shared ancestor turns written.
            branch_rows = db.get_branch(session_id, head) or []
        while True:
            pending = _pending(session_id, branch_rows)
            if not pending:
                break
            force_branch = branch_index == 0
            counter = _counter()
            if not force_branch and sum(
                counter(record.content) for record in pending
            ) < token_threshold:
                break
            if not write_session(
                session_id,
                branch_rows,
                token_threshold=token_threshold,
                force=force_branch,
            ):
                # Pending turns reached no topic file, so no source node
                # was marked and a later pass must retry this branch.
                return WriteFailure(
                    "the writer made no progress",
                    retryable=False,
                    reason_code=MemoryWriteFailureCode.WRITER_NO_PROGRESS,
                )
            if head is None:
                return WriteFailure(
                    "session nodes unavailable",
                    retryable=False,
                    reason_code=(
                        MemoryWriteFailureCode.SESSION_NODES_UNAVAILABLE
                    ),
                )
            branch_rows = db.get_branch(session_id, head) or []
    return None


def write(session_id: str, messages=None, *, token_threshold: int,
          turn_threshold: int = 0, force=False, due: bool = False):
    """Restore durable policy separately for each authorized destination."""
    from .policy import current, eligible, from_snapshot, node_policy, scope

    ticket = _compacted.ticket(session_id) if due else None
    preloaded_branches = None
    if force and session_id:
        preloaded_branches = _force_branches(session_id, messages)
        rows = [row for _, branch in preloaded_branches[1] for row in branch]
    else:
        rows = messages if messages is not None else _branch(session_id)
        if not force and _scheduled_branch(rows):
            # The per-turn pass reads the checked-out path, and the owner can
            # have a task's branch open when any turn finishes.
            return None
    policies = {}
    outer = current()
    for row in rows:
        # A report is never a source, so it names no destination either.
        if row.get("always_on_report") or not eligible(row):
            continue
        raw = node_policy(row)
        policy = from_snapshot(raw) if raw else None
        if outer is not None and policy != outer:
            continue
        key = (policy.agent_id, policy.epoch, policy.created_at, policy.write_space) if policy else None
        policies[key] = policy
    if not session_id:
        return _write_workspace(session_id, messages, token_threshold=token_threshold, force=force)
    if ticket is not None and not policies:
        _compacted.discard(session_id, ticket)
    from .project_layer import write_target
    wrote_any: list[bool] = []
    for policy in policies.values():
        with scope(policy), write_target(session_id):
            left = _write_workspace(
                session_id, messages,
                token_threshold=token_threshold,
                turn_threshold=turn_threshold,
                force=force, due=due, wrote_any=wrote_any,
                preloaded_branches=preloaded_branches,
            )
        if left is not None:
            return left
    if force or any(wrote_any):
        _live_turns.reset(session_id)
    # The compaction's pending turns are written once no memory the session
    # writes to took a batch this turn; one memory running out first leaves
    # the others their turns.
    if ticket is not None and not force and policies and not any(wrote_any):
        _compacted.discard(session_id, ticket)
    return None


def _changed_files(audit: list[dict[str, Any]]) -> list[str]:
    """The topic files an agent run committed a change to."""
    return changed_files_from_audit(audit)


def _session_label(db: Any, session_id: str) -> str:
    """How a history commit names the conversation it wrote from."""
    try:
        title = str((db.get_session(session_id) or {}).get("title") or "").strip()
    except Exception:  # noqa: BLE001 - a label must not fail the write
        title = ""
    title = " ".join(title.split())[:60]
    return f'"{title}" ({session_id})' if title else session_id


def _declined(audit: list[dict[str, Any]]) -> bool:
    """The run ended normally having tried no edit that failed.

    That is a writer deciding the batch holds nothing worth keeping. A run
    that spent its turns on edits that kept failing also ends without a
    change, and its batch is still owed to memory.
    """
    finished = any(entry.get("tool") == "agent" for entry in audit)
    return finished and not any(
        entry.get("status") == "error"
        and entry.get("tool") in ("ApplyRecords", "Write", "Edit", "Move", "Delete", "commit")
        for entry in audit
    )


def oversized_topics(root: Path) -> list[str]:
    """Topic files past the split size, largest first (``topics/core.md`` aside)."""
    from .management.workspace import TOPIC_SPLIT_BYTES
    sizes = [
        (path.stat().st_size, path.relative_to(root).as_posix())
        for path in (root / "topics").rglob("*.md")
        if path.relative_to(root).as_posix() != "topics/core.md"
    ]
    return [rel for size, rel in sorted(sizes, reverse=True) if size > TOPIC_SPLIT_BYTES]


def _regroup_workspace(root: Path, agent: Any) -> list[dict[str, Any]]:
    """File one workspace's notes into folders that follow meaning.

    Code does what needs no judgment (a folder holding a single note is
    folded into its parent). Each directory that still holds a flat run
    then gets one agent pass of its own, in its own commit. A pass whose
    edits are rejected leaves that run for the next night.
    """
    from .management import filing
    from .management.api import regroup_topics

    audit: list[dict[str, Any]] = []
    filing.regroup(root)
    from .budget import organize_capped

    for directory, _count in filing.flat_runs(root / "topics"):
        if organize_capped(root):
            break
        try:
            audit += regroup_topics(root, agent=agent, directory=directory)
        except TransactionError as exc:
            if exc.code == "CONCURRENT_UPDATE":
                raise
            logger.warning("memory: regrouping %s failed: %s", directory, exc)
            continue
        git_commit_state(root, f"memory: regroup {directory}")
    return audit


def regroup(
    *,
    root: str | Path | None = None,
    plan: Any = None,
    dry_run: bool = False,
    model: str | None = None,
) -> dict[str, Any]:
    """File notes into folders, on demand (``openprogram memory regroup``).

    ``root`` names one workspace; without it the personal workspace and
    every project's are done. With ``plan`` the listed moves are applied
    and no model runs; ``dry_run`` only reports. Otherwise each workspace
    gets the mechanical pass and then an agent pass per flat run, as the
    nightly reorganize gives it.
    """
    from . import is_enabled, project_layer, store
    from .management import filing

    if root is not None:
        roots = [Path(root).expanduser().resolve()]
        if not (roots[0] / "topics").is_dir():
            raise ValueError(f"not a memory workspace: {roots[0]}")
    else:
        if plan is not None:
            raise ValueError("a plan applies to one workspace: name it with root")
        if not is_enabled():
            return {"status": "disabled"}
        roots = [store.ensure(), *project_layer.project_roots()]
    reports: dict[str, Any] = {}
    agent = None
    for workspace in roots:
        if plan is not None or dry_run:
            reports[str(workspace)] = filing.regroup(workspace, plan, dry_run=dry_run)
            continue
        try:
            with workspace_write_lock(workspace, timeout_s=5.0):
                before = filing.problems(workspace / "topics")
                if before and agent is None:
                    agent = _agent(model)
                audit = _regroup_workspace(workspace, agent) if before else []
                reports[str(workspace)] = {
                    "problems_before": before,
                    "problems_after": filing.problems(workspace / "topics"),
                    "changed_files": _changed_files(audit),
                }
        except TransactionError as exc:
            reports[str(workspace)] = {"status": "failed", "error": exc.message}
    return {"status": "ok", "workspaces": reports}


def reorganize(*, model: str | None = None) -> dict[str, Any]:
    """The nightly pass: filing, oversized files, then what changed.

    Writing only ever makes files longer; nothing shortens them. Left
    alone a workspace becomes one enormous file per subject with its
    timeline cut into pieces by topic, which is the shape that makes
    ordering and counting questions unanswerable.

    ``changed_files`` is what this pass actually rewrote. What to
    rearrange is the model's judgment, and a model that judges there is
    nothing to do does nothing, silently and correctly under its own
    criterion. An empty list is what makes that visible; ``topics``
    counts the workspace's files and ``organized`` the ones the organize
    step was given (``organizing.organize_scope``).
    """
    from . import is_enabled, store
    from .organizing import organize_changed

    if not is_enabled():
        return {"status": "disabled"}

    root = store.ensure()
    topics = list((root / "topics").rglob("*.md"))
    if not topics:
        return {"status": "empty", "topics": 0, "changed_files": []}
    from .organizing import changed_topics
    from .runtime.state import RuntimeStateStore

    state = RuntimeStateStore(root).load()
    if (
        state.last_organized_commit
        and not state.organize_pending
        and not changed_topics(root, state.last_organized_commit)
    ):
        # No Topic changed since the last pass reached this commit. The
        # filing and oversized-file passes would be handed the same files
        # as last night and pay for the same answer.
        return {
            "status": "unchanged", "topics": len(topics),
            "organized": 0, "changed_files": [],
        }
    try:
        with workspace_write_lock(root, timeout_s=5.0):
            agent = _agent(model)
            audit: list[dict[str, Any]] = []
            # Filing comes first, so the passes below read the tree the
            # way it will stay.
            audit += _regroup_workspace(root, agent)
            # One pass over every file runs out before it reaches a large
            # file late in the list, so each oversized file gets a pass of
            # its own first, then the whole workspace gets the usual one.
            # Each pass is its own commit, so one bad pass can be undone
            # without losing the others.
            from .budget import organize_capped

            for path in oversized_topics(root):
                if organize_capped(root):
                    break
                audit += organize_topics(root, agent=agent, touched={path})
                git_commit_state(root, f"memory: split {path}")
            # Then the files changed since the last organize pass, and
            # those linked to them. Nothing changed, no model call.
            organized = organize_changed(root, agent=agent, force=True)
    except TransactionError as exc:
        if exc.code == "CONCURRENT_UPDATE":
            return {"status": "busy", "topics": len(topics), "changed_files": []}
        raise
    return {
        "status": organized["status"],
        "topics": len(topics),
        "organized": organized["topics"],
        "changed_files": sorted({*_changed_files(audit), *organized["changed_files"]}),
    }
