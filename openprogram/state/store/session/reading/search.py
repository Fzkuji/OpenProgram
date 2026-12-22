"""Cross-session message search backed by incremental SQLite FTS5 + ripgrep fallback.

Maintains a per-store persistent FTS5 index (``search_index.py``) with
CJK-aware tokenization for fast <10ms searches, and falls back to
ripgrep / Python scanning for any cold sessions not yet backfilled.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from ..session_store import SessionStore

# ``openprogram.runtime.permissions.identity.CHECK_IN_SPEAKER``; state does not import runtime.
_CHECK_IN_SPEAKER = "runtime/always_on"


def _have_rg() -> bool:
    return shutil.which("rg") is not None


def _visible_searchable_rows(store: "SessionStore", session_id: str) -> list[dict[str, Any]]:
    """Return user-visible messages for ``session_id`` with pre-extracted text."""
    rows = store.get_messages(session_id)
    if not rows:
        return []
    hidden = _hidden_branch_nodes(store, session_id, rows)
    out: list[dict[str, Any]] = []
    for row in rows:
        if row.get("display") == "runtime" or row.get("id") in hidden:
            continue
        txt = _text_of(row)
        if not txt:
            continue
        item = dict(row)
        item["_search_text"] = txt
        out.append(item)
    return out


def _scan_session_dirs(
    store: "SessionStore",
    targets: list[Path],
    query: str,
    *,
    agent_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    targets = [t for t in targets if t.is_dir()]
    if not targets:
        return []
    sessions = _rg_search(targets, query) if _have_rg() else _python_search(targets, query)
    try:
        matcher = re.compile(query, re.IGNORECASE)
    except re.error:
        matcher = re.compile(re.escape(query), re.IGNORECASE)

    hits: list[dict[str, Any]] = []
    for sid in sessions:
        with store.passing_through(sid):
            sess = store.get_session(sid) or {}
            if agent_id is not None and sess.get("agent_id") != agent_id:
                continue
            matched = _shown_matches(store, sid, matcher)
        for node in matched:
            node["session_title"] = sess.get("title") or ""
            node["session_source"] = sess.get("source") or ""
            node["session_agent_id"] = sess.get("agent_id") or ""
            hits.append(node)
    hits.sort(key=lambda node: _time_of(node.get("timestamp")), reverse=True)
    return hits


def search_messages(
    store: "SessionStore",
    query: str,
    *,
    session_id: Optional[str] = None,
    agent_id: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Return the newest matching messages across sessions (or one session).

    Prompts the chat does not draw, scheduled runs, always-on check-ins and
    merged branches are left out.
    """
    q = (query or "").strip()
    if not q or limit <= 0:
        return []
    start = max(0, int(offset or 0))
    need = start + limit

    if hasattr(store, "get_search_index"):
        index = store.get_search_index()
        remaining = index.sync_pending(
            store,
            target_session_id=session_id,
            visible_extractor=_visible_searchable_rows,
        )
        hits = index.query_index(
            store,
            q,
            session_id=session_id,
            agent_id=agent_id,
            limit=need,
        )
        if remaining:
            cold_dirs = [store._session_dir(sid) for sid in remaining]
            cold_hits = _scan_session_dirs(store, cold_dirs, q, agent_id=agent_id)
            if cold_hits:
                seen = {(h.get("session_id"), h.get("id")) for h in hits}
                for h in cold_hits:
                    key = (h.get("session_id"), h.get("id"))
                    if key not in seen:
                        seen.add(key)
                        hits.append(h)
                hits.sort(key=lambda node: _time_of(node.get("timestamp")), reverse=True)
        return hits[start:need]

    root = store.root_path
    if not root.exists():
        return []
    targets = [store._session_dir(session_id)] if session_id else sorted(d for d in root.glob("*/chats") if d.is_dir())
    hits = _scan_session_dirs(store, targets, q, agent_id=agent_id)
    return hits[start:need]


def _time_of(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _text_of(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    return "" if content is None else json.dumps(content, ensure_ascii=False, default=str)


def _shown_matches(store: "SessionStore", session_id: str, matcher: re.Pattern) -> list[dict[str, Any]]:
    """The session's messages whose own text matches and that a person can read."""
    rows = store.get_messages(session_id)
    matches = [row for row in rows if matcher.search(_text_of(row))]
    if not matches:
        return []
    hidden = _hidden_branch_nodes(store, session_id, rows)
    return [dict(row) for row in matches  # don't mutate cache
            if row.get("display") != "runtime" and row.get("id") not in hidden]


def _automatic_prompt(row: dict[str, Any]) -> bool:
    """The prompt of a scheduled run or an always-on check-in."""
    return row.get("source") == "scheduler" or row.get("speaker_id") == _CHECK_IN_SPEAKER


def _typed_message(row: dict[str, Any]) -> bool:
    return row.get("role") == "user" and row.get("display") != "runtime" and row.get("speaker_kind") != "runtime"


def _hidden_branch_nodes(store: "SessionStore", session_id: str, rows: list[dict[str, Any]]) -> set[Any]:
    """Nodes of automatic runs, and nodes only on a merged branch.

    A check-in or scheduled run is hidden from its own prompt on, finished or
    not, so it says nothing about the line it left. Where a person replied on
    such a branch, that reply and what follows are an ordinary chat.
    """
    by_id = {row.get("id"): row for row in rows}

    def ancestors(tips: Any) -> set[Any]:
        seen: set[Any] = set()
        stack = list(tips)
        while stack:
            node_id = stack.pop()
            if node_id in by_id and node_id not in seen:
                seen.add(node_id)
                stack.append(by_id[node_id].get("predecessor"))
        return seen

    def spread(nodes: set[Any]) -> set[Any]:
        for row in rows:  # The log is in write order: a parent comes before its children.
            if (_automatic_prompt(row) or row.get("caller") in nodes
                    or (row.get("predecessor") in nodes and not _typed_message(row))):
                nodes.add(row.get("id"))
        return nodes

    hidden = spread(set())
    merged = store.merged_heads(session_id) - hidden
    if not merged:
        return hidden
    # The line the conversation is on counts even when a merged branch is its tip.
    head = (store.get_session(session_id) or {}).get("head_id")
    tips = {branch["head_msg_id"] for branch in store.list_branches(session_id)} | {head}
    return spread(hidden | (ancestors(merged) - ancestors(tips - hidden)))


def _log_files(target: Path) -> list[Path]:
    """The log files of one session directory or of a project's chats."""
    if (target / "main.jsonl").exists() or (target / "agents").is_dir():
        return [*target.glob("main.jsonl"), *target.glob("agents/*.jsonl")]
    return [*target.glob("*/main.jsonl"), *target.glob("*/agents/*.jsonl")]


def _session_of(log_file: Path) -> str:
    parent = log_file.parent
    return parent.parent.name if parent.name == "agents" else parent.name


def _rg_search(targets: list[Path], query: str) -> list[str]:
    """Session ids whose logs mention ``query``."""
    try:
        cp = subprocess.run(
            ["rg", "--files-with-matches", "--no-messages",
             "--glob", "*.jsonl", "--max-count", "1",
             "-i", "--", query, *map(str, targets)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if cp.returncode not in (0, 1):  # 1 = no match (not an error)
        return []
    found = [Path(line) for line in cp.stdout.splitlines() if line.strip()]
    return list(dict.fromkeys(
        _session_of(path) for path in found
        if path.name == "main.jsonl" or path.parent.name == "agents"
    ))


def _python_search(targets: list[Path], query: str) -> list[str]:
    """Slow fallback when ripgrep isn't installed. Linear scan."""
    needle = query.lower()
    out: dict[str, None] = {}
    for target in targets:
        for path in _log_files(target):
            try:
                content = path.read_text(errors="ignore", encoding="utf-8")
            except OSError:
                continue
            if needle in content.lower():
                out[_session_of(path)] = None
    return list(out)
