"""Session watcher — forces a memory write when a conversation goes idle.

Reads the session list when the next conversation it knows of goes idle
or its retry comes due, and at most ``poll_interval`` seconds apart (a
conversation written since the last pass goes idle no sooner than
``idle_minutes`` later, so it is seen in time). For any session whose
``updated_at`` exceeds ``idle_minutes`` and which we haven't already
handled, hands the message list to the memory backend's
``write(..., force=True)``, which runs the writer over whatever the
per-turn path left behind. A session whose stored facts show that nothing
waits is not read.

Everything the watcher keeps lives in one file, ``ingest-state.json`` in
the personal memory's runtime directory: conversations may move between
projects, so their bookkeeping cannot live in any one project's memory.
The runtime directory is outside the workspace revision, so a file that
changes on every poll never looks like a concurrent write.

A failed write is recorded at the scope of its cause:

- the conversation, keyed by its watermark (``updated_at``): a failure
  that comes back for the same input is offered at most
  ``SESSION_MAX_ATTEMPTS`` times, ``SESSION_RETRY_SPACING`` apart, and
  again once the conversation moves on;
- the memory it writes to: recorded once, and every conversation writing
  there is passed over until that memory is edited, the configuration
  changes or the process restarts;
- the writer's model sign-in: recorded once, and every conversation is
  passed over until a sign-in or the configuration changes;
- nothing, for a cause that ends by itself: the wait doubles from the
  poll interval up to six hours and never gives up.
"""
from __future__ import annotations

import contextlib
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import ingest_state, store
from ._io import file_lock as _io_file_lock
from .backend import MemoryWriteFailureCode, WriteFailure
from .ingest_state import (
    CREDENTIAL_REASON_CODES,
    DEFAULT_POLL_INTERVAL,
    RETRY_BASE_DELAY,
    RETRY_MAX_DELAY,
    SESSION_MAX_ATTEMPTS,
    SESSION_RETRY_SPACING,
    STATE_FILE,
    STATE_VERSION,
    TRANSIENT_REASON_CODES,
    WORKSPACE_REASON_CODES,
    WatcherStateError,
    _BOOT,
    empty_state as _empty_state,
    failure_scope as _scope,
    retry_due as _due,
    same_dir as _same_dir,
    valid_session_entry as _valid_session,
)
from .waiting_turns import scheduled_branch as _scheduled_branch

logger = logging.getLogger(__name__)

DEFAULT_IDLE_MINUTES = 20

SESSION_PAGE = 500


def _watcher_lock_path() -> Path:
    return store.state_dir() / "session-end.lock"


@contextmanager
def watcher_lock(*, timeout_s: float = 0.0):
    """Exclusive cross-process claim on one watcher pass.

    Two workers polling the same session DB would otherwise both call the
    writer for the same idle session, paying twice for one write and
    racing each other's processed state.
    """
    path = _watcher_lock_path()
    try:
        with _io_file_lock(path, timeout_s=timeout_s, mode=0o600, reentrant=False):
            yield
    except TimeoutError:
        raise WatcherStateError(
            "another memory watcher holds the session-end lock"
        ) from None


def _state_path() -> Path:
    return ingest_state.state_path()


def load_state() -> dict[str, Any]:
    """Everything the watcher has recorded."""
    return ingest_state.load_state(_state_path())


def _save_state(state: dict[str, Any]) -> None:
    ingest_state.save_state(state, _state_path())


def _save_state_safely(state: dict[str, Any]) -> None:
    try:
        _save_state(state)
    except Exception as exc:  # noqa: BLE001 - a lost backoff costs one retry
        logger.debug("memory: watcher state not saved: %s", exc)


def _load_processed() -> dict[str, float]:
    """Conversations written as far as they went, by their ``updated_at``."""
    return load_state()["processed"]


def _save_processed(processed: dict[str, float]) -> None:
    state = load_state()
    state["processed"] = dict(processed)
    _save_state(state)


def load_retries() -> dict[str, dict[str, Any]]:
    """Conversations waiting to be offered again, and the ones stopped."""
    try:
        return load_state()["sessions"]
    except WatcherStateError:
        return {}


def retries_for(memory_dir: Path | str) -> dict[str, dict[str, Any]]:
    """The entries of conversations that write to ``memory_dir``."""
    from openprogram.state.store.project.layout import personal_memory_dir

    personal = personal_memory_dir()
    return {
        session_id: entry for session_id, entry in load_retries().items()
        if _same_dir(entry.get("workspace") or personal, memory_dir)
    }


def _target_root(session_id: str) -> Path:
    """The primary memory this session's background writing lands in."""
    try:
        from .project_layer import write_root

        target = write_root(session_id)
    except Exception:  # noqa: BLE001 - the personal memory is the default
        target = None
    return Path(target) if target is not None else store.root()


def _target_roots(session_id: str) -> tuple[Path, ...]:
    """All memory workspaces a session's dual-layer write may touch."""
    primary = _target_root(session_id)
    try:
        personal = store.root()
    except Exception:  # noqa: BLE001
        return (primary,)
    if _same_dir(primary, personal):
        return (primary,)
    return (primary, personal)


def _config_digest() -> str:
    return ingest_state.config_digest()


def _logins_digest() -> str:
    return ingest_state.logins_digest()


def _workspace_digest(memory_dir: Path | str) -> str:
    return ingest_state.workspace_digest(memory_dir)


def _expire_stops(state: dict[str, Any]) -> bool:
    """Drop the stops whose cause may be gone. True when any went."""
    if not state["workspaces"] and not state["credentials"]:
        return False
    config = _config_digest()
    changed = False
    for key, stop in list(state["workspaces"].items()):
        if (
            stop.get("boot") != _BOOT
            or stop.get("config") != config
            or stop.get("revision") != _workspace_digest(key)
        ):
            del state["workspaces"][key]
            changed = True
    if state["credentials"]:
        logins = _logins_digest()
        for key, stop in list(state["credentials"].items()):
            if stop.get("config") != config or stop.get("logins") != logins:
                del state["credentials"][key]
                changed = True
    return changed


def _stop(left: WriteFailure, now: float, **fingerprints: str) -> dict[str, Any]:
    return ingest_state.make_stop(
        left, now, config_fn=_config_digest, **fingerprints,
    )


def _retry_after(
    entry: dict[str, Any] | None,
    left: WriteFailure,
    updated_at: float,
    now: float,
    workspace: Path | str | None = None,
) -> dict[str, Any]:
    return ingest_state.retry_after(
        entry,
        left,
        updated_at,
        now,
        workspace,
        retry_base_delay=RETRY_BASE_DELAY,
        retry_max_delay=RETRY_MAX_DELAY,
        session_retry_spacing=SESSION_RETRY_SPACING,
        session_max_attempts=SESSION_MAX_ATTEMPTS,
    )


def _all_sessions(db: Any) -> list[dict[str, Any]]:
    """Every session, paged, so the list size cannot silently drop old ones.

    A single ``limit=500`` call returns the 500 most recently updated
    sessions — which are exactly the ones least likely to be idle.
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    offset = 0
    while True:
        page = db.list_sessions(limit=SESSION_PAGE, offset=offset,
                               include_archived=True, with_record=True)
        if not page:
            return rows
        for row in page:
            session_id = str(row.get("id") or "")
            if session_id and session_id not in seen:
                seen.add(session_id)
                rows.append(row)
        if len(page) < SESSION_PAGE:
            return rows
        offset += SESSION_PAGE


def start_idle_session_watcher(
    *,
    idle_minutes: int | None = None,
    poll_interval: int = DEFAULT_POLL_INTERVAL,
) -> threading.Thread | None:
    """Spawn the watcher thread. Returns the thread or None if disabled.

    ``idle_minutes`` left unset follows ``memory.writer.idle_minutes``,
    read again on every pass."""
    from . import is_enabled

    if not is_enabled():
        logger.info("memory session-end watcher disabled by memory.backend=none")
        return None
    if os.environ.get("OPENPROGRAM_NO_SESSION_END", "").strip() in ("1", "true", "yes"):
        logger.info("memory session-end watcher disabled by env")
        return None

    def _loop() -> None:
        startup_pass()
        # Initial wait so we don't process freshly-resumed sessions.
        time.sleep(poll_interval)
        while True:
            try:
                _scan(idle_minutes if idle_minutes is not None else configured_idle_minutes())
            except Exception as e:  # noqa: BLE001
                logger.debug("session-end scan failed: %s", e)
            organize_after_scan()
            time.sleep(_wait_after_scan(poll_interval))

    t = threading.Thread(target=_loop, name="memory-session-end", daemon=True)
    t.start()
    return t


def configured_idle_minutes() -> int:
    """``memory.writer.idle_minutes``; the default when it cannot be read."""
    try:
        from .management.config import load_memory_config

        return load_memory_config().writer_idle_minutes
    except Exception:  # noqa: BLE001 - a bad config never stops the watcher
        return DEFAULT_IDLE_MINUTES


def organize_after_scan() -> None:
    """Organize the memories whose writes have reached the thresholds.

    Writing never organizes, so a write costs the same however large the
    memory is. This pass, after each scan, is where the writes the scan and
    the per-turn path made are organized once enough have gathered; most
    passes find none due and make no model call. Never raises.
    """
    try:
        from .scheduler import organize_due_spaces

        report = organize_due_spaces()
    except Exception as exc:  # noqa: BLE001 - organizing never stops the watcher
        logger.warning("memory organize after scan failed: %s", exc)
        return
    ran = {
        name: entry for name, entry in report.items()
        if isinstance(entry, dict) and entry.get("status") not in ("not_due", "disabled", "capped")
    }
    if ran:
        logger.info("memory organize after scan: %s", ran)


# The record of Topic files a repair agent could not fix. There is no
# repair any more (a file another tool wrote is read as it is), so a record
# left by an earlier version is deleted where it lies.
_RETIRED_RECORDS = ("unrepaired-topics.json",)


def _memory_roots() -> list[Path]:
    """The personal memory and every project memory on this profile."""
    roots = [store.root()]
    with contextlib.suppress(Exception):  # noqa: BLE001 - the personal memory still counts
        from .project_layer import project_roots

        roots.extend(project_roots())
    return roots


def startup_pass(roots: list[Path] | None = None) -> None:
    """What the Worker does once per memory when it starts: drop retired
    runtime records, and redraw the map's list of files written outside
    OpenProgram (they may have arrived while it was down). Never raises."""
    from .runtime import memory_guide
    from .workspace_layout import runtime_dir

    for root in roots if roots is not None else _memory_roots():
        try:
            root = Path(root)
            if not (root / "topics").is_dir():
                continue
            for name in _RETIRED_RECORDS:
                (runtime_dir(root) / name).unlink(missing_ok=True)
            memory_guide.refresh_outside_map(root)
        except Exception as exc:  # noqa: BLE001 - one memory never stops the rest
            logger.debug("memory: startup pass skipped %s: %s", root, exc)


#: When the last pass found something it will have to do: the earliest
#: idle deadline or retry of a conversation it passed over (``time.time()``).
_next_due: float | None = None


def _wait_after_scan(poll_interval: float) -> float:
    """Seconds to sleep after a pass: until the next known deadline, at
    most ``poll_interval``."""
    due = _next_due
    if due is None:
        return poll_interval
    return min(float(poll_interval), max(1.0, due - time.time() + 1.0))


def _collect_eligible_messages(db: Any, session_id: str) -> list[dict[str, Any]]:
    """Collect messages on the active branch of ``session_id`` (matching the writer)."""
    rows = list(db.get_branch(session_id) or [])
    return [] if _scheduled_branch(rows) else rows


def _nothing_waits(
    db: Any,
    session_id: str,
    *,
    pre_facts: dict[str, Any] | None = None,
    has_pre_facts: bool = False,
    workspace_id_cache: dict[Path, str] | None = None,
    backend_is_local: bool | None = None,
) -> bool:
    """Whether the facts stored beside the conversation show that a write
    would find no turn. False when they do not hold now or do not tell: the
    conversation is then read.

    Asked as ``writing.write`` asks: once per execution policy among the
    turns, each in the memory that policy writes to.
    """
    from . import get_backend
    from .local_backend import LocalMemoryBackend
    from .policy import eligible, from_snapshot, scope
    from .project_layer import write_target, written_elsewhere
    from .waiting_turns import waiting_counts

    if not hasattr(db, "facts_for"):
        return False  # Another memory system does not go by the markers.
    if backend_is_local is None:
        backend_is_local = isinstance(get_backend(), LocalMemoryBackend)
    if not backend_is_local:
        return False
    try:
        facts = pre_facts if has_pre_facts else db.facts_for([session_id], wait=0).get(session_id)
        groups = facts["memory"] if facts else None
        if groups is None or any(turns is None for *_, turns in groups):
            return False
        policies = {json.dumps(raw, sort_keys=True): raw
                    for raw in (source.get("memory_policy") for _, _, source, _ in groups)}
        for raw in policies.values():
            if raw is not None and not eligible({"memory_policy": raw}):
                continue
            with scope(None if raw is None else from_snapshot(raw)), write_target(session_id):
                # Only workspace_id() is root-scoped; written_elsewhere() is session-specific.
                root_key = store.root() if workspace_id_cache is not None else None
                if root_key is not None and root_key in workspace_id_cache:
                    own_id = workspace_id_cache[root_key]
                else:
                    own_id = store.workspace_id()
                    if root_key is not None:
                        workspace_id_cache[root_key] = own_id
                written = {own_id, *written_elsewhere()}
                unwritten = [group for group in groups if group[0] not in written]
                if not unwritten:
                    continue
                if waiting_counts({session_id: unwritten}, None)[session_id] != 0:
                    return False
    except Exception as exc:  # noqa: BLE001 - reading the conversation decides
        logger.debug("memory: waiting turns of %s not told by its facts: %s", session_id, exc)
        return False
    return True


def _scan(idle_minutes: int) -> int:
    """One pass. Returns number of sessions processed."""
    try:
        from openprogram.state.store.current import current_store
    except Exception:
        return 0
    db = current_store()
    with watcher_lock():
        return _scan_locked(db, idle_minutes)


def _scan_locked(
    db: Any, idle_minutes: int, *, inter_session_pause: float = 0.05,
) -> int:
    global _next_due
    now = time.time()
    cutoff = now - idle_minutes * 60
    due: list[float] = []
    state = load_state()
    processed = state["processed"]
    retries = state["sessions"]
    n_done = 0
    inspected = 0
    skipped = False
    sessions = _all_sessions(db)
    dirty = _expire_stops(state)
    # A deleted conversation has nothing left to retry.
    listed = {str(s.get("id") or "") for s in sessions}
    for session_id in [k for k in retries if k not in listed]:
        del retries[session_id]
        dirty = True
    if dirty:
        _save_state_safely(state)
    candidates: list[tuple[str, float, dict[str, Any] | None, Path]] = []
    for s in sessions:
        if state["credentials"]:
            # The writer cannot sign in: no conversation can be written
            # until that changes.
            break
        sid = s.get("id")
        updated_at = float(s.get("updated_at", 0))
        if not sid or updated_at == 0:
            continue
        if updated_at > cutoff:
            # Still active; skip until it goes idle.
            due.append(updated_at + idle_minutes * 60)
            continue
        if processed.get(sid) == updated_at:
            # Already processed at this exact updated_at.
            continue
        entry = retries.get(sid)
        if not _due(entry, updated_at, now):
            # Waiting out its backoff, or stopped until it changes.
            if entry is not None and not entry.get("stopped"):
                due.append(float(entry["next_at"]))
            continue
        target = _target_root(sid)
        targets = _target_roots(sid)
        if any(str(root) in state["workspaces"] for root in targets):
            # One of the workspaces this session writes to is stopped.
            continue
        candidates.append((sid, updated_at, entry, target))

    facts_by_id: dict[str, Any] = {}
    has_batch_facts = False
    backend_is_local: bool | None = None
    workspace_id_cache: dict[Path, str] = {}
    if candidates and hasattr(db, "facts_for"):
        from . import get_backend
        from .local_backend import LocalMemoryBackend

        backend_is_local = isinstance(get_backend(), LocalMemoryBackend)
        if backend_is_local:
            try:
                facts_by_id = db.facts_for([sid for sid, *_ in candidates], wait=0)
                has_batch_facts = True
            except Exception as exc:  # noqa: BLE001 - fall back to reading conversations
                logger.debug("memory: batch facts_for failed: %s", exc)
                backend_is_local = False

    for sid, updated_at, entry, target in candidates:
        if state["credentials"]:
            break
        if any(str(root) in state["workspaces"] for root in _target_roots(sid)):
            continue
        if _nothing_waits(
            db, sid,
            pre_facts=facts_by_id.get(sid) if has_batch_facts else None,
            has_pre_facts=has_batch_facts,
            workspace_id_cache=workspace_id_cache,
            backend_is_local=backend_is_local,
        ):
            # As after a write that found nothing. Saved once after the loop:
            # no model call would be repeated if this were lost.
            retries.pop(sid, None)
            processed[sid] = updated_at
            skipped = True
            continue
        if inspected > 0 and inter_session_pause > 0:
            time.sleep(inter_session_pause)
        inspected += 1
        try:
            messages = _collect_eligible_messages(db, sid)
        except Exception:
            continue
        if not messages:
            processed[sid] = updated_at
            _save_state(state)
            continue
        left = _process_session(sid, messages, target=target)
        code = str(getattr(left, "reason_code", "") or "") if left else ""
        scope = _scope(code) if left is not None else ""
        retry = None
        stopped_scope = None
        if left is None:
            retries.pop(sid, None)
        elif scope == "credential":
            state["credentials"]["writer"] = _stop(
                left, time.time(), logins=_logins_digest(),
            )
            stopped_scope = scope
        elif scope == "workspace":
            state["workspaces"][str(target)] = _stop(
                left, time.time(), boot=_BOOT, revision=_workspace_digest(target),
            )
            stopped_scope = scope
        elif left.retryable:
            retry = _retry_after(entry, left, updated_at, time.time(), target)
            retries[sid] = retry
            if not retry["stopped"]:
                due.append(float(retry["next_at"]))
        else:
            retries.pop(sid, None)
        # 事件层 tap：空闲会话写入记忆的起止（B 类）。懒 import 防循环。
        from openprogram.state.event_sink import emit_safe
        emit_safe("memory.ingest_ended", "system", {
            "ok": left is None,
            "retryable": retry is not None and not retry["stopped"],
            "reason": left.reason if left else "",
            **({
                "attempt": retry["attempts"],
                "next_attempt_at": None if retry["stopped"] else retry["next_at"],
            } if retry is not None else {}),
        }, {"session": sid})
        if stopped_scope is not None or (retry is not None and retry["stopped"]):
            # Another poll would pay for the same failure. The writer
            # status of that memory says it stopped.
            logger.warning(
                "memory: writing stopped for %s (%s: %s)",
                sid if stopped_scope is None else f"every conversation ({stopped_scope})",
                code, left.reason,
            )
            from .runtime.writer_status import record_failure

            record_failure(target, code or None, retryable=False)
            _save_state_safely(state)
            continue
        if retry is not None:
            # Nothing terminal happened, so nothing is recorded as
            # processed: a later poll offers this session again.
            logger.info(
                "memory: write incomplete for %s (%s); retry %d in %ds",
                sid, left.reason, retry["attempts"],
                int(retry["next_at"] - retry["last_at"]),
            )
            _save_state_safely(state)
            continue
        if left is None:
            n_done += 1
        else:
            # Offering it again produces the same refusal, so stop
            # offering it. The event above is what says so out loud.
            logger.warning(
                "memory: giving up on %s (%s)", sid, left.reason
            )
        # A terminal outcome is persisted before the next session is
        # touched: a crash mid-pass must not replay a model call that
        # already happened.
        processed[sid] = updated_at
        _save_state(state)
    if skipped:
        _save_state_safely(state)
    _next_due = min(due, default=None)
    return n_done


def _process_session(
    session_id: str,
    messages: list[dict[str, Any]],
    *,
    target: Path | None = None,
) -> WriteFailure | None:
    """Write an idle conversation into memory.

    Returns nothing once the session is written — the caller marks it
    processed. A ``WriteFailure`` carries why it is not, and whether
    a later poll could finish it.

    Per-turn writing already handles a live session once enough has
    gathered; this catches the remainder, which would otherwise sit
    unwritten because the conversation ended below the threshold. The
    cursor makes the overlap harmless: whatever the live path already
    wrote is skipped here.

    A failure is recorded in ``target``, the memory the session writes to,
    where a success is recorded too.
    """
    from openprogram.state.event_sink import emit_safe
    emit_safe("memory.ingest_started", "system",
              {"messages": len(messages)}, {"session": session_id})

    try:
        from . import get_backend
        backend = get_backend()
        from .policy import node_policy
        if any(node_policy(row) is not None for row in messages) and not getattr(backend, "supports_execution_policy", False):
            left = WriteFailure("Memory backend cannot enforce execution policy", reason_code=MemoryWriteFailureCode.MEMORY_PROVIDER_RESOLUTION_FAILED)
        else:
            left = backend.write(
                messages, session_id=session_id, force=True,
            )
    except Exception as exc:  # noqa: BLE001
        # Only an explicit transient verdict justifies another poll. An
        # unclassified exception may be a permanent config/auth failure.
        logger.info("memory: write deferred for %s (%s)", session_id, exc)
        verdict = getattr(exc, "retryable", None)
        left = WriteFailure(
            str(exc), retryable=False if verdict is None else bool(verdict),
            reason_code=MemoryWriteFailureCode.WRITER_FAILURE_UNKNOWN,
        )
    if left is not None:
        from .runtime.writer_status import record_failure

        try:
            root = target if target is not None else store.root()
        except Exception as exc:  # noqa: BLE001 - status cannot fail a scan
            logger.debug("memory writer status root was unavailable: %s", exc)
        else:
            record_failure(
                root, getattr(left, "reason_code", None),
                retryable=left.retryable,
            )
    return left
