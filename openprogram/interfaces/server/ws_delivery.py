"""Bounded, single-sender delivery for one WebSocket connection."""

from __future__ import annotations

import logging
import asyncio
import uuid
from dataclasses import dataclass
from itertools import count
# perf_counter, because monotonic moves in steps of 16 ms on Windows before
# Python 3.13: a frame queued after a moment must not count as queued before it.
from time import perf_counter
from typing import Any, Callable, Iterable, Iterator, Literal

from starlette.websockets import WebSocketDisconnect

from openprogram.host._platform.json_codec import dumps_text as _json_dumps, loads as _json_loads

_log = logging.getLogger(__name__)


MAX_QUEUE_FRAMES = 256
MAX_QUEUE_BYTES = 4 * 1024 * 1024
# The limits above find a client that does not read. One reply larger than
# them says nothing about that: a connection takes one at a time, up to this.
MAX_LONE_FRAME_BYTES = 32 * 1024 * 1024
DEFAULT_SEND_TIMEOUT_S = 15.0
# A producer waits once per batch. The sender generates only one wire
# fragment at a time, so writes still yield to queued controls and probes.
HISTORY_BATCH_CHARS = 128 * 1024
# Even zero-byte or malformed frames allocate queue entries. Limit the
# same-turn allowance independently of the slow-peer and wire-byte budgets.
MAX_BURST_FRAMES = 4096
CRITICAL_RESERVE_FRAMES = 64
CRITICAL_RESERVE_BYTES = 1024 * 1024
CONTROL_RESERVE_FRAMES = 8
CONTROL_RESERVE_BYTES = 64 * 1024
CONTROL_QUEUE_FRAMES = MAX_QUEUE_FRAMES - CRITICAL_RESERVE_FRAMES
CONTROL_QUEUE_BYTES = MAX_QUEUE_BYTES - CRITICAL_RESERVE_BYTES
NORMAL_QUEUE_FRAMES = CONTROL_QUEUE_FRAMES - CONTROL_RESERVE_FRAMES
NORMAL_QUEUE_BYTES = CONTROL_QUEUE_BYTES - CONTROL_RESERVE_BYTES
HISTORY_FRAGMENT_BYTES = 16 * 1024
MAX_MERGED_BYTES = 32 * 1024
_HISTORY_RESPONSES = {
    "session_loaded", "session_history_page", "sub_agent_transcript", "branches_list", "full_tool_output",
}
_DEFERABLE_UPDATES = {"progress", "context_stats"}

_TERMINAL_JOB_STATUSES = {"completed", "cancelled", "errored"}
_TERMINAL_CHAT_TYPES = {"result", "error", "cancelled"}
_TERMINAL_EXECUTION_STATUSES = {
    "cancelled",
    "completed",
    "error",
    "errored",
    "failed",
    "interrupted",
}
_SNAPSHOT_TYPES = {
    "agents_list",
    "branches_list",
    "channels_list",
    "frontend_build",
    "functions_list",
    "jobs_list",
    "permission_rules",
    "provider_info",
    "sessions_list",
    "settings",
    "working_dirs",
    "worktrees_list",
    "worker_capabilities",
}
_REPLACEABLE_TYPES = {
    "context_stats",
    "execution.updated",
    "goal_update",
    "progress",
    "research_update",
    "tree_update",
    "voice_policy_changed",
    "waiting_messages",
}


@dataclass
class _Frame:
    payload: str
    size: int
    kind: Literal["critical", "append", "replace", "snapshot", "control", "transcript"]
    key: tuple[str, ...]
    enqueued_at: float
    waiters: list[asyncio.Future[None]]
    fragments: Iterator[PreparedFrame] | None = None
    burst: bool = False
    prioritized: bool = False
    timing_ids: dict[str, str] | None = None


def _record_terminal_send(frame: _Frame, started: float, elapsed: float, status: str) -> None:
    if frame.timing_ids is None:
        return
    try:
        from openprogram.operations.diagnostics.performance_log import record

        record("turn_delivery", **frame.timing_ids, status=status, bytes=frame.size,
               queue_ms=round((started - frame.enqueued_at) * 1000, 3), ms=round(elapsed * 1000, 3))
    except Exception:
        return  # Delivery must never depend on the local log.


#: What the connection itself needs, whatever the client reads.
_CONNECTION_FRAMES = frozenset({"worker_capabilities", "pong", "history_fragment"})


@dataclass(frozen=True)
class PreparedFrame:
    """Single-parse frame envelope shared across WebSocket fan-out subscribers."""

    payload: str
    size: int
    kind: Literal["critical", "append", "replace", "snapshot", "control", "transcript"]
    key: tuple[str, ...]
    envelope: dict[str, Any] | None
    v3_dropped: bool


def _is_v3_dropped_envelope(envelope: Any) -> bool:
    if not isinstance(envelope, dict) or envelope.get("type") != "chat_response":
        return False
    data = envelope.get("data")
    if not isinstance(data, dict):
        return False
    if data.get("type") in _V3_DROPPED_RESPONSES:
        return True
    event = data.get("event")
    return (
        data.get("type") == "stream_event"
        and isinstance(event, dict)
        and event.get("type") in _V3_DROPPED_STREAM_EVENTS
    )


def _names_of(envelope: dict[str, Any]) -> tuple[str, ...]:
    """What a client may call this frame: its type, with that of what it carries, and of a stream event."""
    names = [str(envelope.get("type") or "")]
    data = envelope.get("data")
    if names[0] == "chat_response" and isinstance(data, dict):
        names.append(f"{names[0]}:{data.get('type')}")
        if isinstance(event := data.get("event"), dict):
            names.append(f"{names[1]}:{event.get('type')}")
    return tuple(names)


def _frame_metadata_from_envelope(envelope: Any) -> tuple[str, tuple[str, ...]]:
    """Classify a parsed wire frame conservatively; unknown frames are critical."""
    if not isinstance(envelope, dict):
        return "critical", ("unknown",)

    frame_type = str(envelope.get("type") or "")
    data = envelope.get("data")
    if not isinstance(data, dict):
        data = {}
    session_id = str(data.get("session_id") or envelope.get("session_id") or "")
    entity_id = str(
        data.get("msg_id")
        or data.get("job_id")
        or data.get("request_id")
        or data.get("id")
        or envelope.get("msg_id")
        or envelope.get("job_id")
        or envelope.get("request_id")
        or envelope.get("id")
        or ""
    )
    execution = data.get("execution") or envelope.get("execution")
    if isinstance(execution, dict):
        session_id = str(execution.get("session_id") or session_id)
        entity_id = str(
            execution.get("execution_id") or execution.get("id") or entity_id
        )

    # A correlated reply acknowledges one request. A later broadcast must
    # never replace it, even when both frames contain the same snapshot.
    request_id = data.get("request_id") or envelope.get("request_id")
    if request_id:
        return "critical", (frame_type, "reply", str(request_id))

    if frame_type == "transcript_update":
        return "transcript", (frame_type, session_id)
    if frame_type == "branches_changed":
        return "replace", (frame_type, session_id)
    if frame_type == "pong":
        return "control", ("control", "pong")
    if frame_type == "job_status":
        if not entity_id:
            return "critical", (frame_type, session_id)
        if str(data.get("status") or "") in _TERMINAL_JOB_STATUSES:
            return "critical", (frame_type, session_id, entity_id)
        return "replace", (frame_type, session_id, entity_id)
    if frame_type == "chat_response":
        response_type = str(data.get("type") or "")
        if response_type in _TERMINAL_CHAT_TYPES:
            return "critical", (frame_type, response_type, session_id, entity_id)
        tree = data.get("tree")
        if (
            response_type == "tree_update"
            and isinstance(tree, dict)
            and str(tree.get("status") or "") in _TERMINAL_EXECUTION_STATUSES
        ):
            return "critical", (frame_type, response_type, session_id, entity_id)
        if response_type == "execution_stream":
            op = str(data.get("op") or "")
            node_id = str(data.get("node_id") or entity_id)
            if op in {"snapshot", "node_finished", "sync_required", "attempt_started",
                      "attempt_finished", "block_started", "block_finished"}:
                return "critical", (frame_type, "execution_stream", op, session_id, node_id)
            if op == "block_delta":
                block_id = str(data.get("block_id") or "")
                return "append", (
                    frame_type, "execution_stream", "block_delta",
                    session_id, node_id, block_id,
                )
            return "critical", (frame_type, "execution_stream", op, session_id, node_id)
        if response_type == "stream_event":
            event = data.get("event")
            event_type = str(event.get("type") or "") if isinstance(event, dict) else ""
            if event_type in {"text", "thinking"}:
                return "append", (frame_type, event_type, session_id, entity_id)
            if event_type == "tool_progress":
                # A slow socket needs a call's latest words only.
                return "replace", (frame_type, event_type, session_id, str(event.get("tool_call_id") or ""))
            if event_type == "tool_preparing":
                # Ephemeral mid-generation tool progress coalesces per call id.
                return "replace", (frame_type, event_type, session_id, str(event.get("tool_call_id") or ""))
        if response_type in _REPLACEABLE_TYPES:
            return "replace", (frame_type, response_type, session_id, entity_id)
        return "critical", (frame_type, response_type, session_id, entity_id)
    if frame_type in _REPLACEABLE_TYPES:
        if frame_type == "tree_update":
            tree = data.get("tree") or envelope.get("tree")
            if (
                isinstance(tree, dict)
                and str(tree.get("status") or "")
                in _TERMINAL_EXECUTION_STATUSES
            ):
                return "critical", (frame_type, session_id, entity_id)
        if (
            frame_type == "execution.updated"
            and isinstance(execution, dict)
            and str(execution.get("status") or "")
            in _TERMINAL_EXECUTION_STATUSES
        ):
            return "critical", (frame_type, session_id, entity_id)
        if frame_type == "execution.updated" and not entity_id:
            return "critical", (frame_type, session_id)
        return "replace", (frame_type, session_id, entity_id)
    if frame_type in _SNAPSHOT_TYPES:
        if frame_type == "permission_rules":
            return "snapshot", (frame_type, str(data.get("project_id") or ""))
        if frame_type == "sessions_list" and (envelope.get("append") or envelope.get("project_id")):
            return "critical", (
                frame_type,
                str(envelope.get("project_id") or ""),
                str(envelope.get("next_cursor") or ""),
            )
        return "snapshot", (frame_type, session_id)
    if (
        "error" in frame_type
        or frame_type.startswith("question.")
        or frame_type.endswith("_result")
        or frame_type in {"chat_ack", "operation_error"}
    ):
        return "critical", (frame_type, session_id, entity_id)
    return "critical", (frame_type or "unknown", session_id, entity_id)


def _frame_metadata(payload: str) -> tuple[str, tuple[str, ...]]:
    """Classify a wire frame conservatively; unknown frames are critical."""
    try:
        envelope = _json_loads(payload)
    except (TypeError, ValueError):
        return "critical", ("invalid",)
    return _frame_metadata_from_envelope(envelope)


def prepare_preencoded_frame(payload: str, *, envelope: dict[str, Any]) -> PreparedFrame:
    """Build ``PreparedFrame`` from an already-encoded JSON payload and dict envelope without parsing."""
    size = len(payload.encode("utf-8"))
    kind, key = _frame_metadata_from_envelope(envelope)
    return PreparedFrame(
        payload=payload,
        size=size,
        kind=kind,  # type: ignore[arg-type]
        key=key,
        envelope=envelope,
        v3_dropped=_is_v3_dropped_envelope(envelope),
    )


def prepare_frame(payload: str | dict[str, Any] | PreparedFrame) -> PreparedFrame:
    """Parse and classify ``payload`` once for O(1)-per-subscriber broadcast fan-out."""
    if isinstance(payload, PreparedFrame):
        return payload
    if isinstance(payload, dict):
        encoded = _json_dumps(payload)
        return prepare_preencoded_frame(encoded, envelope=payload)
    size = len(payload.encode("utf-8"))
    try:
        envelope = _json_loads(payload)
    except (TypeError, ValueError):
        return PreparedFrame(
            payload=payload,
            size=size,
            kind="critical",
            key=("invalid",),
            envelope=None,
            v3_dropped=False,
        )
    env_dict = envelope if isinstance(envelope, dict) else None
    kind, key = _frame_metadata_from_envelope(envelope)
    return PreparedFrame(
        payload=payload,
        size=size,
        kind=kind,  # type: ignore[arg-type]
        key=key,
        envelope=env_dict,
        v3_dropped=_is_v3_dropped_envelope(envelope),
    )


def _history_fragments(
    batch: str, transfer: str, indices: Iterator[int], final_batch: bool,
) -> Iterator[PreparedFrame]:
    """Encode each physical frame once, including the second layer of escaping."""
    # The compact envelope with a 32-digit id, 19-digit index and false
    # occupies 128 bytes. A parsed JSON document can only contain tab, CR
    # and LF as literal control characters. They, quotes and backslashes
    # each gain exactly one byte when embedded in a JSON string.
    target = HISTORY_FRAGMENT_BYTES - 128
    escaped = b'"\\\t\r\n'
    start, step = 0, target
    while start < len(batch):
        text = batch[start:start + step]
        raw = text.encode("utf-8")
        # Removing them all is one pass; counting each took longer than encoding.
        size = 2 * len(raw) - len(raw.translate(None, escaped))
        step = max(1, min(target, len(text) * target // size))
        if size > target:
            continue
        start += len(text)
        yield prepare_frame({"type": "history_fragment", "data": {
            "id": transfer, "index": next(indices), "text": text,
            "final": final_batch and start == len(batch),
        }})


def _is_run_probe(prepared: PreparedFrame) -> bool:
    """Keep the bypass rules in sync with the web history fragment decoder."""
    if prepared.key[0] != "run_state" or not prepared.envelope:
        return False
    data = prepared.envelope.get("data")
    if not isinstance(data, dict) or data.get("request_id") or prepared.envelope.get("request_id"):
        return False
    seq, sid, active = data.get("run_seq"), data.get("session_id"), data.get("run_active")
    if type(seq) is not int or not 0 < seq < 2**53 or not isinstance(sid, str) or not sid.strip():
        return False
    task = data.get("run_task")
    if active is False:
        return task is None
    return active is True and isinstance(task, dict) and any(
        isinstance(task.get(name), str) and task[name].strip() for name in ("msg_id", "execution_id", "op_id")
    )


def _probe_can_pass(queued: _Frame) -> bool:
    if queued.key[0] == "history_fragment":
        return queued.key[1] != "reply"
    if queued.kind != "replace":
        return False
    name = queued.key[1] if queued.key[0] == "chat_response" else queued.key[0]
    return name in _DEFERABLE_UPDATES


def _text_frames_continue(old_data: dict, new_data: dict) -> bool:
    """Whether a text frame starts exactly where the one before it ends.

    Merging across a gap would hide the gap from the offset check.
    """
    if "offset" not in old_data and "offset" not in new_data:
        return True
    if "offset" not in old_data or "offset" not in new_data:
        return False
    text = str(old_data["event"].get("text") or "")
    return (
        old_data.get("row_id") == new_data.get("row_id")
        and old_data.get("item_id") == new_data.get("item_id")
        and int(new_data["offset"]) == int(old_data["offset"]) + len(text.encode("utf-16-le", "surrogatepass")) // 2
    )


def _merge_adjacent(previous: _Frame, current: _Frame) -> _Frame | None:
    if previous.kind != "append" or previous.key != current.key:
        return None
    # Bound repeated JSON decode/encode work while a long reply is parked.
    # Once this chunk fills, the next delta starts a fresh contiguous chunk.
    if previous.size + current.size > MAX_MERGED_BYTES:
        return None
    try:
        old = _json_loads(previous.payload)
        new = _json_loads(current.payload)
        old_data = old["data"]
        new_data = new["data"]
        if old_data.get("type") == "execution_stream" and old_data.get("op") == "block_delta":
            # Merge only same-block continuous revision interval.
            if (
                old_data.get("block_id") == new_data.get("block_id")
                and old_data.get("node_id") == new_data.get("node_id")
                and int(new_data.get("base_revision") or -1)
                == int(old_data.get("revision") or -2)
            ):
                old_data["delta"] = str(old_data.get("delta") or "") + str(
                    new_data.get("delta") or ""
                )
                old_data["revision"] = new_data.get("revision")
                payload = _json_dumps(old)
            else:
                return None
        else:
            old_event = old_data["event"]
            new_event = new_data["event"]
            if not _text_frames_continue(old_data, new_data):
                return None
            old_event["text"] = str(old_event.get("text") or "") + str(
                new_event.get("text") or ""
            )
            payload = _json_dumps(old)
    except (KeyError, TypeError, ValueError):
        return None
    return _Frame(
        payload=payload,
        size=len(payload.encode("utf-8")),
        kind="append",
        key=previous.key,
        enqueued_at=previous.enqueued_at,
        waiters=[*previous.waiters, *current.waiters],
    )


MAX_PARKED_FRAMES = 256


_V3_DROPPED_STREAM_EVENTS = {"tool_use", "tool_result"}
_V3_DROPPED_RESPONSES = {"tree_update", "user_message"}


def frame_is_for_older_clients(ws: Any, payload: str) -> bool:
    """A row-writing frame a version 3 socket now learns from transcript updates."""
    if getattr(ws, "_history_protocol", 0) != 3:
        return False
    if '"chat_response"' not in payload:
        return False
    try:
        envelope = _json_loads(payload)
    except ValueError:
        return False
    if not isinstance(envelope, dict):
        return False
    data = envelope.get("data")
    if envelope.get("type") != "chat_response" or not isinstance(data, dict):
        return False
    if data.get("type") in _V3_DROPPED_RESPONSES:
        return True
    event = data.get("event")
    return data.get("type") == "stream_event" and isinstance(event, dict) and event.get("type") in _V3_DROPPED_STREAM_EVENTS


def is_row_writing_frame(envelope: dict) -> bool:
    """A frame a transcript read must not be overtaken by."""
    frame_type = envelope.get("type")
    if frame_type in ("transcript_update", "transcript_gap"):
        return True
    data = envelope.get("data")
    if frame_type != "chat_response" or not isinstance(data, dict):
        return False
    if data.get("type") != "stream_event":
        return False
    event = data.get("event")
    return not (isinstance(event, dict) and event.get("type") == "tool_preparing")


class ReadParking:
    """Holds a session's row-writing frames while a read of it is being sent."""

    def __init__(self, deliver: Callable[[str], Any]) -> None:
        self._deliver = deliver
        self._depth: dict[str, int] = {}
        self._frames: dict[str, list[_Frame]] = {}
        self._overflowed: set[str] = set()
        self._held_bytes = 0

    def begin(self, session_id: str) -> Callable[[], None]:
        """Park from now; the returned call ends this read, once."""
        self._depth[session_id] = self._depth.get(session_id, 0) + 1
        ended = False

        def end() -> None:
            nonlocal ended
            if not ended:
                ended = True
                self._end(session_id)

        return end

    def offer(self, payload: str | PreparedFrame) -> bool:
        """True when this frame is parked instead of sent."""
        if not self._depth:
            return False
        if isinstance(payload, PreparedFrame):
            envelope = payload.envelope
            raw_payload = payload.payload
            size = payload.size
            kind, key = payload.kind, payload.key
        else:
            raw_payload = payload
            try:
                envelope = _json_loads(raw_payload)
            except ValueError:
                return False
            if not isinstance(envelope, dict):
                return False
            size = len(raw_payload.encode("utf-8"))
            kind, key = _frame_metadata_from_envelope(envelope)
        if not isinstance(envelope, dict) or not is_row_writing_frame(envelope):
            return False
        data = envelope.get("data") or {}
        session_id = str(data.get("session_id") or envelope.get("session_id") or "")
        if self._depth.get(session_id, 0) <= 0:
            return False
        if session_id in self._overflowed:
            return True
        frame = _Frame(raw_payload, size, kind, key, perf_counter(), [])  # type: ignore[arg-type]
        parked = self._frames.setdefault(session_id, [])
        if self._held_bytes + size <= NORMAL_QUEUE_BYTES:
            merged = _merge_adjacent(parked[-1], frame) if parked and kind == "append" else None
            if merged is not None:
                self._held_bytes += merged.size - parked[-1].size
                parked[-1] = merged
            else:
                self._held_bytes += size
                parked.append(frame)
            if len(parked) <= MAX_PARKED_FRAMES and self._held_bytes <= NORMAL_QUEUE_BYTES:
                return True
        # A single merged text frame can be arbitrarily large. Release only
        # this read's bytes and request one authoritative recovery on completion.
        self._overflowed.add(session_id)
        self._held_bytes -= sum(item.size for item in parked)
        parked.clear()
        return True

    def _end(self, session_id: str) -> None:
        depth = self._depth.get(session_id, 0) - 1
        if depth > 0:
            self._depth[session_id] = depth
            return
        self._depth.pop(session_id, None)
        frames = self._frames.pop(session_id, [])
        self._held_bytes -= sum(item.size for item in frames)
        if session_id in self._overflowed:
            self._overflowed.discard(session_id)
            self._deliver(_json_dumps({"type": "transcript_gap", "data": {"session_id": session_id}}))
            return
        for frame in frames:
            self._deliver(frame.payload)

    def clear(self) -> None:
        self._depth.clear()
        self._frames.clear()
        self._overflowed.clear()
        self._held_bytes = 0


class QueuedWebSocket:
    """Proxy a WebSocket while giving all writes one bounded sender task."""

    __slots__ = (
        "_raw_websocket",
        "_loop",
        "_queue",
        "_queue_bytes",
        "_burst_frames",
        "_inflight",
        "_lone",
        "_sent_one",
        "_wake",
        "_sender_task",
        "_closing",
        "_close_task",
        "_send_timeout_s",
        "coalesced",
        "dropped",
        "send_failures",
        "priority_deliveries",
        "max_queue_wait_s",
        "max_send_s",
        "disconnect_reason",
        "recovery_mode",
        "_parking",
        "_transcript_gaps",
        "_text_sessions",
        "_withheld",
        "_frames",
    )

    def __init__(
        self,
        websocket: Any,
        loop: asyncio.AbstractEventLoop,
        *,
        send_timeout_s: float = DEFAULT_SEND_TIMEOUT_S,
    ) -> None:
        object.__setattr__(self, "_raw_websocket", websocket)
        object.__setattr__(self, "_loop", loop)
        object.__setattr__(self, "_queue", [])
        object.__setattr__(self, "_queue_bytes", 0)
        object.__setattr__(self, "_burst_frames", 0)
        object.__setattr__(self, "_inflight", None)
        #: The frame over the queue's limit that waits or is being sent.
        object.__setattr__(self, "_lone", None)
        #: Set after each frame that leaves the queue.
        object.__setattr__(self, "_sent_one", asyncio.Event())
        object.__setattr__(self, "_wake", asyncio.Event())
        object.__setattr__(self, "_sender_task", None)
        object.__setattr__(self, "_closing", False)
        object.__setattr__(self, "_close_task", None)
        object.__setattr__(self, "_send_timeout_s", send_timeout_s)
        object.__setattr__(self, "coalesced", 0)
        object.__setattr__(self, "dropped", 0)
        object.__setattr__(self, "send_failures", 0)
        object.__setattr__(self, "priority_deliveries", 0)
        object.__setattr__(self, "max_queue_wait_s", 0.0)
        object.__setattr__(self, "max_send_s", 0.0)
        object.__setattr__(self, "disconnect_reason", None)
        object.__setattr__(self, "recovery_mode", None)
        object.__setattr__(self, "_parking", ReadParking(self._enqueue))
        object.__setattr__(self, "_transcript_gaps", set())
        object.__setattr__(self, "_text_sessions", None)
        #: Conversations that had text while the client did not name them.
        object.__setattr__(self, "_withheld", set())
        #: The frames the client reads; ``None`` for all of them.
        object.__setattr__(self, "_frames", None)

    def take_frames(self, names: Iterable[str]) -> None:
        """Send only the frames the client says it reads, by type.

        A name goes as far as the client needs to tell frames apart:
        ``chat_response``, ``chat_response:result`` or
        ``chat_response:stream_event:text``. The answer to a request of the
        client (it carries its ``request_id``) and the frames of the
        connection itself always come.
        """
        object.__setattr__(self, "_frames", frozenset(names) | _CONNECTION_FRAMES)

    def _leaves_out(self, prepared: PreparedFrame) -> bool:
        """Whether the client does not read this frame."""
        if self._frames is None or prepared.envelope is None or prepared.key[1:2] == ("reply",):
            return False
        return self._frames.isdisjoint(_names_of(prepared.envelope))

    @property
    def text_sessions(self) -> frozenset[str] | None:
        """The conversations whose text is sent, or ``None`` for all of them."""
        return self._text_sessions

    def take_text_of(self, session_ids: Iterable[str] | None) -> None:
        """Send the text and thinking of these conversations only (``None`` for all).

        Every other frame goes on as before. A conversation that was not named
        while it had text is told so once it is: the client then reads it, and
        that read and the frames after it hold the whole text.
        """
        named = None if session_ids is None else frozenset(session_ids)
        object.__setattr__(self, "_text_sessions", named)
        for session_id in sorted(self._withheld if named is None else self._withheld & named):
            self._withheld.discard(session_id)
            self._collapse_to_gap(session_id)

    def include_text_of(self, session_id: str) -> None:
        """Add one conversation to the text subscription without dropping existing ones."""
        if not session_id or self._text_sessions is None or session_id in self._text_sessions:
            return
        object.__setattr__(self, "_text_sessions", self._text_sessions | {session_id})
        self._withheld.discard(session_id)

    def _withholds(self, prepared: PreparedFrame) -> bool:
        """Whether this is text of a conversation the client does not show; notes which."""
        if self._text_sessions is None or prepared.kind != "append" or prepared.key[1] not in {"text", "thinking"}:
            return False
        session_id = prepared.key[2]
        if not session_id or session_id in self._text_sessions:
            return False
        self._withheld.add(session_id)
        return True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw_websocket, name)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in self.__slots__:
            object.__setattr__(self, name, value)
        else:
            setattr(self._raw_websocket, name, value)

    def start(self) -> None:
        if self._sender_task is None:
            self._sender_task = self._loop.create_task(
                self._sender(), name="openprogram-websocket-sender"
            )

    async def send_text(self, payload: str) -> None:
        if self._closing:
            raise WebSocketDisconnect(1013)
        prepared = prepare_frame(payload)
        if getattr(self, "_history_protocol", 0) == 3:
            # Read the envelope once. A long request id may precede its type.
            if prepared.key[0] == "branches_list" and prepared.envelope:
                data = prepared.envelope.get("data")
                if (isinstance(data, dict) and "graph" in data
                        and data.get("session_id") != getattr(self, "_history_graph_session", None)):
                    data.pop("graph")
                    prepared = prepare_frame(prepared.envelope)
                del data
            if prepared.size > 128 * 1024 and prepared.key[0] in _HISTORY_RESPONSES:
                payload = prepared.payload
                del prepared  # Release the parsed copy before waiting for the wire.
                transfer, indices = uuid.uuid4().hex, count()
                for start in range(0, len(payload), HISTORY_BATCH_CHARS):
                    if self._closing:
                        raise WebSocketDisconnect(1013)
                    end = start + HISTORY_BATCH_CHARS
                    fragments = _history_fragments(payload[start:end], transfer, indices, end >= len(payload))
                    await self._send_frame(next(fragments), fragments)
                return
        await self._send_frame(prepared)

    async def _send_frame(
        self, payload: PreparedFrame, fragments: Iterator[PreparedFrame] | None = None,
    ) -> None:
        if self._closing:
            raise WebSocketDisconnect(1013)
        limit = self._limits(payload.kind)[1]
        paced = limit < payload.size <= MAX_LONE_FRAME_BYTES
        if paced:
            await self._sent_before(perf_counter())
        waiter = self._loop.create_future()
        if not self._enqueue(payload, waiter, fragments=fragments, paced=paced) and not waiter.done():
            raise WebSocketDisconnect(1013)
        try:
            await waiter
        except asyncio.CancelledError:
            # A blocked write cannot be interrupted independently. Drop a
            # pending continuation and never refill a cancelled transfer.
            if fragments is not None:
                for index, frame in enumerate(self._queue):
                    if frame.fragments is fragments:
                        self._remove_at(index)
                        break
            raise

    async def _sent_before(self, moment: float) -> None:
        """Wait until the frames queued up to ``moment`` and any lone frame have left the queue.

        Two large replies may wait here at once: the second goes after the first.
        """
        while not self._closing and (self._lone is not None or any(
                frame.enqueued_at <= moment for frame in (*self._queue, self._inflight) if frame is not None)):
            self._sent_one.clear()
            await self._sent_one.wait()
        if self._closing:
            raise WebSocketDisconnect(1013)

    def park_read(self, session_id: str) -> Callable[[], None]:
        """Park this session's row frames; call the result when the read is queued."""
        return self._parking.begin(session_id)

    def enqueue_text_threadsafe(self, payload: str | PreparedFrame) -> bool:
        if self._closing or self._loop.is_closed():
            return False
        try:
            self._loop.call_soon_threadsafe(self._enqueue, payload)
        except RuntimeError:
            return False
        return True

    @property
    def delivery_metrics(self) -> dict[str, int | float | str | None]:
        total_frames = len(self._queue) + int(self._inflight is not None)
        total_bytes = self._queue_bytes + (
            self._inflight.size if self._inflight is not None else 0
        )
        oldest = [frame.enqueued_at for frame in self._queue]
        if self._inflight is not None:
            oldest.append(self._inflight.enqueued_at)
        oldest_age = (
            max(0.0, perf_counter() - min(oldest))
            if oldest
            else 0.0
        )
        return {
            "queue_frames": total_frames,
            "queue_bytes": total_bytes,
            "oldest_age": oldest_age,
            "coalesced": self.coalesced,
            "dropped": self.dropped,
            "send_failures": self.send_failures,
            "priority_deliveries": self.priority_deliveries,
            "max_queue_wait_s": self.max_queue_wait_s,
            "max_send_s": self.max_send_s,
            "disconnect_reason": self.disconnect_reason,
            "recovery_mode": self.recovery_mode,
        }

    def _enqueue(
        self,
        payload: str | PreparedFrame,
        waiter: asyncio.Future[None] | None = None,
        *,
        fragments: Iterator[PreparedFrame] | None = None,
        paced: bool = False,
    ) -> bool:
        """Queue a frame. ``paced``: its producer waited for the frames before it."""
        if self._closing:
            return False
        prepared = payload if isinstance(payload, PreparedFrame) else prepare_frame(payload)
        if self._leaves_out(prepared):
            if waiter is not None and not waiter.done():
                waiter.set_result(None)
            return True
        # Direct, parked and queue-generated gaps must all suppress the
        # same rows until the single sender takes the recovery notification.
        gap = prepared.key[1] if prepared.key[0] == "transcript_gap" else None
        if gap is not None:
            self._discard_queued_rows(gap)
            if gap in self._transcript_gaps:
                if waiter is not None and not waiter.done():
                    waiter.set_result(None)
                return True
        if self._withholds(prepared) or self._parking.offer(prepared):
            if waiter is not None and not waiter.done():
                waiter.set_result(None)
            return True
        if getattr(self, "_history_protocol", 0) == 3 and prepared.v3_dropped:
            if waiter is not None and not waiter.done():
                waiter.set_result(None)
            return True
        if gap is not None:
            self._transcript_gaps.add(gap)
        kind, key = prepared.kind, prepared.key
        frame = _Frame(
            payload=prepared.payload,
            size=prepared.size,
            kind=kind,
            key=key,
            enqueued_at=perf_counter(),
            waiters=[waiter] if waiter is not None else [],
            fragments=fragments,
        )

        if key[0] == "chat_response" and prepared.envelope:
            data = prepared.envelope.get("data")
            if isinstance(data, dict) and isinstance(data.get("type"), str) and data["type"] in _TERMINAL_CHAT_TYPES:
                from openprogram.runtime.events.turn_performance import delivery_ids

                frame.timing_ids = delivery_ids(data.get("session_id"), data.get("msg_id"))

        if kind == "append" and self._queue:
            merged = _merge_adjacent(self._queue[-1], frame)
            if merged is not None:
                queued_bytes = self._queue_bytes + merged.size - self._queue[-1].size
                counted_bytes = self._counted_bytes() + merged.size - self._queue[-1].size
                if counted_bytes <= NORMAL_QUEUE_BYTES:
                    self._queue_bytes = queued_bytes
                    self._queue[-1] = merged
                    self.coalesced += 1
                    self._wake.set()
                    return True

        row_session = self._row_session(frame)
        if row_session is not None:
            return self._enqueue_transcript(frame, row_session)

        if kind in {"replace", "snapshot", "control"}:
            execution = key[0] == "execution.updated" or key[:2] == ("chat_response", "execution.updated")
            for index in range(len(self._queue) - 1, -1, -1):
                queued = self._queue[index]
                if queued.kind == kind and queued.key == key:
                    self._remove_at(index)
                    frame.waiters = [*queued.waiters, *frame.waiters]
                    self.coalesced += 1
                    break
                # Replacing an execution update across a probe would also
                # reorder them, even when neither frame was prioritized.
                if execution and not _probe_can_pass(queued):
                    break

        if kind != "critical":
            if not self._takes(frame, paced):
                self.dropped += 1
                self._note_refusal(frame)
                if frame.waiters:
                    self._require_recovery()
                self._reject(frame, 1013)
                return False
        else:
            if not self._takes(frame, paced):
                self._evict_replaceable_for(frame.size)
                # A transcript gap inserted during eviction can itself overflow.
                if self._closing:
                    self._reject(frame, 1013)
                    return False
                if not self._takes(frame, paced):
                    self._note_refusal(frame)
                    self._require_recovery()
                    self._reject(frame, 1013)
                    return False
            # History is already paced by its producer. In particular,
            # refilling from the sender must not manufacture burst credit.
            if fragments is None and self._inflight is None and self._burst_frames < MAX_BURST_FRAMES:
                frame.burst = True
                self._burst_frames += 1

        # Never interrupt an in-flight write. Only independent heartbeats
        # can pass everything. A numbered probe may pass a trailing batch
        # of progress and history, never an acknowledgement or run event.
        index = len(self._queue)
        if kind == "control":
            index = 0
        elif getattr(self, "_history_protocol", 0) == 3 and _is_run_probe(prepared):
            while index and _probe_can_pass(self._queue[index - 1]):
                index -= 1
        frame.prioritized = index < len(self._queue)
        self._queue.insert(index, frame)
        self._queue_bytes += frame.size
        self._wake.set()
        return True

    @staticmethod
    def _limits(kind: str) -> tuple[int, int]:
        """(frames, bytes) that may wait for a frame of this kind to be queued."""
        if kind == "critical":
            return MAX_QUEUE_FRAMES, MAX_QUEUE_BYTES
        if kind == "control":
            return CONTROL_QUEUE_FRAMES, CONTROL_QUEUE_BYTES
        return NORMAL_QUEUE_FRAMES, NORMAL_QUEUE_BYTES

    def _takes(self, frame: _Frame, paced: bool) -> bool:
        """Whether the queue has room for this frame; notes one over the limit as the lone one."""
        frames, size = self._limits(frame.kind)
        if self._waiting_frames() >= frames:
            return False
        if self._counted_bytes() + frame.size <= size:
            return True
        # Nothing waits, or what waited has been sent: the client reads. The
        # send timeout ends the connection of one that stops at this frame.
        if (size < frame.size <= MAX_LONE_FRAME_BYTES and self._lone is None
                and (paced or not self._total_bytes())):
            self._lone = frame
            return True
        return False

    def _note_refusal(self, frame: _Frame) -> None:
        if self._counted_bytes() + frame.size > self._limits(frame.kind)[1]:
            _log.warning("refused a %s frame of %d bytes while %d bytes in %d frames wait for this client",
                         frame.key[0], frame.size, self._total_bytes(), self._waiting_frames())

    def _row_session(self, frame: _Frame) -> str | None:
        """Protocol 3 row deltas share recovery with their transcript view."""
        if frame.kind == "transcript":
            return frame.key[1]
        if (frame.kind == "append" and frame.key[1] in {"text", "thinking"}
                and getattr(self, "_history_protocol", 0) == 3):
            return frame.key[2] or None
        return None

    def _enqueue_transcript(self, frame: _Frame, session_id: str) -> bool:
        if session_id in self._transcript_gaps:
            self.dropped += 1
            self._resolve(frame)
            return True
        if (
            self._waiting_frames() >= NORMAL_QUEUE_FRAMES
            or self._counted_bytes() + frame.size > NORMAL_QUEUE_BYTES
        ):
            self._resolve(frame)
            self._collapse_to_gap(session_id)
            return True
        self._queue.append(frame)
        self._queue_bytes += frame.size
        self._wake.set()
        return True

    def _unaccount(self, frame: _Frame) -> None:
        self._queue_bytes -= frame.size
        self._burst_frames -= int(frame.burst)
        self._sent_one.set()
        if self._lone is frame:
            self._lone = None
        if frame.key[0] == "transcript_gap":
            self._transcript_gaps.discard(frame.key[1])

    def _remove_at(self, index: int) -> _Frame:
        frame = self._queue.pop(index)
        self._unaccount(frame)
        return frame

    def _discard_queued_rows(self, session_id: str) -> None:
        kept: list[_Frame] = []
        for frame in self._queue:
            if self._row_session(frame) == session_id:
                self._unaccount(frame)
                self.dropped += 1
                self._resolve(frame)
            else:
                kept.append(frame)
        self._queue = kept

    def _collapse_to_gap(self, session_id: str) -> None:
        """Replace a session's queued updates with the one frame that makes it read."""
        self._enqueue(prepare_frame({"type": "transcript_gap", "data": {"session_id": session_id}}))

    def _evict_replaceable_for(self, incoming_bytes: int) -> None:
        index = 0
        while (
            self._waiting_frames() >= MAX_QUEUE_FRAMES
            or self._counted_bytes() + incoming_bytes > MAX_QUEUE_BYTES
        ) and index < len(self._queue):
            frame = self._queue[index]
            if frame.kind == "critical":
                index += 1
                continue
            row_session = self._row_session(frame)
            if row_session is not None:
                self._collapse_to_gap(row_session)
                continue
            self._remove_at(index)
            self.dropped += 1
            self._reject(frame, 1013)

    def _clear_queue(self, code: int) -> None:
        self._closing = True
        self._parking.clear()
        self._transcript_gaps.clear()
        for frame in self._queue:
            self._reject(frame, code)
        self._queue.clear()
        self._burst_frames = 0
        self._queue_bytes = 0
        self._lone = None
        self._sent_one.set()
        self._wake.set()

    def _require_recovery(self) -> None:
        self.disconnect_reason = "queue_overflow"
        self.recovery_mode = "state_recovery_required"
        self._clear_queue(1013)
        if (self._sender_task is not None and self._sender_task is not asyncio.current_task()
                and not self._sender_task.done()):
            self._sender_task.cancel()
        self._close_task = self._loop.create_task(self._close_for_recovery())

    async def _close_for_recovery(self) -> None:
        try:
            await self._raw_websocket.close(
                code=1013, reason="state_recovery_required"
            )
        except Exception:
            # The socket may already be closed; recovery only needs it gone.
            _log.debug("websocket close for recovery failed", exc_info=True)

    async def _sender(self) -> None:
        try:
            while True:
                await self._wake.wait()
                self._wake.clear()
                if self._closing:
                    return
                while self._queue:
                    lone = self._queue[0] is self._lone
                    frame = self._remove_at(0)
                    if frame.fragments is not None and frame.waiters[0].done():
                        del frame
                        continue
                    self._inflight = frame
                    if lone:
                        self._lone = frame
                    started = perf_counter()
                    self.max_queue_wait_s = max(self.max_queue_wait_s, started - frame.enqueued_at)
                    try:
                        write = self._raw_websocket.send_text(frame.payload)
                        if frame.fragments is None:
                            await asyncio.wait_for(write, timeout=self._send_timeout_s)
                        else:
                            # No task hand-off per fragment on a writable socket.
                            # Slow writes still yield and have individual deadlines.
                            async with asyncio.timeout(self._send_timeout_s):
                                await write
                        elapsed = perf_counter() - started
                        self.max_send_s = max(self.max_send_s, elapsed)
                        _record_terminal_send(frame, started, elapsed, "completed")
                        if frame.prioritized:
                            self.priority_deliveries += 1
                        if frame.fragments is not None and not frame.waiters[0].done():
                            following = next(frame.fragments, None)
                            if following is not None:
                                # Charge only the new frame. Append behind any
                                # notifications that arrived during the write.
                                self._inflight = None
                                if not self._enqueue(following, frame.waiters[0], fragments=frame.fragments):
                                    self._reject(frame, 1013)
                                continue
                        self._resolve(frame)
                    except asyncio.CancelledError:
                        _record_terminal_send(frame, started, perf_counter() - started, "cancelled")
                        self._reject(frame, 1001)
                        raise
                    except Exception:
                        _record_terminal_send(frame, started, perf_counter() - started, "failed")
                        self.send_failures += 1
                        self.disconnect_reason = "send_failure"
                        self.recovery_mode = "state_recovery_required"
                        self._reject(frame, 1011)
                        self._clear_queue(1011)
                        try:
                            await self._raw_websocket.close(
                                code=1011, reason="state_recovery_required"
                            )
                        except Exception:
                            # The socket may already be closed; recovery only
                            # needs it gone.
                            _log.debug(
                                "websocket close after persistence failure failed", exc_info=True)
                        return
                    finally:
                        self._inflight = None
                        if self._lone is frame:
                            self._lone = None
                        self._sent_one.set()
                        del frame  # Do not retain a cancelled batch on an idle socket.
        except asyncio.CancelledError:
            return

    async def stop(self) -> None:
        self._clear_queue(1001)
        task = self._sender_task
        if task is not None and task is not asyncio.current_task() and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        close_task = self._close_task
        if close_task is not None and not close_task.done():
            await asyncio.gather(close_task, return_exceptions=True)

    @staticmethod
    def _resolve(frame: _Frame) -> None:
        for waiter in frame.waiters:
            if not waiter.done():
                waiter.set_result(None)

    def _waiting_frames(self) -> int:
        """How many frames wait because the peer has not taken the ones before.

        Critical frames posted while the event loop was held are queued in one
        of its turns, before the sender runs: their number says nothing about
        the peer. Exempt at most MAX_BURST_FRAMES until they are sent.
        The byte limit and per-write timeout still apply to all frames.
        """
        return len(self._queue) + int(self._inflight is not None) - self._burst_frames

    def _total_bytes(self) -> int:
        return self._queue_bytes + (
            self._inflight.size if self._inflight is not None else 0
        )

    def _counted_bytes(self) -> int:
        """What counts toward the byte limits: all but the frame that is over them by itself."""
        return self._total_bytes() - (self._lone.size if self._lone is not None else 0)

    @staticmethod
    def _reject(frame: _Frame, code: int) -> None:
        for waiter in frame.waiters:
            if not waiter.done():
                waiter.set_exception(WebSocketDisconnect(code))


def send_to_connection(
    ws: Any,
    payload: str | PreparedFrame,
    loop: asyncio.AbstractEventLoop | None,
) -> bool:
    """Thread-safe enqueue for managed sockets; retain test-double compatibility."""
    enqueue = getattr(ws, "enqueue_text_threadsafe", None)
    if callable(enqueue):
        return bool(enqueue(payload))
    if loop is None or loop.is_closed():
        return False
    raw = payload.payload if isinstance(payload, PreparedFrame) else payload
    try:
        asyncio.run_coroutine_threadsafe(ws.send_text(raw), loop)
    except Exception:
        return False
    return True
