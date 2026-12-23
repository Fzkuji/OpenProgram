"""ContextCommit 持久化 — 走 SessionStore.

每个 context commit 一份 JSON, 落在会话目录的 ``context/commits/<commit_id>.json``。
没有单独的 "latest mirror" 文件; 读路径走 ``load_commit_for_head`` / ``load_commit`` 按
id 或 DAG 祖先查找, 不依赖 "当前指针" 类的可变共享文件。

API: init_schema 是 no-op, save_commit / load_commit / load_latest_commit /
list_commits 接受 SessionStore.
"""
from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any, Optional, TYPE_CHECKING

from openprogram.state.store.session.files.atomic_file import atomic_write_text

from .types import ContextItem, ContextCommit

_COMMIT_CACHE_LOCK = threading.Lock()
_COMMIT_CACHE: OrderedDict[Path, tuple[tuple[int, int, int], dict[str, Any]]] = OrderedDict()
_COMMIT_CACHE_MAX = 1024


def _read_commit_payload(path: Path, unread: Optional[list[Path]] = None) -> dict[str, Any] | None:
    """One commit file, or None. ``unread`` collects those that could not be
    opened, which another read may succeed at; a damaged one is not among them."""
    try:
        st = os.stat(path)
    except OSError:
        if unread is not None:
            unread.append(path)
        return None
    sig = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _COMMIT_CACHE_LOCK:
        cached = _COMMIT_CACHE.get(path)
        if cached is not None and cached[0] == sig:
            _COMMIT_CACHE.move_to_end(path)
            return cached[1]
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        if unread is not None:
            unread.append(path)
        return None
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    with _COMMIT_CACHE_LOCK:
        _COMMIT_CACHE[path] = (sig, payload)
        _COMMIT_CACHE.move_to_end(path)
        while len(_COMMIT_CACHE) > _COMMIT_CACHE_MAX:
            _COMMIT_CACHE.popitem(last=False)
    return payload

if TYPE_CHECKING:
    from openprogram.state.store import SessionStore


def init_schema(store_or_path: Any) -> None:
    """No-op: SessionStore creates session directories as needed."""
    return None


def _get_session_log(store: "SessionStore", session_id: str):
    """Return the SessionLog for ``session_id``, creating the session on
    demand (this is called from write paths)."""
    pair = store._open(session_id, create_if_missing=True)
    return pair[0] if pair else None


def _commit_dir(session_log) -> Path:
    d = session_log.path / "context" / "commits"
    d.mkdir(parents=True, exist_ok=True)
    return d


def save_commit(store: "SessionStore", commit: ContextCommit) -> None:
    """Persist a ContextCommit as one immutable per-id file.

    Writes ``context/commits/<id>.json``. No "latest mirror" file —
    every read goes through ``load_commit_for_head`` / ``load_commit``
    which look up by id or by DAG ancestry, never by "current state"
    of a shared mutable path. This is what makes multi-agent
    concurrent writes safe: append-only, content-addressed, no
    single mutable target to race on.
    """
    session_log = _get_session_log(store, commit.session_id)
    if session_log is None:
        return
    payload = commit.to_dict()
    commit_path = _commit_dir(session_log) / f"{commit.id}.json"
    atomic_write_text(commit_path, json.dumps(payload, ensure_ascii=False, default=str))


def load_commit(store: "SessionStore", commit_id: str, *, session_id: Optional[str] = None,
                unread: Optional[list[Path]] = None) -> Optional[ContextCommit]:
    """Read a context commit by id.

    ``session_id`` makes the lookup O(1). Without it we scan all sessions —
    used to keep the legacy WS action working for callers that only had
    a commit id. Avoid the scan if you can.
    """
    if session_id:
        return _load_commit_in_session(store, session_id, commit_id, unread)
    for sess in store.list_sessions(limit=10**9, include_archived=True):
        commit = _load_commit_in_session(store, sess["id"], commit_id)
        if commit is not None:
            return commit
    return None


def _load_commit_in_session(store: "SessionStore", session_id: str, commit_id: str,
                            unread: Optional[list[Path]] = None) -> Optional[ContextCommit]:
    session_log = store._stored_log_once_moved(session_id)
    if session_log is None:
        return None
    p = session_log.path / "context" / "commits" / f"{commit_id}.json"
    if not p.exists():
        return None
    payload = _read_commit_payload(p, unread)
    if payload is None:
        return None
    return _payload_to_commit(payload)


def load_latest_commit(store: "SessionStore", session_id: str) -> Optional[ContextCommit]:
    """Read ``context/commit.json`` (the global latest-mirror).

    WARNING: this returns whichever commit was written last across the
    whole session, regardless of branch. When two agents run
    concurrently on different DAG branches their commit chains diverge
    — the "latest" mirror reflects only whoever finished last. Use
    ``load_commit_for_head`` to get the right parent commit for a
    specific branch head.
    """
    session_log = store._stored_log_once_moved(session_id)
    if session_log is None:
        return None
    payload = session_log.read_context_file("commit.json")
    if not payload:
        return None
    return _payload_to_commit(payload)


def load_commit_for_head(
    store: "SessionStore",
    session_id: str,
    head_node_id: str,
) -> Optional[ContextCommit]:
    """Return the most-recent commit whose ``head_node_id`` is an
    ancestor of (or equal to) the given branch head.

    Why this exists: multi-agent sessions have N concurrent branches
    sharing one repo. Each branch has its own "latest commit" — the
    one rooted at that branch's most recently committed head node.
    A global pointer can't represent N latests, so we look it up by
    DAG ancestry on demand. Two agents writing in parallel each call
    this with their own head, get back their own branch's parent
    commit, generate divergent children — no lock needed because the
    only shared write target (commits/<id>.json) uses unique ids.

    Returns ``None`` if no commit on this branch has been recorded
    yet (cold-start).
    """
    pair = store._open(session_id)
    if not pair:
        return None
    session_log, idx = pair
    # Build the ancestor id set by walking the conv-predecessor chain
    # from head_node_id up through the DAG.
    ancestors: set[str] = set()
    cur = head_node_id
    visited: set[str] = set()
    while cur and cur not in visited:
        visited.add(cur)
        ancestors.add(cur)
        node = idx.nodes_by_id.get(cur)
        if node is None:
            break
        parent = node.predecessor
        if not parent:
            break
        cur = parent
    # Scan commits/ and keep the newest commit whose head_node_id lies
    # in the ancestor set.
    sdir = session_log.path / "context" / "commits"
    if not sdir.exists():
        return None
    best: Optional[ContextCommit] = None
    for fpath in sdir.glob("*.json"):
        payload = _read_commit_payload(fpath)
        if payload is None:
            continue
        if (payload.get("head_node_id") or "") not in ancestors:
            continue
        c = _payload_to_commit(payload)
        if c is None:
            continue
        if best is None or (c.created_at or 0) > (best.created_at or 0):
            best = c
    return best


def list_commits(store: "SessionStore", session_id: str, *, limit: int = 50,
                 unread: Optional[list[Path]] = None) -> list[ContextCommit]:
    """Commits for a session, newest first.

    Sort key: ``created_at`` from the context commit payload itself (more
    reliable than file mtime when repos get copied around). ``unread``
    collects the files that could not be opened.
    """
    session_log = store._stored_log_once_moved(session_id)
    if session_log is None:
        return []
    sdir = session_log.path / "context" / "commits"
    try:
        names = [name for name in os.listdir(sdir) if name.endswith(".json")]
    except FileNotFoundError:
        return []
    except OSError:
        if unread is not None:
            unread.append(sdir)
        return []
    snaps: list[ContextCommit] = []
    for fpath in map(sdir.joinpath, names):
        payload = _read_commit_payload(fpath, unread)
        if payload is None:
            continue
        commit = _payload_to_commit(payload)
        if commit:
            snaps.append(commit)
    snaps.sort(key=lambda s: s.created_at or 0, reverse=True)
    return snaps[:limit]


def _payload_to_commit(payload: dict) -> ContextCommit:
    items = [ContextItem.from_dict(d) for d in (payload.get("items") or [])]
    raw_parents = payload.get("commit_parents")
    commit_parents = list(raw_parents) if raw_parents else []
    return ContextCommit(
        id=payload["id"],
        session_id=payload["session_id"],
        commit_parent=payload.get("commit_parent"),
        commit_parents=commit_parents,
        created_at=float(payload.get("created_at") or 0),
        head_node_id=payload.get("head_node_id") or "",
        rules_version=payload.get("rules_version") or "",
        total_tokens=int(payload.get("total_tokens") or 0),
        items=items,
        summary=payload.get("summary") or "",
    )
