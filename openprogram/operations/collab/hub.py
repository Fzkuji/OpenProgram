"""Distributed multi-user collaboration multiplexer: presence, fencing steering & approval quorums."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import secrets
import threading
import time
from typing import Any, Callable

from openprogram.runtime.permissions.approvals.quorum import (
    QuorumApprovalEvaluator,
    get_quorum_approval_evaluator,
)
from openprogram.state.audit_chain import get_audit_chain_store
from openprogram.state.backend_adapter import get_state_backend_adapter
from openprogram.state.safeguards import dlp as _dlp
from openprogram.state.secrets.removal import SECRET_PATTERNS, remove_secrets
from openprogram.state.session_collab import (
    STEER_ELIGIBLE_ROLES,
    SessionCollabStore,
    get_session_collab_store,
)

_log = logging.getLogger(__name__)
_LOCK = threading.Lock()
_DEFAULT_COLLAB_HUB: DistributedCollabHub | None = None
_MAX_SUBS_PER_SESSION = 64


def _scrub_comment_text(body: str, *, workspace_id: str = "default") -> str:
    clean = remove_secrets(str(body or ""))
    try:
        if getattr(_dlp, "_DEFAULT_DLP_ENGINE", None) is not None:
            res = _dlp.get_dlp_engine().inspect_text(
                clean,
                direction="output",
                tool_name="collab_hub",
                workspace_id=workspace_id,
                record_audit=False,
            )
            if res.sanitized_text:
                clean = res.sanitized_text
    except Exception as exc:
        _log.debug("dlp comment scrub fallback: %s", exc)
    for pat in SECRET_PATTERNS:
        clean = pat.sub("[REDACTED]", clean)
    return clean


class DistributedCollabHub:
    """HA-backed multiplayer session hub replacing single-process presence/lease state."""

    def __init__(
        self,
        *,
        store: SessionCollabStore | None = None,
        quorum: QuorumApprovalEvaluator | None = None,
        backend_adapter: Any = None,
        worker_id: str | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._quorum = quorum
        self._adapter = backend_adapter
        self.worker_id = str(worker_id or f"worker-{os.getpid()}-{secrets.token_hex(4)}").strip()
        self._clock = clock
        self._lock = threading.RLock()
        self._subs: dict[str, dict[str, tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]]]] = {}

    def _st(self) -> SessionCollabStore:
        if self._store is None:
            self._store = get_session_collab_store()
        return self._store

    def _qm(self) -> QuorumApprovalEvaluator:
        if self._quorum is None:
            self._quorum = get_quorum_approval_evaluator()
        return self._quorum

    def _pub(self) -> Any:
        if self._adapter is not None:
            return self._adapter
        return get_state_backend_adapter()

    def subscribe(self, session_id: str) -> tuple[str, asyncio.Queue[dict[str, Any]]]:
        sid = str(session_id or "").strip()
        sub_id = secrets.token_hex(8)
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        evicted: tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]] | None = None
        with self._lock:
            bucket = self._subs.setdefault(sid, {})
            if len(bucket) >= _MAX_SUBS_PER_SESSION:
                oldest = next(iter(bucket))
                evicted = bucket.pop(oldest, None)
            bucket[sub_id] = (loop, q)
        if evicted is not None:
            ev_loop, ev_q = evicted
            ev_msg = {"type": "collab.evicted", "reason": "max_subscribers_exceeded"}
            if ev_loop is not None and not ev_loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    ev_loop.call_soon_threadsafe(lambda target_q=ev_q, item=ev_msg: target_q.put_nowait(item) if not target_q.full() else None)
            else:
                with contextlib.suppress(asyncio.QueueFull):
                    ev_q.put_nowait(ev_msg)
        return sub_id, q

    def unsubscribe(self, session_id: str, sub_id: str) -> None:
        sid = str(session_id or "").strip()
        with self._lock:
            bucket = self._subs.get(sid)
            if bucket is not None:
                bucket.pop(sub_id, None)
                if not bucket:
                    self._subs.pop(sid, None)

    def publish_event(self, session_id: str, event: dict[str, Any]) -> int:
        """Persist event to HA PubSub replay channel and push to local WebSocket subscribers."""
        sid = str(session_id or "").strip()
        payload = {"session_id": sid, "worker_id": self.worker_id, "ts": self._clock(), **dict(event)}
        seq = 0
        try:
            seq = int(
                self._pub().publish(
                    f"collab:{sid}",
                    json.dumps(payload, separators=(",", ":"), sort_keys=True),
                )
            )
            payload["seq"] = seq
        except Exception as exc:
            _log.debug("collab pubsub publish failed for %s: %s", sid, exc)

        with self._lock:
            subs = list(self._subs.get(sid, {}).values())
        for loop, q in subs:
            try:
                if loop is not None and not loop.is_closed():
                    def _push(target_q=q, item=payload) -> None:
                        if target_q.full():
                            with contextlib.suppress(asyncio.QueueEmpty):
                                target_q.get_nowait()
                        with contextlib.suppress(asyncio.QueueFull):
                            target_q.put_nowait(item)

                    loop.call_soon_threadsafe(_push)
                else:
                    if q.full():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            q.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        q.put_nowait(payload)
            except Exception as exc:
                _log.debug("collab local dispatch failed: %s", exc)
        return seq

    def current_seq(self, session_id: str) -> int:
        """Return latest PubSub sequence number for *session_id*."""
        sid = str(session_id or "").strip()
        try:
            return int(self._pub().head_seq(f"collab:{sid}"))
        except Exception:
            return 0

    def replay_events(self, session_id: str, *, after_seq: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        rows = self._pub().replay_since(f"collab:{sid}", int(after_seq), limit=limit)
        out: list[dict[str, Any]] = []
        for seq, raw in rows:
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    obj.setdefault("seq", seq)
                    out.append(obj)
            except Exception as exc:
                _log.debug("malformed collab replay event skipped: %s", exc)
        return out

    def poll_remote_events(
        self,
        session_id: str,
        *,
        after_seq: int = 0,
        limit: int = 200,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Fetch HA pubsub collab events published by remote workers after *after_seq*."""
        events = self.replay_events(session_id, after_seq=after_seq, limit=limit)
        max_seq = int(after_seq)
        remote: list[dict[str, Any]] = []
        for ev in events:
            seq = int(ev.get("seq") or 0)
            if seq > max_seq:
                max_seq = seq
            if str(ev.get("worker_id") or "") == self.worker_id:
                continue
            remote.append(ev)
        return max_seq, remote

    def update_presence(
        self,
        session_id: str,
        *,
        principal_id: str,
        node_id: str = "local",
        display_name: str = "",
        active_surface: str = "chat",
        active_file: str | None = None,
        cursor_line: int | None = None,
        follow_principal_id: str | None = None,
    ) -> list[dict[str, Any]]:
        entries = self._st().upsert_presence(
            session_id,
            principal_id=principal_id,
            node_id=node_id,
            display_name=display_name,
            active_surface=active_surface,
            active_file=active_file,
            cursor_line=cursor_line,
            follow_principal_id=follow_principal_id,
            now=self._clock(),
        )
        self.publish_event(
            session_id,
            {"type": "collab.presence", "presence": entries},
        )
        return entries

    def remove_presence(self, session_id: str, *, principal_id: str, node_id: str | None = None) -> int:
        count = self._st().remove_presence(session_id, principal_id=principal_id, node_id=node_id)
        if count:
            entries = self._st().list_presence(session_id, now=self._clock())
            self.publish_event(session_id, {"type": "collab.presence", "presence": entries})
        return count

    def acquire_steering(
        self,
        session_id: str,
        *,
        principal_id: str,
        node_id: str = "local",
        workspace_id: str = "default",
        ttl_s: float = 60.0,
        force: bool = False,
        is_owner: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        st = self._st()
        if not is_owner:
            collab = st.get_collaborator(session_id, principal_id, now=self._clock())
            if collab is None or collab["role"] not in STEER_ELIGIBLE_ROLES:
                raise PermissionError("collaborator role cannot acquire steering lease")
            if force and collab["role"] != "owner":
                raise PermissionError("only owner may force-steal steering lease")

        acquired, lease = st.acquire_steering_lease(
            session_id,
            principal_id=principal_id,
            node_id=node_id,
            workspace_id=workspace_id,
            ttl_s=ttl_s,
            force=force,
            now=self._clock(),
        )
        if acquired:
            with contextlib.suppress(Exception):
                get_audit_chain_store().append(
                    category="collab",
                    action="steering.acquire",
                    outcome="success",
                    actor_principal=principal_id,
                    workspace_id=workspace_id,
                    resource=session_id,
                    metadata={"fencing_token": lease["fencing_token"], "node_id": node_id, "force": force},
                )
            self.publish_event(session_id, {"type": "collab.steering", "steering": lease})
        return acquired, lease

    def release_steering(
        self,
        session_id: str,
        *,
        principal_id: str,
        fencing_token: int | None = None,
        force: bool = False,
        workspace_id: str = "default",
    ) -> dict[str, Any] | None:
        lease = self._st().release_steering_lease(
            session_id,
            principal_id=principal_id,
            fencing_token=fencing_token,
            force=force,
            workspace_id=workspace_id,
            now=self._clock(),
        )
        if lease is not None:
            with contextlib.suppress(Exception):
                get_audit_chain_store().append(
                    category="collab",
                    action="steering.release",
                    outcome="success",
                    actor_principal=principal_id,
                    workspace_id=workspace_id,
                    resource=session_id,
                    metadata={"fencing_token": lease["fencing_token"]},
                )
            self.publish_event(session_id, {"type": "collab.steering", "steering": lease})
        return lease

    def handoff_steering(
        self,
        session_id: str,
        *,
        from_principal_id: str,
        to_principal_id: str,
        to_node_id: str = "local",
        workspace_id: str = "default",
        ttl_s: float = 60.0,
        force: bool = False,
        to_is_owner: bool = False,
        allow_non_member: bool = False,
    ) -> dict[str, Any]:
        st = self._st()
        if not to_is_owner:
            collab = st.get_collaborator(session_id, to_principal_id, now=self._clock())
            if collab is None:
                if not allow_non_member:
                    raise PermissionError("target principal is not a session collaborator")
            elif collab["role"] not in STEER_ELIGIBLE_ROLES:
                raise PermissionError("target collaborator role cannot hold steering lease")
        lease = st.handoff_steering_lease(
            session_id,
            from_principal_id=from_principal_id,
            to_principal_id=to_principal_id,
            to_node_id=to_node_id,
            workspace_id=workspace_id,
            ttl_s=ttl_s,
            force=force,
            now=self._clock(),
        )
        with contextlib.suppress(Exception):
            get_audit_chain_store().append(
                category="collab",
                action="steering.handoff",
                outcome="success",
                actor_principal=from_principal_id,
                workspace_id=workspace_id,
                resource=session_id,
                metadata={"to_principal_id": to_principal_id, "fencing_token": lease["fencing_token"]},
            )
        self.publish_event(session_id, {"type": "collab.steering", "steering": lease})
        return lease

    def add_comment(
        self,
        session_id: str,
        *,
        author_principal: str,
        file_path: str,
        line_number: int = 1,
        body: str,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        clean_body = _scrub_comment_text(body, workspace_id=workspace_id)
        comment = self._st().add_diff_comment(
            session_id,
            author_principal=author_principal,
            file_path=file_path,
            line_number=line_number,
            body=clean_body,
            workspace_id=workspace_id,
            now=self._clock(),
        )
        self.publish_event(session_id, {"type": "collab.comment", "comment": comment})
        return comment

    def open_quorum(self, **kwargs: Any) -> dict[str, Any]:
        rec = self._qm().open_quorum(**kwargs)
        sid = rec.get("session_id")
        if isinstance(sid, str) and sid:
            self.publish_event(sid, {"type": "collab.quorum", "quorum": rec})
        return rec

    def vote_quorum(
        self,
        approval_id: str,
        *,
        principal_id: str,
        decision: str,
        role: str | None = None,
        comment: str = "",
        workspace_id: str | None = None,
        wait_store: Any = None,
    ) -> dict[str, Any]:
        res = self._qm().vote(
            approval_id,
            principal_id=principal_id,
            decision=decision,
            role=role,
            comment=comment,
            workspace_id=workspace_id,
            wait_store=wait_store,
        )
        q = res["quorum"]
        sid = q.get("session_id")
        if isinstance(sid, str) and sid:
            self.publish_event(sid, {"type": "collab.quorum", "quorum": q})
        return res


def get_collab_hub() -> DistributedCollabHub:
    global _DEFAULT_COLLAB_HUB
    with _LOCK:
        if _DEFAULT_COLLAB_HUB is None:
            _DEFAULT_COLLAB_HUB = DistributedCollabHub()
        return _DEFAULT_COLLAB_HUB


def reset_collab_hub() -> None:
    global _DEFAULT_COLLAB_HUB
    with _LOCK:
        _DEFAULT_COLLAB_HUB = None


__all__ = [
    "DistributedCollabHub",
    "get_collab_hub",
    "reset_collab_hub",
]
