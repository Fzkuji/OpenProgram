"""Bring the conversations of other agents into OpenProgram, and follow them.

:func:`read_parts` reads what a conversation has beside its position here
(``shown``); :func:`sync` decides and writes. What one conversation got, how
far it is here (``followed``), its head and the record of its engine are one
transaction: a process that ends at any moment leaves all of it or nothing, and
the source is read again from where the record says.

* A reply that grows gets the new parts and results, and nothing of it is read
  or written again.
* A turn that says something else now is corrected in place (``writer``).
* Only a source that took another path makes a branch, from the last turn that
  is the same in both. One that only lost its last turns changes nothing here
  until it goes on.

Turns an engine here ran in the source (``own_turns`` of its record in
``harness_threads``) are here already and not written twice.
"""
from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from typing import Any, Optional

from openprogram.host._platform import stopping
from openprogram.state.authority import unwrap_owner_input
from openprogram.state.store.catalog import removal
from openprogram.state.store.record import old_form, old_imports, removal as record_removal
from openprogram.state.store.record.reading import json_cell
from openprogram.state.store.session.record_nodes import milliseconds

from . import codex_threads, engine_turns
from .app_removals import untold
from .followed import SPACE, Followed, is_deleted, key as source_key, new_id, session_id_for
from .model import (
    AGENT_LABELS, ANTIGRAVITY, CLAUDE_CODE, CODEX, CURSOR, DEEPSEEK_HARNESS, HERMES, Activity, ExternalSession)
from .placing import external_project_key, place_once, project_of
from .reading import Reading, Wanted, entry_state, timed
from .sanitize import clean_user_text, is_scaffolding_title, remove_secret_values
from .shown import News, NewTurn, everything, in_parts, let_go, since
from .timeparse import fallback_title, strip_title_file_scaffolding
from .writer import ROOT, TurnWriter, reply_id

_log = logging.getLogger(__name__)

#: The engine each app's conversations go on in: (provider, harness setting).
ENGINES = {
    CODEX: ("codex-harness", "codex"),
    DEEPSEEK_HARNESS: ("deepseek-harness", "deepseek-harness"),
    CLAUDE_CODE: ("claude-code-harness", "claude-code"),
    ANTIGRAVITY: ("antigravity-harness", "antigravity"),
    HERMES: ("hermes-harness", "hermes"),
    CURSOR: ("cursor-harness", "cursor"),
}
THREADS_FIELD = "harness_threads"
#: The record a conversation's agent session is kept under before any turn runs here.
SHARED_KEY = "main"
#: How long a last message with no answer and no id waits for one before it is written as stopped.
UNANSWERED_SECONDS = 60.0
#: How a message of Claude Code that notes an interruption begins. Earlier versions wrote it as a turn.
_INTERRUPTED = "[Request interrupted by user"


@dataclass
class Item:
    """One conversation an app lists."""
    agent: str
    id: str
    title: str
    cwd: Optional[str]
    updated_at: float
    read: Optional[Callable[[], ExternalSession]] = None
    #: The Claude Code transcript, whose app keeps a registry of what runs; None for another app.
    transcript: Optional[Path] = None
    #: The file the app writes as a turn goes, looked at often while it is written.
    log: Optional[Path] = None
    #: What the conversation is doing in its app now, for an app other than Claude.
    activity: Optional[Callable[[], Optional[Activity]]] = None
    #: Whether it can go on in its agent's engine here (a Cursor editor chat cannot).
    engine: bool = True
    #: Additional transcript files (such as Antigravity subagents) watched while hot.
    extra_logs: tuple[Path, ...] = ()
    #: ``log`` is a database that holds the app's other conversations too: a write to it
    #: is this one's only when ``updated_at`` moved with it, or while this one runs.
    shared_log: bool = False
    #: What it said when it was read before ``sync`` (:func:`read_parts`); None: ``sync`` reads it.
    reading: Optional[Reading] = None
    #: ``read`` for a long conversation, a part at a time (``shown.in_parts``), where its app's
    #: reader can do that without holding all of it.
    read_in_parts: Optional[Callable[[int], Iterator[ExternalSession]]] = None
    #: What it has beside a position, for a file read as it grows; None when it has to be read whole.
    grown: Optional[Callable[[dict[str, Any]], Optional[News]]] = None
    #: Its file, where the app names one.
    path: Optional[str] = None
    #: The model it goes on with here, where that is not the one of its last reply.
    model: str = ""
    model_provider: str = ""
    #: The program that started it, where its app says so.
    originator: str = ""
    #: Explicit project metadata from the source app (``{"id", "name", "roots"}``), if any.
    external_project: Optional[dict[str, Any]] = None
    #: Whether the source app explicitly marks this conversation as projectless.
    projectless: bool = False
    #: The thinking/reasoning effort the app lists for this conversation, if any.
    thinking_effort: str = ""
    #: Whether the source app pins this conversation, when the app exposes pin state.
    pinned: Optional[bool] = None
    #: True when ``title`` was synthesized from a preview/snippet rather than an explicit title.
    title_is_fallback: bool = False

    def parts(self, characters: Optional[int]) -> Iterator[ExternalSession]:
        """What ``read`` gives, up to where each ``characters`` or so end, at last whole."""
        assert self.read is not None
        if characters is None:
            yield self.read()
        elif self.read_in_parts is not None:
            yield from self.read_in_parts(characters)
        else:
            yield from in_parts(self.read(), characters)

    def take_written(self) -> None:
        """Count its files' newest write as when it last moved, as a new listing would."""
        if self.log is not None and not self.shared_log:
            self.updated_at = max(self.updated_at, *(_mtime(path) for path in (self.log, *self.extra_logs)))

    @property
    def provider(self) -> Optional[str]:
        """The engine provider it goes on in here; None when it has none."""
        return ENGINES[self.agent][0] if self.agent in ENGINES and self.engine else None

    def running(self) -> bool:
        """An engine turn is running in the conversation's agent session right now."""
        return self.provider is not None and engine_turns.is_running((self.provider, self.id))

    def stamp(self, running: bool = False) -> Optional[list]:
        """Identity, change time, modification time and size of its files; None for one in a database it
        shares (``shared_log``), unless it is ``running``."""
        if self.shared_log and not running:
            return None
        paths = [path for path in (self.log, *self.extra_logs) if path is not None]
        stamp: list = []
        for path in paths:
            try:
                st = path.stat()
            except OSError:
                stamp.append([str(path), None, None, None, None])
            else:
                stamp.append([str(path), st.st_mtime_ns, st.st_size, st.st_ctime_ns, st.st_ino])
        return stamp or None


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


# Reading


def at_rest(item: Item, entry: dict[str, Any], stamp: Optional[list], open_now: bool) -> bool:
    """Whether the conversation is here as its app says it stands: nothing of it is read."""
    if not (entry.get("session_id") and "turns" in entry or entry.get("empty")) or entry.get("gone"):
        return False
    return (item.updated_at <= float(entry.get("last_message_at") or 0) and bool(entry.get("open")) == open_now
            and (stamp is None or entry.get("file_stamp") == stamp))


def left_alone(item: Item, entry: dict[str, Any]) -> bool:
    """Whether nothing of it is followed: the owner deleted its conversation, or it is a session a Claude
    Code turn of OpenProgram's own conversation ran in. Such a one starts with copies of what is here."""
    return bool(entry.get("deleted") or (entry.get("engine") and (
        entry.get("gone") or (item.agent == CLAUDE_CODE and "turns" not in entry))))


def entry_of(followed: Followed, item: Item, until: Callable[[], Optional[float]]) -> dict[str, Any]:
    """Its entry; :class:`old_form.StillOld` while a conversation without a record may follow it.

    ``until``: ``old_form.out_of_sight``. What was last written before that is not even read: it began before it too.
    """
    entry = followed.entry(item.agent, item.id)
    if not entry and (out_of_sight := until()) is not None and item.updated_at <= out_of_sight:
        raise old_form.StillOld(session_id_for(item.agent, item.id), old_form.OUT_OF_SIGHT)
    return entry


def read_parts(item: Item, entry_of: Callable[[], dict[str, Any]], *, live: bool = False, asked: bool = False,
               whole: bool = False, characters: Optional[int] = None) -> Iterator[Reading]:
    """``item`` read for a later :func:`sync`, without the conversation's lock, in readings of about
    ``characters`` of new text.

    ``entry_of`` gives its entry (``followed``) as it is now; ``live`` and ``asked`` say whether the ``live``
    and ``refresh`` given to ``sync`` name it. One that ``sync`` will leave as it is gets no text, and so does
    one an engine here is writing. ``whole``: ``sync`` answered ``wanted``, so every turn is read. The next
    reading is made when it is asked for: the one before has been given to ``sync`` by then. Where the entry
    is not at the end of the turns given (they were not written), nothing more is read, and of one whose
    conversation has no record yet nothing at all."""
    try:
        entry = entry_of()
    except old_form.StillOld:
        return
    # Taken before the file is opened: whatever moves after that, ``sync`` finds.
    reading = Reading(item.stamp(live), engine_turns.started((item.provider, item.id)) if item.provider else 0,
                      entry_state(entry))
    if not whole and (left_alone(item, entry) or (not asked and at_rest(item, entry, reading.stamp, live))):
        yield reading
        return
    if item.running():
        yield reading
        return
    existing = bool(entry.get("session_id") and not entry.get("gone"))
    position = entry if not whole and existing and "digest" in entry else {}
    # A last message with no answer and no id yet is read once it has one; one left like that is a message
    # stopped before any answer, written as such.
    waits = not live and item.agent != CODEX and time.time() - item.updated_at < UNANSWERED_SECONDS
    try:
        if position and item.grown is not None:
            news = item.grown(position)
            if news is not None and not (characters is not None and len(news.turns) > 2 and news.characters > characters):
                reading.news = _titled(item, news)
                if _only_grows(news, entry, live):
                    reading.grows = entry["session_id"]
                yield reading
                return
        for session in item.parts(characters):
            if session.more and session.first + len(session.turns) <= int(position.get("turns") or 0):
                continue
            session, waiting = _answered(session, position) if waits and not session.more else (session, False)
            news = since(session, position, waiting=waiting) if position else None
            if news is None:
                if session.first:
                    return      # it changed while it was read
                if session.more and (existing or not any(turn.blocks for turn in session.turns)):
                    continue    # an existing conversation without a matching position is aligned from the whole of it
                news = everything(session, waiting=waiting)
            if item.agent == CODEX and _replaced(reading.stamp, item.stamp(live)):
                yield reading
                return
            reading.news = _titled(item, news)
            yield reading
            if not news.more:
                return
            given, last = news.position["turns"], news.position["turn"]
            position = entry_of()
            if position.get("turns") != given or position.get("turn") != last:
                return
            let_go(session, given - 1)
            reading = Reading(reading.stamp, reading.since, entry_state(position))
    except Exception as exc:  # noqa: BLE001 - ``sync`` reports it as it reports its own failures
        _log.debug("%s conversation %s not read", item.agent, item.id, exc_info=True)
        yield Reading(reading.stamp, reading.since, reading.seen, error=remove_secret_values(str(exc)))


def read_item(item: Item, entry: dict[str, Any], *, live: bool = False, asked: bool = False, whole: bool = False) -> Reading:
    """``item`` in one reading (:func:`read_parts`)."""
    [reading] = read_parts(item, lambda: entry, live=live, asked=asked, whole=whole)
    return reading


def _answered(session: ExternalSession, position: dict[str, Any]) -> tuple[ExternalSession, bool]:
    """``session`` without the last messages nobody answered yet, but for those that are here."""
    turns = list(session.turns)
    while session.first + len(turns) > int(position.get("turns") or 0) and turns and not turns[-1].blocks and not turns[-1].turn_id:
        turns.pop()
    if len(turns) == len(session.turns):
        return session, False
    return replace(session, turns=turns, chain=list(session.chain)), True


def _titled(item: Item, news: News) -> News:
    # The app's own title may not be in its transcript.
    explicit = remove_secret_values(item.title) if item.title else ""
    if explicit and not item.title_is_fallback:
        news.title = explicit
        news.title_is_fallback = False
    elif explicit and not news.title:
        news.title = explicit
        news.title_is_fallback = True
    news.cwd = news.cwd or item.cwd
    return news


def _replaced(before: Optional[list], after: Optional[list]) -> bool:
    """Whether the file is another one, or was cut short, since ``before``. One that only grew is
    what was read, with lines after it for the next reading."""
    if before == after or not before or not after:
        return before != after
    (path, _mtime_ns, size, _changed, inode), (now_path, _now_mtime, now_size, _now_changed, now_inode) = before[0], after[0]
    return (path, inode) != (now_path, now_inode) or (now_size or 0) <= (size or 0)


# The engine a conversation goes on in


def thread_records(row: dict[str, Any], source_id: str, provider: Optional[str]) -> list[dict[str, Any]]:
    """What the conversation keeps of the agent session ``source_id`` its engine runs in."""
    threads = (row.get(THREADS_FIELD) or {}).get(provider) or {}
    return [record for record in threads.values() if isinstance(record, dict) and record.get("thread_id") == source_id]


def _tip(records: list[dict[str, Any]], fallback: Optional[str]) -> Optional[str]:
    """The last message the agent session saw here: its newest active record's."""
    non_shared = [record for record in records if not record.get("shared")]
    pool = non_shared if non_shared else records
    live = [record for record in pool if record.get("seen") and not record.get("handed_over")]
    if live:
        return max(live, key=lambda record: float(record.get("at") or 0))["seen"]
    if fallback:
        return fallback
    seen = [record for record in records if record.get("seen")]
    return max(seen, key=lambda record: float(record.get("at") or 0))["seen"] if seen else None


def _write_records(
    store: Any,
    session_id: str,
    source_id: str,
    old_tip: Optional[str],
    new_tip: str,
    provider: str,
    *,
    branch_id: Optional[str] = None,
    branch_switched: bool = False,
    known_branches: Optional[set[str]] = None,
    shown: bool = True,
) -> None:
    """Delegate external-sync ``harness_threads`` updates to :func:`thread_records.sync_external_tip`."""
    from . import thread_records

    thread_records.sync_external_tip(
        store,
        session_id,
        source_id,
        old_tip,
        new_tip,
        provider,
        branch_id=branch_id,
        branch_switched=branch_switched,
        known_branches=known_branches,
        shown=shown,
    )


#: The branch settings a switch back to OpenProgram puts back (as the Harness chip keeps them).
_RETURN_FIELDS = ("provider_override", "model_override", "thinking_effort")
_VALID_SYNC_EFFORTS = frozenset({
    "off", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent",
})
_SYNC_EFFORT_ALIASES = {
    "none": "off",
    "extra high": "xhigh",
}


def _normalize_thinking_effort(raw: Any) -> Optional[str]:
    text = " ".join(str(raw or "").strip().lower().replace("_", " ").replace("-", " ").split())
    if not text or text in ("auto", "default"):
        return None
    mapped = _SYNC_EFFORT_ALIASES.get(text, text)
    return mapped if mapped in _VALID_SYNC_EFFORTS else None


def _model_ref(item: Item, news: Optional[News]) -> Optional[str]:
    if item.model or item.agent == CODEX or news is None:
        return item.model or None
    return f"{news.model_provider}:{news.model}" if news.model and news.model_provider else news.model or None


def _model_and_effort(item: Item, news: Optional[News]) -> tuple[Optional[str], Optional[str]]:
    """Canonical ``(model_override, thinking_effort)`` reported by the external source."""
    raw_model = _model_ref(item, news)
    raw_effort = (news.thinking_effort if news is not None and news.thinking_effort else "") or item.thinking_effort
    if item.agent == ANTIGRAVITY and raw_model:
        from .antigravity_db import parse_model_selection
        parsed_model, parsed_effort = parse_model_selection(raw_model, "")
        if parsed_model:
            raw_model = parsed_model
        if not raw_effort and parsed_effort:
            raw_effort = parsed_effort
    effort = _normalize_thinking_effort(raw_effort)
    return (raw_model or None), effort


_settings_listener: Optional[Callable[[str], None]] = None


def install_settings_listener(callback: Optional[Callable[[str], None]]) -> None:
    """Register a server callback invoked when external sync updates a session's branch settings."""
    global _settings_listener
    _settings_listener = callback


def notify_settings_changed(session_id: str) -> None:
    """Notify the registered live server listener that ``session_id``'s branch settings changed."""
    listener = _settings_listener
    if listener is None:
        return
    try:
        listener(session_id)
    except Exception:  # noqa: BLE001 - best-effort live mirror sync
        _log.debug("external settings listener failed for %s", session_id, exc_info=True)


def _is_primary_source(row: dict[str, Any], item: Item, entry: Optional[dict[str, Any]] = None) -> bool:
    """Whether ``item`` is the primary external source of ``row`` (or the only one linked)."""
    imported = row.get("imported_from")
    if isinstance(imported, dict):
        primary_id = str(imported.get("source_id") or "")
        primary_agent = str(imported.get("agent") or "")
        if primary_id and item.id != primary_id:
            return False
        if primary_agent and item.agent != primary_agent:
            return False
        return True
    return True


def _moved_model(item: Item, news: Optional[News], entry: dict[str, Any]) -> Optional[tuple[Optional[str], Optional[str], str, str]]:
    """The model and effort the app goes on with, and both as they are to be remembered in ``entry``
    (``synced_model``, ``synced_effort``); None while it goes on with those it had."""
    if not item.provider or item.agent not in ENGINES:
        return None
    ext_model, ext_effort = _model_and_effort(item, news)
    if not ext_model and not ext_effort:
        return None
    had = str(entry.get("synced_model") or ""), str(entry.get("synced_effort") or "")
    model = ext_model or had[0]
    effort = ext_effort or ("" if model.startswith("gemini-pro-orchestrator") and ext_model else had[1])
    if (model, effort) == had and ("synced_model" in entry or "synced_effort" in entry):
        return None
    return ext_model, ext_effort, model, effort


def _sync_external_model(store: Any, session_id: str, row: dict[str, Any], item: Item, news: Optional[News],
                         entry: dict[str, Any]) -> bool:
    """Sync model and thinking effort changes from an external app onto the session branch.

    Tracks the last observed external ``(synced_model, synced_effort)`` in ``entry`` so that
    local picks made in OpenProgram are never overwritten until the external app itself moves
    to a different model or effort.
    """
    if (moved := _moved_model(item, news, entry)) is None or not _is_primary_source(row, item, entry):
        return False
    ext_model, ext_effort, model, effort = moved
    provider, harness = ENGINES[item.agent]
    from openprogram.state.store.session.branch_config import config_for_branch
    target_branch = row.get("active_branch_id")
    current = config_for_branch(row, target_branch)
    if current.get("harness") != harness and current.get("provider_override") != provider:
        return False

    updates: dict[str, Any] = {}
    if ext_model and ext_model != current.get("model_override"):
        updates["model_override"] = ext_model
    if ext_effort is not None and ext_effort != current.get("thinking_effort"):
        updates["thinking_effort"] = ext_effort
    elif ext_model and ext_model.startswith("gemini-pro-orchestrator") and current.get("thinking_effort") is not None:
        updates["thinking_effort"] = None

    entry["synced_model"] = model
    entry["synced_effort"] = effort
    if not updates:
        return False
    store.update_branch_config(session_id, target_branch, updates)
    notify_settings_changed(session_id)
    return True


def _sync_external_pinned(
    store: Any,
    session_id: str,
    row: dict[str, Any],
    agent: str,
    source_id: str,
    ext_pinned: Optional[bool],
    entry: dict[str, Any],
) -> bool:
    """Sync inbound ``pinned`` changes from an external app with anti-clobber protection.

    Tracks ``synced_pinned`` in ``entry``:
    - On first observation (``synced_pinned`` not yet recorded), adopts ``True`` without
      unpinning a conversation the user already pinned in OpenProgram.
    - On subsequent passes, applies both pin and unpin transitions only when the external
      app itself changed from ``synced_pinned``.
    """
    if ext_pinned is None:
        return False
    imported = row.get("imported_from")
    if isinstance(imported, dict):
        primary_id = str(imported.get("source_id") or "")
        primary_agent = str(imported.get("agent") or "")
        if primary_id and source_id != primary_id:
            return False
        if primary_agent and agent != primary_agent:
            return False

    desired = bool(ext_pinned)
    has_prior = "synced_pinned" in entry
    prev = bool(entry.get("synced_pinned")) if has_prior else None
    if has_prior and desired == prev:
        return False
    entry["synced_pinned"] = desired
    current = bool(row.get("pinned"))
    if not has_prior and not desired and current:
        return False
    if current == desired:
        return False
    store.update_session(session_id, pinned=desired)
    return True


def _link(
    store: Any,
    session_id: str,
    item: Item,
    news: Optional[News],
    tip: str,
    row: Optional[dict[str, Any]] = None,
    entry: Optional[dict[str, Any]] = None,
) -> None:
    """Run the conversation on its agent's engine, in the agent's own session. ``row``: it was here
    before its agent had an engine; the session has not seen what was said here since."""
    provider, harness = ENGINES[item.agent]
    values: dict[str, Any] = {"provider_override": provider, "harness": harness}
    model, effort = _model_and_effort(item, news)
    if model:
        values["model_override"] = model
    if effort:
        values["thinking_effort"] = effort
    if row is not None and row.get("head_id"):
        from openprogram.state.store.session.branch_config import config_for_branch
        current = config_for_branch(row, row.get("active_branch_id"))
        values.update(model_override=model, thinking_effort=effort)
        if not current.get("harness"):
            values["harness_return"] = {name: current.get(name) for name in _RETURN_FIELDS}
    store.update_branch_config(session_id, None, values)
    if isinstance(entry, dict) and (model or effort):
        entry["synced_model"] = model or ""
        entry["synced_effort"] = effort or ""
    _write_records(store, session_id, item.id, None, tip, provider)


# Writing


class _Busy(Exception):
    """An engine turn started in the agent session after it was read."""


class _Bringing:
    """One source in one write of its conversation."""

    def __init__(self, store: Any, conversation: Any, w: Any, item: Item, news: News, entry: dict[str, Any], *, running: bool) -> None:
        self.store, self.conversation, self.w, self.item, self.news = store, conversation, w, item, news
        self.session_id = conversation.session_id
        self.entry = {name: value for name, value in entry.items() if name != "session_id"}
        self._before = dict(self.entry)
        self.running = running
        self.write = TurnWriter(store, conversation, w, item.agent, item.id)
        #: How many turns were added, and whether anything else changed.
        self.added = 0
        self.changed = False
        self.shown = True

    def _is_open(self, at: int) -> bool:
        """Whether the turn at ``at`` of the news is still being answered."""
        return self.running and at == len(self.news.turns) - 1

    def grow(self) -> None:
        """Only the last turn that is here got more: nothing else of the conversation is looked at."""
        self.changed = self.write.go_on(self.entry["node"], self.news.turns[0], was_open=True, running=self._is_open(0))
        self.entry.update(self.news.position)

    def append(self, row: dict[str, Any]) -> None:
        """What is new, after what the conversation shows now."""
        news, entry = self.news, self.entry
        provider = self.item.provider
        records = thread_records(row, self.item.id, provider) if provider else []
        own = {str(turn) for record in records for turn in record.get("own_turns") or () if turn}
        tip = _tip(records, entry.get("last_node_id"))
        if entry.get("engine") and "turns" not in entry and self.item.agent == CODEX:
            # Started here: what it had when first seen is here already.
            entry.update(news.position, node=None, own=self._last_own(own))
            return
        after, shown = self._after(row, tip)
        self.shown = shown
        if news.whole:
            new, branch = self._align(tip, own)
        else:
            new, branch = range(1, len(news.turns)), None
            if entry.get("node") is not None:
                self._last(news.turns[0], entry["node"])
        if new is None:
            return      # it lost its last turns and has no new ones: what is here stays, and where it was read to
        if branch is not None:
            after = branch
        number, last = int(entry.get("next") or entry.get("turns") or 0), None
        sent = self._sent(after) if records else []
        for at in new:
            turn = news.turns[at]
            if self._ran_here(turn, own, sent):
                entry["node"] = None
                continue
            number = self.write.free(number)
            self.write.root(turn.timestamp)
            after = last = self.write.add(turn, number, after, running=self._is_open(at))
            entry.update(node=number, next=number + 1)
            number += 1
            self.added += 1
        entry.update(news.position, own=self._last_own(own) or entry.get("own"))
        if last is not None:
            active_branch: Optional[str] = None
            branch_switched = False
            known_branches: Optional[set[str]] = None
            if shown:
                before_branch = row.get("active_branch_id")
                self.store.set_head(self.session_id, last)
                after_meta = self.store.get_session_meta(self.session_id) or {}
                active_branch = after_meta.get("active_branch_id")
                branch_switched = bool(active_branch and active_branch != before_branch)
                refs = after_meta.get("branch_refs") or row.get("branch_refs") or {}
                if isinstance(refs, dict) and refs:
                    known_branches = {str(k) for k in refs.keys() if k}
            if provider:
                # The session has these turns: the engine hands it only what follows.
                _write_records(
                    self.store, self.session_id, self.item.id, tip, last, provider,
                    branch_id=active_branch,
                    branch_switched=branch_switched,
                    known_branches=known_branches,
                    shown=shown,
                )
            entry["last_node_id"] = last
        elif tip:
            entry["last_node_id"] = tip

    def _last(self, turn: NewTurn, number: int) -> None:
        if turn.skip or (not turn.blocks and not self.entry["blocks"]):
            self.changed |= self.write.go_on(number, turn, was_open=bool(self.entry.get("open")), running=self._is_open(0))
            return
        user, reply = (self.w.find(id) for id in (f"{self.write.prefix}_{number:04d}", reply_id(self.write.prefix, number)))
        if user is not None:
            self.changed |= self.write.correct(user, reply, turn, running=self._is_open(0))

    def _last_own(self, own: set[str]) -> Optional[str]:
        return next((turn.turn_id for turn in reversed(self.news.turns) if turn.turn_id in own), None) if own else None

    def _after(self, row: dict[str, Any], tip: Optional[str]) -> tuple[str, bool]:
        """Where the app's new turns go, and whether they become what the conversation shows: after the
        head when the source's last turn here is on its branch (it went on here, or not at all); after
        that turn, leaving the head where it is, when another branch is shown."""
        head = row.get("head_id")
        if not head or not tip or head == tip:
            return head or tip or ROOT, True
        found = self.w.sql("SELECT hidden FROM node WHERE id=?", (tip,)).fetchone()
        if found is None or found[0] is not None or self.conversation.leads_back(head, tip):
            return head, True
        return tip, False

    def _sent(self, after: str) -> list[str]:
        """The messages sent here on the branch that ends at ``after``, as the app's reading has them."""
        if self.item.agent == CODEX or not any(not turn.turn_id and not turn.answered for turn in self.news.turns):
            return []
        return [remove_secret_values(str(node.output or "")).strip() for node in self.conversation.chain(after)
                if node.role == "user" and (node.metadata or {}).get("source") != "import"]

    @staticmethod
    def _ran_here(turn: NewTurn, own: set[str], sent: list[str]) -> bool:
        if turn.turn_id:
            return turn.turn_id in own
        if turn.answered:
            return False
        # A message an engine here sent and stopped before any answer: DeepSeek Harness names no id for
        # it, but the conversation shows it already (after any handoff note).
        text = turn.text.strip()
        for at, was in enumerate(sent):
            if was and (text == was or text.endswith("\n\n" + was)):
                del sent[at]        # one message sent here stands for one turn
                return True
        return False

    def _align(self, tip: Optional[str], own: set[str]) -> tuple[Optional[range], Optional[str]]:
        """Compare every turn of the source with what is here, and correct what says something else.

        The turns that are new, and the reply a branch for them begins after where the source took another
        path. No turns at all (None) where it only lost some."""
        turns, here = self.news.turns, self._here(tip)
        places: dict[Any, list[int]] = {}
        for at, turn in enumerate(turns):
            for name in filter(None, (turn.fingerprint, turn.message_id, turn.timestamp and milliseconds(turn.timestamp))):
                places.setdefault(name, []).append(at)
        known = {facts.get(name) for _number, _user, _reply, facts, _last in here for name in ("import_id", "import_fingerprint")} - {None}
        next_at, common, place = 0, None, -1
        for position, (number, _user, _reply, facts, _last) in enumerate(here):
            if number is None:
                continue
            identity = facts.get("import_id")
            at = next((at for name in (identity, facts.get("import_fingerprint")) if name
                       for at in places.get(name, ()) if at >= next_at
                       and not (self.item.agent == CODEX and identity and turns[at].message_id
                                and identity != turns[at].message_id)), None)
            purged = facts["state"] == "purged"
            if at is None and not facts.get("import_id") and len(asked := places.get(facts["asked"], ())) == 1 and (
                    asked[0] >= next_at and (purged or not turns[asked[0]].message_id)):
                at = asked[0]       # its app gives a message no id, but only one was asked at that time
            if at is None and purged and next_at < len(turns) and not turns[next_at].timestamp and (
                    known.isdisjoint((turns[next_at].message_id, turns[next_at].fingerprint))):
                at = next_at        # nothing tells it but its place; what the owner purged does not come back
            if at is not None:
                self._compare(here[position], turns[at], at)
                next_at, common, place = at + 1, position, at
        # Turns that ran here and follow that one stand too, and what they left is the message after it.
        stands = here[common][4] if common is not None else None
        follow = iter(here[0 if common is None else common + 1:])
        while place + 1 < len(turns) and turns[place + 1].turn_id in own:
            place += 1
            stands = next((last for number, _user, _reply, _facts, last in follow if number is None), stands)
        # Paginated rollout continuation (e.g. Codex ``history_mode="paginated"`` rolling into a
        # new segment file with non-null ``history_base``): none of the new segment's turns appear
        # in the prior segment's history yet, so append seamlessly instead of branching from ROOT.
        is_paginated_rollover = (
            common is None
            and not self.news.rolled_back
            and bool(self.news.continuation)
            and bool(self.news.path)
            and bool(self.entry.get("path"))
            and self.news.path != self.entry.get("path")
        )
        if is_paginated_rollover:
            return range(place + 1, len(turns)), None
        lost = [entry for entry in here[0 if common is None else common + 1:]
                if entry[0] is not None and entry[3]["state"] != "purged" and not str(entry[3].get("text")).startswith(_INTERRUPTED)]
        was_own = self.entry.get("own")
        rewound = bool(lost) or bool(was_own and was_own in own and all(turn.turn_id != was_own for turn in turns))
        if common is not None:
            self.entry["node"] = here[common][0]
        if not rewound:
            return range(place + 1, len(turns)), None
        if place + 1 >= len(turns):
            return None, None
        self.changed = True
        return range(place + 1, len(turns)), stands or ROOT

    def _compare(self, here: tuple, turn: NewTurn, at: int) -> None:
        _number, user, reply, _facts, _last = here
        self.changed |= self.write.correct(user, reply, turn, running=self._is_open(at))

    def _here(self, tip: Optional[str]) -> list[tuple[Optional[int], int, Optional[int], dict[str, Any], str]]:
        """The turns on the branch that ends at ``tip``, oldest first: the number of one that came in (None
        for one that ran here), the numbers of its message and reply, the message's facts and the last id."""
        n = self.w.find(tip) if tip else None
        rows = [] if n is None else self.w.sql(
            "WITH RECURSIVE up(n, id, role, created, status, attrs, before) AS (SELECT n, id, role, created, status, attrs, predecessor FROM node "
            "WHERE n=? UNION ALL SELECT node.n, node.id, node.role, node.created, node.status, node.attrs, node.predecessor FROM up "
            "JOIN node ON node.n=up.before) SELECT n, id, role, created, status, attrs FROM up", (n,)).fetchall()[::-1]
        found: list[tuple[Optional[int], int, Optional[int], dict[str, Any], str]] = []
        prefix = self.write.prefix + "_"
        for n, id, role, created, state, attrs in rows:
            if role == "user":
                facts = json_cell(attrs) or {}
                if facts.get("display") == "root":
                    continue
                number = int(id[len(prefix):]) if id.startswith(prefix) and id[len(prefix):].isdigit() else None
                facts.update(asked=created, state=state)
                if number is not None:
                    text = self.conversation.get(id)
                    facts["text"] = text.output if text is not None else ""
                found.append((number, n, None, facts, id))
            elif role == "llm" and found:
                number, user, reply, facts, _last = found[-1]
                found[-1] = (number, user, n if reply is None else reply, facts, id)
        return found

    def note(self, stamp: Optional[list], open_now: bool, *, write_if_same: bool = True) -> None:
        """Keep how far the source is here."""
        news, item = self.news, self.item
        # One waiting for its answer is read again until it has one or stops waiting, one here in part until
        # the rest is.
        behind = news.waiting or news.more
        self.entry.update(path=news.path, title=news.title,
                          last_message_at=item.updated_at - 1 if behind else item.updated_at)
        for name, value in (("file_stamp", None if news.more else stamp), ("open", open_now or None)):
            if value is None:
                self.entry.pop(name, None)
            else:
                self.entry[name] = value
        # Skip a no-op record commit (which would bump the record stamp and trigger index.refresh)
        # when no conversation content or bookmark field changed besides imported_at.
        if not write_if_same and not self.added and not self.changed and self.entry == self._before:
            return
        self.entry["imported_at"] = time.time()
        self.w.put(SPACE, source_key(item.agent, item.id), self.entry)


def _write(store: Any, item: Item, news: News, reading: Reading, *, open_now: bool,
           into: Callable[[_Bringing], None], session_id: str, create: bool = False, durable: bool = True) -> _Bringing:
    """Write ``news`` in one transaction with where it ends. ``into(bringing)`` does it."""
    # Written only if no engine turn started since the reading: one that did may be in it, its ids not yet
    # kept. No turn starts while this writes.
    provider = item.provider
    with engine_turns.unchanged((provider, item.id), reading.since) if provider else nullcontext(True) as still:
        if not still:
            raise _Busy()
        pair = store._open(session_id, create_if_missing=create)
        if pair is None:
            raise Wanted()
        conversation = pair[0]
        with store._head_file_lock(conversation, durable=durable), conversation.writing() as w:
            now = w.get(SPACE, source_key(item.agent, item.id)) or {}
            if entry_state(now) != (entry_state({}) if create else reading.seen):
                raise Wanted()      # another process wrote it meanwhile
            bringing = _Bringing(store, conversation, w, item, news, now, running=open_now)
            into(bringing)
            bringing.note(reading.stamp, open_now, write_if_same=create)
        if bringing.write.took_out:
            record_removal.clean(conversation.record)
            removal.follow(conversation.record)
        return bringing


def create(store: Any, item: Item, news: News, reading: Reading, session_id: str, agent_id: str, *, open_now: bool = False,
           source: Optional[str] = None, project: Optional[tuple[Optional[str], bool]] = None) -> _Bringing:
    """Make the conversation ``session_id`` from ``news``. ``project``: its project, and whether that is settled."""
    if (follower := old_imports.follower_of(store.conversations_path, source_key(item.agent, item.id))) is not None:
        raise old_form.StillOld(follower, "this conversation of another app goes on in it")
    if old_form.any_waits(store.conversations_path) or (
            until := old_form.out_of_sight(store.conversations_path)) is not None and (news.started_at or 0) <= until:
        raise old_form.StillOld("a conversation that is not converted yet may have come from this source")
    ext_project = getattr(item, "external_project", None)
    projectless = bool(getattr(item, "projectless", False))
    project_id, settled = project or project_of(
        news.cwd, external_project=ext_project, projectless=projectless,
    )
    ext_key = external_project_key(ext_project, projectless)
    created = news.started_at or time.time()

    def into(bringing: _Bringing) -> None:
        imported_meta: dict[str, Any] = {
            "agent": item.agent, "source_id": item.id, "path": news.path, "cwd": news.cwd,
            "imported_at": time.time(), "title": news.title or "", "placed": settled,
        }
        if settled:
            imported_meta["placed_project_id"] = project_id or "default"
        if ext_key is not None:
            imported_meta["external_project"] = ext_key
        store.create_session(
            session_id, agent_id, title=news.title or AGENT_LABELS.get(item.agent, item.agent), source=source or item.agent, created_at=created,
            imported_from=imported_meta,
            **({"pinned": True} if item.pinned is True else {}),
            **({"project_id": project_id} if project_id else {}))
        if item.pinned is not None:
            bringing.entry["synced_pinned"] = bool(item.pinned)
        bringing.write.root(created)
        bringing.append({})
        last = bringing.entry.get("last_node_id")
        if last and item.provider:
            _link(store, session_id, item, news, last, entry=bringing.entry)
        store.update_session(session_id, updated_at=item.updated_at or news.updated_at or time.time())
    return _write(store, item, news, reading, open_now=open_now, into=into, session_id=session_id, create=True)


def append(store: Any, item: Item, news: News, entry: dict[str, Any], reading: Reading, *, open_now: bool = False) -> _Bringing:
    """Write what is new in a conversation that is here."""
    session_id = entry["session_id"]
    if _only_grows(news, entry, open_now):
        return _grow(store, item, news, reading, session_id)

    def into(bringing: _Bringing) -> None:
        bringing.append(store.get_session_meta(session_id) or {})
        bringing.changed |= bool(_take_shown(
            store, session_id, store.get_session_meta(session_id) or {}, item, news, bringing.entry,
            news.title, news.title_is_fallback, model=bringing.shown))
        if bringing.added or bringing.changed:
            store.update_session(session_id, updated_at=item.updated_at or time.time())
    return _write(store, item, news, reading, open_now=open_now, into=into, session_id=session_id)


def _grow(store: Any, item: Item, news: News, reading: Reading, session_id: str) -> _Bringing:
    """Write what a running reply got. The source still has what a power failure takes from the last second."""
    return _write(store, item, news, reading, open_now=True, into=_Bringing.grow, session_id=session_id, durable=False)


def _only_grows(news: News, entry: dict[str, Any], open_now: bool) -> bool:
    """Whether the news is a reply being written that got more, and nothing besides."""
    return (open_now and bool(entry.get("open")) and not news.whole and len(news.turns) == 1 and entry.get("node") is not None
            and news.turns[0].skip == entry["blocks"] and news.turns[0].skip > 0 and news.title == entry.get("title"))


_ATTACHMENT_PREVIEW_RE = re.compile(r"<attachment-preview[^>]*>.*?</attachment-preview>", re.DOTALL)
_FILE_TAG_RE = re.compile(r"<file [^>]*>.*?</file>", re.DOTALL)
_ATTACHMENT_BRACKET_RE = re.compile(r"\[attach(?:ed(?:\s+file)?|ment):[^\]]*\]", re.IGNORECASE)
_MEDIA_PLACEHOLDER_RE = re.compile(
    r"\[(?:image(?:\s*#\d+)?|pdf|video|audio|file|document(?::[^\]]*)?)\]",
    re.IGNORECASE,
)


def _strip_attachment_placeholders(text: str) -> str:
    """Remove attachment markers and media placeholders so attachment-only turns are skipped."""
    from openprogram.state.messages import attachment_markers

    cleaned = _ATTACHMENT_PREVIEW_RE.sub("", text or "")
    cleaned = attachment_markers.strip_markers(cleaned)
    cleaned = _ATTACHMENT_BRACKET_RE.sub("", cleaned)
    cleaned = _FILE_TAG_RE.sub("", cleaned)
    cleaned = _MEDIA_PLACEHOLDER_RE.sub("", cleaned)
    return cleaned.strip()


def _stored_title_candidate(raw: Any) -> str:
    """Extract a clean non-scaffolding fallback title from one stored user message, or ``""``."""
    text = remove_secret_values(unwrap_owner_input(str(raw or "")))
    text = _strip_attachment_placeholders(text)
    text = strip_title_file_scaffolding(text)
    text = clean_user_text(text)
    text = strip_title_file_scaffolding(text)
    if not text:
        return ""
    candidate = fallback_title(text)
    if not candidate or is_scaffolding_title(candidate):
        return ""
    return candidate


def _needs_scaffolding_repair(row: dict[str, Any], item: Item, entry: dict[str, Any]) -> bool:
    """True when an imported session's stored title is scaffolding and has not yet been checked."""
    imported = row.get("imported_from")
    if not isinstance(imported, dict):
        return False
    if not _is_primary_source(row, item, entry):
        return False
    if (row.get("extra_meta") or {}).get("_user_titled"):
        return False
    current = str(row.get("title") or "").strip()
    if not current or not is_scaffolding_title(current):
        return False
    return entry.get("scaffolding_checked") != [current, entry.get("turns")]


def _fallback_title_from_conversation(
    conv_rec: Any,
    w: Any,
    row: dict[str, Any],
    entry: dict[str, Any],
) -> str:
    """Derive a clean fallback title from the conversation's stored user messages."""
    tip = row.get("head_id") or entry.get("last_node_id")
    tip_n = w.find(tip) if tip else None
    if tip_n is not None:
        user_rows = w.sql(
            "WITH RECURSIVE up(n, id, role, attrs, before) AS ("
            "SELECT n, id, role, attrs, predecessor FROM node WHERE n=? "
            "UNION ALL "
            "SELECT node.n, node.id, node.role, node.attrs, node.predecessor FROM up "
            "JOIN node ON node.n=up.before"
            ") SELECT id, attrs FROM up WHERE role='user'",
            (tip_n,),
        ).fetchall()[::-1]
    else:
        user_rows = w.sql(
            "SELECT id, attrs FROM node WHERE role='user' ORDER BY n LIMIT 32"
        ).fetchall()
    for node_id, attrs in user_rows:
        facts = json_cell(attrs) or {}
        if facts.get("display") == "root":
            continue
        node = conv_rec.get(node_id)
        if node is None:
            continue
        candidate = _stored_title_candidate(node.output)
        if candidate:
            return candidate
    return ""


def _title_from_app(row: dict[str, Any], item: Item, title: str, entry: dict[str, Any],
                    fallback: bool) -> dict[str, Any]:
    """The fields that give the conversation its app's title; none where it keeps its own.

    One renamed here keeps that name. One whose external title was overwritten by OpenProgram's
    automatic background titler (``_auto_titled`` without ``_user_titled``) gets it back.

    When a session follows multiple external threads (e.g. a split-off ``engine`` thread alongside
    the primary imported thread), only the primary ``imported_from`` source may retitle the session.
    """
    imported = row.get("imported_from")
    clean = (title or "").strip()
    if not isinstance(imported, dict) or not clean:
        return {}
    if not _is_primary_source(row, item, entry) or (entry.get("engine") and not imported.get("source_id")):
        return {}
    extra = row.get("extra_meta") or {}
    if extra.get("_user_titled") or "title" in untold(row):
        return {}
    current = str(row.get("title") or "").strip()
    known = imported.get("title")
    auto_titled = bool(extra.get("_auto_titled"))
    if current == clean:
        return {"imported_from": {**imported, "title": clean}} if known != clean else {}
    agent_label = AGENT_LABELS.get(str(imported.get("agent") or ""), "")
    # Never overwrite an existing real session title with a turn-0 fallback snippet when
    # the source app temporarily or permanently cleared its summary title (still allowing
    # repair of older envelope- or scaffolding-prefixed titles).
    if (
        fallback
        and current
        and (not agent_label or current != agent_label)
        and not is_scaffolding_title(current)
    ):
        return {}
    can_replace = (
        (known is not None and current == known)
        or auto_titled
        or not current
        or (bool(agent_label) and current == agent_label)
        or is_scaffolding_title(current)
    )
    if not can_replace:
        return {}
    fields: dict[str, Any] = {"title": clean, "imported_from": {**imported, "title": clean}}
    if auto_titled:
        fields["_auto_titled"] = False
    return fields


def _take_shown(store: Any, session_id: str, row: dict[str, Any], item: Item, news: Optional[News],
                entry: dict[str, Any], title: str, fallback: bool, *, model: bool = True) -> dict[str, Any]:
    """Take over what its app changed on a conversation beside its messages: title, pin, model and
    effort. In a write of the conversation, whose ``entry`` keeps what the app has now. The changes."""
    taken: dict[str, Any] = {}
    fields = _title_from_app(row, item, title, entry, fallback)
    if fields:
        store.update_session(session_id, **fields)
        if "title" in fields:
            taken["title"] = fields["title"]
    # A pin set here that its app does not have yet stands.
    if "pinned" not in untold(row) and _sync_external_pinned(
            store, session_id, row, item.agent, item.id, item.pinned, entry):
        taken["pinned"] = bool(item.pinned)
    if model and _sync_external_model(store, session_id, store.get_session_meta(session_id) or row, item, news, entry):
        taken["model"] = entry["synced_model"]
    return taken


def take_shown(store: Any, session_id: str, item: Item, entry: dict[str, Any],
               row: Optional[dict[str, Any]] = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """:func:`_take_shown` for a conversation whose messages stand; written only where something moved.
    Its title is made from what is here where the app has none and it is a file's name. The changes,
    and the conversation's entry."""
    title = remove_secret_values(item.title or "").strip()
    if item.title_is_fallback and is_scaffolding_title(title):
        title = ""
    row = row or store.get_session_meta(session_id)
    if row is None:
        return {}, entry
    if not (_title_from_app(row, item, title, entry, item.title_is_fallback)
            or (title and title != str(entry.get("title") or "").strip())
            or (not title and _needs_scaffolding_repair(row, item, entry))
            or (item.pinned is not None and entry.get("synced_pinned") is not bool(item.pinned))
            or _moved_model(item, None, entry) is not None):
        return {}, entry
    pair = store._open(session_id)
    if pair is None:
        return {}, entry
    record, key = pair[0], source_key(item.agent, item.id)
    with store._head_file_lock(record), record.writing() as w:
        now = w.get(SPACE, key) or {}
        before = dict(now)
        row = store.get_session_meta(session_id) or row
        fallback = item.title_is_fallback
        if title:
            now["title"] = title
        elif _needs_scaffolding_repair(row, item, now):
            title, fallback = _fallback_title_from_conversation(record, w, row, now), True
            now["scaffolding_checked"] = [str(row.get("title") or "").strip(), now.get("turns")]
        taken = _take_shown(store, session_id, row, item, None, now, title, fallback)
        if fallback and "title" in taken:
            now["title"] = title
            now.pop("scaffolding_checked", None)
        if now != before:
            w.put(SPACE, key, now)
    return taken, {**now, "session_id": session_id}


def sync(found: list[Item], *, store: Any = None, agent_id: Optional[str] = None, settle: float = 0.0,
         live: Optional[dict[Any, Any]] = None, refresh: Optional[set[tuple[str, str]]] = None,
         took: Optional[dict[tuple[str, str], float]] = None) -> list[dict[str, Any]]:
    """Bring every changed conversation of ``found`` in; one row per conversation that changed.

    ``live`` names the conversations being answered in their app now (by agent and source id, or by source
    id): the last turn of each is written running, and ends once it is over. One whose ``reading`` does not
    go on from what is here is left as it is, with the status ``wanted``: it is given again, read whole.
    ``took`` gets the CPU time of each."""
    from .app_removals import in_trash
    from .service import _default_agent_id, _default_store

    results: list[dict[str, Any]] = []
    if not found:
        return results
    store = store or _default_store()
    one = _One(store, Followed(store), agent_id or _default_agent_id, settle)
    held = in_trash()
    live = live or {}
    with stopping.items():
        for item in timed(found, took, lambda item: (item.agent, item.id)):
            if stopping.requested():
                break  # the worker is stopping; the next start goes on from here
            stopping.working_on(f"importing {item.agent} conversation {item.id}")
            if source_key(item.agent, item.id) in held:
                continue  # in OpenProgram's trash: neither brought in nor followed until restored
            row = one.bring(item, open_now=(item.agent, item.id) in live or item.id in live,
                            asked=(item.agent, item.id) in (refresh or ()))
            if row is not None:
                results.append({"agent": item.agent, "source_id": item.id, **row})
    return results


class _One:
    def __init__(self, store: Any, followed: Followed, agent_id: Any, settle: float) -> None:
        self.store, self.followed, self.agent_id, self.settle = store, followed, agent_id, settle
        self.until = cache(lambda: old_form.out_of_sight(store.conversations_path))

    def bring(self, item: Item, *, open_now: bool, asked: bool) -> Optional[dict[str, Any]]:
        """One conversation; its row, None where there is nothing to say."""
        placed: dict[str, Any] = {}
        try:
            for whole in (False, True):
                try:
                    return self._bring(item, open_now, asked, whole, placed)
                except Wanted:
                    if item.reading is not None:
                        return {"status": "wanted", **placed}
            return {"status": "deferred", **placed}     # another process writes it all the time
        except _Busy:
            return {"status": "deferred"}       # an engine turn started there since it was read
        except old_form.StillOld:
            return {"status": "deferred"}       # it goes on in a conversation that has no record yet
        except Exception as exc:  # noqa: BLE001 - one unreadable conversation must not stop the rest
            _log.warning("%s conversation %s not synced", item.agent, item.id, exc_info=True)
            return {"status": "failed", "error": str(exc)}

    def _bring(self, item: Item, open_now: bool, asked: bool, whole: bool, placed: dict[str, Any]) -> Optional[dict[str, Any]]:
        store, reading = self.store, item.reading
        if reading is not None and reading.news is not None and reading.grows and open_now:
            # Whether the conversation is where the reader found it is asked in the write.
            bringing = _grow(store, item, reading.news, reading, reading.grows)
            return self._row(reading.news, bringing, reading.grows, "unchanged", placed)
        entry = entry_of(self.followed, item, self.until)
        session_id = None if entry.get("gone") else entry.get("session_id")
        if left_alone(item, entry) or (not session_id and is_deleted(
                store, entry.get("session_id") or session_id_for(item.agent, item.id))):
            return None
        if reading is not None and reading.more:
            open_now = False    # of a part, the last turn is complete, whatever the conversation is doing
        row = None
        if session_id and not (reading is not None and reading.news is not None and _only_grows(reading.news, entry, open_now)):
            row = store.get_session_meta(session_id)
            if row is not None and place_once(
                store, session_id, row, item.cwd,
                external_project=getattr(item, "external_project", None),
                projectless=bool(getattr(item, "projectless", False)),
            ):
                placed.update(session_id=session_id, placed=True)
                row = store.get_session_meta(session_id)
            tip = entry.get("last_node_id") or (row or {}).get("head_id")
            if item.provider and row is not None and tip and not (row.get(THREADS_FIELD) or {}).get(item.provider):
                _link(store, session_id, item, None, tip, row)      # it came in before its engine existed
        if reading is None:
            item.take_written()
        stamp = item.stamp(open_now) if reading is None else reading.stamp
        if not asked and not whole and at_rest(item, entry, stamp, open_now):
            taken: dict[str, Any] = {}
            if session_id:
                taken, entry = take_shown(store, session_id, item, entry, row)
            if session_id:
                self._stands(item, entry)
            if placed or taken:
                return {"status": "unchanged", "turns_added": 0, "session_id": session_id,
                        **({"refreshed": True} if taken else {}),
                        **({"title": taken["title"]} if "title" in taken else {}), **placed}
            return None
        if item.running():
            return {"status": "deferred"}       # read once the turn an engine here is writing ends
        if self.settle and time.time() - item.updated_at < self.settle:
            # Still being written: read once it rests, not on every poll while it streams.
            return {"status": "deferred"}
        if reading is None:
            reading = read_item(item, entry, live=open_now, asked=True, whole=whole)
        news = reading.of(entry)
        left_out = {"path": news.path, "last_message_at": item.updated_at - 1 if news.waiting else item.updated_at,
                    **({"file_stamp": reading.stamp} if reading.stamp is not None else {})}
        if (news.whole or not session_id) and not any(turn.answered for turn in news.turns) and not (
                session_id and news.rolled_back):
            if session_id:
                return {"status": "deferred"}       # the source is being rewritten
            self.followed.leave_out(item.agent, item.id, left_out)
            return {"status": "deferred"} if news.waiting else None
        if session_id:
            bringing = append(store, item, news, entry, reading, open_now=open_now)
            status = "appended" if bringing.added else "unchanged"
        elif item.originator == codex_threads.OPENPROGRAM_ORIGINATOR:
            # An engine here started it, and its conversation is not here any more.
            self.followed.leave_out(item.agent, item.id, left_out)
            return None
        else:
            if news.first or not news.whole:
                raise Wanted()      # made anew, it needs every turn
            session_id = new_id(store, item.agent, item.id, after=entry.get("session_id"))
            if is_deleted(store, session_id):
                return None
            agent_id = self.agent_id() if callable(self.agent_id) else self.agent_id
            bringing = create(store, item, news, reading, session_id, agent_id, open_now=open_now)
            status = "created"
        return self._row(news, bringing, session_id, status, placed)

    @staticmethod
    def _row(news: News, bringing: _Bringing, session_id: str, status: str, placed: dict[str, Any]) -> dict[str, Any]:
        return {"session_id": session_id, "status": status, "turns_added": bringing.added, "waiting": news.waiting,
                "title": news.title, **({"refreshed": True} if bringing.changed and not bringing.added else {}), **placed}

    def _stands(self, item: Item, entry: dict[str, Any]) -> None:
        """Nothing is new. The catalog may be behind the record: it is told of the end of a reply only."""
        if self.followed.listed(item.agent, item.id) != entry:
            pair = self.store._open(entry["session_id"])
            if pair is not None:
                self.followed.catalog.update(pair[0].record)


__all__ = ["ENGINES", "Item", "SHARED_KEY", "THREADS_FIELD", "append", "at_rest", "create", "left_alone", "read_item", "read_parts", "sync",
           "thread_records"]
