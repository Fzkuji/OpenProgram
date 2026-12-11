"""The run slots of every conversation branch, and the operations in them.

One table, ``server._run_slots``, keyed by ``(session_id, branch_key)``:
each branch of a conversation has at most one foreground operation at a
time. The selected branch's slot has ``branch_key == SELECTED`` while the
selection is one per conversation; every other recorded branch is keyed by
its ``branch_id``. ``server._running_tasks`` (session -> selected slot) and
``server._branch_running_tasks`` ((session, branch) -> slot) are views of
that table, so a reader of either sees the same entries.

A slot entry is the operation: ``op_id``, ``op_kind`` (``reply``,
``compact``, ``retry``, ``edit``, ``rewind``, ``branch``, ``function``),
``op_version`` (raised by a stop) and the turn's execution ids once it has
them. Branches never block each other. The one exception is an operation
whose ``op_scope`` is ``conversation``: a rewind that changes files on
disk. It is refused while any other branch runs or waits on an approval,
and while it runs no branch is admitted.

A request that carries a key (``op_key``) and finds its own key on the
slot is a repeat of the operation holding it, not a second operation. A
rewind, revert or reapply repeated with its idempotency key joins: it
waits for the holder to end, then goes through the store, which returns
the holder's recorded outcome. A send or function run repeated with its
``client_request_id`` is answered ``request_admitted``: one send admits
one execution. Anything else is refused as before.
"""
from __future__ import annotations

import atexit
import concurrent.futures
import contextlib
import json
import logging
import os
import socket
import threading
import time
import uuid
from collections.abc import MutableMapping
from typing import Any, Iterator

from openprogram.state.backend_adapter import (
    distributed_coordination_enabled,
    get_state_backend_adapter,
)
from openprogram.state.store.session.operations import OPERATION_KINDS, REPLY_KINDS

_log = logging.getLogger(__name__)
_CLUSTER_RUN_SLOTS_NS = "cluster_run_slots"
_CLUSTER_FOLLOW_UP_NS = "cluster_follow_up_answers"
_CLUSTER_WS_OBS_NS = "cluster_ws_observers"
_CLUSTER_RUN_SLOTS_TTL_S = 300.0
_CLUSTER_LEASE_RENEW_INTERVAL_S = 90.0
_CLUSTER_SYNC_POOL_LOCK = threading.Lock()
_CLUSTER_SYNC_POOL: concurrent.futures.ThreadPoolExecutor | None = None
_BOOT_NONCE = uuid.uuid4().hex[:8]


def _cluster_sync_pool() -> concurrent.futures.ThreadPoolExecutor:
    global _CLUSTER_SYNC_POOL
    pool = _CLUSTER_SYNC_POOL
    if pool is not None:
        return pool
    with _CLUSTER_SYNC_POOL_LOCK:
        if _CLUSTER_SYNC_POOL is None:
            _CLUSTER_SYNC_POOL = concurrent.futures.ThreadPoolExecutor(
                max_workers=1,
                thread_name_prefix="op-cluster-slots",
            )
        return _CLUSTER_SYNC_POOL
_WORKER_ID: str | None = None
_SLOT_LOCK_OWNERS_LOCK = threading.Lock()
_SLOT_LOCK_OWNERS: dict[tuple[str, str], str] = {}
_LEASE_TIMER_LOCK = threading.Lock()
_LEASE_TIMER: threading.Timer | None = None
_SHUTTING_DOWN = False


def cluster_worker_id() -> str:
    """Return a stable worker identifier for multi-worker cluster state."""
    global _WORKER_ID
    explicit = os.environ.get("OPENPROGRAM_WORKER_ID", "").strip()
    if explicit:
        return f"{explicit}:{_BOOT_NONCE}"
    if _WORKER_ID is None:
        _WORKER_ID = f"{socket.gethostname()}:{os.getpid()}:{_BOOT_NONCE}"
    return _WORKER_ID


def _cluster_slot_sync_enabled() -> bool:
    if distributed_coordination_enabled():
        return True
    return os.environ.get("OPENPROGRAM_MULTI_WORKER", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _cluster_slot_key(key: tuple[str, str]) -> str:
    sid, branch_key = key
    return f"{sid}::{branch_key or 'SELECTED'}"


def _lock_owner_for(value: dict[str, Any] | None = None, *, op_id: str | None = None) -> str:
    oid = str(op_id or (value or {}).get("op_id") or "").strip()
    return f"{cluster_worker_id()}:{oid}" if oid else cluster_worker_id()


def _schedule_lease_heartbeat() -> None:
    global _LEASE_TIMER
    if not _cluster_slot_sync_enabled() or _SHUTTING_DOWN:
        return
    with _LEASE_TIMER_LOCK:
        if _SHUTTING_DOWN:
            return
        with _SLOT_LOCK_OWNERS_LOCK:
            has_locks = bool(_SLOT_LOCK_OWNERS)
        if not has_locks:
            return
        if _LEASE_TIMER is not None and _LEASE_TIMER.is_alive():
            return
        t = threading.Timer(_CLUSTER_LEASE_RENEW_INTERVAL_S, _run_lease_heartbeat)
        t.daemon = True
        _LEASE_TIMER = t
        t.start()


def _run_lease_heartbeat() -> None:
    global _LEASE_TIMER
    with _LEASE_TIMER_LOCK:
        _LEASE_TIMER = None
    if _SHUTTING_DOWN or not _cluster_slot_sync_enabled():
        return
    with _SLOT_LOCK_OWNERS_LOCK:
        items = list(_SLOT_LOCK_OWNERS.items())
    if not items:
        return
    try:
        adapter = get_state_backend_adapter()
        renew_fn = getattr(adapter, "renew", None)
        for key, owner in items:
            skey = _cluster_slot_key(key)
            if callable(renew_fn):
                renew_fn(f"run_slot:{skey}", owner=owner, ttl_s=_CLUSTER_RUN_SLOTS_TTL_S)
            else:
                adapter.acquire(f"run_slot:{skey}", owner=owner, ttl_s=_CLUSTER_RUN_SLOTS_TTL_S)
            raw = adapter.get(_CLUSTER_RUN_SLOTS_NS, skey)
            if raw:
                with contextlib.suppress(Exception):
                    cur = json.loads(raw.decode("utf-8"))
                    if isinstance(cur, dict) and cur.get("worker_id") == cluster_worker_id():
                        cur["updated_at"] = time.time()
                        adapter.set(
                            _CLUSTER_RUN_SLOTS_NS,
                            skey,
                            json.dumps(cur, separators=(",", ":"), sort_keys=True).encode("utf-8"),
                            ttl_s=_CLUSTER_RUN_SLOTS_TTL_S,
                        )
    except Exception:
        _log.debug("cluster run slot lease heartbeat failed", exc_info=True)
    _schedule_lease_heartbeat()


def _mirror_slot_put(key: tuple[str, str], value: dict[str, Any]) -> None:
    try:
        sid, branch_key = key
        lock_owner = _lock_owner_for(value)
        payload = {
            "session_id": sid,
            "branch_id": branch_key or None,
            "op_id": value.get("op_id"),
            "op_kind": value.get("op_kind") or "reply",
            "op_version": value.get("op_version"),
            "op_scope": value.get("op_scope"),
            "execution_id": value.get("execution_id"),
            "func_name": value.get("func_name"),
            "msg_id": value.get("msg_id"),
            "started_at": value.get("started_at") or time.time(),
            "updated_at": time.time(),
            "worker_id": cluster_worker_id(),
            "lock_owner": lock_owner,
        }
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        adapter = get_state_backend_adapter()
        skey = _cluster_slot_key(key)
        adapter.set(_CLUSTER_RUN_SLOTS_NS, skey, raw, ttl_s=_CLUSTER_RUN_SLOTS_TTL_S)
        adapter.publish("cluster:run_slots", json.dumps({"event": "upsert", "key": skey, **payload}))
    except Exception:
        _log.debug("cluster run slot put failed", exc_info=True)


def _mirror_slot_delete(key: tuple[str, str], *, lock_owner: str | None = None) -> None:
    try:
        adapter = get_state_backend_adapter()
        skey = _cluster_slot_key(key)
        raw = adapter.get(_CLUSTER_RUN_SLOTS_NS, skey)
        if raw:
            try:
                cur = json.loads(raw.decode("utf-8"))
                if isinstance(cur, dict):
                    if cur.get("worker_id") != cluster_worker_id():
                        return
                    cur_owner = cur.get("lock_owner")
                    if lock_owner and cur_owner and cur_owner != lock_owner:
                        return
                    if not lock_owner and isinstance(cur_owner, str) and cur_owner:
                        lock_owner = cur_owner
            except (ValueError, UnicodeDecodeError):
                _log.debug("corrupt cluster run slot entry on delete: %s", skey, exc_info=True)
        adapter.delete(_CLUSTER_RUN_SLOTS_NS, skey)
        adapter.release(f"run_slot:{skey}", owner=lock_owner or cluster_worker_id())
        adapter.publish("cluster:run_slots", json.dumps({"event": "delete", "key": skey, "worker_id": cluster_worker_id()}))
    except Exception:
        _log.debug("cluster run slot delete failed", exc_info=True)


def try_acquire_cluster_run_slot(
    session_id: str,
    branch_key: str = "",
    *,
    op_id: str | None = None,
) -> bool:
    """Acquire a distributed lease for ``(session_id, branch_key)`` when multi-worker sync is active."""
    if not _cluster_slot_sync_enabled():
        return True
    sid = str(session_id or "")
    bk = str(branch_key or "")
    if get_remote_run_slot(sid, bk) is not None:
        return False
    lock_owner = _lock_owner_for(op_id=op_id)
    try:
        adapter = get_state_backend_adapter()
        ok = bool(
            adapter.acquire(
                f"run_slot:{_cluster_slot_key((sid, bk))}",
                owner=lock_owner,
                ttl_s=_CLUSTER_RUN_SLOTS_TTL_S,
            )
        )
        if ok:
            with _SLOT_LOCK_OWNERS_LOCK:
                _SLOT_LOCK_OWNERS[(sid, bk)] = lock_owner
            _schedule_lease_heartbeat()
        return ok
    except Exception:
        _log.debug("cluster run slot lock acquire failed for %s", sid, exc_info=True)
        return True


def release_cluster_run_slot(
    session_id: str,
    branch_key: str = "",
    *,
    op_id: str | None = None,
) -> None:
    """Release the distributed lease for ``(session_id, branch_key)`` if held by this worker."""
    if not _cluster_slot_sync_enabled():
        return
    key = (str(session_id or ""), str(branch_key or ""))
    with _SLOT_LOCK_OWNERS_LOCK:
        tracked = _SLOT_LOCK_OWNERS.pop(key, None)
    lock_owner = tracked or _lock_owner_for(op_id=op_id)
    try:
        get_state_backend_adapter().release(
            f"run_slot:{_cluster_slot_key(key)}",
            owner=lock_owner,
        )
    except Exception:
        _log.debug("cluster run slot lock release failed for %s", session_id, exc_info=True)


def publish_ws_observer(session_id: str, active: bool) -> None:
    """Record or clear this worker as an active WebSocket observer of *session_id*."""
    if not _cluster_slot_sync_enabled():
        return
    sid = str(session_id or "").strip()
    if not sid:
        return
    obs_key = f"{sid}::{cluster_worker_id()}"
    try:
        adapter = get_state_backend_adapter()
        if active:
            raw = json.dumps({"worker_id": cluster_worker_id(), "ts": time.time()}, separators=(",", ":")).encode("utf-8")
            adapter.set(_CLUSTER_WS_OBS_NS, obs_key, raw, ttl_s=60.0)
        else:
            adapter.delete(_CLUSTER_WS_OBS_NS, obs_key)
    except Exception:
        _log.debug("publish_ws_observer failed for %s", sid, exc_info=True)


def has_other_cluster_ws_observer(session_id: str) -> bool:
    """Return True when another cluster worker currently has an active WS observer for *session_id*."""
    if not _cluster_slot_sync_enabled():
        return False
    sid = str(session_id or "").strip()
    if not sid:
        return False
    own_key = f"{sid}::{cluster_worker_id()}"
    now_wall = time.time()
    try:
        adapter = get_state_backend_adapter()
        for key in adapter.list_prefix(_CLUSTER_WS_OBS_NS, f"{sid}::"):
            if key == own_key:
                continue
            raw = adapter.get(_CLUSTER_WS_OBS_NS, key)
            if not raw:
                continue
            try:
                rec = json.loads(raw.decode("utf-8"))
                if isinstance(rec, dict) and (now_wall - float(rec.get("ts") or 0.0)) <= 60.0:
                    return True
            except Exception:
                continue
    except Exception:
        _log.debug("has_other_cluster_ws_observer failed for %s", sid, exc_info=True)
    return False


def publish_cluster_follow_up(session_id: str, payload: dict[str, Any]) -> None:
    """Publish a follow-up answer or disconnect signal for a turn running on another worker."""
    if not _cluster_slot_sync_enabled():
        return
    sid = str(session_id or "").strip()
    if not sid:
        return
    try:
        stamped = dict(payload)
        stamped.setdefault("ts", time.time())
        raw = json.dumps(stamped, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        get_state_backend_adapter().set(_CLUSTER_FOLLOW_UP_NS, sid, raw, ttl_s=310.0)
    except Exception:
        _log.debug("publish_cluster_follow_up failed for %s", sid, exc_info=True)


def poll_cluster_follow_up(session_id: str, *, min_ts: float = 0.0) -> dict[str, Any] | None:
    """Atomically read and consume a follow-up answer/signal published by another worker."""
    if not _cluster_slot_sync_enabled():
        return None
    sid = str(session_id or "").strip()
    if not sid:
        return None
    try:
        adapter = get_state_backend_adapter()
        raw = adapter.get(_CLUSTER_FOLLOW_UP_NS, sid)
        if not raw:
            return None
        if not adapter.delete(_CLUSTER_FOLLOW_UP_NS, sid):
            return None
        doc = json.loads(raw.decode("utf-8"))
        if not isinstance(doc, dict):
            return None
        if min_ts > 0.0 and float(doc.get("ts") or 0.0) < min_ts:
            return None
        return doc
    except Exception:
        _log.debug("poll_cluster_follow_up failed for %s", sid, exc_info=True)
        return None


class ClusterRunSlots(dict):
    """In-process ``_run_slots`` dict that mirrors active slots to the state backend in multi-worker mode."""

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(key, value)
        if _cluster_slot_sync_enabled() and isinstance(key, tuple) and len(key) == 2 and isinstance(value, dict):
            norm_key = (str(key[0]), str(key[1]))
            lock_owner = _lock_owner_for(value)
            with _SLOT_LOCK_OWNERS_LOCK:
                _SLOT_LOCK_OWNERS[norm_key] = lock_owner
            _schedule_lease_heartbeat()
            _cluster_sync_pool().submit(_mirror_slot_put, norm_key, dict(value))

    def __delitem__(self, key: Any) -> None:
        val = self.get(key)
        super().__delitem__(key)
        if _cluster_slot_sync_enabled() and isinstance(key, tuple) and len(key) == 2:
            norm_key = (str(key[0]), str(key[1]))
            with _SLOT_LOCK_OWNERS_LOCK:
                tracked = _SLOT_LOCK_OWNERS.pop(norm_key, None)
            lock_owner = tracked or (_lock_owner_for(val) if isinstance(val, dict) else None)
            _cluster_sync_pool().submit(_mirror_slot_delete, norm_key, lock_owner=lock_owner)

    def pop(self, key: Any, *args: Any) -> Any:
        sentinel = object()
        had = key in self
        val = super().pop(key, sentinel)
        if val is sentinel:
            if args:
                return args[0]
            raise KeyError(key)
        if had and _cluster_slot_sync_enabled() and isinstance(key, tuple) and len(key) == 2:
            norm_key = (str(key[0]), str(key[1]))
            with _SLOT_LOCK_OWNERS_LOCK:
                tracked = _SLOT_LOCK_OWNERS.pop(norm_key, None)
            lock_owner = tracked or (_lock_owner_for(val) if isinstance(val, dict) else None)
            _cluster_sync_pool().submit(_mirror_slot_delete, norm_key, lock_owner=lock_owner)
        return val

    def clear(self) -> None:
        items = [(k, self.get(k)) for k in list(self.keys())] if _cluster_slot_sync_enabled() else []
        super().clear()
        for key, val in items:
            if isinstance(key, tuple) and len(key) == 2:
                norm_key = (str(key[0]), str(key[1]))
                with _SLOT_LOCK_OWNERS_LOCK:
                    tracked = _SLOT_LOCK_OWNERS.pop(norm_key, None)
                lock_owner = tracked or (_lock_owner_for(val) if isinstance(val, dict) else None)
                _cluster_sync_pool().submit(_mirror_slot_delete, norm_key, lock_owner=lock_owner)

    def sync_slot(self, key: Any) -> None:
        """Re-mirror an already-inserted slot dict after in-place field mutation."""
        if not (_cluster_slot_sync_enabled() and isinstance(key, tuple) and len(key) == 2):
            return
        val = self.get(key)
        if isinstance(val, dict):
            _cluster_sync_pool().submit(_mirror_slot_put, (str(key[0]), str(key[1])), dict(val))


def _shutdown_cluster_slots() -> None:
    global _SHUTTING_DOWN, _LEASE_TIMER, _CLUSTER_SYNC_POOL
    _SHUTTING_DOWN = True
    with _LEASE_TIMER_LOCK:
        if _LEASE_TIMER is not None:
            _LEASE_TIMER.cancel()
            _LEASE_TIMER = None
    with _SLOT_LOCK_OWNERS_LOCK:
        tracked = dict(_SLOT_LOCK_OWNERS)
        _SLOT_LOCK_OWNERS.clear()
    if _cluster_slot_sync_enabled():
        with contextlib.suppress(Exception):
            adapter = get_state_backend_adapter()
            wid = cluster_worker_id()
            for key in adapter.list_prefix(_CLUSTER_RUN_SLOTS_NS, ""):
                raw = adapter.get(_CLUSTER_RUN_SLOTS_NS, key)
                if not raw:
                    continue
                try:
                    cur = json.loads(raw.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    continue
                if isinstance(cur, dict) and cur.get("worker_id") == wid:
                    adapter.delete(_CLUSTER_RUN_SLOTS_NS, key)
                    owner = str(cur.get("lock_owner") or wid)
                    adapter.release(f"run_slot:{key}", owner=owner)
            for key, owner in tracked.items():
                adapter.release(f"run_slot:{_cluster_slot_key(key)}", owner=owner)
            for obs_key in adapter.list_prefix(_CLUSTER_WS_OBS_NS, ""):
                if obs_key.endswith(f"::{wid}"):
                    adapter.delete(_CLUSTER_WS_OBS_NS, obs_key)
    with _CLUSTER_SYNC_POOL_LOCK:
        pool = _CLUSTER_SYNC_POOL
        _CLUSTER_SYNC_POOL = None
    if pool is not None:
        pool.shutdown(wait=False)


atexit.register(_shutdown_cluster_slots)


def list_cluster_run_slots(*, include_local: bool = False) -> list[dict[str, Any]]:
    """Return active run slots mirrored across cluster workers."""
    if not _cluster_slot_sync_enabled():
        return []
    local_wid = cluster_worker_id()
    out: list[dict[str, Any]] = []
    try:
        adapter = get_state_backend_adapter()
        for key in adapter.list_prefix(_CLUSTER_RUN_SLOTS_NS, ""):
            raw = adapter.get(_CLUSTER_RUN_SLOTS_NS, key)
            if not raw:
                continue
            try:
                rec = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            if not include_local and rec.get("worker_id") == local_wid:
                continue
            out.append(rec)
    except Exception:
        _log.debug("list_cluster_run_slots failed", exc_info=True)
    return out


def get_remote_run_slot(session_id: str, branch_key: str = "") -> dict[str, Any] | None:
    """Return a remote worker's run slot for ``(session_id, branch_key)``, if active."""
    if not _cluster_slot_sync_enabled():
        return None
    try:
        raw = get_state_backend_adapter().get(
            _CLUSTER_RUN_SLOTS_NS,
            _cluster_slot_key((str(session_id), str(branch_key))),
        )
        if not raw:
            return None
        rec = json.loads(raw.decode("utf-8"))
        if not isinstance(rec, dict) or rec.get("worker_id") == cluster_worker_id():
            return None
        return rec
    except Exception:
        return None

SELECTED = ""

#: Operations that run in this process without an execution; each ends
#: through its own ``finally``, never as an abandoned reservation, and its
#: release sends a clear that names it.
EXECUTIONLESS_KINDS = frozenset({"compact", "rewind", "branch"})

#: Executionless operations every client is told about while they run.
#: A branch operation (a branch delete; a switch takes no slot) ends in a moment and is
#: not shown; its refusal still names it.
ANNOUNCED_KINDS = frozenset({"compact", "rewind"})

_KIND_TEXT = {
    "reply": ("a reply is being written", "正在写回复"),
    "compact": ("context is being compacted", "正在压缩上下文"),
    "retry": ("a retried turn is running", "重试的轮次正在运行"),
    "edit": ("an edited turn is running", "编辑后的轮次正在运行"),
    "rewind": ("a rewind is in progress", "正在回退"),
    "branch": ("a branch operation is in progress", "正在进行分支操作"),
    "function": ("a function is running", "函数正在运行"),
}

_cancel_events: dict[str, threading.Event] = {}
_cancel_events_lock = threading.Lock()


class SelectedSlots(MutableMapping):
    """``session_id`` -> the selected branch's slot, a view of the one table."""

    def __init__(self, table: dict) -> None:
        self._table = table

    def __getitem__(self, session_id: str) -> dict:
        return self._table[(session_id, SELECTED)]

    def __setitem__(self, session_id: str, value: dict) -> None:
        self._table[(session_id, SELECTED)] = value

    def __delitem__(self, session_id: str) -> None:
        del self._table[(session_id, SELECTED)]

    def __iter__(self) -> Iterator[str]:
        return iter([sid for (sid, branch) in list(self._table) if branch == SELECTED])

    def __len__(self) -> int:
        return sum(1 for (_sid, branch) in list(self._table) if branch == SELECTED)


class BranchSlots(MutableMapping):
    """``(session_id, branch_id)`` -> the slot of a branch that is not selected."""

    def __init__(self, table: dict) -> None:
        self._table = table

    @staticmethod
    def _check(key) -> tuple[str, str]:
        if not (isinstance(key, tuple) and len(key) == 2 and key[1] != SELECTED):
            raise KeyError(key)
        return key

    def __getitem__(self, key) -> dict:
        return self._table[self._check(key)]

    def __setitem__(self, key, value: dict) -> None:
        self._table[self._check(key)] = value

    def __delitem__(self, key) -> None:
        del self._table[self._check(key)]

    def __iter__(self) -> Iterator[tuple[str, str]]:
        return iter([key for key in list(self._table) if key[1] != SELECTED])

    def __len__(self) -> int:
        return sum(1 for key in list(self._table) if key[1] != SELECTED)


def operation_fields(kind: str = "reply", *, scope: str = "branch") -> dict[str, Any]:
    """The operation half of a new slot entry."""
    if kind not in OPERATION_KINDS:
        raise ValueError(f"unknown operation kind {kind!r}")
    op_id = "op_" + uuid.uuid4().hex
    with _cancel_events_lock:
        _cancel_events[op_id] = threading.Event()
    return {"op_id": op_id, "op_kind": kind, "op_version": 1, "op_scope": scope}


def cancel_event(op_id: str | None) -> threading.Event | None:
    """The event a Stop of operation ``op_id`` sets; the operation polls it."""
    if not op_id:
        return None
    with _cancel_events_lock:
        return _cancel_events.get(op_id)


def forget_operation(session_id: str, task: dict | None) -> None:
    """An operation's slot was released: drop its stop and its durable record."""
    op_id = (task or {}).get("op_id")
    if not op_id:
        return
    with _cancel_events_lock:
        _cancel_events.pop(op_id, None)
    if (task or {}).get("_recorded"):
        with contextlib.suppress(Exception):  # noqa: BLE001 - a stale record is swept at the next start
            from openprogram.state.store.session.operations import finish_operation
            finish_operation(session_id, op_id)


def holds_its_slot(task: dict) -> bool:
    """An executionless operation ends through its own ``finally``: its
    reservation is never taken for an abandoned one, however long it runs."""
    return task.get("op_kind") in EXECUTIONLESS_KINDS


def is_reply(task: dict | None) -> bool:
    return (task or {}).get("op_kind", "reply") in REPLY_KINDS


def kind_text(kind: str | None, *, zh: bool = False) -> str:
    english, chinese = _KIND_TEXT.get(kind or "reply", _KIND_TEXT["reply"])
    return chinese if zh else english


def busy_refusal(kind: str | None, *, branch_id: str | None = None,
                 op_id: str | None = None, other_branch: bool = False) -> dict[str, Any]:
    """The answer to an operation refused because a slot is taken; it names the kind."""
    kind = kind or "reply"
    where = "in this conversation" if other_branch else "on this branch"
    refusal: dict[str, Any] = {
        "code": "run_active",
        "kind": kind,
        "error": f"{kind_text(kind)[0].upper()}{kind_text(kind)[1:]} {where}; try again after it ends.",
    }
    if branch_id:
        refusal["branch_id"] = branch_id
    if op_id:
        refusal["op_id"] = op_id
    return refusal


def locked_refusal(waited: float | None = None, holder: str | None = None) -> dict[str, Any]:
    """The answer when the conversation's lock was not had in time.

    Nothing holds the slot: the conversation's files were being written
    (a long first load, a move, another process) past the store's wait.
    The request was not started and can be sent again; the client is
    not told a turn is running, because none may be."""
    refusal: dict[str, Any] = {
        "code": "conversation_locked",
        "kind": None,
        "retryable": True,
        "error": "This conversation's history is still being written; nothing was started. "
                 "Try again in a moment.",
    }
    if waited is not None:
        refusal["waited_seconds"] = round(waited, 1)
    if holder:
        refusal["holder"] = holder
    return refusal


def branch_running_refusal(blockers: list[dict]) -> dict[str, Any]:
    """A rewind that changes files, refused while another branch runs or waits.

    ``blocking`` carries what a client needs to stop that branch (its
    execution id and version) and then rewind again."""
    first = blockers[0]
    name = first.get("branch_name")
    waiting = first.get("reason_code") in {"wait_open", "system_access_required"}
    if first.get("selected"):
        label = "A turn on this branch"
        doing = "is waiting for an approval" if waiting else "is paused"
    else:
        label = f"Branch “{name}”" if name else "Another branch"
        doing = "is waiting for an approval" if waiting else "is running"
    return {
        "code": "branch_running",
        "kind": first.get("op_kind") or "reply",
        "error": f"{label} {doing}. Rewinding files now could undo its work; stop it, then rewind.",
        "blocking": first,
        "blocking_all": blockers,
    }


def repeat_refusal(task: dict) -> dict[str, Any]:
    """The answer to a send repeated while the send itself holds the slot.

    One send admits one execution: the repeat is not run, and it is not
    ``run_active`` either, which a client takes as "queue it and send again"."""
    refusal: dict[str, Any] = {
        "code": "request_admitted",
        "kind": task.get("op_kind") or "reply",
        "error": "This request is already running; it is not started twice.",
        "msg_id": task.get("msg_id"),
    }
    for key in ("op_id", "execution_id", "branch_id"):
        if task.get(key):
            refusal[key] = task[key]
    return refusal


def slot_with_key(session_id: str, key: str | None) -> dict | None:
    """The slot of this conversation held by the request keyed ``key``;
    caller holds the lock."""
    if not key:
        return None
    return next((task for _key, task in slot_items(session_id)
                 if task.get("op_key") == key), None)


def slot_items(session_id: str) -> list[tuple[str, dict]]:
    """Every slot of a conversation as ``(branch_key, entry)``; caller holds the lock."""
    from .. import server as state

    items: list[tuple[str, dict]] = []
    selected = state._running_tasks.get(session_id)
    if selected is not None:
        items.append((SELECTED, selected))
    items.extend((key[1], task) for key, task in list(state._branch_running_tasks.items())
                 if key[0] == session_id)
    return items


def conversation_wide_operation(session_id: str) -> dict | None:
    """The conversation-wide operation running in this process, if any; caller holds the lock."""
    return next((task for _key, task in slot_items(session_id)
                 if task.get("op_scope") == "conversation"), None)


def new_slot(owner: str, kind: str, *, scope: str = "branch",
             key: str | None = None) -> dict[str, Any]:
    """A slot entry; ``key`` is the request's own key (a send's
    ``client_request_id``, a rewind's or revert's idempotency key), so a
    repeat of the same request is recognised as that request."""
    now = time.time()
    return {
        "op_key": key or None,
        "msg_id": owner, "func_name": "_chat",
        "started_at": now, "last_event_at": now, "display_params": "",
        "loaded_func_ref": None, "stream_events": [],
        # Admission mints the canonical execution id. A provisional
        # reservation must not publish or derive one from msg_id.
        "execution_id": None, "_reserved": True,
        **operation_fields(kind, scope=scope),
    }
