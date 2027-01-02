"""``openprogram sessions`` handlers."""
from __future__ import annotations

import http.client
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import current, said, tr
from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table
from openprogram.interfaces.cli.commands.conversations import session_receipts, targets

_log = logging.getLogger(__name__)


def _try_worker_endpoint():
    """Return the verified running Worker endpoint, or None when stopped."""
    from openprogram.host.security.backend_endpoint import OwnerAuthError
    from openprogram.host.worker.ports import resolve_optional_backend

    try:
        return resolve_optional_backend()
    except OwnerAuthError as exc:
        raise session_receipts.WorkerError(tr(f"Worker authentication failed. {exc}", f"Worker 身份验证失败。{exc}")) from exc


def _session_http(endpoint, method: str, path: str, body: dict | None = None, *, target: str = "",
                  query: dict | None = None, timeout: float = 120.0) -> dict:
    """Return only confirmed replies. The caller selects a transport once, before this call."""
    action = path.partition("?")[0].rsplit("/", 1)[-1]
    if query:
        path += "?" + urllib.parse.urlencode(query)
    code, payload = _worker_http(endpoint, method, path, body, timeout=timeout)
    return session_receipts.checked(action, code, payload, target=target, request=query or body)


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
        # What the Worker says to a person comes back in this command's language.
        "Accept-Language": current(),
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
        try:
            payload = json.loads(exc.read().decode("utf-8", errors="replace"))
        except (ValueError, OSError, http.client.HTTPException):
            payload = None
        return exc.code, payload
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException):
        return 0, None


@session_receipts.report_errors(exit_on_error=True)
def _cmd_session_archive(session_id: str, archived: bool) -> None:
    """Set or clear a chat session's archive flag.

    Archiving hides the session from the default list without deleting
    anything — ``unarchive`` puts it straight back, and the session's
    last-activity time is untouched either way. A running worker does the
    write, so its live session list and every open window update too;
    without one the flag is set in the store.
    """
    from openprogram.runtime.context.session_database import default_db
    verb = tr("Archived", "已归档") if archived else tr("Unarchived", "已取消归档")
    endpoint = _try_worker_endpoint()
    if endpoint is None:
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
        _session_http(
            endpoint, "POST", "/api/sessions/archive" if archived else "/api/sessions/unarchive",
            {"session_id": session_id}, target=session_id,
        )
        found = True
    if not found:
        print(tr(f"[error] no session {session_id!r} found.", f"[错误] 没有对话 {session_id!r}。"))
        sys.exit(1)
    print(tr(f"{verb} session {session_id}", f"{verb}对话 {session_id}"))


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
        print(tr("No active sessions.", "没有等待回答的对话。"))
        return
    print(tr(f"Active sessions ({len(sessions)}):\n", f"等待回答的对话（{len(sessions)}）：\n"))
    for s in sessions:
        sid = s.get("session_id", "?")
        q = s.get("question", "?")
        status = s.get("status", "?")
        print(f"  {sid}  [{status}]  {q[:80]}")
    print(tr("\nResume with: agentic resume <session_id> \"your answer\"",
             "\n回答并继续：agentic resume <session_id> \"你的回答\""))


def _cmd_sessions_export(session_id, export_format="md", output=None):
    """Write a session out as a shareable Markdown, HTML or PDF file."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.session.reading.export import export_session

    store = default_db()
    row = store.get_session(session_id)
    if row is None:
        print(tr(f"[error] no session {session_id!r} found.", f"[错误] 没有对话 {session_id!r}。"), file=sys.stderr)
        sys.exit(1)
    if row.get("private"):
        print(tr("[error] a private chat is not exported.", "[错误] 私密对话不能导出。"), file=sys.stderr)
        sys.exit(1)

    target = Path(output) if output else Path(f"{session_id}.{export_format}")
    if target.is_dir():
        target = target / f"{session_id}.{export_format}"
    from openprogram.interfaces.cli.commands.conversations.shares import own_language
    from openprogram.operations.sharing.conversation_files import EmbeddedPictures

    page = {"store": store, "language": own_language(), "file_address": EmbeddedPictures(session_id)}
    if export_format == "pdf":
        from openprogram.host.resources.page_pdf import print_pdf

        try:
            document = print_pdf(export_session(session_id, "html", opened=True, **page))
        except (OSError, RuntimeError) as exc:
            print(tr("[error] ", "[错误] ") + said(exc), file=sys.stderr)
            sys.exit(1)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(document)
    else:
        document = export_session(session_id, export_format, **page)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(document, encoding="utf-8")
    print(tr(f"Exported session {session_id} → {target}", f"已导出对话 {session_id} → {target}"))


_IMPORT_BATCH = 8
#: What an import finds, would do and did, in Chinese; in English the code is its own word.
_IMPORT_ZH = {"new": "新对话", "updated": "有新内容", "imported": "已导入", "unchecked": "未检查", "create": "新建", "append": "追加",
              "fail": "失败", "created": "已新建", "appended": "已追加", "unchanged": "无变化", "empty": "无内容", "failed": "失败"}


def _import_word(code: str, width: int = 0) -> str:
    word = tr(code, _IMPORT_ZH.get(code, code))
    return " " * (width - terminal.cells(word)) + word


@session_receipts.report_errors(exit_on_error=True)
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

    if import_from not in ("all", *ext.AGENTS):
        _import_from_acp_agent(import_from, paths, since_days, list_only, dry_run)
        return
    agents = list(ext.AGENTS) if import_from == "all" else [import_from]
    since = time.time() - since_days * 86400 if since_days else None
    rows = ext.list_candidates(agents, since=since)
    if paths:
        wanted = {str(Path(p).expanduser().resolve()): p for p in paths}
        rows = [r for r in rows if str(Path(r["path"]).resolve()) in wanted]
        found = {str(Path(r["path"]).resolve()) for r in rows}
        for resolved, given in wanted.items():
            if resolved not in found:
                labels = tr(" or ", " 或 ").join(ext.AGENT_LABELS[a] for a in agents)
                print(tr(f"[warn] not a {labels} conversation: {given}", f"[警告] 不是 {labels} 的对话：{given}"), file=sys.stderr)
    if list_only:
        if not rows:
            print(tr("No Claude Code or Codex conversations found.", "没有找到 Claude Code 或 Codex 的对话。"))
            return
        print(tr(f"{len(rows)} conversation(s):\n", f"{len(rows)} 个对话：\n"))
        for r in rows:
            day = time.strftime("%Y-%m-%d", time.localtime(r["updated_at"]))
            print(f"  [{_import_word(r['state'], 8)}] {r['agent_label']:<11} {day}  {r['title'][:60]}")
        return
    pending = [r for r in rows if r["state"] in ("new", "updated")]
    if not pending:
        print(tr("Nothing new to import.", "没有新内容可以导入。"))
        return
    todo = [r["path"] for r in pending]
    if dry_run:
        # Decided the way the import decides (a rewound source is a new
        # conversation, a source with no reply is skipped), read only.
        plans = [p for p in ext.plan_imports(agents, paths=todo)
                 if p["status"] in ("created", "appended", "failed")]
        if not plans:
            print(tr("Nothing new to import.", "没有新内容可以导入。"))
            return
        days = {r["path"]: r["updated_at"] for r in rows}
        labels = {r["path"]: r["agent_label"] for r in rows}
        print(tr(f"Would import {len(plans)} conversation(s); nothing was imported:\n",
                 f"将导入 {len(plans)} 个对话，尚未导入任何内容：\n"))
        for p in plans:
            action = {"created": "create", "appended": "append"}.get(p["status"], "fail")
            day = time.strftime("%Y-%m-%d", time.localtime(days.get(p["path"], 0)))
            extra = (tr(": ", "：") + str(p.get("error")) if p["status"] == "failed"
                     else tr(f"  (+{p['turns_added']} turns)", f"  （+{p['turns_added']} 轮）"))
            print(f"  {_import_word(action, 6)}  {labels.get(p['path'], p['agent']):<11} {day}  {p['title'][:60]}{extra}")
            print(f"          {p['path']}")
        return

    endpoint = _try_worker_endpoint()
    if endpoint is None:
        def run(batch):
            return ext.import_transcripts(agents, paths=batch)
    else:
        def run(batch):
            payload = _session_http(endpoint, "POST", "/api/sessions/import", {"agents": agents, "paths": batch})
            return payload["results"]

    _import_batches(todo, run)


def _import_from_acp_agent(harness, ids, since_days, list_only, dry_run):
    """Import the conversations an ACP agent keeps itself, or list them; the agent is started for it."""
    from openprogram.runtime.harnesses.acp import history

    try:
        rows = history.list_sessions(harness)
    except history.HistoryError as exc:
        hint = (tr(" `openprogram harnesses list` shows the IDs.", " 可用的 ID 见 `openprogram harnesses list`。")
                if exc.code == "unknown_harness" else "")
        print(f"{said(exc)}{hint}", file=sys.stderr)
        sys.exit(1)
    if since_days:
        # One without a time may be as new as any.
        rows = [r for r in rows if not r["updated_at"] or r["updated_at"] >= time.time() - since_days * 86400]
    if ids:
        for missing in sorted(set(ids) - {r["source_id"] for r in rows}):
            print(tr(f"[warn] not one of its conversations: {missing}", f"[警告] 不是它的对话：{missing}"), file=sys.stderr)
        rows = [r for r in rows if r["source_id"] in ids]
    pending = [r for r in rows if r["state"] in ("new", "updated", "unchecked")]
    if list_only or dry_run:
        shown = rows if list_only else pending
        if not shown:
            print(tr("No conversations found.", "没有找到对话。") if list_only else tr("Nothing new to import.", "没有新内容可以导入。"))
            return
        print(tr(f"{len(shown)} conversation(s){'' if list_only else ' would be imported; nothing was'}:\n",
                 f"{len(shown)} 个对话{'' if list_only else '将被导入，尚未导入任何内容'}：\n"))
        for r in shown:
            day = time.strftime("%Y-%m-%d", time.localtime(r["updated_at"])) if r["updated_at"] else "-"
            print(f"  [{_import_word(r['state'], 8)}] {day:<10}  {r['title'][:60]}  {r['source_id']}")
        if any(r["state"] == "unchecked" for r in shown):
            print(tr("\nunchecked: the agent does not say when it was last active. An import reads it and adds what is new.",
                     "\n未检查：该 Agent 没有说明对话最近何时活动。导入时会读取它并添加新内容。"))
        return
    if not pending:
        print(tr("Nothing new to import.", "没有新内容可以导入。"))
        return
    endpoint = _try_worker_endpoint()

    def run(batch):
        if endpoint is None:
            return history.import_sessions(harness, batch)
        return _session_http(endpoint, "POST", f"/api/harnesses/{harness}/sessions/import", {"ids": batch})["results"]
    _import_batches([r["source_id"] for r in pending], run)


def _import_batches(todo, run):
    """Import ``todo`` a few at a time through ``run`` and say what became of each."""
    counts: dict[str, int] = {}
    for i in range(0, len(todo), _IMPORT_BATCH):
        for r in run(todo[i:i + _IMPORT_BATCH]):
            counts[r["status"]] = counts.get(r["status"], 0) + 1
            if r["status"] in ("created", "appended"):
                print(f"  {_import_word(r['status'], 8)}  {r['title'][:60]}  "
                      + tr(f"(+{r['turns_added']} turns)", f"（+{r['turns_added']} 轮）"))
            elif r["status"] == "failed":
                print(f"  {_import_word('failed', 8)}  {r['title'][:60]}{tr(': ', '：')}{r.get('error')}", file=sys.stderr)
    print("\n" + tr(", ", "，").join(tr(f"{n} {s}", f"{_import_word(s)} {n} 个") for s, n in sorted(counts.items())))
    if counts.get("failed"):
        sys.exit(1)


def _session_has_active_run(session_id: str) -> bool:
    """Return True if any job/execution on ``session_id`` appears active."""
    from openprogram.state.store.record import old_form
    from openprogram.state.store.record.record import conversations_root

    try:
        if old_form.is_old(conversations_root(), session_id):
            return False        # nothing of this program ran in it, and to look would convert it
        from openprogram.runtime.execution import default_store

        return bool(default_store().list_nonterminal(session_id=session_id))
    except Exception:
        _log.warning("Could not verify active runs for session %s", session_id, exc_info=True)
        return True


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
        return emit_error(tr(f"Session {session_id!r} not found", f"没有对话 {session_id!r}"), as_json=as_json)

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

    archived = bool(row.get("archived"))
    for name, value in (
        ("ID:", row.get("id", session_id)),
        (tr("Title:", "标题："), (row.get("title") or "").strip() or tr("(untitled)", "（无标题）")),
        ("Agent:", row.get("agent_id", "main")),
        (tr("Project:", "项目："), project.name + f" ({project.id})" if project is not None else "-"),
        ("Harness:", row.get("harness") or "openprogram"),
        (tr("Messages:", "消息："), len(messages)),
        ("Head:", row.get("head_id") or "-"),
        (tr("Archived:", "已归档："), tr(str(archived), "是" if archived else "否")),
    ):
        print(f"{terminal.fit(name, 11)} {value}")
    if settings.values:
        print(tr("Settings:", "设置："))
        for key in sorted(settings.values):
            print(f"  {key:<24} {settings.values[key]!r}  ({settings.sources.get(key, '-')})")
    return 0


@session_receipts.report_errors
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
    if endpoint is not None:
        resolved_cwd = str(Path(cwd).expanduser().resolve()) if cwd else None
        if cwd and not Path(cwd).expanduser().is_dir():
            return emit_error(tr(f"Working directory {cwd!r} does not exist or is not a directory",
                                 f"工作目录 {cwd!r} 不存在，或不是文件夹"), as_json=as_json)
        created = _session_http(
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
    else:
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
            return emit_error(said(err or "") or tr("Failed to create session", "无法创建对话"), as_json=as_json)

    sid = created.get("id", "?")
    if as_json:
        emit_json(created)
    else:
        print(
            f"{tr('Created session', '已创建对话')} {sid} "
            f"(agent={created.get('agent_id') or agent}, "
            f"harness={created.get('harness') or 'openprogram'}, "
            f"project={created.get('project_id') or '-'})"
        )
    return 0


@session_receipts.report_errors
def _cmd_session_send(args, parser) -> int:
    from openprogram.interfaces.cli.commands.conversations.chat import _cmd_cli_chat
    from openprogram.interfaces.cli.print_mode import print_turn
    from openprogram.interfaces.cli.print_mode.print_input import PromptInputError, resolve_prompt
    from openprogram.runtime.context.session_database import default_db

    as_json = bool(getattr(args, "json", False)) or getattr(args, "send_output_format", None) in ("json", "stream-json")
    wait_reply = bool(getattr(args, "wait_reply", True))
    timeout = min(3600, int(getattr(args, "timeout", 300)))
    if wait_reply and timeout < 1:
        parser.error(tr("--timeout must be a positive number of seconds", "--timeout 必须是大于 0 的秒数"))
    raw_prompt = getattr(args, "prompt", None)
    if raw_prompt is None:
        raw_prompt = "-"
    try:
        prompt_text = resolve_prompt(raw_prompt)
    except PromptInputError as exc:
        parser.error(said(exc))
        return 2

    target = getattr(args, "session_id", "")
    from_session = getattr(args, "from_session", None)
    steer = bool(getattr(args, "steer", False))
    standalone = bool(getattr(args, "send_standalone", False))
    output = getattr(args, "send_output_format", None)
    stream = output == "stream-json"
    # Streaming uses the print relay, which owns its endpoint decision.
    endpoint = None if standalone or stream else _try_worker_endpoint()
    if endpoint is None:
        # A print turn can only resume a whole session and deliver an ordinary prompt.
        if from_session or steer or not wait_reply or ":" in target:
            return emit_error(tr(
                "Sending to a branch or using --from, --steer or --no-wait requires the Worker "
                "without --standalone or --output-format stream-json.",
                "发送到分支，或使用 --from、--steer 或 --no-wait 时，需要正在运行的 Worker，"
                "且不能使用 --standalone 或 --output-format stream-json。"), as_json=as_json,
            )
        from openprogram.interfaces.server.routes.sessions import _session_meta
        from openprogram.runtime.conversation.peer_agents.addressing import addressable_conversation

        row = _session_meta(default_db(), target)
        if not row or row.get("id") != target or not addressable_conversation(row):
            return emit_error(tr(f"Print turns require an active session ID. Check {target!r}.",
                                 f"单次提示词需要一个活动对话的 ID。请检查 {target!r}。"), as_json=as_json)
        options: dict[str, Any] = {"wait_timeout": timeout}
        if standalone or not stream:
            options["standalone"] = True
        if output or as_json:
            options["output_format"] = output or "json"
        model_arg = getattr(args, "model", None)
        if model_arg:
            try:
                provider, model_id = print_turn.parse_model(model_arg)
            except ValueError as exc:
                parser.error(said(exc))
                return 2
            options["model"] = f"{provider}/{model_id}"
        for key in ("effort", "permission_mode"):
            if getattr(args, key, None):
                options[key] = getattr(args, key)
        try:
            _cmd_cli_chat(oneshot=prompt_text, resume=target, tui=False, **options)
        except SystemExit as exc:
            # Print mode already emitted its terminal record. Return its exit
            # code to the sessions dispatcher without printing a second one.
            if not isinstance(exc.code, int):
                raise
            return exc.code
        return 0

    if any(getattr(args, key, None) for key in ("model", "effort", "permission_mode")):
        return emit_error(tr("Use --standalone for model, effort or permission overrides.",
                             "要指定模型、思考强度或权限，请加 --standalone。"), as_json=as_json)
    effective_from = from_session or (os.environ.get("OPENPROGRAM_SESSION_ID") or "").strip() or None
    resp = _session_http(
        endpoint, "POST", "/api/sessions/cross/send",
        {"to": target, "message": prompt_text, "from_session": effective_from,
         "wait": wait_reply, "steer": steer, "timeout": timeout},
        target=target, timeout=float(timeout + 30) if wait_reply else 30.0,
    )
    if as_json:
        emit_json(resp)
    elif not wait_reply and terminal.is_tty(sys.stdout):
        where = resp["target_session_id"]
        terminal.say("done", tr(f"Sent to {_title(where)}. It goes on.", f"已发送到“{_title(where)}”，运行会继续。"),
                     hint=f"openprogram sessions watch {resp['execution_id']}")
    elif resp.get("failed") or resp.get("timed_out"):
        error = resp.get("error") or ""
        print(f"[{resp['status']}] execution_id={resp['execution_id']} {tr(error, resp.get('error_zh') or error)}".rstrip())
    elif resp.get("reply"):
        print(resp["reply"])
    elif resp.get("output"):
        print(resp["output"])
    else:
        print(f"[{resp['status']}] execution_id={resp['execution_id']} target={resp['target_session_id']}")
    return 1 if resp.get("failed") or resp.get("timed_out") else 0


@session_receipts.report_errors
def _cmd_session_read(args) -> int:
    as_json = bool(getattr(args, "json", False))
    target = getattr(args, "target", "")
    head_id = getattr(args, "head_id", None)
    start_turn = int(getattr(args, "start_turn", 0) or 0)
    end_turn = int(getattr(args, "end_turn", 0) or 0)
    last = getattr(args, "last", None)
    no_tools = bool(getattr(args, "no_tools", False))
    max_chars = int(getattr(args, "max_chars", 60000) or 60000)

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
        payload = _session_http(endpoint, "GET", "/api/sessions/cross/read", target=target, query=params)
    else:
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
            return targets.missing(target, err or tr(f"Target {target!r} not found",
                                                     f"没有目标 {target!r}"), as_json=as_json, partial=True)

    if as_json:
        emit_json(payload)
        return 1 if payload.get("failed") else 0
    if payload.get("kind") == "execution":
        print(
            f"{tr('Execution:', '执行：')} {payload.get('execution_id')}  "
            f"[{payload.get('status')}]  session={payload.get('session_id') or '-'}"
        )
        if payload.get("output"):
            print(payload["output"])
        return 1 if payload.get("failed") else 0
    print(payload.get("transcript") or "")
    return 0


@session_receipts.report_errors
def _cmd_session_stop(args) -> int:
    as_json = bool(getattr(args, "json", False))
    target = getattr(args, "target", "")
    archive = bool(getattr(args, "archive", False))
    reason = str(getattr(args, "reason", "") or "")

    endpoint = _try_worker_endpoint()
    if endpoint is None:
        return emit_error(tr("Stopping a run requires a running Worker.",
                             "停止运行需要正在运行的 Worker。"), as_json=as_json, hint="openprogram restart")
    payload = _session_http(
        endpoint, "POST", "/api/sessions/cross/stop",
        {"target": target, "archive": archive, "reason": reason}, target=target,
    )
    stopped = payload.get("stopped") or payload.get("stopped_count") or payload.get("discarded_inbox")
    if as_json:
        emit_json(payload)
    else:
        ident = payload.get("execution_id") or payload["session_id"]
        if payload["kind"] == "branch":
            ident = f"{ident}:{payload['head_id']}"
        note = tr(" (archived)", "（已归档）") if payload["archived"] else ""
        print(tr(f"Stop requested for {ident}{note}", f"已请求停止 {ident}{note}") if stopped
              else tr(f"No active run for {ident}{note}", f"{ident} 没有正在进行的运行{note}"))
    return 0 if stopped or (archive and payload["archived"]) else 1


@session_receipts.report_errors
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
            return emit_error(tr(f"Working directory {cwd!r} does not exist or is not a directory",
                                 f"工作目录 {cwd!r} 不存在，或不是文件夹"), as_json=as_json)
        resolved_cwd = str(expanded.resolve())

    endpoint = _try_worker_endpoint()
    if endpoint is not None:
        resp = _session_http(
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
            target=target,
        )
        if as_json:
            emit_json(resp)
        else:
            changes = ", ".join(resp["changes"]) or tr("no changes", "没有更改")
            print(tr(f"Updated session {resp['session_id']} ({changes})", f"已更新对话 {resp['session_id']}（{changes}）"))
        return 0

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
        return emit_error(said(err or "") or tr(f"Failed to update {target!r}", f"无法更新 {target!r}"), as_json=as_json)
    if as_json:
        emit_json(payload)
    else:
        changes = ", ".join(payload.get("changes") or ()) or tr("no changes", "没有更改")
        print(tr(f"Updated session {payload.get('session_id', target)} ({changes})",
                 f"已更新对话 {payload.get('session_id', target)}（{changes}）"))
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
        return emit_error(str(payload.get("error") or tr("Merge failed", "合并失败")), as_json=as_json, code=code)
    if as_json:
        emit_json(payload)
    else:
        print(
            f"{tr('Merged into', '已合并到')} {payload.get('session_id') or target} -> "
            f"{payload.get('target_assistant_id') or '-'}"
        )
        if payload.get("final_text"):
            print(payload["final_text"])
    return 0


def _cmd_session_rename(session_id: str, title: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.context.session_database import default_db

    db = default_db()
    if db.get_session(session_id) is None:
        return emit_error(tr(f"Session {session_id!r} not found", f"没有对话 {session_id!r}"), as_json=as_json)
    clean_title = title.strip()
    if not clean_title:
        return emit_error(tr("Title cannot be empty", "标题不能为空"), as_json=as_json, code=2)
    db.update_session(session_id, title=clean_title, _user_titled=True)
    from openprogram.runtime.harnesses.archive_sync import schedule_sync
    schedule_sync(session_id, title=clean_title)
    updated = db.get_session(session_id) or {"id": session_id, "title": clean_title}
    if as_json:
        emit_json(updated)
    else:
        print(tr(f"Renamed session {session_id} -> {clean_title!r}", f"已重命名对话 {session_id} -> {clean_title!r}"))
    return 0


def _title(session_id: str) -> str:
    """What to call a conversation in a sentence."""
    from openprogram.runtime.context.session_database import default_db

    db, id = default_db(), session_id.partition(":")[0]
    listed = db.listed_session(id) or {}
    row = listed if listed.get("old_form") else db.get_session_meta(id) or {}
    return targets.title_of(row) if row.get("title") or row.get("preview") else session_id


def _confirm_delete(session_id: str) -> int | None:
    """Ask before a conversation is gone for good; an exit code stops here."""
    from openprogram.runtime.context.session_database import default_db

    short = targets.short_id(session_id)
    if not (terminal.is_tty(sys.stdin) and terminal.is_tty(sys.stdout)):
        return emit_error(tr("Nothing was deleted: deleting is for good, and nobody can be asked here.",
                             "没有删除任何内容：删除后无法恢复，而这里无法询问你。"), code=2,
                          hint=f"openprogram sessions delete {short} --yes")
    pen = terminal.style(sys.stdout)
    db = default_db()
    is_old = bool((db.listed_session(session_id) or {}).get("old_form"))        # to count its messages would convert it
    count = 0 if is_old else sum(1 for _ in db.get_branch_ids(session_id))
    with_them = tr(f" and its {count} message{'s' if count != 1 else ''}", f"及其 {count} 条消息") if count else ""
    print(tr(f'Delete "{_title(session_id)}"{with_them} for good?', f"永久删除“{_title(session_id)}”{with_them}？"))
    print(f"  {pen.dim(tr('To hide it instead:', '如果只想隐藏它：'))} {pen.bold(f'openprogram sessions archive {short}')}\n")
    try:
        answer = input(tr("Type yes to delete: ", "输入 yes 确认删除："))
    except (EOFError, KeyboardInterrupt):
        print()
        answer = ""
    if answer.strip().lower() == "yes":
        return None
    terminal.say("idle", tr("Kept. Nothing was deleted.", "已保留，没有删除任何内容。"))
    return 1


@session_receipts.report_errors
def _cmd_session_delete(session_id: str, *, force: bool = False, as_json: bool = False, yes: bool = False) -> int:
    """Delete a chat session permanently, once the user said yes.

    ``yes`` (``--yes``) is that answer given in advance: a script, and
    ``--json``, must. ``force`` deletes although a run is active.

    A running Worker does the delete: its session index lives in memory
    and would write a row deleted by this process back into the list.
    Without one the store deletes it here.
    """
    from openprogram.runtime.context.session_database import default_db

    endpoint = _try_worker_endpoint()
    if endpoint is None and not default_db().is_there(session_id):
        return emit_error(tr(f"Session {session_id!r} not found", f"没有对话 {session_id!r}"), as_json=as_json)
    if not force and _session_has_active_run(session_id):
        return emit_error(
            tr(f"Session {session_id!r} has an active run; pass --force to delete anyway",
               f"对话 {session_id!r} 正在运行；仍要删除请加 --force"),
            as_json=as_json,
        )
    if not yes:
        if as_json:
            return emit_error("Deleting is for good: pass --yes with --json", as_json=True, code=2)
        stop = _confirm_delete(session_id)
        if stop is not None:
            return stop
    if endpoint is not None:
        _session_http(endpoint, "POST", "/api/sessions/delete", {"session_id": session_id}, target=session_id)
    else:
        if (default_db().listed_session(session_id) or {}).get("private"):
            from openprogram.interfaces.cli.print_mode import print_private
            print_private.delete_here(session_id)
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
        terminal.say("done", tr("Deleted.", "已删除。") if not yes else tr(f"Deleted session {session_id}", f"已删除对话 {session_id}"))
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
        return emit_error(tr("Search query cannot be empty", "搜索内容不能为空"), as_json=as_json, code=2)

    # A running Worker keeps the index up to date; a second process would only repeat its work.
    msg_matches = db.search_messages(needle, session_id=session_id, agent_id=agent_id, limit=limit,
                                     refresh=_try_worker_endpoint() is None)
    index_pending = db.unindexed_count(agent_id=agent_id, session_ids=None if session_id is None else [session_id])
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
        **({"index_pending": index_pending} if index_pending else {}),
    }
    if as_json:
        emit_json(payload)
        return 1 if payload.get("failed") else 0
    pen = terminal.style(sys.stdout)
    if index_pending:
        print(pen.dim(tr(f"Not searched yet, because they are still being indexed: {index_pending} conversation(s).",
                         f"有 {index_pending} 个对话仍在建立索引，尚未搜索。")))
    if not title_matches and not msg_matches:
        print(tr(f'No conversation mentions "{needle}".', f"没有对话提到“{needle}”。"))
        if not archived:
            print(f"  {pen.dim(tr('Archived titles are left out. Look there too:', '不包含已归档对话的标题。一并搜索：'))} {pen.bold('--archived')}")
        return 0
    if title_matches:
        rows = [[s.get("id", "?"), (s.get("title") or "").strip()[:70]] for s in title_matches]
        print(tr("Session titles:", "对话标题："))
        print(format_table(["session_id", tr("title", "标题")], rows))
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
        print(tr("Messages:", "消息："))
        print(format_table(["session_id", "msg_id", tr("role", "角色"), tr("excerpt", "摘录")], rows))
    return 0


def _cmd_session_move(session_id: str, project_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.project import project_store as ps
    from openprogram.state.store.project.relocate_node import record_move

    db = default_db()
    if db.get_session(session_id) is None:
        return emit_error(tr(f"Session {session_id!r} not found", f"没有对话 {session_id!r}"), as_json=as_json)
    target = ps.get_project(project_id)
    if target is None:
        return emit_error(tr(f"Project {project_id!r} not found", f"没有项目 {project_id!r}"), as_json=as_json)
    if _session_has_active_run(session_id):
        return emit_error(tr(f"Session {session_id!r} has an active run; wait for it to finish",
                             f"对话 {session_id!r} 正在运行；请等它完成"), as_json=as_json)

    old_proj = ps.project_for_session(session_id)
    try:
        result = db.move_session(session_id, project_id)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)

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
        print(tr(f"Moved session {session_id} -> project {target.name} ({target.id})",
                 f"已将对话 {session_id} 移到项目 {target.name}（{target.id}）"))
    else:
        print(tr(f"Session {session_id} is already in project {target.name} ({target.id})",
                 f"对话 {session_id} 已在项目 {target.name}（{target.id}）中"))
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
        return emit_error(tr(f"Session {session_id!r} not found", f"没有对话 {session_id!r}"), as_json=as_json)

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
    print(format_table([tr("setting", "设置"), tr("value", "值"), tr("source", "来源")], rows))
    return 0


@session_receipts.report_errors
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
        endpoint = _try_worker_endpoint()
        if endpoint is not None:
            qs = urllib.parse.urlencode(
                {"target": args.session_id, "archived": "true" if archived else "false"}
            )
            payload = _session_http(endpoint, "GET", f"/api/sessions/cross/branches?{qs}", target=args.session_id)
        else:
            payload, err = list_branches_summary(default_db(), args.session_id, archived=archived)
            if err or payload is None:
                return emit_error(said(err or "") or tr(f"Session {args.session_id!r} not found",
                                                        f"没有对话 {args.session_id!r}"), as_json=as_json)

        if as_json:
            emit_json(payload)
            return 0
        branches = payload.get("branches") or []
        if not branches:
            print(tr("No archived branches.", "没有已归档的分支。") if archived else tr("No branches.", "没有分支。"))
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
        print(format_table([tr("active", "当前"), tr("address", "地址"), tr("name", "名称"), tr("turns", "轮次"), tr("preview", "预览")], rows))
        return 0

    db = default_db()
    sess_row, sess_err = resolve_session_by_id_or_title(db, args.session_id, include_archived=True)
    if sess_err or sess_row is None:
        return emit_error(sess_err or tr(f"Session {args.session_id!r} not found",
                                         f"没有对话 {args.session_id!r}"), as_json=as_json)
    session_id = str(sess_row["id"])

    if verb == "checkout":
        msg_id = args.msg_id
        if not db.message_exists(session_id, msg_id):
            return emit_error(tr(f"Message {msg_id!r} not found in session {session_id!r}",
                                 f"对话 {session_id!r} 中没有消息 {msg_id!r}"), as_json=as_json)
        db.set_head(session_id, msg_id)
        if as_json:
            emit_json({"session_id": session_id, "head_id": msg_id})
        else:
            print(tr(f"Checked out {msg_id} in session {session_id}", f"对话 {session_id} 已切换到 {msg_id}"))
        return 0

    if verb == "rename":
        head_msg_id = args.head_msg_id
        if not db.message_exists(session_id, head_msg_id):
            return emit_error(tr(f"Branch head {head_msg_id!r} not found in session {session_id!r}",
                                 f"对话 {session_id!r} 中没有分支 {head_msg_id!r}"), as_json=as_json)
        name = args.name.strip()
        if not name:
            return emit_error(tr("Branch name cannot be empty", "分支名称不能为空"), as_json=as_json, code=2)
        db.set_branch_name(session_id, head_msg_id, name, name_locked=True)
        if as_json:
            emit_json({"session_id": session_id, "head_msg_id": head_msg_id, "name": name})
        else:
            print(tr(f"Renamed branch {head_msg_id} -> {name!r}", f"已重命名分支 {head_msg_id} -> {name!r}"))
        return 0

    if verb == "delete":
        head_msg_id = args.head_msg_id
        try:
            tail = db.branch_tail(session_id, head_msg_id)
        except ValueError as exc:
            return emit_error(said(exc), as_json=as_json)
        start_id = tail.get("start") or head_msg_id
        deleted = db.delete_branch_tail(session_id, str(start_id))
        if as_json:
            emit_json({"session_id": session_id, "head_msg_id": head_msg_id, "deleted": deleted})
        else:
            print(tr(f"Deleted branch {head_msg_id} ({deleted} node(s))", f"已删除分支 {head_msg_id}（{deleted} 个节点）"))
        return 0

    if verb == "fork":
        msg_id = args.msg_id
        if not db.message_exists(session_id, msg_id):
            return emit_error(tr(f"Message {msg_id!r} not found in session {session_id!r}",
                                 f"对话 {session_id!r} 中没有消息 {msg_id!r}"), as_json=as_json)
        from openprogram.runtime.context.session_dag.branch_session import branch_session
        try:
            new_sid = branch_session(session_id, msg_id, title=getattr(args, "title", None))
        except Exception as exc:
            return emit_error(said(exc), as_json=as_json)
        if as_json:
            emit_json({"source_session_id": session_id, "msg_id": msg_id, "new_session_id": new_sid})
        else:
            print(tr(f"Forked session {session_id}@{msg_id} -> {new_sid}",
                     f"已从对话 {session_id}@{msg_id} 创建分支对话 {new_sid}"))
        return 0

    parser.print_commands()
    return 2


def _fetch_bus_mcp_targets(endpoint, home: Path | None) -> tuple[str, list[dict[str, Any]]]:
    from openprogram.models.gateway.address import worker_base_url
    from openprogram.models.gateway.agents import bus_wiring

    if endpoint is not None and home is None:
        code, payload = _worker_http(endpoint, "GET", "/api/harnesses/bus-mcp")
        if code == 200 and isinstance(payload, dict) and isinstance(payload.get("targets"), list):
            return str(payload.get("base_url") or endpoint.base_url), list(payload["targets"])
    base = endpoint.base_url if endpoint is not None else worker_base_url(stable=True)
    return base, bus_wiring.list_bus_mcp_targets(base, home=home)


def _set_bus_mcp_target(
    endpoint,
    agent_id: str,
    *,
    enabled: bool,
    base_url: str,
    home: Path | None,
) -> dict[str, Any]:
    from openprogram.models.gateway.agents import bus_wiring

    target_id = bus_wiring.normalize_target_id(agent_id)
    if endpoint is not None and home is None:
        code, payload = _worker_http(
            endpoint,
            "PUT",
            f"/api/harnesses/{target_id}/bus-mcp",
            {"enabled": bool(enabled), "base_url": base_url},
        )
        if code == 200 and isinstance(payload, dict) and payload.get("agent_id"):
            return payload
        if code in (400, 404, 409) and isinstance(payload, dict) and payload.get("error"):
            raise RuntimeError(str(payload["error"]))
    if enabled:
        return bus_wiring.install_bus_mcp(target_id, base_url, home=home)
    return bus_wiring.uninstall_bus_mcp(target_id, home=home, base_url=base_url)


@session_receipts.report_errors
def _cmd_sessions_mcp(args, parser) -> int:
    from openprogram.models.gateway.agents import bus_wiring
    from openprogram.models.gateway.edit import ConfigUnreadable

    as_json = bool(getattr(args, "json", False))
    action = str(getattr(args, "mcp_action", "status") or "status").strip().lower()
    raw_agent = getattr(args, "mcp_agent_id", None)
    apply_all = bool(getattr(args, "mcp_all", False))
    home_override = (os.environ.get("OPENPROGRAM_BUS_MCP_HOME") or "").strip()
    home = Path(home_override).expanduser() if home_override else None
    endpoint = None if home is not None else _try_worker_endpoint()

    if action == "status":
        base_url, rows = _fetch_bus_mcp_targets(endpoint, home)
        if raw_agent:
            try:
                wanted = bus_wiring.normalize_target_id(str(raw_agent))
            except ValueError as exc:
                return emit_error(str(exc), as_json=as_json, code=2)
            rows = [r for r in rows if r.get("agent_id") == wanted]
        if as_json:
            emit_json({"base_url": base_url, "server": bus_wiring.SERVER_NAME, "targets": rows})
            return 0
        table_rows = [
            [
                str(r.get("agent_id") or ""),
                str(r.get("label") or ""),
                tr("yes", "是") if r.get("installed") else tr("no", "否"),
                tr("enabled", "已启用") if r.get("enabled") else tr("disabled", "未启用"),
                str(r.get("error") or r.get("config_path") or ""),
            ]
            for r in rows
        ]
        print(format_table(
            ["agent_id", tr("client", "客户端"), tr("installed", "已安装"), tr("status", "状态"), tr("config", "配置文件")],
            table_rows,
        ))
        return 0

    if action not in ("enable", "disable"):
        parser.error(tr(f"Unknown action {action!r}", f"未知操作 {action!r}"))
        return 2

    if bool(raw_agent) == apply_all:
        return emit_error(
            tr(f"Specify either an agent_id or --all for `openprogram sessions mcp {action}`.",
               f"请为 `openprogram sessions mcp {action}` 指定单个 agent_id 或 --all。"),
            as_json=as_json,
            code=2,
        )

    enable_flag = action == "enable"
    base_url, current_rows = _fetch_bus_mcp_targets(endpoint, home)
    if apply_all:
        if enable_flag:
            selected_ids = [str(r["agent_id"]) for r in current_rows if r.get("installed")]
        else:
            selected_ids = [
                str(r["agent_id"])
                for r in current_rows
                if r.get("enabled") or Path(str(r.get("config_path") or "")).is_file()
            ]
    else:
        try:
            selected_ids = [bus_wiring.normalize_target_id(str(raw_agent))]
        except ValueError as exc:
            return emit_error(str(exc), as_json=as_json, code=2)

    updated_rows: list[dict[str, Any]] = []
    errors: list[str] = []
    for tid in selected_ids:
        try:
            row = _set_bus_mcp_target(
                endpoint, tid, enabled=enable_flag, base_url=base_url, home=home,
            )
            updated_rows.append(row)
        except (ConfigUnreadable, RuntimeError, ValueError) as exc:
            errors.append(f"{tid}: {exc}")

    if errors and not updated_rows:
        return emit_error("; ".join(errors), as_json=as_json)

    if as_json:
        payload: dict[str, Any] = {
            "action": action,
            "base_url": base_url,
            "server": bus_wiring.SERVER_NAME,
            "targets": updated_rows,
        }
        if errors:
            payload["errors"] = errors
        emit_json(payload)
        return 1 if errors else 0

    if not updated_rows:
        print(tr("No matching client configurations to update.", "没有需要更新的客户端配置。"))
        return 0

    verb_word = tr("Enabled", "已启用") if enable_flag else tr("Disabled", "已停用")
    for row in updated_rows:
        print(f"{verb_word} {bus_wiring.SERVER_NAME} -> {row['agent_id']} ({row['config_path']})")
    for err in errors:
        print(tr("[error] ", "[错误] ") + err, file=sys.stderr)
    return 1 if errors else 0
