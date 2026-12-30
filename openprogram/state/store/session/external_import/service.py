"""Find importable transcripts and import them as OpenProgram sessions.

``list_candidates`` reports every Claude Code / Codex transcript on this
machine with its import state; ``import_transcripts`` brings a chosen set
in. Re-running an import is safe: an unchanged source is skipped, a
source that only grew gets its new turns appended to the same session,
and one that was rewound (or whose imported session was continued here)
becomes a new session, which is the one that follows it from then on. How a
source is written, and what is known of it, is the same as for the sync
(``bring``, ``followed``).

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
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from openprogram.state.store.record.old_form import StillOld

from . import bring, claude_code, codex
from .followed import SPACE, Followed, key as source_key, new_id
from .model import AGENT_LABELS, AGENTS, CLAUDE_CODE, CODEX, Candidate, ExternalSession
from .reading import Reading, Unread, Wanted, decode_news, encode_news, entry_state
from .sanitize import remove_secret_values
from .scans import load_scans, save_scans
from .shown import News, everything, since

_log = logging.getLogger(__name__)

#: One agent's transcripts, as :func:`summaries` answers.
ReadSummaries = Callable[[str], list[dict[str, Any]]]
#: One transcript, by its agent, path and entry (``followed``), as :func:`transcript` answers.
ReadTranscript = Callable[[str, str, dict[str, Any]], dict[str, Any]]
#: How often a source that another process writes meanwhile is read again.
_TRIES = 5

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


def summaries(agent: str, *, starting: Optional[Callable[[Any], bool]] = None) -> list[dict[str, Any]]:
    """Every transcript of ``agent`` on this computer, without its import state.

    What the Worker has read outside its own process (``operations/utility_host``):
    it opens thousands of files, while the state needs only the catalog. ``starting(path)`` is asked before a file is read; False leaves it out.
    ``starting(None)`` says that the last one has been read."""
    return [c.to_dict() for c in _summaries(agent, _homes(None)[agent], starting=starting)]


def transcript(agent: str, path: str, entry: Optional[dict[str, Any]] = None, *,
               starting: Optional[Callable[[Any], bool]] = None) -> dict[str, Any]:
    """What the transcript at ``path`` has beside ``entry``, its secrets removed (``reading.encode_news``),
    or why it could not be read: ``{"error": …}``. Asked for and read elsewhere as :func:`summaries` is."""
    if starting is not None and not starting(path):
        return {"error": "it ended the process that read it twice"}
    try:
        return {"news": encode_news(_read(agent, Path(path), _homes(None)[agent], entry or {}))}
    except Exception as exc:  # noqa: BLE001 - reported with the conversation it belongs to
        return {"error": remove_secret_values(str(exc))}


def _candidates(agent: str, home: Any, read_summaries: Optional[ReadSummaries]) -> list[Candidate]:
    if read_summaries is None:
        return _summaries(agent, home)
    return [Candidate(**{**row, "path": Path(row["path"])}) for row in read_summaries(agent)]


def _summaries(agent: str, home: Any, *, starting: Optional[Callable[[Any], bool]] = None) -> list[Candidate]:
    def wanted(path: Path) -> bool:
        return starting is None or starting(path)

    if agent == CLAUDE_CODE:
        # Claude Code titles can sit anywhere in a transcript; resume each
        # file's scan where the last listing stopped instead of rereading it.
        # A session id in two config folders is one session, its newest file.
        cached = load_scans()
        scans = {}
        found = []
        for path in filter(wanted, sorted(claude_code.transcripts(home).values())):
            scans[str(path)] = cached.get(str(path)) or {}
            found.append(claude_code.summarize(path, scans[str(path)]))
        for scan in scans.values():
            # The cache keeps a first message and titles: hold them without
            # credentials, like everything else an import stores.
            if isinstance(scan.get("first_user"), str):
                scan["first_user"] = remove_secret_values(scan["first_user"])
            if isinstance(scan.get("titles"), dict):
                scan["titles"] = remove_secret_values(scan["titles"])
        save_scans(scans)
    else:
        titles = codex.thread_titles(home)
        # Paginated Codex threads can span multiple rollout segment files with the same source_id:
        # keep the newest rollout file per thread id, matching Claude Code's deduplication.
        latest: dict[str, Candidate] = {}
        for candidate in (codex.summarize(p, titles) for p in filter(wanted, codex.discover(home))):
            if candidate is None:
                continue
            prev = latest.get(candidate.source_id)
            if prev is None or candidate.updated_at >= prev.updated_at:
                latest[candidate.source_id] = candidate
        found = latest.values()
    rows = [c for c in found if c is not None]
    if starting is not None:
        starting(None)
    for c in rows:
        c.title = remove_secret_values(c.title)
    return rows


def _read(agent: str, path: Path, home: Any, entry: dict[str, Any]) -> News:
    if agent == CLAUDE_CODE:
        session: ExternalSession = claude_code.parse(path)
    else:
        session = codex.parse(path, codex.thread_titles(home))
    return since(session, entry) or everything(session)


def _changed(candidate: Candidate, entry: dict[str, Any]) -> bool:
    """Whether a message was added since the import.

    Compared on the last message's time, not the file's size or mtime:
    a running agent keeps appending bookkeeping records to a transcript
    whose conversation has not moved.
    """
    seen = entry.get("last_message_at")
    return seen is None or candidate.updated_at > float(seen) + 0.5


def _state(candidate: Candidate, entry: dict[str, Any], store) -> str:
    # Some ACP agents do not say when a session was last active: only reading it tells whether it went on.
    same = "" if candidate.updated_at else "unchecked"
    if entry.get("empty"):
        return "new" if _changed(candidate, entry) else same or "empty"
    if entry.get("deleted") or store.get_session(entry.get("session_id") or "") is None:
        return "new"
    if entry.get("engine"):
        return "imported"       # a session an engine ran here: in its conversation already, kept up by the sync
    return "updated" if _changed(candidate, entry) else same or "imported"


def list_candidates(
    agents: Iterable[str] = AGENTS,
    *,
    since: Optional[float] = None,
    homes: Optional[dict[str, Path]] = None,
    store=None,
    read_summaries: Optional[ReadSummaries] = None,
) -> list[dict[str, Any]]:
    """Every transcript found, newest first, with ``state`` and ``session_id``.

    ``state`` is ``new`` (never imported, or its session was deleted),
    ``imported`` (up to date), ``updated`` (the source changed since) or
    ``empty`` (nothing was ever answered in it; skipped until it changes).
    ``read_summaries`` reads the transcripts elsewhere (:func:`summaries`).
    """
    store = store or _default_store()
    # Whoever reads the transcripts elsewhere finds the homes there too.
    roots = _homes(homes) if read_summaries is None else dict.fromkeys(AGENTS)
    candidates = list(_selected(agents, roots, None, since, read_summaries))
    # Read after the transcripts, which can take a while: the state is of now.
    followed = Followed(store)
    known = {agent: followed.all(agent) for agent in {candidate.agent for candidate in candidates}}
    rows = []
    for candidate in candidates:
        entry = known[candidate.agent].get(candidate.source_id) or {}
        row = candidate.to_dict()
        row["agent_label"] = AGENT_LABELS[candidate.agent]
        row["state"] = _state(candidate, entry, store)
        row["session_id"] = entry.get("session_id") if row["state"] in ("imported", "updated") else None
        rows.append(row)
    rows.sort(key=lambda r: r["updated_at"], reverse=True)
    return rows


def with_state(candidates: Iterable[Candidate], label: str, *, store=None) -> list[dict[str, Any]]:
    """Conversations an agent named itself (over ACP), newest first, as :func:`list_candidates` answers.

    One more ``state`` is ``unchecked``: looked at before, and the agent gives
    no time by which to see whether it went on. An import reads it.
    """
    store = store or _default_store()
    followed = Followed(store)
    known: dict[str, dict[str, dict[str, Any]]] = {}
    rows = []
    for candidate in candidates:
        if candidate.agent not in known:
            known[candidate.agent] = followed.all(candidate.agent)
        entry = known[candidate.agent].get(candidate.source_id) or {}
        state = _state(candidate, entry, store)
        rows.append({**candidate.to_dict(), "title": remove_secret_values(candidate.title), "agent_label": label,
                     "state": state,
                     "session_id": entry.get("session_id") if state in ("imported", "updated", "unchecked") else None})
    return sorted(rows, key=lambda row: row["updated_at"], reverse=True)


def import_given(candidates: Iterable[Candidate], read: Callable[[Candidate], ExternalSession], *, store=None,
                 agent_id: Optional[str] = None) -> list[dict[str, Any]]:
    """Import conversations an agent named itself, each as ``read`` gives it whole; rows as
    :func:`import_transcripts` answers."""
    store = store or _default_store()
    agent_id = agent_id or _default_agent_id()
    results = []
    for candidate in candidates:
        try:
            sessions: list[ExternalSession] = []

            def news(entry: dict[str, Any], candidate: Candidate = candidate, sessions=sessions) -> News:
                if not sessions:
                    sessions.append(read(candidate))
                return since(sessions[0], entry) or everything(sessions[0])

            results.append(_import_one(store, candidate, agent_id, news))
        except Wanted:
            results.append({**_result(candidate), "status": "failed", "error": "another process is writing it"})
        except Exception as exc:  # noqa: BLE001 - one that cannot be read must not stop the rest
            _log.warning("import of %s %s failed", candidate.agent, candidate.source_id, exc_info=True)
            results.append({**_result(candidate), "status": "failed", "error": remove_secret_values(str(exc))})
    return results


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


def _item(store, candidate: Candidate, entry: dict[str, Any]) -> bring.Item:
    """``candidate`` as ``bring`` writes it. An import by hand does not put a conversation on the agent's
    engine; one the sync put there stays on it."""
    item = bring.Item(candidate.agent, candidate.source_id, candidate.title, candidate.cwd, candidate.updated_at,
                      log=candidate.path, path=str(candidate.path))
    row = store.get_session_meta(entry["session_id"]) if entry.get("session_id") else None
    item.engine = bool(row and bring.thread_records(row, item.id, item.provider))
    return item


def _status(store, news: News, entry: dict[str, Any]) -> str:
    """What importing ``news`` does: ``created``, ``appended``, ``unchanged`` or ``empty``."""
    if not any(turn.answered for turn in news.turns):
        return "empty"
    row = store.get_session(entry.get("session_id") or "") if not entry.get("deleted") else None
    done = int(entry.get("turns") or 0)
    if row is None or not 0 < done <= news.first + len(news.turns):
        return "created"
    if news.whole and "turn" in entry and news.turns[done - 1].fingerprint != entry["turn"]:
        return "created"        # it was rewound
    head, last = row.get("head_id"), entry.get("last_node_id")
    if head != last and not _extended_by_cross_session_turns(store, entry["session_id"], last, head, row):
        return "created"        # it went on here
    first = news.turns[0]
    return "unchanged" if not news.whole and len(news.turns) == 1 and first.skip and not (first.blocks or first.late) \
        else "appended"


def _result(candidate: Candidate) -> dict[str, Any]:
    return {
        "agent": candidate.agent, "source_id": candidate.source_id,
        "path": str(candidate.path), "title": candidate.title,
        "session_id": None, "turns_added": 0,
    }


def _import_one(store, candidate: Candidate, agent_id: str, read: Callable[[dict[str, Any]], News]) -> dict[str, Any]:
    """Import ``candidate``, of whose transcript ``read(entry)`` gives what is new. Raises ``Wanted`` when
    another process wrote the source meanwhile."""
    result, followed = _result(candidate), Followed(store)
    entry = followed.entry(candidate.agent, candidate.source_id)
    state = _state(candidate, entry, store)
    if state == "empty":
        return {**result, "status": "empty"}
    if state == "imported":
        return {**result, "status": "unchanged", "session_id": entry["session_id"],
                "moved": _place(store, entry["session_id"], candidate.cwd)}
    if state == "unchecked":
        state = "new" if entry.get("empty") else "updated"
    item = _item(store, candidate, entry)
    reading = Reading(item.stamp(), 0, entry_state(entry))
    if item.provider:
        reading.since = bring.engine_turns.started((item.provider, item.id))
    news = read(entry)
    news.title = news.title or candidate.title
    result["title"] = news.title
    status = _status(store, news, entry)
    if status == "empty":
        if state == "new":
            followed.leave_out(candidate.agent, candidate.source_id,
                               {"path": str(candidate.path), "last_message_at": candidate.updated_at})
        return {**result, "status": "empty"}
    if status == "created":
        return {**result, "status": status, **_create(store, item, news if news.whole else read({}), reading, agent_id,
                                                      entry if state == "updated" else {}, entry.get("session_id"))}
    moved = _place(store, entry["session_id"], news.cwd)
    bringing = bring.append(store, item, news, entry, reading)
    return {**result, "status": status, "session_id": entry["session_id"], "moved": moved, "turns_added": bringing.added}


def _create(store, item: bring.Item, news: News, reading: Reading, agent_id: str, replaced: dict[str, Any],
            before: Optional[str]) -> dict[str, Any]:
    """Make the conversation a source is imported into. ``replaced`` is the entry of one that is here and
    followed the source until now, ``before`` the id of the one it went to before."""
    session_id = new_id(store, item.agent, item.id, before)
    item.engine = False
    bringing = bring.create(store, item, news, reading, session_id, agent_id, source="import",
                            project=(_project_for(news.cwd), False))
    if replaced:
        # Written after the new one names it, so that a stop in between leaves a source that is followed twice, not by none.
        pair = store._open(replaced["session_id"])
        if pair is not None:
            with store._head_file_lock(pair[0]), pair[0].writing() as w:
                w.put(SPACE, source_key(item.agent, item.id), None)
        followed = store._open(session_id)
        store.catalog.update(followed[0].record)
    return {"session_id": session_id, "moved": False, "turns_added": bringing.added}


def _selected(agents, roots, paths, since,
              read_summaries: Optional[ReadSummaries] = None) -> Iterable[Candidate]:
    wanted = {str(Path(p).expanduser().resolve()) for p in paths} if paths else None
    for agent in agents:
        for candidate in _candidates(agent, roots[agent], read_summaries):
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
) -> list[dict[str, Any]]:
    """What :func:`import_transcripts` with the same arguments would do; writes nothing.

    One row per source, shaped like an import's, with the ``status`` that
    import would report: ``created`` (including a rewound source, or one
    whose session was continued here), ``appended``, ``unchanged`` or
    ``empty``. Each source that changed is parsed to decide.
    """
    store = store or _default_store()
    roots = _homes(homes)
    followed = Followed(store)
    rows: list[dict[str, Any]] = []
    for candidate in _selected(agents, roots, paths, since):
        result = _result(candidate)
        try:
            entry = followed.entry(candidate.agent, candidate.source_id)
        except StillOld as waits:
            rows.append({**result, "status": "failed", "error": str(waits)})
            continue
        state = _state(candidate, entry, store)
        if state in ("imported", "empty"):
            rows.append({**result, "status": "unchanged" if state == "imported" else "empty",
                         "session_id": entry.get("session_id")})
            continue
        try:
            news = _read(candidate.agent, candidate.path, roots[candidate.agent], entry)
            status = _status(store, news, entry)
        except Exception as exc:  # noqa: BLE001 — one bad transcript must not stop the rest
            rows.append({**result, "status": "failed", "error": str(exc)})
            continue
        turns = news.first + len(news.turns)
        added = {"created": turns, "appended": turns - int(entry.get("turns") or 0)}.get(status, 0)
        rows.append({**result, "title": news.title or candidate.title, "status": status, "turns_added": added,
                     "session_id": entry["session_id"] if status in ("appended", "unchanged") else None})
    return rows


def import_transcripts(
    agents: Iterable[str] = AGENTS,
    *,
    paths: Optional[Iterable[str]] = None,
    since: Optional[float] = None,
    homes: Optional[dict[str, Path]] = None,
    store=None,
    agent_id: Optional[str] = None,
    read_summaries: Optional[ReadSummaries] = None,
    read_transcript: Optional[ReadTranscript] = None,
) -> list[dict[str, Any]]:
    """Import transcripts; one result row per source.

    ``paths`` limits the run to those transcript files; otherwise every
    transcript of ``agents`` (newer than ``since``) is imported. Each
    row's ``status`` is ``created``, ``appended``, ``unchanged``,
    ``empty`` (no reply to import) or ``failed`` (with ``error``);
    ``moved`` says an earlier import moved into its folder's project.
    ``read_summaries`` as in :func:`list_candidates`; ``read_transcript`` reads each
    transcript elsewhere (:func:`transcript`).
    """
    store = store or _default_store()
    roots = _homes(homes)
    agent_id = agent_id or _default_agent_id()
    candidates = list(_selected(agents, roots, paths, since, read_summaries))
    results: list[dict[str, Any]] = []
    for candidate in candidates:
        def read(entry: dict[str, Any], candidate: Candidate = candidate) -> News:
            if read_transcript is None:
                return _read(candidate.agent, candidate.path, roots[candidate.agent], entry)
            answer = read_transcript(candidate.agent, str(candidate.path), entry)
            if "error" in answer:
                raise Unread(answer["error"])
            return decode_news(answer["news"])

        for left in reversed(range(_TRIES)):
            try:
                results.append(_import_one(store, candidate, agent_id, read))
                break
            except Wanted:
                if left:
                    continue
                results.append({**_result(candidate), "status": "failed", "error": "another process is writing it"})
            except Exception as exc:  # noqa: BLE001 — one bad transcript must not stop the rest
                if getattr(exc, "code", None) == "stopping":
                    raise   # the Worker is: what was not read is not failed
                _log.warning("import of %s failed", candidate.path, exc_info=True)
                results.append({**_result(candidate), "status": "failed", "error": str(exc)})
            break
    return results
