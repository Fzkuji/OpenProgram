"""Carry what the person changes on a conversation here to the apps it belongs to.

An archive, an unarchive, a new title and a pin go to every external
conversation linked to the one here (``imported_from``, ``harness_threads``
and the threads a branch left), where its app can take them:

* **Codex** (App & CLI): archive and title, ``thread/archive``,
  ``thread/unarchive`` and ``thread/name/set`` on a ``codex app-server``
  one run of deliveries shares. It has no call that pins.
* **Antigravity App**: archive, title and pin, through the running app's
  ``ConversationService/UpdateConversation``. A closed app is not opened;
  the ``agy`` CLI has none of them.
* **Claude Desktop** (Code tab): archive and title, in
  ``claude-code-sessions/*/*/local_*.json``. The app keeps them in memory
  and writes them back whole, so they are written while it is closed.
* **DeepSeek Harness** (Desktop App): archive, in ``storages/workspace.json``,
  while the app is closed for the same reason.
* **Cursor**, **Hermes**, **Gemini CLI** and terminal ``claude``: nothing.

A change stays on the conversation (``app_removals.TELLS``) until every app of
it has it. One that waits for the app (to close, to open, for its reply to
end) waits as long as that takes: the moment the app closes it is written, the
rest is looked at every few seconds (:func:`retry_pending`). An error is tried
again up to ``MAX_TRIES`` times and then given up, which the person is told.
While an archive waits, the app's own state does not change it here
(``app_removals.follow``).
"""
from __future__ import annotations

import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from openprogram.state.store.session.external_import import (
    antigravity,
    app_removals,
    app_sync,
    claude_live,
    codex,
    codex_threads,
    deepseek_harness,
    engine_turns,
)
from openprogram.state.store.session.external_import.app_removals import CHANGES, TELLS, untold
from openprogram.state.store.session.external_import.model import (
    ANTIGRAVITY,
    CLAUDE_CODE,
    CODEX,
    DEEPSEEK_HARNESS,
    PROVIDER_TO_AGENT,
)

_log = logging.getLogger(__name__)

#: The app has it.
SYNCED = "synced"
#: The app cannot take it yet; ``Outcome.until`` says what it waits for.
WAITING = "waiting"
#: It went wrong; tried again.
FAILED = "failed"
#: The app has no such thing, or no longer has the conversation.
UNSUPPORTED = "unsupported"
ABSENT = "absent"

#: What a change waits for: the app to be closed or open, or the reply being written there to end.
CLOSED, OPEN, REPLY = "app_closed", "app_open", "reply_over"

#: What each app can be told.
_TAKES = {
    CODEX: ("archived", "title"),
    ANTIGRAVITY: CHANGES,
    CLAUDE_CODE: ("archived", "title"),
    DEEPSEEK_HARNESS: ("archived",),
}
#: The desktop app that writes the files of an agent's conversations back (``running.app_pids``).
_APP_OF = {CLAUDE_CODE: "claude_desktop", DEEPSEEK_HARNESS: "dsh"}
_NAMES = {CODEX: "Codex", ANTIGRAVITY: "Antigravity", CLAUDE_CODE: "Claude", DEEPSEEK_HARNESS: "DeepSeek Harness"}

MAX_TRIES = 20
_RETRY_BASE_SECONDS = 30.0
_RETRY_MAX_SECONDS = 300.0
#: How often the conversations are looked through for a change another process left on one.
_RELOAD_SECONDS = 60.0
#: How long the Codex app-server stays for the next change after the last.
_LINGER_SECONDS = 1.0
#: How long an answer to "is the app open" stands within a run of deliveries.
_OPEN_FOR_SECONDS = 1.0
#: Signalled as an app that a change waits for closes.
_CLOSED_TOPIC = "harness-app-closed"


@dataclass(frozen=True)
class Target:
    """An external conversation linked to one here; ``left``: a branch went on in another thread."""

    agent: str
    source_id: str
    path: Optional[str] = None
    via: Optional[str] = None
    left: bool = False


@dataclass(frozen=True)
class Outcome:
    """What became of the changes one app was told, or of what it cannot be told."""

    status: str
    reason: str = ""
    until: str = ""
    target: Optional[Target] = None


def sync_enabled() -> bool:
    """Whether what the person changes here goes to the apps."""
    try:
        from openprogram.state.settings import setting_value
        return bool(setting_value("harnesses.sync_archive"))
    except Exception:  # noqa: BLE001 - fall back to enabled if settings cannot be read
        return True


def resolve_targets(row: dict[str, Any]) -> list[Target]:
    """The external conversations of ``row``, those in OpenProgram's trash left out."""
    merged: dict[tuple[str, str], Target] = {}

    def add(agent: Optional[str], source_id: Any, path: Optional[str] = None, via: Optional[str] = None,
            left: bool = False) -> None:
        if not agent or not source_id:
            return
        key = (str(agent), str(source_id))
        prev = merged.get(key)
        merged[key] = Target(*key, path=path or (prev.path if prev else None), via=via or (prev.via if prev else None),
                             left=left and (prev is None or prev.left))

    imported = row.get("imported_from")
    if isinstance(imported, dict):
        add(imported.get("agent"), imported.get("source_id"), path=imported.get("path"))
    threads = row.get("harness_threads")
    for provider, records in (threads if isinstance(threads, dict) else {}).items():
        agent = PROVIDER_TO_AGENT.get(provider)
        for record in records.values() if isinstance(records, dict) else ():
            if not isinstance(record, dict):
                continue
            # One kept by the agent of another machine is shown by no app here.
            if not record.get("machine"):
                add(agent, record.get("thread_id"), via=record.get("via"))
            for thread in record.get("left_threads") or ():
                place = thread if isinstance(thread, dict) else {"id": thread}
                if not place.get("machine"):
                    add(agent, place.get("id"), via=record.get("via"), left=True)
    held = app_removals.in_trash()
    return [t for t in merged.values() if f"{t.agent}:{t.source_id}" not in held]


class Apps:
    """The apps as one run of deliveries reaches them: the folders they keep (each app's own where
    not given), and what the deliveries share. Close it after the last."""

    def __init__(self, *, codex_home: Optional[Path] = None, claude_app: Optional[Path] = None,
                 claude_homes: Optional[list[Path]] = None, dsh_home: Optional[Path] = None,
                 antigravity_homes: Optional[list[Path]] = None) -> None:
        self.codex_home, self.claude_app, self.claude_homes = codex_home, claude_app, claude_homes
        self.dsh_home, self.antigravity_homes = dsh_home, antigravity_homes
        self._server: Any = None
        self._claude_files: Optional[dict[str, Path]] = None

    def __enter__(self) -> "Apps":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            try:
                server.close()
            except Exception:  # noqa: BLE001 - best-effort process cleanup
                _log.debug("codex app-server close failed", exc_info=True)

    def tell(self, target: Target, changes: dict[str, Any]) -> Outcome:
        """Have ``target``'s app take ``changes``, all of which it can take (``_TAKES``)."""
        by_agent = {CODEX: self._codex, ANTIGRAVITY: self._antigravity, CLAUDE_CODE: self._claude,
                    DEEPSEEK_HARNESS: self._deepseek}
        try:
            return by_agent[target.agent](target, changes)
        except Exception as failed:  # noqa: BLE001 - one app's trouble keeps nothing from the others
            _log.debug("%s was not told of %s", target.agent, target.source_id, exc_info=True)
            return Outcome(FAILED, str(failed) or type(failed).__name__)

    # -- each app -------------------------------------------------------------

    def _codex(self, target: Target, changes: dict[str, Any]) -> Outcome:
        from openprogram.runtime.harnesses.codex import client as codex_client

        home = Path(self.codex_home or codex.default_home())
        if engine_turns.is_running(("codex-harness", target.source_id)) or (
                target.source_id.lower() in codex_threads.locked_ids(home)):
            return Outcome(WAITING, "open in Codex", REPLY)
        archived = _codex_archived(home, target.source_id)
        if archived is None:
            return Outcome(ABSENT, "Codex does not have the thread")
        calls: list[tuple[str, dict[str, Any]]] = []
        if changes.get("archived", archived) != archived:
            calls.append(("thread/archive" if changes["archived"] else "thread/unarchive", {}))
        if "title" in changes:
            # Before it goes to the archive, after it comes out of it.
            calls.insert(0 if changes.get("archived") else len(calls), ("thread/name/set", {"name": changes["title"]}))
        if not calls:
            return Outcome(SYNCED)
        if codex_client.binary_path() is None:
            return Outcome(UNSUPPORTED, "Codex is not installed")
        try:
            if self._server is None:
                self._server = codex_client.start_app_server([], {"CODEX_HOME": str(home)})
            for method, params in calls:
                self._server.request(method, {"threadId": target.source_id, **params}, timeout=30.0)
        except (codex_client.AppServerError, OSError):
            self.close()    # the next one starts its own
            raise
        if changes.get("archived"):
            try:
                from openprogram.models.usage.harnesses.manage import forget_codex_catalog
                forget_codex_catalog(home, [target.source_id])
            except Exception:  # noqa: BLE001 - best-effort desktop catalog refresh
                _log.debug("Codex catalog cleanup failed for %s", target.source_id, exc_info=True)
        return Outcome(SYNCED)

    def _antigravity(self, target: Target, changes: dict[str, Any]) -> Outcome:
        from openprogram.runtime.harnesses.antigravity import client as ag_client

        app_home = _antigravity_app_home(target, self.antigravity_homes)
        if app_home is None:
            return Outcome(UNSUPPORTED, "the agy CLI has no archive, title or pin")
        try:
            done = ag_client.update_annotations(target.source_id, changes, app_home=app_home)
        except ag_client.AntigravityError as exc:
            if exc.status_code == 404 or "not_found" in exc.error_code.lower() or "not found" in str(exc).lower():
                return Outcome(ABSENT, str(exc))
            raise
        return Outcome(SYNCED) if done else Outcome(WAITING, "Antigravity is closed", OPEN)

    def _claude(self, target: Target, changes: dict[str, Any]) -> Outcome:
        path = self._claude_file(target.source_id)
        if path is None:
            return Outcome(UNSUPPORTED, "terminal sessions of Claude Code have no archive")
        if engine_turns.is_running(("claude-code-harness", target.source_id)):
            return Outcome(WAITING, "Claude is answering", REPLY)

        def write(kept: dict[str, Any]) -> dict[str, Any]:
            names = {"archived": "isArchived", "title": "title"}
            new = {names[name]: value for name, value in changes.items()}
            return {**kept, **new} if any((kept.get(k) or False) != v for k, v in new.items()) else kept

        return self._write(CLAUDE_CODE, path, write, busy=lambda: (
            target.source_id in claude_live.registry(self.claude_homes)))

    def _claude_file(self, source_id: str) -> Optional[Path]:
        """What the app keeps of a session beside its transcript; the one used last, of several."""
        if self._claude_files is None:
            newest: dict[str, tuple[float, Path]] = {}
            for folder in [Path(self.claude_app)] if self.claude_app is not None else app_sync.claude_app_dirs():
                for path in (folder / "claude-code-sessions").glob("*/*/local_*.json"):
                    try:
                        meta = app_sync._app_meta(path)
                        used = max(meta.last_activity, path.stat().st_mtime) if meta is not None else 0.0
                    except OSError:
                        continue
                    if meta is not None and used >= newest.get(meta.cli_id, (0.0, path))[0]:
                        newest[meta.cli_id] = (used, path)
            self._claude_files = {cli_id: path for cli_id, (_, path) in newest.items()}
        return self._claude_files.get(source_id)

    def _deepseek(self, target: Target, changes: dict[str, Any]) -> Outcome:
        home = Path(self.dsh_home or deepseek_harness.default_home())
        path = home / "storages" / "workspace.json"
        if not path.is_file():
            return Outcome(ABSENT, "DeepSeek Harness has no workspace here")
        here = target.source_id
        lists = _deepseek_lists(json.loads(path.read_text(encoding="utf-8")))
        if not any(here in ids for ids in lists):
            return Outcome(ABSENT, "not a conversation of the DeepSeek Harness app")

        def write(kept: dict[str, Any]) -> dict[str, Any]:
            archived = _deepseek_lists(kept)[0]
            if (here in archived) == changes["archived"]:
                return kept
            ids = [*archived, here] if changes["archived"] else [one for one in archived if one != here]
            return {**kept, "global": {**(kept.get("global") or {}), "archivedSessionIds": ids}}

        return self._write(DEEPSEEK_HARNESS, path, write, busy=lambda: (
            engine_turns.is_running(("deepseek-harness", here)) or _dsh_locked(home, here)))

    def _write(self, agent: str, path: Path, change: Callable[[dict[str, Any]], dict[str, Any]],
               busy: Callable[[], bool]) -> Outcome:
        """``change`` a file an app holds in memory while it runs, once it does not."""
        from openprogram.host._platform.atomic_file import atomic_write_text

        def read() -> tuple[dict[str, Any], dict[str, Any]]:
            kept = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(kept, dict):
                raise ValueError(f"{path.name} is not what {_NAMES[agent]} writes")
            return kept, change(kept)

        kept, new = read()
        if new is kept:
            return Outcome(SYNCED)
        if app_open(agent):
            return Outcome(WAITING, f"{_NAMES[agent]} is open", CLOSED)
        if busy():
            return Outcome(WAITING, f"in use by {_NAMES[agent]}", REPLY)
        kept, new = read()      # as the app left it, if it closed only now
        if new is not kept:
            atomic_write_text(path, json.dumps(new, ensure_ascii=False))
        return Outcome(SYNCED)


def _codex_archived(home: Path, thread_id: str) -> Optional[bool]:
    """Whether Codex has ``thread_id`` in its archive; None when it does not have the thread."""
    db = codex_threads.state_db(home)
    if db is None:
        return None
    with codex_threads._connect(db) as conn:
        try:
            row = conn.execute("SELECT archived FROM threads WHERE id = ?", (thread_id,)).fetchone()
        except sqlite3.Error as failed:
            raise RuntimeError(f"Codex's list was not read: {failed}") from failed
    return bool(row["archived"]) if row is not None else None


def _antigravity_app_home(target: Target, antigravity_homes: Optional[list[Path]]) -> Optional[Path]:
    """Return the Antigravity desktop app home for ``target``, or ``None`` if it is CLI/agy."""
    if target.via == "agy":
        return None
    cli_names = ("antigravity-cli", "antigravity-acp")
    if target.path:
        parts = Path(target.path).parts
        if any(name in parts for name in cli_names):
            return None
        homes = antigravity_homes if antigravity_homes is not None else antigravity.default_homes()
        p = Path(target.path)
        for h in homes:
            hp = Path(h)
            if hp.name not in cli_names and (p == hp or hp in p.parents):
                return hp
    if antigravity_homes is not None:
        for h in antigravity_homes:
            hp = Path(h)
            if hp.name in ("antigravity", "antigravity-insiders"):
                return hp
        if target.via == "app":
            for h in antigravity_homes:
                hp = Path(h)
                if hp.name not in cli_names:
                    return hp
        return None
    from openprogram.runtime.harnesses.antigravity import client as ag_client
    return ag_client.home()


def _deepseek_lists(workspace: Any) -> list[list[str]]:
    """The conversations in the app's ``workspace.json``: the archived, then each workspace's."""
    archived = [str(one) for one in (workspace.get("global") or {}).get("archivedSessionIds") or []]
    spaces = ((workspace.get("tables") or {}).get("workspaces") or {}).values()
    return [archived, *([str(one) for one in (space or {}).get("sessionIds") or []] for space in spaces)]


def _dsh_locked(home: Path, session_id: str) -> bool:
    """Return True if any ``session.lock`` for ``session_id`` under ``home/sessions`` is held."""
    from openprogram.host._platform import locking
    for lock_path in (home / "sessions").glob(f"*/{session_id}/session.lock"):
        try:
            fd = os.open(lock_path, os.O_RDONLY)
        except OSError:
            continue
        try:
            try:
                locking.whole_file_flock(fd, locking.LOCK_EX | locking.LOCK_NB)
            except OSError:
                return True
            locking.whole_file_flock(fd, locking.LOCK_UN)
        finally:
            os.close(fd)
    return False


_asked_open: dict[str, tuple[float, bool]] = {}


def app_open(agent: str) -> bool:
    """Whether the desktop app that writes ``agent``'s files back is open; what waits for it to
    close is written the moment it does (:func:`_on_closed`)."""
    known = _asked_open.get(agent)
    if known is not None and time.monotonic() - known[0] < _OPEN_FOR_SECONDS:
        return known[1]
    from openprogram.host._platform.process_exits import watch_process
    from openprogram.models.gateway.agents.running import app_pids
    try:
        pids = app_pids(_APP_OF[agent])
    except (OSError, subprocess.SubprocessError):
        opened = True   # not known: nothing is written into files that may be the app's
    else:
        opened = bool(pids)
        for pid in pids:
            watch_process(pid, None, _CLOSED_TOPIC, agent)
    _asked_open[agent] = (time.monotonic(), opened)
    return opened


# -- what a conversation has still to tell -----------------------------------


def _default_store():
    from openprogram.state.store.session.external_import.service import _default_store as store
    return store()


def _takes(target: Target) -> tuple[str, ...]:
    """The changes ``target`` is told. A thread its branch left goes to the archive with the others."""
    takes = _TAKES.get(target.agent, ())
    return tuple(name for name in takes if name == "archived") if target.left else takes


def record(session_id: str, changes: dict[str, Any], *, store=None) -> bool:
    """Keep ``changes`` on the conversation until its apps have them; False when no app of it takes any."""
    store = store or _default_store()
    row = store.get_session_meta(session_id)
    if not row or not sync_enabled():
        return False
    takes = {name for target in resolve_targets(row) if target.via != "agy" for name in _takes(target)}
    wanted = {name: value for name, value in changes.items() if name in takes}
    if not wanted:
        return False
    store.update_session_dict(session_id, TELLS, lambda now: {
        **untold({TELLS: now}), **wanted, "updated_at": time.time()})
    return True


def deliver(session_id: str, apps: Apps, *, store=None, notify: bool = False) -> list[Outcome]:
    """Tell the conversation's apps what they do not have yet, and keep what they could not take.
    ``notify``: the person just asked for it, and is told what waits."""
    store = store or _default_store()
    _waits.pop(session_id, None)
    row = store.get_session_meta(session_id)
    changes = untold(row or {})
    if not changes:
        return []
    read = dict(changes)
    if changes.get("archived", bool(row.get("archived"))) != bool(row.get("archived")):
        del changes["archived"]     # changed since by what tells no app
    targets = resolve_targets(row) if sync_enabled() else []

    outcomes: list[Outcome] = []
    behind: set[str] = set()
    waits: set[tuple[str, str]] = set()
    failed = ""
    archived_in_all = bool(targets) and "archived" in changes
    for target in targets:
        mine = {name: changes[name] for name in _takes(target) if name in changes}
        outcome = apps.tell(target, mine) if mine else Outcome(UNSUPPORTED)
        outcomes.append(Outcome(outcome.status, outcome.reason, outcome.until, target))
        if outcome.status in (WAITING, FAILED):
            behind |= set(mine)
        if outcome.status == WAITING:
            waits.add((target.agent, outcome.until))
        elif outcome.status == FAILED:
            failed = outcome.reason or "failed"
        if "archived" not in mine or outcome.status not in (SYNCED, ABSENT):
            archived_in_all = False

    if archived_in_all and any(outcome.status == SYNCED for outcome in outcomes):
        _flag(store, session_id, changes["archived"])
    tries, gave_up = 0, False

    def settle(now: dict[str, Any]) -> Optional[dict[str, Any]]:
        nonlocal tries, gave_up
        # Those an earlier version counted (it kept a ``status``) do not count here.
        tries = (0 if "status" in now else int(now.get("tries") or 0)) + 1 if failed else 0
        gave_up = tries >= MAX_TRIES and not waits
        left = {name: value for name, value in untold({TELLS: now}).items()
                if name not in read or value != read[name] or (name in behind and not gave_up)}
        kept = {**left, **({"tries": tries} if failed and not gave_up else {}), "updated_at": now.get("updated_at") or 0}
        return {**kept, "updated_at": time.time()} if kept != now else None

    store.update_session_dict(session_id, TELLS, settle)
    if behind and not gave_up:
        due = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * 2 ** min(tries - 1, 8)) if failed else 0.0
        _waits[session_id] = (frozenset() if failed else frozenset(waits), time.monotonic() + due)
    if _result_listener is not None and "archived" in behind and (gave_up or (notify and waits)):
        agent, until = next(iter(sorted(waits)), ("", ""))
        if gave_up:
            agent, until = next((o.target.agent for o in outcomes if o.status == FAILED), ""), ""
        try:
            _result_listener(session_id, {
                "desired": changes["archived"], "status": FAILED if gave_up else WAITING,
                "until": until, "app": _NAMES.get(agent, agent), "reason": failed})
        except Exception:  # noqa: BLE001 - what is said of it never breaks the sync
            _log.debug("external archive result listener failed for %s", session_id, exc_info=True)
    return outcomes


def _flag(store, session_id: str, archived: bool) -> None:
    """Set or take away ``app_removals.FLAG``: whether every app of the conversation has it in its archive."""

    def turn(imported: dict[str, Any]) -> Optional[dict[str, Any]]:
        if not imported or bool(imported.get(app_removals.FLAG)) == archived:
            return None
        rest = {key: value for key, value in imported.items() if key != app_removals.FLAG}
        return {**rest, app_removals.FLAG: True} if archived else rest

    store.update_session_dict(session_id, "imported_from", turn)


# -- the thread that delivers -------------------------------------------------

_work = threading.Condition()
_queued: dict[str, bool] = {}
_worker: Optional[threading.Thread] = None
#: What each conversation with something undelivered waits for, as (agent, what), and when it is due at the
#: earliest (``time.monotonic``).
_waits: dict[str, tuple[frozenset[tuple[str, str]], float]] = {}
_loaded_at = float("-inf")
#: Set where the Worker runs: it delivers. Any other process leaves what it changed on the conversation.
_result_listener: Optional[Callable[[str, dict[str, Any]], None]] = None
_installed = False


def _drain() -> None:
    global _worker
    with Apps() as apps:
        while True:
            with _work:
                if not _queued and not _work.wait_for(lambda: bool(_queued), _LINGER_SECONDS):
                    _worker = None
                    return
                session_id = next(iter(_queued))
                notify = _queued.pop(session_id)
            try:
                deliver(session_id, apps, notify=notify)
            except Exception:  # noqa: BLE001 - it stays on the conversation, and is read from there again
                _log.warning("external archive sync failed for %s", session_id, exc_info=True)


def _enqueue(session_ids: Iterable[str], *, notify: bool = False) -> None:
    global _worker
    with _work:
        for session_id in session_ids:
            _queued[session_id] = notify or _queued.get(session_id, False)
        if _queued and _worker is None:
            _worker = threading.Thread(target=_drain, name="external-archive-sync", daemon=True)
            _worker.start()
        _work.notify_all()


def schedule_sync(session_id: str, archived: Optional[bool] = None, *, title: Optional[str] = None,
                  pinned: Optional[bool] = None, store=None) -> None:
    """Have the conversation's apps take what the person just changed here; returns at once."""
    changes: dict[str, Any] = {}
    if archived is not None:
        changes["archived"] = bool(archived)
    if title is not None and title.strip():
        changes["title"] = title.strip()
    if pinned is not None:
        changes["pinned"] = bool(pinned)
    try:
        if archived is not None:
            # What is taken out of the archive here stays out though its app no longer has it (``FLAG``),
            # and what is archived here stays archived though its app still shows it.
            _flag(store or _default_store(), session_id, not archived)
        recorded = record(session_id, changes, store=store)
    except Exception:  # noqa: BLE001 - never block the change here on what the apps are told
        _log.debug("what %s has to tell its apps was not kept", session_id, exc_info=True)
        return
    if recorded and _installed:
        _enqueue([session_id], notify=True)


def _passed(agent: str, until: str) -> bool:
    if until == CLOSED:
        return not app_open(agent)
    if until == OPEN:
        from openprogram.runtime.harnesses.antigravity import client as ag_client
        return ag_client.hub() is not None
    return True


def retry_pending(store=None) -> list[str]:
    """Deliver what no longer waits, and what another process left; called every few seconds."""
    global _loaded_at
    now = time.monotonic()
    ready = []
    if now - _loaded_at >= _RELOAD_SECONDS and sync_enabled():
        _loaded_at = now
        for row in (store or _default_store()).list_sessions(limit=100_000, include_archived=True):
            if row.get("id") and row["id"] not in _waits and untold(row):
                ready.append(str(row["id"]))
    passed: dict[tuple[str, str], bool] = {}
    for session_id, (waits, due) in list(_waits.items()):
        if now < due:
            continue
        for wait in waits:
            if wait not in passed:
                passed[wait] = _passed(*wait)
        if not waits or any(passed[wait] for wait in waits):
            ready.append(session_id)
    if ready:
        _enqueue(ready)
    return ready


def _on_closed(agents: tuple[str, ...]) -> None:
    """An app closed: what waited for that is written before it can open again."""
    for agent in agents:
        _asked_open.pop(agent, None)
    _enqueue([session_id for session_id, (waits, _) in list(_waits.items())
              if any(until == CLOSED and agent in agents for agent, until in waits)])


def install(*, on_result: Optional[Callable[[str, dict[str, Any]], None]] = None) -> None:
    """Deliver from this process, the Worker; ``on_result`` hears of an archive that waits or was given up."""
    global _result_listener, _installed
    if on_result is not None:
        _result_listener = on_result
    if not _installed:
        from openprogram.host._platform import changes
        changes.subscribe(_CLOSED_TOPIC, _on_closed)
        _installed = True
