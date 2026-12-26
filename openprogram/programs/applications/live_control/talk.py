"""The talk of one session: what its window shows of it, and what of it goes into the conversation."""
from __future__ import annotations

import itertools
import threading
from typing import Any, Callable

from .history import Entry

SHOWN = 30
_TEXT_CHARS = 4000


class Talk:
    """An exchange is what the user says and what follows until the user speaks again. ``on_settled`` gets each once, when
    it is over and its words are there; not what a job has taken as its request, which has a turn of its own."""

    def __init__(self, on_settled: Callable[[list[Entry]], None] = lambda _entries: None) -> None:
        self.on_settled = on_settled
        self._ids = itertools.count(1)
        self._entries: list[dict[str, Any]] = []
        self._exchange = 1  # the one that goes on
        self._told = 0  # the last one that was given away
        self._job_taken = False
        self._lock = threading.RLock()

    def _add(self, role: str, text: str, item: str = "") -> dict[str, Any]:
        if role == "user" and self._answered():
            self._exchange += 1
        entry = {"id": next(self._ids), "exchange": self._exchange, "role": role, "text": text[:_TEXT_CHARS], "item": item}
        self._entries.append(entry)
        del self._entries[:-SHOWN * 2]
        return entry

    def _answered(self) -> bool:
        return any(entry["exchange"] == self._exchange and entry["role"] != "user" for entry in self._entries)

    def speech_begins(self, item: str) -> None:
        """What is heard now is written down later, after its answer may have begun: keep its place."""
        with self._lock:
            # Most that never get their words were noises.
            for noise in [entry for entry in self._entries if not entry["text"]][:-2]:
                self._entries.remove(noise)
            if item:
                self._add("user", "", item)
        self._tell()

    def said(self, role: str, text: str, item: str = "") -> None:
        """A piece of what is said, or all of it. Without an ``item`` it goes on until the other side speaks."""
        who = "user" if role == "user" else "assistant"
        with self._lock:
            if item:
                entry = next((one for one in reversed(self._entries) if one["item"] == item and one["role"] == who), None)
            else:
                last = self._last()
                entry = last if last is not None and last["role"] == who and not last["item"] and not last.get("whole") else None
            if entry is None:
                self._add(who, text, item)
            else:
                entry["text"] = (entry["text"] + text)[:_TEXT_CHARS]
        self._tell()

    def line(self, role: str, text: str) -> None:
        """Something typed, or shown at once."""
        if not text.strip():
            return
        with self._lock:
            self._add(role, text.strip())["whole"] = True
        self._tell()

    def _last(self) -> dict[str, Any] | None:
        return next((entry for entry in reversed(self._entries) if entry["text"]), None)

    def step(self, command: str, *, ok: bool, result: str = "", jpeg: bytes | None = None, label: str = "") -> None:
        """A step, with the screen after it. Those that follow one another are shown as one entry, by the newest."""
        with self._lock:
            entry = self._last()
            if entry is None or entry["role"] != "step" or entry["exchange"] != self._exchange:
                entry = self._add("step", command)
                entry["steps"] = []
            entry["steps"].append({"role": "step", "text": command, "item": f"{entry['id']}-{len(entry['steps']) + 1}",
                                   "ok": ok, "result": result, **({"jpeg": jpeg} if jpeg else {})})
            entry.update(text=command[:_TEXT_CHARS], ok=ok, label=label, count=len(entry["steps"]))
        self._tell()

    def take_request(self) -> str:
        """The user's words since the last request that was taken or answered. They become the message of a job, also those that
        are written down only later; with the answer that has begun they are not given to ``on_settled``."""
        with self._lock:
            words = []
            for entry in self._entries:
                if entry["exchange"] > self._told and entry["role"] != "step" and not entry.get("taken"):
                    entry["taken"] = True
                    if entry["role"] == "user" and entry["text"].strip():
                        words.append(entry["text"].strip())
            self._job_taken = True
        self._tell()
        return "\n".join(words)

    def left_unanswered(self) -> None:
        """The voice chose to say nothing. What it neither answered nor did anything for was not for Live Control: neither
        the chat nor the next request has it."""
        with self._lock:
            if not self._answered():
                for entry in self._entries:
                    if entry["exchange"] == self._exchange:
                        entry["taken"] = True
                return
        self.settle()

    def settle(self, *, final: bool = False) -> None:
        """The answer is over. ``final``: nothing more comes, not even the words of what was heard."""
        with self._lock:
            for entry in self._entries:
                entry["whole"] = True
            if self._answered() or final:
                self._exchange += 1
        self._tell(final=final)

    def _tell(self, *, final: bool = False) -> None:
        """Give away the exchanges that are over. The words of the newest are waited for."""
        settled = []
        with self._lock:
            while self._told < self._exchange - 1:
                entries = [entry for entry in self._entries if entry["exchange"] == self._told + 1 and not entry.get("taken")]
                heard = [entry for entry in entries if entry["role"] == "user"]
                if heard and not heard[-1]["text"] and self._told == self._exchange - 2 and not final:
                    break
                self._told += 1
                if exchange := self._record(entries):
                    settled.append(exchange)
        for exchange in settled:
            self.on_settled(exchange)

    def _record(self, entries: list[dict[str, Any]]) -> list[Entry]:
        entries = [entry for entry in entries if entry["text"].strip()]
        if self._job_taken and all(entry["role"] == "assistant" for entry in entries):
            return []  # said by itself, it tells of the job, whose reply is in the conversation
        exchange: list[Entry] = []
        for entry in entries:
            if entry["role"] == "step":
                exchange += entry.pop("steps")  # with their pictures
            else:
                exchange.append({"role": entry["role"], "text": entry["text"].strip(), "item": str(entry["id"])})
        return exchange

    def entries(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{name: entry[name] for name in ("id", "role", "text", "ok", "count", "label") if entry.get(name) not in (None, "")}
                    for entry in self._entries if entry["text"].strip()][-SHOWN:]
