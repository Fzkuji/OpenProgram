"""Bounded WS/SSE broadcast sequence replay buffer and SSE framing helpers."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import json
import logging
import queue
import threading
import time
from typing import Any, Callable, Collection
import uuid

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class ReplayEntry:
    """One sequence-numbered broadcast frame held in the ring buffer."""

    seq: int
    payload: str
    session_id: str | None
    principal_id: str | None
    recorded_at: float
    size_bytes: int
    workspace_id: str | None = None


@dataclass(frozen=True)
class ReplaySlice:
    """Ordered slice returned by :meth:`FrameReplayBuffer.replay_since`."""

    entries: tuple[ReplayEntry, ...]
    oldest_seq: int
    latest_seq: int
    truncated: bool


def extract_session_id(payload: str | dict | None) -> str | None:
    """Best-effort extraction of ``session_id`` from a JSON frame string or parsed dict."""
    if payload is None:
        return None
    if isinstance(payload, dict):
        frame = payload
    else:
        if not payload or "session_id" not in payload:
            return None
        try:
            frame = json.loads(payload)
        except (TypeError, ValueError):
            return None
        if not isinstance(frame, dict):
            return None
    sid = frame.get("session_id")
    if isinstance(sid, str) and sid:
        return sid
    data = frame.get("data")
    if isinstance(data, dict):
        sid = data.get("session_id")
        if isinstance(sid, str) and sid:
            return sid
        execution = data.get("execution")
        if isinstance(execution, dict):
            sid = execution.get("session_id")
            if isinstance(sid, str) and sid:
                return sid
    execution = frame.get("execution")
    if isinstance(execution, dict):
        sid = execution.get("session_id")
        if isinstance(sid, str) and sid:
            return sid
    return None


def extract_workspace_id(payload: str | dict | None) -> str | None:
    """Best-effort extraction of ``workspace_id`` from a JSON frame string or parsed dict."""
    if payload is None:
        return None
    if isinstance(payload, dict):
        frame = payload
    else:
        if not payload or "workspace_id" not in payload:
            return None
        try:
            frame = json.loads(payload)
        except (TypeError, ValueError):
            return None
        if not isinstance(frame, dict):
            return None
    ws_id = frame.get("workspace_id")
    if isinstance(ws_id, str) and ws_id:
        return ws_id
    data = frame.get("data")
    if isinstance(data, dict):
        ws_id = data.get("workspace_id")
        if isinstance(ws_id, str) and ws_id:
            return ws_id
    return None


_UNSET_SESSION: Any = object()


@dataclass(eq=False)
class _ReplaySubscriber:
    loop: asyncio.AbstractEventLoop
    queue: asyncio.Queue[ReplayEntry]
    session_ids: frozenset[str] | None
    principal_id: str | None
    include_all_principals: bool
    workspace_id: str | None = None

    def matches(self, entry: ReplayEntry) -> bool:
        if self.workspace_id is not None:
            if entry.workspace_id != self.workspace_id:
                return False
        if self.session_ids is not None:
            if entry.session_id is None or entry.session_id not in self.session_ids:
                return False
        if not self.include_all_principals and entry.principal_id is not None:
            if entry.principal_id != self.principal_id:
                return False
        return True


def _stamp_seq_if_missing(payload: str, seq: int) -> str:
    try:
        parsed = json.loads(payload)
    except ValueError:
        return payload
    if isinstance(parsed, dict) and "seq" not in parsed:
        parsed["seq"] = seq
        return json.dumps(parsed, default=str)
    return payload


def _enqueue_drop_oldest(queue: asyncio.Queue[ReplayEntry], entry: ReplayEntry) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(entry)
    except asyncio.QueueFull:
        pass


class FrameReplayBuffer:
    """Thread-safe bounded ring buffer assigning monotonic sequence numbers."""

    def __init__(self, *, max_frames: int = 2048, max_bytes: int = 8 * 1024 * 1024) -> None:
        self._max_frames = max(1, int(max_frames))
        self._max_bytes = max(1, int(max_bytes))
        self._lock = threading.Lock()
        self._entries: deque[ReplayEntry] = deque()
        self._next_seq = 1
        self._total_bytes = 0
        self._evicted = False
        self._subscribers: list[_ReplaySubscriber] = []
        self._subs_by_session: dict[str, set[_ReplaySubscriber]] = {}
        self._subs_by_workspace: dict[str, set[_ReplaySubscriber]] = {}
        self._wildcard_subs: set[_ReplaySubscriber] = set()

    def _index_subscriber_locked(self, sub: _ReplaySubscriber) -> None:
        if sub.session_ids is not None:
            for sid in sub.session_ids:
                self._subs_by_session.setdefault(sid, set()).add(sub)
        elif sub.workspace_id is not None:
            self._subs_by_workspace.setdefault(sub.workspace_id, set()).add(sub)
        else:
            self._wildcard_subs.add(sub)

    def _unindex_subscriber_locked(self, sub: _ReplaySubscriber) -> None:
        if sub.session_ids is not None:
            for sid in sub.session_ids:
                bucket = self._subs_by_session.get(sid)
                if bucket is not None:
                    bucket.discard(sub)
                    if not bucket:
                        self._subs_by_session.pop(sid, None)
        elif sub.workspace_id is not None:
            bucket = self._subs_by_workspace.get(sub.workspace_id)
            if bucket is not None:
                bucket.discard(sub)
                if not bucket:
                    self._subs_by_workspace.pop(sub.workspace_id, None)
        else:
            self._wildcard_subs.discard(sub)

    def _matching_subscribers_locked(
        self,
        session_id: str | None,
        workspace_id: str | None,
    ) -> list[_ReplaySubscriber]:
        if not self._subscribers:
            return []
        candidates: set[_ReplaySubscriber] = set(self._wildcard_subs)
        if session_id is not None:
            candidates.update(self._subs_by_session.get(session_id, ()))
        if workspace_id is not None:
            candidates.update(self._subs_by_workspace.get(workspace_id, ()))
        return list(candidates)

    def subscriber_index_stats(self) -> dict[str, int]:
        """Return inverted topic-index subscriber counts for observability."""
        with self._lock:
            return {
                "total": len(self._subscribers),
                "wildcard": len(self._wildcard_subs),
                "indexed_sessions": len(self._subs_by_session),
                "indexed_workspaces": len(self._subs_by_workspace),
            }

    def subscribe(
        self,
        *,
        session_ids: Collection[str] | None = None,
        principal_id: str | None = None,
        include_all_principals: bool = False,
        workspace_id: str | None = None,
        max_queue: int = 256,
    ) -> tuple[asyncio.Queue[ReplayEntry], Callable[[], None]]:
        """Register an async queue receiving live frames recorded after subscription."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[ReplayEntry] = asyncio.Queue(maxsize=max(1, int(max_queue)))
        if isinstance(session_ids, str):
            normalized_sessions: Collection[str] | None = (session_ids,)
        else:
            normalized_sessions = session_ids
        sub = _ReplaySubscriber(
            loop=loop,
            queue=queue,
            session_ids=frozenset(normalized_sessions) if normalized_sessions is not None else None,
            principal_id=principal_id,
            include_all_principals=include_all_principals,
            workspace_id=workspace_id,
        )
        with self._lock:
            self._subscribers.append(sub)
            self._index_subscriber_locked(sub)

        def _unsubscribe() -> None:
            with self._lock:
                try:
                    self._subscribers.remove(sub)
                except ValueError:
                    pass
                self._unindex_subscriber_locked(sub)

        return queue, _unsubscribe

    def _notify_subscribers(self, entry: ReplayEntry, subs: list[_ReplaySubscriber]) -> None:
        for sub in subs:
            if not sub.matches(entry):
                continue
            try:
                if not sub.loop.is_closed():
                    sub.loop.call_soon_threadsafe(_enqueue_drop_oldest, sub.queue, entry)
            except RuntimeError:
                pass

    def _append_entry_locked(
        self,
        *,
        payload: str,
        seq: int,
        session_id: str | None,
        principal_id: str | None,
        workspace_id: str | None,
    ) -> tuple[ReplayEntry, list[_ReplaySubscriber]]:
        size_bytes = len(payload.encode("utf-8"))
        entry = ReplayEntry(
            seq=seq,
            payload=payload,
            session_id=session_id,
            principal_id=principal_id,
            recorded_at=time.monotonic(),
            size_bytes=size_bytes,
            workspace_id=workspace_id,
        )
        if size_bytes > self._max_bytes:
            # Oversized frame cannot fit in the ring; record gap and notify live subscribers.
            self._entries.clear()
            self._total_bytes = 0
            self._evicted = True
            subs = self._matching_subscribers_locked(session_id, workspace_id)
        else:
            if not self._entries or seq > self._entries[-1].seq:
                self._entries.append(entry)
                self._total_bytes += size_bytes
            else:
                insert_idx = len(self._entries)
                while insert_idx > 0 and self._entries[insert_idx - 1].seq >= seq:
                    insert_idx -= 1
                    if self._entries[insert_idx].seq == seq:
                        return self._entries[insert_idx], []
                self._entries.insert(insert_idx, entry)
                self._total_bytes += size_bytes
            while self._entries and (
                len(self._entries) > self._max_frames
                or self._total_bytes > self._max_bytes
            ):
                dropped = self._entries.popleft()
                self._total_bytes -= dropped.size_bytes
                self._evicted = True
            subs = self._matching_subscribers_locked(session_id, workspace_id)
        return entry, subs

    def record_envelope(
        self,
        envelope: dict[str, Any],
        *,
        session_id: Any = _UNSET_SESSION,
        principal_id: str | None = None,
        workspace_id: str | None = None,
        seq: int | None = None,
    ) -> tuple[int, str, dict[str, Any]]:
        """Stamp ``seq`` onto a dict frame and serialize once under the buffer lock."""
        sid = extract_session_id(envelope) if session_id is _UNSET_SESSION else session_id
        ws_id = workspace_id if workspace_id is not None else extract_workspace_id(envelope)
        with self._lock:
            if seq is not None and int(seq) >= 1:
                assigned_seq = int(seq)
                if assigned_seq >= self._next_seq:
                    self._next_seq = assigned_seq + 1
                elif any(e.seq == assigned_seq for e in self._entries):
                    stamped_existing = envelope if "seq" in envelope else {**envelope, "seq": assigned_seq}
                    return assigned_seq, json.dumps(stamped_existing, default=str), stamped_existing
            else:
                assigned_seq = self._next_seq
                self._next_seq += 1
            stamped = envelope if "seq" in envelope else {**envelope, "seq": assigned_seq}
            payload = json.dumps(stamped, default=str)
            entry, subs = self._append_entry_locked(
                payload=payload,
                seq=assigned_seq,
                session_id=sid,
                principal_id=principal_id,
                workspace_id=ws_id,
            )
        if subs:
            self._notify_subscribers(entry, subs)
        return assigned_seq, payload, stamped

    def record(
        self,
        payload: str,
        *,
        session_id: Any = _UNSET_SESSION,
        principal_id: str | None = None,
        workspace_id: str | None = None,
        seq: int | None = None,
    ) -> int:
        """Append ``payload`` to the ring buffer and return its assigned sequence number."""
        sid = extract_session_id(payload) if session_id is _UNSET_SESSION else session_id
        ws_id = workspace_id if workspace_id is not None else extract_workspace_id(payload)
        with self._lock:
            if seq is not None and int(seq) >= 1:
                assigned_seq = int(seq)
                if assigned_seq >= self._next_seq:
                    self._next_seq = assigned_seq + 1
                elif any(e.seq == assigned_seq for e in self._entries):
                    return assigned_seq
            else:
                assigned_seq = self._next_seq
                self._next_seq += 1
            entry, subs = self._append_entry_locked(
                payload=payload,
                seq=assigned_seq,
                session_id=sid,
                principal_id=principal_id,
                workspace_id=ws_id,
            )
        if subs:
            self._notify_subscribers(entry, subs)
        return assigned_seq

    def replay_since(
        self,
        after_seq: int = 0,
        *,
        session_ids: Collection[str] | None = None,
        principal_id: str | None = None,
        include_all_principals: bool = False,
        workspace_id: str | None = None,
        limit: int = 500,
    ) -> ReplaySlice:
        """Return buffered entries strictly newer than ``after_seq`` matching filters."""
        cursor = max(0, int(after_seq))
        max_items = max(1, int(limit))
        if session_ids is None:
            allowed_sessions = None
        elif isinstance(session_ids, str):
            allowed_sessions = {session_ids}
        else:
            allowed_sessions = set(session_ids)
        with self._lock:
            latest_seq = self._next_seq - 1
            epoch_reset = cursor > latest_seq
            if not self._entries:
                return ReplaySlice(
                    entries=(),
                    oldest_seq=self._next_seq,
                    latest_seq=latest_seq,
                    truncated=epoch_reset or (self._evicted and cursor < latest_seq),
                )
            oldest_seq = self._entries[0].seq
            truncated = epoch_reset or (self._evicted and cursor < (oldest_seq - 1))
            matched: list[ReplayEntry] = []
            for entry in self._entries:
                if entry.seq <= cursor:
                    continue
                if workspace_id is not None and entry.workspace_id != workspace_id:
                    continue
                if allowed_sessions is not None and (entry.session_id is None or entry.session_id not in allowed_sessions):
                    continue
                if not include_all_principals and entry.principal_id is not None:
                    if entry.principal_id != principal_id:
                        continue
                if len(matched) >= max_items:
                    truncated = True
                    break
                matched.append(entry)
            return ReplaySlice(
                entries=tuple(matched),
                oldest_seq=oldest_seq,
                latest_seq=latest_seq,
                truncated=truncated,
            )


def format_sse_event(seq: int, data: str, *, event: str | None = None) -> str:
    """Serialize one frame using standard Server-Sent Events syntax."""
    lines = [f"id: {int(seq)}"]
    if event:
        clean_event = str(event).replace("\r", "").replace("\n", "")
        if clean_event:
            lines.append(f"event: {clean_event}")
    text = str(data).replace("\r\n", "\n").replace("\r", "\n")
    for line in text.split("\n"):
        lines.append(f"data: {line}")
    return "\n".join(lines) + "\n\n"


def parse_last_event_id(header_value: str | None) -> int:
    """Parse an SSE ``Last-Event-ID`` header value into a non-negative sequence cursor."""
    if not header_value:
        return 0
    try:
        parsed = int(str(header_value).strip())
    except (TypeError, ValueError):
        return 0
    return parsed if parsed > 0 else 0


class BroadcastTopicIndex:
    """Thread-safe O(k) inverted index mapping session_ids -> WebSocket connections."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._all_indexed: set[int] = set()
        self._wildcard: dict[int, Any] = {}
        self._by_session: dict[str, dict[int, Any]] = {}
        self._ws_sessions: dict[int, set[str] | None] = {}

    def register(self, ws: Any, sessions: Collection[str] | None = None) -> None:
        key = id(ws)
        with self._lock:
            self._unregister_locked(key)
            self._all_indexed.add(key)
            if sessions is not None:
                s = set(sessions)
                self._ws_sessions[key] = s
                for sid in s:
                    self._by_session.setdefault(sid, {})[key] = ws
            else:
                self._ws_sessions[key] = None
                self._wildcard[key] = ws

    def unregister(self, ws: Any) -> None:
        with self._lock:
            self._unregister_locked(id(ws))

    def clear(self) -> None:
        with self._lock:
            self._all_indexed.clear()
            self._wildcard.clear()
            self._by_session.clear()
            self._ws_sessions.clear()

    def _unregister_locked(self, key: int) -> None:
        self._all_indexed.discard(key)
        self._wildcard.pop(key, None)
        old = self._ws_sessions.pop(key, None)
        if old:
            for sid in old:
                bucket = self._by_session.get(sid)
                if bucket is not None:
                    bucket.pop(key, None)
                    if not bucket:
                        self._by_session.pop(sid, None)

    def candidates(self, connections: list[Any], session_id: str | None) -> list[Any]:
        if session_id is None:
            return connections
        live_ids = {id(ws) for ws in connections}
        with self._lock:
            if not self._all_indexed:
                return connections
            selected: dict[int, Any] = {
                k: ws for k, ws in self._wildcard.items() if k in live_ids
            }
            for k, ws in self._by_session.get(session_id, {}).items():
                if k in live_ids:
                    selected[k] = ws
            unindexed = [ws for ws in connections if id(ws) not in self._all_indexed]
        if not unindexed:
            return list(selected.values())
        return [*selected.values(), *unindexed]


class CrossWorkerBroadcastBridge:
    """Pub/sub relay synchronizing broadcast frames across horizontal worker instances."""

    def __init__(
        self,
        adapter: Any,
        *,
        worker_id: str | None = None,
        channel: str = "ws_broadcast",
        replay_buffer: FrameReplayBuffer | None = None,
        on_remote_frame: Callable[[str, str | None, str | None, str | None], None] | None = None,
    ) -> None:
        self._adapter = adapter
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:10]}"
        self._channel = str(channel or "ws_broadcast")
        self._replay_buffer = replay_buffer
        self._on_remote_frame = on_remote_frame
        self._cursor = 0
        self._cursor_initialized = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._pub_queue: queue.Queue[tuple[str, str | None, str | None, str | None] | None] = queue.Queue(maxsize=4096)
        self._pub_thread: threading.Thread | None = None

    def publish_local(
        self,
        payload: str,
        *,
        session_id: str | None = None,
        principal_id: str | None = None,
        workspace_id: str | None = None,
    ) -> int:
        encoded = json.dumps(
            {
                "origin_worker": self.worker_id,
                "payload": str(payload),
                "session_id": session_id,
                "principal_id": principal_id,
                "workspace_id": workspace_id,
            },
            separators=(",", ":"),
        )
        return int(self._adapter.publish(self._channel, encoded))

    def poll_once(self, *, limit: int = 200) -> int:
        rows = self._adapter.replay_since(self._channel, self._cursor, limit=limit)
        delivered = 0
        for seq, raw in rows:
            with self._lock:
                if int(seq) > self._cursor:
                    self._cursor = int(seq)
            try:
                env = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(env, dict):
                continue
            if env.get("origin_worker") == self.worker_id:
                continue
            payload = env.get("payload")
            if not isinstance(payload, str):
                continue
            session_id = env.get("session_id") if isinstance(env.get("session_id"), str) else None
            principal_id = env.get("principal_id") if isinstance(env.get("principal_id"), str) else None
            workspace_id = env.get("workspace_id") if isinstance(env.get("workspace_id"), str) else None
            buf = self._replay_buffer if self._replay_buffer is not None else get_replay_buffer()
            c_seq = int(seq)
            stamped_payload = _stamp_seq_if_missing(payload, c_seq)
            buf.record(
                stamped_payload,
                session_id=session_id,
                principal_id=principal_id,
                workspace_id=workspace_id,
                seq=c_seq,
            )
            if self._on_remote_frame is not None:
                try:
                    self._on_remote_frame(stamped_payload, session_id, principal_id, workspace_id)
                except Exception:
                    _log.debug("remote broadcast frame delivery failed", exc_info=True)
            delivered += 1
        return delivered

    def replay_cluster_since(
        self,
        after_seq: int = 0,
        *,
        session_ids: Collection[str] | None = None,
        principal_id: str | None = None,
        include_all_principals: bool = False,
        workspace_id: str | None = None,
        limit: int = 500,
    ) -> ReplaySlice:
        """Query the shared pubsub log directly for cross-worker WS reconnect continuity."""
        cursor = max(0, int(after_seq))
        max_items = max(1, int(limit))
        if session_ids is None:
            allowed_sessions = None
        elif isinstance(session_ids, str):
            allowed_sessions = {session_ids}
        else:
            allowed_sessions = set(session_ids)

        head_seq = 0
        head_fn = getattr(self._adapter, "head_seq", None)
        if callable(head_fn):
            try:
                head_seq = max(0, int(head_fn(self._channel)))
            except Exception:
                head_seq = 0

        matched: list[ReplayEntry] = []
        oldest_seq = cursor + 1
        latest_seq = head_seq
        truncated = cursor > head_seq and head_seq > 0
        batch_cursor = cursor
        batch_limit = max(max_items * 2, 100)
        saw_any_rows = False
        for _page in range(8):
            raw_rows = self._adapter.replay_since(self._channel, batch_cursor, limit=batch_limit)
            if not raw_rows:
                break
            saw_any_rows = True
            prev_cursor = batch_cursor
            for seq_raw, raw_env in raw_rows:
                c_seq = int(seq_raw)
                if len(matched) == 0 and c_seq < oldest_seq:
                    oldest_seq = c_seq
                if c_seq > latest_seq:
                    latest_seq = c_seq
                if c_seq > batch_cursor:
                    batch_cursor = c_seq
                try:
                    env = json.loads(raw_env)
                except (TypeError, ValueError):
                    continue
                if not isinstance(env, dict):
                    continue
                payload = env.get("payload")
                if not isinstance(payload, str):
                    continue
                row_sid = env.get("session_id") if isinstance(env.get("session_id"), str) else extract_session_id(payload)
                row_pid = env.get("principal_id") if isinstance(env.get("principal_id"), str) else None
                row_ws = env.get("workspace_id") if isinstance(env.get("workspace_id"), str) else extract_workspace_id(payload)
                if workspace_id is not None and row_ws != workspace_id:
                    continue
                if allowed_sessions is not None and (row_sid is None or row_sid not in allowed_sessions):
                    continue
                if not include_all_principals and row_pid is not None and row_pid != principal_id:
                    continue
                payload = _stamp_seq_if_missing(payload, c_seq)
                if len(matched) >= max_items:
                    truncated = True
                    break
                matched.append(
                    ReplayEntry(
                        seq=c_seq,
                        payload=payload,
                        session_id=row_sid,
                        principal_id=row_pid,
                        recorded_at=0.0,
                        size_bytes=len(payload.encode("utf-8")),
                        workspace_id=row_ws,
                    )
                )
            if len(matched) >= max_items or len(raw_rows) < batch_limit or batch_cursor <= prev_cursor:
                break
        if matched:
            oldest_seq = matched[0].seq
        elif not saw_any_rows:
            oldest_seq = latest_seq + 1
        return ReplaySlice(
            entries=tuple(matched),
            oldest_seq=oldest_seq,
            latest_seq=latest_seq,
            truncated=truncated,
        )

    def _loop(self, poll_interval_s: float) -> None:
        while not self._stop.wait(timeout=poll_interval_s):
            try:
                self.poll_once()
            except Exception:
                _log.debug("cross-worker broadcast bridge poll failed", exc_info=True)

    @property
    def is_async_publish_active(self) -> bool:
        t = self._pub_thread
        return t is not None and t.is_alive()

    def enqueue_local(
        self,
        payload: str,
        *,
        session_id: str | None = None,
        principal_id: str | None = None,
        workspace_id: str | None = None,
    ) -> bool:
        if not self.is_async_publish_active:
            self.publish_local(
                payload,
                session_id=session_id,
                principal_id=principal_id,
                workspace_id=workspace_id,
            )
            return True
        item = (payload, session_id, principal_id, workspace_id)
        try:
            self._pub_queue.put_nowait(item)
            return True
        except queue.Full:
            try:
                self._pub_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._pub_queue.put_nowait(item)
                return True
            except queue.Full:
                return False

    def _pub_loop(self) -> None:
        while True:
            item = self._pub_queue.get()
            if item is None:
                return
            payload, session_id, principal_id, workspace_id = item
            try:
                self.publish_local(
                    payload,
                    session_id=session_id,
                    principal_id=principal_id,
                    workspace_id=workspace_id,
                )
            except Exception:
                _log.debug("cross-worker async broadcast publish failed", exc_info=True)

    def start(self, *, poll_interval_s: float = 0.25) -> None:
        interval = max(0.05, float(poll_interval_s))
        with self._lock:
            if not self._cursor_initialized and self._cursor == 0:
                head_fn = getattr(self._adapter, "head_seq", None)
                if callable(head_fn):
                    try:
                        self._cursor = max(0, int(head_fn(self._channel)))
                    except Exception:
                        _log.debug("cross-worker broadcast head_seq probe failed", exc_info=True)
                self._cursor_initialized = True
            self._stop.clear()
            if self._pub_thread is None or not self._pub_thread.is_alive():
                pt = threading.Thread(
                    target=self._pub_loop,
                    daemon=True,
                    name="openprogram-broadcast-publisher",
                )
                pt.start()
                self._pub_thread = pt
            if self._thread is not None and self._thread.is_alive():
                return
            t = threading.Thread(
                target=self._loop,
                args=(interval,),
                daemon=True,
                name="openprogram-broadcast-bridge",
            )
            t.start()
            self._thread = t

    def stop(self, *, timeout_s: float = 1.0) -> None:
        with self._lock:
            self._stop.set()
            t = self._thread
            self._thread = None
            pt = self._pub_thread
            self._pub_thread = None
        if pt is not None and pt.is_alive():
            try:
                self._pub_queue.put_nowait(None)
            except queue.Full:
                try:
                    self._pub_queue.get_nowait()
                    self._pub_queue.put_nowait(None)
                except queue.Empty:
                    pass
            pt.join(timeout=max(0.1, float(timeout_s)))
        if t is not None and t.is_alive():
            t.join(timeout=max(0.1, float(timeout_s)))


_default_buffer = FrameReplayBuffer()


def get_replay_buffer() -> FrameReplayBuffer:
    """Return the process-wide broadcast frame replay buffer."""
    return _default_buffer


def reset_replay_buffer() -> None:
    """Reset the process-wide replay buffer (intended for isolated unit tests)."""
    global _default_buffer
    _default_buffer = FrameReplayBuffer()


__all__ = [
    "BroadcastTopicIndex",
    "CrossWorkerBroadcastBridge",
    "FrameReplayBuffer",
    "ReplayEntry",
    "ReplaySlice",
    "extract_session_id",
    "format_sse_event",
    "get_replay_buffer",
    "parse_last_event_id",
    "reset_replay_buffer",
]
