"""``openprogram sessions`` handlers."""
from __future__ import annotations

import json
import logging
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table
from openprogram.interfaces.cli.commands.conversations import targets

_log = logging.getLogger(__name__)


def _try_worker_endpoint():
    """Return the verified running Worker endpoint, or None when stopped."""
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint

    try:
        return resolve_backend_endpoint()
    except OwnerAuthError:
        return None


def _worker_http(
    endpoint,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    *,
    timeout: float = 120.0,
) -> tuple[int, Any]:
    """Perform an owner-authenticated JSON HTTP call against ``endpoint``."""
    url = endpoint.base_url + path
    data: bytes | None = None
    headers = {
        "Accept": "application/json",
        "Authorization": endpoint.authorization_header,
        "Host": endpoint.host,
        "X-Forwarded-Proto": endpoint.scheme,
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=max(5.0, float(timeout))) as resp:
            text = resp.read().decode("utf-8")
            if not text:
                return resp.status, None
            try:
                return resp.status, json.loads(text)
            except json.JSONDecodeError:
                return resp.status, {"detail": text}
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(text)
        except Exception:  # noqa: BLE001
            payload = {"error": text}
        return exc.code, payload
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None


def _cmd_session_archive(session_id: str, archived: bool) -> None:
    """Set or clear a chat session's archive flag.

    Archiving hides the session from the default list without deleting
    anything — ``unarchive`` puts it straight back, and the session's
    last-activity time is untouched either way. A running worker does the
    write, so its live session list and every open window update too;
    without one the flag is set in the store.
    """
    from openprogram.runtime.context.session_database import default_db
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint
    verb = "Archived" if archived else "Unarchived"
    try:
        resolve_backend_endpoint()
    except OwnerAuthError:
        from openprogram.interfaces.server.routes.sessions import _session_meta

        db = default_db()
        was_archived = bool((_session_meta(db, session_id) or {}).get("archived"))
        found = db.set_archived(session_id, archived)
        if found and archived != was_archived:
            from openprogram.runtime.conversation.always_on.runtime import archive_changed
            from openprogram.runtime.harnesses.archive_sync import schedule_sync
            archive_changed(session_id, archived)
            schedule_sync(session_id, archived)
    else:
        from .execution import _worker_request
        status, payload = _worker_request(
            "POST", "/api/sessions/archive" if archived else "/api/sessions/unarchive",
            {"session_id": session_id},
        )
        if status not in (200, 404):
            print(f"[error] worker refused: {payload}")
            sys.exit(1)
        found = status == 200
    if not found:
        print(f"[error] no session {session_id!r} found.")
        sys.exit(1)
    print(f"{verb} session {session_id}")


def _cmd_resume(session_id, answer):
    """Resume a waiting follow-up session."""
    from openprogram.state.follow_up_session import Session
    session = Session(session_id)
    if not session.exists():
        print(json.dumps({"type": "error", "message": f"Session not found: {session_id}"}))
        sys.exit(1)
    meta = session.read_meta()
    if not meta:
        print(json.dumps({"type": "error", "message": f"Session metadata unreadable: {session_id}"}))
        sys.exit(1)
    session.send_answer(answer)
    print(json.dumps({"type": "ok", "message": f"Answer sent to session {session_id}"}))


def _cmd_sessions(*, as_json: bool = False) -> None:
    """List active follow-up sessions."""
    from openprogram.state.follow_up_session import list_sessions
    sessions = list_sessions()
    if as_json:
        emit_json({"sessions": sessions})
        return
    if not sessions:
        print("No active sessions.")
        return
    print(f"Active sessions ({len(sessions)}):\n")
    for s in sessions:
        sid = s.get("session_id", "?")
        q = s.get("question", "?")
        status = s.get("status", "?")
        print(f"  {sid}  [{status}]  {q[:80]}")
    print("\nResume with: agentic resume <session_id> \"your answer\"")


def _cmd_sessions_export(session_id, export_format="md", output=None):
    """Write a session out as a shareable Markdown or HTML file."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.reading.export import export_session

    store = default_db()
    if store.get_session(session_id) is None:
        print(f"[error] no session {session_id!r} found.", file=sys.stderr)
        sys.exit(1)

    document = export_session(session_id, export_format, store=store)
    target = Path(output) if output else Path(f"{session_id}.{export_format}")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(document, encoding="utf-8")
    print(f"Exported session {session_id} → {target}")


_IMPORT_BATCH = 8


def _cmd_sessions_import(paths, import_from="all", since_days=None, list_only=False,
                         dry_run=False):
    """Import Claude Code / Codex conversations, or list what is importable.

    ``dry_run`` prints what an import would do — a new session, or new
    turns appended to the one an earlier import made — and writes nothing.

    A running worker does the writes, in small batches so each request
    stays well inside the HTTP timeout and its sidebar refreshes as they
    land; without one the store is written directly.
    """
    from openprogram.state.store.session import external_import as ext
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint

    agents = list(ext.AGENTS) if import_from == "all" else [import_from]
    since = time.time() - since_days * 86400 if since_days else None
    rows = ext.list_candidates(agents, since=since)
    if paths:
        wanted = {str(Path(p).expanduser().resolve()): p for p in paths}
        rows = [r for r in rows if str(Path(r["path"]).resolve()) in wanted]
        found = {str(Path(r["path"]).resolve()) for r in rows}
        for resolved, given in wanted.items():
            if resolved not in found:
                print(f"[warn] not a {' or '.join(ext.AGENT_LABELS[a] for a in agents)} "
                      f"conversation: {given}", file=sys.stderr)
    if list_only:
        if not rows:
            print("No Claude Code or Codex conversations found.")
            return
        print(f"{len(rows)} conversation(s):\n")
        for r in rows:
            day = time.strftime("%Y-%m-%d", time.localtime(r["updated_at"]))
            print(f"  [{r['state']:>8}] {r['agent_label']:<11} {day}  {r['title'][:60]}")
        return
    pending = [r for r in rows if r["state"] in ("new", "updated")]
    if not pending:
        print("Nothing new to import.")
        return
    todo = [r["path"] for r in pending]
    if dry_run:
        # Decided the way the import decides (a rewound source is a new
        # conversation, a source with no reply is skipped), read only.
        plans = [p for p in ext.plan_imports(agents, paths=todo)
                 if p["status"] in ("created", "appended", "failed")]
        if not plans:
            print("Nothing new to import.")
            return
        days = {r["path"]: r["updated_at"] for r in rows}
        labels = {r["path"]: r["agent_label"] for r in rows}
        print(f"Would import {len(plans)} conversation(s); nothing was imported:\n")
        for p in plans:
            action = {"created": "create", "appended": "append"}.get(p["status"], "fail")
            day = time.strftime("%Y-%m-%d", time.localtime(days.get(p["path"], 0)))
            extra = f": {p.get('error')}" if p["status"] == "failed" else f"  (+{p['turns_added']} turns)"
            print(f"  {action:>6}  {labels.get(p['path'], p['agent']):<11} {day}  {p['title'][:60]}{extra}")
            print(f"          {p['path']}")
        return

    try:
        resolve_backend_endpoint()
    except OwnerAuthError:
        def run(batch):
            return ext.import_transcripts(agents, paths=batch)
    else:
        from .execution import _worker_request

        def run(batch):
            status, payload = _worker_request(
                "POST", "/api/sessions/import", {"agents": agents, "paths": batch})
            if status != 200:
                print(f"[error] worker refused: {payload}", file=sys.stderr)
                sys.exit(1)
            return payload["results"]

    counts: dict[str, int] = {}
    for i in range(0, len(todo), _IMPORT_BATCH):
        for r in run(todo[i:i + _IMPORT_BATCH]):
            counts[r["status"]] = counts.get(r["status"], 0) + 1
            if r["status"] in ("created", "appended"):
                print(f"  {r['status']:>8}  {r['title'][:60]}  (+{r['turns_added']} turns)")
            elif r["status"] == "failed":
                print(f"  {'failed':>8}  {r['title'][:60]}: {r.get('error')}", file=sys.stderr)
    print("\n" + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())))


def _session_has_active_run(session_id: str) -> bool:
    """Return True if any job/execution on ``session_id`` appears active."""
    try:
        from openprogram.runtime.jobs import get_runner
        jobs = get_runner().list_jobs(session_id, limit=20)
        for job in jobs:
            status_val = getattr(getattr(job, "status", None), "value", None) or str(getattr(job, "status", ""))
            if status_val in {"running", "paused", "queued", "admitted", "waiting"}:
                return True
    except Exception:
        _log.debug("failed to check active runs for session %s", session_id, exc_info=True)
    return False


def _parse_optional_model_spec(model_spec: str | None) -> tuple[str | None, str | None]:
    if not model_spec:
        return None, None
    text = model_spec.strip()
    if "/" in text:
        provider, model_id = text.split("/", 1)
        return provider.strip() or None, model_id.strip() or None
    return None, text or None


def _cmd_session_show(session_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.session_settings.session_config import resolve_branch_settings
    from openprogram.state.store.project import project_store as ps

    db = default_db()
    row = db.get_session(session_id)
    if row is None:
        return emit_error(f"Session {session_id!r} not found", as_json=as_json)

    project = ps.project_for_session(session_id)
    settings = resolve_branch_settings(session_id, row=row)
    messages = db.get_branch(session_id)
    payload = {
        "session": row,
        "project": project.to_dict() if project is not None else None,
        "settings": settings.values,
        "sources": settings.sources,
        "branch_id": settings.branch_id,
        "message_count": len(messages),
    }
    if as_json:
        emit_json(payload)
        return 1 if payload.get("failed") else 0

    print(f"ID:         {row.get('id', session_id)}")
    print(f"Title:      {(row.get('title') or '').strip() or '(untitled)'}")
    print(f"Agent:      {row.get('agent_id', 'main')}")
    print(f"Project:    {project.name + f' ({project.id})' if project is not None else '-'}")
    print(f"Harness:    {row.get('harness') or 'openprogram'}")
    print(f"Messages:   {len(messages)}")
    print(f"Head:       {row.get('head_id') or '-'}")
    print(f"Archived:   {bool(row.get('archived'))}")
    if settings.values:
        print("Settings:")
        for key in sorted(settings.values):
            print(f"  {key:<24} {settings.values[key]!r}  ({settings.sources.get(key, '-')})")
    return 0


def _cmd_session_new(
    *,
    title: str = "",
    agent: str = "main",
    project_id: str | None = None,
    cwd: str | None = None,
    harness: str | None = None,
    model: str | None = None,
    permission_mode: str | None = None,
    as_json: bool = False,
) -> int:
    endpoint = _try_worker_endpoint()
    created: dict[str, Any] | None = None
    if endpoint is not None:
        resolved_cwd = str(Path(cwd).expanduser().resolve()) if cwd else None
        if cwd and not Path(cwd).expanduser().is_dir():
            return emit_error(f"Working directory {cwd!r} does not exist or is not a directory", as_json=as_json)
        code, resp = _worker_http(
            endpoint,
            "POST",
            "/api/sessions/cross/new",
            {
                "title": title,
                "agent": agent,
                "project_id": project_id,
                "cwd": resolved_cwd,
                "harness": harness,
                "model": model,
                "permission_mode": permission_mode,
                "source": "cli",
            },
        )
        if code == 200 and isinstance(resp, dict) and resp.get("id"):
            created = resp
        elif code in (400, 404, 409) and isinstance(resp, dict):
            return emit_error(str(resp.get("error") or "Failed to create session"), as_json=as_json)

    if created is None:
        from openprogram.interfaces.server.routes.sessions import create_configured_session
        from openprogram.runtime.context.session_database import default_db

        created, err = create_configured_session(
            default_db(),
            title=title,
            agent=agent,
            project_id=project_id,
            cwd=cwd,
            harness=harness,
            model=model,
            permission_mode=permission_mode,
            source="cli",
            live_worker=False,
        )
        if err or created is None:
            return emit_error(err or "Failed to create session", as_json=as_json)

    sid = created.get("id", "?")
    if as_json:
        emit_json(created)
    else:
        print(
            f"Created session {sid} "
            f"(agent={created.get('agent_id') or agent}, "
            f"harness={created.get('harness') or 'openprogram'}, "
            f"project={created.get('project_id') or '-'})"
        )
    return 0


def _cmd_session_send(args, parser) -> int:
    from openprogram.interfaces.cli.commands.conversations.chat import _cmd_cli_chat
    from openprogram.interfaces.cli.print_mode import print_turn
    from openprogram.interfaces.cli.print_mode.print_input import PromptInputError, resolve_prompt
    from openprogram.runtime.context.session_database import default_db

    as_json = bool(getattr(args, "json", False)) or getattr(args, "send_output_format", None) in ("json", "stream-json")
    raw_prompt = getattr(args, "prompt", None)
    if raw_prompt is None:
        raw_prompt = "-"
    try:
        prompt_text = resolve_prompt(raw_prompt)
    except PromptInputError as exc:
        parser.error(str(exc))
        return 2

    target = getattr(args, "session_id", "")
    from_session = getattr(args, "from_session", None)
    steer = bool(getattr(args, "steer", False))
    wait_reply = bool(getattr(args, "wait_reply", True))
    timeout = max(1, int(getattr(args, "timeout", 300) or 300))

    # Standalone mode runs directly through _cmd_cli_chat in this process.
    if getattr(args, "send_standalone", False) or getattr(args, "send_output_format", None) == "stream-json":
        from openprogram.interfaces.server.routes.sessions import _session_meta

        db = default_db()
        if _session_meta(db, target) is None:
            return emit_error(f"Session {target!r} not found", as_json=as_json)
        options: dict[str, Any] = {}
        model_arg = getattr(args, "model", None)
        if model_arg:
            try:
                provider, model_id = print_turn.parse_model(model_arg)
            except ValueError as exc:
                parser.error(str(exc))
                return 2
            options["model"] = f"{provider}/{model_id}"
        if getattr(args, "effort", None):
            options["effort"] = args.effort
        if getattr(args, "permission_mode", None):
            options["permission_mode"] = args.permission_mode
        if getattr(args, "send_output_format", None):
            options["output_format"] = args.send_output_format
        if getattr(args, "send_standalone", False):
            options["standalone"] = True
        _cmd_cli_chat(
            oneshot=prompt_text,
            resume=target,
            tui=False,
            **options,
        )
        return 0

    endpoint = _try_worker_endpoint()
    if endpoint is not None:
        http_timeout = float(timeout + 30) if wait_reply else 30.0
        code, resp = _worker_http(
            endpoint,
            "POST",
            "/api/sessions/cross/send",
            {
                "to": target,
                "message": prompt_text,
                "from_session": from_session,
                "wait": wait_reply,
                "steer": steer,
                "timeout": timeout,
            },
            timeout=http_timeout,
        )
        if code != 0 and isinstance(resp, dict):
            if code >= 400 or (not resp.get("ok", True) and not resp.get("failed")):
                return targets.missing(target, str(resp.get("error") or f"Worker returned HTTP {code}"), as_json=as_json)
            if as_json:
                emit_json(resp)
            elif not wait_reply and terminal.is_tty(sys.stdout):
                where = str(resp.get("target_session_id") or target)
                terminal.say("done", f"Sent to {_title(where)}. It goes on.",
                             hint=f"openprogram sessions watch {targets.short_id(where)}")
            elif resp.get("reply"):
                print(resp["reply"])
            elif resp.get("output"):
                print(resp["output"])
            else:
                print(
                    f"[{resp.get('status', 'sent')}] execution_id={resp.get('execution_id') or '-'} "
                    f"target={resp.get('target_session_id') or target}"
                )
            return 1 if (resp.get("failed") or resp.get("timed_out") or resp.get("status") == "stopped") else 0

    # Local fallback when the Worker is stopped.
    from openprogram.interfaces.server.routes.sessions import resolve_cross_target

    db = default_db()
    run_sid, _tip, err = resolve_cross_target(db, target, from_session or "", allow_archived=False)
    if err or not run_sid:
        return targets.missing(target, err or f"Session {target!r} not found", as_json=as_json)
    if not wait_reply:
        return emit_error("Not sent: OpenProgram is not running.", as_json=as_json, hint="openprogram restart")
    options = {"standalone": True}
    if as_json:
        options["output_format"] = "json"
    model_arg = getattr(args, "model", None)
    if model_arg:
        try:
            provider, model_id = print_turn.parse_model(model_arg)
        except ValueError as exc:
            parser.error(str(exc))
            return 2
        options["model"] = f"{provider}/{model_id}"
    if getattr(args, "effort", None):
        options["effort"] = args.effort
    if getattr(args, "permission_mode", None):
        options["permission_mode"] = args.permission_mode
    _cmd_cli_chat(
        oneshot=prompt_text,
        resume=run_sid,
        tui=False,
        **options,
    )
    return 0


def _cmd_session_read(args) -> int:
    as_json = bool(getattr(args, "json", False))
    target = getattr(args, "target", "")
    head_id = getattr(args, "head_id", None)
    start_turn = int(getattr(args, "start_turn", 0) or 0)
    end_turn = int(getattr(args, "end_turn", 0) or 0)
    last = getattr(args, "last", None)
    no_tools = bool(getattr(args, "no_tools", False))
    max_chars = int(getattr(args, "max_chars", 60000) or 60000)

    payload: dict[str, Any] | None = None
    endpoint = _try_worker_endpoint()
    if endpoint is not None:
        params: dict[str, Any] = {
            "target": target,
            "start_turn": start_turn,
            "end_turn": end_turn,
            "no_tools": "true" if no_tools else "false",
            "max_chars": max_chars,
        }
        if head_id:
            params["head_id"] = head_id
        if last is not None:
            params["last"] = int(last)
        qs = urllib.parse.urlencode(params)
        code, resp = _worker_http(endpoint, "GET", f"/api/sessions/cross/read?{qs}")
        if code == 200 and isinstance(resp, dict):
            payload = resp
        elif code in (400, 403, 404) and isinstance(resp, dict):
            return targets.missing(target, str(resp.get("error") or f"Target {target!r} not found"),
                                   as_json=as_json, partial=True)

    if payload is None:
        from openprogram.interfaces.server.routes.sessions import read_target_summary
        from openprogram.runtime.context.session_database import default_db

        payload, err, _code = read_target_summary(
            default_db(),
            target,
            head_id=head_id,
            start_turn=start_turn,
            end_turn=end_turn,
            last=last,
            no_tools=no_tools,
            max_chars=max_chars,
        )
        if err or payload is None:
            return targets.missing(target, err or f"Target {target!r} not found", as_json=as_json, partial=True)

    if as_json:
        emit_json(payload)
        return 1 if payload.get("failed") else 0
    if payload.get("kind") == "execution":
        print(
            f"Execution: {payload.get('execution_id')}  "
            f"[{payload.get('status')}]  session={payload.get('session_id') or '-'}"
        )
        if payload.get("output"):
            print(payload["output"])
        return 1 if payload.get("failed") else 0
    print(payload.get("transcript") or "")
    return 0


def _cmd_session_stop(args) -> int:
    as_json = bool(getattr(args, "json", False))
    target = getattr(args, "target", "")
    archive = bool(getattr(args, "archive", False))
    reason = str(getattr(args, "reason", "") or "")

    endpoint = _try_worker_endpoint()
    if endpoint is not None:
        code, resp = _worker_http(
            endpoint,
            "POST",
            "/api/sessions/cross/stop",
            {"target": target, "archive": archive, "reason": reason},
        )
        if code == 200 and isinstance(resp, dict):
            if as_json:
                emit_json(resp)
            else:
                ident = resp.get("execution_id") or resp.get("session_id") or target
                if resp.get("head_id") and resp.get("kind") == "branch":
                    ident = f"{ident}:{resp['head_id']}"
                arc_note = " (archived)" if resp.get("archived") else ""
                print(f"Stopped {ident}{arc_note}")
            return 0
        if code >= 400 and isinstance(resp, dict):
            return targets.missing(target, str(resp.get("error") or f"Failed to stop {target!r}"), as_json=as_json)

    # Local fallback when Worker is stopped.
    from openprogram.interfaces.server.routes.sessions import _cross_stop_sync

    payload, code = _cross_stop_sync({"target": target, "archive": archive, "reason": reason})
    if code >= 400 or not payload.get("ok"):
        return targets.missing(target, str(payload.get("error") or f"Target {target!r} not found"), as_json=as_json)
    if as_json:
        emit_json(payload)
    else:
        ident = payload.get("execution_id") or payload.get("session_id") or target
        arc_note = " (archived)" if payload.get("archived") else ""
        print(f"Stopped {ident}{arc_note}")
    return 0


def _cmd_session_update(args) -> int:
    as_json = bool(getattr(args, "json", False))
    target = getattr(args, "target", "")
    title = getattr(args, "title", None)
    cwd = getattr(args, "cwd", None)
    harness = getattr(args, "harness", None)
    model = getattr(args, "model", None)
    agent_id = getattr(args, "agent", None)
    permission_mode = getattr(args, "permission_mode", None)
    archived = getattr(args, "archive_state", None)

    resolved_cwd = cwd
    if cwd is not None:
        expanded = Path(cwd).expanduser()
        if not expanded.is_dir():
            return emit_error(f"Working directory {cwd!r} does not exist or is not a directory", as_json=as_json)
        resolved_cwd = str(expanded.resolve())

    endpoint = _try_worker_endpoint()
    if endpoint is not None:
        code, resp = _worker_http(
            endpoint,
            "POST",
            "/api/sessions/cross/update",
            {
                "target": target,
                "title": title,
                "cwd": resolved_cwd,
                "harness": harness,
                "model": model,
                "agent_id": agent_id,
                "permission_mode": permission_mode,
                "archived": archived,
            },
        )
        if code == 200 and isinstance(resp, dict):
            if as_json:
                emit_json(resp)
            else:
                changes = ", ".join(resp.get("changes") or ()) or "no changes"
                print(f"Updated session {resp.get('session_id', target)} ({changes})")
            return 0
        if code >= 400 and isinstance(resp, dict):
            return emit_error(str(resp.get("error") or f"Failed to update {target!r}"), as_json=as_json)

    from openprogram.interfaces.server.routes.sessions import update_configured_session
    from openprogram.runtime.context.session_database import default_db

    payload, err, _code = update_configured_session(
        default_db(),
        target=target,
        title=title,
        cwd=resolved_cwd,
        harness=harness,
        model=model,
        agent_id=agent_id,
        permission_mode=permission_mode,
        archived=archived,
        live_worker=False,
    )
    if err or payload is None:
        return emit_error(err or f"Failed to update {target!r}", as_json=as_json)
    if as_json:
        emit_json(payload)
    else:
        changes = ", ".join(payload.get("changes") or ()) or "no changes"
        print(f"Updated session {payload.get('session_id', target)} ({changes})")
    return 0


def _cmd_session_merge(args) -> int:
    from openprogram.interfaces.cli.commands.conversations.subagent import run_merge_via_worker_or_local

    as_json = bool(getattr(args, "json", False))
    target = getattr(args, "target", "")
    peers = list(getattr(args, "peers", None) or [])
    message = str(getattr(args, "message", "") or "")
    base = getattr(args, "base", None)
    agent_id = str(getattr(args, "agent", "main") or "main")

    code, payload = run_merge_via_worker_or_local(
        target=target,
        branches=peers,
        message=message,
        agent_id=agent_id,
        base_spec=base,
    )
    if code != 0:
        return emit_error(str(payload.get("error") or "Merge failed"), as_json=as_json, code=code)
    if as_json:
        emit_json(payload)
    else:
        print(
            f"Merged into {payload.get('session_id') or target} -> "
            f"{payload.get('target_assistant_id') or '-'} (commit={payload.get('commit_id') or '-'})"
        )
        if payload.get("final_text"):
            print(payload["final_text"])
    return 0


def _cmd_session_rename(session_id: str, title: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    if db.get_session(session_id) is None:
        return emit_error(f"Session {session_id!r} not found", as_json=as_json)
    clean_title = title.strip()
    if not clean_title:
        return emit_error("Title cannot be empty", as_json=as_json, code=2)
    db.update_session(session_id, title=clean_title, _user_titled=True)
    updated = db.get_session(session_id) or {"id": session_id, "title": clean_title}
    if as_json:
        emit_json(updated)
    else:
        print(f"Renamed session {session_id} -> {clean_title!r}")
    return 0


def _title(session_id: str) -> str:
    """What to call a conversation in a sentence."""
    from openprogram.runtime.context.session_database import default_db

    row = default_db().get_session_meta(session_id.partition(":")[0]) or {}
    return targets.title_of(row) if row.get("title") or row.get("preview") else session_id


def _confirm_delete(session_id: str) -> int | None:
    """Ask before a conversation is gone for good; an exit code stops here."""
    from openprogram.runtime.context.session_database import default_db

    short = targets.short_id(session_id)
    if not (terminal.is_tty(sys.stdin) and terminal.is_tty(sys.stdout)):
        return emit_error("Nothing was deleted: deleting is for good, and nobody can be asked here.", code=2,
                          hint=f"openprogram sessions delete {short} --yes")
    pen = terminal.style(sys.stdout)
    count = sum(1 for _ in default_db().get_branch_ids(session_id))
    with_them = f" and its {count} message{'s' if count != 1 else ''}" if count else ""
    print(f'Delete "{_title(session_id)}"{with_them} for good?')
    print(f"  {pen.dim('To hide it instead:')} {pen.bold(f'openprogram sessions archive {short}')}\n")
    try:
        answer = input("Type yes to delete: ")
    except (EOFError, KeyboardInterrupt):
        print()
        answer = ""
    if answer.strip().lower() == "yes":
        return None
    terminal.say("idle", "Kept. Nothing was deleted.")
    return 1


def _cmd_session_delete(session_id: str, *, force: bool = False, as_json: bool = False, yes: bool = False) -> int:
    """Delete a chat session permanently, once the user said yes.

    ``yes`` (``--yes``) is that answer given in advance: a script, and
    ``--json``, must. ``force`` deletes although a run is active.

    A running Worker does the delete: its session index lives in memory
    and would write a row deleted by this process back into the list.
    Without one the store deletes it here.
    """
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint
    from openprogram.runtime.context.session_database import default_db

    try:
        resolve_backend_endpoint()
    except OwnerAuthError:
        worker = False
    else:
        worker = True
    if not worker and default_db().get_session(session_id) is None:
        return emit_error(f"Session {session_id!r} not found", as_json=as_json)
    if not force and _session_has_active_run(session_id):
        return emit_error(
            f"Session {session_id!r} has an active run; pass --force to delete anyway",
            as_json=as_json,
        )
    if not yes:
        if as_json:
            return emit_error("Deleting is for good: pass --yes with --json", as_json=True, code=2)
        stop = _confirm_delete(session_id)
        if stop is not None:
            return stop
    if worker:
        from .execution import _worker_request
        status, payload = _worker_request("POST", "/api/sessions/delete", {"session_id": session_id})
        if status == 404:
            return emit_error(f"Session {session_id!r} not found", as_json=as_json)
        if status != 200:
            return emit_error(f"Worker refused the delete: {payload}", as_json=as_json)
    else:
        default_db().delete_session(session_id)
        try:
            from openprogram.runtime.agent_registry import session_aliases as _sa
            _sa.detach_session(session_id)
        except Exception:  # noqa: BLE001 - best-effort cleanup on CLI delete
            _log.debug("channel aliases not cleared for deleted session %s", session_id, exc_info=True)
    if as_json:
        emit_json({"deleted": True, "session_id": session_id})
    else:
        terminal.say("done", "Deleted." if not yes else f"Deleted session {session_id}")
    return 0


def _cmd_session_search(
    query: str,
    *,
    session_id: str | None = None,
    agent_id: str | None = None,
    limit: int = 20,
    as_json: bool = False,
    archived: bool = False,
) -> int:
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    needle = query.strip()
    if not needle:
        return emit_error("Search query cannot be empty", as_json=as_json, code=2)

    msg_matches = db.search_messages(needle, session_id=session_id, agent_id=agent_id, limit=limit)
    title_matches: list[dict] = []
    if session_id is None:
        lowered = needle.lower()
        for sess in db.list_sessions(agent_id=agent_id, include_archived=archived, limit=500):
            title = (sess.get("title") or "").strip()
            if lowered in title.lower():
                title_matches.append(sess)
            if len(title_matches) >= limit:
                break

    payload = {
        "query": needle,
        "title_matches": title_matches,
        "message_matches": msg_matches,
    }
    if as_json:
        emit_json(payload)
        return 1 if payload.get("failed") else 0
    if not title_matches and not msg_matches:
        pen = terminal.style(sys.stdout)
        print(f'No conversation mentions "{needle}".')
        if not archived:
            print(f"  {pen.dim('Archived titles are left out. Look there too:')} {pen.bold('--archived')}")
        return 0
    if title_matches:
        rows = [[s.get("id", "?"), (s.get("title") or "").strip()[:70]] for s in title_matches]
        print("Session titles:")
        print(format_table(["session_id", "title"], rows))
    if msg_matches:
        if title_matches:
            print()
        rows = [
            [
                str(m.get("session_id", "?")),
                str(m.get("msg_id") or m.get("id") or "?"),
                str(m.get("role") or "?"),
                " ".join(str(m.get("snippet") or m.get("content") or "").split())[:70],
            ]
            for m in msg_matches
        ]
        print("Messages:")
        print(format_table(["session_id", "msg_id", "role", "excerpt"], rows))
    return 0


def _cmd_session_move(session_id: str, project_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.project import project_store as ps
    from openprogram.state.store.project.relocate_node import record_move

    db = default_db()
    if db.get_session(session_id) is None:
        return emit_error(f"Session {session_id!r} not found", as_json=as_json)
    target = ps.get_project(project_id)
    if target is None:
        return emit_error(f"Project {project_id!r} not found", as_json=as_json)
    if _session_has_active_run(session_id):
        return emit_error(f"Session {session_id!r} has an active run; wait for it to finish", as_json=as_json)

    old_proj = ps.project_for_session(session_id)
    try:
        result = db.move_session(session_id, project_id)
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)

    if result.get("moved"):
        record_move(
            db,
            session_id,
            old_project_id=old_proj.id if old_proj is not None else "",
            new_project_id=target.id,
            old_name=old_proj.name if old_proj is not None else "",
            new_name=target.name,
        )
    if as_json:
        emit_json({"session_id": session_id, **result})
    elif result.get("moved"):
        print(f"Moved session {session_id} -> project {target.name} ({target.id})")
    else:
        print(f"Session {session_id} is already in project {target.name} ({target.id})")
    return 0


def _cmd_session_settings(args) -> int:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.session_settings.session_config import (
        resolve_branch_settings,
        save_session_run_config,
    )

    as_json = bool(getattr(args, "json", False))
    session_id = args.session_id
    db = default_db()
    row = db.get_session(session_id)
    if row is None:
        return emit_error(f"Session {session_id!r} not found", as_json=as_json)

    branch_id = getattr(args, "branch", None)
    cfg_kwargs: dict = {}
    if getattr(args, "agent", None) is not None:
        cfg_kwargs["agent_id"] = args.agent
    if getattr(args, "permission_mode", None) is not None:
        cfg_kwargs["permission_mode"] = args.permission_mode
    if getattr(args, "effort", None) is not None:
        cfg_kwargs["thinking_effort"] = args.effort
    sandbox = getattr(args, "sandbox", None)
    if sandbox is not None:
        cfg_kwargs["sandbox_enabled"] = (sandbox == "on")
    web_search = getattr(args, "web_search", None)
    if web_search is not None:
        cfg_kwargs["web_search"] = (web_search == "on")
    fast = getattr(args, "fast", None)
    if fast is not None:
        cfg_kwargs["service_tier"] = "fast" if fast == "on" else "default"

    if cfg_kwargs:
        save_session_run_config(session_id, branch_id=branch_id, **cfg_kwargs)

    session_updates: dict = {}
    if getattr(args, "harness", None) is not None:
        session_updates["harness"] = args.harness
    if getattr(args, "harness_agent", None) is not None:
        session_updates["harness_agent"] = args.harness_agent
    prov, mod_id = _parse_optional_model_spec(getattr(args, "model", None))
    if prov is not None:
        session_updates["provider_override"] = prov
    if mod_id is not None:
        session_updates["model_override"] = mod_id
    if session_updates:
        db.update_session(session_id, **session_updates)

    refreshed = db.get_session(session_id) or row
    resolved = resolve_branch_settings(session_id, branch_id=branch_id, row=refreshed)
    payload = {
        "session_id": session_id,
        "branch_id": resolved.branch_id,
        "harness": refreshed.get("harness") or "openprogram",
        "harness_agent": refreshed.get("harness_agent"),
        "provider_override": refreshed.get("provider_override"),
        "model_override": refreshed.get("model_override"),
        "values": resolved.values,
        "sources": resolved.sources,
    }
    if as_json:
        emit_json(payload)
        return 1 if payload.get("failed") else 0
    rows = [[k, repr(v), resolved.sources.get(k, "-")] for k, v in sorted(resolved.values.items())]
    rows.append(["harness", str(payload["harness"]), "session"])
    if payload["model_override"] or payload["provider_override"]:
        rows.append([
            "model",
            f"{payload['provider_override'] or '-'}/{payload['model_override'] or '-'}",
            "session",
        ])
    print(format_table(["setting", "value", "source"], rows))
    return 0


def _cmd_session_branches(args, parser) -> int:
    from openprogram.interfaces.server.routes.sessions import (
        list_branches_summary,
        resolve_session_by_id_or_title,
    )
    from openprogram.runtime.context.session_database import default_db

    verb = getattr(args, "branches_verb", None)
    as_json = bool(getattr(args, "json", False))
    if not verb:
        parser.print_commands()
        return 2

    if verb == "list":
        archived = bool(getattr(args, "archived", False))
        payload: dict[str, Any] | None = None
        endpoint = _try_worker_endpoint()
        if endpoint is not None:
            qs = urllib.parse.urlencode(
                {"target": args.session_id, "archived": "true" if archived else "false"}
            )
            code, resp = _worker_http(endpoint, "GET", f"/api/sessions/cross/branches?{qs}")
            if code == 200 and isinstance(resp, dict):
                payload = resp
            elif code == 404 and isinstance(resp, dict):
                return emit_error(str(resp.get("error") or f"Session {args.session_id!r} not found"), as_json=as_json)

        if payload is None:
            payload, err = list_branches_summary(default_db(), args.session_id, archived=archived)
            if err or payload is None:
                return emit_error(err or f"Session {args.session_id!r} not found", as_json=as_json)

        if as_json:
            emit_json(payload)
            return 0
        branches = payload.get("branches") or []
        if not branches:
            print("No archived branches." if archived else "No branches.")
            return 0
        sid = payload.get("session_id") or args.session_id
        rows = [
            [
                "*" if b.get("active") else "",
                str(b.get("address") or f"{sid}:{b.get('head_msg_id', '?')}"),
                f"«{b['name']}»" if b.get("name") else "-",
                str(b.get("turn_count", 0)),
                str(b.get("preview") or "")[:60],
            ]
            for b in branches
        ]
        print(format_table(["active", "address", "name", "turns", "preview"], rows))
        return 0

    db = default_db()
    sess_row, sess_err = resolve_session_by_id_or_title(db, args.session_id, include_archived=True)
    if sess_err or sess_row is None:
        return emit_error(sess_err or f"Session {args.session_id!r} not found", as_json=as_json)
    session_id = str(sess_row["id"])

    if verb == "checkout":
        msg_id = args.msg_id
        if not db.message_exists(session_id, msg_id):
            return emit_error(f"Message {msg_id!r} not found in session {session_id!r}", as_json=as_json)
        db.set_head(session_id, msg_id)
        if as_json:
            emit_json({"session_id": session_id, "head_id": msg_id})
        else:
            print(f"Checked out {msg_id} in session {session_id}")
        return 0

    if verb == "rename":
        head_msg_id = args.head_msg_id
        if not db.message_exists(session_id, head_msg_id):
            return emit_error(f"Branch head {head_msg_id!r} not found in session {session_id!r}", as_json=as_json)
        name = args.name.strip()
        if not name:
            return emit_error("Branch name cannot be empty", as_json=as_json, code=2)
        db.set_branch_name(session_id, head_msg_id, name, name_locked=True)
        if as_json:
            emit_json({"session_id": session_id, "head_msg_id": head_msg_id, "name": name})
        else:
            print(f"Renamed branch {head_msg_id} -> {name!r}")
        return 0

    if verb == "delete":
        head_msg_id = args.head_msg_id
        try:
            tail = db.branch_tail(session_id, head_msg_id)
        except ValueError as exc:
            return emit_error(str(exc), as_json=as_json)
        start_id = tail.get("start") or head_msg_id
        deleted = db.delete_branch_tail(session_id, str(start_id))
        if as_json:
            emit_json({"session_id": session_id, "head_msg_id": head_msg_id, "deleted": deleted})
        else:
            print(f"Deleted branch {head_msg_id} ({deleted} node(s))")
        return 0

    if verb == "fork":
        msg_id = args.msg_id
        if not db.message_exists(session_id, msg_id):
            return emit_error(f"Message {msg_id!r} not found in session {session_id!r}", as_json=as_json)
        from openprogram.runtime.context.session_dag.branch_session import branch_session
        try:
            new_sid = branch_session(session_id, msg_id, title=getattr(args, "title", None))
        except Exception as exc:
            return emit_error(str(exc), as_json=as_json)
        if as_json:
            emit_json({"source_session_id": session_id, "msg_id": msg_id, "new_session_id": new_sid})
        else:
            print(f"Forked session {session_id}@{msg_id} -> {new_sid}")
        return 0

    parser.print_commands()
    return 2
