"""Distributed cross-worker wait metadata mirror, command forwarding & <5ms event wakeup bridge."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Callable

from openprogram.state.backend_adapter import (
    distributed_coordination_enabled,
    get_state_backend_adapter,
)

_log = logging.getLogger(__name__)
_EXEC_WAITS_KV_NS = "exec_waits"
_EXEC_WAIT_ACK_KV_NS = "exec_wait_ack"
_EXEC_WAIT_SETTLED_CH = "exec_wait_settled"
_RECENT_SETTLED_MAX = 512
_RECENT_SETTLED_TTL_S = 30.0


class DistributedWaitBridge:
    """Thread-safe local wakeup events plus optional cluster KV/pubsub wait forwarding."""

    def __init__(self, *, adapter: Any = None, worker_id: str | None = None) -> None:
        self._adapter = adapter
        self.worker_id = worker_id or f"worker-{os.getpid()}-{secrets.token_hex(4)}"
        self._lock = threading.Lock()
        self._wait_events: dict[str, set[threading.Event]] = {}
        self._recently_settled: dict[str, float] = {}
        self._handler: Callable[[dict[str, Any]], dict[str, Any]] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._cmd_pool: ThreadPoolExecutor | None = None
        self._cmd_cursor = 0
        self._cmd_cursor_init = False
        self._settled_cursor = 0
        self._settled_cursor_init = False

    def _resolve_adapter(self) -> Any | None:
        if self._adapter is not None:
            return self._adapter
        if distributed_coordination_enabled():
            try:
                return get_state_backend_adapter()
            except Exception:
                _log.debug("distributed wait bridge adapter unavailable", exc_info=True)
        return None

    # ---- Fast local event wakeups (<5ms) -------------------------------

    def register_wait_event(self, wait_id: str) -> threading.Event:
        wid = str(wait_id or "").strip()
        ev = threading.Event()
        now = time.monotonic()
        with self._lock:
            settled_at = self._recently_settled.get(wid)
            if settled_at is not None and (now - settled_at) < _RECENT_SETTLED_TTL_S:
                ev.set()
            self._wait_events.setdefault(wid, set()).add(ev)
        return ev

    def unregister_wait_event(self, wait_id: str, ev: threading.Event) -> None:
        wid = str(wait_id or "").strip()
        with self._lock:
            bucket = self._wait_events.get(wid)
            if bucket is not None:
                bucket.discard(ev)
                if not bucket:
                    self._wait_events.pop(wid, None)

    def notify_wait_settled(self, wait_id: str) -> None:
        wid = str(wait_id or "").strip()
        if not wid:
            return
        now = time.monotonic()
        with self._lock:
            for k in [k for k, ts in self._recently_settled.items() if (now - ts) >= _RECENT_SETTLED_TTL_S]:
                self._recently_settled.pop(k, None)
            while len(self._recently_settled) >= _RECENT_SETTLED_MAX:
                oldest = next(iter(self._recently_settled))
                self._recently_settled.pop(oldest, None)
            self._recently_settled[wid] = now
            waiters = list(self._wait_events.get(wid, ()))
        for ev in waiters:
            ev.set()

    # ---- Cluster KV mirror ---------------------------------------------

    def publish_open_wait(
        self,
        wait: Any,
        *,
        session_id: str | None = None,
        workspace_id: str = "default",
    ) -> bool:
        adapter = self._resolve_adapter()
        if adapter is None or wait is None:
            return False
        wid = str(getattr(wait, "wait_id", "") or "").strip()
        if not wid:
            return False
        exp = float(getattr(wait, "expires_at", 0.0) or 0.0)
        now = time.time()
        ttl_s = max(5.0, min(86400.0, (exp - now) + 30.0)) if exp > now else 300.0
        req_raw = getattr(wait, "request", None)
        req_doc = dict(req_raw) if isinstance(req_raw, dict) else {}
        doc = {
            "wait_id": wid,
            "execution_id": str(getattr(wait, "execution_id", "") or ""),
            "session_id": str(session_id or req_doc.get("session_id") or "") or None,
            "workspace_id": str(workspace_id or req_doc.get("workspace_id") or ""),
            "kind": str(getattr(wait, "kind", "") or ""),
            "status": str(getattr(getattr(wait, "status", None), "value", getattr(wait, "status", "open")) or "open"),
            "claim_generation": int(getattr(wait, "claim_generation", 0) or 0),
            "expires_at": exp,
            "created_at": float(getattr(wait, "created_at", now) or now),
            "request": req_doc,
            "owner_worker_id": self.worker_id,
        }
        try:
            adapter.set(
                _EXEC_WAITS_KV_NS,
                wid,
                json.dumps(doc, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"),
                ttl_s=ttl_s,
            )
            return True
        except Exception:
            _log.debug("failed publishing open wait %s to cluster KV", wid, exc_info=True)
            return False

    def clear_wait(self, wait_id: str) -> None:
        wid = str(wait_id or "").strip()
        if not wid:
            return
        self.notify_wait_settled(wid)
        adapter = self._resolve_adapter()
        if adapter is not None:
            with contextlib.suppress(Exception):
                adapter.delete(_EXEC_WAITS_KV_NS, wid)
            with contextlib.suppress(Exception):
                adapter.publish(_EXEC_WAIT_SETTLED_CH, wid)

    def get_cluster_wait(self, wait_id: str) -> dict[str, Any] | None:
        adapter = self._resolve_adapter()
        if adapter is None:
            return None
        wid = str(wait_id or "").strip()
        if not wid:
            return None
        raw = adapter.get(_EXEC_WAITS_KV_NS, wid)
        if raw is None:
            return None
        try:
            doc = json.loads(bytes(raw).decode("utf-8")) if isinstance(raw, (bytes, bytearray)) else raw
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(doc, dict):
            return None
        exp = float(doc.get("expires_at") or 0.0)
        if 0.0 < exp <= time.time():
            with contextlib.suppress(Exception):
                adapter.delete(_EXEC_WAITS_KV_NS, wid)
            return None
        return doc

    def list_cluster_open_waits(
        self,
        *,
        session_id: str | None = None,
        execution_id: str | None = None,
    ) -> list[dict[str, Any]]:
        adapter = self._resolve_adapter()
        if adapter is None:
            return []
        try:
            keys = adapter.list_prefix(_EXEC_WAITS_KV_NS, "")
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        now = time.time()
        for key in keys:
            raw = adapter.get(_EXEC_WAITS_KV_NS, key)
            if raw is None:
                continue
            try:
                doc = json.loads(bytes(raw).decode("utf-8")) if isinstance(raw, (bytes, bytearray)) else raw
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(doc, dict):
                continue
            exp = float(doc.get("expires_at") or 0.0)
            if 0.0 < exp <= now:
                continue
            if session_id is not None and str(doc.get("session_id") or "") != session_id:
                continue
            if execution_id is not None and str(doc.get("execution_id") or "") != execution_id:
                continue
            out.append(doc)
        out.sort(key=lambda item: float(item.get("created_at") or 0.0), reverse=True)
        return out

    # ---- Cross-worker command forwarding & ACK --------------------------

    def set_command_handler(self, handler: Callable[[dict[str, Any]], dict[str, Any]] | None) -> None:
        with self._lock:
            self._handler = handler
        if handler is not None and self._resolve_adapter() is not None:
            self.start()
        elif handler is None:
            self.stop()

    def _cmd_channel(self, worker_id: str | None = None) -> str:
        return f"exec_wait_cmd:{worker_id or self.worker_id}"

    def _execute_command(self, adapter: Any, handler: Callable[[dict[str, Any]], dict[str, Any]], cmd: dict[str, Any]) -> None:
        cmd_id = str(cmd.get("cmd_id") or "").strip()
        ack: dict[str, Any]
        try:
            res = handler(cmd)
            ack = {"ok": True, "result": res}
        except PermissionError as exc:
            ack = {"ok": False, "status_code": 403, "error": str(exc) or "forbidden"}
        except LookupError as exc:
            ack = {"ok": False, "status_code": 404, "error": str(exc) or "not_found"}
        except ValueError as exc:
            ack = {"ok": False, "status_code": 400, "error": str(exc) or "invalid_request"}
        except Exception as exc:
            ack = {"ok": False, "status_code": 409, "error": str(exc) or "conflict"}
        if cmd_id:
            with contextlib.suppress(Exception):
                adapter.set(
                    _EXEC_WAIT_ACK_KV_NS,
                    cmd_id,
                    json.dumps(ack, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8"),
                    ttl_s=60.0,
                )

    def poll_once(self, *, limit: int = 50) -> int:
        adapter = self._resolve_adapter()
        if adapter is None:
            return 0
        # 1) Drain cluster-wide settled wakeups for <5ms wakeup even on shared-DB direct resolution.
        settled_processed = 0
        with contextlib.suppress(Exception):
            settled_rows = adapter.replay_since(_EXEC_WAIT_SETTLED_CH, self._settled_cursor, limit=limit * 2)
            for sseq, raw_wid in settled_rows:
                with self._lock:
                    if int(sseq) > self._settled_cursor:
                        self._settled_cursor = int(sseq)
                wid = str(raw_wid or "").strip()
                if wid:
                    self.notify_wait_settled(wid)
                    settled_processed += 1

        # 2) Dispatch forwarded wait resolution commands without head-of-line blocking _poll_loop.
        with self._lock:
            handler = self._handler
            pool = self._cmd_pool
        if handler is None:
            return settled_processed
        rows = adapter.replay_since(self._cmd_channel(), self._cmd_cursor, limit=limit)
        processed = 0
        for seq, raw in rows:
            with self._lock:
                if int(seq) > self._cmd_cursor:
                    self._cmd_cursor = int(seq)
            try:
                cmd = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(cmd, dict):
                continue
            if pool is not None:
                try:
                    pool.submit(self._execute_command, adapter, handler, cmd)
                except RuntimeError:
                    self._execute_command(adapter, handler, cmd)
            else:
                self._execute_command(adapter, handler, cmd)
            processed += 1
        return processed + settled_processed

    def _poll_loop(self) -> None:
        while not self._stop.wait(timeout=0.05):
            try:
                self.poll_once()
            except Exception:
                _log.debug("distributed wait bridge poll error", exc_info=True)

    def start(self) -> None:
        adapter = self._resolve_adapter()
        if adapter is None:
            return
        with self._lock:
            if not self._cmd_cursor_init:
                head_fn = getattr(adapter, "head_seq", None)
                if callable(head_fn):
                    with contextlib.suppress(Exception):
                        self._cmd_cursor = max(0, int(head_fn(self._cmd_channel())))
                self._cmd_cursor_init = True
            if not self._settled_cursor_init:
                head_fn = getattr(adapter, "head_seq", None)
                if callable(head_fn):
                    with contextlib.suppress(Exception):
                        self._settled_cursor = max(0, int(head_fn(_EXEC_WAIT_SETTLED_CH)))
                self._settled_cursor_init = True
            if self._cmd_pool is None:
                self._cmd_pool = ThreadPoolExecutor(
                    max_workers=4,
                    thread_name_prefix=f"op-wait-exec:{self.worker_id[:12]}",
                )
            self._stop.clear()
            if self._thread is not None and self._thread.is_alive():
                return
            t = threading.Thread(
                target=self._poll_loop,
                daemon=True,
                name=f"op-wait-bridge:{self.worker_id}",
            )
            t.start()
            self._thread = t

    def stop(self, *, timeout_s: float = 1.0) -> None:
        with self._lock:
            self._stop.set()
            t = self._thread
            self._thread = None
            pool = self._cmd_pool
            self._cmd_pool = None
        if t is not None and t.is_alive():
            t.join(timeout=max(0.1, float(timeout_s)))
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=False)

    def forward_wait_resolution(
        self,
        wait_id: str,
        *,
        action: str,
        payload: dict[str, Any],
        actor: dict[str, Any] | None,
        bound_session: str | None = None,
        timeout_s: float = 5.0,
    ) -> dict[str, Any]:
        adapter = self._resolve_adapter()
        if adapter is None:
            raise LookupError(f"wait not found: {wait_id}")
        meta = self.get_cluster_wait(wait_id)
        if meta is None:
            raise LookupError(f"wait not found: {wait_id}")
        owner_worker = str(meta.get("owner_worker_id") or "").strip()
        if not owner_worker or owner_worker == self.worker_id:
            raise LookupError(f"wait not found on remote worker: {wait_id}")
        cmd_id = f"wcmd_{secrets.token_hex(8)}"
        envelope = {
            "cmd_id": cmd_id,
            "action": str(action),
            "wait_id": str(wait_id),
            "payload": dict(payload),
            "actor": dict(actor) if isinstance(actor, dict) else {},
            "bound_session": bound_session,
        }
        adapter.publish(
            self._cmd_channel(owner_worker),
            json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), default=str),
        )
        deadline = time.monotonic() + max(0.5, float(timeout_s))
        while time.monotonic() < deadline:
            raw = adapter.get(_EXEC_WAIT_ACK_KV_NS, cmd_id)
            if raw is not None:
                with contextlib.suppress(Exception):
                    adapter.delete(_EXEC_WAIT_ACK_KV_NS, cmd_id)
                try:
                    ack = json.loads(bytes(raw).decode("utf-8")) if isinstance(raw, (bytes, bytearray)) else raw
                except (ValueError, UnicodeDecodeError):
                    ack = {}
                if isinstance(ack, dict):
                    if ack.get("ok"):
                        return dict(ack.get("result") or {})
                    code = int(ack.get("status_code") or 409)
                    err_msg = str(ack.get("error") or "remote wait resolution failed")
                    if code == 403:
                        raise PermissionError(err_msg)
                    if code == 404:
                        raise LookupError(err_msg)
                    raise ValueError(err_msg)
            time.sleep(0.02)
        raise ConnectionError(f"owning worker {owner_worker!r} timed out resolving wait {wait_id}")


_LOCK = threading.Lock()
_DEFAULT_BRIDGE: DistributedWaitBridge | None = None


def get_distributed_wait_bridge() -> DistributedWaitBridge:
    global _DEFAULT_BRIDGE
    with _LOCK:
        if _DEFAULT_BRIDGE is None:
            _DEFAULT_BRIDGE = DistributedWaitBridge()
        return _DEFAULT_BRIDGE


def reset_distributed_wait_bridge() -> None:
    global _DEFAULT_BRIDGE
    with _LOCK:
        old = _DEFAULT_BRIDGE
        _DEFAULT_BRIDGE = None
    if old is not None:
        old.stop(timeout_s=0.5)


__all__ = [
    "DistributedWaitBridge",
    "get_distributed_wait_bridge",
    "reset_distributed_wait_bridge",
]
