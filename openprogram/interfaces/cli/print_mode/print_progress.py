"""What a ``--print`` run shows a person while it works.

Progress goes to stderr, and only where stderr is a terminal that can change a
line in place: a pipe, a log, CI, ``TERM=dumb`` and a screen reader get what
they always got. The answer goes to stdout, as it is written when stdout is a
terminal too, otherwise whole at the end. Every finished step keeps one line;
the line under them says what goes on now and for how long.
"""
from __future__ import annotations

import contextlib
import json
import sys
import time
from typing import Any

from openprogram.host._platform.language import current, speaking, tr
from openprogram.interfaces.cli import terminal

#: Tools by what a person calls the work; other engines' names are in lower case.
_KINDS = {
    **dict.fromkeys(("read", "notebookread", "read_file", "view"), "read"),
    **dict.fromkeys(("edit", "multiedit", "str_replace", "write", "apply_patch", "notebookedit"), "edit"),
    **dict.fromkeys(("bash", "shell", "exec_command", "execute_code", "ptc_execute", "run_command"), "run"),
    **dict.fromkeys(("grep", "glob", "search", "list", "ls", "find", "search_knowledge"), "look"),
    **dict.fromkeys(("web_search", "websearch"), "web"),
    **dict.fromkeys(("web_fetch", "webfetch", "fetch"), "fetch"),
    **dict.fromkeys(("agent", "task"), "agent"),
    "translate_document": "translate",
}
_NOW = {"read": "Reading", "edit": "Editing", "run": "Running", "look": "Searching", "web": "Searching the web for",
        "fetch": "Fetching", "agent": "Agent:", "translate": "Translating", "other": "Using"}
_DID = {"read": "Read", "edit": "Edited", "run": "Ran", "look": "Searched", "web": "Searched the web for",
        "fetch": "Fetched", "agent": "Agent:", "translate": "Translated", "other": "Used"}
_NOW_ZH = {"read": "正在读取", "edit": "正在编辑", "run": "正在运行", "look": "正在搜索", "web": "正在搜索网页",
           "fetch": "正在获取", "agent": "Agent:", "translate": "正在翻译", "other": "正在使用"}
_DID_ZH = {"read": "已读取", "edit": "已编辑", "run": "已运行", "look": "已搜索", "web": "已搜索网页",
           "fetch": "已获取", "agent": "Agent:", "translate": "已翻译", "other": "已使用"}
_STEP_CELLS = 40
#: Frames that change no line: their work is the answer itself or a plan.
_PLANS = ("todo", "task_start", "task_step", "task_list")


def kind_of(tool: str) -> str:
    return _KINDS.get(tool.lower(), "other")


def _arguments(event: dict) -> dict:
    given = event.get("input")
    if isinstance(given, str):
        with contextlib.suppress(ValueError):
            given = json.loads(given)
    return given if isinstance(given, dict) else {}


def _short_path(path: str) -> str:
    """A path as it is seen from here, or its last two parts."""
    import os

    with contextlib.suppress(ValueError):
        near = os.path.relpath(path) if os.path.isabs(path) else path
        if not near.startswith(".."):
            return near
    return "/".join(path.replace("\\", "/").rsplit("/", 2)[-2:])


def subject(tool: str, args: dict) -> str:
    """What a call acts on, in one line."""
    kind = kind_of(tool)
    keys = {"run": ("command", "cmd", "code"), "read": ("file_path", "path", "notebook_path"),
            "edit": ("file_path", "path", "notebook_path"), "look": ("pattern", "query", "path"),
            "web": ("query",), "fetch": ("url",), "agent": ("description", "prompt"),
            "translate": ("file_path",), "other": ()}[kind]
    value = next((args[key] for key in keys if isinstance(args.get(key), str) and args[key].strip()), "")
    if kind == "edit" and not value:
        return ", ".join(_short_path(path) for path in _patched(args))
    if kind in ("read", "edit", "translate"):
        return _short_path(value) if value else ""
    if kind == "run":
        value = next((line for line in value.splitlines() if line.strip()), "")
    return " ".join(value.split())


def _patched(args: dict) -> list[str]:
    patch = str(args.get("patch") or args.get("input") or "")
    heads = ("*** Add File: ", "*** Update File: ", "*** Delete File: ")
    return [line.split(": ", 1)[1].strip() for line in patch.splitlines() if line.startswith(heads)]


def edited_files(tool: str, args: dict) -> list[str]:
    path = args.get("file_path") or args.get("path") or args.get("notebook_path")
    return [path] if isinstance(path, str) and path else _patched(args)


def line_counts(tool: str, args: dict) -> tuple[int, int] | None:
    """Lines a call adds and removes, where its arguments say so."""
    import difflib

    patch = args.get("patch")
    if isinstance(patch, str):
        lines = [line for line in patch.splitlines() if not line.startswith(("***", "+++", "---"))]
        return sum(line.startswith("+") for line in lines), sum(line.startswith("-") for line in lines)
    pairs = args.get("edits") if isinstance(args.get("edits"), list) else [args]
    added = removed = 0
    for pair in pairs:
        if not isinstance(pair, dict) or not isinstance(pair.get("old_string"), str) or not isinstance(pair.get("new_string"), str):
            return None
        old, new = pair["old_string"].splitlines(), pair["new_string"].splitlines()
        if len(old) + len(new) > 4000:
            return None
        for tag, a, b, c, d in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
            if tag != "equal":
                removed, added = removed + b - a, added + d - c
    return added, removed


def _tokens(count: int) -> str:
    return f"{count / 1_000_000:.1f}M" if count >= 1_000_000 else f"{count / 1000:.1f}k" if count >= 1000 else str(count)


def failure(message: str, *, kind: str | None = None, model: str | None = None) -> tuple[str, str]:
    """What went wrong in one line, and the command that gets past it."""
    text = next((line.strip() for line in message.removeprefix("[error]").splitlines() if line.strip()), tr("the turn failed", "这一轮失败了"))
    provider = (model or "").partition("/")[0]
    if kind == "auth":
        return text, f"openprogram providers login {provider}".rstrip()
    if kind in ("rate_limit", "quota"):
        return text, "openprogram providers status"
    return text, ""


def now_text(tool: str, given: Any) -> str:
    """What a running call does: ``Running npm test``, ``Reading src/app.py``."""
    kind, args = kind_of(tool), _arguments({"input": given})
    about = subject(tool, args) or (tr("files", "文件") if kind == "look" else "")
    return f"{tr(_NOW[kind], _NOW_ZH[kind])} {tool if kind == 'other' else about}".strip()


class Progress:
    """Follows one run. Fed the turn's events, it keeps the lines up to date."""

    def __init__(self, run: Any, *, err: Any = None, out: Any = None, animate: bool | None = None,
                 stream_answer: bool | None = None) -> None:
        self.run = run
        # An event may come from inside the agent's run, where every text is for the model.
        self.language = current()
        self.out = sys.stdout if out is None else out
        self.live = terminal.Live(sys.stderr if err is None else err, animate=animate)
        self.pen = self.live.pen
        self.streams = terminal.is_tty(self.out) if stream_answer is None else stream_answer
        self.started = time.monotonic()
        self.calls: dict[str, tuple[str, dict, float]] = {}
        self.reads: list[float] = []  # finished reads not yet written: [first start, last end, count]
        self.read_text = ""
        self.files: list[str] = []
        self.plan: tuple[int, int] | None = None
        self.denied: set[str] = set()
        self.answer = ""  # what stdout got, as it was streamed
        self.after_steps = False
        self.ended = False
        from openprogram.state.messages.reply_text import StreamText
        self._stream_text = StreamText()

    # -- lines --

    def keep(self, line: str) -> None:
        self._end_text()
        self.live.keep(line)
        self.after_steps = True

    def note(self, text: str) -> None:
        self.keep(f"{self.pen.mark('idle')} {self.pen.dim(self.pen.plain(text))}")

    def _step(self, text: str, seconds: float, *, ok: bool = True, counts: tuple[int, int] | None = None) -> None:
        pen = self.pen
        marks = ""
        if counts and any(counts):
            marks = "  ".join(part for part in (
                pen.paint(f"+{counts[0]}", "32") if counts[0] else "",
                pen.paint(pen.plain(f"−{counts[1]}"), "31") if counts[1] else "") if part) + "  "
        self.keep(f"{pen.mark('done' if ok else 'failed')} {pen.fit(pen.plain(text), min(_STEP_CELLS, pen.width - 24))} "
                  f"{marks}{pen.dim(terminal.clock(seconds))}")

    def _flush_reads(self) -> None:
        if self.reads:
            start, end, count = self.reads
            self.reads = []
            self._step(self.read_text if count == 1 else tr(f"Read {int(count)} files", f"已读取 {int(count)} 个文件"), end - start)

    def _end_text(self) -> None:
        """Finish the answer's line before something else is written."""
        if tail := self._stream_text.flush():
            self._text(tail)
        if self.answer and not self.answer.endswith("\n"):
            self._write_answer("\n")

    def _write_answer(self, text: str) -> None:
        self.answer += text
        try:
            self.out.write(text)
        except UnicodeEncodeError:
            encoding = getattr(self.out, "encoding", None) or "ascii"
            self.out.write(text.encode(encoding, errors="replace").decode(encoding))
        self.out.flush()

    def _now(self) -> None:
        """Say what runs now: the latest call, or that the model thinks."""
        if not self.calls:
            self.live.show(tr("Thinking", "正在思考"), self._plan_note())
            return
        tool, args, since = next(reversed(self.calls.values()))
        others = len(self.calls) - 1
        self.live.show(now_text(tool, args), tr(f"and {others} more", f"还有 {others} 个") if others else self._plan_note(), since=since)

    def _plan_note(self) -> str:
        if not self.plan:
            return ""
        at, count = min(self.plan[0] + 1, self.plan[1]), self.plan[1]
        return tr(f"step {at} of {count}", f"第 {at} 步，共 {count} 步")

    # -- the run --

    def start(self, *, project: str = "") -> None:
        detail = " · ".join(part for part in (project, (self.run.model or "").partition("/")[2]) if part)
        self.live.show(tr("Starting", "正在启动"), detail)

    def event(self, event: dict) -> None:
        """One live event of the turn (a ``stream_event``'s inner payload)."""
        if self.ended or not isinstance(event, dict):
            return
        with speaking(self.language):
            self._event(event)

    def _event(self, event: dict) -> None:
        what = event.get("type")
        if piece := self._stream_text.event(event):
            self._text(piece)
        if what == "thinking":
            if not self.calls:
                self.live.show(tr("Thinking", "正在思考"), self._plan_note())
        elif what in ("tool_use", "tool_start"):
            self._tool_starts(event)
        elif what in ("tool_result", "tool_end"):
            self._tool_ends(event)
        elif what == "tool_progress":
            self._tool_says(event)
        elif what == "retry":
            switch = event.get("credential")
            if event.get("reason") == "credential" and isinstance(switch, dict) and switch.get("to"):
                from openprogram.interfaces.cli.print_mode.print_events import credential_switch_line

                self.note(credential_switch_line(switch))
            else:
                self.live.show(tr("Trying the model again", "正在重新请求模型"))

    def _text(self, text: str) -> None:
        if not text:
            return
        self._flush_reads()
        if not self.streams:
            self.live.show(tr("Answering", "正在回答"))
            return
        if not self.answer:
            text = text.lstrip("\n")
            if not text:
                return
        # The answer's own lines move, so the live line is out of their way.
        self.live.hide()
        if self.after_steps:
            self.live._write("\n")
            self.after_steps = False
        self._write_answer(text)

    def _tool_starts(self, event: dict) -> None:
        tool, args = str(event.get("tool") or "a tool"), _arguments(event)
        if tool.lower().startswith(_PLANS):
            self._read_plan(args)
            return
        if kind_of(tool) != "read":
            self._flush_reads()
        self._end_text()
        self.calls[str(event.get("tool_call_id") or tool)] = (tool, args, time.monotonic())
        self._now()

    def _read_plan(self, args: dict) -> None:
        todos = args.get("todos")
        if isinstance(todos, list) and todos:
            done = sum(isinstance(item, dict) and item.get("status") == "completed" for item in todos)
            self.plan = (done, len(todos))

    def _tool_says(self, event: dict) -> None:
        call = self.calls.get(str(event.get("tool_call_id") or event.get("tool") or ""))
        if call is not None and event.get("text"):
            tool, args, since = call
            self.live.show(now_text(tool, args), str(event["text"]), since=since)

    def _tool_ends(self, event: dict) -> None:
        call_id = str(event.get("tool_call_id") or event.get("tool") or "")
        if call_id not in self.calls:
            return
        tool, args, since = self.calls.pop(call_id)
        kind, now = kind_of(tool), time.monotonic()
        failed = bool(event.get("is_error"))
        if failed and "This non-interactive run cannot ask the user" in str(event.get("result") or ""):
            self.denied.add(call_id)
            self._flush_reads()
            self.refused(tool, args)
        elif kind == "read" and not failed:
            self.read_text = tr(f"Read {subject(tool, args) or 'a file'}", f"已读取 {subject(tool, args) or '一个文件'}")
            self.reads = [self.reads[0], now, self.reads[2] + 1] if self.reads else [since, now, 1]
        else:
            self._flush_reads()
            about = subject(tool, args)
            text = f"{tr(_DID[kind], _DID_ZH[kind])} {tool if kind == 'other' else about or tr('files', '文件')}"
            if kind == "edit" and not failed:
                self.files += [path for path in edited_files(tool, args) if path not in self.files]
            self._step(text, now - since, ok=not failed, counts=line_counts(tool, args) if kind == "edit" and not failed else None)
        self._now()

    def refused(self, tool: str, args: dict) -> None:
        pen = self.pen
        what = " ".join(part for part in ("" if kind_of(tool) == "run" else tool, subject(tool, args)) if part) or tool
        self.keep(f"{pen.mark('needs_input')} {pen.plain(terminal.clip(tr(f'Not allowed: {what}', f'不允许：{what}'), pen.width - 3, pen.ellipsis))}")
        self.keep(f"  {pen.dim(tr('Nobody can answer a question here, so it was refused.', '这里没有人可以回答询问，因此已拒绝。'))}")
        if self.run.permission_mode not in ("auto", "bypass"):
            self.keep(pen.hint(tr("add --permission-mode auto to allow it", "加 --permission-mode auto 可以允许")))

    def denials(self, events: list[dict]) -> None:
        """Refused calls the live events did not tell: a rule's, or one of a sub-agent."""
        for event in events:
            data = event.get("data") or {}
            if event.get("type") == "permission_denied" and str(data.get("tool_call_id") or "") not in self.denied:
                args = data.get("arguments") if isinstance(data.get("arguments"), dict) else {}
                what = subject(str(data.get("tool") or ""), args)
                self.keep(f"{self.pen.mark('needs_input')} {tr('Not allowed:', '不允许：')} {data.get('tool')}{' ' + what if what else ''}")

    def stopping(self) -> None:
        self.calls.clear()
        self._flush_reads()
        self._end_text()
        self.live.show(tr("Stopping", "正在停止"), tr("Ctrl+C again to leave at once", "再按一次 Ctrl+C 立即退出"))

    def reply(self, text: str) -> bool:
        """The turn's whole answer. Whether stdout already has it, or the rest
        of it was written here; ``False`` leaves printing it to the caller."""
        self.calls.clear()
        self._flush_reads()
        self.live.hide()
        if not self.streams:
            return False
        had, whole = self.answer.strip(), text.strip()
        if not whole or whole and had.endswith(whole):
            self._end_text()
            return bool(had) or not whole
        if had and whole.startswith(had):
            written = self.answer[len(self.answer.rstrip()):]
            self._write_answer(whole[len(had):].removeprefix(written) + "\n")
            return True
        self._end_text()
        if self.after_steps or had:
            self.live._write("\n")
        return False

    def finish(self) -> None:
        """The closing line."""
        if self.ended:
            return
        self.ended = True
        self.calls.clear()
        self._flush_reads()
        self._end_text()
        self.live.close()
        run, pen, took = self.run, self.pen, terminal.clock(time.monotonic() - self.started)
        ended = run.ended
        if ended == "completed":
            from openprogram.interfaces.cli.commands.conversations.targets import short_id

            facts = [tr(f"Done in {took}", f"完成，用时 {took}")]
            if self.files:
                facts.append(tr(f"{len(self.files)} file{'s' if len(self.files) > 1 else ''} edited", f"编辑了 {len(self.files)} 个文件"))
            tokens = self._spent()
            if tokens:
                facts.append(f"{_tokens(tokens)} tokens")
            if self.answer:
                self.live._write("\n")
            told = pen.dim(pen.plain(" · ".join([*facts, tr("conversation", "对话")])))
            self.live._write(f"{pen.mark('done')} {told} {short_id(run.session_id)}\n")

    def _spent(self) -> int:
        from openprogram.interfaces.cli.print_mode import print_turn

        try:
            return sum(row.input_tokens + row.cache_read_tokens + row.cache_write_tokens + row.output_tokens
                       for row in print_turn._ledger_rows(self.run)) if self.run.execution_id else 0
        except Exception:  # noqa: BLE001 - the figure is left out
            return 0

    def failed(self, message: str, *, kind: str | None = None) -> None:
        from openprogram.interfaces.cli.print_mode import print_turn

        text, hint = failure(message, kind=kind or self.run.error_reason, model=self.run.model)
        if not hint and "log in" in text.lower():
            hint = "openprogram providers status"
        if self.run.error_headline:
            text = tr(*self.run.error_headline)
        took = terminal.clock(time.monotonic() - self.started)
        self._close_with(f"{self.pen.mark('failed')} {tr(f'Failed after {took}: ', f'失败，用时 {took}：')}{self.pen.plain(text)}", hint,
                         note=print_turn.limit_line(self.run))

    def no_model(self) -> None:
        self._close_with(f"{self.pen.mark('failed')} {tr('No model is set up yet.', '还没有设置模型。')}", "openprogram setup",
                         more=f"{self.pen.dim(tr('From a script:', '在脚本中：'))} "
                              f"{self.pen.bold('openprogram providers login anthropic --api-key-stdin')}")

    def refuse_start(self, message: str, *hints: str) -> None:
        self._close_with(f"{self.pen.mark('failed')} {self.pen.plain(message)}", *hints)

    def stopped(self, message: str = "") -> None:
        """Stopped by a signal. ``message`` says what is not certain about it."""
        from openprogram.interfaces.cli.commands.conversations.targets import short_id

        took = terminal.clock(time.monotonic() - self.started)
        line = f"{self.pen.mark('failed')} " + tr(f"Stopped after {took}.", f"已停止，用时 {took}。")
        if self.files:
            names = ", ".join(_short_path(path) for path in self.files[:3]) + (", …" if len(self.files) > 3 else "")
            line += self.pen.plain(tr(f" {len(self.files)} file{'s were' if len(self.files) > 1 else ' was'} already changed: {names}",
                                      f"已更改 {len(self.files)} 个文件：{names}"))
        more = f'openprogram -p "{tr("go on", "继续")}" --resume {short_id(self.run.session_id)}' if self.run.execution_id and not self.run.private else ""
        self._close_with(line, note=message, more=more and f"{self.pen.dim(tr('Go on:', '继续：'))} {self.pen.bold(more)}")

    def _close_with(self, line: str, *hints: str, note: str = "", more: str = "") -> None:
        if self.ended:
            return
        self.ended = True
        self.calls.clear()
        self._flush_reads()
        self._end_text()
        self.live.close()
        lines = [line, *([f"  {self.pen.dim(self.pen.plain(note))}"] if note else []),
                 *(self.pen.hint(hint) for hint in hints if hint), *([f"  {more}"] if more else [])]
        self.live._write("\n".join(lines) + "\n")


def project_name(target: Any, *, bound: bool) -> str:
    """The project the run belongs to: the conversation's, or this folder's."""
    from pathlib import Path

    from openprogram.interfaces.cli.print_mode.print_session import folder_project_ids
    from openprogram.state.store.project import project_store

    with contextlib.suppress(Exception):  # a name to show, never a reason to fail
        if not target.new:
            project = project_store.project_for_session(target.session_id)
            return project.name if project is not None else ""
        if not bound:
            return ""
        # Looked up, not registered: that is the run's to do.
        here = folder_project_ids(".")
        if "" in here:
            return ""
        project = project_store.get_project(next(iter(here), ""))
        return project.name if project is not None else Path.cwd().name
    return ""


def for_run(run: Any, *, answer: bool = True) -> Progress | None:
    """The run's progress, or ``None`` where nobody watches a terminal.

    ``answer`` off keeps stdout for the end: a structured reply is one JSON line."""
    if not terminal.can_animate(sys.stderr):
        return None
    if run.output_format != "text" and terminal.is_tty(sys.stdout):
        # The record on stdout is on the same screen: a line changing in it would break it.
        return None
    return Progress(run, stream_answer=None if answer and run.output_format == "text" else False)


__all__ = ["Progress", "edited_files", "failure", "for_run", "kind_of", "line_counts", "now_text", "subject"]
