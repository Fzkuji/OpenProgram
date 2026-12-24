"""list_agents — see which agents exist to talk to.

Discovery for branch-to-branch communication: an agent's conversation
is stored as a branch in the session DAG, so "which agents can I talk
to" = "which branches exist". By default only the current session's
branches are shown (that is where spawned agents live); scope="all"
widens to every session, most recently active first.

Design: docs/reference/design/runtime/collaboration/agent-collaboration.html (C2).
"""
from __future__ import annotations

import logging

from openprogram.programs._host.runtime import function
from openprogram.programs.tools.agents.send_message.shared import _db
from openprogram.programs._authoring.helpers import current_session_id
from openprogram.state.store.session.reading.text_clip import shorten

_log = logging.getLogger(__name__)


_DESCRIPTION = (
    "List the agents and sessions you can talk to or manage. Each session line "
    "shows `SID  [agent | harness]  title [busy/idle]  dir=...`, and its branches "
    "give a ready-to-use `to=\"SID:HEAD\"` (or `to=\"SID\"` when empty) for "
    "send_message, plus branch «name» (which works directly as `to` too), any "
    "scheduled task, and turn count / approximate size before read_conversation. "
    "Default scope=\"session\" shows only the current session's branches and "
    "its running/queued jobs. Pass scope=\"all\" to discover and manage EVERY "
    "other session across native OpenProgram and external harnesses (codex, "
    "claude-code, antigravity, cursor, gemini-cli, deepseek-harness, hermes), "
    "most recently active first, optionally filtered by harness=, status= "
    "('busy'/'idle'), or query=. Archived agents/sessions are hidden from both; "
    "scope=\"archived\" lists this session's retired branches. To CREATE a new "
    "agent or standalone session, use the `agent` tool instead."
)

_HARNESS_ALIASES = {
    "openprogram": "openprogram",
    "native": "openprogram",
    "default": "openprogram",
    "codex": "codex",
    "codex cli": "codex",
    "codex-harness": "codex",
    "claude": "claude-code",
    "claude code": "claude-code",
    "claude_code": "claude-code",
    "claude-code": "claude-code",
    "claude-code-harness": "claude-code",
    "antigravity": "antigravity",
    "agy": "antigravity",
    "antigravity cli": "antigravity",
    "antigravity-harness": "antigravity",
    "cursor": "cursor",
    "cursor-agent": "cursor",
    "cursor agent": "cursor",
    "cursor-harness": "cursor",
    "gemini": "gemini-cli",
    "gemini cli": "gemini-cli",
    "gemini_cli": "gemini-cli",
    "gemini-cli": "gemini-cli",
    "gemini-cli-harness": "gemini-cli",
    "deepseek": "deepseek-harness",
    "dsh": "deepseek-harness",
    "deepseek harness": "deepseek-harness",
    "deepseek_harness": "deepseek-harness",
    "deepseek-harness": "deepseek-harness",
    "hermes": "hermes",
    "hermes cli": "hermes",
    "hermes-harness": "hermes",
}


def _normalize_harness_name(value: str) -> str:
    folded = " ".join(str(value or "").split()).casefold()
    if not folded:
        return ""
    return _HARNESS_ALIASES.get(folded, folded.removesuffix("-harness"))


def _load_session_meta(db, sid: str, fallback: dict | None = None) -> dict:
    if sid:
        try:
            getter = getattr(db, "get_session_meta", None)
            if callable(getter):
                loaded = getter(str(sid))
                if isinstance(loaded, dict):
                    return loaded
            lister = getattr(db, "listed_session", None)
            if callable(lister):
                listed = lister(str(sid))
                if isinstance(listed, dict):
                    return listed
        except Exception:
            _log.debug("failed loading session metadata %s", sid, exc_info=True)
    return fallback if isinstance(fallback, dict) else {}


def _session_harness(db, row: dict) -> tuple[str, str]:
    """Resolve ``(harness_id, model_id)`` for ``row`` (default ``openprogram``)
    using lightweight metadata without reading its messages."""
    sid = str(row.get("id") or "")
    full = _load_session_meta(db, sid, row) if sid else row
    try:
        from openprogram.runtime.conversation.peer_agents.delivery import (
            resolve_session_harness,
        )
        return resolve_session_harness(full, full.get("active_branch_id"))
    except Exception:
        _log.debug("failed resolving harness from branch config for %s", sid, exc_info=True)
        return "openprogram", ""


def _relative_age(ts: object) -> str:
    import time
    try:
        updated = float(ts)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return ""
    if updated <= 0:
        return ""
    delta = max(0.0, time.time() - updated)
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


def _pending_inbox_count(session_id: str) -> int:
    try:
        from openprogram.runtime.conversation.peer_agents import inbox
        return int(inbox.pending_count(session_id))
    except Exception:
        return 0


def _session_workdir(row: dict) -> str:
    """Compact working directory label for ``row``, preferring ``project_workdir_for``."""
    import os
    sid = str(row.get("id") or "")
    raw: object = ""
    if sid:
        try:
            from openprogram.runtime.conversation.session_settings.workdir import (
                project_workdir_for,
            )
            from openprogram.state.store.project import project_store
            proj = project_store.project_for_session(sid)
            if proj is None and row.get("project_id"):
                proj = project_store.get_project(str(row["project_id"]))
            if proj is not None and not proj.is_default:
                pw = project_workdir_for(sid)
                raw = str(pw) if pw is not None else proj.path
        except Exception:
            raw = ""
    if not raw:
        raw = row.get("work_dir")
    if not raw and isinstance(row.get("imported_from"), dict):
        raw = row["imported_from"].get("cwd")
    if not raw and row.get("project_id"):
        try:
            from openprogram.state.store.project import project_store
            proj = project_store.get_project(str(row["project_id"]))
            if proj is not None and not proj.is_default and proj.path:
                raw = proj.path
        except Exception:
            raw = ""
    if not raw:
        return ""
    text = str(raw)
    home = os.path.expanduser("~")
    if home and (text == home or text.startswith(home + os.sep)):
        text = "~" + text[len(home):]
    return text


def _read_line(db, sid: str, head: str) -> dict:
    """What a branch's line says of its messages, read from them. The stored
    facts of a conversation have the same fields for each branch."""
    try:
        texts = [m.get("content") for m in db.get_branch(sid, head) or []]
    except Exception:
        texts = []
    return {
        "messages": len(texts),
        "chars": sum(len(str(text or "")) for text in texts),
        "last_text": shorten(next(filter(None, reversed(texts)), ""), 70),
    }


def _branch_stats(row: dict) -> str:
    """`— N turns, ~Xk chars` for one branch; empty when it has none or they
    are not known."""
    if not row["messages"]:
        return ""
    chars = row["chars"]
    size = f"~{chars // 1000}k chars" if chars >= 1000 else "<1k chars"
    return f" — {row['messages']} turns, {size}"


def _facts_of(db, sids: list[str]) -> dict[str, dict | None]:
    """The stored facts of these conversations; None for those not known in time."""
    facts = db.facts_for(sids, wait=0)
    missing = [sid for sid in sids if facts[sid] is None]
    return {**facts, **db.facts_for(missing)} if missing else facts


def _turn_running(session_id: str) -> bool | None:
    """Busy probe; None = unknown (status omitted from the line)."""
    try:
        from openprogram.runtime.conversation.run_control import is_turn_running
        return bool(is_turn_running(session_id))
    except Exception:
        return None


def _branch_task(db, sid: str, head: str) -> str:
    """The scheduled task this branch is bound to, in words; empty if none."""
    try:
        task_id = (db.get_branch_meta(sid, head) or {}).get("scheduled_task_id")
        if not task_id:
            return ""
        from openprogram.programs.tools.jobs.cron.remind import next_cron
        from openprogram.runtime.scheduler import service
        import datetime as dt

        task = service.get_task(str(task_id))
        if task is None:
            return "deleted"
        if task.get("event"):
            from openprogram.runtime.scheduler import event_sources

            return ", ".join([str(task.get("title") or task_id), f"when {event_sources.told(task['event'])}",
                              *(() if task.get("enabled", True) else ("paused",))])
        parts = [str(task.get("title") or task_id), str(task.get("cron") or task.get("run_at") or task.get("type") or "")]
        if not task.get("enabled", True):
            parts.append("paused")
        elif task.get("cron"):
            upcoming = next_cron(str(task["cron"]), dt.datetime.now())
            if upcoming:
                parts.append(f"next {upcoming:%Y-%m-%d %H:%M}")
        return ", ".join(part for part in parts if part)
    except Exception:
        return ""


_WORK_ROWS = 20
#: How long ``sync`` waits for the other apps' conversations before the list is given as it is.
_SYNC_WAIT_SECONDS = 5.0


def _work_lines(session_id: str) -> list[str]:
    """The agent work this session started that has not ended (what
    list_jobs showed before the five-tool set), newest first."""
    try:
        from openprogram.runtime.jobs.store import list_jobs
        from openprogram.runtime.jobs.types import is_terminal
        jobs = [j for j in list_jobs(session_id, limit=200, lock_timeout=2.0)
                if not is_terminal(j.status)][:_WORK_ROWS]
    except Exception:
        return []
    if not jobs:
        return []
    out = ["", "Running or queued work (close_agent stops one; read_conversation reads it):"]
    for job in jobs:
        # An agent's name is shown as it is addressed, spaces as written
        # (agent_name keeps it on one line); a prompt is folded to one.
        subject = (job.label or " ".join((job.subject or job.prompt or "").split()))[:70]
        out.append(f"  - execution_id={job.id} [{job.status.value}] {subject}")
    return out


def _work_lines_all(rows: list[dict]) -> list[str]:
    """Active/queued jobs across listed sessions (for manager orchestration)."""
    try:
        from openprogram.runtime.jobs.store import list_jobs
        from openprogram.runtime.jobs.types import is_terminal
    except Exception:
        return []
    found: list[tuple[float, str, object]] = []
    for r in rows:
        sid = r.get("id")
        if not sid:
            continue
        try:
            for job in list_jobs(str(sid), limit=20, lock_timeout=1.0):
                if not is_terminal(job.status):
                    found.append((float(job.created_at or 0), str(sid), job))
        except Exception:
            continue
    if not found:
        return []
    found.sort(key=lambda item: item[0], reverse=True)
    out = ["", "Running or queued work across listed sessions (close_agent stops/archives; read_conversation reads):"]
    for _, sid, job in found[:_WORK_ROWS]:
        subject = (job.label or " ".join((job.subject or job.prompt or "").split()))[:60]
        out.append(f"  - execution_id={job.id} session={sid} [{job.status.value}] {subject}")
    return out


def _session_lines(
    db,
    r: dict,
    cur: str,
    *,
    preview: bool,
    archived: bool = False,
    harness: str | None = None,
    model: str = "",
    busy: bool | None = None,
    workdir: str | None = None,
    facts: dict | None = None,
    may_read: bool = True,
) -> tuple[list[str], int]:
    """Render one session header + its branch lines; returns (lines,
    n_branches). ``archived`` flips the view: False (default) lists the
    live branch tips, True lists the archived branches — read off the
    archive flag rather than filtered out of the live tips, so a branch
    a merge absorbed is still listed once it is archived.

    ``facts`` are the conversation's stored facts, which answer without its
    messages. Without them it is read, or with ``may_read`` False only its
    selected branch is listed, by the head in its metadata."""
    sid = r.get("id", "?")
    mark = "  ← current session" if sid == cur else ""
    title = r.get("title") or "(untitled)"
    sess_agent = r.get("agent_id") or "?"
    if harness is None:
        sess_harness, model = _session_harness(db, r)
    else:
        sess_harness = harness
    engine_label = f"{sess_harness}/{model}" if (model and model not in ("default", "auto")) else sess_harness
    sess_busy = _turn_running(sid) if busy is None else busy
    status_parts = []
    if sess_busy is not None:
        status_parts.append("busy" if sess_busy else "idle")
    if r.get("archived"):
        status_parts.append("archived")
    queued = _pending_inbox_count(sid)
    if queued:
        status_parts.append(f"queued={queued}")
    age = _relative_age(r.get("updated_at"))
    if age:
        status_parts.append(age)
    status = f" [{' | '.join(status_parts)}]" if status_parts else ""
    cwd = _session_workdir(r) if workdir is None else workdir
    cwd_part = f"  dir={cwd}" if cwd else ""
    lines = [f"{sid}  [{sess_agent} | {engine_label}]  {title}{status}{cwd_part}{mark}"]
    # Spawned agents go by the name they were spawned with, even once
    # their branch is renamed or, finished, retired from the tip list.
    # Matching a job to its branch needs the ids of the branch's messages.
    agents: dict[str, str] = {}
    if not archived:
        from openprogram.runtime.conversation.peer_agents.addressing import (
            agent_tips,
        )
        for agent_label, tip in agent_tips(sid):
            agents.setdefault(tip, agent_label)
    known = facts is not None or may_read or bool(agents)
    try:
        if archived:
            branches = db.list_archived_branches(sid) or []
        elif not known:
            branches = []
        else:
            branches = [b for b in (facts["branches"] if facts is not None else db.list_branches(sid)) or []
                        if not b.get("archived")]
    except Exception:
        branches = []
    listed = {b.get("head_msg_id") for b in branches}
    branches = branches + [
        {"head_msg_id": tip, "name": (db.get_branch_meta(sid, tip) or {}).get("name")}
        for tip in agents if tip not in listed
    ]
    for b in branches:
        head = b.get("head_msg_id", "?")
        name = b.get("name")
        label = f" «{name}»" if name else ""
        if head in agents and agents[head] != name:
            label += f" (agent «{agents[head]}»)"
        task = _branch_task(db, sid, head)
        if task:
            label += f" [scheduled task: {task}]"
        row = b if "messages" in b else _read_line(db, sid, head)
        line = f"  - to={sid}:{head}{label}{_branch_stats(row)}"
        if preview and row["last_text"]:
            line += f"\n      “{row['last_text']}”"
        lines.append(line)
    if not branches:
        if archived:
            lines.append("  (no branches)")
        else:
            meta_row = _load_session_meta(db, str(sid), r)
            head = meta_row.get("head_id") or meta_row.get("last_node_id")
            has_turns = bool(head)
            if not has_turns and hasattr(db, "list_archived_branches"):
                try:
                    has_turns = bool(db.list_archived_branches(sid))
                except Exception:
                    has_turns = False
            if head and not known:
                lines.append(f"  - to={sid}:{head} (the selected branch; its size and any other branch are "
                             "not read yet, list_agents again shows them)")
            elif has_turns:
                lines.append("  (all branches archived)")
            else:
                lines.append(f"  - to={sid} (no turns yet — send_message starts it)")
    return lines, len(branches)


def _cold_branch_haystack(meta: dict, sid: str) -> list[str]:
    """Branch & spawned-agent names from lightweight metadata (no messages are read)."""
    names: list[str] = []
    for entry in (meta.get("branches") or {}).values():
        if isinstance(entry, dict):
            if not entry.get("archived") and entry.get("name"):
                names.append(str(entry["name"]).casefold())
        elif isinstance(entry, str) and entry.strip():
            names.append(entry.strip().casefold())
    try:
        from openprogram.runtime.conversation.peer_agents.addressing import (
            _fast_jobs,
            _is_caller_mirrored_job,
        )
        for j in _fast_jobs(sid):
            if j.creates_agent and j.label and not _is_caller_mirrored_job(j, sid):
                names.append(str(j.label).casefold())
    except Exception:
        _log.debug("failed collecting cold job labels for %s", sid, exc_info=True)
    return names


def _list_agents_impl(
    scope: str = "session",
    limit: int = 20,
    agent_id: str = "",
    source: str = "",
    harness: str = "",
    status: str = "",
    query: str = "",
    include_preview: bool = False,
    include_archived: bool = False,
    sync: bool = False,
) -> str:
    from openprogram.runtime.conversation.peer_agents.addressing import (
        addressable_conversation,
    )
    from openprogram.runtime.events import emit_safe
    if scope not in ("session", "all", "archived"):
        return (
            f'[list_agents error] unknown scope {scope!r} — use "session" '
            '(this session\'s branches, the default), "all" (every '
            'session), or "archived" (this session\'s retired branches).'
        )
    status_filter = (status or "").strip().lower()
    if status_filter and status_filter not in ("busy", "idle"):
        return f'[list_agents error] unknown status {status!r} — use "busy", "idle", or leave empty.'
    harness_filter = _normalize_harness_name(harness)
    query_filter = (query or "").strip().casefold()
    source_filter = (source or "").strip()
    db = _db()
    cur = current_session_id()

    unfinished = ""
    if scope == "all" and sync:
        try:
            from openprogram.state.store.session.external_import import app_sync, live
            agents = {"codex"} if harness_filter == "codex" else {*app_sync.APPS} if harness_filter else None
            if not live.sync_now(agents, _SYNC_WAIT_SECONDS, store=db).finished:
                unfinished = ("\n[list_agents] conversations of other apps are still being synced; "
                              "ones that are not listed yet appear in a later call.")
        except Exception:
            _log.debug("external session sync failed (harness_filter=%s)", harness_filter, exc_info=True)

    if scope != "all":
        # "session" (default) lists the live branches; "archived" lists
        # exactly the retired ones, same per-branch format.
        archived_scope = scope == "archived"
        if not cur:
            return ('[list_agents error] no active session context — '
                    'use scope="all" to list every session')
        try:
            cur_row = None
            getter = getattr(db, "get_session_meta", None)
            if callable(getter):
                cur_row = getter(cur)
            if cur_row is None:
                lister = getattr(db, "listed_session", None)
                if callable(lister):
                    cur_row = lister(cur)
            if cur_row is None:
                cur_row = db.get_session(cur)
        except Exception as e:  # noqa: BLE001
            return f"[list_agents error] {type(e).__name__}: {e}"
        if not cur_row:
            return "(current session not found)"
        lines, total_branches = _session_lines(
            db, cur_row, cur, preview=True, archived=archived_scope,
            facts=None if archived_scope else db.facts_for([cur], wait=0)[cur])
        emit_safe(
            "agents.listed", "agent",
            {"sessions": 1, "branches": total_branches},
        )
        if archived_scope:
            header = (
                f"{total_branches} archived branch(es) in this session — "
                "no longer addressable (send_message / agent(to=) refuse "
                "them); read_conversation still reads them, "
                'agent(start_from="SID:MSG_ID") still forks them:'
            )
        else:
            header = (
                f"{total_branches} branch(es) in this session — pass a `to` "
                "below to send_message (a «name» works directly as `to` too); "
                'scope="all" lists other sessions:'
            )
            lines += _work_lines(cur)
        return "\n".join([header, *lines])

    # scope="all" — list_sessions returns most recently active first.
    cap = max(1, int(limit))
    scan_limit = max(cap, 200)
    try:
        rows = db.list_sessions(
            limit=scan_limit,
            agent_id=(agent_id or None),
            source=(source_filter or None),
            include_archived=bool(include_archived),
        )
    except Exception as e:  # noqa: BLE001
        return f"[list_agents error] {type(e).__name__}: {e}"
    rows = [r for r in rows if not r.get("agent_trial")]

    matched: list[tuple[dict, str, str, bool | None, str]] = []
    for r in rows:
        sid = str(r.get("id") or "")
        meta = r if r.get("old_form") else _load_session_meta(db, sid, r)
        if meta.get("agent_trial"):
            continue
        if not source_filter:
            check_meta = {**meta, "archived": False} if include_archived else meta
            if not addressable_conversation(check_meta):
                continue
        sess_harness, sess_model = _session_harness(db, meta)
        if harness_filter and sess_harness != harness_filter:
            continue
        sess_busy = _turn_running(sid)
        if status_filter == "busy" and not sess_busy:
            continue
        if status_filter == "idle" and sess_busy:
            continue
        cwd = _session_workdir(meta)
        if query_filter:
            haystack = [
                sid.casefold(),
                str(meta.get("title") or "").casefold(),
                cwd.casefold(),
                *_cold_branch_haystack(meta, sid),
            ]
            if not any(query_filter in part for part in haystack if part):
                continue
        matched.append((meta, sess_harness, sess_model, sess_busy, cwd))
        if len(matched) >= cap:
            break

    if not matched:
        return ("(no matching sessions)" if (harness_filter or status_filter or query_filter)
                else "(no sessions)") + unfinished

    lines: list[str] = []
    total_branches = 0
    facts = _facts_of(db, [str(r["id"]) for r, *_ in matched])
    for r, sess_harness, sess_model, sess_busy, cwd in matched:
        sid = str(r["id"])
        s_lines, n = _session_lines(
            db, r, cur, preview=bool(include_preview),
            harness=sess_harness, model=sess_model, busy=sess_busy, workdir=cwd,
            facts=facts[sid], may_read=False,
        )
        lines.extend(s_lines)
        total_branches += n
    lines.extend(_work_lines_all([r for r, _, _, _, _ in matched]))

    emit_safe(
        "agents.listed", "agent",
        {"sessions": len(matched), "branches": total_branches},
    )
    header = (
        f"{len(matched)} session(s), {total_branches} branch(es), most "
        "recently active first — pass a `to` below to send_message "
        "(a «name» or SID works directly as `to` too):"
    )
    return "\n".join([header, *lines]) + unfinished


@function(name="list_agents", description=_DESCRIPTION, toolset=["core"])
def list_agents(
    scope: str = "session",
    limit: int = 20,
    agent_id: str = "",
    source: str = "",
    harness: str = "",
    status: str = "",
    query: str = "",
    include_preview: bool = False,
    include_archived: bool = False,
    sync: bool = False,
) -> str:
    """List talkable agents and sessions: this session's branches ("session",
    default), every session ("all"), or retired branches ("archived"). Supports
    optional harness, status ('busy'/'idle'), query, include_preview,
    include_archived, and sync options on scope='all'."""
    return _list_agents_impl(
        scope=scope, limit=limit, agent_id=agent_id, source=source,
        harness=harness, status=status, query=query,
        include_preview=include_preview, include_archived=include_archived, sync=sync,
    )
