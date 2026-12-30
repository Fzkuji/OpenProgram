"""Propagate OpenProgram archive/unarchive changes back to supported external harnesses.

When the user archives or unarchives a conversation in OpenProgram, any linked
external sessions (via ``imported_from`` or ``harness_threads``) are updated in
their native harness when that harness supports reversible archiving:

* **Codex** (App & CLI): ``thread/archive`` / ``thread/unarchive`` RPC on a
  short-lived ``codex app-server`` (plus Codex App catalog cleanup on archive).
* **Antigravity App**: ``ConversationService/UpdateConversation`` on the running
  app's local Connect HTTP server (never cold-starts the app just to archive;
  ``agy`` CLI and T3 Code profiles have no archive).
* **Claude Desktop** (Code tab): atomic ``isArchived`` update in
  ``claude-code-sessions/*/*/local_*.json`` when idle (terminal ``claude`` CLI
  and OpenProgram-created sessions have no archive).
* **DeepSeek Harness** (Desktop App): atomic update of
  ``global.archivedSessionIds`` in ``storages/workspace.json`` when idle
  (ACP-only sessions not listed by the app are skipped).
* **Cursor** (Editor & CLI), **Hermes**, **Gemini CLI**: unsupported outbound
  (local archive only).

Deferred/pending outbound states are retried on the live follower's reconcile
pass (``flush_pending``) and shield the session from ``app_removals.follow`` so
inbound sync never bounces a user's action back.
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.state.store.session.external_import import (
    antigravity,
    app_removals,
    app_sync,
    claude_live,
    codex,
    codex_threads,
    deepseek_harness,
    engine_turns,
)
from openprogram.state.store.session.external_import.model import (
    ANTIGRAVITY,
    CLAUDE_CODE,
    CODEX,
    CURSOR,
    DEEPSEEK_HARNESS,
    GEMINI_CLI,
    HERMES,
    PROVIDER_TO_AGENT,
)

_log = logging.getLogger(__name__)

SYNC_FIELD = "external_archive_sync"

SYNCED = "synced"
DEFERRED = "deferred"
UNSUPPORTED = "unsupported"
FAILED = "failed"
PENDING = "pending"

MAX_RETRY_TRIES = 20
_RETRY_BASE_SECONDS = 30.0
_RETRY_MAX_SECONDS = 300.0
_ALLOW_IN_TESTS = False

@dataclass(frozen=True)
class Target:
    """An external harness conversation linked to an OpenProgram session."""

    agent: str
    source_id: str
    path: Optional[str] = None
    via: Optional[str] = None


@dataclass(frozen=True)
class Outcome:
    """Result of propagating an archive flag to one external target."""

    status: str
    reason: str = ""
    target: Optional[Target] = None


def sync_enabled() -> bool:
    """Whether OpenProgram should propagate archive changes to external harnesses."""
    try:
        from openprogram.state.settings import setting_value
        return bool(setting_value("harnesses.sync_archive"))
    except Exception:  # noqa: BLE001 - fall back to enabled if settings cannot be read
        return True


def resolve_targets(row: dict[str, Any]) -> list[Target]:
    """Return deduplicated external targets for ``row``, excluding sessions in OpenProgram's trash."""
    merged: dict[tuple[str, str], Target] = {}

    def add(agent: Optional[str], source_id: Optional[str],
            path: Optional[str] = None, via: Optional[str] = None) -> None:
        if not agent or not source_id:
            return
        key = (str(agent), str(source_id))
        prev = merged.get(key)
        merged[key] = Target(
            agent=key[0],
            source_id=key[1],
            path=path or (prev.path if prev else None),
            via=via or (prev.via if prev else None),
        )

    imported = row.get("imported_from")
    if isinstance(imported, dict):
        add(imported.get("agent"), imported.get("source_id"), path=imported.get("path"))

    threads = row.get("harness_threads")
    if isinstance(threads, dict):
        for provider, records in threads.items():
            agent = PROVIDER_TO_AGENT.get(provider)
            if not agent or not isinstance(records, dict):
                continue
            for record in records.values():
                if isinstance(record, dict) and record.get("machine"):
                    continue  # kept by the agent of another machine, which no app here shows
                if isinstance(record, dict) and record.get("thread_id"):
                    add(agent, str(record["thread_id"]), via=record.get("via"))

    held = app_removals.in_trash()
    return [t for t in merged.values() if f"{t.agent}:{t.source_id}" not in held]


def _codex_archived_state(home: Path, thread_id: str) -> Optional[bool]:
    """Return Codex's current ``archived`` boolean for ``thread_id``, or ``None`` if absent."""
    db = codex_threads.state_db(home)
    if db is None:
        return None
    try:
        with codex_threads._connect(db) as conn:
            row = conn.execute("SELECT archived FROM threads WHERE id = ?", (thread_id,)).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    return bool(row["archived"])


def _sync_codex(target: Target, archived: bool, *, codex_home: Optional[Path] = None) -> Outcome:
    from openprogram.runtime.harnesses.codex import client as codex_client

    home = Path(codex_home or codex.default_home())
    if engine_turns.is_running(("codex-harness", target.source_id)):
        return Outcome(DEFERRED, "turn running", target)
    if target.source_id.lower() in codex_threads.locked_ids(home):
        return Outcome(DEFERRED, "thread locked by Codex", target)

    current = _codex_archived_state(home, target.source_id)
    if current is None:
        return Outcome(UNSUPPORTED, "codex thread not in state db", target)
    if current == bool(archived):
        return Outcome(SYNCED, "already in target state", target)

    if codex_client.binary_path() is None:
        return Outcome(UNSUPPORTED, "codex binary not installed", target)

    server = None
    try:
        server = codex_client.start_app_server([], {"CODEX_HOME": str(home)})
        method = "thread/archive" if archived else "thread/unarchive"
        server.request(method, {"threadId": target.source_id}, timeout=30.0)
    except (codex_client.AppServerError, OSError) as exc:
        msg = str(exc)
        lowered = msg.lower()
        if any(tok in lowered for tok in ("lock", "busy", "sqlite", "timeout", "did not answer", "exited", "stopped")):
            return Outcome(DEFERRED, msg, target)
        return Outcome(FAILED, msg, target)
    finally:
        if server is not None:
            try:
                server.close()
            except Exception:  # noqa: BLE001 - best-effort process cleanup
                _log.debug("codex app-server close failed", exc_info=True)

    if archived:
        try:
            from openprogram.models.usage.harnesses.manage import forget_codex_catalog
            forget_codex_catalog(home, [target.source_id])
        except Exception:  # noqa: BLE001 - best-effort desktop catalog refresh
            _log.debug("Codex catalog cleanup failed for %s", target.source_id, exc_info=True)
    return Outcome(SYNCED, "", target)


def _antigravity_app_home(target: Target, antigravity_homes: Optional[list[Path]]) -> Optional[Path]:
    """Return the Antigravity desktop app home for ``target``, or ``None`` if it is CLI/agy."""
    if target.via == "agy":
        return None
    cli_names = ("antigravity-cli", "antigravity-acp")
    if target.path:
        parts = Path(target.path).parts
        if any(name in parts for name in cli_names):
            return None
        homes = antigravity_homes if antigravity_homes is not None else antigravity.default_homes()
        p = Path(target.path)
        for h in homes:
            hp = Path(h)
            if hp.name not in cli_names and (p == hp or hp in p.parents):
                return hp
    if antigravity_homes is not None:
        for h in antigravity_homes:
            hp = Path(h)
            if hp.name in ("antigravity", "antigravity-insiders"):
                return hp
        if target.via == "app":
            for h in antigravity_homes:
                hp = Path(h)
                if hp.name not in cli_names:
                    return hp
        return None
    from openprogram.runtime.harnesses.antigravity import client as ag_client
    return ag_client.home()


def _sync_antigravity(target: Target, archived: bool, *,
                      antigravity_homes: Optional[list[Path]] = None) -> Outcome:
    from openprogram.runtime.harnesses.antigravity import client as ag_client

    app_home = _antigravity_app_home(target, antigravity_homes)
    if app_home is None:
        return Outcome(UNSUPPORTED, "agy CLI has no archive", target)
    try:
        done = ag_client.set_archived(target.source_id, archived, app_home=app_home)
    except ag_client.AntigravityError as exc:
        msg = str(exc)
        if exc.status_code == 404 or "not_found" in exc.error_code.lower() or "not found" in msg.lower():
            return Outcome(UNSUPPORTED, msg, target)
        return Outcome(DEFERRED, msg, target)
    if done is None:
        return Outcome(DEFERRED, "Antigravity app not running", target)
    return Outcome(SYNCED, "", target)


def _find_claude_meta(app_dirs: list[Path], source_id: str) -> Optional[Path]:
    best: Optional[tuple[float, Path]] = None
    for app_dir in app_dirs:
        sessions_root = app_dir / "claude-code-sessions"
        if not sessions_root.is_dir():
            continue
        for meta_path in sessions_root.glob("*/*/local_*.json"):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(meta, dict) and str(meta.get("cliSessionId") or "") == source_id:
                try:
                    mtime = meta_path.stat().st_mtime
                except OSError:
                    mtime = 0.0
                recency = max(float(meta.get("lastActivityAt") or 0) / 1000, mtime)
                if best is None or recency > best[0]:
                    best = (recency, meta_path)
    return best[1] if best is not None else None


def _sync_claude_code(target: Target, archived: bool, *,
                      claude_app: Optional[Path] = None,
                      claude_homes: Optional[list[Path]] = None) -> Outcome:
    from openprogram.host._platform.atomic_file import atomic_write_text

    app_dirs = [Path(claude_app)] if claude_app is not None else app_sync.claude_app_dirs()
    meta_path = _find_claude_meta(app_dirs, target.source_id)
    if meta_path is None:
        return Outcome(UNSUPPORTED, "Claude CLI sessions have no archive", target)

    if engine_turns.is_running(("claude-code-harness", target.source_id)):
        return Outcome(DEFERRED, "Claude turn running", target)
    if target.source_id in claude_live.registry(claude_homes):
        return Outcome(DEFERRED, "Claude session active", target)

    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return Outcome(FAILED, str(exc), target)
    if not isinstance(meta, dict):
        return Outcome(FAILED, "invalid Claude session metadata", target)
    if bool(meta.get("isArchived")) == bool(archived):
        return Outcome(SYNCED, "already in target state", target)

    meta["isArchived"] = bool(archived)
    try:
        atomic_write_text(meta_path, json.dumps(meta, ensure_ascii=False))
    except OSError as exc:
        return Outcome(FAILED, str(exc), target)
    return Outcome(SYNCED, "", target)


def _dsh_locked(home: Path, session_id: str) -> bool:
    """Return True if any ``session.lock`` for ``session_id`` under ``home/sessions`` is held."""
    from openprogram.host._platform import locking
    for lock_path in (home / "sessions").glob(f"*/{session_id}/session.lock"):
        try:
            fd = os.open(lock_path, os.O_RDONLY)
        except OSError:
            continue
        try:
            try:
                locking.whole_file_flock(fd, locking.LOCK_EX | locking.LOCK_NB)
            except OSError:
                return True
            locking.whole_file_flock(fd, locking.LOCK_UN)
        finally:
            os.close(fd)
    return False


def _sync_deepseek(target: Target, archived: bool, *, dsh_home: Optional[Path] = None) -> Outcome:
    from openprogram.host._platform.atomic_file import atomic_write_text

    home = Path(dsh_home or deepseek_harness.default_home())
    ws_path = home / "storages" / "workspace.json"
    if not ws_path.is_file():
        return Outcome(UNSUPPORTED, "DeepSeek workspace.json not found", target)

    if engine_turns.is_running(("deepseek-harness", target.source_id)) or _dsh_locked(home, target.source_id):
        return Outcome(DEFERRED, "DeepSeek session active", target)

    try:
        workspace = json.loads(ws_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return Outcome(FAILED, str(exc), target)
    if not isinstance(workspace, dict):
        return Outcome(FAILED, "invalid DeepSeek workspace.json", target)

    global_section = workspace.setdefault("global", {})
    if not isinstance(global_section, dict):
        return Outcome(FAILED, "invalid global section in workspace.json", target)
    archived_list = [str(s) for s in (global_section.get("archivedSessionIds") or [])]

    listed_ids: set[str] = set(archived_list)
    tables = workspace.get("tables") if isinstance(workspace.get("tables"), dict) else {}
    workspaces = tables.get("workspaces") if isinstance(tables.get("workspaces"), dict) else {}
    for space in workspaces.values():
        if isinstance(space, dict):
            listed_ids.update(str(s) for s in (space.get("sessionIds") or []))

    if target.source_id not in listed_ids:
        return Outcome(UNSUPPORTED, "session not in DeepSeek workspace", target)

    currently_archived = target.source_id in archived_list
    if currently_archived == bool(archived):
        return Outcome(SYNCED, "already in target state", target)

    if archived:
        new_archived = list(dict.fromkeys([*archived_list, target.source_id]))
    else:
        new_archived = [s for s in archived_list if s != target.source_id]
    global_section["archivedSessionIds"] = new_archived
    try:
        atomic_write_text(ws_path, json.dumps(workspace, ensure_ascii=False))
    except OSError as exc:
        return Outcome(FAILED, str(exc), target)
    return Outcome(SYNCED, "", target)


def _sync_unsupported(target: Target, _archived: bool) -> Outcome:
    return Outcome(UNSUPPORTED, f"{target.agent} does not support external archive sync", target)


def _sync_target(target: Target, archived: bool, *,
                 codex_home: Optional[Path] = None,
                 claude_app: Optional[Path] = None,
                 claude_homes: Optional[list[Path]] = None,
                 dsh_home: Optional[Path] = None,
                 antigravity_homes: Optional[list[Path]] = None) -> Outcome:
    if target.agent == CODEX:
        return _sync_codex(target, archived, codex_home=codex_home)
    if target.agent == ANTIGRAVITY:
        return _sync_antigravity(target, archived, antigravity_homes=antigravity_homes)
    if target.agent == CLAUDE_CODE:
        return _sync_claude_code(target, archived, claude_app=claude_app, claude_homes=claude_homes)
    if target.agent == DEEPSEEK_HARNESS:
        return _sync_deepseek(target, archived, dsh_home=dsh_home)
    return _sync_unsupported(target, archived)


def _aggregate_status(outcomes: list[Outcome]) -> tuple[str, str]:
    if any(o.status == DEFERRED for o in outcomes):
        reasons = [o.reason for o in outcomes if o.status == DEFERRED and o.reason]
        return DEFERRED, "; ".join(reasons)
    if any(o.status == FAILED for o in outcomes):
        reasons = [o.reason for o in outcomes if o.status == FAILED and o.reason]
        return FAILED, "; ".join(reasons)
    if any(o.status == SYNCED for o in outcomes):
        return SYNCED, ""
    reasons = [o.reason for o in outcomes if o.reason]
    return UNSUPPORTED, "; ".join(reasons)


def _default_store():
    from openprogram.state.store.session.external_import.service import _default_store as store
    return store()


def sync_session_archive(
    session_id: str,
    archived: bool,
    *,
    store=None,
    codex_home: Optional[Path] = None,
    claude_app: Optional[Path] = None,
    claude_homes: Optional[list[Path]] = None,
    dsh_home: Optional[Path] = None,
    antigravity_homes: Optional[list[Path]] = None,
    notify: bool = False,
) -> list[Outcome]:
    """Propagate ``archived`` for ``session_id`` to all linked external targets."""
    store = store or _default_store()
    row = store.get_session(session_id)
    if not row:
        return []
    if not sync_enabled():
        if row.get(SYNC_FIELD):
            store.update_session(session_id, **{SYNC_FIELD: {}})
        return []

    targets = resolve_targets(row)
    if not targets:
        if row.get(SYNC_FIELD):
            store.update_session(session_id, **{SYNC_FIELD: {}})
        return []

    outcomes = [
        _sync_target(
            target, archived,
            codex_home=codex_home, claude_app=claude_app, claude_homes=claude_homes,
            dsh_home=dsh_home, antigravity_homes=antigravity_homes,
        )
        for target in targets
    ]
    agg_status, reason = _aggregate_status(outcomes)

    latest = store.get_session(session_id)
    if not latest or bool(latest.get("archived")) != bool(archived):
        # User changed archive state while outbound calls were running; do not overwrite newer state.
        return outcomes

    prev_sync = latest.get(SYNC_FIELD) if isinstance(latest.get(SYNC_FIELD), dict) else {}
    if agg_status in (DEFERRED, FAILED):
        tries = (int(prev_sync.get("tries") or 0) + 1) if prev_sync.get("desired") == bool(archived) else 1
    else:
        tries = 0

    sync_state = {
        "desired": bool(archived),
        "status": agg_status,
        "updated_at": time.time(),
        "tries": tries,
        **({"reason": reason} if reason else {}),
    }
    updates: dict[str, Any] = {SYNC_FIELD: sync_state}

    imported = latest.get("imported_from")
    if isinstance(imported, dict):
        if archived and agg_status == SYNCED and not imported.get(app_removals.FLAG):
            updates["imported_from"] = {**imported, app_removals.FLAG: True}
        elif not archived and imported.get(app_removals.FLAG):
            updates["imported_from"] = {k: v for k, v in imported.items() if k != app_removals.FLAG}

    store.update_session(session_id, **updates)
    if notify and _result_listener is not None and agg_status in (DEFERRED, FAILED):
        try:
            _result_listener(session_id, sync_state)
        except Exception:  # noqa: BLE001 - notification failure never breaks archive sync
            _log.debug("external archive result listener failed for %s", session_id, exc_info=True)
    return outcomes


# -- non-blocking coalescing dispatcher -------------------------------------

_queue_lock = threading.Lock()
_queued: dict[str, bool] = {}
_worker: Optional[threading.Thread] = None
_result_listener: Optional[Callable[[str, dict[str, Any]], None]] = None


def _drain_queue() -> None:
    global _worker
    while True:
        with _queue_lock:
            if not _queued:
                _worker = None
                return
            session_id = next(iter(_queued))
            archived = _queued.pop(session_id)
        try:
            sync_session_archive(session_id, archived, notify=True)
        except Exception:  # noqa: BLE001 - retried on the next reconcile pass
            _log.warning("external archive sync failed for %s", session_id, exc_info=True)


def _mark_pending(session_id: str, archived: bool, *, store=None) -> bool:
    """Synchronously mark ``PENDING`` and clear ``archived_in_app`` on unarchive.
    Returns False if the session does not exist, sync is disabled, or it has no external targets."""
    store = store or _default_store()
    row = store.get_session(session_id)
    if not row or not sync_enabled() or not resolve_targets(row):
        return False

    updates: dict[str, Any] = {
        SYNC_FIELD: {
            "desired": bool(archived),
            "status": PENDING,
            "updated_at": time.time(),
            "tries": 0,
        }
    }
    imported = row.get("imported_from")
    if not archived and isinstance(imported, dict) and imported.get(app_removals.FLAG):
        updates["imported_from"] = {k: v for k, v in imported.items() if k != app_removals.FLAG}
    store.update_session(session_id, **updates)
    return True


def schedule_sync(session_id: str, archived: bool, *, store=None) -> None:
    """Record pending outbound archive state and dispatch background sync, coalesced per session."""
    global _worker
    try:
        marked = _mark_pending(session_id, archived, store=store)
    except Exception:  # noqa: BLE001 - never block local archive on external metadata error
        _log.debug("failed to mark pending archive sync for %s", session_id, exc_info=True)
        return
    if not marked:
        return
    if os.environ.get("PYTEST_CURRENT_TEST") and not _ALLOW_IN_TESTS:
        return
    with _queue_lock:
        _queued[session_id] = bool(archived)
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_drain_queue, name="external-archive-sync", daemon=True)
            _worker.start()


def flush_pending(
    store=None,
    *,
    codex_home: Optional[Path] = None,
    claude_app: Optional[Path] = None,
    claude_homes: Optional[list[Path]] = None,
    dsh_home: Optional[Path] = None,
    antigravity_homes: Optional[list[Path]] = None,
    now: Optional[float] = None,
) -> int:
    """Retry sessions with ``pending`` or ``deferred`` outbound archive sync. Returns count attempted."""
    store = store or _default_store()
    if not sync_enabled():
        return 0
    current_time = time.time() if now is None else now
    attempted = 0
    try:
        rows = store.list_sessions(limit=100_000, include_archived=True)
    except Exception:  # noqa: BLE001
        return 0

    for listed in rows or []:
        sid = listed.get("id")
        sync_state = listed.get(SYNC_FIELD)
        if not sid or not isinstance(sync_state, dict):
            continue
        status = sync_state.get("status")
        if status not in (PENDING, DEFERRED):
            continue
        row = store.get_session(sid)
        if not row:
            continue
        sync_state = row.get(SYNC_FIELD)
        if not isinstance(sync_state, dict) or sync_state.get("status") not in (PENDING, DEFERRED):
            continue
        desired = sync_state.get("desired")
        if not isinstance(desired, bool) or bool(row.get("archived")) != desired:
            store.update_session(sid, **{SYNC_FIELD: {}})
            continue
        tries = int(sync_state.get("tries") or 0)
        if tries >= MAX_RETRY_TRIES:
            continue
        if tries > 0:
            delay = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * (2 ** (tries - 1)))
            if current_time - float(sync_state.get("updated_at") or 0) < delay:
                continue
        attempted += 1
        sync_session_archive(
            sid, desired,
            store=store, codex_home=codex_home, claude_app=claude_app,
            claude_homes=claude_homes, dsh_home=dsh_home, antigravity_homes=antigravity_homes,
        )
    return attempted


def sync_antigravity_annotations(
    session_id: str,
    *,
    title: Optional[str] = None,
    pinned: Optional[bool] = None,
    store=None,
    antigravity_homes: Optional[list[Path]] = None,
) -> list[Outcome]:
    """Propagate ``title`` and/or ``pinned`` updates on ``session_id`` to linked Antigravity App
    conversations via documented ``ConversationService/UpdateConversation`` (never cold-starts the app)."""
    from openprogram.runtime.harnesses.antigravity import client as ag_client

    annotations: dict[str, Any] = {}
    if title is not None and title.strip():
        annotations["title"] = title.strip()
    if pinned is not None:
        annotations["pinned"] = bool(pinned)
    if not annotations:
        return []

    store = store or _default_store()
    row = store.get_session(session_id)
    if not row:
        return []
    targets = [t for t in resolve_targets(row) if t.agent == ANTIGRAVITY]
    if not targets:
        return []

    outcomes: list[Outcome] = []
    for target in targets:
        app_home = _antigravity_app_home(target, antigravity_homes)
        if app_home is None:
            outcomes.append(Outcome(UNSUPPORTED, "agy CLI has no annotations API", target))
            continue
        try:
            done = ag_client.update_annotations(target.source_id, annotations, app_home=app_home)
        except ag_client.AntigravityError as exc:
            msg = str(exc)
            if exc.status_code == 404 or "not_found" in exc.error_code.lower() or "not found" in msg.lower():
                outcomes.append(Outcome(UNSUPPORTED, msg, target))
            else:
                outcomes.append(Outcome(DEFERRED, msg, target))
        else:
            if done is None:
                outcomes.append(Outcome(DEFERRED, "Antigravity app not running", target))
            else:
                outcomes.append(Outcome(SYNCED, "", target))
    return outcomes


def schedule_antigravity_annotations(
    session_id: str,
    *,
    title: Optional[str] = None,
    pinned: Optional[bool] = None,
    store=None,
) -> None:
    """Non-blocking outbound sync of ``title`` / ``pinned`` to linked Antigravity App conversations."""
    if not session_id or (title is None and pinned is None):
        return
    if os.environ.get("PYTEST_CURRENT_TEST") and not _ALLOW_IN_TESTS:
        return

    def _run() -> None:
        try:
            sync_antigravity_annotations(session_id, title=title, pinned=pinned, store=store)
        except Exception:  # noqa: BLE001 - never block local metadata updates on external sync
            _log.debug("Antigravity annotation sync failed for %s", session_id, exc_info=True)

    threading.Thread(target=_run, name="antigravity-annotation-sync", daemon=True).start()


def install(*, on_result: Optional[Callable[[str, dict[str, Any]], None]] = None) -> None:
    """Register the outbound archive flusher with ``app_removals`` and optional result listener."""
    global _result_listener
    app_removals.register_outbound_flusher(flush_pending)
    if on_result is not None:
        _result_listener = on_result


install()
