"""The Codex threads a person had, as Codex itself lists them.

Codex keeps one row per thread in its state database
(``<CODEX_HOME>/state_<n>.sqlite``, table ``threads``): where the rollout
is, the folder, the title, the model and the provider it runs on, and
whether it is archived. Reading it is how the Codex app's own history is
read without opening thousands of rollouts (``codex exec`` runs and
subagents are rows too). The rows are only read here, except a thread's
provider: Codex lists, and resumes, a thread only on the provider it was
saved with (magpie, ``codex_provider.go``), so moving where Codex sends
its requests moves the person's threads with it: the ``model_provider`` of
each ``session_meta`` in the thread's rollouts (``.zst`` ones too) and of its
row in every ``state_*.sqlite``. A thread written to in the last
:data:`RECENT_SECONDS`, or held open by a running Codex (its writer lock),
is left for the next move (:func:`busy_on` says one was), except as the
Codex app's app-server is about to be ended: the chats it has open move by
their rows then (:func:`retag_loaded`), as the one that starts in its place
resumes each on its row's provider. After yetone/magpie
``internal/sessions/codex_provider.go`` (MIT License, Copyright (c) yetone).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

_log = logging.getLogger(__name__)

#: Where a thread was started from that counts as a conversation: the
#: Codex app and the terminal. ``exec``, ``mcp`` and subagents are not.
INTERACTIVE_SOURCES = ("vscode", "cli")
#: The originator a thread OpenProgram's Codex engine started carries.
OPENPROGRAM_ORIGINATOR = "OpenProgram"
#: A thread written to this recently may be running: it is not moved (magpie ``recent``).
RECENT_SECONDS = 60.0


@dataclass(frozen=True)
class ProjectInfo:
    """A local project registered in Codex, with its workspace roots in order."""
    id: str
    name: str
    roots: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {"id": self.id, "name": self.name, "roots": list(self.roots)}

    @classmethod
    def from_dict(cls, data: object) -> Optional["ProjectInfo"]:
        if not isinstance(data, dict):
            return None
        pid = str(data.get("id") or "").strip()
        name = str(data.get("name") or "").strip()
        roots = tuple(str(r).strip() for r in (data.get("roots") or ()) if isinstance(r, str) and r.strip())
        if not pid and not roots:
            return None
        return cls(id=pid, name=name, roots=roots)


@dataclass
class Thread:
    id: str
    path: Path
    cwd: Optional[str]
    title: str
    model: str
    provider: str
    updated_at: float
    originator: str
    project: Optional[ProjectInfo] = None
    projectless: bool = False
    effort: str = ""
    pinned: Optional[bool] = None


def state_db(home: Path) -> Optional[Path]:
    """The newest ``state_<n>.sqlite`` of a Codex home."""
    best: tuple[int, Optional[Path]] = (-1, None)
    for path in home.glob("state_*.sqlite"):
        match = re.fullmatch(r"state_(\d+)\.sqlite", path.name)
        if match and int(match.group(1)) > best[0]:
            best = (int(match.group(1)), path)
    return best[1]


def _connect(path: Path, write: bool = False) -> sqlite3.Connection:
    uri = f"file:{path}?mode={'rw' if write else 'ro'}"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


def _tables(connection: sqlite3.Connection) -> set[str]:
    return {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {row["name"] for row in connection.execute(f'PRAGMA table_info("{table}")')}


def _resolved_path(raw: str) -> Optional[Path]:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return Path(text).expanduser().resolve()
    except (OSError, RuntimeError):
        return Path(os.path.normpath(os.path.expanduser(text)))


def _worktree_repo(cwd: str, home: Path) -> Optional[Path]:
    """Resolve a Codex git worktree path under ``<home>/worktrees/`` to its main repository root."""
    target = _resolved_path(cwd)
    if target is None:
        return None
    roots = []
    for candidate in (home / "worktrees", Path.home() / ".codex" / "worktrees"):
        resolved = _resolved_path(str(candidate))
        if resolved is not None and resolved not in roots:
            roots.append(resolved)
    wt_root = next((r for r in roots if target == r or r in target.parents), None)
    if wt_root is None:
        return None
    for folder in (target, *target.parents):
        if folder == wt_root or folder == folder.parent:
            break
        dotgit = folder / ".git"
        if not dotgit.is_file():
            continue
        try:
            first = dotgit.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
        except (OSError, IndexError):
            continue
        if not first.lower().startswith("gitdir:"):
            continue
        raw_gitdir = first.split(":", 1)[1].strip()
        if not raw_gitdir:
            continue
        gitdir = Path(raw_gitdir).expanduser()
        if not gitdir.is_absolute():
            gitdir = folder / gitdir
        gitdir = _resolved_path(str(gitdir))
        if gitdir is None:
            continue
        commondir = gitdir / "commondir"
        if commondir.is_file():
            try:
                rel = commondir.read_text(encoding="utf-8", errors="replace").strip()
            except OSError:
                rel = ""
            if rel:
                common = Path(rel).expanduser()
                if not common.is_absolute():
                    common = gitdir / common
                common = _resolved_path(str(common))
                if common is not None and common.name == ".git" and common.parent.is_dir():
                    return common.parent
        if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
            repo = gitdir.parent.parent.parent
            if repo.is_dir():
                return repo
    return None


def _read_state_projects(connection: sqlite3.Connection) -> tuple[dict[str, ProjectInfo], dict[str, str], list[str]]:
    """Read Codex projects, their roots, and legacy idempotency key mappings from ``state_<n>.sqlite``."""
    tables = _tables(connection)
    order: list[str] = []
    names: dict[str, str] = {}
    if "projects" in tables:
        cols = _columns(connection, "projects")
        if {"id", "name"} <= cols:
            order_sql = "ORDER BY position, id" if "position" in cols else "ORDER BY id"
            for row in connection.execute(f"SELECT id, name FROM projects {order_sql}"):
                pid = str(row["id"] or "").strip()
                if pid:
                    names[pid] = str(row["name"] or "").strip()
                    order.append(pid)
    roots_by_project: dict[str, list[str]] = {}
    if "project_roots" in tables:
        cols = _columns(connection, "project_roots")
        if {"project_id", "path"} <= cols:
            order_sql = "ORDER BY project_id, position" if "position" in cols else "ORDER BY project_id"
            for row in connection.execute(f"SELECT project_id, path FROM project_roots {order_sql}"):
                pid = str(row["project_id"] or "").strip()
                path = str(row["path"] or "").strip()
                if pid and path:
                    roots_by_project.setdefault(pid, []).append(path)
    legacy_map: dict[str, str] = {}
    if "project_idempotency_keys" in tables:
        cols = _columns(connection, "project_idempotency_keys")
        if {"key", "project_id"} <= cols:
            for row in connection.execute("SELECT key, project_id FROM project_idempotency_keys"):
                legacy = str(row["key"] or "").strip()
                pid = str(row["project_id"] or "").strip()
                if legacy and pid:
                    legacy_map[legacy] = pid
    projects_by_id: dict[str, ProjectInfo] = {}
    for pid in dict.fromkeys((*order, *roots_by_project.keys())):
        roots = tuple(dict.fromkeys(roots_by_project.get(pid, ())))
        projects_by_id[pid] = ProjectInfo(id=pid, name=names.get(pid, ""), roots=roots)
    return projects_by_id, legacy_map, order


_GLOBAL_STATE_KEYS = (
    "local-projects",
    "app-server-project-id-by-legacy-project-id-by-host",
    "thread-project-assignments",
    "projectless-thread-ids",
    "sidebar-project-thread-orders",
    "thread-workspace-root-hints",
    "project-order",
)


def _read_global_state(home: Path) -> dict[str, object]:
    """Read Codex desktop global state settings (SQLite primary, JSON fallback), read-only."""
    db = home / ".codex-global-state.sqlite"
    if db.is_file():
        marks = ",".join("?" for _ in _GLOBAL_STATE_KEYS)
        try:
            with closing(_connect(db)) as connection:
                if "settings" in _tables(connection):
                    rows = connection.execute(
                        f"SELECT key, value FROM settings WHERE scope = 'global' "
                        f"AND (key IN ({marks}) OR key LIKE 'electron-owner-value:thread-workspace-root-hints:%')",
                        _GLOBAL_STATE_KEYS,
                    ).fetchall()
                    out: dict[str, object] = {}
                    for row in rows:
                        try:
                            out[row["key"]] = json.loads(row["value"])
                        except (TypeError, ValueError):
                            continue
                    return out
        except sqlite3.Error as exc:
            _log.debug("Codex global state sqlite not read from %s: %s", db, exc)
    json_path = home / ".codex-global-state.json"
    if json_path.is_file():
        try:
            doc = json.loads(json_path.read_text(encoding="utf-8", errors="replace"))
            if isinstance(doc, dict):
                return {k: v for k, v in doc.items()
                        if k in _GLOBAL_STATE_KEYS or k.startswith("electron-owner-value:thread-workspace-root-hints:")}
        except (OSError, ValueError):
            pass
    return {}


def _read_codex_catalog(home: Path) -> dict[str, dict[str, object]]:
    """Read local thread display titles and project assignments from ``<home>/sqlite/codex.db``."""
    db = home / "sqlite" / "codex.db"
    if not db.is_file():
        return {}
    try:
        with closing(_connect(db)) as connection:
            tables = _tables(connection)
            if "local_thread_catalog" not in tables:
                return {}
            cols = _columns(connection, "local_thread_catalog")
            if not {"host_id", "thread_id", "display_title"} <= cols:
                return {}
            local_hosts: list[str] = []
            if "local_thread_catalog_hosts" in tables:
                hcols = _columns(connection, "local_thread_catalog_hosts")
                if {"host_id", "host_kind"} <= hcols:
                    local_hosts = [
                        str(r["host_id"]) for r in connection.execute(
                            "SELECT host_id FROM local_thread_catalog_hosts WHERE host_kind = 'local'"
                        ) if r["host_id"]
                    ]
            if not local_hosts:
                local_hosts = ["local"]
            select_cols = ["thread_id", "display_title"]
            for opt in ("cwd", "project_id", "missing_candidate", "pending_observed_title"):
                if opt in cols:
                    select_cols.append(opt)
            marks = ",".join("?" for _ in local_hosts)
            rows = connection.execute(
                f"SELECT {', '.join(select_cols)} FROM local_thread_catalog WHERE host_id IN ({marks})",
                local_hosts,
            ).fetchall()
            out: dict[str, dict[str, object]] = {}
            for row in rows:
                if "missing_candidate" in cols and row["missing_candidate"]:
                    continue
                tid = str(row["thread_id"] or "").strip()
                if not tid:
                    continue
                out[tid] = {
                    "display_title": str(row["display_title"] or "").strip(),
                    "cwd": str(row["cwd"]).strip() if "cwd" in cols and row["cwd"] else None,
                    "project_id": str(row["project_id"]).strip() if "project_id" in cols and row["project_id"] else None,
                    "pending_observed_title": bool(row["pending_observed_title"]) if "pending_observed_title" in cols else False,
                }
            return out
    except sqlite3.Error as exc:
        _log.debug("Codex catalog db not read from %s: %s", db, exc)
        return {}


def _merge_projects(
    home: Path,
    state_projects: dict[str, ProjectInfo],
    state_legacy: dict[str, str],
    global_state: dict[str, object],
) -> tuple[dict[str, ProjectInfo], dict[str, str], list[ProjectInfo]]:
    """Combine project definitions from ``state_<n>.sqlite`` and ``.codex-global-state.sqlite``."""
    legacy_to_project = dict(state_legacy)
    by_host = global_state.get("app-server-project-id-by-legacy-project-id-by-host")
    if isinstance(by_host, dict):
        exact_keys = {f"local:{home}", f"local:{_resolved_path(str(home)) or home}"}
        # First apply general local host entries, then prefer exact home match.
        for host_key, mapping in by_host.items():
            if not isinstance(mapping, dict):
                continue
            if host_key == "local" or (isinstance(host_key, str) and host_key.startswith("local:") and host_key not in exact_keys):
                for legacy_id, canonical_id in mapping.items():
                    if isinstance(legacy_id, str) and isinstance(canonical_id, str) and legacy_id and canonical_id:
                        legacy_to_project.setdefault(legacy_id, canonical_id)
        for host_key in exact_keys:
            mapping = by_host.get(host_key)
            if isinstance(mapping, dict):
                for legacy_id, canonical_id in mapping.items():
                    if isinstance(legacy_id, str) and isinstance(canonical_id, str) and legacy_id and canonical_id:
                        legacy_to_project[legacy_id] = canonical_id

    projects_by_id = dict(state_projects)
    local_projects = global_state.get("local-projects")
    local_order: list[str] = []
    if isinstance(local_projects, dict):
        raw_order = global_state.get("project-order")
        ordered_keys = [k for k in raw_order if isinstance(k, str) and k in local_projects] if isinstance(raw_order, list) else []
        ordered_keys += [k for k in local_projects if k not in ordered_keys]
        for raw_key in ordered_keys:
            entry = local_projects.get(raw_key)
            if not isinstance(entry, dict):
                continue
            raw_id = str(entry.get("id") or raw_key).strip()
            if not raw_id:
                continue
            canonical_id = legacy_to_project.get(raw_id, raw_id)
            name = str(entry.get("name") or "").strip()
            roots = tuple(dict.fromkeys(
                str(r).strip() for r in (entry.get("rootPaths") or ()) if isinstance(r, str) and r.strip()
            ))
            existing = projects_by_id.get(canonical_id)
            if existing is None:
                projects_by_id[canonical_id] = ProjectInfo(id=canonical_id, name=name, roots=roots)
            elif not existing.roots and roots:
                projects_by_id[canonical_id] = ProjectInfo(
                    id=canonical_id, name=existing.name or name, roots=roots,
                )
            local_order.append(canonical_id)

    ordered: list[ProjectInfo] = []
    seen: set[str] = set()
    for pid in (*state_projects.keys(), *local_order):
        if pid not in seen and pid in projects_by_id:
            seen.add(pid)
            ordered.append(projects_by_id[pid])
    return projects_by_id, legacy_to_project, ordered


def _match_project_by_path(
    path_str: Optional[str],
    projects_list: list[ProjectInfo],
    home: Path,
    home_dir: Optional[Path],
) -> Optional[ProjectInfo]:
    if not path_str:
        return None
    target = _worktree_repo(path_str, home) or _resolved_path(path_str)
    if target is None:
        return None
    best: Optional[ProjectInfo] = None
    best_depth = -1
    for project in projects_list:
        for raw_root in project.roots:
            root = _resolved_path(raw_root)
            if root is None:
                continue
            if home_dir is not None and root == home_dir:
                if target == home_dir and len(root.parts) > best_depth:
                    best, best_depth = project, len(root.parts)
            elif (target == root or root in target.parents) and len(root.parts) > best_depth:
                best, best_depth = project, len(root.parts)
    return best


def _clean_codex_title(raw: str) -> str:
    """Strip Codex's ``# Files mentioned/pasted by the user:`` preamble from thread titles."""
    cleaned = str(raw or "").strip()
    if not cleaned:
        return ""
    from .timeparse import _FILES_PREAMBLE_HEADER_RE, fallback_title, strip_title_file_scaffolding

    if _FILES_PREAMBLE_HEADER_RE.match(cleaned):
        body = strip_title_file_scaffolding(cleaned)
        if not body:
            return ""
        return fallback_title(body)
    return cleaned


def _resolve_title(
    thread_id: str,
    state_name: str,
    state_title: str,
    index_titles: dict[str, str],
    catalog_entry: Optional[dict[str, object]],
) -> str:
    """Resolve the canonical display title Codex shows for a thread."""
    cat_title = _clean_codex_title(str(catalog_entry.get("display_title") or "")) if catalog_entry else ""
    if catalog_entry and catalog_entry.get("pending_observed_title") and cat_title:
        return cat_title
    clean_state_name = _clean_codex_title(state_name)
    if clean_state_name:
        return clean_state_name
    idx_title = _clean_codex_title(index_titles.get(thread_id) or "")
    if idx_title:
        return idx_title
    if cat_title:
        return cat_title
    return _clean_codex_title(state_title)


def _extract_assignments(global_state: dict[str, object]) -> tuple[dict[str, str], set[str], dict[str, str], dict[str, str]]:
    """Extract thread-project assignments, projectless ids, sidebar project orders, and workspace root hints."""
    assignments: dict[str, str] = {}
    raw_assignments = global_state.get("thread-project-assignments")
    if isinstance(raw_assignments, dict):
        for tid, info in raw_assignments.items():
            if not isinstance(tid, str) or not isinstance(info, dict):
                continue
            kind = info.get("projectKind")
            if kind not in (None, "", "local"):
                continue
            pid = str(info.get("projectId") or "").strip()
            if pid:
                assignments[tid] = pid

    raw_projectless = global_state.get("projectless-thread-ids")
    projectless = {str(tid) for tid in raw_projectless if isinstance(tid, str) and tid} if isinstance(raw_projectless, list) else set()

    sidebar_by_thread: dict[str, str] = {}
    raw_orders = global_state.get("sidebar-project-thread-orders")
    if isinstance(raw_orders, dict):
        for raw_pid, info in raw_orders.items():
            if not isinstance(raw_pid, str) or not isinstance(info, dict):
                continue
            tids = info.get("threadIds")
            if not isinstance(tids, list):
                continue
            for tid in tids:
                if isinstance(tid, str) and tid and tid not in sidebar_by_thread:
                    sidebar_by_thread[tid] = raw_pid

    ws_hints: dict[str, str] = {}
    for key, value in global_state.items():
        if (key == "thread-workspace-root-hints" or key.startswith("electron-owner-value:thread-workspace-root-hints:")) and isinstance(value, dict):
            for tid, root in value.items():
                if isinstance(tid, str) and isinstance(root, str) and tid and root.strip():
                    ws_hints.setdefault(tid, root.strip())

    return assignments, projectless, sidebar_by_thread, ws_hints


def threads(home: Path) -> list[Thread]:
    """The person's Codex conversations, newest first: not archived, started
    in the app or the terminal. (``has_user_event`` is not kept up to date
    by Codex; a thread with nothing said in it is found empty when read.)"""
    result = listing(home)
    return result[0] if result is not None else []


def projects(home: Path) -> list[ProjectInfo]:
    """Every local project registered in Codex, in Codex's display order."""
    result = catalog(home)
    if result is not None:
        return result[2]
    global_state = _read_global_state(home)
    _by_id, _legacy, ordered = _merge_projects(home, {}, {}, global_state)
    return ordered


def canonical_titles(home: Path) -> dict[str, str]:
    """Canonical display titles across ``state_<n>.sqlite``, ``session_index.jsonl``, and ``sqlite/codex.db``."""
    from .codex import session_index_titles

    index_titles = session_index_titles(home)
    catalog_rows = _read_codex_catalog(home)
    titles: dict[str, str] = {}
    for tid, entry in catalog_rows.items():
        cat_title = _clean_codex_title(str(entry.get("display_title") or ""))
        if cat_title:
            titles[tid] = cat_title
    for tid, idx_title in index_titles.items():
        cleaned_idx = _clean_codex_title(idx_title)
        if cleaned_idx:
            titles[tid] = cleaned_idx
    db = state_db(home)
    if db is not None:
        try:
            with closing(_connect(db)) as connection:
                cols = _columns(connection, "threads")
                if "id" in cols:
                    name_expr = "name" if "name" in cols else "NULL AS name"
                    title_expr = "title" if "title" in cols else "'' AS title"
                    for row in connection.execute(f"SELECT id, {name_expr}, {title_expr} FROM threads"):
                        tid = str(row["id"] or "").strip()
                        if not tid:
                            continue
                        resolved = _resolve_title(
                            tid,
                            str(row["name"] or "").strip(),
                            str(row["title"] or "").strip(),
                            index_titles,
                            catalog_rows.get(tid),
                        )
                        if resolved:
                            titles[tid] = resolved
        except sqlite3.Error as exc:
            _log.debug("Codex titles not read from %s: %s", db, exc)
    return titles


def catalog(home: Path) -> Optional[tuple[list[Thread], set[str], list[ProjectInfo]]]:
    """Visible threads, archived thread ids, and local Codex projects from one read, or None if unavailable."""
    db = state_db(home)
    if db is None:
        return None
    marks = ",".join("?" for _ in INTERACTIVE_SOURCES)
    try:
        with closing(_connect(db)) as connection:
            # Avoid loading or sorting the text of archived threads on every pass.
            connection.execute("BEGIN")
            cols = _columns(connection, "threads")
            name_expr = "name" if "name" in cols else "NULL AS name"
            updated_ms_expr = "updated_at_ms" if "updated_at_ms" in cols else "NULL AS updated_at_ms"
            originator_expr = "originator" if "originator" in cols else "'' AS originator"
            project_expr = "project_id" if "project_id" in cols else "NULL AS project_id"
            effort_expr = "reasoning_effort" if "reasoning_effort" in cols else "'' AS reasoning_effort"
            pinned_expr = "is_pinned" if "is_pinned" in cols else "NULL AS is_pinned"
            rows = connection.execute(
                f"SELECT id, rollout_path, cwd, title, {name_expr}, model, model_provider, updated_at,"
                f" {updated_ms_expr}, {originator_expr}, {project_expr}, {effort_expr}, {pinned_expr}"
                f" FROM threads WHERE archived = 0"
                f" AND source IN ({marks}) ORDER BY updated_at DESC", INTERACTIVE_SOURCES).fetchall()
            archived = _archived(connection)
            state_projects, state_legacy, _state_order = _read_state_projects(connection)
    except sqlite3.Error as exc:
        _log.info("Codex threads not read from %s: %s", db, exc)
        return None

    from .codex import rollout_file, session_index_titles

    global_state = _read_global_state(home)
    catalog_rows = _read_codex_catalog(home)
    index_titles = session_index_titles(home)
    projects_by_id, legacy_to_project, ordered_projects = _merge_projects(
        home, state_projects, state_legacy, global_state,
    )
    assignments, projectless_ids, sidebar_by_thread, ws_hints = _extract_assignments(global_state)
    home_dir = _resolved_path(str(Path.home()))

    def resolve_project(raw_pid: Optional[str]) -> Optional[ProjectInfo]:
        if not raw_pid:
            return None
        canonical = legacy_to_project.get(raw_pid, raw_pid)
        return projects_by_id.get(canonical) or projects_by_id.get(raw_pid)

    found = []
    for row in rows:
        path = rollout_file(Path(row["rollout_path"] or "")) if row["rollout_path"] else None
        tid = str(row["id"] or "").strip()
        if not tid or path is None:
            continue
        cat_entry = catalog_rows.get(tid)
        cwd = (row["cwd"] or (cat_entry.get("cwd") if cat_entry else None) or None)
        title = _resolve_title(
            tid,
            str(row["name"] or "").strip(),
            str(row["title"] or "").strip(),
            index_titles,
            cat_entry,
        )
        explicit_pid = (
            (str(row["project_id"]).strip() if row["project_id"] else None)
            or (str(cat_entry.get("project_id")).strip() if cat_entry and cat_entry.get("project_id") else None)
            or assignments.get(tid)
            or (None if tid in projectless_ids else sidebar_by_thread.get(tid))
        )
        project = resolve_project(explicit_pid)
        is_projectless = project is None and tid in projectless_ids
        if project is None and not is_projectless and ordered_projects:
            project = (
                _match_project_by_path(cwd, ordered_projects, home, home_dir)
                or _match_project_by_path(ws_hints.get(tid), ordered_projects, home, home_dir)
            )
        updated = (row["updated_at_ms"] or 0) / 1000 or float(row["updated_at"] or 0)
        found.append(Thread(
            id=tid, path=path, cwd=cwd,
            title=title, model=row["model"] or "",
            provider=row["model_provider"] or "openai", updated_at=updated,
            originator=row["originator"] or "",
            project=project, projectless=is_projectless,
            effort=str(row["reasoning_effort"] or ""),
            pinned=None if row["is_pinned"] is None else bool(row["is_pinned"]),
        ))
    return found, archived, ordered_projects


def listing(home: Path) -> Optional[tuple[list[Thread], set[str]]]:
    """Visible and archived threads from the same catalogue read, or None if unavailable."""
    result = catalog(home)
    if result is None:
        return None
    return result[0], result[1]


def _archived(connection: sqlite3.Connection) -> set[str]:
    return {row["id"] for row in connection.execute("SELECT id FROM threads WHERE archived = 1")}


def archived_ids(home: Path) -> set[str]:
    """The threads the person archived in Codex."""
    db = state_db(home)
    if db is None:
        return set()
    try:
        with closing(_connect(db)) as connection:
            return _archived(connection)
    except sqlite3.Error as exc:
        _log.info("Codex threads not read from %s: %s", db, exc)
        return set()


def originator(path: Path) -> str:
    """The client that started a rollout, from its ``session_meta``."""
    try:
        from .codex import open_rollout
        with open_rollout(path) as fh:
            for line in fh:
                record = json.loads(line)
                if record.get("type") == "session_meta":
                    return str((record.get("payload") or {}).get("originator") or "")
                break
    except (OSError, json.JSONDecodeError):
        pass
    return ""


def saved_provider(home: Path, thread_id: str) -> Optional[str]:
    """The provider Codex resumes ``thread_id`` on."""
    db = state_db(home)
    if db is None:
        return None
    try:
        with _connect(db) as connection:
            row = connection.execute("SELECT model_provider FROM threads WHERE id = ?", (thread_id,)).fetchone()
    except sqlite3.Error:
        return None
    return row["model_provider"] if row else None


def state_dbs(home: Path) -> list[Path]:
    """Every ``state_<n>.sqlite`` of a Codex home (magpie ``codexStateDBs``)."""
    return sorted(p for p in home.glob("state_*.sqlite") if re.fullmatch(r"state_\d+\.sqlite", p.name))


def _meta_provider(line: bytes, to: str) -> tuple[bytes, bool]:
    """A ``session_meta`` line with its ``model_provider`` set to ``to``, every
    other byte as it was; any other line as it is. A meta that names no
    provider (a subagent's segment) stays as it is (magpie ``setMetaProvider``)."""
    if b'"session_meta"' not in line[:1024]:
        return line, False
    try:
        record = json.loads(line)
    except ValueError:
        return line, False
    payload = record.get("payload") if isinstance(record, dict) and record.get("type") == "session_meta" else None
    was = payload.get("model_provider") if isinstance(payload, dict) else None
    if not isinstance(was, str) or was == to:
        return line, False
    for spacer in (b":", b": "):
        old = b'"model_provider"' + spacer + json.dumps(was).encode("utf-8")
        if line.count(old) == 1:
            return line.replace(old, b'"model_provider"' + spacer + json.dumps(to).encode("utf-8")), True
    return line, False


def _thread_files(home: Path, ids: list[str]) -> dict[str, list[Path]]:
    """Each thread's rollouts and their segments, plain and packed, in
    ``sessions/`` or ``archived_sessions/``."""
    files: dict[str, list[Path]] = {}
    for folder in ("sessions", "archived_sessions"):
        for root, _dirs, names in os.walk(home / folder):
            for name in names:
                if not name.startswith("rollout-"):
                    continue
                for thread_id in ids:
                    if thread_id in name:
                        files.setdefault(thread_id, []).append(Path(root) / name)
                        break
    return files


def _move_thread(home: Path, thread_id: str, paths: list[Path], to: str, now: float, *, force: bool) -> bool:
    """One thread's files and rows moved to ``to``; ``False`` when it was
    left: written to just now, or held by a Codex. ``force`` moves its rows
    whatever its files (the engine's own turn on it is next)."""
    from .codex_portable import Held, fit_line, rewrite, take_thread

    def retag(line: bytes, paged: bool) -> tuple[bytes, bool]:
        out, changed = _meta_provider(line, to)
        # a paginated rollout keeps places by byte: a longer id stays out,
        # and the row, where Codex reads such a thread's provider, moves it
        return fit_line(line, out, paged) if changed else (line, False)

    try:
        if any(now - path.stat().st_mtime < RECENT_SECONDS for path in paths):
            raise Held(thread_id)
        with take_thread(home, thread_id, create=True):
            for path in paths:
                rewrite(home, path, retag, locked=False)
    except (Held, OSError) as exc:
        if not force:
            _log.info("Codex thread %s left on its provider for now: %s", thread_id, exc)
            return False
    moved = False
    for db in state_dbs(home):
        try:
            with _connect(db, write=True) as connection:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
                if {"id", "model_provider"} <= columns:
                    cursor = connection.execute("UPDATE threads SET model_provider = ? WHERE id = ?", (to, thread_id))
                    moved = moved or bool(cursor.rowcount)
        except sqlite3.Error as exc:
            _log.warning("Codex thread %s not moved in %s: %s", thread_id, db.name, exc)
    return moved


def provider_in(home: Path) -> str:
    """The provider the Codex of ``home`` uses now, whose threads it lists:
    config.toml's ``model_provider``, its profile's when it picks one, else
    ``openai`` (magpie ``CodexProviderIn``)."""
    import tomllib
    try:
        doc = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        doc = {}
    profile = doc.get("profile")
    table = (doc.get("profiles") or {}).get(profile) if isinstance(profile, str) and profile else None
    if isinstance(table, dict) and isinstance(table.get("model_provider"), str) and table["model_provider"]:
        return table["model_provider"]
    provider = doc.get("model_provider")
    return provider if isinstance(provider, str) and provider else "openai"


_SAFE_ID = re.compile(r"^[0-9A-Za-z-]+$")


def locked_ids(home: Path) -> set[str]:
    """The threads of ``home`` a Codex holds open now, by lower-case id: those
    whose lock in ``thread-writer-locks`` is held, each tried under the home's
    coordination lock and let go at once; no lock file is made or taken away
    (magpie ``codexLockedIDs``)."""
    from openprogram.host._platform import locking
    locks = home / "thread-writer-locks"
    try:
        ids = [name[:-5] for name in os.listdir(locks) if name.endswith(".lock") and _SAFE_ID.match(name[:-5])]
    except OSError:
        return set()
    if not ids:
        return set()
    try:
        coordination = os.open(locks / ".coordination.lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return set()
    held = set()
    try:
        locking.whole_file_flock(coordination, locking.LOCK_EX)
        for thread_id in ids:
            try:
                fd = os.open(locks / f"{thread_id}.lock", os.O_RDWR)
            except OSError:
                continue
            try:
                locking.whole_file_flock(fd, locking.LOCK_EX | locking.LOCK_NB)
                locking.whole_file_flock(fd, locking.LOCK_UN)
            except OSError:
                held.add(thread_id.lower())
            finally:
                os.close(fd)
    finally:
        os.close(coordination)
    return held


def desktop_thread_ids(home: Path, provider: str) -> set[str]:
    """Use the desktop originator, or the legacy UI source when it was not recorded."""
    db = state_db(home)
    if db is None:
        return set()
    try:
        with _connect(db) as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(threads)")}
            origin = "COALESCE(originator, '')" if "originator" in columns else "''"
            rows = connection.execute(
                f"SELECT id, source, {origin} FROM threads WHERE model_provider = ?", (provider,)
            )
            return {thread_id for thread_id, source, client in rows
                    if client.casefold().replace("_", " ") in {"codex desktop", "chatgpt desktop"}
                    or (not client and source == "vscode")}
    except sqlite3.Error as exc:
        _log.info("Could not read Codex desktop threads from %s: %s", db, exc)
        return set()


def threads_by(home: Path, provider: str) -> tuple[dict[str, tuple[str, str]], bool]:
    """The threads ``home``'s state databases keep on ``provider``, each id
    with the client that started it (``originator``: "T3 Code" for T3
    Code's) and its model; ``False`` when a database couldn't be read or
    keeps no originator, so who started a thread is unknown (magpie
    ``CodexThreadsBy``)."""
    found: dict[str, tuple[str, str]] = {}
    ok = True
    for db in state_dbs(home):
        try:
            with _connect(db) as connection:
                rows = connection.execute(
                    "SELECT id, COALESCE(originator, ''), COALESCE(model, '') FROM threads WHERE model_provider = ?",
                    (provider,)).fetchall()
        except sqlite3.Error:
            ok = False
            continue
        for row in rows:
            if row[0] and _SAFE_ID.match(row[0]):
                found[row[0]] = (row[1], row[2])
    return found, ok


def busy_on(home: Path, provider: str, skip=None, now: Optional[float] = None) -> bool:
    """Whether a thread ``home`` keeps on ``provider`` was written to in the
    last :data:`RECENT_SECONDS` or is held open by a Codex: a move of the
    provider's threads left it, and has more to do once it is quiet and let
    go. The Codex app holds the lock of every thread it has loaded for as
    long as it keeps it. ``skip`` leaves out threads by id (T3 Code's);
    a database that can't be read says nothing (magpie ``CodexThreadsBusyOnBut``)."""
    now = time.time() if now is None else now
    locked = locked_ids(home)
    for db in state_dbs(home):
        try:
            with _connect(db) as connection:
                rows = connection.execute("SELECT id, rollout_path FROM threads WHERE model_provider = ?",
                                          (provider,)).fetchall()
        except sqlite3.Error:
            continue
        for thread_id, rollout in rows:
            if skip is not None and skip(thread_id):
                continue
            if thread_id and thread_id.lower() in locked:
                return True
            if rollout:
                try:
                    if now - os.stat(rollout).st_mtime < RECENT_SECONDS:
                        return True
                except OSError:
                    continue
    return False


def _relabel_head(path: Path, from_provider: str, to_provider: str) -> bool:
    """A plain rollout's ``session_meta`` provider written over in place, at
    one length, its time kept: safe under a Codex appending to it (magpie
    ``relabelHead``). Whether it names ``to_provider`` now."""
    if len(from_provider) != len(to_provider):
        return False
    stat = path.stat()
    with open(path, "r+b") as fh:
        line = fh.readline(1 << 20)
        if not line.endswith(b"\n"):
            return False
        try:
            record = json.loads(line)
        except ValueError:
            return False
        payload = record.get("payload") if isinstance(record, dict) and record.get("type") == "session_meta" else None
        was = payload.get("model_provider") if isinstance(payload, dict) else None
        if was == to_provider:
            return True
        if was != from_provider:
            return False
        out, changed = _meta_provider(line, to_provider)
        if not changed or len(out) != len(line):
            return False
        fh.seek(0)
        fh.write(out)
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    return True


def retag_loaded(home: Path, from_provider: str, to_provider: str, keep=None) -> list[str]:
    """Move the threads a Codex has open (their writer lock held, as the
    Codex app holds every chat it has loaded) from ``from_provider`` to
    ``to_provider``, which every other move leaves for later. Called as the
    Codex app's app-server is about to be ended for a change of provider:
    the one that starts in its place resumes each chat on its row's
    provider, and refuses one of another ("This chat uses openai, but your
    current provider is …"). A paginated thread moves by its row alone; a
    plain one goes in place when the two ids are one length, its row with
    it; a packed one or one of another length is left to the next move.
    ``keep`` leaves threads by id where they are (T3 Code's). The ids moved
    (magpie ``RetagLoadedCodexThreadsBut``)."""
    if from_provider == to_provider:
        return []
    locked = locked_ids(home)
    if not locked:
        return []
    moved: list[str] = []
    for db in state_dbs(home):
        try:
            with _connect(db, write=True) as connection:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(threads)")}
                if not {"id", "model_provider", "rollout_path"} <= columns:
                    continue
                mode = "COALESCE(history_mode, '')" if "history_mode" in columns else "''"
                rows = connection.execute(f"SELECT id, rollout_path, {mode} FROM threads WHERE model_provider = ?",
                                          (from_provider,)).fetchall()
                ids = []
                for thread_id, rollout, history in rows:
                    if not thread_id or not _SAFE_ID.match(thread_id) or thread_id.lower() not in locked:
                        continue
                    if keep is not None and keep(thread_id):
                        continue
                    if history == "paginated":
                        ids.append(thread_id)
                        continue
                    path = Path(rollout or "")
                    if not path.is_absolute() or path.name.endswith(".zst") or thread_id not in path.name \
                            or not path.is_file() or path.is_symlink():
                        continue
                    try:
                        if _relabel_head(path, from_provider, to_provider):
                            ids.append(thread_id)
                    except OSError as exc:
                        _log.info("Codex thread %s not moved as it is open: %s", thread_id, exc)
                for thread_id in ids:
                    cursor = connection.execute(
                        "UPDATE threads SET model_provider = ? WHERE id = ? AND model_provider = ?",
                        (to_provider, thread_id, from_provider))
                    if cursor.rowcount:
                        moved.append(thread_id)
        except sqlite3.Error as exc:
            _log.info("Codex's open threads not moved in %s: %s", db.name, exc)
    return moved


def move_provider(home: Path, to_provider: str, *, from_provider: Optional[str] = None,
                  thread_ids: Optional[Iterable[str]] = None, force: Optional[bool] = None) -> int:
    """Save threads on ``to_provider``: those named, or every conversation on
    ``from_provider``. Each thread's rollouts and rows move together, a
    thread written to in the last :data:`RECENT_SECONDS` or held by a running
    Codex left as it is (magpie ``MoveCodexThreads``); threads named moving
    by their rows whatever their files, unless ``force`` is False (magpie
    ``MoveCodexThreadIDs``). How many moved."""
    db = state_db(home)
    if db is None:
        return 0
    where, args = ["model_provider != ?"], [to_provider]
    if from_provider is not None:
        where.append("model_provider = ?")
        args.append(from_provider)
    named = thread_ids is not None
    if named:
        ids = list(thread_ids)
        if not ids:
            return 0
        where.append(f"id IN ({','.join('?' for _ in ids)})")
        args += ids
    else:
        where.append(f"source IN ({','.join('?' for _ in INTERACTIVE_SOURCES)})")
        args += list(INTERACTIVE_SOURCES)
    try:
        with _connect(db) as connection:
            rows = [row["id"] for row in connection.execute(
                f"SELECT id FROM threads WHERE {' AND '.join(where)}", args)]
    except sqlite3.Error as exc:
        _log.warning("Codex threads not moved to %s: %s", to_provider, exc)
        return 0
    files = _thread_files(home, rows)
    now = time.time()
    force = named if force is None else force
    return sum(_move_thread(home, thread_id, files.get(thread_id, []), to_provider, now, force=force)
               for thread_id in rows)
