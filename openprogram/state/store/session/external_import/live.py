"""Other apps' conversations kept in OpenProgram as they are written.

One loop follows every app ``app_sync`` and ``codex_sync`` bring in: the
Claude app and ``claude`` in a terminal, DeepSeek Harness, Antigravity
(the app and ``agy``), Cursor (the editor and ``cursor-agent``), Hermes,
Codex. It wakes when one of their files changes and, within about a second,
writes what was added and tells OpenProgram's clients what each conversation
is doing (``on_activity``: thinking, or the tool running).

Three things wake it (after magpie's ``dirent`` watch and Ping Island's
per-file watch):

* the file system's own notices (``watchfiles``: FSEvents, inotify,
  ReadDirectoryChangesW), gathered for ``DEBOUNCE_MS``;
* a look every ``HOT_SECONDS`` at the size and time of the files being
  written now and of the databases an app holds open. macOS tells of a write
  to a file held open only once it is closed, and Codex keeps its rollout
  open; a notice can also be dropped;
* a full pass every ``RECONCILE_SECONDS``, for anything both missed.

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
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional, Union

from openprogram.host._platform.changes import file_state as _stat
from . import antigravity, app_removals, app_sync, claude_code, codex, codex_sync, codex_threads, cursor, deepseek_harness, hermes
from .app_files import AppFiles, Kind
from .claude_live import registry, registry_dir, transcripts
from .codex_live import rollouts
from .codex_sync import HARNESS_PROVIDER
from .engine_turns import is_running
from .ledger import LedgerUnreadable, key as ledger_key, known
from .model import AGENT_LABELS, ANTIGRAVITY, CLAUDE_CODE, CODEX, CURSOR, DEEPSEEK_HARNESS, HERMES, Activity

_log = logging.getLogger(__name__)
_refresh_callback: Optional[Callable[[str], None]] = None


def request_refresh(session_id: str) -> None:
    """Queue a conversation for the local follower without delaying the caller."""
    callback = _refresh_callback
    if session_id and callback is not None:
        callback(session_id)


#: How long file notices are gathered before a wake, and how often the watcher looks for more.
DEBOUNCE_MS = 250
STEP_MS = 200
#: How often the files being written now are looked at.
HOT_SECONDS = 1.0
#: Bound the transcript work in a production wake so the loop can publish and handle new writes.
SYNC_BATCH_SIZE = 12
#: Minimum spacing between consecutive wakes when files stream continuously.
MIN_WAKE_INTERVAL_SECONDS = 1.0
#: How long a file counts as being written after its last change.
HOT_WINDOW_SECONDS = 600.0
#: How often everything is read again, for whatever every notice missed.
RECONCILE_SECONDS = 60.0
#: Clients are told the list moved on at most this often while a turn streams in.
NOTIFY_SECONDS = 1.0
#: A list, or a conversation, is read again after this many times as long as reading it took.
REST = 10.0
#: How far apart an app's list is read again when only names and times in it moved: what
#: is said is in the conversations' own files.
LIST_SPACING_SECONDS = 5.0
#: The apps that keep what is said in the database their list is in.
_IN_DATABASE = (CURSOR, HERMES)

Key = tuple[str, str]
_Found = Union[app_sync.Item, codex_threads.Thread]


class Follower:
    """What the loop knows between wakes; ``wake`` does one pass."""

    def __init__(self, *, claude_homes: Optional[list[Path]] = None, claude_app: Optional[Path] = None,
                 dsh_home: Optional[Path] = None, codex_home: Optional[Path] = None,
                 antigravity_homes: Optional[list[Path]] = None,
                 cursor_homes: Optional[list[Path]] = None, hermes_homes: Optional[list[Path]] = None,
                 store=None, ledger_root: Optional[Path] = None) -> None:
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
        self.store = store
        self.ledger_root = ledger_root
        self.files = self._app_files()
        #: Each app's conversations as last listed, by id, and which have each file.
        self._items: dict[str, dict[str, _Found]] = {}
        self._by_file: dict[str, dict[str, set[Key]]] = {}
        #: The conversation files the last listing of their app left out (a subagent's, an
        #: ``exec`` run's): written to, they list nothing again until the next full pass.
        self._left_out: set[str] = set()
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
        self._waiting: set[Key] = set()
        self._hot: dict[Path, Optional[tuple[int, int]]] = {}
        self._held: dict[Path, Optional[tuple[int, int]]] = {}
        self._codex_archived: tuple[Any, set[str]] = (None, set())
        #: The conversation here of each one being answered, and the app it is shown in.
        self._here: dict[Key, dict[str, str]] = {}
        self.activity: dict[str, dict] = {}
        self.projects_changed: bool = False
        #: The conversations here the last wake changed, by session id.
        self.sessions_changed: set[str] = set()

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
        for looked in (self._hot, self._held):
            for path, last in list(looked.items()):
                now = _stat(path)
                if now != last:
                    looked[path] = now
                    changed.add(str(path))
        return changed

    @property
    def looks(self) -> bool:
        """Whether there is any file for ``hot_changed`` to look at."""
        return bool(self._hot or self._held)

    def next_due(self) -> Optional[float]:
        """When (``time.monotonic``) something that moved may be read again; None when nothing waits."""
        if self._pending:
            return 0.0
        return min((*self._owed.values(), *(self._rests.get(key, 0.0) for key in self._waiting)), default=None)

    def _remember_hot(self, path: Optional[Path]) -> None:
        if path is not None and path not in self._hot:
            self._hot[path] = _stat(path)

    def wake(self, everything: bool = False,
             paths: Optional[Iterable[str]] = None, *,
             refresh: Iterable[str] = ()) -> tuple[bool, Optional[dict[str, dict]]]:
        """One pass: (a conversation here changed, the activity now when it moved on, else None).

        ``paths`` are the files that changed (``told``, ``hot_changed``): only the
        conversations they concern are looked at. Without them every app is listed;
        ``everything`` also checks every conversation here, changed or not."""
        self.projects_changed = False
        self.sessions_changed = set()
        wanted = set(refresh)
        priority: set[Key] = set()
        if wanted:
            try:
                entries = known(self.ledger_root)
            except LedgerUnreadable:
                entries = {}
            for name, entry in entries.items():
                if entry.get("session_id") in wanted and not entry.get("deleted"):
                    agent, separator, source_id = name.partition(":")
                    if separator and agent in {*app_sync.APPS, CODEX}:
                        priority.add((agent, source_id))
        if everything or paths is None:
            self._look({*app_sync.APPS, CODEX}, set(), registered=True, at_once=True,
                       everything=everything, priority=priority)
            if everything:
                self._left_out.clear()
                self._here.clear()
                self.sessions_changed |= self._removals()
        else:
            self._asked(paths, priority)
        activity = self._activity()
        moved = activity != self.activity
        self.activity = activity
        cutoff = time.time() - HOT_WINDOW_SECONDS
        for path in list(self._hot):
            stat = self._hot[path]
            if stat is None or stat[0] / 1e9 < cutoff:
                self._hot.pop(path, None)
        return bool(self.sessions_changed), (activity if moved else None)

    def _asked(self, paths: Iterable[str], priority: Optional[set[Key]] = None) -> None:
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
                mine = self._by_file.get(agent, {}).get(path)
                if mine:
                    keys |= mine
                elif path not in self._left_out:
                    unknown.add(path)
                    self._owe(agent, now, spaced=False)
                elif agent == CLAUDE_CODE and app_sync.may_be_listed_now(Path(path)):
                    self._owe(agent, now, spaced=True)
        lists = {agent for agent, at in self._owed.items() if at <= now}
        self._look(lists | {agent for agent, _ in priority or ()}, keys, registered=registered, priority=priority)
        for path in unknown:
            agent = self.files.of(path)[0]
            if agent in lists and path not in self._by_file.get(agent, {}):
                self._left_out.add(path)

    def _owe(self, agent: str, now: float, *, spaced: bool) -> None:
        """List ``agent``'s conversations again: now, or once the last listing has rested."""
        listed, took = self._listed_at.get(agent, (float("-inf"), 0.0))
        at = max(now, listed + max(REST * took, LIST_SPACING_SECONDS if spaced else 0.0))
        self._owed[agent] = min(at, self._owed.get(agent, at))

    def _list(self, agent: str) -> None:
        """Take ``agent``'s conversations as it lists them now."""
        self._owed.pop(agent, None)
        began = time.thread_time()
        if agent == CODEX:
            found: list[_Found] = list(self._threads())
        else:
            found = list(app_sync.listing(
                agent, claude_app=self.claude_apps, claude_homes=self.claude_homes, dsh_home=self.dsh_home,
                antigravity_homes=self.antigravity_homes, cursor_homes=self.cursor_homes,
                hermes_homes=self.hermes_homes))
        self._items[agent] = {item.id: item for item in found}
        files: dict[str, set[Key]] = {}
        for item in found:
            for path in _files(item):
                files.setdefault(str(path), set()).add((agent, item.id))
        self._by_file[agent] = files
        self._listed_at[agent] = (time.monotonic(), time.thread_time() - began)

    def _threads(self) -> list[codex_threads.Thread]:
        db = codex_threads.state_db(self.codex_home)
        held = [db, db.with_name(db.name + "-wal")] if db else []
        looked = [path for path in [*self.files.held, *held] if path.parent.is_dir()]
        self._held = {path: self._held[path] if path in self._held else _stat(path) for path in looked}
        return codex_threads.threads(self.codex_home) if db else []

    def _look(self, lists: set[str], keys: set[Key], *, registered: bool, at_once: bool = False,
              everything: bool = False, priority: Optional[set[Key]] = None) -> None:
        """List ``lists`` again, then bring in what moved of their conversations, of ``keys``
        and of those being answered. ``registered``: Claude Code's registry moved.
        ``at_once``: one read lately is not left to rest; ``everything``: nor one that did
        not move."""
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
        due: dict[Key, _Found] = {}
        live: dict[Key, Activity] = {}
        cutoff = time.time() - HOT_WINDOW_SECONDS
        for key in keys:
            item = self._items.get(key[0], {}).get(key[1])
            if item is None:
                self._open.pop(key, None)
                self._pending.pop(key, None)
                self._waiting.discard(key)
                continue
            if isinstance(item, codex_threads.Thread):
                item.updated_at = codex_sync._written(item)
            elif key[0] not in lists:
                item.take_written()
            if item.updated_at > cutoff or (key[0] == CLAUDE_CODE and item.id in self._busy):
                for path in _files(item, shared=True):
                    self._remember_hot(path)
                doing = self._doing(item)
                if doing is not None:
                    live[key] = doing
            turned = (key in self._open) != (key in live)
            # One asked for (it was opened here) is not left to rest, but is read again
            # only when its files moved: opening a conversation that stands as it was
            # must not cost a whole read of its transcript.
            moved = self._due(key, _stamp(item, key in live), at_once or turned or key in priority)
            if moved or sweep or turned:
                due[key] = item
            if key in live:
                self._open[key] = live[key].to_dict()
            else:
                self._open.pop(key, None)
        if self.batch_size and (due or self._pending):
            # When the watcher is quiet, drain in queue order without
            # rebuilding or sorting the entire history for each batch.
            if not due:
                while self._pending and len(due) < self.batch_size:
                    key = next(iter(self._pending))
                    self._pending.pop(key)
                    if (item := self._items.get(key[0], {}).get(key[1])) is not None:
                        due[key] = item
                self._sync({k: v for k, v in due.items() if k[0] != CODEX}, live, priority)
                self._sync({k: v for k, v in due.items() if k[0] == CODEX}, live, priority)
                return
            for key in list(self._pending):
                pending = self._items.get(key[0], {}).get(key[1])
                if pending is None:
                    self._pending.pop(key)
                else:
                    due.setdefault(key, pending)
            if not due:
                return
            # New/active work comes first. Leave one slot for the oldest queued
            # item so a steady stream of writes cannot starve the backfill.
            ordered = sorted(due, key=lambda key: (
                key not in priority, key not in live, key not in requested, -due[key].updated_at, key,
            ))
            for key in ordered:
                self._pending.setdefault(key, None)
            selected = ordered[:self.batch_size]
            oldest = next(iter(self._pending))
            if oldest not in selected:
                selected[-1] = oldest
            due = {key: due[key] for key in selected}
        self._sync({key: item for key, item in due.items() if key[0] != CODEX}, live, priority)
        self._sync({key: item for key, item in due.items() if key[0] == CODEX}, live, priority)
        for key in due:
            self._pending.pop(key, None)

    def _doing(self, item: _Found) -> Optional[Activity]:
        """What the conversation is doing in its app now; None for one an engine here is writing."""
        if isinstance(item, codex_threads.Thread):
            return None if is_running((HARNESS_PROVIDER, item.id)) else rollouts.activity(item.path)
        if item.log is None or app_sync._running(item):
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

    def _sync(self, due: dict[Key, _Found], live: dict[Key, Activity], priority: Optional[set[Key]] = None) -> None:
        if not due:
            return
        began = time.thread_time()
        found, doing = list(due.values()), {key: activity for key, activity in live.items() if key in due}
        if next(iter(due))[0] == CODEX:
            results = codex_sync.sync(home=self.codex_home, store=self.store, ledger_root=self.ledger_root,
                                      live={sid: activity for (_agent, sid), activity in doing.items()}, found=found)
        else:
            results = app_sync.sync(store=self.store, ledger_root=self.ledger_root, found=found, live=doing,
                                   refresh=priority.intersection(due) if priority else None)
        now, took = time.monotonic(), (time.thread_time() - began) / len(due)
        for key in due:
            # One dear reading (the first, a rewind) is followed by cheap ones; two in a row are its way.
            self._rests[key] = now + REST * min(took, self._took.get(key, 0.0))
            self._took[key] = took
        for result in results:
            placed = result.get("placed")
            if result.get("status") == "created" or placed:
                self.projects_changed = True
            if result.get("status") in ("created", "appended") or result.get("refreshed") or placed:
                self.sessions_changed.add(str(result["session_id"]))

    def _removals(self) -> set[str]:
        """Flush deferred outbound archives, then archive here what the apps archived or deleted;
        the conversations here that changed."""
        store = self.store or _default_store()
        try:
            app_removals.flush_pending_outbound(
                store=store,
                codex_home=self.codex_home,
                claude_app=self.claude_app,
                claude_homes=self.claude_homes,
                dsh_home=self.dsh_home,
                antigravity_homes=self.antigravity_homes,
            )
        except Exception:  # noqa: BLE001 - tried again on the next full pass
            _log.debug("pending outbound archive flush failed", exc_info=True)
        ids = {agent: set(items) for agent, items in self._items.items()}
        verdicts = {agent: app_removals.listed(ids[agent]) for agent in (DEEPSEEK_HARNESS, CURSOR, HERMES)}
        verdicts[ANTIGRAVITY] = app_removals.marked(ids[ANTIGRAVITY], antigravity.archived_ids(self.antigravity_homes))
        verdicts[CLAUDE_CODE] = app_removals.marked(ids[CLAUDE_CODE], set(app_sync.claude_archived))
        verdicts[CODEX] = app_removals.marked(ids[CODEX], self._archived_threads())
        return app_removals.follow(store, self.ledger_root, verdicts)

    def _archived_threads(self) -> set[str]:
        db = codex_threads.state_db(self.codex_home)
        if db is None:
            return set()
        state = (str(db), _stat(db), _stat(f"{db}-wal"))
        if self._codex_archived[0] != state:
            self._codex_archived = (state, codex_threads.archived_ids(self.codex_home))
        return self._codex_archived[1]

    def _activity(self) -> dict[str, dict]:
        """What each conversation here being answered in its app is doing, by its session id."""
        unnamed = [key for key in self._open if key not in self._here]
        if unnamed:
            try:
                entries = known(self.ledger_root)
            except LedgerUnreadable:
                entries = {}
            for key in unnamed:
                entry = entries.get(ledger_key(*key)) or {}
                if entry.get("session_id"):
                    self._here[key] = {"id": str(entry["session_id"]), "app": _app(key[0], entry)}
        found: dict[str, dict] = {}
        for key, activity in self._open.items():
            here = self._here.get(key)
            if here is not None:
                found[here["id"]] = {**activity, "app": here["app"]}
        return found


def _files(item: _Found, *, shared: bool = False) -> list[Path]:
    """The files a conversation's own writes move (``shared``: its app's database too)."""
    if isinstance(item, codex_threads.Thread):
        return [item.path]
    return [path for path in (item.log, *item.extra_logs) if path is not None] if shared or not item.shared_log else []


def _stamp(item: _Found, running: bool) -> Any:
    if isinstance(item, codex_threads.Thread):
        return item.updated_at, codex_sync.file_signature(item), running
    return item.updated_at, app_sync._file_stamp(item, running)


def _default_store():
    from .service import _default_store as store
    return store()


def _app(agent: str, entry: dict) -> str:
    return "Claude" if agent == CLAUDE_CODE else AGENT_LABELS.get(agent, agent)


async def _watch(roots: list[Path], told: Callable[[set[str]], None], stop: asyncio.Event) -> None:
    """Call ``told`` with the paths of every gathered batch of file notices under ``roots``, on
    the watcher's own thread, until ``stop``."""
    try:
        import watchfiles
    except ImportError:  # the hot look and the full pass still run
        await stop.wait()
        return
    wf_log = logging.getLogger("watchfiles.main")
    if wf_log.level == logging.NOTSET or wf_log.level < logging.WARNING:
        wf_log.setLevel(logging.WARNING)
    thread_stop = threading.Event()

    async def _bridge_stop() -> None:
        await stop.wait()
        thread_stop.set()

    bridge = asyncio.create_task(_bridge_stop())

    def _run_watch() -> None:
        try:
            for changes in watchfiles.watch(
                *roots,
                debounce=DEBOUNCE_MS,
                step=STEP_MS,
                stop_event=thread_stop,
                watch_filter=None,
                ignore_permission_denied=True,
            ):
                if thread_stop.is_set():
                    break
                told({path for _kind, path in changes})
        except Exception:  # noqa: BLE001 - a folder gone: the full pass looks again
            _log.debug("app conversation watch ended", exc_info=True)

    try:
        await asyncio.to_thread(_run_watch)
    finally:
        thread_stop.set()
        bridge.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await bridge


#: How often the loop reads the setting again while the sync is turned off.
PAUSED_SECONDS = 5.0


def sync_enabled() -> bool:
    """Settings → Harnesses → Sync conversations from other apps (on unless turned off)."""
    try:
        from openprogram.state.user.config import read_config_value
        stored = read_config_value("harnesses")
        return not (isinstance(stored, dict) and stored.get("sync_sessions") is False)
    except Exception:  # noqa: BLE001 - settings unreadable: the sync goes on as before
        return True


async def run(stop: asyncio.Event, notify: Callable[[set[str]], None],
              on_activity: Callable[[dict[str, dict]], None] = lambda _: None,
              follower: Optional[Follower] = None,
              on_projects_changed: Callable[[], None] = lambda: None) -> None:
    """Follow the apps' conversations until ``stop``.

    ``notify`` is called with the session ids of the conversations here that
    changed (at most once every ``NOTIFY_SECONDS``, and once more when they
    rest); ``on_activity`` with every conversation being answered in its app, by
    session id, whenever that moves on; ``on_projects_changed`` when external
    sync creates or moves a conversation into a project."""
    global _refresh_callback
    if follower is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return  # a test's Worker never reads the person's own apps
    if follower is None:
        follower = Follower()
        follower.batch_size = SYNC_BATCH_SIZE
    loop = asyncio.get_running_loop()
    wake = asyncio.Event()
    moved: set[str] = set()
    wanted: set[str] = set()
    roots: list[Path] = []
    watcher: Optional[asyncio.Task] = None
    last_full = float("-inf")
    last_notice = float("-inf")
    last_wake = float("-inf")
    owed: set[str] = set()
    projects_owed = False

    def take(paths: set[str]) -> None:
        moved.update(paths)
        wake.set()

    def take_refresh(session_id: str) -> None:
        wanted.add(session_id)
        wake.set()

    def request(session_id: str) -> None:
        with contextlib.suppress(RuntimeError):  # the loop is closing
            loop.call_soon_threadsafe(take_refresh, session_id)

    def told(paths: set[str]) -> None:
        mine = follower.told(paths)
        if mine:
            with contextlib.suppress(RuntimeError):  # the loop is closing
                loop.call_soon_threadsafe(take, mine)

    def tell() -> None:
        """Tell the clients what changed, unless they were told just now."""
        nonlocal projects_owed, owed, last_notice
        if not (owed or projects_owed) or time.monotonic() - last_notice < NOTIFY_SECONDS:
            return
        if projects_owed:
            on_projects_changed()
            projects_owed = False
        if owed:
            owed, ids = set(), owed
            notify(ids)
        last_notice = time.monotonic()

    async def wake_to_stop() -> None:
        await stop.wait()
        wake.set()

    stopper = asyncio.create_task(wake_to_stop())
    _refresh_callback = request
    try:
        while not stop.is_set():
            since_wake = time.monotonic() - last_wake
            if since_wake < MIN_WAKE_INTERVAL_SECONDS:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=MIN_WAKE_INTERVAL_SECONDS - since_wake)
                    break
                except asyncio.TimeoutError:
                    pass
            if not sync_enabled():
                # Turned off in Settings: nothing is read until it is turned on again.
                if watcher is not None:
                    watcher.cancel()
                    watcher, roots = None, []
                last_full = float("-inf")
                wanted.clear()
                try:
                    await asyncio.wait_for(stop.wait(), timeout=PAUSED_SECONDS)
                    break
                except asyncio.TimeoutError:
                    continue
            now = time.monotonic()
            everything = now - last_full >= RECONCILE_SECONDS
            if everything:
                last_full = now
                current = await asyncio.to_thread(follower.roots)
                if current != roots or watcher is None or watcher.done():
                    if watcher is not None:
                        watcher.cancel()
                    roots = current
                    watcher = asyncio.create_task(_watch(roots, told, stop)) if roots else None
            wake.clear()
            paths, moved = moved, set()
            refresh, wanted = wanted, set()
            last_wake = time.monotonic()
            try:
                if refresh:
                    _changed, activity = await asyncio.to_thread(follower.wake, everything, paths, refresh=refresh)
                else:
                    _changed, activity = await asyncio.to_thread(follower.wake, everything, paths)
                if activity is not None:
                    on_activity(activity)
                owed |= follower.sessions_changed
                projects_owed = projects_owed or follower.projects_changed
            except Exception:  # noqa: BLE001 - the next full pass tries again
                _log.warning("app conversations not synced", exc_info=True)
            # Until a notice, a hot file moving, something rested, or the full pass is due.
            while not stop.is_set() and not wake.is_set():
                tell()
                now = time.monotonic()
                due = [last_full + RECONCILE_SECONDS]
                if (waiting := follower.next_due()) is not None:
                    due.append(waiting)
                if min(due) <= now:
                    if follower.looks:
                        hot = await asyncio.to_thread(follower.hot_changed)
                        if hot:
                            take(hot)
                    break
                if follower.looks:
                    due.append(now + HOT_SECONDS)
                if owed or projects_owed:
                    due.append(last_notice + NOTIFY_SECONDS)
                try:
                    await asyncio.wait_for(wake.wait(), timeout=max(0.0, min(due) - now))
                except asyncio.TimeoutError:
                    pass
                if follower.looks and not stop.is_set():
                    hot = await asyncio.to_thread(follower.hot_changed)
                    if hot:
                        take(hot)
            tell()
    finally:
        if _refresh_callback is request:
            _refresh_callback = None
        stopper.cancel()
        if watcher is not None:
            watcher.cancel()
        if follower.activity:
            on_activity({})
