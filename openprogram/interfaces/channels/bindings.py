"""Channel → Agent routing.

A *binding* answers "when a message arrives on (channel, account,
peer), which agent should handle it?" Mirrors OpenClaw's
``bindings[]`` config shape: each entry is ``{agent_id, match}`` where
``match`` is a set of constraints the inbound envelope must satisfy.

    {
      "v": 1,
      "bindings": [
        {
          "agent_id": "family",
          "match": {
            "channel": "wechat",
            "account_id": "default",
            "peer": {"kind": "group", "id": "12345@chatroom"}
          }
        },
        {
          "agent_id": "work",
          "match": {"channel": "telegram", "account_id": "alerts"}
        }
      ]
    }

Routing rules (first-match-wins, most-specific-first):

  1. peer match (exact DM or group id)
  2. account_id match
  3. channel-level match (no peer, no account)
  4. fallback to the default agent from the agents registry

If a binding has multiple fields, all specified fields must match
(AND). Fields left out are wildcards.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator, Optional

from openprogram.host._platform import locking
from openprogram.host._platform.filesystem import replace_file
from openprogram.host._platform.language import Both

_log = logging.getLogger(__name__)


_FILE = "bindings.json"
_SCHEMA_VERSION = 1
_lock = threading.RLock()


# ---------------------------------------------------------------------------
# Paths + IO
# ---------------------------------------------------------------------------

def _path() -> Path:
    from openprogram.state.paths import get_state_dir
    root = get_state_dir()
    root.mkdir(parents=True, exist_ok=True)
    return root / _FILE


def _safe_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _read() -> list[dict[str, Any]]:
    path = _path()
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _log.warning("failed reading channel bindings from %s", path, exc_info=True)
        return []
    if isinstance(raw, dict):
        bindings = raw.get("bindings")
    elif isinstance(raw, list):
        bindings = raw
    else:
        bindings = []
    if not isinstance(bindings, list):
        return []
    out: list[dict[str, Any]] = []
    for row in bindings:
        if not isinstance(row, dict):
            continue
        aid = str(row.get("agent_id") or row.get("agentId") or "").strip()
        if not aid:
            continue
        match = row.get("match") or {}
        if not isinstance(match, dict):
            continue
        normalized = _normalize_match(match)
        if not normalized.get("channel"):
            continue
        out.append({
            "id": str(row.get("id") or "").strip() or _new_binding_id(),
            "agent_id": aid,
            "match": normalized,
            "created_at": _safe_float(row.get("created_at")),
        })
    return out


@contextmanager
def _locked_edit() -> Iterator[None]:
    """Hold both in-process mutex and cross-process flock across read-modify-write."""
    with _lock:
        path = _path()
        lock_path = path.with_suffix(path.suffix + ".lock")
        with open(lock_path, "a+", encoding="utf-8") as lock_fh:
            locked = False
            try:
                locking.flock(lock_fh.fileno(), locking.LOCK_EX)
                locked = True
            except OSError:
                _log.debug("flock acquire failed on %s", lock_path, exc_info=True)
            try:
                yield
            finally:
                if locked:
                    try:
                        locking.flock(lock_fh.fileno(), locking.LOCK_UN)
                    except OSError:
                        _log.debug("flock release failed on %s", lock_path, exc_info=True)


def _write_unlocked(bindings: list[dict[str, Any]]) -> None:
    path = _path()
    payload = {"v": _SCHEMA_VERSION, "bindings": bindings}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    replace_file(tmp, path)


def _write(bindings: list[dict[str, Any]]) -> None:
    with _locked_edit():
        _write_unlocked(bindings)


def _normalize_match(match: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    ch = match.get("channel")
    if ch is not None:
        norm = str(ch).strip().lower()
        if norm:
            out["channel"] = norm
    acct = match.get("account_id") if match.get("account_id") is not None else match.get("accountId")
    if acct is not None:
        norm_acct = str(acct).strip()
        if norm_acct:
            out["account_id"] = norm_acct
    peer = match.get("peer")
    if isinstance(peer, dict):
        kind = str(peer.get("kind") or "direct").strip().lower() or "direct"
        raw_pid = peer.get("id") if peer.get("id") is not None else (peer.get("user_id") or peer.get("chat_id"))
        pid = str(raw_pid or "").strip()
        if pid:
            out["peer"] = {"kind": kind, "id": pid}
    return out


def _new_binding_id() -> str:
    return "bnd_" + uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def list_all() -> list[dict[str, Any]]:
    with _lock:
        return [dict(b) for b in _read()]


def add(agent_id: str, match: dict[str, Any]) -> dict[str, Any]:
    """Append a binding (replacing any existing binding with the exact same match).

    If an identical ``(agent_id, match)`` already exists, returns the existing
    entry without duplicating. If ``match`` already exists for another agent,
    replaces it so ``route()`` never retains shadowed rules.
    """
    aid = str(agent_id or "").strip()
    if not aid:
        raise ValueError(Both("agent_id is required", "需要 agent_id"))
    normalized = _normalize_match(match)
    if not normalized.get("channel"):
        raise ValueError(Both("match must include `channel`", "match 必须包含 `channel`"))
    with _locked_edit():
        rows = _read()
        for r in rows:
            if r["agent_id"] == aid and r["match"] == normalized:
                return dict(r)
        kept = [r for r in rows if r["match"] != normalized]
        row = {
            "id": _new_binding_id(),
            "agent_id": aid,
            "match": normalized,
            "created_at": time.time(),
        }
        kept.append(row)
        _write_unlocked(kept)
        return dict(row)


def remove(binding_id: str) -> Optional[dict[str, Any]]:
    """Delete by id. Returns the removed entry or None."""
    bid = str(binding_id or "").strip()
    if not bid:
        return None
    with _locked_edit():
        rows = _read()
        out = [r for r in rows if r["id"] != bid]
        if len(out) == len(rows):
            return None
        removed = next(r for r in rows if r["id"] == bid)
        _write_unlocked(out)
        return dict(removed)


def remove_for_account(channel: str, account_id: str) -> int:
    """Drop every binding explicitly scoped to (channel, account_id)."""
    ch = str(channel or "").strip().lower()
    acct = str(account_id or "").strip() or "default"
    if not ch:
        return 0
    with _locked_edit():
        rows = _read()
        kept = [
            r for r in rows
            if not ((r["match"].get("channel") or "").strip().lower() == ch
                    and (r["match"].get("account_id") or "").strip() == acct)
        ]
        n = len(rows) - len(kept)
        if n:
            _write_unlocked(kept)
        return n


def remove_for_agent(agent_id: str) -> int:
    """Drop every binding targeting ``agent_id``. Returns count removed."""
    aid = str(agent_id or "").strip()
    if not aid:
        return 0
    with _locked_edit():
        rows = _read()
        kept = [r for r in rows if r["agent_id"] != aid]
        n = len(rows) - len(kept)
        if n:
            _write_unlocked(kept)
        return n


def cleanup_account_bindings(channel: str, account_id: str) -> list[str]:
    """Remove agent bindings, session aliases, and session channel meta for an account.

    Returns the sorted list of affected session ids.
    """
    from openprogram.runtime.agent_registry import session_aliases as _aliases
    from openprogram.runtime.context.session_database import default_db

    ch = str(channel or "").strip().lower()
    acct = str(account_id or "").strip() or "default"
    remove_for_account(ch, acct)
    alias_sids = _aliases.detach_account(ch, acct)
    db = default_db()
    try:
        db_sids = list(db.sessions_with_binding(ch, acct))
    except Exception:
        _log.warning("sessions_with_binding failed for %s:%s", ch, acct, exc_info=True)
        db_sids = []
    affected = sorted(set(db_sids) | set(alias_sids))
    for sid in affected:
        try:
            _aliases.clear_session_channel_meta(db, sid)
        except Exception:
            _log.warning("session %s channel binding not cleared for removed account %s:%s",
                         sid, ch, acct, exc_info=True)
    return affected


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def _specificity(match: dict[str, Any]) -> int:
    """Higher score = more specific, tried first."""
    score = 0
    if match.get("peer"):
        score += 100
    if match.get("account_id"):
        score += 10
    if match.get("channel"):
        score += 1
    return score


def route(channel: str, account_id: str, peer: dict[str, Any]) -> str:
    """Resolve an inbound envelope to an agent id.

    ``peer`` must be ``{"kind": "direct"|"group"|..., "id": "..."}``.
    Returns the default agent id if no binding matches.
    """
    ch = str(channel or "").strip().lower()
    acct = str(account_id or "").strip() or "default"
    pid = str((peer or {}).get("id") or "").strip()
    pkind = str((peer or {}).get("kind") or "").strip().lower()
    with _lock:
        rows = _read()
    # Sort by specificity desc; tie-break by creation order.
    rows_sorted = sorted(
        rows,
        key=lambda r: (-_specificity(r["match"]), r.get("created_at") or 0),
    )
    for r in rows_sorted:
        m = r["match"]
        if m.get("channel") and m["channel"].strip().lower() != ch:
            continue
        if m.get("account_id") and m["account_id"].strip() != acct:
            continue
        mp = m.get("peer")
        if mp:
            if mp.get("id") != pid:
                continue
            if mp.get("kind") and pkind \
                    and mp["kind"].lower() != pkind:
                continue
        return r["agent_id"]
    # No match — fall back to the default agent.
    from openprogram.runtime.agent_registry import manager as _agents
    default = _agents.get_default()
    if default is None:
        # No agents configured yet.
        return ""
    return default.id


def list_for_agent(agent_id: str) -> list[dict[str, Any]]:
    """All bindings that currently route to ``agent_id``."""
    aid = str(agent_id or "").strip()
    if not aid:
        return []
    with _lock:
        return [dict(r) for r in _read() if r["agent_id"] == aid]
