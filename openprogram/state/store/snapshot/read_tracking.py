"""Read-before-edit freshness tracking (Claude-Code-style).

Stops the agent from clobbering a file the user changed concurrently.
Mirrors Claude Code's Edit/Write contract:

  * Before the agent edits an EXISTING file, it must have *read* that
    file in this session, AND the file must not have changed on disk
    since that read. If it changed (the user edited it in their editor,
    a linter rewrote it, …), the edit is refused and the agent is told
    to re-read — so it never overwrites work it hasn't seen.
  * NEW files skip the check (you can't read what doesn't exist).
  * A successful read OR write updates the baseline, so the agent can
    keep editing a file it just touched without re-reading every time.

State is per-session, in memory, keyed by absolute path: the size and hash
of the content, compared at the next write. A modification time alone is
fragile: a fast user edit can land in the same tick, and some tools
preserve it. The check takes the content the tool has read and is to change,
and the record of a write the content that was written, so a save by the
user in between is neither checked nor recorded for the agent's.

Resolution of "which session" reuses the same ``_store`` ContextVar the
file-backup helper uses, so it's a no-op outside a dispatcher-driven
turn (standalone tool calls, unit tests) — exactly like backups.

Inside a turn the baseline belongs to the branch, and is derived from the
branch's own history (Claude Code rebuilds its read state from the
conversation the same way, ``extractReadFilesFromMessages``): each read or
write is recorded against the turn it happened in (its reply node) in the
conversation's ``read_baselines.jsonl``, and a check takes the newest
record for that file whose turn lies on this branch's line, after the
latest compaction on it. So the baseline does not depend on which process
ran the read (a scheduled run, the CLI, the Worker), a branch made from an
older point sees only the reads above that point, a rewind's retracted
turns no longer count, two branches never share one, and a compaction
makes the model read again. Paths are compared as
``os.path.normcase(os.path.abspath(p))``; an SSH environment's paths are
POSIX paths and compared as they are, under their own ``env`` key.

A read that starts before its turn may be thrown away, and then the model has
not seen the file. Its baselines are held back (:func:`held_back`) and
recorded when the model is given the result (:func:`record`).
"""
from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import threading
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

from openprogram.host._platform import locking
from openprogram.host._platform.filesystem import filesystem_path, replace_file
from openprogram.state.store.session.reading.parts import fact_of

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Fingerprint:
    size: int
    sha1: str


@dataclass(frozen=True)
class DeliveredRange:
    """One 1-based inclusive line range already delivered in the active context."""
    sha1: str
    start_line: int
    end_line: int
    total_lines: int
    line_cap: int = 2000
    truncated_lines: bool = False


# session_id -> { abs_path -> _Fingerprint }. In-memory LRU; rebuilt per
# process. A stale entry only ever causes a *conservative* refusal
# (agent re-reads), never a silent clobber, so we don't persist it.
_MAX_SEEN_SESSIONS = 256
_MAX_DELIVERED_PER_FILE = 64
_seen: "OrderedDict[str, dict[str, _Fingerprint]]" = OrderedDict()
# session_id -> { abs_path -> (sha1, [DeliveredRange, ...]) }. Used only when
# no anchored branch ledger is active (same fallback scope as _seen).
_delivered: "OrderedDict[str, dict[str, tuple[str, list[DeliveredRange]]]]" = OrderedDict()
_lock = threading.Lock()


def _fingerprint(data: bytes) -> _Fingerprint:
    return _Fingerprint(size=len(data), sha1=hashlib.sha1(data).hexdigest())


def _current_session() -> Optional[str]:
    """The active session id (via the dispatcher's ContextVar), or None
    when there's no turn in flight — in which case tracking no-ops and
    the freshness check always passes (standalone/unit usage)."""
    try:
        from openprogram.state.store import _store
        shim = _store.get()
        return shim.session_id if shim is not None else None
    except Exception:
        return None


#: What a read that is held back would have put on record.
Held = list[Callable[[], Any]]

_held: ContextVar[Optional[Held]] = ContextVar("held_back_reads", default=None)


@contextmanager
def held_back(held: Held) -> Iterator[None]:
    """Collect in ``held`` what the code inside would record as read, and record nothing."""
    token = _held.set(held)
    try:
        yield
    finally:
        _held.reset(token)


def record(held: Held) -> None:
    """Put on record what was held back: the model has the result now."""
    while held:
        try:
            held.pop(0)()
        except Exception:
            # Bookkeeping: without it a later edit asks for a re-read.
            _log.debug("read baseline not recorded", exc_info=True)


def record_read(remember: Callable[[], Any]) -> Any:
    """Run ``remember``, which records a file as read, unless reads are held back here."""
    held = _held.get()
    if held is None:
        return remember()
    held.append(remember)
    return None


LOCAL_ENV = "local"
LEDGER_FILE = "read_baselines.jsonl"


def path_key(path: str, env: str = LOCAL_ENV) -> str:
    """How a path is compared: case- and separator-normalized on the local
    disk (Windows), as given on a remote POSIX host."""
    if env != LOCAL_ENV:
        return path
    return os.path.normcase(os.path.abspath(path))


def current_anchor() -> Optional[str]:
    """The node of the turn in flight that a read is recorded against: its
    reply (a tool run in a subprocess carries ``<reply>|node:<id>``)."""
    try:
        from openprogram.state.store import _current_turn_id
        raw = _current_turn_id.get() or ""
    except Exception:
        return None
    raw = raw.split("|node:", 1)[0]
    if raw.startswith("pred:"):
        raw = raw[len("pred:"):]
    return raw if raw and raw != "ROOT" else None


def _ledger_file(session_id: str) -> Optional[Path]:
    try:
        from openprogram.state.store.current import current_store
        db = current_store()
        sdir = db._session_dir(session_id)  # noqa: SLF001 - beside todos.json
        if not sdir.exists():
            return None
        return sdir / LEDGER_FILE
    except Exception:
        return None


def _ledger_file_lock(path: Path):
    return locking.advisory_lock(path.with_suffix(".lock"), reentrant=True)


def _time_of(node: Any) -> object:
    if isinstance(node, dict):
        return node.get("timestamp")
    return getattr(node, "timestamp", None) or getattr(node, "created_at", None)


def _line_of(session_id: str, anchor: str) -> Optional[tuple[set, float, set[str]]]:
    """The node ids on the line ending at ``anchor``, latest compaction time,
    and node ids explicitly covered by an active compaction summary on it."""
    try:
        from openprogram.state.store.current import current_store
        store = current_store()
        chain = store.get_branch_ids(session_id, anchor)
    except Exception:
        return None
    if not chain:
        return None
    branch_ids = set(chain)
    since = 0.0
    covered_ids: set[str] = set()

    def _collect_summary(summary: Any, *, on_line: bool = False) -> None:
        nonlocal since
        covers = fact_of(summary, "covers_ids") or ()
        if not on_line:
            predecessor = summary.get("predecessor") if isinstance(summary, dict) else getattr(summary, "predecessor", None)
            if not (set(covers) & branch_ids if covers else predecessor in branch_ids):
                return
        covered_ids.update(str(cid) for cid in covers if cid)
        try:
            since = max(since, float(fact_of(summary, "compacted_at") or _time_of(summary) or 0))
        except (TypeError, ValueError):
            pass

    # A summary the line itself passes through is in effect whatever of the
    # turns it covers is left on the line (and every node earlier on the chain).
    for idx, message_id in enumerate(chain):
        if message_id.startswith("summary_"):
            covered_ids.update(str(cid) for cid in chain[:idx] if cid)
            _collect_summary(store.get_node(session_id, message_id), on_line=True)

    # Compaction summaries are spliced as side branches, so look too at those
    # whose covers_ids intersect this branch.
    try:
        nodes = store.graph(session_id).summaries()
    except Exception:
        nodes = []
    for node in nodes:
        nid = getattr(node, "id", None) if not isinstance(node, dict) else node.get("id")
        if str(nid or "").startswith("summary_"):
            _collect_summary(node)

    return branch_ids, since, covered_ids


def _append_ledger_entry(ledger_path: Path, entry: dict) -> None:
    import json
    encoded = json.dumps(entry) + "\n"
    with _lock:
        with _ledger_file_lock(ledger_path):
            ledger_path.parent.mkdir(parents=True, exist_ok=True)
            with open(ledger_path, "a", encoding="utf-8") as handle:
                handle.write(encoded)
            try:
                if ledger_path.stat().st_size > LEDGER_LIMIT * 256:
                    lines = _read_raw_lines(ledger_path)
                    if len(lines) > LEDGER_LIMIT * 2:
                        _write_ledger_lines(ledger_path, lines[-LEDGER_LIMIT:])
            except OSError:
                pass


def record_baseline(session_id: str, env: str, path: str, digest: str, size: int) -> Optional[dict]:
    """Record what the turn in flight saw of ``path``; the record, or
    ``None`` outside a turn (then only this process remembers it)."""
    anchor = current_anchor()
    ledger_path = _ledger_file(session_id) if anchor else None
    if ledger_path is None:
        return None
    import time
    entry = {"node": anchor, "env": env, "path": path_key(path, env), "hash": digest,
             "size": size, "ts": time.time()}
    _append_ledger_entry(ledger_path, entry)
    return entry


def record_delivered(
    session_id: str,
    env: str,
    path: str,
    digest: str,
    size: int,
    *,
    start_line: int,
    end_line: int,
    total_lines: int,
    line_cap: int = 2000,
    truncated_lines: bool = False,
) -> Optional[dict]:
    """Record a delivered text line range for ``path`` on the branch in flight."""
    anchor = current_anchor()
    ledger_path = _ledger_file(session_id) if anchor else None
    if ledger_path is None:
        return None
    import time
    entry = {
        "node": anchor,
        "env": env,
        "path": path_key(path, env),
        "hash": digest,
        "size": size,
        "ts": time.time(),
        "range": [int(start_line), int(end_line)],
        "total_lines": int(total_lines),
        "line_cap": int(line_cap),
        "truncated_lines": bool(truncated_lines),
    }
    _append_ledger_entry(ledger_path, entry)
    return entry


LEDGER_LIMIT = 2000


def _read_raw_lines(path: Path) -> list[str]:
    try:
        return [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    except OSError:
        return []


def _write_ledger_lines(path: Path, lines: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            if lines:
                handle.write("\n".join(lines) + "\n")
        replace_file(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def branch_baseline(session_id: str, env: str, path: str) -> tuple[bool, Optional[dict]]:
    """``(tracked, record)``: whether the branch's history decides (a turn
    is in flight on a recorded line) and, if so, the newest record of
    ``path`` on that line since its latest compaction."""
    anchor = current_anchor()
    ledger_path = _ledger_file(session_id) if anchor else None
    if ledger_path is None:
        return False, None
    line = _line_of(session_id, anchor)
    if line is None:
        return False, None
    on_line, since, covered_ids = line
    key = path_key(path, env)
    import json
    found = None
    with _lock:
        lines = _read_raw_lines(ledger_path)
    for raw in lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        node_id = entry.get("node")
        if (entry.get("path") == key and entry.get("env") == env
                and node_id in on_line and node_id not in covered_ids
                and float(entry.get("ts") or 0) > since):
            found = entry
    return True, found


def branch_delivered_ranges(session_id: str, env: str, path: str) -> tuple[bool, list[DeliveredRange]]:
    """``(tracked, ranges)``: active delivered ranges for ``path`` on the
    current branch since its latest compaction, invalidated by any later
    record with a different content hash."""
    anchor = current_anchor()
    ledger_path = _ledger_file(session_id) if anchor else None
    if ledger_path is None:
        return False, []
    line = _line_of(session_id, anchor)
    if line is None:
        return False, []
    on_line, since, covered_ids = line
    key = path_key(path, env)
    import json
    with _lock:
        lines = _read_raw_lines(ledger_path)
    active_sha1: Optional[str] = None
    ranges: list[DeliveredRange] = []
    for raw in lines:
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        node_id = entry.get("node")
        if not (
            entry.get("path") == key
            and entry.get("env") == env
            and node_id in on_line
            and node_id not in covered_ids
            and float(entry.get("ts") or 0) > since
        ):
            continue
        entry_hash = str(entry.get("hash") or "")
        if entry_hash != active_sha1:
            active_sha1 = entry_hash
            ranges = []
        span = entry.get("range")
        total = entry.get("total_lines")
        if (
            isinstance(span, list)
            and len(span) == 2
            and isinstance(span[0], int)
            and isinstance(span[1], int)
            and isinstance(total, int)
            and 1 <= span[0] <= span[1]
            and total >= 1
        ):
            ranges.append(
                DeliveredRange(
                    sha1=entry_hash,
                    start_line=span[0],
                    end_line=span[1],
                    total_lines=total,
                    line_cap=int(entry.get("line_cap") or 2000),
                    truncated_lines=bool(entry.get("truncated_lines", False)),
                )
            )
    return True, ranges


def is_active_session(session_id: Optional[str] = None) -> bool:
    """Whether a conversation session is currently active for read tracking."""
    return bool(session_id or _current_session())


def mark_seen(abs_path: str, data: Optional[bytes] = None, *, session_id: Optional[str] = None) -> Optional[dict]:
    """Record ``data``, or what the file holds now, as the agent's baseline.

    Called with a read (the agent now knows this content) and after a
    successful write with what was written (the agent just produced it).
    Inside a turn the record goes on the branch's history (returned);
    outside one only this process remembers it. No-op outside a session,
    or if the file can't be read. What counts is the state at this
    call, also when the record is held back.
    """
    if not abs_path:
        return None
    sid = session_id or _current_session()
    if not sid:
        return None
    if data is None:
        try:
            with open(filesystem_path(abs_path), "rb") as stream:
                data = stream.read()
        except OSError:
            return None
    return record_read(partial(_remember, sid, abs_path, _fingerprint(data)))


def _remember(sid: str, abs_path: str, fp: _Fingerprint) -> Optional[dict]:
    key = path_key(abs_path)
    with _lock:
        bucket = _seen.get(sid)
        if bucket is None:
            bucket = {}
            _seen[sid] = bucket
        bucket[key] = fp
        _seen.move_to_end(sid)
        while len(_seen) > _MAX_SEEN_SESSIONS:
            _seen.popitem(last=False)
        deliv_bucket = _delivered.get(sid)
        if deliv_bucket is not None:
            existing = deliv_bucket.get(key)
            if existing is not None and existing[0] != fp.sha1:
                deliv_bucket.pop(key, None)
    return record_baseline(sid, LOCAL_ENV, abs_path, fp.sha1, fp.size)


def mark_delivered(
    abs_path: str,
    sha1: str,
    size: int,
    *,
    start_line: int,
    end_line: int,
    total_lines: int,
    line_cap: int = 2000,
    truncated_lines: bool = False,
    session_id: Optional[str] = None,
) -> Optional[dict]:
    """Record that lines ``start_line..end_line`` (1-based inclusive) of
    ``abs_path`` at content hash ``sha1`` were delivered to the active context.

    Held back alongside :func:`mark_seen` during speculative early reads so
    discarded reads never suppress a later verbatim read.
    """
    if not abs_path or not sha1 or start_line < 1 or end_line < start_line or total_lines < 1:
        return None
    sid = session_id or _current_session()
    if not sid:
        return None
    item = DeliveredRange(
        sha1=sha1,
        start_line=int(start_line),
        end_line=int(end_line),
        total_lines=int(total_lines),
        line_cap=int(line_cap),
        truncated_lines=bool(truncated_lines),
    )
    return record_read(partial(_remember_delivered, sid, abs_path, size, item))


def _remember_delivered(sid: str, abs_path: str, size: int, item: DeliveredRange) -> Optional[dict]:
    key = path_key(abs_path)
    with _lock:
        bucket = _delivered.get(sid)
        if bucket is None:
            bucket = {}
            _delivered[sid] = bucket
        existing = bucket.get(key)
        if existing is None or existing[0] != item.sha1:
            items = [item]
        else:
            items = existing[1]
            if item not in items:
                items.append(item)
                if len(items) > _MAX_DELIVERED_PER_FILE:
                    del items[:-_MAX_DELIVERED_PER_FILE]
        bucket[key] = (item.sha1, items)
        _delivered.move_to_end(sid)
        while len(_delivered) > _MAX_SEEN_SESSIONS:
            _delivered.popitem(last=False)
    return record_delivered(
        sid,
        LOCAL_ENV,
        abs_path,
        item.sha1,
        size,
        start_line=item.start_line,
        end_line=item.end_line,
        total_lines=item.total_lines,
        line_cap=item.line_cap,
        truncated_lines=item.truncated_lines,
    )


def delivered_ranges(abs_path: str, *, session_id: Optional[str] = None) -> list[DeliveredRange]:
    """Delivered line ranges for ``abs_path`` currently in the active branch context."""
    if not abs_path:
        return []
    sid = session_id or _current_session()
    if not sid:
        return []
    tracked, ranges = branch_delivered_ranges(sid, LOCAL_ENV, abs_path)
    if tracked:
        return ranges
    key = path_key(abs_path)
    with _lock:
        seen_fp = _seen.get(sid, {}).get(key)
        existing = _delivered.get(sid, {}).get(key)
        if existing is None:
            return []
        sha1, items = existing
        if seen_fp is not None and seen_fp.sha1 != sha1:
            return []
        return list(items)


def check_delivered(
    abs_path: str,
    sha1: str,
    *,
    offset: int,
    limit: int,
    line_cap: int = 2000,
    session_id: Optional[str] = None,
    ranges: Optional[list[DeliveredRange]] = None,
) -> Optional[tuple[int, int, int]]:
    """Return ``(start_line, end_line, total_lines)`` if the requested range of
    ``abs_path`` (at content hash ``sha1``) is already covered in the active
    uncompacted branch context without looser line truncation; else ``None``."""
    if not abs_path or not sha1:
        return None
    if ranges is None:
        ranges = delivered_ranges(abs_path, session_id=session_id)
    matching = [item for item in ranges if item.sha1 == sha1 and item.total_lines >= 1]
    if not matching:
        return None
    total_lines = matching[-1].total_lines
    req_start = max(1, int(offset))
    if req_start > total_lines:
        return None
    req_end = min(total_lines, req_start + max(1, int(limit)) - 1)
    eligible = [
        (item.start_line, item.end_line)
        for item in matching
        if (not item.truncated_lines) or (int(line_cap) <= item.line_cap)
    ]
    if not eligible:
        return None
    eligible.sort()
    merged_start, merged_end = eligible[0]
    for s_line, e_line in eligible[1:]:
        if s_line <= merged_end + 1:
            if e_line > merged_end:
                merged_end = e_line
        else:
            if merged_start <= req_start and req_end <= merged_end:
                return req_start, req_end, total_lines
            merged_start, merged_end = s_line, e_line
    if merged_start <= req_start and req_end <= merged_end:
        return req_start, req_end, total_lines
    return None


# Outcome codes from :func:`check_fresh`.
FRESH = "fresh"             # safe to write
UNTRACKED = "untracked"     # no session in flight → tracking disabled, allow
NEVER_READ = "never-read"   # existing file the agent never read → refuse
STALE = "stale"             # changed on disk since the agent last saw it → refuse


def check_fresh(abs_path: str, data: bytes, *, session_id: Optional[str] = None) -> str:
    """Has the agent seen ``data``, what a tool read of ``abs_path`` and is to change?

    Returns one of :data:`FRESH` / :data:`UNTRACKED` / :data:`NEVER_READ`
    / :data:`STALE`. The caller treats FRESH and UNTRACKED as "go ahead"
    (UNTRACKED = no active turn, so the Claude-Code contract doesn't
    apply); NEVER_READ and STALE are refusals with distinct messages.

    Only meaningful for EXISTING files — the caller skips the check for
    new-file creation.
    """
    sid = session_id or _current_session()
    if not sid:
        return UNTRACKED
    tracked, entry = branch_baseline(sid, LOCAL_ENV, abs_path)
    if tracked:
        baseline = (_Fingerprint(size=int(entry.get("size") or 0), sha1=str(entry.get("hash")))
                    if entry is not None else None)
    else:
        with _lock:
            baseline = _seen.get(sid, {}).get(path_key(abs_path))
    if baseline is None:
        return NEVER_READ
    return FRESH if _fingerprint(data) == baseline else STALE


def stale_message(abs_path: str, outcome: str) -> str:
    """The Claude-Code-style refusal text for a failed freshness check."""
    if outcome == NEVER_READ:
        return (
            f"Error: {abs_path} already exists but has not been read in this "
            f"session (a shell command may have created it). Read the file "
            f"first so you're editing its current contents, then retry."
        )
    # STALE
    return (
        f"Error: {abs_path} has changed on disk since you last read it "
        f"(by a shell command, the user, a linter, or another process). Re-read the "
        f"file to see the current contents, then redo your edit. Your edit "
        f"was NOT applied, so nothing was overwritten."
    )


def forget_session(session_id: str) -> None:
    """Drop a session's baselines and delivered ranges (e.g. on rewind or delete)."""
    with _lock:
        _seen.pop(session_id, None)
        _delivered.pop(session_id, None)


__all__ = [
    "DeliveredRange",
    "mark_seen", "mark_delivered", "delivered_ranges", "check_delivered",
    "is_active_session", "check_fresh", "stale_message", "forget_session",
    "record_baseline", "record_delivered", "branch_baseline", "branch_delivered_ranges",
    "path_key", "LOCAL_ENV",
    "Held", "held_back", "record", "record_read",
    "FRESH", "UNTRACKED", "NEVER_READ", "STALE",
]
