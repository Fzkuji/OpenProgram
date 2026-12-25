"""A research while a turn works on it: the record of what is read, the time and cost, the limits.

``Run`` belongs to one research and to the turns that work on it now: the
conversation's own turn and the helper agents it starts, which are bound to the
same run. What a call read is numbered at once, in memory, so the number goes
back to the model with the result; one thread writes the record, several
events at a time, and watches the limits. It exists only while a turn works.

At a limit, or when the person asks for the report, ``finish`` turns the
research to ``writing``: every tool but those that read the record and write
the report is refused from then on, and the agent is told through a steer. An
outside agent that takes no steer is stopped; the report can then be written
in a new turn from what was read.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any

from openprogram.host._platform.lean_imports import on_use
from openprogram.runtime.permissions import found_addresses

from . import state

# Loaded when a research runs, not with the tools.
ledger = on_use(f"{__package__}.ledger")

_log = logging.getLogger(__name__)

#: The run the current turn works for; the turn's tasks and threads inherit it.
current_run: ContextVar["Run | None"] = ContextVar("research_run", default=None)

#: Whether the current turn is that of a helper agent.
is_helper: ContextVar[bool] = ContextVar("research_helper", default=False)

_runs: dict[tuple[str, str], "Run"] = {}
_by_execution: "OrderedDict[str, tuple[str, str]]" = OrderedDict()
_lock = threading.RLock()
_drop_gate: Any = None

#: The clients hear of progress at most this often, and the cost is read again this often.
WRITE_EVERY = 1.0
COST_EVERY = 10.0
MAX_TITLES = 2000
MAX_EXECUTIONS = 500
#: Still allowed while the report is written.
WRITING_TOOLS = frozenset({"research_report", "research_sources", "research_plan", "tool_search", "task_step", "task_start", "task_list",
                           "job_stop", "close_agent"})

#: What a helper agent may still call then: its findings are its reply.
HELPER_TOOLS = frozenset({"research_sources", "tool_search", "task_step", "job_stop", "close_agent"})
#: Refused in a research nobody watches: the agents a scheduled run starts work in another process,
#: where what they read gets no number and no limit holds.
ALONE_TEXT = ("In a scheduled task a research is done without helper agents: what they read would not count as a source. "
              "Search and read yourself.")
HELPER_TEXT = ("The search of this research has ended. Do not search or read anything further. End your reply now with what you found so far, "
               "with the [S..] numbers of the sources.")

LIMIT_TEXT = {
    "person": "The person asked for the report now.",
    "minutes": "The time limit of this research is reached.",
    "cost_usd": "The cost limit of this research is reached.",
    "sources": "The limit of sources of this research is reached.",
}


def finish_text(reason: str) -> str:
    return (f"{LIMIT_TEXT.get(reason, LIMIT_TEXT['person'])} Do not search or read anything further. Write the report now from the "
            "sources read so far, and say in it which questions stay open.")


class Run:
    def __init__(self, session_id: str, item: dict) -> None:
        self.session_id, self.research_id = session_id, item["id"]
        self.outside = False
        self.steerable = True
        #: The run of a scheduled task: no helper agents.
        self.alone = False
        #: The agent has no tool for plan and report: they are its reply.
        self.by_reply = False
        self.authority: dict = {}
        self.execution_id = ""
        self.finishing = str(item.get("finish") or "")
        #: A report was handed in during this run: only further searching and reading stays refused.
        self.reported = False
        self.users = 0
        #: False while a plan waits: such a turn works on the research only once the person says to begin.
        self.active = True
        self._numbers = {ledger.key_of(source["address"]): source["n"] for source in item.get("sources") or []}
        self._next = max(self._numbers.values(), default=0) + 1
        self._titles: OrderedDict[str, str] = OrderedDict()
        #: Every address the results named, for the run of a scheduled task (:meth:`found`).
        self._addresses: set[str] = set()
        self._pdfs: dict[str, str] = {}
        self._events: list[tuple] = []
        self._wake = threading.Condition(_lock)
        self._thread: threading.Thread | None = None
        self._closing = False
        self._recording = threading.Lock()
        self._cost_read = 0.0

    # -- what the turns report ------------------------------------------------

    def saw(self, seen: ledger.Seen | None) -> list[int]:
        """Take what a call saw; the numbers of the sources it read."""
        if seen is None or not self.active:
            return []
        numbers = []
        with _lock:
            if self.alone:
                self._addresses.update(map(ledger.exact, seen.found))
                for read in seen.reads:
                    self._addresses.update(map(ledger.exact, [read.address, *ledger.addresses(read.text)]))
            for address, title in seen.found.items():
                self._titles[ledger.key_of(address)] = title or self._titles.get(ledger.key_of(address), "")
            while len(self._titles) > MAX_TITLES:
                self._titles.popitem(last=False)
            if seen.query:
                self._events.append(("search", seen.query, len(seen.found), time.time()))
            if seen.pdf:
                self._pdfs[ledger.name_of(seen.pdf).rpartition("/")[2].lower()] = seen.pdf
            for read in seen.reads:
                if read.kind == "file":
                    # A downloaded PDF is the document of its address when it kept its name.
                    read.address = self._pdfs.get(ledger.name_of(read.address).lower(), read.address)
                key = ledger.key_of(read.address)
                n = self._numbers.get(key)
                if n is None:
                    n = self._numbers[key] = self._next
                    self._next += 1
                numbers.append(n)
                title = self._titles.get(key) or read.title or ledger.name_of(read.address)
                self._events.append(("read", n, read, title, time.time()))
            if seen.failed and not seen.query:
                self._events.append(("failed", seen.failed, time.time()))
            self._wake.notify_all()
        return numbers

    def given(self, item: dict) -> None:
        """Know the addresses of the task's message and, in a run that goes on, of what was read before."""
        # One of the event with arguments can act for whoever sent it (confirm, unsubscribe): it is not opened unasked.
        known = {one for one in map(ledger.exact, ledger.addresses(str(item.get("message") or ""))) if "?" not in one}
        for source in item.get("sources") or []:
            text = state.read_part(self.session_id, self.research_id, f"source-{source['n']}.txt") or ""
            known.update(map(ledger.exact, [source["address"], *ledger.addresses(text)]))
        with _lock:
            self._addresses |= known

    def found(self, address: str) -> bool:
        with _lock:
            return ledger.exact(address) in self._addresses

    def begins(self, kind: str, target: str) -> None:
        """A call that searches or reads begins: the clients show it as the present activity."""
        with _lock:
            if not self.active:
                return
            self._events.append(("activity", kind, target[:300], time.time()))
            self._wake.notify_all()

    def look(self) -> None:
        """Compare the limits now: they were changed."""
        with _lock:
            self._wake.notify_all()

    # -- the length of a turn --------------------------------------------------

    def _enter(self) -> None:
        with _lock:
            self.users += 1
            if self._thread is None:
                self._closing = False
                self._thread = threading.Thread(target=self._work, name="research-record", daemon=True)
                self._thread.start()

    def _leave(self) -> None:
        with _lock:
            self.users -= 1
            if self.users:
                return
            self._closing = True
            self._wake.notify_all()
            thread, self._thread = self._thread, None
            if _runs.get((self.session_id, self.research_id)) is self:
                _runs.pop((self.session_id, self.research_id))
            _set_gate()
        if thread is not None:
            thread.join(timeout=30)

    # -- the thread ------------------------------------------------------------

    def _work(self) -> None:
        pause = COST_EVERY
        while True:
            with _lock:
                if not self._events and not self._closing:
                    self._wake.wait(pause)
                closing = self._closing
            wrote = self.flush(closing)
            if closing:
                return
            pause = self._pause()
            if wrote:
                with _lock:
                    self._wake.wait_for(lambda: self._closing, WRITE_EVERY)

    def flush(self, closing: bool = False) -> bool:
        """Write what the calls reported up to now; whether there was anything."""
        with self._recording:
            with _lock:
                events, self._events = self._events, []
            try:
                self._record(events, closing)
            except Exception:  # noqa: BLE001 - a store that cannot be written does not stop the turn
                _log.warning("research %s of %s not recorded", self.research_id, self.session_id, exc_info=True)
        return bool(events)

    def _pause(self) -> float:
        """How long the thread may sleep when nothing happens: until the time limit, or until the cost is read again."""
        if not self.active or self.finishing:
            return 3600.0
        item = state.find(self.session_id, self.research_id) or {}
        limits = item.get("limits") or {}
        left = COST_EVERY if limits.get("cost_usd") else 60.0
        return min(left, max(0.2, limits["minutes"] * 60 - state.seconds(item))) if limits.get("minutes") else left

    def _record(self, events: list[tuple], closing: bool) -> None:
        if not self.active:
            return
        for event in events:
            if event[0] == "read":
                self._keep_text(event[1], event[2])
        spent = self._spent(closing)
        reached: list[str] = []

        def change(item: dict) -> bool | None:
            before = (item.get("spent"), item.get("activity"), item.get("status"))
            for event in events:
                _apply(item, event)
            if item.get("status") == "planning" and not item.get("review") and item.get("sources"):
                # Nobody waits for a plan, and the agent reads already: the research has begun, with or without one.
                item["status"] = "researching"
            if spent is not None:
                item["spent"] = {**item["spent"], **spent}
            if closing:
                item["activity"] = None
            if item.get("finish"):
                self.finishing = item["finish"]
            elif item.get("status") == "researching" and (limit := over(item)):
                item.update(finish=limit, status="writing")
                reached.append(limit)
            return None if events or reached or before != (item.get("spent"), item.get("activity"), item.get("status")) else False

        state.update(self.session_id, self.research_id, change)
        if reached:
            self.tell_finish(reached[0])

    def _keep_text(self, n: int, read: ledger.Read) -> None:
        if not read.text.strip():
            return

        def add(now: str | None) -> str:
            if not now:
                return read.text
            return now if read.text in now else f"{now}\n\n{read.text}"[:ledger.MAX_TEXT]

        state.change_part(self.session_id, self.research_id, f"source-{n}.txt", add)

    def _spent(self, now: bool) -> dict | None:
        """Tokens and cost of the runs that worked on the research, as the usage ledger has them."""
        if not now and time.time() - self._cost_read < COST_EVERY:
            return None
        self._cost_read = time.time()
        with _lock:
            ids = [execution for execution, owner in _by_execution.items() if owner == (self.session_id, self.research_id)]
        return cost_of([*(state.find(self.session_id, self.research_id) or {}).get("executions", []), *ids])

    # -- the end of searching --------------------------------------------------

    def activate(self) -> None:
        """The turn works on the research from here: its time counts."""
        self.active = True
        now, execution_id = time.time(), self.execution_id

        def start(item: dict) -> None:
            item["active_since"], item["execution_id"] = now, execution_id
            item["executions"] = [*dict.fromkeys([*(item.get("executions") or []), execution_id])][-MAX_EXECUTIONS:]

        state.update(self.session_id, self.research_id, start)

    def tell_finish(self, reason: str) -> None:
        """Refuse further searching and reading, and tell the agent to write the report."""
        with _lock:
            self.finishing = reason
            _set_gate()
        if not self.execution_id:
            return
        from openprogram.runtime.conversation.peer_agents import steer

        told = self.steerable and steer.submit(
            self.execution_id, finish_text(reason), sender_session_id=self.session_id, sender_name="Research",
            authority=self.authority)
        if not told and self.outside:
            from openprogram.runtime.execution.run_control.cancellation import cancel_execution_for_reason

            try:
                cancel_execution_for_reason(self.execution_id, "research_limit")
            except Exception:  # noqa: BLE001 - a run that just ended needs no stop
                _log.info("research turn %s not stopped at its limit", self.execution_id, exc_info=True)


def _apply(item: dict, event: tuple) -> None:
    kind = event[0]
    if kind == "search":
        _, query, found, stamp = event
        item["search_count"] = int(item.get("search_count") or 0) + 1
        item["searches"] = [*(item.get("searches") or []), {"query": query[:300], "found": found, "at": stamp}][-state.MAX_SEARCHES:]
    elif kind == "read":
        _, n, read, title, stamp = event
        for source in item["sources"]:
            if source["n"] == n:
                if source["kind"] in ("excerpt", "opened") and read.kind in ("page", "file"):
                    source["kind"] = read.kind
                source["times"] = int(source.get("times") or 1) + 1
                break
        else:
            item["sources"].append({"n": n, "address": read.address, "title": title[:300], "kind": read.kind,
                                    "read_at": stamp, "length": len(read.text)})
    elif kind == "failed":
        item["failed_reads"] = int(item.get("failed_reads") or 0) + 1
    elif kind == "activity":
        item["activity"] = {"kind": event[1], "text": event[2], "at": event[3]}


def over(item: dict) -> str:
    """The first limit that is reached, or ``""``. An unknown cost reaches none."""
    limits, spent = item.get("limits") or {}, item.get("spent") or {}
    if limits.get("sources") and len(item.get("sources") or []) >= limits["sources"]:
        return "sources"
    if limits.get("minutes") and state.seconds(item) >= limits["minutes"] * 60:
        return "minutes"
    if limits.get("cost_usd") and float(spent.get("cost_usd") or 0) >= limits["cost_usd"]:
        return "cost_usd"
    return ""


def cost_of(executions: list[str]) -> dict | None:
    if not executions:
        return None
    try:
        from openprogram.models.usage import default_ledger

        rows = default_ledger.query(execution_ids=list(dict.fromkeys(executions)))
    except Exception:  # noqa: BLE001 - counted again with the next batch
        _log.info("research cost not read", exc_info=True)
        return None
    row = rows[0] if rows else None
    return {"cost_usd": float(row.cost_total) if row else 0.0, "cost_known": bool(row.cost_known) if row else True,
            "tokens": int(row.total_tokens) if row else 0}


# ── refusing tools while the report is written ───────────────────────────

def _gate(event: Any) -> str | None:
    run = current_run.get()
    tool = event.payload.get("tool") or ""
    if run is not None and run.alone and (tool == "agent" or tool == "send_message"
                                          and str((event.payload.get("args") or {}).get("to") or "") == "new"):
        return ALONE_TEXT
    if run is None or not run.finishing:
        return None
    if is_helper.get():
        return None if tool in HELPER_TOOLS else HELPER_TEXT
    if tool in WRITING_TOOLS or run.reported and ledger.tool_kind(tool, event.payload.get("args")) not in ("search", "page"):
        return None
    if run.reported:
        return "This research is over: do not search or read further. Its report is written from what was read."
    return finish_text(run.finishing) + " Call research_report with the whole report."


def _set_gate() -> None:
    """Hold the gate only while a report is written, or a research runs alone: with one, no read starts before its turn."""
    global _drop_gate
    from openprogram.runtime.events import get_event_bus

    wanted = any(run.finishing or run.alone for run in _runs.values())
    if wanted and _drop_gate is None:
        _drop_gate = get_event_bus().subscribe_gate("tool.before", _gate, name="research")
    elif not wanted and _drop_gate is not None:
        _drop_gate()
        _drop_gate = None


# ── binding turns to a run ────────────────────────────────────────────────

def _remember(execution_id: str, owner: tuple[str, str]) -> None:
    with _lock:
        _by_execution[execution_id] = owner
        _by_execution.move_to_end(execution_id)
        while len(_by_execution) > 4096:
            _by_execution.popitem(last=False)


def owner_of(execution_id: str) -> tuple[str, str] | None:
    """The conversation and research an execution of this process worked for."""
    with _lock:
        return _by_execution.get(execution_id)


def run_of(session_id: str, research_id: str) -> Run | None:
    with _lock:
        return _runs.get((session_id, research_id))


def any_running() -> bool:
    return bool(_runs)


def helper_of(session_id: str, execution_id: str) -> Run | None:
    """The run a helper agent's turn works for: that of the turn or helper that started it."""
    from openprogram.runtime.jobs.store import load_job

    job = load_job(session_id, execution_id)
    if job is None or not job.creates_agent:
        return None
    with _lock:
        owner = _by_execution.get(job.parent_job_id or "")
        if owner is None:
            caller = job.caller_session_id or job.parent_session_id
            owner = next((key for key in _runs if key[0] == caller), None)
        return _runs.get(owner) if owner else None


@contextmanager
def helping(run: Run, execution_id: str) -> Iterator[Run]:
    """A helper agent's turn inside ``run``."""
    _remember(execution_id, (run.session_id, run.research_id))
    token, helper = current_run.set(run), is_helper.set(True)
    run._enter()
    try:
        yield run
    finally:
        is_helper.reset(helper)
        current_run.reset(token)
        run._leave()


@contextmanager
def working(session_id: str, item: dict, execution_id: str, *, outside: bool = False, steerable: bool = True,
            authority: dict | None = None, active: bool = True, alone: bool = False) -> Iterator[Run]:
    """The conversation's own turn on a research: its time counts from here to the end of the block, or,
    not ``active``, from :meth:`Run.activate`. ``alone``: the run of a scheduled task."""
    owner = (session_id, item["id"])
    with _lock:
        run = _runs.get(owner)
        if run is None:
            run = _runs[owner] = Run(session_id, item)
        run.outside, run.steerable, run.authority, run.execution_id = outside, steerable, dict(authority or {}), execution_id
        # A helper of the turn before can still hold the run: this turn's stage counts.
        run.alone = alone
        run.active, run.finishing, run.reported = active, str(item.get("finish") or ""), False
        _set_gate()
    _remember(execution_id, owner)

    def stop(now: dict) -> None:
        now["spent"]["seconds"] = state.seconds(now)
        now["active_since"], now["activity"] = None, None
        helpers = [execution for execution, known in list(_by_execution.items()) if known == owner]
        now["executions"] = [*dict.fromkeys([*(now.get("executions") or []), *helpers])][-MAX_EXECUTIONS:]

    if active:
        run.activate()
    if alone:
        run.given(item)
    token = current_run.set(run)
    run._enter()
    try:
        with found_addresses.answering(session_id, run.found) if alone else nullcontext():
            yield run
    finally:
        current_run.reset(token)
        run.execution_id = ""
        try:
            run._leave()
        finally:
            if run.active:
                state.update(session_id, item["id"], stop)


__all__ = ["Run", "WRITING_TOOLS", "any_running", "cost_of", "current_run", "finish_text", "helper_of", "helping", "is_helper", "over", "owner_of",
           "run_of", "working"]
