"""``openprogram sessions overview``: the sidebar's list in the terminal.

Computers, their projects and the latest conversations of each, with what
every conversation is doing. A wide terminal lays the projects out in
columns, as a wide sidebar does. ``--watch`` keeps it current.
"""
from __future__ import annotations

import json
import logging
import shutil
import sys
import time
from typing import Any
from urllib.parse import urlencode

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import terminal
from openprogram.interfaces.cli.commands._output import emit_error, emit_json
from openprogram.interfaces.cli.terminal import ago, cells

#: Seconds between two looks of ``--watch``. An unchanged list answers with its digest alone.
WATCH_INTERVAL = 1.0
#: The same while none runs: every look then reads the stored conversations.
STORED_INTERVAL = 5.0
#: The narrowest a project's column gets before there is one fewer.
COLUMN_MIN = 44
COLUMN_GAP = 3
_NAMES = {
    "needs_input": "Waiting for you", "failed": "Failed", "working": "Running", "unread": "Unread", "idle": "Idle",
    "today": "Today", "yesterday": "Yesterday", "week": "Past week", "earlier": "Earlier",
}
_NAMES_ZH = {
    "needs_input": "等待你处理", "failed": "失败", "working": "正在运行", "unread": "未读", "idle": "空闲",
    "today": "今天", "yesterday": "昨天", "week": "过去一周", "earlier": "更早",
}


class Painter(terminal.Style):
    """Draws an overview as lines of at most ``width`` cells."""

    #: Which picture of the turning mark shows; ``None`` draws it at rest.
    frame: int | None = None

    def mark(self, state: str) -> str:
        return self.spin(self.frame) if state == "working" and self.frame is not None else super().mark(state)

    def figures(self, part: dict) -> str:
        """What goes on in a group: how many run, how many need the user."""
        found = [f"{self.mark('working')} {part['running']}"] if part["running"] else []
        if part["attention"]:
            found.append(f"{self.mark('needs_input')} {part['attention']}")
        return "  ".join(found)

    def row(self, row: dict, width: int, where: bool = False) -> str:
        last = ago(row["updated_at"], self.now)
        place = ""
        if where:
            place = self.fit(" · ".join(x for x in (row["project"], row.get("machine")) if x), max(0, min(30, width // 3)))
        title = self.fit(row["title"], width - 2 - 5 - (cells(place) + 2 if place else 0))
        title = self.paint(title, "1" if row["state"] in ("needs_input", "failed") else "")
        return f"{self.mark(row['state'])} {title}{'  ' + self.paint(place, '2') if place else ''}{self.paint(self.fit(last, 5, right=True), '2')}"

    def project(self, project: dict, width: int) -> list[str]:
        count = str(project["count"])
        figures = "".join(f" {self.mark(state)}" for state, key in (("working", "running"), ("needs_input", "attention")) if project[key])
        taken = len(count) + 1 + 2 * bool(project["running"]) + 2 * bool(project["attention"])
        lines = [f"{self.paint(self.fit(project['name'] or tr('No project', '无项目'), width - taken), '1')}{figures} {self.paint(count, '2')}"]
        lines += [self.row(row, width) for row in project["rows"]]
        hidden = project["count"] - len(project["rows"])
        if hidden > 0:
            lines.append(self.paint(self.fit(tr(f"  {hidden} more", f"  还有 {hidden} 个"), width), "2"))
        return lines

    def columns(self, blocks: list[tuple[int, Any]]) -> list[str]:
        """Blocks side by side: each goes under the column that ends highest."""
        n = max(1, min(len(blocks), (self.width + COLUMN_GAP) // (COLUMN_MIN + COLUMN_GAP)))
        width = (self.width - COLUMN_GAP * (n - 1)) // n
        stacks: list[list[str]] = [[] for _ in range(n)]
        for _, project in blocks:
            stack = min(stacks, key=len)
            if stack:
                stack.append(" " * width)
            stack.extend(self.project(project, width))
        tall = max(map(len, stacks))
        for stack in stacks:
            stack.extend([" " * width] * (tall - len(stack)))
        return [(" " * COLUMN_GAP).join(line).rstrip() for line in zip(*stacks)]

    def lines(self, data: dict, *, live: bool, note: str = "") -> list[str]:
        totals = data["totals"]
        head = [f"{self.paint(str(totals['all']), '1')} {tr('conversations' if self.width >= 60 else 'chats', '个会话')}",
                f"{self.mark('working')} {totals['running']} {tr('running', '个正在运行')}",
                f"{self.mark('needs_input')} {totals['attention']} {tr('need you', '个等待你处理')}"]
        out = [("   " if self.width >= 60 else "  ").join(head)]
        if not live:
            out.append(self.paint(note or tr("OpenProgram is not running: what runs now is not known.",
                                             "OpenProgram 未运行：不知道现在有哪些会话在运行。"), "2"))
        if not data["sections"]:
            return [*out, "", tr("Nothing matches.", "没有匹配的会话。") if data["show"] != "all"
                    else tr("No conversations yet.", "还没有会话。")]
        names = data.get("machine_names") or {}
        only_here = data["group"] == "computer" and [s["key"] for s in data["sections"]] == ["local"]
        for section in data["sections"]:
            out.append("")
            if data["group"] == "computer":
                # With this computer alone there is no computer to name, as in the sidebar.
                if not only_here:
                    name = tr("This computer", "这台电脑") if section["key"] == "local" else section["name"]
                    away = section["connection"] in ("disconnected", "error")
                    note = tr("not connected", "未连接") if away else self.figures(section)
                    out += [f"{self.paint(name, '1;4')}  {self.paint(str(section['count']), '2')}  {note}".rstrip(), ""]
                out += self.columns(list(enumerate(section["projects"])))
            else:
                out.append(f"{self.paint(tr(_NAMES[section['key']], _NAMES_ZH[section['key']]), '1')}  {self.paint(str(section['count']), '2')}")
                out += [self.row({**row, "machine": names.get(row["machine_id"])}, self.width, where=True) for row in section["rows"]]
                hidden = section["count"] - len(section["rows"])
                if hidden > 0:
                    out.append(self.paint(tr(f"  {hidden} more", f"  还有 {hidden} 个"), "2"))
        return out


def _stored(group: str, show: str, limit: int) -> dict:
    """The overview from what is on disk, for when no App or Worker runs."""
    from openprogram.host import machines
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.overview import overview
    from openprogram.state.store.project import project_store

    owned = project_store.conversations_by_project()
    projects = [{"id": p.id, "name": p.name, "path": p.path, "is_default": p.is_default, "hidden": p.hidden,
                 "machine_id": p.machine_id, "session_ids": owned.get(p.id, [])} for p in project_store.list_projects()]
    return overview(default_db().list_sessions(limit=None), projects,
                    [{"id": m.id, "name": m.name} for m in machines.list_machines()], (),
                    group=group, show=show, limit=limit)


class Source:
    """Reads the overview from the running App or Worker, else from disk."""

    def __init__(self, group: str, show: str, limit: int) -> None:
        self.query = {"group": group, "show": show, "limit": limit}
        self.endpoint: Any = None
        self.digest = ""
        self.data: dict = {}
        self.live = False
        self.note = ""

    @property
    def interval(self) -> float:
        return WATCH_INTERVAL if self.live else STORED_INTERVAL

    def read(self) -> bool:
        """Read it again; whether anything changed."""
        from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint
        from openprogram.interfaces.cli import worker_client

        try:
            self.endpoint = self.endpoint or resolve_backend_endpoint()
            path = "/api/sessions/overview?" + urlencode({**self.query, "known": self.digest})
            status, data = worker_client.request(self.endpoint, "GET", path, exit_if_unreachable=False)
        except (OwnerAuthError, OSError):
            status, data = 0, None
        if status == 200 and isinstance(data, dict):
            changed = not data.get("unchanged") or not self.live
            if not data.get("unchanged"):
                self.data, self.digest = data, data["digest"]
            self.live = True
            return changed
        # Not running, restarting, or an older one without this list.
        self.note = tr(f"The running OpenProgram gave no live list ({status}); this is what is stored.",
                       f"正在运行的 OpenProgram 没有给出实时列表（{status}），这里是已保存的内容。") if status else ""
        self.endpoint, self.digest = None, ""
        data = _stored(**self.query)
        changed = self.live or data != self.data
        self.data, self.live = data, False
        return changed


def _machine_names() -> dict[str, str]:
    from openprogram.host import machines
    return {m.id: m.name for m in machines.list_machines() if not m.is_local}


def _painter(stream) -> Painter:
    pen = terminal.style(stream)
    return Painter(pen.width, color=pen.color, unicode=pen.unicode, now=pen.now)


def _watch_screen(source: Source, names: dict[str, str]) -> None:
    """The list in the terminal's second screen. Only a line that changed is
    written again, so a turning mark costs a few bytes."""
    out, still = sys.stdout, not terminal.can_animate(sys.stdout)
    shown: list[str] = []
    shown_size, due, frame = None, 0.0, 0
    out.write("\x1b[?1049h\x1b[?25l")
    try:
        while True:
            if time.monotonic() >= due:
                source.read()
                due = time.monotonic() + source.interval
            size = shutil.get_terminal_size((100, 30))
            painter = _painter(out)
            painter.frame = None if still or not source.live else frame
            note = source.note or tr("OpenProgram is not running: what runs now is not known. Waiting for it…",
                                     "OpenProgram 未运行：不知道现在有哪些会话在运行。正在等待它启动…")
            lines = painter.lines({**source.data, "machine_names": names}, live=source.live, note=painter.plain(note))
            room = max(1, size.lines - 1)
            if len(lines) > room:
                lines = [*lines[:room - 1], painter.dim(tr(f"{len(lines) - room + 1} lines more: make the window taller or wider",
                                                           f"还有 {len(lines) - room + 1} 行：请调高或调宽窗口"))]
            lines += [""] * (room - len(lines))
            lines.append(painter.dim(painter.fit(time.strftime("%H:%M") + tr("  Ctrl+C to leave",
                                                                             "  Ctrl+C 退出"), size.columns - 1)))
            if size != shown_size:
                out.write("\x1b[2J")
                shown, shown_size = [], size
            changed = [f"\x1b[{row};1H{line}\x1b[K" for row, line in enumerate(lines, 1)
                       if row > len(shown) or shown[row - 1] != line]
            if changed:
                out.write("".join(changed))
                out.flush()
            shown, frame = lines, frame + 1
            turning = not still and source.live and source.data["totals"]["running"]
            time.sleep(terminal.TICK if turning else min(source.interval, max(0.05, due - time.monotonic())))
    finally:
        out.write("\x1b[?25h\x1b[?1049l")
        out.flush()


def _cmd_sessions_overview(*, group: str = "computer", show: str = "all", limit: int = 5,
                           watch: bool = False, as_json: bool = False) -> int:
    """Print the overview, or keep it current with ``watch``: on a terminal as a
    live screen, with ``--json`` as one line per change for another program."""
    if limit < 0:
        return emit_error(tr("--limit cannot be negative", "--limit 不能为负数"), as_json=as_json, code=2)
    # A stored conversation that cannot be read logs a warning; over the list it is noise.
    logging.disable(logging.WARNING)
    source = Source(group, show, limit)
    if not watch:
        source.read()
        if as_json:
            emit_json({"live": source.live, **source.data})
            return 0
        print("\n".join(_painter(sys.stdout).lines({**source.data, "machine_names": _machine_names()}, live=source.live, note=source.note)))
        return 0
    if not as_json and not sys.stdout.isatty():
        return emit_error(tr("--watch draws on a terminal; add --json to follow the list from a program",
                             "--watch 只能在终端中显示；要在程序中跟踪列表，请加 --json"), code=2)
    try:
        if as_json:
            while True:
                if source.read():
                    print(json.dumps({"live": source.live, **source.data}, ensure_ascii=False, default=str), flush=True)
                time.sleep(source.interval)
        terminal.enable_ansi(sys.stdout)
        _watch_screen(source, _machine_names())
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    return 0
