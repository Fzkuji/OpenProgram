"""Session aliases — override the "who gets this message" default.

Normally inbound channel messages land in a session whose key is
computed from ``session_scope``. That's fine for fresh contacts.

This module lets a user say "when alice DMs me on WeChat, put her
messages into the session I already have open (session_id
``local_abc123``)" — without changing the global scope setting.

Storage:

    <state>/session_aliases.json
    {
      "v": 1,
      "aliases": [
        {
          "channel": "wechat",
          "account_id": "default",
          "peer": {"kind": "direct", "id": "alice_openid"},
          "agent_id": "main",
          "session_id": "local_abc123def0"
        }
      ]
    }

Lookup first checks exact (channel, account_id, peer.kind, peer.id)
aliases, then falls back to a catch-all row whose peer.id is "*".
One target per inbound envelope — no fan-out. Writes are fcntl-locked
so the Web UI server and the channels worker can both mutate the file
safely.
"""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Iterator, Optional

from openprogram.host._platform import locking
from openprogram.host._platform.filesystem import replace_file

_log = logging.getLogger(__name__)


_SCHEMA_VERSION = 1
_FILE = "session_aliases.json"
_lock = threading.RLock()

CLEARED_SESSION_META: dict[str, str] = {
    "channel": "",
    "account_id": "",
    "peer": "",
    "peer_id": "",
    "peer_kind": "",
    "peer_display": "",
}


def _safe_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def clear_session_channel_meta(db: Any, session_id: str) -> None:
    """Clear mirrored channel metadata on ``session_id`` if the session exists."""
    if not session_id or db.get_session(session_id) is None:
        return
    db.update_session(session_id, **CLEARED_SESSION_META)


def _norm_channel(channel: Any) -> str:
    return str(channel or "").strip().lower()


def _norm_account(account_id: Any) -> str:
    return str(account_id or "").strip() or "default"


def _path() -> Path:
    from openprogram.state.paths import get_state_dir
    root = get_state_dir()
    root.mkdir(parents=True, exist_ok=True)
    return root / _FILE


@contextmanager
def _locked_edit() -> Iterator[None]:
    """Hold both the in-process mutex and cross-process flock across read-modify-write."""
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


def _read() -> list[dict[str, Any]]:
    path = _path()
    if not path.exists():
        return []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _log.warning("failed reading session aliases from %s", path, exc_info=True)
        return []
    if isinstance(raw, dict):
        items = raw.get("aliases")
    elif isinstance(raw, list):
        items = raw
    else:
        items = []
    if not isinstance(items, list):
        return []
    out: list[dict[str, Any]] = []
    for r in items:
        if not isinstance(r, dict):
            continue
        peer = r.get("peer")
        if not isinstance(peer, dict):
            continue
        ch = _norm_channel(r.get("channel"))
        sid = str(r.get("session_id") or "").strip()
        pid = str(peer.get("id") or "").strip()
        if not sid or not ch or not pid:
            continue
        out.append({
            "channel": ch,
            "account_id": _norm_account(r.get("account_id")),
            "peer": {
                "kind": str(peer.get("kind") or "direct").strip().lower() or "direct",
                "id": pid,
            },
            "agent_id": str(r.get("agent_id") or "").strip(),
            "session_id": sid,
            "created_at": _safe_float(r.get("created_at")),
        })
    return out


def _write_unlocked(rows: list[dict[str, Any]]) -> None:
    path = _path()
    payload = {"v": _SCHEMA_VERSION, "aliases": rows}
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    replace_file(tmp, path)


def _write(rows: list[dict[str, Any]]) -> None:
    with _locked_edit():
        _write_unlocked(rows)


def _match_account(row: dict, channel: str, account_id: str) -> bool:
    return row["channel"] == _norm_channel(channel) and row["account_id"] == _norm_account(account_id)


def _match_exact(row: dict, channel: str, account_id: str,
                 peer: dict) -> bool:
    if not _match_account(row, channel, account_id):
        return False
    pid = str((peer or {}).get("id") or "").strip()
    if row["peer"]["id"] != pid:
        return False
    rk = (row["peer"].get("kind") or "direct").strip().lower() or "direct"
    pk = str((peer or {}).get("kind") or "direct").strip().lower() or "direct"
    return rk == pk


def _match_catch_all(row: dict, channel: str, account_id: str) -> bool:
    if not _match_account(row, channel, account_id):
        return False
    return row.get("peer", {}).get("id") == "*"


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def lookup(channel: str, account_id: str,
           peer: dict) -> Optional[tuple[str, str]]:
    """Resolve (channel, account_id, peer) → (agent_id, session_id).

    Returns None if no alias matches. Most-recent-wins if the file
    somehow accumulates duplicates — shouldn't happen because
    ``attach`` dedupes, but defensive.
    """
    ch = _norm_channel(channel)
    acct = _norm_account(account_id)
    with _lock:
        rows = _read()
    for row in reversed(rows):
        if _match_exact(row, ch, acct, peer):
            return (row["agent_id"], row["session_id"])
    for row in reversed(rows):
        if _match_catch_all(row, ch, acct):
            return (row["agent_id"], row["session_id"])
    return None


def list_all() -> list[dict[str, Any]]:
    with _lock:
        return [dict(r) for r in _read()]


def list_for_session(session_id: str) -> list[dict[str, Any]]:
    sid = str(session_id or "").strip()
    if not sid:
        return []
    with _lock:
        return [dict(r) for r in _read() if r["session_id"] == sid]


def attach(*, channel: str, account_id: str, peer_kind: str,
           peer_id: str, agent_id: str,
           session_id: str) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
    """Create or replace an alias.

    Returns ``(new_row, replaced_row)``:

    * ``new_row`` — the alias just written.
    * ``replaced_row`` — the previous alias that lived under the same
      ``(channel, account_id, peer)`` key, or ``None`` if there wasn't
      one. Surfacing it forces every caller to **decide what to do
      about overwrites** — show a "replaced X" hint, prompt for
      confirmation, etc. — instead of silently discarding the
      previous binding.

    Also stamps the target session's meta.json with the binding so
    the Web UI outbound path (``_load_agent_session_meta`` in
    server.py) can resolve ``(channel, account_id, peer)`` from the
    session meta when the user replies from the browser.
    """
    ch = _norm_channel(channel)
    acct = _norm_account(account_id)
    pk = str(peer_kind or "direct").strip().lower() or "direct"
    pid = str(peer_id or "").strip()
    aid = str(agent_id or "").strip()
    sid = str(session_id or "").strip()
    if not ch or not pid:
        raise ValueError("channel and peer_id are required")
    if not aid or not sid:
        raise ValueError("agent_id and session_id are required")
    peer = {"kind": pk, "id": pid}
    row = {
        "channel": ch,
        "account_id": acct,
        "peer": peer,
        "agent_id": aid,
        "session_id": sid,
        "created_at": time.time(),
    }
    with _locked_edit():
        rows = _read()
        replaced: Optional[dict[str, Any]] = None
        kept: list[dict[str, Any]] = []
        for r in rows:
            if replaced is None and _match_exact(r, ch, acct, peer):
                replaced = r
                continue
            kept.append(r)
        kept.append(row)
        _write_unlocked(kept)
    _stamp_session_meta(aid, sid, row)
    # Self-replacement (re-binding the same peer to the same session)
    # isn't really an overwrite — drop the replaced flag in that case
    # so callers don't display a misleading "replaced X" hint.
    if replaced is not None and replaced.get("session_id") == sid \
            and replaced.get("agent_id") == aid:
        replaced = None
    elif replaced is not None and replaced.get("session_id") != sid:
        _sync_session_meta_after_removal(replaced["session_id"], ch, acct, pid, kept)
    return row, replaced


def detach(*, channel: str, account_id: str, peer_kind: str,
           peer_id: str) -> Optional[dict[str, Any]]:
    """Remove the alias matching (channel, account, peer)."""
    ch = _norm_channel(channel)
    acct = _norm_account(account_id)
    pk = str(peer_kind or "direct").strip().lower() or "direct"
    pid = str(peer_id or "").strip()
    if not ch or not pid:
        return None
    peer = {"kind": pk, "id": pid}
    with _locked_edit():
        rows = _read()
        kept, removed = [], None
        for r in rows:
            if removed is None and _match_exact(r, ch, acct, peer):
                removed = r
                continue
            kept.append(r)
        if removed is None:
            return None
        _write_unlocked(kept)
    _sync_session_meta_after_removal(removed["session_id"], ch, acct, pid, kept)
    return removed


def detach_session(session_id: str, *, channel: Optional[str] = None,
                   account_id: Optional[str] = None) -> int:
    """Remove every alias pointing at ``session_id``; with ``channel``
    (and ``account_id``) only those of that channel account."""
    ch = _norm_channel(channel) if channel is not None else None
    acct = _norm_account(account_id) if account_id is not None else None

    def _drop(r: dict[str, Any]) -> bool:
        if r["session_id"] != session_id:
            return False
        if ch is not None and r["channel"] != ch:
            return False
        if acct is not None and r["account_id"] != acct:
            return False
        return True

    with _locked_edit():
        rows = _read()
        kept = [r for r in rows if not _drop(r)]
        n = len(rows) - len(kept)
        if n:
            _write_unlocked(kept)
    return n


def detach_account(channel: str, account_id: str) -> list[str]:
    """Remove every alias targeting ``(channel, account_id)`` and return affected session ids."""
    ch = _norm_channel(channel)
    acct = _norm_account(account_id)
    with _locked_edit():
        rows = _read()
        kept: list[dict[str, Any]] = []
        affected: list[str] = []
        seen: set[str] = set()
        for r in rows:
            if _match_account(r, ch, acct):
                sid = r["session_id"]
                if sid and sid not in seen:
                    seen.add(sid)
                    affected.append(sid)
                continue
            kept.append(r)
        if affected:
            _write_unlocked(kept)
    return affected


def detach_agent(agent_id: str) -> list[str]:
    """Remove every alias pointing at ``agent_id`` and return affected session ids."""
    aid = str(agent_id or "").strip()
    if not aid:
        return []
    with _locked_edit():
        rows = _read()
        kept: list[dict[str, Any]] = []
        removed_rows: list[dict[str, Any]] = []
        affected: list[str] = []
        seen: set[str] = set()
        for r in rows:
            if r.get("agent_id") == aid:
                removed_rows.append(r)
                sid = r["session_id"]
                if sid and sid not in seen:
                    seen.add(sid)
                    affected.append(sid)
                continue
            kept.append(r)
        if removed_rows:
            _write_unlocked(kept)
    for r in removed_rows:
        _sync_session_meta_after_removal(
            r["session_id"], r["channel"], r["account_id"], r["peer"]["id"], kept,
        )
    return affected


def _sync_session_meta_after_removal(
    session_id: str,
    channel: str,
    account_id: str,
    removed_peer_id: str,
    remaining_rows: list[dict[str, Any]],
) -> None:
    """Clear mirrored meta when unbound, or repoint if another alias on the same account remains."""
    if not session_id:
        return
    remaining = [
        r for r in remaining_rows
        if r["session_id"] == session_id and _match_account(r, channel, account_id)
    ]
    if not remaining:
        _clear_session_meta_if_unbound(session_id, channel, account_id, remaining_rows)
        return
    try:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
        sess = db.get_session(session_id)
        if sess is None:
            return
        if _norm_channel(sess.get("channel")) != channel or _norm_account(sess.get("account_id")) != account_id:
            return
        recorded_peer = sess.get("peer_id") or (
            sess["peer"].get("id") if isinstance(sess.get("peer"), dict) else sess.get("peer")
        )
        if str(recorded_peer or "").strip() == removed_peer_id:
            nxt = remaining[0]["peer"]
            db.update_session(
                session_id,
                peer=dict(nxt),
                peer_id=nxt["id"],
                peer_kind=nxt["kind"],
                peer_display="",
            )
    except Exception:
        _log.warning("channel binding not repointed on session %s", session_id, exc_info=True)


def _clear_session_meta_if_unbound(
    session_id: str,
    channel: str,
    account_id: str,
    remaining_rows: list[dict[str, Any]],
) -> None:
    """Best-effort: clear mirrored session channel fields if no alias remains on that account."""
    if not session_id:
        return
    if any(r["session_id"] == session_id and _match_account(r, channel, account_id)
           for r in remaining_rows):
        return
    try:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
        sess = db.get_session(session_id)
        if sess is None:
            return
        if _norm_channel(sess.get("channel")) == channel and _norm_account(sess.get("account_id")) == account_id:
            clear_session_channel_meta(db, session_id)
    except Exception:
        _log.warning("channel binding not cleared on session %s", session_id, exc_info=True)


def _stamp_session_meta(agent_id: str, session_id: str,
                        row: dict[str, Any]) -> None:
    """Best-effort: write the attached channel/account/peer onto the
    session so UI queries that read it directly see the binding.

    Writes through SessionStore (the source of truth). The old version
    pointed at a per-agent ghost dir's meta.json that SessionStore never
    created, so it silently no-op'd on every call — the binding never
    actually landed on the session."""
    try:
        from openprogram.runtime.context.session_database import default_db
        db = default_db()
        if db.get_session(session_id) is None:
            return
        peer = dict(row["peer"])
        db.update_session(
            session_id,
            channel=row["channel"],
            account_id=row["account_id"],
            peer=peer,
            peer_id=peer["id"],
            peer_kind=peer["kind"],
        )
    except Exception:
        # The alias row is the source of truth; the session mirror is secondary.
        _log.warning("channel binding not mirrored to session %s", session_id, exc_info=True)
