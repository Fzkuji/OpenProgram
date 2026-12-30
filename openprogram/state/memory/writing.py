"""Turn conversation into memory, once there is enough of it.

Folding turns into topic files costs a model call, so it waits until a
batch has gathered rather than a call per turn. By default a live
conversation is written when its context is compacted, and an idle one
after ``memory.writer.idle_minutes``; ``memory.writer.trigger`` at
``tokens`` writes each time ``memory.writer.trigger_tokens`` gather.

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

from .backend import MemoryWriteFailureCode, WriteFailure
from .management import load_memory_config, organize_topics
from .management.agent import _run_agent
from .management.api import extract_facts, render_writer_task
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
    model: str | None = None, *, session_model: str | None = None,
) -> MemoryWriterAgent:
    """A detached writer on the model this write should use.

    ``model`` (an explicit request) and then the ``memory.writer.model``
    setting win. Otherwise a conversation is written on the model it was
    chatting with (``session_model``), and an organize pass, which
    belongs to no conversation, on the last used chat model. The runtime
    falls back to the default Agent's model, then the last used one, when
    that model no longer resolves or cannot be used.
    """
    from openprogram.state.user.config import read_config
    from .writer_agent import writer_agent

    configured = (((read_config().get("memory") or {}).get("writer") or {})
                  .get("model"))
    configured = str(configured).strip() if configured else None
    return writer_agent(model or configured or session_model or None)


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


def _records(
    session_id: str, messages: list[dict[str, Any]]
) -> list[ChatTurn]:
    """Conversation turns as a write reads them, in session order.

    The words that may become memory (``waiting_turns.turn_source``), from
    turns this execution's memory policy covers.
    """
    imported = load_memory_config().writer_imported_sessions
    rows: list[ChatTurn] = []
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
        authority = source.authority
        rows.append(ChatTurn(
            session_id=session_id or "session",
            message_id=source.message_id,
            ordinal=index,
            role=message["role"],
            content=source.text,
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


def write_batch(
    memory_dir: str | Path,
    *,
    agent: Any,
    observation_date: str,
    turns: list[tuple[str, str]],
    refs: list[str],
    config: Any = None,
    batch_commit: BatchCommit | None = None,
) -> list[str] | None:
    """Write one batch in two phases. The changed topic files, ``[]`` when
    the batch holds nothing worth keeping, None when it is still owed.

    Phase one reads the conversation alone and lists what is worth
    keeping, without tools or the workspace (Codex's memory pipeline
    extracts first and consolidates second). Nothing listed ends the
    batch there, as a writer that declines it would, for a fraction of
    the writer's prompt. Otherwise phase two is the writer run, handed
    those facts and the whole conversation to cite from. A reply phase
    one cannot read sends the batch to phase two as it is.
    """
    sessions = [{
        "observation_date": observation_date, "turns": turns, "refs": refs,
    }]
    facts = extract_facts(memory_dir, agent=agent, sessions=sessions, config=config)
    if facts == []:
        return []
    if batch_commit is not None:
        batch_commit.validate()
    audit = _run_agent(
        memory_dir,
        agent=agent,
        task=render_writer_task(sessions, memory_dir=memory_dir, facts=facts),
        config=config,
        stage="write",
        allowed_new_source_refs=set(refs),
        batch_commit=batch_commit,
    )
    changed = _changed_files(audit)
    if not changed:
        # Nothing installed. A writer that judged the batch not worth
        # keeping is done with it; one whose edits kept failing is not.
        return [] if _declined(audit) else None
    return changed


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

    def get_agent():
        nonlocal agent
        if agent is None:
            agent = _agent(model, session_model=chat_model(messages))
        return agent

    def commit_repair() -> None:
        git_commit_state(root, "memory: verify batch")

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
        changed = write_batch(
            commit.memory_dir, agent=get_agent(), observation_date=observed,
            turns=turns, refs=refs, config=memory_config, batch_commit=commit,
        )
        if not changed:
            return changed
        if memory_config.writer_verify:
            from .management.verification import verify_after_write

            changed = sorted({*changed, *verify_after_write(
                commit.memory_dir, agent=get_agent(),
                observation_date=observed, turns=turns, refs=refs,
                batch_commit=BatchCommit(root, commit.validate, commit_repair),
            )})
        return changed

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
    """Current head path first, followed by the other live tip paths."""
    from openprogram.state.store.session.session_store.branches import live_heads

    session = db.get_session(session_id)
    heads = live_heads((session or {}).get("head_id"), db.list_branches(session_id))
    branches = [
        (head, db.get_branch(session_id, head) or []) for head in heads
    ]
    if not branches and fallback is not None:
        branches.append((None, fallback))
    return [branch for branch in branches if not _scheduled_branch(branch[1])]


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
        db, branches = _force_branches(session_id, messages)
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
    rows = messages if messages is not None else _branch(session_id)
    if force and session_id:
        _, branches = _force_branches(session_id, messages)
        rows = [row for _, branch in branches for row in branch]
    elif not force and _scheduled_branch(rows):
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
    return sorted({
        path
        for entry in audit
        if entry.get("tool") == "commit" and entry.get("status") == "ok"
        for path in entry.get("topic_paths") or []
    })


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
        and entry.get("tool") in ("Write", "Edit", "Delete", "commit")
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
