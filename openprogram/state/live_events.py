"""Cross-worker live PubSub event bus backed by StateBackendAdapter for SSE streaming."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import threading
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping

from openprogram.state.backend_adapter import get_state_backend_adapter

_log = logging.getLogger(__name__)


class SSEConnectionLimitError(RuntimeError):
    """Raised when global or per-workspace concurrent SSE stream capacity is exhausted."""


def workflow_channel(workspace_id: str | None, run_id: str) -> str:
    ws = str(workspace_id or "default").strip() or "default"
    return f"wf:{ws}:{run_id}"


def swarm_channel(workspace_id: str | None, swarm_id: str) -> str:
    ws = str(workspace_id or "default").strip() or "default"
    return f"swm:{ws}:{swarm_id}"


def parse_last_event_id(raw: str | None) -> int:
    if not raw or not isinstance(raw, str):
        return 0
    s = raw.strip()
    if s.isdigit():
        return max(0, int(s))
    return 0


def format_sse_frame(seq: int, event_type: str, data: Mapping[str, Any]) -> str:
    payload = json.dumps(dict(data), ensure_ascii=False, separators=(",", ":"), default=str)
    clean_ev = str(event_type or "message").replace("\r", "").replace("\n", "")
    return f"id: {int(seq)}\nevent: {clean_ev}\ndata: {payload}\n\n"


class LiveEventBus:
    """Durable PubSub replay + async wakeup helper across multiple worker processes."""

    def __init__(
        self,
        *,
        adapter: Any = None,
        clock: Callable[[], float] = time.time,
        max_total_streams: int = 256,
        max_per_workspace: int = 32,
    ) -> None:
        self._adapter = adapter
        self._clock = clock
        self._max_total_streams = max(1, int(max_total_streams))
        self._max_per_workspace = max(1, int(max_per_workspace))
        self._lock = threading.Lock()
        # channel -> set of (loop, asyncio.Event)
        self._waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}
        self._total_streams = 0
        self._ws_streams: dict[str, int] = {}

    def _resolve_adapter(self, adapter_override: Any = None) -> Any:
        if adapter_override is not None:
            return adapter_override
        if self._adapter is not None:
            return self._adapter
        return get_state_backend_adapter()

    def active_streams_count(self, workspace_id: str | None = None) -> int:
        with self._lock:
            if workspace_id is None:
                return self._total_streams
            ws = str(workspace_id or "default").strip() or "default"
            return self._ws_streams.get(ws, 0)

    def acquire_stream_slot(self, workspace_id: str = "default") -> str:
        ws = str(workspace_id or "default").strip() or "default"
        with self._lock:
            if self._total_streams >= self._max_total_streams:
                raise SSEConnectionLimitError(
                    f"global SSE stream limit reached ({self._max_total_streams})"
                )
            cur_ws = self._ws_streams.get(ws, 0)
            if cur_ws >= self._max_per_workspace:
                raise SSEConnectionLimitError(
                    f"workspace {ws!r} SSE stream limit reached ({self._max_per_workspace})"
                )
            self._total_streams += 1
            self._ws_streams[ws] = cur_ws + 1
        return ws

    def release_stream_slot(self, workspace_id: str) -> None:
        ws = str(workspace_id or "default").strip() or "default"
        with self._lock:
            self._total_streams = max(0, self._total_streams - 1)
            cur = self._ws_streams.get(ws, 0) - 1
            if cur > 0:
                self._ws_streams[ws] = cur
            else:
                self._ws_streams.pop(ws, None)

    def _wake_local(self, channel: str) -> None:
        with self._lock:
            waiters = list(self._waiters.get(channel, ()))
        for loop, ev in waiters:
            try:
                loop.call_soon_threadsafe(ev.set)
            except Exception:
                continue

    def publish(
        self,
        channel: str,
        event_type: str,
        data: Mapping[str, Any] | None = None,
        *,
        workspace_id: str = "default",
        adapter: Any = None,
    ) -> int:
        """Persist an event frame on ``channel`` and wake any local async SSE tailers."""
        envelope = {
            "type": str(event_type or "message"),
            "channel": channel,
            "workspace_id": str(workspace_id or "default"),
            "ts": float(self._clock()),
            "data": dict(data) if isinstance(data, Mapping) else {},
        }
        encoded = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"), default=str)
        backend = self._resolve_adapter(adapter)
        seq = int(backend.publish(channel, encoded))
        self._wake_local(channel)
        return seq

    def replay(
        self,
        channel: str,
        *,
        after_seq: int = 0,
        limit: int = 200,
        adapter: Any = None,
    ) -> list[tuple[int, dict[str, Any]]]:
        """Fetch ordered ``(seq, envelope)`` pairs strictly after ``after_seq``."""
        backend = self._resolve_adapter(adapter)
        rows = backend.replay_since(channel, max(0, int(after_seq)), limit=max(1, int(limit)))
        out: list[tuple[int, dict[str, Any]]] = []
        for seq, raw in rows:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    out.append((int(seq), parsed))
            except (TypeError, ValueError):
                continue
        return out

    async def stream_sse(
        self,
        channel: str,
        *,
        after_seq: int = 0,
        workspace_id: str = "default",
        slot_acquired: bool = False,
        once: bool = False,
        close_on_terminal: bool = False,
        is_terminal: Callable[[dict[str, Any]], bool] | None = None,
        is_disconnected: Callable[[], Awaitable[bool]] | None = None,
        poll_interval_s: float = 0.5,
        keepalive_s: float = 15.0,
        adapter: Any = None,
    ) -> AsyncIterator[str]:
        """Yield formatted SSE frames starting after ``after_seq`` with bounded capacity and gap detection."""
        slot_ws = workspace_id if slot_acquired else self.acquire_stream_slot(workspace_id)
        cursor = max(0, int(after_seq))
        initial_after = cursor
        gap_checked = False
        batch_limit = 200
        loop = asyncio.get_running_loop()
        wake_ev = asyncio.Event()
        waiter = (loop, wake_ev)
        if not once:
            with self._lock:
                self._waiters.setdefault(channel, set()).add(waiter)

        last_emit = time.monotonic()
        terminal_seen = False
        try:
            while True:
                if is_disconnected is not None:
                    with contextlib.suppress(Exception):
                        if await is_disconnected():
                            break
                wake_ev.clear()
                batch = await asyncio.to_thread(
                    self.replay,
                    channel,
                    after_seq=cursor,
                    limit=batch_limit,
                    adapter=adapter,
                )
                if not gap_checked:
                    gap_checked = True
                    if initial_after > 0 and batch and int(batch[0][0]) > (initial_after + 1):
                        first_seq = int(batch[0][0])
                        yield format_sse_frame(
                            initial_after,
                            "gap_detected",
                            {
                                "type": "gap_detected",
                                "channel": channel,
                                "requested_after_seq": initial_after,
                                "first_available_seq": first_seq,
                            },
                        )
                        last_emit = time.monotonic()

                for seq, env in batch:
                    cursor = max(cursor, int(seq))
                    ev_type = str(env.get("type") or "message")
                    payload = dict(env)
                    payload["seq"] = int(seq)
                    yield format_sse_frame(int(seq), ev_type, payload)
                    last_emit = time.monotonic()
                    if is_terminal is not None and is_terminal(env):
                        terminal_seen = True

                if len(batch) >= batch_limit:
                    continue
                if once or (close_on_terminal and terminal_seen):
                    break

                try:
                    await asyncio.wait_for(wake_ev.wait(), timeout=max(0.05, float(poll_interval_s)))
                except asyncio.TimeoutError:
                    now_mono = time.monotonic()
                    if (now_mono - last_emit) >= max(1.0, float(keepalive_s)):
                        yield ": keepalive\n\n"
                        last_emit = now_mono
        finally:
            if not once:
                with self._lock:
                    s = self._waiters.get(channel)
                    if s is not None:
                        s.discard(waiter)
                        if not s:
                            self._waiters.pop(channel, None)
            self.release_stream_slot(slot_ws)


_BUS_LOCK = threading.Lock()
_DEFAULT_BUS: LiveEventBus | None = None


def get_live_event_bus() -> LiveEventBus:
    global _DEFAULT_BUS
    with _BUS_LOCK:
        if _DEFAULT_BUS is None:
            _DEFAULT_BUS = LiveEventBus()
        return _DEFAULT_BUS


def reset_live_event_bus() -> None:
    global _DEFAULT_BUS
    with _BUS_LOCK:
        _DEFAULT_BUS = None


__all__ = [
    "LiveEventBus",
    "SSEConnectionLimitError",
    "format_sse_frame",
    "get_live_event_bus",
    "parse_last_event_id",
    "reset_live_event_bus",
    "swarm_channel",
    "workflow_channel",
]
