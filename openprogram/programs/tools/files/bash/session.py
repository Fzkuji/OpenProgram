"""Command sessions shared by ``bash`` and ``write_stdin``, after Codex's unified exec.

A command runs under a managed-process supervisor. The call waits up to its
yield time; a command still running then keeps running in the background and
the reply carries its ``session_id``. ``write_stdin`` writes to that session,
interrupts it with ``\\x03`` or, with nothing to write, waits for more output.
At most 64 sessions run per conversation; starting another stops the least
recently used one outside the eight most recent.
"""
from __future__ import annotations

import codecs
from dataclasses import dataclass
import json
import logging
import time

_log = logging.getLogger(__name__)

from openprogram.host.processes import ProcessStore, channel, control, record_changes, scoped_records, start
from openprogram.host.processes.output import omitted
from openprogram.host.processes.store import LIVE, TERMINAL

# Codex unified_exec constants.
MIN_YIELD_TIME_MS = 250
MAX_YIELD_TIME_MS = 30_000
MIN_EMPTY_YIELD_TIME_MS = 5_000
MAX_EMPTY_YIELD_TIME_MS = 300_000
DEFAULT_WRITE_YIELD_TIME_MS = 250
MAX_SESSIONS = 64
PROTECTED_RECENT = 8
OUTPUT_MAX_BYTES = 1024 * 1024
INTERRUPT = "\x03"
# Ours: a command waits 30 s before it moves to the background.
DEFAULT_YIELD_TIME_MS = 30_000


class HeadTailBuffer:
    """Keeps the first and last half of ``OUTPUT_MAX_BYTES``; the middle is counted, not kept."""

    def __init__(self, max_bytes: int = OUTPUT_MAX_BYTES):
        self.head_budget = max_bytes // 2
        self.tail_budget = max_bytes - self.head_budget
        self.head = bytearray()
        self.tail = bytearray()
        self.omitted = 0
        self._markers: list[tuple[int, bytes]] = []

    def push(self, chunk: bytes, missing: int = 0) -> None:
        """``missing`` bytes were not kept in the record; ``chunk`` says so in their place."""
        if missing:
            self._markers.append((missing, omitted(missing)))
        room = self.head_budget - len(self.head)
        if room > 0:
            self.head += chunk[:room]
            chunk = chunk[room:]
        self.tail += chunk
        excess = len(self.tail) - self.tail_budget
        if excess > 0:
            del self.tail[:excess]
            self.omitted += excess

    def text(self) -> str:
        if not self.omitted:
            return bytes(self.head + self.tail).decode("utf-8", errors="replace")
        # A marker of the record that fell into the omitted middle counts here.
        omitted_bytes = self.omitted + sum(
            missing - len(marker) for missing, marker in self._markers
            if marker not in self.head and marker not in self.tail)
        return (bytes(self.head).decode("utf-8", errors="replace")
                + omitted(omitted_bytes).decode()
                + bytes(self.tail).decode("utf-8", errors="replace"))


@dataclass
class Reply:
    record: dict
    output: str
    wall_time: float
    note: str = ""

    @property
    def running(self) -> bool:
        return self.record["status"] in LIVE or self.record["status"] == "unknown"

    def text(self) -> str:
        record = self.record
        lines = [f"Wall time: {self.wall_time:.4f} seconds"]
        if self.running:
            lines.append(f"Process running with session ID {record['id']}")
        elif record["status"] == "exited":
            lines.append(f"Process exited with code {record['exit_code']}")
        else:
            lines.append(f"Process {record['status']} (exit code {record['exit_code']})")
        detached = 0 if self.running else record.get("detached") or 0
        if detached:
            lines.append(f"{detached} detached process{'es' if detached > 1 else ''} it started still "
                         f"run{'' if detached > 1 else 's'} in the background")
        if record.get("cwd"):
            lines.append("cwd=" + json.dumps(record["cwd"], ensure_ascii=False))
        if record.get("backend_id") not in (None, "local"):
            lines.append(f"backend={record['backend_id']}")
        if self.note:
            lines.append(self.note)
        lines.append("Output:")
        return "\n".join(lines) + "\n" + self.output


def clamp_exec_yield(value) -> int:
    value = DEFAULT_YIELD_TIME_MS if value is None else int(value)
    return max(MIN_YIELD_TIME_MS, min(MAX_YIELD_TIME_MS, value))


def clamp_write_yield(value, chars: str) -> int:
    if chars:
        value = DEFAULT_WRITE_YIELD_TIME_MS if value is None else int(value)
        return max(MIN_YIELD_TIME_MS, min(MAX_YIELD_TIME_MS, value))
    value = MIN_EMPTY_YIELD_TIME_MS if value is None else int(value)
    return max(MIN_EMPTY_YIELD_TIME_MS, min(MAX_EMPTY_YIELD_TIME_MS, value))


def collect(store: ProcessStore, process_id: str, yield_ms: int, started: float, *,
            stop_on_cancel: bool = False, on_update=None, stream_interval_s: float = 0.1) -> Reply:
    """Unread output until the command ends or the yield time passes.

    The wait sleeps until the supervisor rings (new output, a status), the
    supervisor ends, a stop is fired for this turn, the yield time passes or
    the doorbell's resync comes due; it never looks on a tick.

    Cancelling the turn ends the wait. A command still in its first wait is
    stopped with it, as a foreground command would be; a session the agent
    already left in the background keeps running.
    """
    from openprogram.host.cancellation import Cancelled, check_cancelled, on_cancel

    buffer = HeadTailBuffer()
    note = ""
    deadline = started + yield_ms / 1000
    pending_stream = bytearray()
    stream_decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    last_emit_at = 0.0
    max_stream_chunk = 8192

    def _flush_stream(*, force: bool = False) -> None:
        nonlocal last_emit_at
        if on_update is None or (not pending_stream and not force):
            return
        now = time.monotonic()
        if not force and (now - last_emit_at) < stream_interval_s and len(pending_stream) < max_stream_chunk:
            return
        raw = bytes(pending_stream)
        pending_stream.clear()
        text = stream_decoder.decode(raw, final=force)
        if not text:
            return
        last_emit_at = now
        try:
            on_update(text)
        except Exception:
            _log.debug("bash live stream callback raised", exc_info=True)

    # Subscribed before the first read, so no ring between them is missed.
    with channel.Watch(store.get(process_id)) as watch:
        stop_waking = on_cancel(watch.wake)
        try:
            while True:
                try:
                    check_cancelled()
                except Cancelled:
                    if not stop_on_cancel:
                        raise
                    control(store, process_id, "stop")
                    stop_on_cancel = False
                    note = "Cancelled; the command was stopped"
                    deadline = time.monotonic() + 5
                chunk, lost = store.take(process_id)
                buffer.push(chunk, lost)
                if chunk and on_update is not None:
                    pending_stream.extend(chunk)
                    _flush_stream(force=False)
                record = store.get(process_id)
                if record["status"] in LIVE and watch.ended and record.get("supervisor_pid"):
                    # Its supervisor ended without writing the command's end.
                    record_changes.supervisor_gone(store, process_id, record["supervisor_pid"])
                    record = store.get(process_id)
                if record["status"] in TERMINAL:
                    # The supervisor appends the last output before the final status.
                    chunk, lost = store.take(process_id)
                    buffer.push(chunk, lost)
                    if chunk and on_update is not None:
                        pending_stream.extend(chunk)
                    _flush_stream(force=True)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0 or (watch.ended and record["status"] == "unknown"):
                    _flush_stream(force=True)
                    break
                watch.wait(min(remaining, channel.RESYNC_SECONDS))
        finally:
            _flush_stream(force=True)
            stop_waking()
    fields = {"last_used": time.time()}
    if record["status"] in TERMINAL:
        fields["reported"] = True
    record = store.update(process_id, **fields)
    return Reply(record, buffer.text(), time.monotonic() - started, note)


def make_room(store: ProcessStore, session_id: str) -> str:
    """Stop the least recently used session when the conversation has 64 running."""
    if store.live_count(session_id) < MAX_SESSIONS:
        return ""
    running = [item for item in scoped_records(store, session_id) if item["status"] in LIVE]
    if len(running) < MAX_SESSIONS:
        return ""
    recent = sorted(running, key=lambda item: item.get("last_used") or item["started_at"], reverse=True)
    protected = {item["id"] for item in recent[:PROTECTED_RECENT]}
    victim = next(item for item in reversed(recent) if item["id"] not in protected)
    store.update(victim["id"], reported=True)
    control(store, victim["id"], "stop")
    return f"Stopped session {victim['id']} ({victim['command'][:80]}): at most {MAX_SESSIONS} commands run at once"


def run(command: str, *, cwd: str | None, run_command: str, tty: bool, yield_ms: int,
        shown_cwd: str | None = None, title: str | None = None, on_update=None) -> Reply:
    from openprogram.host.processes import current_owner

    session_id, _, _ = current_owner()
    with ProcessStore().held() as store:
        return _run(store, session_id, command, cwd=cwd, run_command=run_command, tty=tty, yield_ms=yield_ms,
                    shown_cwd=shown_cwd, title=title, on_update=on_update)


def _run(store: ProcessStore, session_id: str, command: str, *, cwd, run_command, tty, yield_ms,
         shown_cwd, title, on_update) -> Reply:
    note = make_room(store, session_id)
    started = time.monotonic()
    record = start(command, cwd=cwd, store=store, tty=tty, run_command=run_command)
    if record["status"] in {"failed", "unknown"}:
        reason = record.get("last_line")
        raise RuntimeError(f"command launch {record['status']}{f' {reason}' if reason else ''}")
    if shown_cwd != record.get("cwd"):
        store.update(record["id"], cwd=shown_cwd)
    if isinstance(title, str) and title.strip():
        store.update(record["id"], title=title.strip()[:120])
    reply = collect(store, record["id"], yield_ms, started, stop_on_cancel=True, on_update=on_update)
    if reply.running:
        reply.record = store.update(record["id"], background=True)
    else:
        # Its whole output is in this reply; only background sessions are kept.
        store.remove(record["id"])
    unconfined = ""
    if record.get("backend_id") == "local" and not record.get("sandboxed"):
        from openprogram.host.sandbox import unconfined_note
        unconfined = unconfined_note()
    reply.note = "\n".join(filter(None, (note, unconfined, reply.note)))
    return reply


def find(store: ProcessStore, process_id: str) -> dict | None:
    from openprogram.host.processes import current_owner

    session_id, _, _ = current_owner()
    record = store.get(process_id)
    if record is not None and record["session_id"] == session_id:
        return record
    # A sub-agent's command belongs to this conversation through its execution.
    return next((item for item in scoped_records(store, session_id) if item["id"] == process_id), None)


def write(process_id: str, chars: str, yield_ms: int | None) -> Reply:
    with ProcessStore().held() as store:
        return _write(store, process_id, chars, yield_ms)


def _write(store: ProcessStore, process_id: str, chars: str, yield_ms: int | None) -> Reply:
    record = find(store, process_id)
    if record is None:
        raise LookupError(f"no command session {process_id} in this conversation")
    started = time.monotonic()
    if chars and record["status"] in LIVE:
        if record.get("tty"):
            control(store, process_id, "write", chars)
        elif chars == INTERRUPT:
            control(store, process_id, "interrupt")
        else:
            raise ValueError("stdin is closed for this session: it was started without tty. "
                             "Send \\x03 to interrupt it, or rerun the command with tty=true to type into it.")
    return collect(store, process_id, clamp_write_yield(yield_ms, chars), started)


def sandbox_denial(reply: Reply) -> str:
    """The sandbox explanation when a sandboxed command most likely failed on it."""
    record = reply.record
    if not record.get("sandboxed") or record["status"] not in TERMINAL:
        return ""
    from openprogram.host import sandbox

    exit_code = record["exit_code"] or 0
    if sandbox.is_network_denial(exit_code, reply.output, "", sandboxed=True):
        return sandbox.network_denial_text()
    if sandbox.is_host_service_denial(
        exit_code, reply.output, "", sandboxed=True, allow_zero_exit=True,
    ):
        return sandbox.host_service_denial_text()
    if not sandbox.is_sandbox_denial(exit_code, reply.output, "", sandboxed=True):
        return ""
    hit = sandbox.match_deny_read(f"{record['command']}\n{reply.output}")
    return sandbox.named_denial_text(*(hit or (None, None)))
