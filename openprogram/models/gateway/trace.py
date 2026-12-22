"""The gateway's routing trace: what became of each request an agent sent, as it went.

After yetone/magpie ``internal/gateway/trace.go``, ``session_route.go``,
``route_events.go``, ``media_route.go`` and ``nettrace.go`` (MIT License,
Copyright (c) yetone).

Each request that :func:`open_traced` opens is a route: the agent, its
session (the header it names one in, :func:`session_of`), the model and
reasoning it asked for, then each try (the first, and one after every
``retry`` the provider path sent: a key or a way of the company that
refused it, a limit waited out), when its first content came, and how it
ended. The usage hook adds what the ledger records of it: the model that
answered, the credential (account) it went on, its tokens. Nothing is
worked out again afterwards; the trace keeps the last :data:`KEEP` routes,
in memory, in the serving process.

Three readers, each told what magpie's are:

* :func:`state` is the whole trace (``GET …/openprogram/trace``), changes
  after a seq, waited for up to 25 s; it names accounts, so the route
  answers this computer alone.
* :func:`session_latest` is a session's latest route (``…/openprogram/route``),
  :func:`session_route` its agent-facing shape; ``after`` and ``wait`` wait
  for it to change.
* the route-events feed (:func:`activity_snapshot`, :func:`activity_after`)
  tells each change of each request (started, a try out, first content, a
  try done, done, dropped) by an allow list of fields: the route's id, its
  agent, provider and model, never its session or account.

A request the chat path doesn't carry (an image, an embedding, a rerank, a
video's start, speech, a transcription) is a route too (:class:`SideRoute`,
magpie ``sideRoute``): one try, ended as the request ends, so the trace
lists every request the usage ledger does.

A try's time up to its reply is split as far as this process sees it
(magpie ``TryNet``): ``own``, the gateway's, from the try's start to its
request going out (before one goes out, from the request's start to the
try's); ``head``, from the try's start to the reply's headers (to its first
content when no request was timed). A request the provider path or a side
request sends through a managed HTTP transport, sync or async
(``host/security/safe_http.py`` ``observing_network``: the OpenAI,
Anthropic, Responses and Codex SDKs' shared client, the Gemini SDK's
injected clients and the Gemini CLI path, the media calls) adds the
network's part: ``dns`` (the transport's own resolution, which the socket
then uses), ``connect``, ``tls``, ``send``, ``wait`` (the vendor's, from the
request written to its reply's headers), ``reused`` and ``proxied``, and
``asks``/``before``, the requests made on the way (a sign-in refreshed, a
retry) and the time before the last. A request sent some other way is timed
by its sender (``safe_http.tell_network``), as magpie's ``codex_socket.go``
tells its client trace: a Codex turn on the WebSocket (its dial's ``dns``,
``connect`` and ``tls``, the handshake's round trip as ``pool``, the
message's ``send`` and the ``wait`` to the first frame; a kept socket's turn
``reused``). A Bedrock request goes through a managed client (botocore's
``before-send``, ``managed_client.py``) and is timed as the rest. A Claude plan run by ``claude`` has none, as
magpie's has none for a try Claude Code's own run sent (``nettrace.go``
``sentBy``).
"""
from __future__ import annotations

import asyncio
import contextvars
import itertools
import os
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional

#: How many requests the trace keeps (magpie ``traceKeep``).
KEEP = 60
#: How many changes the route-events feed keeps for a reader that fell behind (``routeEventsKeep``).
EVENTS_KEEP = 512
#: The longest one ask of a session's route waits (``routeWaitMax``).
ROUTE_WAIT_MAX = 60.0
#: How long a waiting trace read waits for a change (magpie's long poll).
TRACE_WAIT = 25.0
#: The session header OpenProgram's gateway reads first (magpie ``SessionHeader``).
SESSION_HEADER = "x-openprogram-session"
#: The headers an agent names its own session in (magpie ``sessionHeaders``).
SESSION_HEADERS = ("x-opencode-session", "x-session-affinity", "x-session-id", "session_id", "session-id",
                   "x-claude-code-session-id", "x-conversation-id", "x-deepseek-harness-session-id",
                   "x-grok-session-id")
_GROK = "x-grok-session-id"

# Phases a request is in, as the feed tells them (magpie ``phase*``).
STARTED, ATTEMPT, RESPONDING, TRY_DONE, DONE, DROPPED = (
    "started", "attempt", "responding", "attempt_done", "done", "dropped")
#: The phase of a request while it is masked before routing (magpie ``phaseRedact``).
REDACT = "redact"
#: The status of a request its agent went away from (magpie ``usage.CanceledBy``): no failure.
CANCELED = 499


def stamp(ts: Optional[float]) -> Optional[str]:
    """``ts`` as RFC 3339 in UTC, as magpie's JSON times are."""
    if not ts:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def session_of(headers: Any) -> str:
    """The session a request names, ``""`` for none (magpie ``sessionOf``):
    OpenProgram's header, else the one the agent names itself; Grok's summary
    after a turn (a conv id of its own) names none."""
    for name in (SESSION_HEADER, *SESSION_HEADERS):
        value = str(headers.get(name) or "").strip()
        if value and name == _GROK:
            conv = str(headers.get("x-grok-conv-id") or "").strip()
            if conv and conv != value:
                value = ""
        if value:
            return value[:128]
    return ""


def subagent_of(headers: Any) -> str:
    """The Claude Code subagent a request is of (magpie ``subagentOf``); its
    session header stays the conversation's."""
    return str(headers.get("x-claude-code-agent-id") or "").strip()[:128]


def _ms(since: float, now: float) -> int:
    return max(0, int(round((now - since) * 1000)))


@dataclass
class Try:
    """One way the request was sent: the first, and one after each retry."""

    id: int
    model: str                  # provider/model
    effort: str = ""
    start: float = 0.0
    done: bool = False
    status: int = 0
    fail: str = ""
    ms: int = 0
    ttft: int = 0
    first_ms: int = 0           # first content while it still streams (the feed's)
    served: str = ""            # provider/model the usage record says answered
    account: str = ""           # the credential it went on
    own: Optional[float] = None
    head: Optional[float] = None
    net: dict[str, Any] = field(default_factory=dict)   # the managed transport's timing (magpie TryNet)
    out_at: Optional[float] = None                     # when its first request went out

    def wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": str(self.id), "model": self.model, "start": stamp(self.start),
                               "done": self.done}
        for name in ("effort", "fail", "served", "account"):
            if getattr(self, name):
                out[name] = getattr(self, name)
        for name in ("status", "ms", "ttft"):
            if getattr(self, name):
                out[name] = getattr(self, name)
        net = {k: v for k, v in (("own", self.own), ("head", self.head)) if v is not None}
        net.update(self.net)
        if net:
            out["net"] = net
        return out


@dataclass
class Route:
    """One request's way through the gateway."""

    id: int
    time: float
    agent: str
    model: str                  # as the agent asked, provider/model
    provider: str
    effort: str = ""
    session: str = ""
    sub: str = ""
    seq: int = 0
    tries: list[Try] = field(default_factory=list)
    done: bool = False
    status: int = 0
    error: str = ""
    ms: int = 0
    ttft: int = 0
    tokens: int = 0
    output: int = 0
    served: str = ""
    kind: str = ""              # a side request's: image, embedding, rerank, video, speech, transcription
    turn: str = ""              # Codex's turn id, which an image its tool draws names
    held: str = ""              # the report of a request held too long before routing (unrouted.py)
    masking: bool = False       # being masked before it is routed (unrouted.note_masking)
    off_feed: bool = False

    @property
    def failed(self) -> bool:
        return (self.status >= 400 or bool(self.error)) and self.status != CANCELED

    def wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"seq": self.seq, "id": self.id, "time": stamp(self.time), "agent": self.agent,
                               "model": self.model, "provider": self.provider,
                               "tries": [t.wire() for t in self.tries], "done": self.done}
        for name in ("session", "sub", "effort", "error", "served", "kind", "held", "masking"):
            if getattr(self, name):
                out[name] = getattr(self, name)
        for name, key in (("status", "status"), ("ms", "ms"), ("ttft", "ttft"), ("tokens", "tokens"),
                          ("output", "out")):
            if getattr(self, name):
                out[key] = getattr(self, name)
        if self.done and self.status == CANCELED:
            out["canceled"] = True
        return out


class Trace:
    """The routes of this process's gateway, and the feed of their changes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._routes: list[Route] = []
        self._ids = itertools.count(1)
        self.seq = 0
        self.totals = {"requests": 0, "rerouted": 0, "errors": 0}
        self._epoch = secrets.token_hex(8)
        self._feed_seq = 0
        self._feed: list[Optional[dict[str, Any]]] = [None] * EVENTS_KEEP
        self._waiters: set[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()

    # recording

    def begin(self, agent: str, model: str, provider: str, *, effort: str = "", session: str = "",
              sub: str = "", kind: str = "", turn: str = "", now: Optional[float] = None) -> Route:
        now = time.time() if now is None else now
        with self._lock:
            route = Route(id=next(self._ids), time=now, agent=agent, model=model, provider=provider,
                          effort=effort, session=session, sub=sub, kind=kind, turn=turn)
            self._routes.append(route)
            while len(self._routes) > KEEP:
                gone = self._routes.pop(0)
                if not gone.done:
                    self._dropped(gone)
            self._changed(route, None)
        self._wake()
        return route

    def update(self, route: Route, change: Callable[[Route], None]) -> None:
        """Apply ``change`` to ``route`` and tell its readers."""
        with self._lock:
            before = activity_of(route)
            change(route)
            self._changed(route, before)
        self._wake()

    def start_try(self, route: Route, model: str, effort: str = "", now: Optional[float] = None) -> None:
        now = time.time() if now is None else now

        def change(r: Route) -> None:
            if r.tries and not r.tries[-1].done:
                return
            own = (now - r.tries[-1].start) * 1000 if r.tries else (now - r.time) * 1000
            r.tries.append(Try(id=len(r.tries) + 1, model=model, effort=effort, start=now,
                               own=round(max(0.0, own), 1)))
        self.update(route, change)

    def retried(self, route: Route, why: str, now: Optional[float] = None) -> None:
        """The try under way failed and the request is sent again: it ends with
        ``why``, and a try of the same model starts (magpie: each failed try was
        fallen over from)."""
        now = time.time() if now is None else now

        def change(r: Route) -> None:
            if not r.tries:
                return
            last = r.tries[-1]
            if not last.done:
                last.done, last.fail, last.ms = True, why or "retried", _ms(last.start, now)
            self.totals["rerouted"] += 1
            r.tries.append(Try(id=len(r.tries) + 1, model=last.model, effort=last.effort, start=now))
        self.update(route, change)

    def first_content(self, route: Route, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now

        def change(r: Route) -> None:
            if not r.ttft:
                r.ttft = max(1, _ms(r.time, now))
            if r.tries and not r.tries[-1].done and not r.tries[-1].first_ms:
                last = r.tries[-1]
                last.first_ms = max(1, _ms(last.start, now))
                if "head" not in last.net:
                    last.head = round(max(0.0, (now - last.start) * 1000), 1)
        self.update(route, change)

    def network(self, route: Route, timing: Any) -> None:
        """A request of the try under way went out and its reply's headers
        came (magpie ``netTrace.timing``): the last one's network times, how
        many went, and the time before the last."""
        def change(r: Route) -> None:
            if not r.tries or r.tries[-1].done:
                return
            last = r.tries[-1]
            started = float(getattr(timing, "started", 0.0) or time.time())
            asks = int(last.net.get("asks", 0)) + 1
            if last.out_at is None:
                last.out_at = started
                last.own = round(max(0.0, (started - last.start) * 1000), 1)
            net: dict[str, Any] = {"asks": asks}
            if asks > 1:
                net["before"] = round(max(0.0, (started - last.out_at) * 1000), 1)
            for name in ("dns", "connect", "tls", "pool", "send", "wait"):
                value = getattr(timing, name, None)
                if value is not None:
                    net[name] = value
            head = getattr(timing, "head", None)
            if head is not None:
                net["head"] = round(max(0.0, (started - last.start) * 1000) + float(head), 1)
            for name in ("reused", "proxied"):
                if getattr(timing, name, False):
                    net[name] = True
            last.net = net
        self.update(route, change)

    def used(self, route: Route, *, provider: str, model: str, account: str, tokens: int, output: int) -> None:
        """What the ledger recorded of the try under way (the usage hook)."""
        def change(r: Route) -> None:
            served = f"{provider}/{model}" if provider and model else model
            r.tokens += tokens
            r.output += output
            r.served = served or r.served
            if r.tries:
                r.tries[-1].served = served or r.tries[-1].served
                r.tries[-1].account = account or r.tries[-1].account
        self.update(route, change)

    def finish(self, route: Route, status: int, error: str = "", now: Optional[float] = None) -> None:
        if route.done:
            return
        now = time.time() if now is None else now

        def change(r: Route) -> None:
            if r.done:
                return
            if r.tries and not r.tries[-1].done:
                last = r.tries[-1]
                last.done, last.status, last.ms = True, status, _ms(last.start, now)
                last.ttft = last.first_ms
                if status >= 400 and status != CANCELED:
                    last.fail = error or f"status {status}"
            r.done, r.status, r.error, r.ms = True, status, error, _ms(r.time, now)
            self.totals["requests"] += 1
            if r.failed:
                self.totals["errors"] += 1
        self.update(route, change)

    # under the lock

    def _changed(self, route: Route, before: Optional[dict[str, Any]]) -> None:
        self.seq += 1
        route.seq = self.seq
        after = activity_of(route)
        if before is None:
            self._note(route, "request_started", after)
        elif after != before:
            self._note(route, activity_change(before, after), after)

    def _note(self, route: Route, kind: str, activity: dict[str, Any]) -> None:
        if route.off_feed:
            return
        self._feed_seq += 1
        self._feed[(self._feed_seq - 1) % EVENTS_KEEP] = {
            "cursor": self._cursor(), "kind": kind, "active": self._going(), "route": activity}

    def _dropped(self, route: Route) -> None:
        if route.off_feed:
            return
        activity = activity_of(route)
        activity["phase"] = DROPPED
        self._feed_seq += 1
        self._feed[(self._feed_seq - 1) % EVENTS_KEEP] = {
            "cursor": self._cursor(), "kind": "request_dropped", "active": self._going(), "route": activity}
        route.off_feed = True

    def _going(self) -> int:
        return sum(1 for r in self._routes if not r.done)

    def _cursor(self) -> str:
        return f"{self._epoch}:{self._feed_seq}"

    # waking readers

    def _wake(self) -> None:
        for loop, event in list(self._waiters):
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:  # its loop is closed
                self._waiters.discard((loop, event))

    async def wait(self, timeout: float, seq: Optional[int] = None) -> bool:
        """Wait up to ``timeout`` for a change; whether one came. With ``seq``,
        the trace's count when its reader last read it, a change made since
        is one at once, so none falls between a read and the wait."""
        loop = asyncio.get_running_loop()
        event = asyncio.Event()
        waiter = (loop, event)
        self._waiters.add(waiter)
        try:
            if seq is not None and self.seq != seq:
                return True
            if timeout <= 0:
                return False
            await asyncio.wait_for(event.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            self._waiters.discard(waiter)

    # reading

    def routes(self) -> list[Route]:
        with self._lock:
            return list(self._routes)

    def snapshot(self, after: int) -> dict[str, Any]:
        with self._lock:
            if self.seq < after:
                after = 0  # the gateway started over since
            return {"seq": self.seq, "routes": [r.wire() for r in self._routes if r.seq > after],
                    "ids": [r.id for r in self._routes], "totals": dict(self.totals)}

    def latest(self, session: str) -> tuple[int, Optional[Route]]:
        with self._lock:
            for route in reversed(self._routes):
                if route.session == session:
                    return route.seq, route
        return 0, None

    async def session_latest(self, session: str, after: int = 0, wait: float = 0.0) -> tuple[int, Optional[dict]]:
        """A session's latest route as :func:`session_route` tells it, and its
        seq (magpie ``sessionLatest``); with ``wait``, up to
        :data:`ROUTE_WAIT_MAX`, it waits for the route to change past
        ``after``. An ``after`` past the trace's count: the gateway started
        over since, and the route is told at once. Read under the lock, so a
        change half made is never told."""
        wait = min(max(wait, 0.0), ROUTE_WAIT_MAX)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + wait
        while True:
            with self._lock:
                now_seq = self.seq
                found = next((r for r in reversed(self._routes) if r.session == session), None)
                seq, told = (found.seq, session_route(found)) if found is not None else (0, None)
            left = deadline - loop.time()
            if wait <= 0 or seq > after or now_seq < after or left <= 0:
                return seq, told
            await self.wait(left, now_seq)

    def codex_turn(self, agent: str, session: str, turn: str) -> Optional[Route]:
        """The latest turn of ``agent`` an image its tool draws is of (magpie
        ``codexDrawingProvider``): by its turn id, else its session."""
        if not turn and not session:
            return None
        with self._lock:
            for route in reversed(self._routes):
                if route.agent != agent or route.kind:
                    continue
                if turn and route.turn != turn or session and route.session != session:
                    continue
                return route
        return None

    def drop(self, route: Route) -> None:
        """Take a route out of the trace: one that only stood for a request
        until its own was begun (``unrouted.py``)."""
        with self._lock:
            if route in self._routes:
                self._routes.remove(route)
                self._dropped(route)
                self.seq += 1
        self._wake()

    def activity_snapshot(self) -> tuple[str, list[dict[str, Any]]]:
        """The requests going now and the cursor of the last change, read together."""
        with self._lock:
            routes = [activity_of(r) for r in self._routes if not r.done and not r.off_feed]
            return self._cursor(), routes

    def activity_after(self, cursor: str) -> Optional[list[dict[str, Any]]]:
        """Every change after ``cursor``; ``None`` when it is not this process's
        or the changes after it are no longer all kept."""
        epoch, sep, raw = (cursor or "").partition(":")
        try:
            n = int(raw)
        except ValueError:
            return None
        with self._lock:
            if not sep or epoch != self._epoch or n < 0 or n > self._feed_seq or n < self._feed_seq - EVENTS_KEEP:
                return None
            return [dict(self._feed[i % EVENTS_KEEP] or {}) for i in range(n, self._feed_seq)]

    def reset(self) -> None:
        """Forget every route (tests)."""
        with self._lock:
            self._routes.clear()
            self.seq = 0
            self.totals = {"requests": 0, "rerouted": 0, "errors": 0}
            self._epoch = secrets.token_hex(8)
            self._feed_seq = 0
            self._feed = [None] * EVENTS_KEEP


def activity_of(route: Route) -> dict[str, Any]:
    """What the feed tells of a request (magpie ``activityOf``): an allow list
    of fields, the try's provider but never its account or the session."""
    out: dict[str, Any] = {"id": str(route.id), "time": stamp(route.time), "agent": route.agent,
                           "attempt": len(route.tries), "fallback": len(route.tries) > 1,
                           "phase": REDACT if route.masking and not route.tries else STARTED}
    if route.tries:
        last = route.tries[-1]
        out["provider"] = (last.served or last.model).partition("/")[0] or route.provider
        out["model"] = last.served or last.model
        out["phase"] = ATTEMPT
        if last.status:
            out["status"] = last.status
        if last.ms:
            out["ms"] = last.ms
        ttft = last.ttft or last.first_ms
        if ttft:
            out["ttft_ms"] = ttft
            out["phase"] = RESPONDING
        failed = (bool(last.fail) or last.status >= 400) and last.status != CANCELED
        if failed:
            out["failed"] = True
        if last.done:
            out["phase"] = TRY_DONE
    if route.done:
        out["phase"] = DONE
        out.pop("failed", None)
        if route.status:
            out["status"] = route.status
        if route.ms:
            out["ms"] = route.ms
        if route.failed:
            out["failed"] = True
    return out


def activity_change(before: dict[str, Any], after: dict[str, Any]) -> str:
    """The kind of change between two of a request's activities (``activityChange``)."""
    if after["phase"] == DONE and before["phase"] != DONE:
        return "request_finished"
    if after["attempt"] > before["attempt"]:
        return "attempt_started"
    if after["phase"] == TRY_DONE and before["phase"] != TRY_DONE:
        return "attempt_finished"
    if after.get("ttft_ms") and not before.get("ttft_ms"):
        return "first_content"
    return "route_changed"


def session_route(route: Route) -> dict[str, Any]:
    """A session's latest request as an agent's UI reads it (magpie ``sessionRouteOf``)."""
    tries = [{k: v for k, v in (("model", t.model), ("effort", t.effort), ("done", t.done),
                                 ("status", t.status), ("fail", t.fail), ("ms", t.ms)) if v or k in ("model", "done")}
             for t in route.tries]
    out: dict[str, Any] = {"id": route.id, "time": stamp(route.time), "asked": route.model, "tries": tries,
                           "done": route.done}
    if route.sub:
        out["kind"] = "subagent"
    elif route.kind:
        out["kind"] = route.kind
    if route.effort:
        out["asked_effort"] = route.effort
    if tries:
        out["model"] = route.tries[-1].served or route.tries[-1].model
        if route.tries[-1].effort:
            out["effort"] = route.tries[-1].effort
    if route.served:
        out["served"] = route.served
    for name, key in (("status", "status"), ("error", "error"), ("ms", "ms"), ("ttft", "ttft_ms")):
        if getattr(route, name):
            out[key] = getattr(route, name)
    return out


#: This process's trace.
default = Trace()
#: The route the running request's upstream call belongs to, for the usage hook.
_current: contextvars.ContextVar[Optional[Route]] = contextvars.ContextVar("gateway_route", default=None)
#: Codex's turn id the running request names (its ``x-codex-turn-metadata``), for :func:`open_traced`.
_turn: contextvars.ContextVar[str] = contextvars.ContextVar("gateway_turn", default="")
_hooked = False
_hook_lock = threading.Lock()


def _on_usage(event: Any) -> None:
    """The usage hook: a harness call's record goes on its route."""
    route = _current.get()
    if route is None or getattr(event, "call_kind", "") != "harness":
        return
    tokens = int(getattr(event, "total_tokens", 0) or 0)
    default.used(route, provider=str(getattr(event, "provider", "") or ""),
                 model=str(getattr(event, "model_id", "") or ""),
                 account=str(getattr(event, "credential_id", "") or ""),
                 tokens=tokens, output=int(getattr(event, "output_tokens", 0) or 0))


def install() -> None:
    """Hook the usage recorder once, so each route learns what answered it."""
    global _hooked
    with _hook_lock:
        if _hooked:
            return
        from openprogram.models.usage.recorder import register_usage_hook
        register_usage_hook(_on_usage)
        _hooked = True


def _reasoning(options: Any) -> str:
    value = getattr(options, "reasoning", None)
    return str(getattr(value, "value", value) or "")


async def open_traced(headers: Any, agent: str, model: Any, options: Any,
                      opener: Callable[[], Awaitable[Any]]) -> Any:
    """``opener()``'s upstream call, traced: a route begun for it, its first try
    out, each retry and its first content noted, and its end when the reply
    is read to the end, fails, or its agent goes."""
    install()
    ref = f"{getattr(model, 'provider', '')}/{getattr(model, 'id', '')}"
    effort = _reasoning(options)
    route = default.begin(agent, ref, str(getattr(model, "provider", "") or ""), effort=effort,
                          session=session_of(headers), sub=subagent_of(headers), turn=_turn.get())
    # the request's own route begun: one that stood for it while it was
    # held goes (unrouted.py)
    from . import unrouted
    unrouted.routed()
    default.start_try(route, ref, effort)
    token = _current.set(route)
    from openprogram.host.security.safe_http import observing_network
    try:
        # each request the provider path sends is timed on its try (magpie
        # nettrace); the call's task is started inside, so it hears them
        with observing_network(lambda timing: default.network(route, timing)):
            call = await opener()
    except BaseException as exc:  # noqa: BLE001 - noted, then raised as it came
        status = getattr(exc, "status", None)
        if isinstance(exc, asyncio.CancelledError):
            default.finish(route, CANCELED, "the agent went")
        else:
            default.finish(route, int(status) if isinstance(status, int) else 502,
                           str(getattr(exc, "message", "") or exc) or type(exc).__name__)
        raise
    finally:
        _current.reset(token)
    default.first_content(route)
    events = call.events
    read = [False]

    async def traced_events(*, streaming: bool = True):
        read[0] = True
        status, error = 200, ""
        try:
            async for event in events(streaming=streaming):
                kind = getattr(event, "type", None)
                if kind == "retry":
                    default.retried(route, str(getattr(event, "error", "") or getattr(event, "reason", "") or ""))
                elif kind == "done":
                    _searched(getattr(event, "message", None), agent)
                yield event
        except GeneratorExit:
            status, error = CANCELED, "the agent went"
            raise
        except asyncio.CancelledError:
            status, error = CANCELED, "the agent went"
            raise
        except BaseException as exc:  # noqa: BLE001 - noted, then raised as it came
            got = getattr(exc, "status", None)
            status = int(got) if isinstance(got, int) else 502
            error = str(getattr(exc, "message", "") or exc) or type(exc).__name__
            raise
        finally:
            default.finish(route, status, error)

    call.events = traced_events
    closing = call.close

    async def close() -> None:
        try:
            await closing()
        finally:
            # a call closed before its reply was read: its agent went (one
            # read is ended where it is read)
            if not read[0]:
                default.finish(route, CANCELED, "the agent went")
    call.close = close
    return call


def _searched(message: Any, agent: str) -> None:
    """The web searches a reply ran with its provider's own tool, a usage row
    each (``search_native.py``), written off the event loop."""
    from . import search_native
    if message is None or not search_native.count(message):
        return
    provider = str(getattr(message, "provider", "") or "")
    model = str(getattr(message, "model", "") or "")
    try:
        asyncio.get_running_loop().run_in_executor(
            None, lambda: search_native.record(message, agent=agent, provider=provider, model=model))
    except RuntimeError:  # no loop: written here
        search_native.record(message, agent=agent, provider=provider, model=model)


def codex_turn_of(headers: Any, body: Any = None) -> str:
    """Codex's turn id a request names (magpie ``requestSessionMetadata``):
    its body's ``client_metadata``, else the ``x-codex-turn-metadata``
    header; ``""`` for none. Only the id is read."""
    import json
    meta = body.get("client_metadata") if isinstance(body, dict) else None
    raw: Any = None
    if isinstance(meta, dict):
        raw = meta.get("x-codex-turn-metadata")
        if raw is None and isinstance(meta.get("turn_id"), str):
            return drawing_turn_id(meta["turn_id"])
    if raw is None:
        raw = headers.get("x-codex-turn-metadata") if headers is not None else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return ""
    return drawing_turn_id(raw.get("turn_id")) if isinstance(raw, dict) else ""


def drawing_turn_id(value: Any) -> str:
    """A turn id as an image's request may name it (magpie ``drawingTurnID``)."""
    text = str(value or "").strip()
    if len(text) > 128 or any(c in text for c in "\r\n\t"):
        return ""
    return text


def note_turn(turn: str) -> None:
    """Name Codex's turn for the request this task serves (:func:`open_traced`)."""
    _turn.set(turn)


class SideRoute:
    """The route of a request the chat path doesn't carry (magpie
    ``sideRoute``): an image, an embedding, a rerank, a video's start,
    speech, a transcription. One request is one route, its try the model it
    went to; the usage hook puts what it counted on it."""

    def __init__(self, headers: Any, agent: str, asked: str, kind: str) -> None:
        install()
        asked = str(asked or "").strip().removeprefix("openprogram:")
        self.route = default.begin(agent, asked, asked.partition("/")[0] if "/" in asked else "",
                                   session=session_of(headers) if headers is not None else "", kind=kind)
        from . import unrouted
        unrouted.routed()
        default.start_try(self.route, asked)
        self._token: Optional[contextvars.Token] = None
        self._net: Any = None

    def __enter__(self) -> "SideRoute":
        self._token = _current.set(self.route)
        # its requests' network times on its try, sync or async (nettrace)
        from openprogram.host.security.safe_http import observing_network
        route = self.route
        self._net = observing_network(lambda timing: default.network(route, timing))
        self._net.__enter__()
        return self

    def __exit__(self, kind: Any, exc: Any, tb: Any) -> None:
        if self._net is not None:
            self._net.__exit__(None, None, None)
            self._net = None
        if self._token is not None:
            _current.reset(self._token)
            self._token = None
        if exc is None:
            self.end(200)
        elif isinstance(exc, asyncio.CancelledError):
            self.end(CANCELED, "the agent went")
        else:
            status = getattr(exc, "status", None)
            self.end(int(status) if isinstance(status, int) else 502,
                     str(getattr(exc, "message", "") or exc) or type(exc).__name__)

    def served(self, provider: str, model: str) -> None:
        """The provider and model it went to, once known."""
        ref = f"{provider}/{model}" if provider else model

        def change(r: Route) -> None:
            r.provider = provider or r.provider
            if r.tries:
                r.tries[-1].model = ref
        default.update(self.route, change)

    def end(self, status: int, error: str = "") -> None:
        """Ends it as the request ended; a second end does nothing."""
        default.finish(self.route, status, error)


def side(headers: Any, agent: str, asked: Any, kind: str) -> SideRoute:
    """Begin a side request's route (magpie ``beginSide``), a context manager
    that ends it as the request ends."""
    return SideRoute(headers, agent, str(asked or ""), kind)


def state(after: int = 0) -> dict[str, Any]:
    """The trace as ``GET …/openprogram/trace`` tells it (magpie ``gatewayTrace``)."""
    snap = default.snapshot(after)
    return {"object": "trace", "now": stamp(time.time()), **snap, "pid": os.getpid(), "serves": "openprogram"}


__all__ = ["KEEP", "SESSION_HEADER", "Route", "SideRoute", "Trace", "Try", "activity_of", "codex_turn_of",
           "default", "drawing_turn_id", "install", "note_turn", "open_traced", "session_of", "session_route",
           "side", "state"]
