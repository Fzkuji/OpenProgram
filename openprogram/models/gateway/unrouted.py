"""An agent's turn the gateway holds before routing it: shown, then answered, never held in silence.

After yetone/magpie ``internal/gateway/unrouted.go`` (MIT License, Copyright
(c) yetone; heyusaku6 on X: Codex waited over ten minutes on a request the
Routing page never showed, as a request shows there once a route is begun
for it). Whatever holds a turn before its route begins (reading its body, a
lock, a wait with no end) held it with no sign.

So a turn with no route begun for it (:func:`watch`) is shown on the
routing trace as routing once it has waited :data:`SHOW`, under the
provider ``openprogram``; it goes again once its own route begins
(:func:`routed`). It is answered with an error once it has spent
:data:`UNKNOWN` in no wait the gateway knows of, or :data:`MOST` in all,
and the handler serving it is cancelled, so what waits on it lets go. The
known waits are its body arriving (``body``) and those a part of the
gateway names (:func:`note_wait`). A body still arriving earns time at
:data:`UPLOAD_RATE` for the bytes read, :data:`UPLOAD_GRACE` at most, and a
request stopped while its client was still sending it is answered 408, the
time its client's; any other, 504. A report of where it stood (its
handler's stack first, then every thread's) is saved in the gateway's
``held`` folder, its file named on the route, and logged.

Masking (magpie ``noteMasking``): unless request redaction
(``privacy.redact_requests``) is off the gateway masks a turn before it routes
it (``masking.py``). Masking's time counts toward neither limit: it is a
known wait, and taken off the time held as well, so a large request
being masked is never stopped for it; what isn't masking still has
:data:`MOST`. The route that shows it says so while it lasts
(``Route.masking``), and one stopped while it was being masked says that.

Watched are the turns: Chat Completions, Responses, Messages, Gemini's
``generateContent`` and Codex's own backend. A model list, a compaction,
an MCP or search call is not a turn.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

_log = logging.getLogger(__name__)

#: How long a held turn waits before it is shown as routing (magpie ``unroutedShow``).
SHOW = 15.0
#: How long it may spend in no known wait (``unroutedUnknown``).
UNKNOWN = 30.0
#: How long it may be held in all, earned upload time aside (``unroutedMost``).
MOST = 120.0
#: Upload time earned per byte read (``unroutedUploadRate``), and its most (``unroutedUploadGrace``).
UPLOAD_RATE = 32 << 10
UPLOAD_GRACE = 480.0
#: How many held reports are kept.
REPORTS_KEPT = 20
#: The least time between two dumps of every thread to the log.
DUMP_EVERY = 600.0

_WATCHED = ("/v1/chat/completions", "/chat/completions", "/v1/responses", "/responses", "/v1/messages",
            "/messages")


def watched(path: str) -> bool:
    """Whether a request to ``path`` is an agent's turn (magpie ``unroutedWatched``)."""
    rest = path.split("/gateway", 1)[-1] if path.startswith("/gateway") else path
    if any(rest.endswith(end) for end in _WATCHED):
        return True
    return "/v1beta/models/" in rest and rest.endswith((":generateContent", ":streamGenerateContent"))


@dataclass
class _Kind:
    kind: str
    n: int = 0
    since: float = 0.0
    spent: float = 0.0


@dataclass
class Hold:
    """One watched turn's watch (magpie ``unroutedHold``)."""

    path: str
    agent: str
    session: str
    content_length: int
    start: float = field(default_factory=time.monotonic)
    asked: str = ""
    done: bool = False          # its own route begun, or the handler returned
    ended: bool = False         # answered by the gateway
    shown: Any = None           # the route that shows it while it waits
    body_read: int = 0
    body_last: float = 0.0
    body_ended: bool = False
    waits: int = 0
    since: float = 0.0
    excused: float = 0.0
    masking: int = 0            # maskings under way (note_masking)
    msince: float = 0.0
    mexcused: float = 0.0       # time spent masking, none of it held
    kinds: list[_Kind] = field(default_factory=list)
    task: Optional[asyncio.Task] = None
    _lock: threading.Lock = field(default_factory=threading.Lock)

    # the waits it is known to be in

    def wait(self, kind: str) -> Callable[[], None]:
        """Begin a known wait of ``kind``; the function it answers ends it, once."""
        now = time.monotonic()
        with self._lock:
            if self.waits == 0:
                self.since = now
            self.waits += 1
            found = next((k for k in self.kinds if k.kind == kind), None) if kind else None
            if kind and found is None:
                found = _Kind(kind)
                self.kinds.append(found)
            if found is not None:
                found.n += 1
                if found.n == 1:
                    found.since = now
        ended = [False]

        def done() -> None:
            if ended[0]:
                return
            ended[0] = True
            later = time.monotonic()
            with self._lock:
                if found is not None:
                    found.n -= 1
                    if found.n == 0:
                        found.spent += later - found.since
                self.waits -= 1
                if self.waits == 0:
                    self.excused += later - self.since
        return done

    def unknown_for(self, now: float) -> float:
        """How long it has been held in no known wait."""
        with self._lock:
            held = now - self.start - self.excused
            if self.waits:
                held -= now - self.since
        return held

    def held_for(self, now: float) -> float:
        """How long it has been held other than masking, less the upload
        time its body earned (magpie ``unmaskedLocked``)."""
        with self._lock:
            held = now - self.start - self.mexcused
            if self.masking:
                held -= now - self.msince
            body = next((k for k in self.kinds if k.kind == "body"), None)
            if body is not None:
                spent = body.spent + (now - body.since if body.n else 0.0)
                earned = min(self.body_read, int(UPLOAD_GRACE) * UPLOAD_RATE) / UPLOAD_RATE
                held -= min(spent, earned)
        return held

    def in_body(self) -> bool:
        with self._lock:
            return any(k.kind == "body" and k.n > 0 for k in self.kinds)

    def body_arriving(self) -> bool:
        """Its handler began reading the body and its end hasn't come."""
        if self.content_length == 0 or self.body_ended:
            return False
        if self.content_length > 0 and self.body_read >= self.content_length:
            return False
        with self._lock:
            return any(k.kind == "body" for k in self.kinds)

    def body_said(self) -> str:
        """How much of the body had come, and when the last of it did."""
        of = f" of {_bytes(self.content_length)}" if self.content_length > 0 else ""
        if not self.body_read:
            return "none" + of
        return f"{_bytes(self.body_read)}{of}, the last {time.monotonic() - self.body_last:.1f}s ago"

    def waits_said(self) -> str:
        now = time.monotonic()
        with self._lock:
            parts = [f"{k.kind} {k.spent + (now - k.since if k.n else 0.0):.1f}s" + (" (now)" if k.n else "")
                     for k in self.kinds]
        return ("; in known waits: " + ", ".join(parts)) if parts else ""


_hold: contextvars.ContextVar[Optional[Hold]] = contextvars.ContextVar("gateway_unrouted", default=None)


def current() -> Optional[Hold]:
    """The watch of the request this task serves, ``None`` for none (or after it routed)."""
    hold = _hold.get()
    return hold if hold is not None and not hold.done else None


def note_asked(model: str) -> None:
    """Name the model the held request asked for, for the route that shows it."""
    hold = current()
    if hold is not None:
        hold.asked = str(model or "")


def note_wait(kind: str) -> Callable[[], None]:
    """The held request is in a wait the gateway knows of until the function
    it answers is called: its time counts toward :data:`MOST` alone."""
    hold = current()
    return hold.wait(kind) if hold is not None else (lambda: None)


def note_masking() -> Callable[[], None]:
    """The held request is being masked until the function it answers is
    called (magpie ``noteMasking``): a known wait whose time counts toward
    neither :data:`UNKNOWN` nor :data:`MOST`."""
    hold = current()
    if hold is None:
        return lambda: None
    waited = hold.wait("masking")
    with hold._lock:
        if hold.masking == 0:
            hold.msince = time.monotonic()
        hold.masking += 1
    _say_masking(hold)
    ended = [False]

    def done() -> None:
        if ended[0]:
            return
        ended[0] = True
        with hold._lock:
            hold.masking -= 1
            if hold.masking == 0:
                hold.mexcused += time.monotonic() - hold.msince
        waited()
        _say_masking(hold)
    return done


def _say_masking(hold: Hold) -> None:
    """The route that shows it says whether it is being masked now."""
    shown = hold.shown
    if shown is None:
        return
    from . import trace
    masking = hold.masking > 0

    def change(route: Any) -> None:
        route.masking = masking
    trace.default.update(shown, change)


def routed() -> None:
    """The request's own route is begun: the one that showed it goes, and it
    is watched no longer (magpie ``routed``)."""
    hold = _hold.get()
    if hold is None or hold.done:
        return
    with hold._lock:
        hold.done = True
        shown, hold.shown = hold.shown, None
    if shown is not None and not hold.ended:
        from . import trace
        trace.default.drop(shown)


def _bytes(n: int) -> str:
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MB"
    if n >= 1 << 10:
        return f"{n / (1 << 10):.1f} KB"
    return f"{n} bytes"


def _show(hold: Hold) -> None:
    from . import trace
    if hold.shown is not None or hold.done or hold.ended:
        return
    wall = time.time() - (time.monotonic() - hold.start)
    hold.shown = trace.default.begin(hold.agent, hold.asked, "openprogram", session=hold.session, now=wall)
    if hold.masking:
        _say_masking(hold)


def held_dir() -> Path:
    """Where the reports of turns held too long are saved."""
    from .keys import gateway_dir
    return gateway_dir() / "held"


def _stacks(hold: Hold) -> tuple[str, str]:
    """Where its handler stood (its own stack), and every thread's."""
    own = ""
    if hold.task is not None:
        frames = hold.task.get_stack(limit=40)
        own = "".join(traceback.format_list(traceback.extract_stack(frames[-1]))) if frames else ""
    threads = []
    names = {t.ident: t.name for t in threading.enumerate()}
    for ident, frame in sys._current_frames().items():  # noqa: SLF001 - the report's whole point
        threads.append(f"thread {names.get(ident, ident)}:\n" + "".join(traceback.format_stack(frame)))
    return own, "\n".join(threads)


_last_dump = [0.0]


def _report(hold: Hold, held: float, status: int, said: str) -> tuple[str, str]:
    """The report of where it was held, saved; its file name, and the stacks
    for the log (every thread's at most once in :data:`DUMP_EVERY`)."""
    own, every = _stacks(hold)
    text = (f"OpenProgram's gateway held {hold.path} for {hold.asked or '?'} from {hold.agent or '?'} "
            f"{held:.0f}s before routing it,{said}{hold.waits_said()}; stopped with {status}.\n\n"
            f"Where the request itself stood:\n{own or '(not known)'}\n\nEvery thread:\n{every}\n")
    name = ""
    try:
        from openprogram.host._platform.filesystem import replace_file
        folder = held_dir()
        folder.mkdir(parents=True, exist_ok=True)
        name = f"held-{time.strftime('%Y%m%d-%H%M%S')}-{id(hold) & 0xffff:04x}.txt"
        part = folder / (name + ".part")
        part.write_text(text, encoding="utf-8")
        replace_file(part, folder / name)
        for old in sorted(folder.glob("held-*.txt"))[:-REPORTS_KEPT]:
            old.unlink(missing_ok=True)
    except OSError:
        _log.debug("held report not saved", exc_info=True)
        name = ""
    now = time.monotonic()
    dump = ""
    if not _last_dump[0] or now - _last_dump[0] >= DUMP_EVERY:
        _last_dump[0] = now
        dump = "; every thread:\n" + every
    return name, f"; standing at:\n{own}{dump}" if own else dump


def message(held: float, *, body: str = "", masking: bool = False) -> str:
    """The error of a turn held ``held`` seconds before routing (magpie
    ``unroutedMsg``, ``unroutedBodyMsg``); ``masking``: one being masked then."""
    where = f"the newest file in {held_dir()}"
    tail = ("If it keeps happening, report it with the report OpenProgram saved of where it was held: "
            f"{where}.")
    if body:
        return (f"OpenProgram stopped this request after {held:.0f}s because its body was still arriving from "
                f"the client (read: {body}), before it could be routed to any provider. The upload exhausted "
                "its time allowance (32 KiB/s with a two-minute grace period, at most eight additional "
                "minutes). Check the connection or proxy to OpenProgram, or compact the conversation and "
                f"reduce inline images before retrying. {tail}")
    if masking:
        return (f"OpenProgram held this request for {held:.0f}s while masking it (Settings, Privacy), before "
                f"routing it to any provider, so it was stopped rather than left waiting. Send it again. {tail}")
    return (f"OpenProgram held this request for {held:.0f}s without routing it to any provider, so it was "
            f"stopped rather than left waiting. Send it again. {tail}")


def _wrap_body(request: Any, hold: Hold) -> None:
    """Its body's reads, a known wait, however much of it is read where."""
    receive = getattr(request, "_receive", None)
    if receive is None:
        return

    async def counted() -> Any:
        done = hold.wait("body")
        try:
            message_ = await receive()
        finally:
            done()
        if message_.get("type") == "http.request":
            chunk = message_.get("body") or b""
            if chunk:
                hold.body_read += len(chunk)
                hold.body_last = time.monotonic()
            if not message_.get("more_body"):
                hold.body_ended = True
        elif message_.get("type") == "http.disconnect":
            hold.body_ended = True
        return message_
    request._receive = counted  # noqa: SLF001 - Starlette reads the body through it


async def watch(request: Any, agent: str, handler: Callable[[], Awaitable[Any]],
                answer: Callable[[int, str], Any]) -> Any:
    """Serve a turn with ``handler()``, watched until its route begins or it
    returns: shown after :data:`SHOW`, answered with ``answer(status,
    message)`` (the protocol's error) once held too long (module docstring)."""
    path = str(getattr(getattr(request, "url", None), "path", "") or "")
    if not watched(path):
        return await handler()
    from . import trace
    try:
        length = int(request.headers.get("content-length") or -1)
    except ValueError:
        length = -1
    hold = Hold(path=path, agent=agent, session=trace.session_of(request.headers), content_length=length)
    _wrap_body(request, hold)
    token = _hold.set(hold)
    try:
        task = asyncio.ensure_future(handler())
    finally:
        _hold.reset(token)
    hold.task = task
    try:
        while True:
            now = time.monotonic()
            steps = [UNKNOWN - hold.unknown_for(now), MOST - hold.held_for(now)]
            if hold.shown is None:
                steps.append(SHOW - (now - hold.start))
            await asyncio.wait({task}, timeout=max(min(steps), 0.05))
            if task.done() or hold.done:
                break
            now = time.monotonic()
            if hold.shown is None and now - hold.start >= SHOW:
                _show(hold)
            unknown = hold.unknown_for(now) >= UNKNOWN
            if unknown or hold.held_for(now) >= MOST:
                return _give_up(hold, unknown, answer)
    except asyncio.CancelledError:
        task.cancel()
        raise
    finally:
        if task.done() or hold.ended:
            with hold._lock:
                hold.done = True
                shown, hold.shown = hold.shown, None
            if shown is not None and not hold.ended:
                # answered with no route of its own: the ledger's, as before
                trace.default.drop(shown)
    return await task


def _give_up(hold: Hold, unknown: bool, answer: Callable[[int, str], Any]) -> Any:
    """Answer the request with an error, cancel its handler, and say on its
    route and in the log what held it (magpie ``giveUp``)."""
    from . import trace
    held = time.monotonic() - hold.start
    masking = hold.masking > 0
    status, said, body = 504, " not masking it", ""
    if unknown:
        said = f" {UNKNOWN:.0f}s of it in no wait OpenProgram knows of"
    elif masking:
        said = " masking it"
    elif hold.in_body() or hold.body_arriving():
        # the client was still sending it: a 408 says whose the time was
        body = hold.body_said()
        status, said = 408, f" its body still arriving ({body})"
    text = message(held, body=body, masking=masking)
    name, stacks = _report(hold, held, status, said)
    hold.ended = True
    if hold.shown is None:
        _show(hold)
    shown = hold.shown
    hold.done = True
    if shown is not None:
        def change(route: Any) -> None:
            route.held = name
        trace.default.update(shown, change)
        trace.default.finish(shown, status, text)
    if hold.task is not None:
        hold.task.cancel()
    saved = f"; its report is {held_dir() / name}" if name else "; its report could not be saved"
    _log.warning("gateway: %s for %s from %s held %.0fs before routing,%s%s; stopped with %d%s%s", hold.path,
                 hold.asked or "?", hold.agent or "?", held, said, hold.waits_said(), status, saved, stacks)
    return answer(status, text)


__all__ = ["MOST", "SHOW", "UNKNOWN", "Hold", "current", "held_dir", "message", "note_asked", "note_masking",
           "note_wait", "routed", "watch", "watched"]
