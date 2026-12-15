"""Other apps' conversations kept in OpenProgram as they are written.

One loop follows every app ``app_sync`` and ``codex_sync`` bring in: the
Claude app and ``claude`` in a terminal, DeepSeek Harness, Antigravity
(the app and ``agy``), Cursor (the editor and ``cursor-agent``), Hermes,
Codex. It wakes
when one of their files changes and, within a fraction of a second, writes
what was added and tells OpenProgram's clients what each conversation is
doing (``on_activity``: thinking, or the tool running).

Three things wake it (after magpie's ``dirent`` watch and Ping Island's
per-file watch):

* the file system's own notices (``watchfiles``: FSEvents, inotify,
  ReadDirectoryChangesW), gathered for ``DEBOUNCE_MS``;
* a look every ``HOT_SECONDS`` at the size and time of the files being
  written now. macOS tells of a write to a file held open only once it is
  closed, and Codex keeps its rollout open; a notice can also be dropped;
* a full pass every ``RECONCILE_SECONDS``, for anything both missed.

A wake reads only what changed: the conversations whose files moved, and
those being answered. Nothing waits for a file to rest; only whole lines
are read, so a session being written is read as far as it is written.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from . import antigravity, app_removals, app_sync, claude_code, codex, codex_sync, codex_threads, cursor, deepseek_harness, hermes
from .claude_live import registry, registry_dir, transcripts
from .codex_live import rollouts
from .codex_sync import HARNESS_PROVIDER
from .ledger import Ledger
from .model import AGENT_LABELS, ANTIGRAVITY, CLAUDE_CODE, CODEX, CURSOR, DEEPSEEK_HARNESS, HERMES, Activity

_log = logging.getLogger(__name__)

#: How long file notices are gathered before a wake.
DEBOUNCE_MS = 250
#: How often the files being written now are looked at.
HOT_SECONDS = 1.0
#: Minimum spacing between consecutive wakes when files stream continuously.
MIN_WAKE_INTERVAL_SECONDS = 1.0
#: How long a file counts as being written after its last change.
HOT_WINDOW_SECONDS = 600.0
#: How often everything is read again, for whatever every notice missed.
RECONCILE_SECONDS = 60.0
#: Clients are told the list moved on at most this often while a turn streams in.
NOTIFY_SECONDS = 1.0


def _stat(path: Path) -> Optional[tuple[int, int]]:
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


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
        self._seen: dict[tuple[str, str], Any] = {}
        self._open: dict[tuple[str, str], dict] = {}
        self._hot: dict[Path, Optional[tuple[int, int]]] = {}
        self._codex_db: tuple = ()
        self.activity: dict[str, dict] = {}
        self._listed: list = []
        self._codex_ids: set[str] = set()
        self.projects_changed: bool = False

    def roots(self) -> list[Path]:
        """The folders whose changes wake the loop, those that exist."""
        if not self._explicit_claude_app:
            self.claude_apps = app_sync.claude_app_dirs()
            self.claude_app = self.claude_apps[0]
        candidates = [*(home / "projects" for home in self.claude_homes),
                      *(registry_dir(home) for home in self.claude_homes),
                      *(folder / "claude-code-sessions" for folder in self.claude_apps),
                      self.dsh_home, self.codex_home,
                      *(home / "brain" for home in self.antigravity_homes),
                      # Cursor's and Hermes's stores; not the folders around them, busy with other files.
                      *((home / cursor.EDITOR_DB).parent for home in self.cursor_homes),
                      *(home / "chats" for home in self.cursor_homes), *self.hermes_homes]
        return [path for path in candidates if path.is_dir()]

    def hot_changed(self) -> bool:
        """A file being written now changed since the last look."""
        changed = False
        for path, last in list(self._hot.items()):
            now = _stat(path)
            if now != last:
                self._hot[path] = now
                changed = True
        return changed

    def _remember_hot(self, path: Optional[Path]) -> None:
        if path is not None and path not in self._hot:
            self._hot[path] = _stat(path)

    def wake(self, everything: bool = False) -> tuple[bool, Optional[dict[str, dict]]]:
        """One pass: (a conversation here changed, the activity now when it moved on, else None)."""
        self.projects_changed = False
        changed = self._claude_apps(everything)
        changed = self._codex(everything) or changed
        if everything:
            changed = self._removals() or changed
        activity = self._activity()
        moved = activity != self.activity
        self.activity = activity
        cutoff = time.time() - HOT_WINDOW_SECONDS
        for path in list(self._hot):
            stat = self._hot[path]
            if stat is None or stat[0] / 1e9 < cutoff:
                self._hot.pop(path, None)
        return changed, (activity if moved else None)

    def _removals(self) -> bool:
        """Flush deferred outbound archives, then archive here what the apps archived or deleted."""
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
        by_agent: dict[str, set[str]] = {}
        for item in self._listed:
            by_agent.setdefault(item.agent, set()).add(item.id)
        verdicts = {agent: app_removals.listed(by_agent.get(agent, set()))
                    for agent in (DEEPSEEK_HARNESS, CURSOR, HERMES)}
        verdicts[ANTIGRAVITY] = app_removals.marked(
            by_agent.get(ANTIGRAVITY, set()), antigravity.archived_ids(self.antigravity_homes)
        )
        verdicts[CLAUDE_CODE] = app_removals.marked(by_agent.get(CLAUDE_CODE, set()), set(app_sync.claude_archived))
        verdicts[CODEX] = app_removals.marked(self._codex_ids, codex_threads.archived_ids(self.codex_home))
        return app_removals.follow(store, self.ledger_root, verdicts)

    def _claude_apps(self, everything: bool) -> bool:
        found = app_sync.items(claude_app=self.claude_apps, claude_homes=self.claude_homes, dsh_home=self.dsh_home,
                               antigravity_homes=self.antigravity_homes, cursor_homes=self.cursor_homes,
                               hermes_homes=self.hermes_homes)
        self._listed = found
        busy = registry(self.claude_homes)
        live: dict[str, Activity] = {}
        due: list[app_sync.Item] = []
        cutoff = time.time() - HOT_WINDOW_SECONDS
        for item in found:
            key = (item.agent, item.id)
            if item.log is not None and (item.id in busy or item.updated_at > cutoff):
                self._remember_hot(item.log)
                for extra in item.extra_logs:
                    self._remember_hot(extra)
                if not app_sync._running(item):
                    if item.transcript is not None:
                        activity = transcripts.activity(item.transcript, busy)
                    else:
                        activity = item.activity() if item.activity else None
                    if activity is not None:
                        live[item.id] = activity
            stamp = app_sync._file_stamp(item)
            seen_val = (item.updated_at, stamp)
            moved = self._seen.get(key) != seen_val
            was_open = key in self._open
            if everything or moved or was_open or item.id in live:
                due.append(item)
            self._seen[key] = seen_val
        for key in [k for k in self._open if k[0] != CODEX]:
            self._open.pop(key)
        for item in found:
            if item.id in live:
                self._open[(item.agent, item.id)] = live[item.id].to_dict()
        if not due:
            return False
        results = app_sync.sync(store=self.store, ledger_root=self.ledger_root, found=due, live=live)
        if any(r.get("status") == "created" or r.get("placed") for r in results):
            self.projects_changed = True
        return any(r.get("status") in ("created", "appended") or r.get("refreshed") or r.get("placed") for r in results)

    def _codex(self, everything: bool) -> bool:
        db = codex_threads.state_db(self.codex_home)
        stamp = tuple(_stat(p) for p in (db, db.with_name(db.name + "-wal"))) if db else ()
        threads = codex_threads.threads(self.codex_home) if db else []
        self._codex_ids = {thread.id for thread in threads}
        from .engine_turns import is_running
        live: dict[str, Activity] = {}
        due: set[str] = set()
        cutoff = time.time() - HOT_WINDOW_SECONDS
        for thread in threads:
            key = (CODEX, thread.id)
            written = codex_sync._written(thread)
            if written > cutoff:
                self._remember_hot(thread.path)
                if not is_running((HARNESS_PROVIDER, thread.id)):
                    activity = rollouts.activity(thread.path)
                    if activity is not None:
                        live[thread.id] = activity
            if everything or self._seen.get(key) != written or key in self._open or thread.id in live:
                due.add(thread.id)
            self._seen[key] = written
        for key in [k for k in self._open if k[0] == CODEX]:
            self._open.pop(key)
        for thread_id, activity in live.items():
            self._open[(CODEX, thread_id)] = activity.to_dict()
        if stamp != self._codex_db:
            self._codex_db = stamp
            everything = True
        if not threads or not (due or everything):
            return False
        results = codex_sync.sync(home=self.codex_home, store=self.store, ledger_root=self.ledger_root,
                                  live=live, only=None if everything else due)
        if any(r.get("status") == "created" or r.get("placed") for r in results):
            self.projects_changed = True
        return any(r.get("status") in ("created", "appended") or r.get("refreshed") or r.get("placed") for r in results)

    def _activity(self) -> dict[str, dict]:
        """What each conversation here being answered in its app is doing, by its session id."""
        if not self._open:
            return {}
        ledger = Ledger(self.ledger_root).load()
        found: dict[str, dict] = {}
        for (agent, source_id), activity in self._open.items():
            entry = ledger.get(agent, source_id) or {}
            session_id = entry.get("session_id")
            if session_id:
                found[str(session_id)] = {**activity, "app": _app(agent, entry)}
        return found


def _default_store():
    from .service import _default_store as store
    return store()


def _app(agent: str, entry: dict) -> str:
    return "Claude" if agent == CLAUDE_CODE else AGENT_LABELS.get(agent, agent)


async def _watch(roots: list[Path], wake: asyncio.Event, stop: asyncio.Event) -> None:
    """Set ``wake`` on every gathered batch of file notices under ``roots``, until ``stop``."""
    try:
        import watchfiles
    except ImportError:  # the hot look and the full pass still run
        await stop.wait()
        return
    wf_log = logging.getLogger("watchfiles.main")
    if wf_log.level == logging.NOTSET or wf_log.level < logging.WARNING:
        wf_log.setLevel(logging.WARNING)
    loop = asyncio.get_running_loop()
    thread_stop = threading.Event()

    async def _bridge_stop() -> None:
        await stop.wait()
        thread_stop.set()

    bridge = asyncio.create_task(_bridge_stop())

    def _run_watch() -> None:
        try:
            for _changes in watchfiles.watch(
                *roots,
                debounce=DEBOUNCE_MS,
                step=100,
                stop_event=thread_stop,
                watch_filter=None,
                ignore_permission_denied=True,
            ):
                if thread_stop.is_set():
                    break
                loop.call_soon_threadsafe(wake.set)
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


async def run(stop: asyncio.Event, notify: Callable[[], None],
              on_activity: Callable[[dict[str, dict]], None] = lambda _: None,
              follower: Optional[Follower] = None,
              on_projects_changed: Callable[[], None] = lambda: None) -> None:
    """Follow the apps' conversations until ``stop``.

    ``notify`` is called when a conversation here changed (at most once every
    ``NOTIFY_SECONDS``, and once more when it rests); ``on_activity`` with
    every conversation being answered in its app, by session id, whenever
    that moves on; ``on_projects_changed`` when external sync creates or
    moves a conversation into a project."""
    if follower is None and os.environ.get("PYTEST_CURRENT_TEST"):
        return  # a test's Worker never reads the person's own apps
    follower = follower or Follower()
    wake = asyncio.Event()
    roots: list[Path] = []
    watcher: Optional[asyncio.Task] = None
    last_full = 0.0
    last_notice = 0.0
    last_wake = 0.0
    owed = False
    projects_owed = False
    try:
        while not stop.is_set():
            if last_wake > 0.0:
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
                last_full = 0.0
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
                    watcher = asyncio.create_task(_watch(roots, wake, stop)) if roots else None
            wake.clear()
            last_wake = time.monotonic()
            try:
                changed, activity = await asyncio.to_thread(follower.wake, everything)
                if activity is not None:
                    on_activity(activity)
                owed = owed or changed
                projects_owed = projects_owed or follower.projects_changed
            except Exception:  # noqa: BLE001 - the next wake tries again
                _log.warning("app conversations not synced", exc_info=True)
            if (owed or projects_owed) and time.monotonic() - last_notice >= NOTIFY_SECONDS:
                if projects_owed:
                    on_projects_changed()
                    projects_owed = False
                if owed:
                    notify()
                    owed = False
                last_notice = time.monotonic()
            # Until a notice, a hot file moving, or the full pass is due.
            deadline = time.monotonic() + RECONCILE_SECONDS
            while not stop.is_set() and not wake.is_set() and time.monotonic() < deadline:
                try:
                    await asyncio.wait_for(wake.wait(), timeout=HOT_SECONDS)
                except asyncio.TimeoutError:
                    pass
                if await asyncio.to_thread(follower.hot_changed):
                    break
                if (owed or projects_owed) and time.monotonic() - last_notice >= NOTIFY_SECONDS:
                    break
            if time.monotonic() >= deadline:
                last_full = 0.0
    finally:
        if watcher is not None:
            watcher.cancel()
        if follower.activity:
            on_activity({})
