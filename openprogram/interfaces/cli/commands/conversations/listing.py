"""``openprogram sessions list``: the conversations, newest first, one per line.

A line is the sidebar's mark, the title, the project, the agent, how long ago
it last changed, and the short id every other command takes. The states come
from the list the sidebar shows; ``--json`` keeps every field it always had.
"""
from __future__ import annotations

import logging
import os
import shutil
import sys
import urllib.parse
from typing import Any

from openprogram.host._platform.language import current, tr
from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json
from openprogram.interfaces.cli.commands.conversations import session_receipts
from openprogram.interfaces.cli.commands.conversations.targets import short_ids
from openprogram.state.messages.conversation_state import NEEDS_USER

#: Rows without ``--all`` or ``--limit``.
RECENT = 10
#: Narrower than this, project and agent give way to the title.
NARROW = 60
_AGENTS = {
    "openprogram": "OpenProgram", "codex": "Codex", "claude-code": "Claude Code", "antigravity": "Antigravity",
    "cursor": "Cursor", "gemini-cli": "Gemini CLI", "deepseek-harness": "DeepSeek", "hermes": "Hermes",
    "grok": "Grok Build", "opencode": "OpenCode", "pi": "Pi", "goose": "Goose", "copilot": "Copilot CLI",
}


def agent_name(harness: str | None) -> str:
    name = (harness or "openprogram").lower()
    return _AGENTS.get(name) or name.replace("-", " ").title()


def _found(scope: str, harness: str | None, status: str | None, query: str | None) -> dict[str, Any]:
    """The full rows of a scope and its filters, from the Worker or the store."""
    from openprogram.interfaces.cli.commands.conversations.sessions import _session_http, _try_worker_endpoint

    endpoint = _try_worker_endpoint()
    if endpoint is not None:
        asked = {"scope": scope, "harness": harness, "status": status, "query": query}
        path = "/api/sessions/cross/list?" + urllib.parse.urlencode({k: v for k, v in asked.items() if v})
        return _session_http(endpoint, "GET", path)
    from openprogram.interfaces.server.routes.sessions import list_sessions_summary
    from openprogram.runtime.context.session_database import default_db

    return list_sessions_summary(default_db(), scope=scope, harness=harness, status=status, query=query,
                                 live_worker=False)


def _states() -> tuple[dict[str, dict], bool]:
    """What the sidebar knows of each conversation, by id, and whether it is live."""
    from openprogram.interfaces.cli.commands.conversations.overview import Source

    source = Source("date", "all", 0)
    source.read()
    return {row["id"]: row for section in source.data["sections"] for row in section["rows"]}, source.live


def _rows(scope: str, harness: str | None, status: str | None, query: str | None) -> tuple[list[dict], bool]:
    known, live = _states()
    if scope == "active" and not (harness or status or query):
        return sorted(known.values(), key=lambda row: -row["updated_at"]), live
    from openprogram.state.store.project import project_store

    owned = project_store.conversations_by_project()
    projects = {sid: project.name for project in project_store.list_projects() for sid in owned.get(project.id, ())}
    rows = []
    for row in _found(scope, harness, status, query).get("sessions") or []:
        sid, title = str(row["id"]), row.get("title") or row.get("preview")
        if not title:
            continue  # an empty conversation is in no client's list
        rows.append(known.get(sid) or {
            "id": sid, "title": " ".join(str(title).split()), "state": "working" if row.get("busy") else "idle",
            "updated_at": float(row.get("updated_at") or row.get("created_at") or 0),
            "project": projects.get(sid, ""), "agent": row.get("harness"), "archived": bool(row.get("archived")),
        })
    return sorted(rows, key=lambda row: -row["updated_at"]), live


def _counts(rows: list[dict]) -> dict[str, int]:
    states = [row["state"] for row in rows]
    return {"total": len(rows), "running": states.count("working"),
            "attention": sum(map(states.count, NEEDS_USER))}


def _kept(rows: list[dict], show: str) -> list[dict]:
    wanted = {"running": ("working",), "attention": NEEDS_USER}.get(show)
    return rows if wanted is None else [row for row in rows if row["state"] in wanted]


class Sheet:
    """Draws the rows for one stream."""

    def __init__(self, pen: terminal.Style, rows: list[dict], shorts: dict[str, str], *, piped: bool = False) -> None:
        self.pen, self.shorts, self.piped = pen, shorts, piped
        self.narrow = pen.width < NARROW
        self.id_cells = max([4, *(terminal.cells(shorts[row["id"]]) for row in rows)])
        # A long id, which has no short form, must not push the title away.
        self.id_cells = min(self.id_cells, 12)
        fixed = 2 + 1 + 4 + 2 + self.id_cells
        self.project = 0 if self.narrow else 16
        self.agent = 0 if pen.width < 76 else 13
        spare = pen.width - fixed - (self.project + 1 if self.project else 0) - (self.agent + 1 if self.agent else 0)
        self.title = max(12, min(60, spare))

    def _line(self, mark: str, title: str, project: str, agent: str, last: str, sid: str, *, bold: bool = False) -> str:
        pen = self.pen
        parts = [pen.bold(pen.fit(title, self.title)) if bold else pen.fit(title, self.title)]
        parts += [pen.dim(pen.fit(project, self.project))] if self.project else []
        parts += [pen.dim(pen.fit(agent, self.agent))] if self.agent else []
        return f"{mark} {' '.join(parts)} {pen.dim(pen.fit(last, 4, right=True))}  {pen.dim(sid)}".rstrip()

    def heading(self) -> str:
        pen = self.pen
        names = [pen.fit(tr("title", "标题"), self.title)]
        names += [pen.fit(tr("project", "项目"), self.project)] if self.project else []
        names += [pen.fit("agent", self.agent)] if self.agent else []
        return f"  {' '.join(names)} {tr('last', '最近')}  id"

    def row(self, row: dict) -> str:
        pen = self.pen
        last, sid = terminal.ago(row["updated_at"], pen.now), self.shorts[row["id"]]
        if pen.words:
            about = [row["title"], row["project"], last, f"id {sid}", tr("archived", "已归档") if row.get("archived") else ""]
            return f"{pen.mark(row['state'])} " + ", ".join(part for part in about if part)
        line = self._line(pen.mark(row["state"]), row["title"], row["project"], agent_name(row.get("agent")), last, sid,
                          bold=row["state"] in NEEDS_USER)
        # In a pipe the short id stays the last word of the line.
        return line + (pen.dim(tr("  archived", "  已归档")) if row.get("archived") and not self.piped else "")


def _head(pen: terminal.Style, counts: dict[str, int], show: str, narrow: bool, live: bool) -> list[str]:
    running = f"{pen.mark('working')} {counts['running']}" + ("" if narrow else tr(" running", " 个正在运行"))
    needy = f"{pen.mark('needs_input')} {counts['attention']}" + (
        "" if narrow else tr(" need you" if counts["attention"] != 1 else " needs you", " 个等待你处理"))
    if pen.words:
        return [tr(f"{counts['total']} conversations, {counts['running']} running, {counts['attention']} need you.",
                   f"{counts['total']} 个会话，{counts['running']} 个正在运行，{counts['attention']} 个等待你处理。")]
    if show == "running":
        head = [f"{pen.mark('working')} {counts['running']}{tr(' running', ' 个正在运行')}"]
    elif show == "attention":
        head = [needy if not narrow else f"{pen.mark('needs_input')} {counts['attention']}{tr(' need you', ' 个等待你处理')}"]
    else:
        noun = tr("chats" if narrow else "conversation" if counts["total"] == 1 else "conversations", "个会话")
        head = [f"{pen.bold(str(counts['total']))} {noun}"]
        head += [running] if counts["running"] else []
        head += [needy] if counts["attention"] else []
    lines = [("  " if narrow else "   ").join(head)]
    if not live:
        lines.append(pen.dim(tr("OpenProgram is not running: what runs now is not known.",
                                "OpenProgram 未运行：不知道现在有哪些会话在运行。")))
    return lines


def _page(text: str, total: int) -> None:
    """``text`` a screen at a time where a pager is at hand, else all of it."""
    size = shutil.get_terminal_size((100, 30))
    less = shutil.which("less")
    if sys.platform == "win32" or not less or not terminal.enable_ansi(sys.stdout) or text.count("\n") < size.lines - 1:
        print(text)
        return
    import subprocess

    prompt = f"%lt-%lb of {text.count(chr(10)) + 1} lines   Space\\: next   /\\: search   q\\: leave"
    if current() == "zh":
        prompt = f"%lt-%lb / {text.count(chr(10)) + 1} 行   空格\\: 下一页   /\\: 搜索   q\\: 退出"
    try:
        subprocess.run([less, "-RFX", "-P", prompt], input=text.encode("utf-8"), check=False,
                       env={**os.environ, "LESSCHARSET": "utf-8", "LESS": ""})
    except (OSError, KeyboardInterrupt):
        pass


@session_receipts.report_errors
def _cmd_chat_sessions(
    scope: str = "active",
    *,
    harness: str | None = None,
    status: str | None = None,
    query: str | None = None,
    as_json: bool = False,
    show: str = "all",
    limit: int | None = None,
) -> int:
    """List conversations: the recent ones, or every one with ``scope="all"``."""
    if limit is not None and limit < 0:
        return emit_error(tr("--limit cannot be negative", "--limit 不能为负数"), as_json=as_json, code=2)
    # A stored conversation that cannot be read logs a warning; over a list it is noise.
    logging.disable(logging.WARNING)
    try:
        if as_json:
            return _as_json(_found(scope, harness, status, query), show, limit)
        rows, live = _rows(scope, harness, status, query)
    finally:
        logging.disable(logging.NOTSET)
    pen = terminal.style(sys.stdout)
    counts, rows = _counts(rows), _kept(rows, show)
    filtered = bool(harness or status or query or show != "all")
    piped = not terminal.is_tty(sys.stdout) and not pen.words
    size = limit if limit is not None else 0 if scope == "all" or filtered or piped else RECENT
    shown = rows[:size] if size else rows
    sheet = Sheet(pen, shown, _shorts([row["id"] for row in shown]), piped=piped)
    if piped:
        # One conversation per line and nothing else, for grep, cut and wc.
        print("\n".join(map(sheet.row, shown)), end="\n" if shown else "")
        return 0
    if not rows:
        _nothing(scope, show, query, filtered)
        return 0
    lines = _head(pen, counts, show, sheet.narrow, live)
    if not pen.words:
        lines += ["", *([] if sheet.narrow else [pen.dim(sheet.heading())])]
    lines += map(sheet.row, shown)
    hidden = len(rows) - len(shown)
    if hidden:
        more = "--limit 0" if filtered or scope == "archived" else "--all"
        lines += ["", f"{pen.dim(tr(f'  {hidden} more:', f'  还有 {hidden} 个：'))} {pen.bold(more)}"]
    text = "\n".join(lines)
    if size or pen.words:
        print(text)
    else:
        _page(text, len(rows))
    return 0


def _shorts(shown: list[str]) -> dict[str, str]:
    """Short ids that are unique among every stored conversation, not only those shown."""
    from openprogram.runtime.context.session_database import default_db

    everyone = [str(row["id"]) for row in default_db().list_sessions(limit=None, include_archived=True) if row.get("id")]
    return short_ids([*shown, *everyone])


def _nothing(scope: str, show: str, query: str | None, filtered: bool) -> None:
    pen = terminal.style(sys.stdout)
    if query:
        print(tr(f'No conversation matches "{query}".', f"没有会话匹配“{query}”。"))
    elif show == "running":
        print(tr("Nothing is running.", "没有正在运行的会话。"))
    elif show == "attention":
        print(tr("Nothing needs you.", "没有等待你处理的会话。"))
    elif scope == "archived":
        print(tr("No archived conversations.", "没有已归档的会话。"))
    elif filtered:
        print(tr("No conversation matches.", "没有匹配的会话。"))
    else:
        print(tr("No conversations yet.", "还没有会话。"))
        print(pen.hint(tr('openprogram -p "What does this project do?"', 'openprogram -p "这个项目是做什么的？"')))


def _as_json(payload: dict[str, Any], show: str, limit: int | None) -> int:
    """The rows as they always were, with the state, project and short id added."""
    known, live = _states()
    rows = payload.get("sessions") or []
    shorts = _shorts([str(row["id"]) for row in rows])
    for row in rows:
        state = known.get(str(row["id"])) or {}
        row["short"] = shorts[str(row["id"])]
        row["state"] = state.get("state") or ("working" if row.get("busy") else "idle")
        row.setdefault("project", state.get("project") or "")
    counts = _counts(rows)
    rows = _kept(rows, show)
    emit_json({**payload, **counts, "live": live, "sessions": rows[:limit] if limit else rows})
    return 0


__all__ = ["RECENT", "Sheet", "agent_name"]
