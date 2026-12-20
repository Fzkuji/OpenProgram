"""Find importable transcripts and import them as OpenProgram sessions.

``list_candidates`` reports every Claude Code / Codex transcript on this
machine with its import state; ``import_transcripts`` brings a chosen set
in. Re-running an import is safe: an unchanged source is skipped, a
source that only grew gets its new turns appended to the same session,
and one that was rewound (or whose imported session was continued here)
becomes a new session, so nothing already in OpenProgram is rewritten.

A conversation joins the project of its working directory: the
registered project whose folder holds it, or a new project for that
folder, as opening the folder here would make. Only a conversation
held in the home folder, or in a folder that no longer exists, lands in
the default project; ``imported_from.cwd`` keeps the original directory
either way. An earlier import that landed in the default project before
its folder had a project moves there when it is imported again.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from . import claude_code, codex
from .ledger import load_scans, locked, save_scans, session_id_for
from .model import AGENT_LABELS, AGENTS, CLAUDE_CODE, CODEX, Candidate, ExternalSession
from .sanitize import remove_secret_values, remove_secrets
from .writer import node_prefix, reply_id, write_turns

_log = logging.getLogger(__name__)

# Receipt lines send_message and external-harness deliveries put before a
# delivered message (interfaces/server/transcript/legacy.py parses them).
_DELIVERY_RECEIPT_PREFIXES = (
    "[task from ",
    "[message from ",
    "[steer from ",
    "[From OpenProgram session ",
)


def _homes(homes: Optional[dict[str, Path]]) -> dict[str, Any]:
    """Where each agent keeps its transcripts: Claude Code's every config folder
    (``claude_code.default_homes``) unless one is given, Codex's one home."""
    homes = homes or {}
    return {
        CLAUDE_CODE: [Path(homes[CLAUDE_CODE])] if homes.get(CLAUDE_CODE) else claude_code.default_homes(),
        CODEX: Path(homes.get(CODEX) or codex.default_home()),
    }


def _summaries(agent: str, home: Any, ledger_root: Optional[Path] = None) -> list[Candidate]:
    if agent == CLAUDE_CODE:
        # Claude Code titles can sit anywhere in a transcript; resume each
        # file's scan where the last listing stopped instead of rereading it.
        # A session id in two config folders is one session, its newest file.
        cached = load_scans(ledger_root)
        scans = {}
        found = []
        for path in sorted(claude_code.transcripts(home).values()):
            scans[str(path)] = cached.get(str(path)) or {}
            found.append(claude_code.summarize(path, scans[str(path)]))
        for scan in scans.values():
            # The cache keeps a first message and titles: hold them without
            # credentials, like everything else an import stores.
            if isinstance(scan.get("first_user"), str):
                scan["first_user"] = remove_secret_values(scan["first_user"])
            if isinstance(scan.get("titles"), dict):
                scan["titles"] = remove_secret_values(scan["titles"])
        save_scans(scans, ledger_root)
    else:
        titles = codex.thread_titles(home)
        found = (codex.summarize(p, titles) for p in codex.discover(home))
    rows = [c for c in found if c is not None]
    for c in rows:
        c.title = remove_secret_values(c.title)
    return rows


def _parse(candidate: Candidate, home: Any) -> ExternalSession:
    if candidate.agent == CLAUDE_CODE:
        session = claude_code.parse(candidate.path)
    else:
        session = codex.parse(candidate.path, codex.thread_titles(home))
    return remove_secrets(session)


def _changed(candidate: Candidate, entry: dict[str, Any]) -> bool:
    """Whether a message was added since the import.

    Compared on the last message's time, not the file's size or mtime:
    a running agent keeps appending bookkeeping records to a transcript
    whose conversation has not moved.
    """
    seen = entry.get("last_message_at")
    return seen is None or candidate.updated_at > float(seen) + 0.5


def _engine_owners(store) -> dict[tuple[str, str], str]:
    """(Agent, its session id) → the conversation here an engine ran that session in.

    Such a transcript is that conversation already: the sync follows it, and
    imported by hand it would be the same conversation a second time.
    """
    from . import app_sync, codex_sync
    owners: dict[tuple[str, str], str] = {}
    try:
        for thread, session_id in app_sync._engine_threads(store, CLAUDE_CODE).items():
            owners[(CLAUDE_CODE, thread)] = session_id
        for thread, session_id in codex_sync._sessions_by_thread(store).items():
            owners[(CODEX, thread)] = session_id
    except Exception:  # noqa: BLE001 - listed as the ledger alone knows them
        _log.debug("engine threads not read", exc_info=True)
    return owners


def _entry(ledger, owners: dict[tuple[str, str], str], candidate: Candidate) -> Optional[dict[str, Any]]:
    """The ledger's entry for ``candidate``; for a session an engine ran here that the
    ledger does not know yet, an entry naming its conversation."""
    entry = ledger.get(candidate.agent, candidate.source_id)
    owner = owners.get((candidate.agent, candidate.source_id))
    if owner and not (entry and entry.get("session_id")):
        return {**(entry or {}), "engine": True, "session_id": owner}
    return entry


def _state(candidate: Candidate, entry: Optional[dict[str, Any]], store) -> str:
    if entry and entry.get("engine"):
        # An engine's session here: in its conversation already, kept up by the sync. One
        # with no conversation is a fork's copy of turns that are here.
        if not entry.get("session_id"):
            return "empty"
        return "imported" if store.get_session(entry["session_id"]) is not None else "new"
    if entry and entry.get("empty"):
        return "new" if _changed(candidate, entry) else "empty"
    if not entry or store.get_session(entry.get("session_id") or "") is None:
        return "new"
    return "updated" if _changed(candidate, entry) else "imported"


def list_candidates(
    agents: Iterable[str] = AGENTS,
    *,
    since: Optional[float] = None,
    homes: Optional[dict[str, Path]] = None,
    store=None,
    ledger_root: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """Every transcript found, newest first, with ``state`` and ``session_id``.

    ``state`` is ``new`` (never imported, or its session was deleted),
    ``imported`` (up to date), ``updated`` (the source changed since) or
    ``empty`` (nothing was ever answered in it; skipped until it changes).
    """
    store = store or _default_store()
    roots = _homes(homes)
    from .ledger import Ledger
    ledger = Ledger(ledger_root).load()
    owners = _engine_owners(store)
    rows = []
    for agent in agents:
        for candidate in _summaries(agent, roots[agent], ledger_root):
            if since is not None and candidate.updated_at < since:
                continue
            entry = _entry(ledger, owners, candidate)
            row = candidate.to_dict()
            row["agent_label"] = AGENT_LABELS[agent]
            row["state"] = _state(candidate, entry, store)
            row["session_id"] = entry.get("session_id") if row["state"] in ("imported", "updated") else None
            rows.append(row)
    rows.sort(key=lambda r: r["updated_at"], reverse=True)
    return rows


def _project_for(cwd: Optional[str]) -> Optional[str]:
    """The project of ``cwd``: the registered one whose folder is, or encloses, it, else a new one.

    ``None`` (the default project) for the home folder, a folder that is
    gone, or when the registry cannot be read."""
    if not cwd:
        return None
    try:
        from openprogram.state.store.project.project_store import list_projects, resolve_project
        target = Path(cwd).expanduser().resolve()
        best, depth = None, -1
        for project in list_projects():
            if project.is_default or not project.path:
                continue
            root = Path(project.path).expanduser().resolve()
            if (target == root or root in target.parents) and len(root.parts) > depth:
                best, depth = project.id, len(root.parts)
        if best or not target.is_dir() or target == Path.home().resolve():
            return best
        return resolve_project(target).id
    except Exception:  # noqa: BLE001 — placement falls back to the default project
        _log.warning("project lookup failed for %s", cwd, exc_info=True)
        return None


def _place(store, session_id: str, cwd: Optional[str]) -> bool:
    """Move an earlier import out of the default project into its folder's project.

    A conversation the user put in a project, or one with a turn running,
    stays where it is. Whether it moved."""
    from openprogram.state.facts.execution import turn_running
    from openprogram.state.store.project import project_store as _projects
    from openprogram.state.store.project.relocate_node import record_move
    current = _projects.project_for_session(session_id)
    if (current is not None and not current.is_default) or turn_running(session_id):
        return False
    project_id = _project_for(cwd)
    target = _projects.get_project(project_id) if project_id else None
    if target is None or not store.move_session(session_id, project_id).get("moved"):
        return False
    record_move(store, session_id, old_project_id=current.id if current else "", new_project_id=project_id,
                old_name=current.name if current else "", new_name=target.name)
    return True


def _default_agent_id() -> str:
    try:
        from openprogram.state.facts.execution import agent_registry
        spec = agent_registry().get_default()
        if spec is not None:
            return spec.id
    except Exception:  # noqa: BLE001
        _log.debug("default Agent unavailable; importing as main", exc_info=True)
    return "main"


def _default_store():
    from openprogram.state.store.current import current_store
    return current_store()


def _is_deleted(store, session_id: str) -> bool:
    root = getattr(store, "root_path", None)
    if root is None:
        return False
    try:
        from openprogram.state.store.session.files.placement import is_deleted
        return is_deleted(Path(root), session_id)
    except Exception:  # noqa: BLE001 - not known to be deleted
        return False


def _create(store, session: ExternalSession, agent_id: str, after: Optional[str] = None) -> str:
    """Make the session ``session`` is imported into; ``after`` is the one it went to before.

    Its id is made from the source (``ledger.session_id_for``): an import ended
    before it recorded the session makes the same one again. One deleted here
    is brought back as a new session, as an import asked for by hand does."""
    session_id = session_id_for(session.agent, session.source_id, after)
    for _ in range(64):
        if not _is_deleted(store, session_id):
            break
        session_id = session_id_for(session.agent, session.source_id, session_id)
    fields: dict[str, Any] = {
        "imported_from": {
            "agent": session.agent,
            "source_id": session.source_id,
            "path": str(session.path),
            "cwd": session.cwd,
            "imported_at": time.time(),
            # Written as typed, with its pictures: a sync has nothing to repair in it.
            "unwrapped": True, "pictured": True, "cleaned": True,
        },
    }
    project_id = _project_for(session.cwd)
    if project_id:
        fields["project_id"] = project_id
    store.create_session(
        session_id, agent_id,
        title=session.title or AGENT_LABELS[session.agent],
        source="import",
        created_at=session.started_at or time.time(),
        **fields,
    )
    return session_id


@dataclass
class _Plan:
    """What importing one source does now, decided before anything is written."""
    status: str  # created | appended | unchanged | empty
    session: Optional[ExternalSession] = None
    session_id: Optional[str] = None
    start: int = 0
    predecessor: str = "ROOT"


def _is_cross_session_turn_node(msg: dict[str, Any]) -> bool:
    """True when ``msg`` was written by an agent, a job, a merge, or a
    cross-session delivery rather than typed by a person in this session."""
    if msg.get("origin") in ("agent_delivery", "agent"):
        return True
    if msg.get("source") in ("agent_spawn", "agent_delivery", "job_followup", "merge_turn"):
        return True
    if msg.get("spawned_from_session"):
        return True
    if str(msg.get("id") or "").startswith("j_"):
        return True
    content = msg.get("content")
    if isinstance(content, str) and content.startswith(_DELIVERY_RECEIPT_PREFIXES):
        return True
    return False


def _extended_by_cross_session_turns(
    store,
    session_id: str,
    last_node_id: Optional[str],
    head: Optional[str],
    session_row: dict[str, Any],
) -> bool:
    """True when ``last_node_id`` is an ancestor of ``head`` and every subsequent
    turn on ``head`` came from cross-session / agent / harness execution rather
    than an unlinked manual human continuation."""
    if not last_node_id or not head or last_node_id == head:
        return False
    if not callable(getattr(store, "get_branch", None)):
        return False
    try:
        branch = store.get_branch(session_id, head) or []
    except Exception:  # noqa: BLE001
        return False
    anchor_idx = next((i for i, m in enumerate(branch) if m.get("id") == last_node_id), -1)
    if anchor_idx < 0:
        return False
    if session_row.get("harness_threads"):
        return True
    subsequent_users = [
        m for m in branch[anchor_idx + 1:]
        if isinstance(m, dict) and m.get("role") == "user"
    ]
    return bool(subsequent_users) and all(_is_cross_session_turn_node(m) for m in subsequent_users)


def _plan(store, candidate: Candidate, home: Any, entry: Optional[dict[str, Any]]) -> _Plan:
    state = _state(candidate, entry, store)
    if state == "imported":
        return _Plan("unchanged", session_id=entry["session_id"])
    if state == "empty":
        return _Plan("empty")

    session = _parse(candidate, home)
    if not any(t.blocks for t in session.turns):
        return _Plan("empty", session=session)

    session_row = store.get_session(entry.get("session_id") or "") if entry else None
    if entry and session_row:
        done = int(entry.get("turns") or 0)
        same_prefix = (0 < done <= len(session.turns)
                       and session.turns[done - 1].fingerprint() == entry.get("last_fingerprint"))
        head = session_row.get("head_id")
        if same_prefix and head == entry.get("last_node_id"):
            if done == len(session.turns) and session.turns[-1].digest() == entry.get("last_digest"):
                return _Plan("unchanged", session, entry["session_id"], start=done)
            # Rewrite the last imported turn as well: it may still have
            # been running in the other agent when it was imported.
            prefix = node_prefix(session.agent, session.source_id)
            return _Plan("appended", session, entry["session_id"], start=done - 1,
                         predecessor=reply_id(prefix, done - 2) if done >= 2 else "ROOT")
        if same_prefix and _extended_by_cross_session_turns(
            store, entry["session_id"], entry.get("last_node_id"), head, session_row
        ):
            if done == len(session.turns):
                return _Plan("unchanged", session, entry["session_id"], start=done, predecessor=head)
            return _Plan("appended", session, entry["session_id"], start=done, predecessor=head)
    return _Plan("created", session)


def _result(candidate: Candidate) -> dict[str, Any]:
    return {
        "agent": candidate.agent, "source_id": candidate.source_id,
        "path": str(candidate.path), "title": candidate.title,
        "session_id": None, "turns_added": 0,
    }


def _turns_added(plan: _Plan, entry: Optional[dict[str, Any]]) -> int:
    if plan.session is None or plan.status == "empty":
        return 0
    done_before = 0 if plan.status == "created" else int((entry or {}).get("turns") or 0)
    return len(plan.session.turns) - done_before


def _import_one(store, candidate: Candidate, home: Any, ledger, agent_id: str,
                owners: Optional[dict[tuple[str, str], str]] = None) -> dict[str, Any]:
    result = _result(candidate)
    entry = _entry(ledger, owners or {}, candidate)
    plan = _plan(store, candidate, home, entry)
    session = plan.session
    if session is None and plan.status == "unchanged":
        return {**result, "status": "unchanged", "session_id": plan.session_id,
                "moved": _place(store, plan.session_id, candidate.cwd)}
    if session is not None:
        result["title"] = session.title or candidate.title
    if plan.status == "empty":
        if session is not None and not (entry and entry.get("session_id")):
            ledger.put(candidate.agent, candidate.source_id, {
                "empty": True, "path": str(candidate.path),
                "last_message_at": candidate.updated_at,
            })
        return {**result, "status": "empty"}

    status, session_id, moved = plan.status, plan.session_id, False
    if session_id is None:
        session_id = _create(store, session, agent_id, (entry or {}).get("session_id"))
    else:
        moved = _place(store, session_id, session.cwd)
    last = (entry or {}).get("last_node_id")
    if status != "unchanged":
        last = write_turns(store, session_id, session, start=plan.start,
                           predecessor=plan.predecessor) or last
        if last:
            store.set_head(session_id, last)
        store.update_session(session_id, updated_at=session.updated_at or time.time())

    # What the sync keeps about a conversation it follows (its engine link, where its
    # file was read to) stays with the entry when the same conversation is written again.
    kept = {} if status == "created" else {
        k: v for k, v in (entry or {}).items() if k not in ("empty", "deleted")}
    ledger.put(candidate.agent, candidate.source_id, {
        **kept,
        "session_id": session_id,
        "path": str(candidate.path),
        "turns": len(session.turns),
        "last_fingerprint": session.turns[-1].fingerprint(),
        "last_digest": session.turns[-1].digest(),
        "last_node_id": last,
        "last_message_at": candidate.updated_at,
        "imported_at": time.time(),
    })
    return {**result, "status": status, "session_id": session_id, "moved": moved,
            "turns_added": _turns_added(plan, entry)}


def _selected(agents, roots, ledger_root, paths, since) -> Iterable[Candidate]:
    wanted = {str(Path(p).expanduser().resolve()) for p in paths} if paths else None
    for agent in agents:
        for candidate in _summaries(agent, roots[agent], ledger_root):
            if wanted is not None and str(candidate.path.resolve()) not in wanted:
                continue
            if since is not None and candidate.updated_at < since:
                continue
            yield candidate


def plan_imports(
    agents: Iterable[str] = AGENTS,
    *,
    paths: Optional[Iterable[str]] = None,
    since: Optional[float] = None,
    homes: Optional[dict[str, Path]] = None,
    store=None,
    ledger_root: Optional[Path] = None,
) -> list[dict[str, Any]]:
    """What :func:`import_transcripts` with the same arguments would do; writes nothing.

    One row per source, shaped like an import's, with the ``status`` that
    import would report: ``created`` (including a rewound source, or one
    whose session was continued here), ``appended``, ``unchanged`` or
    ``empty``. Each source that changed is parsed to decide.
    """
    from .ledger import Ledger
    store = store or _default_store()
    roots = _homes(homes)
    ledger = Ledger(ledger_root).load()
    owners = _engine_owners(store)
    rows: list[dict[str, Any]] = []
    for candidate in _selected(agents, roots, ledger_root, paths, since):
        entry = _entry(ledger, owners, candidate)
        result = _result(candidate)
        try:
            plan = _plan(store, candidate, roots[candidate.agent], entry)
        except Exception as exc:  # noqa: BLE001 — one bad transcript must not stop the rest
            rows.append({**result, "status": "failed", "error": str(exc)})
            continue
        if plan.session is not None:
            result["title"] = plan.session.title or candidate.title
        rows.append({**result, "status": plan.status, "session_id": plan.session_id,
                     "turns_added": _turns_added(plan, entry)})
    return rows


def import_transcripts(
    agents: Iterable[str] = AGENTS,
    *,
    paths: Optional[Iterable[str]] = None,
    since: Optional[float] = None,
    homes: Optional[dict[str, Path]] = None,
    store=None,
    ledger_root: Optional[Path] = None,
    agent_id: Optional[str] = None,
) -> list[dict[str, Any]]:
    """Import transcripts; one result row per source.

    ``paths`` limits the run to those transcript files; otherwise every
    transcript of ``agents`` (newer than ``since``) is imported. Each
    row's ``status`` is ``created``, ``appended``, ``unchanged``,
    ``empty`` (no reply to import) or ``failed`` (with ``error``);
    ``moved`` says an earlier import moved into its folder's project.
    """
    store = store or _default_store()
    roots = _homes(homes)
    agent_id = agent_id or _default_agent_id()
    results: list[dict[str, Any]] = []
    owners = _engine_owners(store)
    with locked(ledger_root) as ledger:
        for candidate in _selected(agents, roots, ledger_root, paths, since):
            try:
                results.append(_import_one(store, candidate, roots[candidate.agent], ledger, agent_id, owners))
            except Exception as exc:  # noqa: BLE001 — one bad transcript must not stop the rest
                _log.warning("import of %s failed", candidate.path, exc_info=True)
                results.append({**_result(candidate), "status": "failed", "error": str(exc)})
    return results
