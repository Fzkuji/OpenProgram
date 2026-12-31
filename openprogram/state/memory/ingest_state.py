"""Durable ingest state, retry backoff, and scope-based stops for idle writing.

Extracted from ``session_watcher.py`` so state persistence and failure backoff
live separately from daemon polling and session inspection. Everything is
persisted in ``ingest-state.json`` under the personal memory's runtime dir with
owner-only (``0o600``) permissions and durable directory fsync.
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from pathlib import Path
from typing import Any

from ._io import atomic_write
from .backend import MemoryWriteFailureCode, WriteFailure

logger = logging.getLogger(__name__)

DEFAULT_POLL_INTERVAL = 300  # seconds — 5 min, the longest wait between passes

STATE_FILE = "ingest-state.json"
STATE_VERSION = 1

# A cause that ends by itself: the wait doubles up to RETRY_MAX_DELAY.
RETRY_BASE_DELAY = DEFAULT_POLL_INTERVAL
RETRY_MAX_DELAY = 6 * 3600
# A cause in the conversation: the same input fails the same way, so it
# gets a few tries an hour apart, then waits for the conversation to move.
SESSION_MAX_ATTEMPTS = 3
SESSION_RETRY_SPACING = 3600

# Causes that end by themselves: a provider that is down, slow or rate
# limited, a lock another writer holds. An idle conversation never changes
# again, so giving up on one of these would lose it for good once the
# outage is over; they keep the longest wait instead.
TRANSIENT_REASON_CODES = frozenset({
    MemoryWriteFailureCode.MODEL_TRANSPORT,
    MemoryWriteFailureCode.MODEL_RATE_LIMIT,
    MemoryWriteFailureCode.MODEL_PROVIDER_INTERNAL,
    MemoryWriteFailureCode.MODEL_TIMEOUT,
    MemoryWriteFailureCode.CONCURRENT_UPDATE,
    MemoryWriteFailureCode.EMBEDDING_UNAVAILABLE,
})
# Causes in the writer's sign-in or model, the same for every
# conversation: a rejected credential, or no model to write on at all.
CREDENTIAL_REASON_CODES = frozenset({
    MemoryWriteFailureCode.MODEL_AUTHENTICATION,
    MemoryWriteFailureCode.MODEL_AUTHORIZATION,
    MemoryWriteFailureCode.MEMORY_PROVIDER_RESOLUTION_FAILED,
})
# Causes in the memory being written to, the same for every conversation
# that writes there: committed files the writer cannot start from, a Git
# history that refuses commits.
WORKSPACE_REASON_CODES = frozenset({
    MemoryWriteFailureCode.WRITER_PRECONDITION_FAILED,
    MemoryWriteFailureCode.GIT_COMMIT_FAILED,
})
# One per process: a memory stopped in an earlier process gets one more
# try in this one.
_BOOT = uuid.uuid4().hex


class WatcherStateError(RuntimeError):
    """The persisted watcher state is unreadable and was not overwritten."""


def state_path() -> Path:
    # The personal memory's runtime directory, named directly: the
    # status of any memory, project ones included, reads it from here.
    from openprogram.state.store.project.layout import personal_memory_dir

    from .workspace_layout import ensure_runtime_dir

    return ensure_runtime_dir(personal_memory_dir()) / STATE_FILE


def empty_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "processed": {},
        "sessions": {},
        "workspaces": {},
        "credentials": {},
    }


def valid_session_entry(value: Any) -> bool:
    return (
        isinstance(value, dict)
        and isinstance(value.get("updated_at"), (int, float))
        and isinstance(value.get("attempts"), int)
        and isinstance(value.get("next_at"), (int, float))
    )


def load_state(path: Path | None = None) -> dict[str, Any]:
    """Read persisted watcher state. Raises ``WatcherStateError`` if corrupt."""
    target = path if path is not None else state_path()
    if not target.exists():
        return empty_state()
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WatcherStateError(f"watcher state is unreadable: {target}") from exc
    if not isinstance(payload, dict):
        raise WatcherStateError(f"watcher state is not an object: {target}")
    state = empty_state()
    processed = payload.get("processed")
    if isinstance(processed, dict):
        state["processed"] = {
            str(key): float(value) for key, value in processed.items()
            if isinstance(value, (int, float))
        }
    for key in ("sessions", "workspaces", "credentials"):
        value = payload.get(key)
        if isinstance(value, dict):
            state[key] = {
                str(name): entry for name, entry in value.items()
                if isinstance(entry, dict)
                and (key != "sessions" or valid_session_entry(entry))
            }
    return state


def save_state(state: dict[str, Any], path: Path | None = None) -> None:
    """Replace the state file atomically with ``0o600`` mode and dir fsync."""
    target = path if path is not None else state_path()
    atomic_write(
        target,
        json.dumps(
            {**state, "version": STATE_VERSION},
            indent=2,
            ensure_ascii=False,
        ),
        mode=0o600,
        fsync_dir=True,
    )


def save_state_safely(state: dict[str, Any], path: Path | None = None) -> None:
    try:
        save_state(state, path=path)
    except Exception as exc:  # noqa: BLE001 - a lost backoff costs one retry
        logger.debug("memory: watcher state not saved: %s", exc)


def same_dir(a: Path | str, b: Path | str) -> bool:
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return False


def failure_scope(code: str) -> str:
    if code in TRANSIENT_REASON_CODES:
        return "transient"
    if code in CREDENTIAL_REASON_CODES:
        return "credential"
    if code in WORKSPACE_REASON_CODES:
        return "workspace"
    return "session"


def config_digest() -> str:
    """The user configuration, as a fingerprint."""
    try:
        from openprogram.state.user.config import read_config

        text = json.dumps(read_config(), sort_keys=True, default=str)
    except Exception:  # noqa: BLE001
        text = ""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def logins_digest() -> str:
    """The profile's stored sign-ins, by name, size and time — never content."""
    from openprogram.state.paths import get_state_dir

    digest = hashlib.sha256()
    auth = get_state_dir() / "auth"
    try:
        for path in sorted(auth.rglob("*")):
            if path.is_file():
                stat = path.stat()
                digest.update(
                    f"{path.relative_to(auth).as_posix()}\0{stat.st_size}"
                    f"\0{stat.st_mtime_ns}\0".encode()
                )
    except OSError:
        pass
    return digest.hexdigest()[:16]


def workspace_digest(memory_dir: Path | str) -> str:
    from .management.transaction import workspace_revision

    try:
        return workspace_revision(Path(memory_dir))
    except OSError:
        return ""


def make_stop(
    left: WriteFailure,
    now: float,
    *,
    config_fn=config_digest,
    **fingerprints: str,
) -> dict[str, Any]:
    return {
        "reason": str(left.reason or ""),
        "reason_code": str(getattr(left, "reason_code", "") or ""),
        "at": now,
        "config": config_fn(),
        **fingerprints,
    }


def retry_after(
    entry: dict[str, Any] | None,
    left: WriteFailure,
    updated_at: float,
    now: float,
    workspace: Path | str | None = None,
    *,
    retry_base_delay: float = RETRY_BASE_DELAY,
    retry_max_delay: float = RETRY_MAX_DELAY,
    session_retry_spacing: float = SESSION_RETRY_SPACING,
    session_max_attempts: int = SESSION_MAX_ATTEMPTS,
) -> dict[str, Any]:
    """Compute the next retry entry for a session whose write failed."""
    reason_code = str(getattr(left, "reason_code", "") or "")
    transient = reason_code in TRANSIENT_REASON_CODES
    same = entry is not None and entry.get("updated_at") == updated_at
    previous = entry if same else {}
    attempts = int(previous.get("attempts", 0)) + 1
    failures = int(previous.get("failures", 0)) + (0 if transient else 1)
    backoff = int(previous.get("backoff", 0)) + 1 if transient else 0
    delay = (
        min(retry_base_delay * 2 ** min(backoff - 1, 32), retry_max_delay)
        if transient else session_retry_spacing
    )
    return {
        "updated_at": updated_at,
        "reason": str(left.reason or ""),
        "reason_code": reason_code,
        "workspace": str(workspace) if workspace is not None else None,
        "attempts": attempts,
        "failures": failures,
        "backoff": backoff,
        "first_at": previous.get("first_at", now),
        "last_at": now,
        "next_at": now + delay,
        "stopped": failures >= session_max_attempts,
    }


def retry_due(entry: dict[str, Any] | None, updated_at: float, now: float) -> bool:
    """Whether a session with this retry entry is offered on this poll."""
    if entry is None or entry.get("updated_at") != updated_at:
        return True
    if entry.get("stopped"):
        return False
    return now >= float(entry["next_at"])


__all__ = [
    "CREDENTIAL_REASON_CODES",
    "DEFAULT_POLL_INTERVAL",
    "RETRY_BASE_DELAY",
    "RETRY_MAX_DELAY",
    "SESSION_MAX_ATTEMPTS",
    "SESSION_RETRY_SPACING",
    "STATE_FILE",
    "STATE_VERSION",
    "TRANSIENT_REASON_CODES",
    "WORKSPACE_REASON_CODES",
    "WatcherStateError",
    "_BOOT",
    "config_digest",
    "empty_state",
    "failure_scope",
    "load_state",
    "logins_digest",
    "make_stop",
    "retry_after",
    "retry_due",
    "same_dir",
    "save_state",
    "save_state_safely",
    "state_path",
    "valid_session_entry",
    "workspace_digest",
]
