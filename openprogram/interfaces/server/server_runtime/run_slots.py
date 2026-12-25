"""Claims shared between workers, and the refusals that name who has a branch.

Who has a branch is decided in ``runtime/execution/branch_holder.py``: at most
one foreground operation (``reply``, ``compact``, ``retry``, ``edit``,
``rewind``, ``branch``, ``function``) at a time. Branches never block each
other. The one exception is an operation whose scope is ``conversation``: a
rewind that changes files on disk. It is refused while any other branch runs
or waits on an approval, and while it runs no branch is given out.

With several workers each one mirrors its claims to the state backend, under a
lease that it renews while the claim is held.

A request that carries a key and finds its own key on the claim in the way is
a repeat of that operation, not a second one. A rewind, revert or reapply
repeated with its idempotency key waits for the holder to end, then goes
through the store, which returns the holder's recorded outcome. A send or
function run repeated with its ``client_request_id`` is answered
``request_admitted``: one send admits one execution. Anything else is refused.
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
from typing import Any

from openprogram.host._platform.language import Both
from openprogram.state.backend_adapter import (
    distributed_coordination_enabled,
    get_state_backend_adapter,
)
from openprogram.runtime.execution.branch_holder import Claim
from openprogram.state.store.session.operations import REPLY_KINDS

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


def _slot_key(claim: Claim) -> tuple[str, str]:
    return claim.session_id, claim.branch_id


def _lock_owner_for(claim: Claim) -> str:
    return f"{cluster_worker_id()}:{claim.op_id}"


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


def _mirror_slot_put(key: tuple[str, str], claim: Claim) -> None:
    try:
        payload = {
            "session_id": claim.session_id,
            "branch_id": claim.branch_id or None,
            "op_id": claim.op_id,
            "op_kind": claim.kind,
            "op_version": claim.version,
            "op_scope": claim.scope,
            "execution_id": claim.execution_id,
            "func_name": claim.label,
            "msg_id": claim.owner,
            "started_at": claim.started_at,
            "updated_at": time.time(),
            "worker_id": cluster_worker_id(),
            "lock_owner": _lock_owner_for(claim),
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


def acquire_claim(claim: Claim) -> bool:
    """Take the lease of the claim's branch and mirror the claim; ``False`` when another worker has it."""
    if not _cluster_slot_sync_enabled():
        return True
    key = _slot_key(claim)
    lock_owner = _lock_owner_for(claim)
    try:
        if not get_state_backend_adapter().acquire(
                f"run_slot:{_cluster_slot_key(key)}", owner=lock_owner, ttl_s=_CLUSTER_RUN_SLOTS_TTL_S):
            return False
    except Exception:
        _log.debug("cluster run slot lock acquire failed for %s", claim.session_id, exc_info=True)
        return True
    with _SLOT_LOCK_OWNERS_LOCK:
        _SLOT_LOCK_OWNERS[key] = lock_owner
    _schedule_lease_heartbeat()
    _cluster_sync_pool().submit(_mirror_slot_put, key, claim)
    return True


def move_claim(claim: Claim, left: str | None) -> None:
    """Mirror a claim that got its turn, on the branch that turn writes on."""
    if not _cluster_slot_sync_enabled():
        return
    acquire_claim(claim)
    if left is not None and left != claim.branch_id:
        _drop_slot((claim.session_id, left), claim)


def drop_claim(claim: Claim) -> None:
    if _cluster_slot_sync_enabled():
        _drop_slot(_slot_key(claim), claim)


def _drop_slot(key: tuple[str, str], claim: Claim) -> None:
    lock_owner = _lock_owner_for(claim)
    with _SLOT_LOCK_OWNERS_LOCK:
        if _SLOT_LOCK_OWNERS.get(key) == lock_owner:
            del _SLOT_LOCK_OWNERS[key]
    _cluster_sync_pool().submit(_mirror_slot_delete, key, lock_owner=lock_owner)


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


def claims_elsewhere(session_id: str | None = None) -> list[Claim]:
    """The claims of the other workers."""
    if not _cluster_slot_sync_enabled():
        return []
    local_wid = cluster_worker_id()
    out: list[Claim] = []
    try:
        adapter = get_state_backend_adapter()
        for key in adapter.list_prefix(_CLUSTER_RUN_SLOTS_NS, f"{session_id}::" if session_id else ""):
            raw = adapter.get(_CLUSTER_RUN_SLOTS_NS, key)
            if not raw:
                continue
            try:
                rec = json.loads(raw.decode("utf-8"))
                if not isinstance(rec, dict) or rec.get("worker_id") == local_wid:
                    continue
                out.append(Claim(
                    rec["session_id"], rec.get("branch_id") or "", owner=rec.get("msg_id") or "",
                    kind=rec.get("op_kind") or "reply", scope=rec.get("op_scope") or "branch",
                    label=rec.get("func_name") or "_chat", execution_id=rec.get("execution_id"),
                    op_id=rec.get("op_id") or "", version=rec.get("op_version") or 1,
                    started_at=rec.get("started_at") or 0.0, worker_id=rec.get("worker_id") or "another worker"))
            except Exception:
                continue
    except Exception:
        _log.debug("cluster run slots not listed", exc_info=True)
    return out


#: Operations without an execution that every client is told about while they
#: run. A branch operation (a branch delete; a switch takes no branch) ends in
#: a moment and is not shown; its refusal still names it.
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

def is_reply(task: dict | None) -> bool:
    return (task or {}).get("op_kind", "reply") in REPLY_KINDS


def kind_text(kind: str | None, *, zh: bool = False) -> str:
    english, chinese = _KIND_TEXT.get(kind or "reply", _KIND_TEXT["reply"])
    return chinese if zh else english


def busy_refusal(kind: str | None, *, branch_id: str | None = None,
                 op_id: str | None = None, other_branch: bool = False) -> dict[str, Any]:
    """The answer to an operation refused because the branch is taken; it names the kind."""
    kind = kind or "reply"
    where, where_zh = ("in this conversation", "这个对话") if other_branch else ("on this branch", "这个分支")
    refusal: dict[str, Any] = {
        "code": "run_active",
        "kind": kind,
        "error": Both(f"{kind_text(kind)[0].upper()}{kind_text(kind)[1:]} {where}; try again after it ends.",
                      f"{where_zh}{kind_text(kind, zh=True)}，请在结束后重试。"),
    }
    if branch_id:
        refusal["branch_id"] = branch_id
    if op_id:
        refusal["op_id"] = op_id
    return refusal


def locked_refusal(waited: float | None = None, holder: str | None = None) -> dict[str, Any]:
    """The answer when the conversation's lock was not had in time.

    Nobody was found to have the branch: the conversation's files were being written
    (a long first load, a move, another process) past the store's wait.
    The request was not started and can be sent again; the client is
    not told a turn is running, because none may be."""
    refusal: dict[str, Any] = {
        "code": "conversation_locked",
        "kind": None,
        "retryable": True,
        "error": Both("This conversation's history is still being written; nothing was started. "
                      "Try again in a moment.", "这个对话的历史仍在写入，没有开始任何操作。请稍后重试。"),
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
        label, label_zh = "A turn on this branch", "这个分支上的一轮"
        doing, doing_zh = ("is waiting for an approval", "正在等待审批") if waiting else ("is paused", "已暂停")
    else:
        label, label_zh = (f"Branch “{name}”", f"分支“{name}”") if name else ("Another branch", "另一个分支")
        doing, doing_zh = ("is waiting for an approval", "正在等待审批") if waiting else ("is running", "正在运行")
    return {
        "code": "branch_running",
        "kind": first.get("op_kind") or "reply",
        "error": Both(f"{label} {doing}. Rewinding files now could undo its work; stop it, then rewind.",
                      f"{label_zh}{doing_zh}。现在回退文件可能会撤销它的工作；请先停止它，再回退。"),
        "blocking": first,
        "blocking_all": blockers,
    }


def repeat_refusal(claim: Claim) -> dict[str, Any]:
    """The answer to a request repeated while the request itself has the branch.

    One send admits one execution: the repeat is not run, and it is not
    ``run_active`` either, which a client takes as "queue it and send again"."""
    refusal: dict[str, Any] = {
        "code": "request_admitted",
        "kind": claim.kind,
        "error": Both("This request is already running; it is not started twice.", "这次请求已在运行，不会再次开始。"),
        "msg_id": claim.owner,
        "op_id": claim.op_id,
    }
    if claim.execution_id:
        refusal["execution_id"] = claim.execution_id
    if claim.branch_id:
        refusal["branch_id"] = claim.branch_id
    return refusal
