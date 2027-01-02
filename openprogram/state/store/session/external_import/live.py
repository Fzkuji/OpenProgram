"""Other apps' conversations kept in OpenProgram as they are written.

Every app ``app_sync`` and ``codex_sync`` bring in is followed: the
Claude app and ``claude`` in a terminal, DeepSeek Harness, Antigravity
(the app and ``agy``), Cursor (the editor and ``cursor-agent``), Hermes,
Codex. Within about a second of a change to one of their files what was added
is written, and OpenProgram's clients are told what each conversation is doing
(``on_activity``: thinking, or the tool running).

The work is split. A :class:`Follower` reads, in the ``follow`` process where
there is one (``feed``, ``operations/utility_host``); a :class:`Writer` decides
and writes, always in the process that owns the conversations. :func:`run` is
the loop between them: it asks for the next batch, writes it, and says with the
next question what became of it. It has one batch at a time, so a slow write
holds the reading back, and either side may end at any moment: what was not
written is read again.

Three things wake the follower (after magpie's ``dirent`` watch and Ping Island's
per-file watch):

* the file system's own notices (``host/_platform/file_events``), gathered
  for ``GATHER_SECONDS``;
* a look every ``HOT_SECONDS`` at the size and time of the files being
  written now and of the databases an app holds open. macOS tells of a write
  to a file held open only once it is closed, and Codex keeps its rollout
  open; a notice can also be dropped;
* a full pass every ``RECONCILE_SECONDS``, for anything both missed.

What an app archived or deleted is followed as soon as its list was read with a
change of that kind (``Follower.shows_other``), and on every full pass.

A wake costs what changed, not what there is. Each changed path names one
conversation's file or what one app lists its conversations from
(``app_files``); any other file under the folders wakes nothing, the
``-shm`` file SQLite rewrites on the loop's own reads among them. A wake looks
at the conversations named and at those being answered; it lists an app again
only when its list moved or a file it does not know appears. Only whole lines
are read, so a session being written is read as far as it is written.

What costs more is done less often: wakes are ``MIN_WAKE_INTERVAL_SECONDS``
apart, and a list, or a conversation whose last two readings were both dear,
rests ``REST`` times as long as it took. A conversation whose turn starts or
ends is written at once all the same.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Callable, Generator, Iterable, Optional, Protocol

from openprogram.host._platform import changes, stopping
from openprogram.host._platform.changes import file_state as _stat
from openprogram.state.store.record import old_form
from openprogram.state.store.record.record import conversations_root
from . import antigravity, app_removals, app_sync, bring, claude_code, codex, codex_sync, codex_threads, cursor, deepseek_harness, engine_turns, hermes
from .app_files import AppFiles, Kind
from .bring import Item
from .claude_live import registry, registry_dir, transcripts
from .followed import Followed, key as source_key
from .model import AGENT_LABELS, ANTIGRAVITY, CLAUDE_CODE, CODEX, CURSOR, DEEPSEEK_HARNESS, HERMES, Activity
from .reading import decode, encode
from .sanitize import remove_secret_values

_log = logging.getLogger(__name__)

#: How long file notices are gathered before a wake.
GATHER_SECONDS = 0.25
#: How often the files being written now are looked at.
HOT_SECONDS = 1.0
#: How long after the last write a file is polled at ``HOT_SECONDS``.
HOT_FAST_SECONDS = 60.0
#: Polling cadence for files that rested longer. The databases an app holds open are always looked
#: at: what is archived there shows here after this long.
HOT_WARM_SECONDS = 5.0
#: Bound the transcript work in a production wake so the loop can publish and handle new writes.
SYNC_BATCH_SIZE = 12
#: How many more a wake takes of those that stand as they were written here. Nothing of them is
#: read; the Worker looks at what it keeps of each (its place, whether it was deleted here).
UNCHANGED_BATCH_SIZE = 200
#: How much text is read before it is written: a long conversation comes in parts. Python keeps
#: several times the size of the largest batch once it has decoded one.
READ_CHARACTERS = 1024 * 1024
#: Minimum spacing between consecutive wakes when files stream continuously.
MIN_WAKE_INTERVAL_SECONDS = 1.0
#: How long a file counts as being written after its last change.
HOT_WINDOW_SECONDS = 600.0
#: How often everything is read again when OS file events are active.
RECONCILE_SECONDS = 300.0
#: Shorter reconcile cadence when OS file events are unavailable.
FALLBACK_RECONCILE_SECONDS = 60.0
#: Clients are told the list moved on at most this often while a turn streams in.
NOTIFY_SECONDS = 1.0
#: A list, or a conversation, is read again after this many times as long as reading it took.
REST = 10.0
#: A read taking at least this much CPU time counts toward background cooldown escalation.
DEAR_READ_SECONDS = 0.15
#: Number of consecutive expensive background reads before cooldown escalates beyond ``REST * min(took, prev)``.
BG_DEAR_STREAK = 3
#: Maximum cooldown for a continuously-written expensive background conversation not opened here.
BG_MAX_REST_SECONDS = 30.0
#: Maximum cooldown for an actively viewed conversation even when its transcript is long.
VIEWED_MAX_REST_SECONDS = 2.0
#: How far apart an app's list is read again when only names and times in it moved: what
#: is said is in the conversations' own files.
LIST_SPACING_SECONDS = 5.0
#: The apps that keep what is said in the database their list is in.
_IN_DATABASE = (CURSOR, HERMES)

Key = tuple[str, str]
#: What was read of some conversations, as JSON values: ``found`` (``reading.encode``), and which of them are ``live`` and ``asked`` for, by key.
Batch = dict[str, Any]
#: What writing one came to (``Writer.write``): the conversations ``wanted`` whole, the CPU
#: time each ``took``, and the time ``shared`` by all of them.
Written = dict[str, Any]
#: A pass: it hands out what it read and goes on once it is told what became of it.
Steps = Generator[Batch, Written, Any]


class Writer:
    """Writes what a :class:`Follower` read. Every decision and every write is made here, in the
    process that owns the conversations; the follower may be in another."""

    def __init__(self, store=None) -> None:
        self.store = store
        #: What each conversation of the last batch came to, as ``sync`` answers; not those
        #: that are read again whole.
        self.results: list[dict[str, Any]] = []
        self._sessions: set[str] = set()
        self._projects = False

    def write(self, batch: Batch) -> Written:
        began = time.thread_time()
        external_projects = batch.get("external_projects")
        if external_projects:
            from . import placing
            if placing.sync_external_projects(external_projects):
                self._projects = True
        found = [decode(values) for values in batch["found"]]
        live, asked = ({(agent, source_id) for agent, source_id in batch[name]} for name in ("live", "asked"))
        took: dict[Key, float] = {}
        self.results = []
        self.results = bring.sync(found, store=self.store, live=dict.fromkeys(live, True), refresh=asked or None, took=took)
        shared = max(0.0, time.thread_time() - began - sum(took.values()))
        # Kept as each batch is written: a later one that fails leaves these conversations changed.
        for result in self.results:
            placed = result.get("placed")
            self._projects = self._projects or bool(placed)
            if result.get("status") in ("created", "appended") or result.get("refreshed") or placed:
                self._sessions.add(str(result["session_id"]))
        wanted = [_result_key(result) for result in self.results if result.get("status") == "wanted"]
        self.results = [result for result in self.results if result.get("status") != "wanted"]
        return {
            "wanted": wanted,
            "took": [[*key, seconds] for key, seconds in took.items()],
            "shared": shared,
        }

    def take_changes(self) -> tuple[set[str], bool]:
        """The conversations here written to since this was last asked, by session id, and whether
        one was moved into a project: an open one reads which it is in from the list of projects."""
        changed = self._sessions, self._projects
        self._sessions, self._projects = set(), False
        return changed

    def removals(self, standing: dict[str, Any]) -> set[str]:
        """Archive here what the apps archived or deleted (``Follower.standing``); the conversations
        here that changed."""
        ids = {agent: set(standing["ids"].get(agent, ())) for agent in (*app_sync.APPS, CODEX)}
        verdicts = {agent: app_removals.listed(ids[agent]) for agent in (DEEPSEEK_HARNESS, CURSOR, HERMES)}
        for agent, archived in standing["archived"].items():
            verdicts[agent] = app_removals.marked(ids[agent], set(archived))
        # An unavailable Codex catalogue leaves its linked threads undecided,
        # including those sharing a conversation with a different app.
        verdicts.setdefault(CODEX, lambda _source_id, _entry: None)
        return app_removals.follow(self.store or _default_store(), verdicts, standing["read_at"])


def _result_key(result: dict[str, Any]) -> list[str]:
    return [result["agent"], result["source_id"]]


def _path_key(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _live_file_state(path: Path) -> Optional[tuple[int, int]]:
    """Return ``(mtime_ns, size)``, using ``fstat`` on Windows so open-handle appends show immediately."""
    if sys.platform == "win32":
        try:
            with open(path, "rb") as fh:
                st = os.fstat(fh.fileno())
                return st.st_mtime_ns, st.st_size
        except OSError:
            pass
    return _stat(path)


_watching_lock = threading.Lock()
_watching: frozenset[str] = frozenset()


def watching_sessions() -> list[str]:
    """Session ids currently held open by any local or remote transcript viewer."""
    with _watching_lock:
        return sorted(_watching)


def set_watching(session_ids: Iterable[str]) -> None:
    """Update the set of actively viewed sessions (called by ``TranscriptPublisher``)."""
    global _watching
    next_set = frozenset(sid for sid in session_ids if sid)
    with _watching_lock:
        if next_set == _watching:
            return
        _watching = next_set
    asked = _asked
    if asked is not None:
        asked.soon(lambda: None)


class Follower:
    """What is known of the apps' conversations between passes. ``steps`` is one pass: it reads,
    and hands out what is to be written; ``wake`` does both here."""

    def __init__(self, *, claude_homes: Optional[list[Path]] = None, claude_app: Optional[Path] = None,
                 dsh_home: Optional[Path] = None, codex_home: Optional[Path] = None,
                 antigravity_homes: Optional[list[Path]] = None,
                 cursor_homes: Optional[list[Path]] = None, hermes_homes: Optional[list[Path]] = None,
                 store=None) -> None:
        self.claude_homes = [Path(p) for p in (claude_code.default_homes() if claude_homes is None
                                                else claude_homes)]
        self._explicit_claude_app = claude_app is not None
        self.claude_apps = [Path(claude_app)] if claude_app is not None else app_sync.claude_app_dirs()
        self.claude_app = self.claude_apps[0]
        self.dsh_home = Path(dsh_home or deepseek_harness.default_home())
        self.codex_home = Path(codex_home or codex.default_home())
        self.antigravity_homes = [Path(p) for p in (antigravity.default_homes() if antigravity_homes is None
                                                     else antigravity_homes)]
        self.cursor_homes = [Path(p) for p in (cursor.default_homes() if cursor_homes is None else cursor_homes)]
        self.hermes_homes = [Path(p) for p in (hermes.default_homes() if hermes_homes is None else hermes_homes)]
        self.followed = Followed(store)
        self.writer = Writer(store)
        #: Told of each file before it is read (``utility_host/jobs.Job.reads_files``).
        self.starting: Callable[[Optional[Path]], bool] = lambda _path: True
        self.files = self._app_files()
        #: Each app's conversations as last listed, by id, and which have each file.
        self._items: dict[str, dict[str, Item]] = {}
        self._by_file: dict[str, dict[str, set[Key]]] = {}
        #: The conversation files the last listing of their app left out (a subagent's, an
        #: ``exec`` run's): written to, they list nothing again until the next full pass.
        self._left_out: set[str] = set()
        #: What each app showed and had archived when it was last listed, when that was, and what
        #: ``standing`` said last.
        self._shows: dict[str, tuple[frozenset[str], Optional[frozenset[str]]]] = {}
        self._read_at: dict[str, float] = {}
        self._said_shows: dict[str, tuple[frozenset[str], Optional[frozenset[str]]]] = {}
        #: When each app was listed and what that took; when one is to be listed again.
        self._listed_at: dict[str, tuple[float, float]] = {}
        self._owed: dict[str, float] = {}
        #: The state of each file an app lists from, when it was last told of.
        self._list_files: dict[str, Optional[tuple[int, int]]] = {}
        #: Claude Code's running sessions, as its registry said when it last changed.
        self._busy: dict[str, dict] = {}
        self._seen: dict[Key, Any] = {}
        self._pending: dict[Key, None] = {}
        self.batch_size: Optional[int] = None
        self._open: dict[Key, dict] = {}
        #: When each conversation may be read again, and those that moved before that.
        self._rests: dict[Key, float] = {}
        self._took: dict[Key, float] = {}
        self._dear_streak: dict[Key, int] = {}
        self._waiting: set[Key] = set()
        self._watching_keys: set[Key] = set()
        #: Whether the most recent ``_bring`` call crossed ``READ_CHARACTERS`` (hints ``Feed`` to GC).
        self._heavy_pass = False
        self._hot: dict[Path, Optional[tuple[int, int]]] = {}
        self._hot_touched_at: dict[Path, float] = {}
        self._held: dict[Path, Optional[tuple[int, int]]] = {}
        self._held_touched_at: dict[Path, float] = {}
        #: None while Codex's catalogue cannot be read.
        self._codex_archived: Optional[set[str]] = None
        self._codex_projects: list[dict[str, Any]] = []
        self._synced_codex_projects: Optional[tuple] = None
        #: The conversation here of each one being answered, and the app it is shown in.
        self._here: dict[Key, dict[str, str]] = {}
        self.activity: dict[str, dict] = {}
        #: What the last ``wake`` changed (``Writer.take_changes``).
        self.sessions_changed: set[str] = set()
        self.projects_changed: bool = False

    def _app_files(self) -> AppFiles:
        return AppFiles(claude_homes=self.claude_homes, claude_apps=self.claude_apps, dsh_home=self.dsh_home,
                        codex_home=self.codex_home, antigravity_homes=self.antigravity_homes,
                        cursor_homes=self.cursor_homes, hermes_homes=self.hermes_homes)

    def roots(self) -> list[Path]:
        """The folders whose changes wake the loop, those that exist."""
        if not self._explicit_claude_app:
            self.claude_apps = app_sync.claude_app_dirs()
            self.claude_app = self.claude_apps[0]
        self.files = self._app_files()
        candidates = [*(home / "projects" for home in self.claude_homes),
                      *(registry_dir(home) for home in self.claude_homes),
                      *(folder / "claude-code-sessions" for folder in self.claude_apps),
                      self.dsh_home, self.codex_home,
                      *(home / "brain" for home in self.antigravity_homes),
                      # Cursor's and Hermes's stores; not the folders around them, busy with other files.
                      *((home / cursor.EDITOR_DB).parent for home in self.cursor_homes),
                      *(home / "chats" for home in self.cursor_homes), *self.hermes_homes]
        return [path for path in candidates if path.is_dir()]

    def told(self, changed: Iterable[str]) -> set[str]:
        """Of the paths a watcher names, those that concern a conversation, as ``wake`` takes them."""
        files = self.files
        return {found[2] for found in map(files.of, changed) if found is not None}

    def hot_changed(self) -> set[str]:
        """The files being written now, and the databases held open, that changed since the last look."""
        changed = set()
        touched_now = time.monotonic()
        for looked, touched in ((self._hot, self._hot_touched_at), (self._held, self._held_touched_at)):
            for path, last in list(looked.items()):
                now = _live_file_state(path)
                if now != last:
                    looked[path] = now
                    touched[path] = touched_now
                    changed.add(str(path))
        return changed

    @property
    def looks(self) -> bool:
        """Whether there is any file for ``hot_changed`` to look at."""
        return bool(self._hot or self._held)

    def hot_interval(self, now: Optional[float] = None) -> float:
        """Adaptive polling interval for watched hot/held files based on recent activity."""
        if self._open:
            return HOT_SECONDS
        current = time.monotonic() if now is None else now
        ages = [
            current - at
            for looked, touched in ((self._hot, self._hot_touched_at), (self._held, self._held_touched_at))
            for path in looked
            if (at := touched.get(path)) is not None
        ]
        if not ages:
            return HOT_SECONDS
        return HOT_SECONDS if min(ages) <= HOT_FAST_SECONDS else HOT_WARM_SECONDS

    def next_due(self) -> Optional[float]:
        """When (``time.monotonic``) something that moved may be read again; None when nothing waits."""
        if self._pending:
            return 0.0
        return min((*self._owed.values(), *(self._rests.get(key, 0.0) for key in self._waiting)), default=None)

    def resting_until(self, paths: Iterable[str], now: Optional[float] = None) -> Optional[float]:
        """Earliest rest deadline if every changed path belongs solely to a resting known conversation.

        Returns ``None`` whenever any path is unknown, a list/registry file, or not resting so the
        caller wakes promptly.
        """
        current = time.monotonic() if now is None else now
        earliest: Optional[float] = None
        saw_any = False
        for changed in paths:
            found = self.files.of(changed)
            if found is None:
                continue
            agent, kind, path = found
            if kind is not Kind.FILE:
                return None
            mine = self._by_file.get(agent, {}).get(_path_key(path))
            if not mine:
                return None
            for key in mine:
                rest_at = self._rests.get(key, 0.0)
                if rest_at <= current:
                    return None
                saw_any = True
                earliest = rest_at if earliest is None else min(earliest, rest_at)
        return earliest if saw_any else None

    def _touched_at(self, stat: Optional[tuple[int, int]]) -> float:
        age = max(0.0, time.time() - stat[0] / 1e9) if stat is not None else 0.0
        return time.monotonic() - age

    def _remember_hot(self, path: Optional[Path]) -> None:
        if path is not None and path not in self._hot:
            stat = _live_file_state(path)
            self._hot[path] = stat
            self._hot_touched_at[path] = self._touched_at(stat)

    def wake(self, everything: bool = False,
             paths: Optional[Iterable[str]] = None, *,
             refresh: Iterable[str] = ()) -> tuple[bool, Optional[dict[str, dict]]]:
        """One pass, read and written here: (a conversation here changed, the activity now when it
        moved on, else None). Its arguments are those of :meth:`steps`."""
        try:
            activity = self._write_all(self.steps(everything, paths, refresh))
        finally:
            self.sessions_changed, self.projects_changed = self.writer.take_changes()
        if everything or self.shows_other:
            self.sessions_changed |= self.writer.removals(self.standing())
        return bool(self.sessions_changed), activity

    def _write_all(self, steps: Steps) -> Any:
        written = None
        while True:
            try:
                batch = steps.send(written)
            except StopIteration as over:
                return over.value
            written = self.writer.write(batch)

    def steps(self, everything: bool = False, paths: Optional[Iterable[str]] = None,
              refresh: Iterable[str] = (), *, watching: Iterable[str] = ()) -> Steps:
        """One pass; at its end the activity now when it moved on, else None.

        ``paths`` are the files that changed (``told``, ``hot_changed``): only the
        conversations they concern are looked at. Without them every app is listed;
        ``everything`` also checks every conversation here, changed or not. ``refresh``:
        the conversations here somebody opened. ``watching``: conversations currently
        held open by any local or remote viewer (kept at foreground priority)."""
        wanted = set(refresh)
        priority: set[Key] = set()
        if wanted:
            priority.update(source for session_id in wanted for source in self.followed.of(session_id)
                            if source[0] in {*app_sync.APPS, CODEX})
        watching_keys: set[Key] = set()
        watching_set = {sid for sid in watching if sid}
        if watching_set:
            watching_keys.update(source for session_id in watching_set for source in self.followed.of(session_id)
                                 if source[0] in {*app_sync.APPS, CODEX})
        self._watching_keys = watching_keys
        priority |= watching_keys
        if everything or paths is None:
            yield from self._look({*app_sync.APPS, CODEX}, set(), registered=True, at_once=True,
                                  everything=everything, priority=priority)
            if everything:
                self._left_out.clear()
                self._here.clear()
        else:
            yield from self._asked(paths, priority)
        activity = self._activity()
        moved = activity != self.activity
        self.activity = activity
        cutoff = time.time() - HOT_WINDOW_SECONDS
        for path in list(self._hot):
            stat = self._hot[path]
            if stat is None or stat[0] / 1e9 < cutoff:
                self._hot.pop(path, None)
                self._hot_touched_at.pop(path, None)
        return activity if moved else None

    def _asked(self, paths: Iterable[str], priority: Optional[set[Key]] = None) -> Steps:
        """Look at what ``paths`` concern, and at what waited for its rest to end."""
        now = time.monotonic()
        keys = {key for key in self._waiting if self._rests.get(key, 0.0) <= now}
        unknown: set[str] = set()
        registered = False
        for changed in paths:
            found = self.files.of(changed)
            if found is None:
                continue
            agent, kind, path = found
            if kind is Kind.RUNNING:
                registered = True
            elif kind is Kind.LIST:
                stat = _stat(path)
                if stat != self._list_files.get(path):
                    self._list_files[path] = stat
                    self._owe(agent, now, spaced=agent not in _IN_DATABASE)
            else:
                path_key = _path_key(path)
                mine = self._by_file.get(agent, {}).get(path_key)
                if mine and _live_file_state(Path(path)) is None:
                    self._owe(agent, now, spaced=True)      # archived, deleted or moved in its app
                elif mine:
                    keys |= mine
                elif path not in self._left_out:
                    unknown.add(path)
                    self._owe(agent, now, spaced=False)
                elif agent == CLAUDE_CODE and app_sync.may_be_listed_now(Path(path)):
                    self._owe(agent, now, spaced=True)
        lists = {agent for agent, at in self._owed.items() if at <= now}
        yield from self._look(lists | {agent for agent, _ in priority or ()}, keys, registered=registered,
                              priority=priority)
        for path in unknown:
            agent = self.files.of(path)[0]
            if agent in lists and _path_key(path) not in self._by_file.get(agent, {}):
                self._left_out.add(path)

    def _owe(self, agent: str, now: float, *, spaced: bool) -> None:
        """List ``agent``'s conversations again: now, or once the last listing has rested."""
        listed, took = self._listed_at.get(agent, (float("-inf"), 0.0))
        at = max(now, listed + max(REST * took, LIST_SPACING_SECONDS if spaced else 0.0))
        self._owed[agent] = min(at, self._owed.get(agent, at))

    def _list(self, agent: str) -> None:
        """Take ``agent``'s conversations as it lists them now."""
        self._owed.pop(agent, None)
        began, read_at = time.thread_time(), time.time()
        if agent == CODEX:
            found: list[Item] = self._threads()
        else:
            found = list(app_sync.listing(
                agent, claude_app=self.claude_apps, claude_homes=self.claude_homes, dsh_home=self.dsh_home,
                antigravity_homes=self.antigravity_homes, cursor_homes=self.cursor_homes,
                hermes_homes=self.hermes_homes))
        self._items[agent] = {item.id: item for item in found}
        files: dict[str, set[Key]] = {}
        for item in found:
            for path in _files(item):
                files.setdefault(_path_key(path), set()).add((agent, item.id))
        self._by_file[agent] = files
        self._shows[agent], self._read_at[agent] = (frozenset(self._items[agent]), self._archived(agent)), read_at
        self._listed_at[agent] = (time.monotonic(), time.thread_time() - began)

    def _threads(self) -> list[Item]:
        db = codex_threads.state_db(self.codex_home)
        held: list[Path] = [db, db.with_name(db.name + "-wal")] if db else []
        for base in (
            self.codex_home / ".codex-global-state.sqlite",
            self.codex_home / "sqlite" / "codex.db",
        ):
            if base.exists():
                held.extend([base, base.with_name(base.name + "-wal")])
        for plain in (
            self.codex_home / ".codex-global-state.json",
            self.codex_home / "session_index.jsonl",
        ):
            if plain.exists():
                held.append(plain)
        looked = [path for path in [*self.files.held, *held] if path.parent.is_dir()]
        held_map: dict[Path, Optional[tuple[int, int]]] = {}
        held_touched: dict[Path, float] = {}
        for path in looked:
            if path in self._held:
                stat = self._held[path]
                held_map[path] = stat
                held_touched[path] = self._held_touched_at.get(path, self._touched_at(stat))
            else:
                stat = _stat(path)
                held_map[path] = stat
                held_touched[path] = self._touched_at(stat)
        self._held = held_map
        self._held_touched_at = held_touched
        result = codex_threads.catalog(self.codex_home) if db else None
        if result is None:
            self._codex_archived = None
            self._codex_projects = []
            return []
        threads, self._codex_archived, codex_projects = result
        self._codex_projects = [
            {**proj.to_dict(), "name": remove_secret_values(proj.name)}
            for proj in codex_projects
        ]
        return [codex_sync.item_of(thread) for thread in threads]

    def _look(self, lists: set[str], keys: set[Key], *, registered: bool, at_once: bool = False,
              everything: bool = False, priority: Optional[set[Key]] = None) -> Steps:
        """List ``lists`` again, then bring in what moved of their conversations, of ``keys``
        and of those being answered. ``registered``: Claude Code's registry moved.
        ``at_once``: one read lately is not left to rest, unless ``everything`` and it rests
        for longer than a wake; ``everything``: one that did not move is brought in too."""
        if registered:
            before, self._busy = self._busy, registry(self.claude_homes)
            keys = keys | {(CLAUDE_CODE, sid) for sid in before.keys() | self._busy.keys()
                           if before.get(sid) != self._busy.get(sid)}
        for agent in lists:
            self._list(agent)
        priority = priority or set()
        # Reconcile every source once per sweep. A slow initial import may
        # span many intervals: keep detecting changes, but do not enqueue
        # already finished, unchanged history again until the queue drains.
        sweep = everything and not self._pending
        requested = keys
        keys = keys | priority | self._open.keys() | {(agent, sid) for agent in lists for sid in self._items[agent]}
        listed: dict[str, dict[str, dict[str, Any]]] = {}
        due: dict[Key, Item] = {}
        live: dict[Key, Activity] = {}
        cutoff = time.time() - HOT_WINDOW_SECONDS
        for key in keys:
            item = self._items.get(key[0], {}).get(key[1])
            if item is None:
                self._open.pop(key, None)
                self._pending.pop(key, None)
                self._waiting.discard(key)
                continue
            if key[0] not in lists:
                item.take_written()
            if key in self._watching_keys or item.updated_at > cutoff or (key[0] == CLAUDE_CODE and item.id in self._busy):
                for path in _files(item, shared=True):
                    self._remember_hot(path)
                doing = self._doing(item)
                if doing is not None:
                    live[key] = doing
            turned = (key in self._open) != (key in live)
            # One asked for (it was opened here) is not left to rest, but is read again
            # only when its files moved: opening a conversation that stands as it was
            # must not cost a whole read of its transcript.
            # The periodic pass leaves a long rest alone: read at every pass, a conversation
            # that takes seconds would exceed what its rest is for. It is read once it has rested.
            rests = everything and self._rests.get(key, 0.0) - time.monotonic() > MIN_WAKE_INTERVAL_SECONDS
            moved = self._due(key, _stamp(item, key in live), (at_once and not rests) or turned or key in priority)
            if moved or turned or (sweep and key not in self._waiting):
                due[key] = item
            if key in live:
                self._open[key] = live[key].to_dict()
            else:
                self._open.pop(key, None)
        self.starting(None)
        project_sig = tuple(
            (str(p.get("id") or ""), str(p.get("name") or ""), tuple(p.get("roots") or ()))
            for p in self._codex_projects
        )
        external_projects = (
            self._codex_projects
            if self._codex_projects and (everything or project_sig != self._synced_codex_projects)
            else None
        )
        if self.batch_size and (due or self._pending):
            # When the watcher is quiet, drain in queue order without
            # rebuilding or sorting the entire history for each batch.
            if not due:
                changed = 0
                while self._pending and changed < self.batch_size and len(due) - changed < UNCHANGED_BATCH_SIZE:
                    key = next(iter(self._pending))
                    self._pending.pop(key)
                    if (item := self._items.get(key[0], {}).get(key[1])) is not None:
                        due[key] = item
                        changed += not self._stands(key, item, key in live, listed)
                yield from self._syncing(due, live, priority, external_projects=external_projects, project_sig=project_sig)
                return
            for key in list(self._pending):
                pending = self._items.get(key[0], {}).get(key[1])
                if pending is None:
                    self._pending.pop(key)
                else:
                    due.setdefault(key, pending)
            if not due:
                if external_projects:
                    yield from self._syncing({}, live, priority, external_projects=external_projects, project_sig=project_sig)
                return
            # New/active work comes first. Leave one slot for the oldest queued
            # item so a steady stream of writes cannot starve the backfill.
            ordered = sorted(due, key=lambda key: (
                key not in priority, key not in live, key not in requested, -due[key].updated_at, key,
            ))
            for key in ordered:
                self._pending.setdefault(key, None)
            unchanged = {key for key in ordered if key not in priority and self._stands(key, due[key], key in live, listed)}
            selected = [key for key in ordered if key not in unchanged][:self.batch_size]
            oldest = next((key for key in self._pending if key not in unchanged), None)
            if oldest is not None and oldest not in selected:
                selected[-1] = oldest
            selected += [key for key in ordered if key in unchanged][:UNCHANGED_BATCH_SIZE]
            due = {key: due[key] for key in selected}
        yield from self._syncing(due, live, priority, external_projects=external_projects, project_sig=project_sig)
        for key in due:
            self._pending.pop(key, None)

    def _stands(self, key: Key, item: Item, running: bool, listed: dict[str, dict[str, dict[str, Any]]]) -> bool:
        """Whether the conversation is here as its files stand: nothing of it is read. ``listed``: what
        the catalog says of each app's, taken once for a look at many."""
        if key[0] not in listed:
            listed[key[0]] = self.followed.all(key[0])
        entry = listed[key[0]].get(key[1]) or {}
        return bring.left_alone(item, entry) or bring.at_rest(item, entry, item.stamp(running), running)

    def _doing(self, item: Item) -> Optional[Activity]:
        """What the conversation is doing in its app now; None for one an engine here is writing."""
        if item.log is None or item.running() or not self.starting(item.log):
            return None
        if item.transcript is not None:
            return transcripts.activity(item.transcript, self._busy)
        return item.activity() if item.activity else None

    def _due(self, key: Key, stamp: Any, at_once: bool) -> bool:
        """Whether the conversation's files moved since it was last brought in. One read lately
        waits until it has rested, unless it is wanted ``at_once`` (its turn started or ended)."""
        moved = self._seen.get(key) != stamp
        if moved and not at_once and time.monotonic() < self._rests.get(key, 0.0):
            self._waiting.add(key)
            return False
        self._waiting.discard(key)
        self._seen[key] = stamp
        return moved

    def _sync(self, due: dict[Key, Item], live: dict[Key, Activity], priority: Optional[set[Key]] = None) -> None:
        self._write_all(self._syncing(due, live, priority))

    def _syncing(self, due: dict[Key, Item], live: dict[Key, Activity],
                 priority: Optional[set[Key]] = None, *,
                 external_projects: Optional[list[dict[str, Any]]] = None,
                 project_sig: Optional[tuple] = None) -> Steps:
        if not due and not external_projects:
            return
        costs: dict[Key, float] = {}
        wanted = yield from self._bring(
            due, live, priority, costs,
            external_projects=external_projects, project_sig=project_sig,
        )
        if wanted:
            yield from self._bring({key: item for key, item in due.items() if key in wanted}, live, priority,
                                   costs, whole=True)
        # Each conversation rests for what it cost itself.
        now = time.monotonic()
        active = priority or ()
        for key in due:
            took = costs.get(key, 0.0)
            prev = self._took.get(key, 0.0)
            base = REST * min(took, prev)
            if key in self._watching_keys:
                self._dear_streak[key] = 0
                rest = min(VIEWED_MAX_REST_SECONDS, base)
            elif key in active or took < DEAR_READ_SECONDS:
                self._dear_streak[key] = 0
                rest = base
            else:
                streak = self._dear_streak.get(key, 0) + 1
                self._dear_streak[key] = streak
                if streak >= BG_DEAR_STREAK:
                    cap = max(base, BG_MAX_REST_SECONDS)
                    rest = min(cap, base * (1 << (streak - BG_DEAR_STREAK + 1)))
                else:
                    rest = base
            # One dear reading (the first, a rewind) is followed by cheap ones; two in a row are its way.
            self._rests[key] = now + rest
            self._took[key] = took

    def _bring(self, due: dict[Key, Item], live: dict[Key, Activity], priority: Optional[set[Key]],
               costs: dict[Key, float], *, whole: bool = False,
               external_projects: Optional[list[dict[str, Any]]] = None,
               project_sig: Optional[tuple] = None) -> Generator[Batch, Written, set[Key]]:
        """Read ``due`` and hand out what is to be written; those of them wanted whole. ``whole``: the first reading lacked text that is
        needed. The CPU time each one took, here and to write, is added to ``costs``."""
        held = app_removals.in_trash()
        until = cache(lambda: old_form.out_of_sight(self.followed.catalog.root))
        wanted: set[Key] = set()
        found: dict[Key, list[dict[str, Any]]] = {}
        characters = 0
        pending_projects = external_projects

        def hand_out() -> Steps:
            nonlocal characters, pending_projects
            keys = list(found)
            batch: Batch = {
                "found": [values for read in found.values() for values in read],
                "live": [list(key) for key in keys if key in live],
                "asked": [list(key) for key in keys if key in (priority or ())],
            }
            if pending_projects:
                batch["external_projects"] = pending_projects
            written = yield batch
            if pending_projects:
                self._synced_codex_projects = project_sig
                pending_projects = None
            found.clear()
            characters = 0
            wanted.update((agent, source_id) for agent, source_id in written["wanted"])
            for agent, source_id, seconds in written["took"]:
                costs[(agent, source_id)] = costs.get((agent, source_id), 0.0) + seconds
            if keys:
                for key in keys:
                    costs[key] = costs.get(key, 0.0) + written["shared"] / len(keys)

        for key, item in due.items():
            if stopping.requested():
                break  # the worker is stopping; the next start reads the rest
            if source_key(*key) in held:
                continue  # left alone until it is restored
            readings = bring.read_parts(item, lambda item=item: bring.entry_of(self.followed, item, until), live=key in live,
                                        asked=key in (priority or ()), whole=whole, characters=READ_CHARACTERS)
            # Named again for each part: the batch handed out before it ended the naming.
            while self.starting(item.log):
                began = time.thread_time()
                if (reading := next(readings, None)) is not None:
                    found.setdefault(key, []).append(encode(item, reading))
                costs[key] = costs.get(key, 0.0) + time.thread_time() - began
                if reading is None:
                    break
                characters += reading.characters
                if characters >= READ_CHARACTERS or reading.more:
                    self._heavy_pass = True
                    yield from hand_out()
            readings = None
        self.starting(None)
        if found or pending_projects:
            yield from hand_out()
        return wanted

    @property
    def shows_other(self) -> bool:
        """Whether an app shows other conversations, or has others archived, than ``standing`` said last."""
        return self._shows != self._said_shows

    def standing(self) -> dict[str, Any]:
        """What the apps show now, for ``Writer.removals``: the conversations each lists, those it
        archived where it says so, and when that was read."""
        self._said_shows = dict(self._shows)
        # An absent verdict leaves the conversation alone. An empty list is a
        # successful read and lets a missing file confirm an actual deletion.
        return {
            "ids": {agent: sorted(ids) for agent, (ids, _) in self._shows.items()},
            "archived": {agent: sorted(archived) for agent, (_, archived) in self._shows.items() if archived is not None},
            "read_at": dict(self._read_at),
        }

    def _archived(self, agent: str) -> Optional[frozenset[str]]:
        """What ``agent`` has archived, for an app that says so; None where it does not, or could not be read."""
        if agent == ANTIGRAVITY:
            return frozenset(antigravity.archived_ids(self.antigravity_homes))
        if agent == CLAUDE_CODE:
            return app_sync.claude_archived
        if agent == CODEX and self._codex_archived is not None:
            return frozenset(self._codex_archived)
        return None

    def _activity(self) -> dict[str, dict]:
        """What each conversation here being answered in its app is doing, by its session id."""
        for key in self._open:
            if key not in self._here:
                session_id = self.followed.listed(*key).get("session_id")
                if session_id:
                    self._here[key] = {"id": str(session_id), "app": _app(key[0])}
        found: dict[str, dict] = {}
        for key, activity in self._open.items():
            here = self._here.get(key)
            if here is not None:
                found[here["id"]] = {**activity, "app": here["app"]}
        return found


def _files(item: Item, *, shared: bool = False) -> list[Path]:
    """The files a conversation's own writes move (``shared``: its app's database too)."""
    return [path for path in (item.log, *item.extra_logs) if path is not None] if shared or not item.shared_log else []


def _project_stamp(item: Item) -> Any:
    proj = getattr(item, "external_project", None)
    if isinstance(proj, dict):
        return proj.get("id"), proj.get("name"), tuple(proj.get("roots") or ())
    return "projectless" if getattr(item, "projectless", False) else None


def _stamp(item: Item, running: bool) -> Any:
    return (
        item.updated_at,
        item.stamp(running),
        getattr(item, "title", ""),
        _project_stamp(item),
        getattr(item, "model", ""),
        getattr(item, "thinking_effort", ""),
        getattr(item, "pinned", None),
    )


def _default_store():
    from .service import _default_store as store
    return store()


def _app(agent: str) -> str:
    return "Claude" if agent == CLAUDE_CODE else AGENT_LABELS.get(agent, agent)


#: How long until a source that failed is asked again.
PAUSED_SECONDS = 5.0
#: How often the setting is read again although nothing said that the configuration changed.
CHECK_SECONDS = 300.0
#: How often it looks whether the conversion of older conversations is over. Only then does it begin.
CONVERTING_SECONDS = 5.0


def sync_enabled() -> bool:
    """Settings → Harnesses → Sync conversations from other apps (on unless turned off)."""
    try:
        from openprogram.state.user.config import read_config_value
        stored = read_config_value("harnesses")
        return not (isinstance(stored, dict) and stored.get("sync_sessions") is False)
    except Exception:  # noqa: BLE001 - settings unreadable: the sync goes on as before
        return True


class Source(Protocol):
    """Where :func:`run` has its batches from: the ``follow`` process, or this one."""

    @property
    def usable(self) -> bool: ...

    def next(self, written: Optional[Written], opened: list[str], asked: int) -> asyncio.Future:
        """``feed.Feed.next``, after ``tell``. The future raises when there is no answer."""

    def tell(self, opened: list[str], asked: int) -> bool:
        """Say what changed here while ``next`` is out. False: say it with the next ``next``."""

    def end(self) -> None:
        """Let go of everything. Blocks for a moment; ``next`` begins anew."""


_process: Optional[Source] = None


def use_process(process: Optional[Source]) -> None:
    """Have ``process`` read for :func:`run`: the Worker hands down its Utility host here."""
    global _process
    _process = process


class _Here:
    """The apps' files read on a thread of this process."""

    usable = True

    def __init__(self, follower: Optional[Follower] = None) -> None:
        # Loaded now: a checkout updated under a running Worker holds another one later.
        from .feed import Feed

        self._make = lambda: Feed(follower)
        self._feed: Optional[Feed] = None
        #: Changed by :meth:`end`: a question from before it makes no feed any more.
        self._turn = 0
        self._lock = threading.Lock()

    def next(self, written: Optional[Written], opened: list[str], asked: int) -> asyncio.Future:
        turn = self._turn

        def answer() -> dict[str, Any]:
            with self._lock:
                if turn != self._turn:
                    return {}
                feed = self._feed = self._feed or self._make()
            feed.tell(opened, asked, watching=watching_sessions())
            return feed.next(written)

        return asyncio.ensure_future(asyncio.to_thread(answer))

    def tell(self, opened: list[str], asked: int) -> bool:
        feed = self._feed
        if feed is None:
            return False
        feed.tell(opened, asked, watching=watching_sessions())
        return True

    def end(self) -> None:
        with self._lock:
            self._turn += 1
            feed, self._feed = self._feed, None
        if feed is not None:
            feed.close()


@dataclass(eq=False)
class Pass:
    """A pass over every app that somebody waits for (:func:`request_pass`)."""
    #: One row per conversation written while it was waited for, as ``sync`` answers.
    results: list[dict[str, Any]] = field(default_factory=list)
    #: Whether every app was looked at and all that was new is written.
    finished: bool = False
    number: int = 0
    over: threading.Event = field(default_factory=threading.Event)


class _Asked:
    """What the rest of the Worker asks of the running loop. Everything here is read and changed
    on the loop's thread; :meth:`soon` brings it there."""

    def __init__(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.thread = threading.get_ident()
        #: Set when there is something to tell the follower.
        self.news = asyncio.Event()
        #: The conversations opened here since the follower was last told.
        self.opened: set[str] = set()
        #: How many passes were asked for, and those not through.
        self.number = 0
        self._passes: list[Pass] = []
        #: Whether the setting is on.
        self.following = False
        #: Set when configuration changed so ``_answer`` re-reads ``sync_enabled()``.
        self._config_dirty = False
        #: Optional periodic worker-thread hook and cadence for lightweight live sync.
        self.on_tick: Optional[Callable[[], None]] = None
        self.tick_seconds: float = TICK_SECONDS
        self.last_tick: float = time.monotonic()

    def soon(self, change: Callable[[], None]) -> None:
        def apply() -> None:
            change()
            self.news.set()

        with contextlib.suppress(RuntimeError):  # the loop is closing
            self._loop.call_soon_threadsafe(apply)

    def turned(self) -> None:
        """An engine turn began or ended here."""
        self.soon(lambda: None)

    def config_changed(self) -> None:
        """The configuration changed; re-check whether live sync is enabled."""
        def mark() -> None:
            self._config_dirty = True

        self.soon(mark)

    def take_config_changed(self) -> bool:
        dirty, self._config_dirty = self._config_dirty, False
        return dirty

    def add(self, wanted: Pass) -> None:
        self.number += 1
        wanted.number = self.number
        if self.following:
            self._passes.append(wanted)
        else:
            wanted.over.set()

    def drop(self, wanted: Pass) -> None:
        if wanted in self._passes:
            self._passes.remove(wanted)

    def take_opened(self) -> list[str]:
        self.news.clear()
        opened, self.opened = self.opened, set()
        return sorted(opened)

    def heard(self, results: list[dict[str, Any]]) -> None:
        for wanted in self._passes:
            wanted.results.extend(results)

    def through(self, number: float, *, finished: bool = True) -> None:
        """The passes up to ``number`` are over."""
        for wanted in [wanted for wanted in self._passes if wanted.number <= number]:
            self._passes.remove(wanted)
            wanted.finished = finished
            wanted.over.set()


_asked: Optional[_Asked] = None


def request_refresh(session_id: str) -> None:
    """Have a conversation opened here looked at next, without delaying the caller."""
    asked = _asked
    if session_id and asked is not None:
        asked.soon(lambda: asked.opened.add(session_id))


def request_pass(wait: float) -> Optional[Pass]:
    """Have every app looked at now, and wait for it ``wait`` seconds at most. None when nothing
    follows the apps here, or the caller would wait for its own thread: it syncs by itself."""
    asked = _asked
    if asked is None or not asked.following or threading.get_ident() == asked.thread:
        return None
    wanted = Pass()
    asked.soon(lambda: asked.add(wanted))
    if not wanted.over.wait(wait):
        asked.soon(lambda: asked.drop(wanted))
    return Pass(list(wanted.results), wanted.finished)


def sync_now(agents: Optional[set[str]], wait: float, *, store=None) -> Pass:
    """Bring in what ``agents`` (None: every app) wrote, for somebody who asks for it: by the
    loop that follows the apps, for ``wait`` seconds at most, or here when none does."""
    asked = request_pass(wait)
    if asked is not None:
        asked.results = [result for result in asked.results if agents is None or _result_key(result)[0] in agents]
        return asked
    results: list[dict[str, Any]] = []
    if agents is None or CODEX in agents:
        results += codex_sync.sync(store=store) or []
    if agents is None or agents & {*app_sync.APPS}:
        found = None if agents is None else [item for item in app_sync.items() if item.agent in agents]
        results += app_sync.sync(store=store, found=found) or []
    return Pass(results, True)


class _Telling:
    """Tells the clients what changed, at most every ``NOTIFY_SECONDS``."""

    def __init__(self, notify: Callable[[set[str]], None], on_projects_changed: Callable[[], None]) -> None:
        self._notify, self._on_projects_changed = notify, on_projects_changed
        self._sessions: set[str] = set()
        self._projects = False
        self._last = float("-inf")

    def add(self, sessions: set[str], projects: bool = False) -> None:
        self._sessions |= sessions
        self._projects = self._projects or projects
        self.tell()

    def wait(self, longest: float) -> float:
        """How long until there is something to tell."""
        if not (self._sessions or self._projects):
            return longest
        return min(longest, max(0.0, self._last + NOTIFY_SECONDS - time.monotonic()))

    def tell(self) -> None:
        if not (self._sessions or self._projects) or time.monotonic() - self._last < NOTIFY_SECONDS:
            return
        if self._projects:
            self._projects = False
            self._on_projects_changed()
        if self._sessions:
            sessions, self._sessions = self._sessions, set()
            self._notify(sessions)
        self._last = time.monotonic()


#: How often an optional ``on_tick`` hook runs inside :func:`run`.
TICK_SECONDS = 15.0


async def _run_tick(on_tick: Callable[[], None]) -> None:
    try:
        await asyncio.to_thread(on_tick)
    except Exception:  # noqa: BLE001 - best-effort periodic sync hook
        _log.debug("external import periodic tick failed", exc_info=True)


async def _answer(source: Source, written: Optional[Written], asked: _Asked, telling: _Telling,
                  stopped: asyncio.Task) -> Optional[dict[str, Any]]:
    """What ``source`` says next, while it is told what changes here. None: the Worker is
    stopping or the sync was turned off."""
    answer = source.next(written, asked.take_opened(), asked.number)
    # One that nobody waits for any more ends with the process, and nobody reads why.
    answer.add_done_callback(lambda done: done.cancelled() or done.exception())
    news: Optional[asyncio.Task] = None
    try:
        last_checked = time.monotonic()
        while not answer.done():
            news = news or asyncio.create_task(asked.news.wait())
            wait_s = telling.wait(CHECK_SECONDS)
            if asked.on_tick is not None:
                wait_s = min(wait_s, max(0.0, asked.last_tick + asked.tick_seconds - time.monotonic()))
            await asyncio.wait({answer, stopped, news}, timeout=wait_s,
                               return_when=asyncio.FIRST_COMPLETED)
            telling.tell()
            if stopped.done():
                return None
            now = time.monotonic()
            if asked.on_tick is not None and now - asked.last_tick >= asked.tick_seconds:
                asked.last_tick = now
                await _run_tick(asked.on_tick)
                if stopped.done():
                    return None
            if asked.take_config_changed() or now - last_checked >= CHECK_SECONDS:
                last_checked = now
                if not sync_enabled():
                    return None
            if news.done() and not answer.done():
                news, opened = None, asked.take_opened()
                if not await asyncio.to_thread(source.tell, opened, asked.number):
                    asked.opened.update(opened)
        return answer.result()
    finally:
        if news is not None:
            news.cancel()


async def _apply(writer: Writer, answer: dict[str, Any], asked: _Asked, telling: _Telling) -> Optional[Written]:
    """Write what ``answer`` brought; what its source is told of it."""
    batch, written = answer.get("batch"), None
    if batch is not None:
        try:
            written = await asyncio.to_thread(writer.write, batch)
            asked.heard(writer.results)
        except Exception:  # noqa: BLE001 - the next full pass tries again
            _log.warning("app conversations not synced", exc_info=True)
            written = {}
            asked.through(asked.number, finished=False)
        written["batch"] = batch["batch"]
        # What was written before it failed changed too: the clients are told of it.
        telling.add(*writer.take_changes())
    if "standing" in answer:
        try:
            telling.add(await asyncio.to_thread(writer.removals, answer["standing"]))
        except Exception:  # noqa: BLE001 - the next full pass tries again
            _log.warning("conversations archived in their apps not followed", exc_info=True)
    if "through" in answer:
        asked.through(answer["through"])
    return written


async def run(stop: asyncio.Event, notify: Callable[[set[str]], None],
              on_activity: Callable[[dict[str, dict]], None] = lambda _: None,
              follower: Optional[Follower] = None,
              on_projects_changed: Callable[[], None] = lambda: None,
              on_tick: Optional[Callable[[], None]] = None,
              tick_seconds: float = TICK_SECONDS) -> None:
    """Follow the apps' conversations until ``stop``: ask for what is new in them (``use_process``;
    ``follower`` is asked here instead), write it, ask again.

    ``notify`` is called with the session ids of the conversations here that
    changed (at most once every ``NOTIFY_SECONDS``, and once more when they
    rest); ``on_activity`` with every conversation being answered in its app, by
    session id, whenever that moves on; ``on_projects_changed`` when external
    sync moves a conversation into a project; ``on_tick`` runs periodically on a
    worker thread every ``tick_seconds`` for lightweight live state sync."""
    global _asked
    if follower is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return  # a test's Worker never reads the person's own apps
    writer = follower.writer if follower is not None else Writer()
    here = _Here(follower)
    source: Optional[Source] = None
    telling = _Telling(notify, on_projects_changed)
    asked = _asked = _Asked()
    asked.on_tick = on_tick
    asked.tick_seconds = tick_seconds
    asked.last_tick = time.monotonic()
    engine_turns.watch(asked.turned)
    from openprogram.state.user.config import CONFIG_TOPIC
    unsubscribe = changes.subscribe(CONFIG_TOPIC, lambda _keys: asked.config_changed())
    stopped = asyncio.create_task(stop.wait())
    written: Optional[Written] = None
    shown = False

    async def let_go() -> None:
        nonlocal source, written, shown
        ending, source, written = source, None, None
        asked.through(float("inf"), finished=False)
        if shown:
            shown = False
            on_activity({})
        if ending is not None:
            await asyncio.to_thread(ending.end)

    try:
        # What came from an app before is known once those conversations are converted.
        while not stop.is_set() and await asyncio.to_thread(old_form.any_waits, conversations_root()):
            await asyncio.wait({stopped}, timeout=CONVERTING_SECONDS)
        while not stop.is_set():
            asked.following = sync_enabled()
            if not asked.following:
                # Turned off in Settings: nothing is read until it is turned on again.
                await let_go()
                asked.news.clear()
                news = asyncio.create_task(asked.news.wait())
                wait_s = CHECK_SECONDS
                if asked.on_tick is not None:
                    wait_s = min(wait_s, max(0.0, asked.last_tick + asked.tick_seconds - time.monotonic()))
                await asyncio.wait({stopped, news}, timeout=wait_s, return_when=asyncio.FIRST_COMPLETED)
                news.cancel()
                if not stop.is_set() and asked.on_tick is not None and time.monotonic() - asked.last_tick >= asked.tick_seconds:
                    asked.last_tick = time.monotonic()
                    await _run_tick(asked.on_tick)
                continue
            process = _process if follower is None else None
            chosen = process if process is not None and process.usable else here
            if source is not None and source is not chosen:
                await let_go()
            source = chosen
            try:
                answer = await _answer(source, written, asked, telling, stopped)
            except Exception as failed:  # noqa: BLE001 - asked again; a new process begins with a full pass
                if getattr(failed, "code", None) != "stopping":  # else the Worker is: ``stop`` follows
                    _log.warning("app conversations not read", exc_info=True)
                written = None
                asked.through(asked.number, finished=False)
                await asyncio.wait({stopped}, timeout=PAUSED_SECONDS)
                continue
            if answer is None:
                continue
            written = await _apply(writer, answer, asked, telling)
            if "activity" in answer and (shown or answer["activity"]):
                shown = bool(answer["activity"])
                on_activity(answer["activity"])
            if not stop.is_set() and asked.on_tick is not None and time.monotonic() - asked.last_tick >= asked.tick_seconds:
                asked.last_tick = time.monotonic()
                await _run_tick(asked.on_tick)
    finally:
        unsubscribe()
        asked.following = False
        if _asked is asked:
            _asked = None
            engine_turns.watch(None)
        stopped.cancel()
        await let_go()
