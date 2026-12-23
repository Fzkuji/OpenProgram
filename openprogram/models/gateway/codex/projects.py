"""One list of projects for every account of the Codex app.

After yetone/magpie ``internal/provider/codex_projects.go`` and
``internal/agent/apprestart.go`` (``appQuitDone``) (MIT License, Copyright
(c) yetone).

The Codex desktop app keeps its sidebar's projects per signed-in ChatGPT
identity, in ``$CODEX_HOME/.codex-global-state.json`` under
``electron-account-renderer-state-v1``: ``{owner, inactive: {<hash>: {atoms,
globals}}}``. The owner's projects sit at the file's top level; each other
identity's are parked under ``inactive``, keyed by the sha256 hex of
``JSON.stringify([chatgpt_user_id, chatgpt_account_id])``. When the app's
account changes it parks the old identity's projects and loads the new
one's, so the user's projects "disappear" on every switch.

The app reads the file only as it starts and writes its own over it, so
while it is closed every identity the file has, and the one Codex's
``auth.json`` is signed in to, gets one list (:func:`share`): each
identity's projects together, a folder once, less what the user removed. A
project one look saw on an identity and the next look doesn't was removed
there, and goes from every identity (``codex-projects.json`` in
OpenProgram's gateway state keeps what was seen). Only local files are read: the
sign-in's ID token is decoded here for the identity it names and is never
sent anywhere. As magpie counts the ChatGPT accounts saved in it, the
accounts OpenProgram remembers for Codex count too, with the sign-ins of
the user's other Codex folders: the accounts a switch moves Codex among
(``codex_logins.py``).
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

_log = logging.getLogger(__name__)

RENDERER_KEY = "electron-account-renderer-state-v1"
#: The account-scoped globals that make up the projects the sidebar shows
#: and what hangs off them (magpie ``codexProjectKeys``).
PROJECT_KEYS = (
    "local-projects", "project-order", "selected-project", "project-appearances",
    "project-writable-roots", "project-files", "pinned-project-ids", "pinned-thread-ids",
    "sidebar-project-thread-orders", "sidebar-thread-metadata", "thread-project-assignments",
    "thread-project-membership-host-ids", "thread-writable-roots", "thread-workspace-root-hints",
    "thread-projectless-output-directories", "projectless-thread-ids", "active-workspace-roots",
    "electron-saved-workspace-roots", "electron-workspace-root-labels",
    "app-server-project-id-by-legacy-project-id-by-host", "app-server-projects-migration-by-host",
    "app-server-pending-project-deletions-by-host", "app-server-migrated-pinned-thread-ids-by-host",
)
#: The id prefix of a project the app mirrors from a ChatGPT account's own projects.
CHATGPT_PROJECT = "g-p-"
BACKINGS = ("chatGptBacking", "retiredChatGptBacking", "chatGptBackingCreation")
BACKUP_SUFFIX = ".openprogram-before-projects"


class StateUnknown(ValueError):
    """The app's state file isn't the shape this reads: nothing is written to it."""


def state_path(home: Path) -> Path:
    return home / ".codex-global-state.json"


def record_path() -> Path:
    from ..keys import gateway_dir
    return gateway_dir() / "codex-projects.json"


# Identities

def _claims(token: Any) -> dict[str, Any]:
    parts = token.split(".") if isinstance(token, str) else []
    if len(parts) != 3:
        return {}
    try:
        raw = base64.urlsafe_b64decode(parts[1].rstrip("=") + "=" * (-len(parts[1].rstrip("=")) % 4))
        claims = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    return claims if isinstance(claims, dict) else {}


def identity_of(auth: dict[str, Any]) -> tuple[str, str]:
    """The ChatGPT user and account an ``auth.json`` is signed in to."""
    tokens = auth.get("tokens") if isinstance(auth.get("tokens"), dict) else {}
    claims = _claims(tokens.get("id_token"))
    inner = claims.get("https://api.openai.com/auth")
    inner = inner if isinstance(inner, dict) else {}
    user = inner.get("chatgpt_user_id") if isinstance(inner.get("chatgpt_user_id"), str) else ""
    account = inner.get("chatgpt_account_id") if isinstance(inner.get("chatgpt_account_id"), str) else ""
    if not account and isinstance(tokens.get("account_id"), str):
        account = tokens["account_id"]
    return user, account


def owner_key(auth: dict[str, Any]) -> str:
    """The app's key for the identity an ``auth.json`` is signed in to, ``""``
    for an API key or none (magpie ``codexRendererOwner``)."""
    if auth.get("auth_mode") == "apikey":
        return ""
    user, account = identity_of(auth)
    if not user or not account:
        return ""
    text = json.dumps([user, account], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def auths(home: Path) -> list[dict[str, Any]]:
    """The sign-in of the Codex of ``home``, and while ``home`` is Codex's
    own, those of the user's other Codex folders and of the ChatGPT accounts
    OpenProgram remembers for Codex: the accounts a switch moves the app
    among (``codex_logins.py``, magpie's saved accounts)."""
    from . import store as codex_store
    folders = [home]
    remembered: list[dict[str, Any]] = []
    try:
        from . import accounts as codex_accounts, logins as codex_logins
        main = codex_accounts.main_home()
        if os.path.realpath(main) == os.path.realpath(home):
            folders = codex_accounts.homes()
            remembered = [s.auth for s in codex_logins._read()]
    except Exception:  # noqa: BLE001 - the others unread: Codex's own alone
        folders = [home]
    out = []
    for folder in folders:
        auth, _ = codex_store.known(folder)
        if isinstance(auth, dict):
            out.append(auth)
    return out + remembered


# Projects

def root_key(project: Any) -> str:
    """The folders a local project is, ``""`` for none: two projects of one
    folder are one project to the user (magpie ``codexRootKey``)."""
    roots = project.get("rootPaths") if isinstance(project, dict) else None
    if not isinstance(roots, list) or not roots:
        return ""
    return "\0".join(sorted(os.path.normpath(str(r)) for r in roots))


def local_projects(globals_: Optional[dict[str, Any]]) -> tuple[Optional[dict[str, Any]], bool]:
    """The local projects of ``globals_`` by id, ChatGPT's mirrors left out,
    and whether it has a list at all."""
    if not globals_ or "local-projects" not in globals_:
        return None, False
    every = globals_["local-projects"]
    if not isinstance(every, dict):
        raise StateUnknown("local-projects")
    return {k: v for k, v in every.items() if not k.startswith(CHATGPT_PROJECT)}, True


def project_for(project: Any, who: tuple[str, str]) -> Any:
    """Project as identity ``who`` gets it: a tie to another ChatGPT
    account's own project dropped (magpie ``projectFor``)."""
    if not isinstance(project, dict):
        return project
    out = dict(project)
    dropped = False
    for key in BACKINGS:
        if key not in out:
            continue
        tie = out[key]
        account = tie.get("accountId") if isinstance(tie, dict) else None
        user = tie.get("userId") if isinstance(tie, dict) else None
        if not account or account != who[1] or user != who[0]:
            del out[key]
            dropped = True
    if not dropped:
        return project
    out.pop("chatGptBackingRecoveryPending", None)
    return out


def prune(value: Any, removed: set[str], depth: int = 0) -> Any:
    """Every mention of a removed project dropped from ``value`` (magpie ``codexPrune``)."""
    if not removed:
        return value
    if isinstance(value, str):
        return None if value in removed else value
    if isinstance(value, list):
        return [e for e in value if not (isinstance(e, str) and e in removed)]
    if isinstance(value, dict):
        out = {}
        for key, e in value.items():
            if key in removed or (isinstance(e, str) and e in removed):
                continue
            if depth == 0 and isinstance(e, dict):
                e = prune(e, removed, 1)
            out[key] = e
        return out
    return value


def _rename(value: Any, as_: dict[str, str]) -> Any:
    if isinstance(value, str):
        return as_.get(value, value)
    if isinstance(value, list):
        return [_rename(x, as_) for x in value]
    return value


def graft(value: Any, src: Any, as_: dict[str, str], depth: int = 0) -> Any:
    """What ``src`` says of the projects in ``as_`` (another identity's id →
    this one's) added to ``value``; what it says already stays (magpie ``codexGraft``)."""
    if isinstance(src, list):
        if value is not None and not isinstance(value, list):
            return value
        out = list(value) if value is not None else None
        for e in src:
            if not isinstance(e, str) or e not in as_:
                continue
            out = out if out is not None else []
            if as_[e] not in out:
                out.append(as_[e])
        return value if out is None else out
    if isinstance(src, dict):
        if value is not None and not isinstance(value, dict):
            return value
        out = dict(value or {})
        for key, e in src.items():
            if key in as_:
                out.setdefault(as_[key], _rename(e, as_))
                continue
            if isinstance(e, str):
                if e in as_ and key not in out:
                    out[key] = as_[e]
                continue
            if isinstance(e, dict) and depth == 0:
                sub = out.get(key)
                if key in out and not isinstance(sub, dict):
                    continue
                grafted = graft(sub, e, as_, 1)
                if grafted:
                    out[key] = grafted
        if value is None and not out:
            return None
        return out
    return value


def _without_chatgpt(value: Any) -> Any:
    def gp(e: Any) -> bool:
        return isinstance(e, str) and e.startswith(CHATGPT_PROJECT)
    if isinstance(value, list):
        return [e for e in value if not gp(e)]
    if isinstance(value, dict):
        return {k: e for k, e in value.items() if not k.startswith(CHATGPT_PROJECT) and not gp(e)}
    return None if gp(value) else value


def shared_globals(globals_: Optional[dict[str, Any]], key: str, who: tuple[str, str], union: dict[str, Any],
                   seq: list[str], gone: Callable[[str, Any], bool], order: list[str],
                   snaps: dict[str, Optional[dict[str, Any]]]) -> tuple[dict[str, Any], bool]:
    """Identity ``key``'s globals with the shared list: its own projects that
    are gone dropped with every tie to them, each one of ``union`` it hasn't
    got added with the ties the others have to it; whether anything changed
    (magpie ``sharedGlobals``)."""
    g = globals_ or {}
    every = g.get("local-projects", {})
    if not isinstance(every, dict):
        raise StateUnknown("local-projects")
    every = dict(every)
    removed: set[str] = set()
    roots: dict[str, str] = {}
    for pid, project in list(every.items()):
        if pid.startswith(CHATGPT_PROJECT):
            continue
        if gone(pid, project):
            removed.add(pid)
            del every[pid]
            continue
        k = root_key(project)
        if k:
            roots[k] = pid
    as_: dict[str, str] = {}
    for pid in seq:
        if pid in every:
            continue
        project = union[pid]
        k = root_key(project)
        if k:
            if k in roots:
                as_[pid] = roots[k]
                continue
            roots[k] = pid
        every[pid] = project_for(project, who)
        as_[pid] = pid
    added = sum(1 for pid, to in as_.items() if pid == to)
    if not removed and not added:
        return g, False
    out = dict(g)
    out["local-projects"] = every
    for name in PROJECT_KEYS[1:]:
        had = name in g and g[name] is not None
        value = prune(g.get(name), removed)
        for other in order:
            if other == key or name not in (snaps.get(other) or {}):
                continue
            value = graft(value, _without_chatgpt(snaps[other][name]), as_)
        if value is None and had:
            out.pop(name, None)
        elif value is not None:
            out[name] = value
    return out, True


def _read_record(path: Path) -> tuple[dict[str, dict[str, str]], Optional[bytes]]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return {}, None
    record = json.loads(raw)  # ValueError: what was removed is unknown
    identities = record.get("identities") if isinstance(record, dict) else None
    return (identities if isinstance(identities, dict) else {}), raw


def _write(path: Path, data: bytes, mode: int) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    os.chmod(tmp, mode)
    from openprogram.host._platform.filesystem import replace_file
    replace_file(tmp, path)


def share(home: Path, identities: Optional[list[dict[str, Any]]] = None,
          record: Optional[Path] = None) -> int:
    """Give every identity in the Codex app's state file at ``home``, and each
    of ``identities`` (``auth.json`` contents), one list of projects, less
    those the user removed; how many identities it changed. The app must be
    closed. A file that isn't the shape this knows, or has no per-identity
    state, is left as it is (magpie ``shareCodexProjects``)."""
    identities = auths(home) if identities is None else identities
    record = record or record_path()
    path = state_path(home)
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return 0
    try:
        top = json.loads(raw)
    except ValueError as exc:
        raise StateUnknown(str(path)) from exc
    if not isinstance(top, dict):
        raise StateUnknown(str(path))
    if RENDERER_KEY not in top:
        return 0  # an app before per-identity projects
    renderer = top[RENDERER_KEY]
    if not isinstance(renderer, dict):
        raise StateUnknown(RENDERER_KEY)
    inactive = renderer.get("inactive") or {}
    if not isinstance(inactive, dict):
        raise StateUnknown("inactive")
    previous, previous_raw = _read_record(record)
    owner = renderer.get("owner") if isinstance(renderer.get("owner"), str) else ""
    snaps: dict[str, Optional[dict[str, Any]]] = {}
    parked: dict[str, dict[str, Any]] = {}
    for key, value in inactive.items():
        if not isinstance(value, dict):
            raise StateUnknown(key)
        g = value.get("globals")
        if g is not None and not isinstance(g, dict):
            raise StateUnknown(key)
        parked[key], snaps[key] = value, g
    if owner:
        snaps[owner] = top
    who: dict[str, tuple[str, str]] = {}
    order = [owner] if owner else []
    order += [key for key in sorted(parked) if key != owner]
    for auth in identities:
        key = owner_key(auth)
        if not key:
            continue
        who.setdefault(key, identity_of(auth))
        if key not in order:
            order.append(key)

    current: dict[str, dict[str, Any]] = {}
    for key in order:
        projects, has = local_projects(snaps.get(key))
        if has:
            current[key] = projects or {}
    removed_ids, removed_roots, added_ids, added_roots = set(), set(), set(), set()
    for key, projects in current.items():
        if key not in previous:
            continue  # never seen: nothing it has was added or removed
        was = previous[key] if isinstance(previous[key], dict) else {}
        for pid, root in was.items():
            if pid not in projects:
                removed_ids.add(pid)
                if root:
                    removed_roots.add(root)
        for pid, project in projects.items():
            if pid not in was:
                added_ids.add(pid)
                if root_key(project):
                    added_roots.add(root_key(project))

    def gone(pid: str, project: Any) -> bool:
        if pid in added_ids:
            return False  # added again since: the user's latest word
        k = root_key(project)
        if k and k in added_roots:
            return False
        return pid in removed_ids or bool(k and k in removed_roots)

    union: dict[str, Any] = {}
    seq: list[str] = []
    for key in order:
        projects = current.get(key, {})
        listed = (snaps.get(key) or {}).get("project-order")
        ids = [i for i in listed if isinstance(i, str)] if isinstance(listed, list) else []
        for pid in ids + sorted(projects):
            if pid in projects and pid not in union and not gone(pid, projects[pid]):
                union[pid] = projects[pid]
                seq.append(pid)

    changed = 0
    after: dict[str, dict[str, str]] = {}
    for key in order:
        if not key:
            continue
        new, did = shared_globals(snaps.get(key), key, who.get(key, ("", "")), union, seq, gone, order, snaps)
        projects, has = local_projects(new)
        if has:
            after[key] = {pid: root_key(p) for pid, p in (projects or {}).items()}
        if not did:
            continue
        changed += 1
        if key == owner:
            for name in PROJECT_KEYS:
                if name in top and name not in new:
                    del top[name]
            top.update({k: v for k, v in new.items() if k != RENDERER_KEY})
            continue
        slot = dict(parked.get(key) or {"atoms": {}})
        slot["globals"] = new
        inactive[key] = slot

    def save_record() -> None:
        data = json.dumps({"identities": after}, separators=(",", ":")).encode("utf-8")
        if data == previous_raw:
            return
        record.parent.mkdir(parents=True, exist_ok=True)
        _write(record, data, 0o600)

    if not changed:
        save_record()
        return 0
    renderer = dict(renderer)
    renderer["inactive"] = inactive
    top[RENDERER_KEY] = renderer
    out = json.dumps(top, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    target = path.resolve()  # a symlink stays, its target written
    try:
        mode = target.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    backup = target.with_name(target.name + BACKUP_SUFFIX)
    if not os.path.lexists(backup):
        _write(backup, raw, mode)  # the file as it was, once, beside it
    try:
        if target.read_bytes() != raw:
            return 0  # the app opened meanwhile: its own state wins
    except OSError:
        return 0
    _write(target, out, mode)
    save_record()
    return changed


# Run between the Codex app's quit and its open, and while it is closed

def app_closed(home: Optional[Path] = None) -> None:
    """The Codex app is closed: its accounts get one list of projects
    (magpie ``CodexAppClosed``)."""
    from .app import codex_home
    home = home or codex_home()
    try:
        changed = share(home)
    except (OSError, ValueError) as exc:
        _log.info("the Codex app's projects not shared between its accounts: %s", exc)
        return
    if changed:
        _log.info("shared the Codex app's projects with %d of its accounts", changed)
    with _lock:
        _state["last"] = _mark(home)


#: How often a change is looked at while the app may be open (magpie ``codexProjectsEvery``).
EVERY = 30.0
_lock = threading.Lock()
_state: dict[str, Any] = {"last": None, "open": None, "tried": 0.0, "owner": "", "short": False}


def _mark(home: Path) -> str:
    parts = []
    for path in (state_path(home), home / "auth.json"):
        try:
            st = path.stat()
            parts.append(f"{st.st_mtime_ns}/{path.name}")
        except OSError:
            parts.append("")
    return ";".join(parts)


def step(home: Path, app_open: Callable[[], tuple[bool, bool]], now: Optional[float] = None, *,
         again: bool = True, told_when_closed: Callable[[], bool] = lambda: False) -> float:
    """One look from the Codex app's watcher: once the state file or the
    sign-in changed, the projects are shared while the app is closed, and
    an open app is looked at for showing fewer projects than its accounts
    have (magpie ``codexProjectsStep``). In how many seconds to look again:
    ``math.inf`` with nothing left to share, or while the app is open and
    ``told_when_closed`` has its end announced. Without ``again``, only for a
    file written since the last look."""
    now = time.monotonic() if now is None else now
    mark = _mark(home)
    with _lock:
        if mark == _state["last"] or (mark == _state["open"] and not again):
            return math.inf
        if (left := EVERY - (now - _state["tried"])) > 0:
            return left
        _state["tried"] = now
    opened, known = app_open()
    if not known or opened:
        if opened:
            look(home)
        with _lock:
            _state["open"] = mark
        # shared once it is closed: what it has open it writes over
        return math.inf if told_when_closed() else EVERY
    with _lock:
        before = _state["last"]
        _state["owner"], _state["short"], _state["open"] = "", False, None
    app_closed(home)
    with _lock:
        return EVERY if _state["last"] is None or _state["last"] == before else math.inf


def projects_short_in(home: Path) -> tuple[str, bool, bool]:
    """The identity the open app is on, whether its projects' folders are
    fewer than the other identities' together, and whether the file could be
    read (magpie ``codexProjectsShort``)."""
    try:
        top = json.loads(state_path(home).read_bytes())
        renderer = top[RENDERER_KEY]
        owner = renderer["owner"]
        if not isinstance(owner, str) or not owner:
            return "", False, False

        def folders(g: Any) -> set[str]:
            projects, _has = local_projects(g if isinstance(g, dict) else None)
            return {root_key(p) for p in (projects or {}).values() if root_key(p)}
        mine = folders(top)
        short = False
        for key, value in (renderer.get("inactive") or {}).items():
            if key != owner and folders(value.get("globals")) - mine:
                short = True
        return owner, short, True
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return "", False, False


def look(home: Path) -> None:
    """One look at the open app's file: a change of the account it is on
    that leaves it short is noted (magpie ``codexProjectsLook``)."""
    owner, short, ok = projects_short_in(home)
    if not ok:
        return
    with _lock:
        if _state["owner"] and owner != _state["owner"]:
            _state["short"] = short  # the app changed account
        elif not short:
            _state["short"] = False
        _state["owner"] = owner


def short() -> bool:
    """The open Codex app shows fewer projects than its accounts have, until
    it is quit and opened again (magpie ``CodexAppProjectsShort``)."""
    with _lock:
        return bool(_state["short"])
