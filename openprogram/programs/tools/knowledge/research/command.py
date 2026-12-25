"""``/research`` (``/deep-research``) in the Web composer, the terminal interface, the channels and ``openprogram -p``."""
from __future__ import annotations

import re
import shlex
from typing import Any

from openprogram.host._platform.language import current, told
from openprogram.host._platform.lean_imports import on_use

from . import control, notes, state

# Loaded when a report is saved as a file, not with the tools.
export = on_use(f"{__package__}.export")

HELP = """/research <question> — plan in-depth research, show the plan, then write a report with sources
/research --now <question> — research at once, without showing the plan first
  options before the question: --minutes 30  --cost 5  --sources 60  (0 for no limit)
/research — where the research of this conversation stands
/research start | continue — begin, or go on after a stop
/research finish — stop searching and write the report from what was read
/research plan <n> <question> | plan add <question> | plan remove <n> | plan title <title>
/research limits minutes=30 cost=5 sources=60 — change the limits (0 removes one)
/research report [md|html|pdf|docx] [FILE] — show the report, or write it to a file
/research cancel — end the research without a report
/research --question <text> — a question that begins with one of the words above"""

HELP_ZH = """/research <问题> — 先制定深度研究的计划并给你看，再写出带来源的报告
/research --now <问题> — 立即研究，不先显示计划
  写在问题前的选项：--minutes 30  --cost 5  --sources 60（0 表示不限）
/research — 查看本对话中的研究进行到哪一步
/research start | continue — 开始，或在停止后继续
/research finish — 停止搜索，根据已阅读的内容写报告
/research plan <序号> <问题> | plan add <问题> | plan remove <序号> | plan title <标题>
/research limits minutes=30 cost=5 sources=60 — 更改上限（0 表示取消）
/research report [md|html|pdf|docx] [文件] — 显示报告，或写入文件
/research cancel — 结束研究，不写报告
/research --question <文字> — 问题以上面某个词开头时使用"""

_LIMIT_NAMES = {"minutes": "minutes", "time": "minutes", "cost": "cost_usd", "cost_usd": "cost_usd", "usd": "cost_usd", "sources": "sources"}

STATUS = {
    "planning": ("planning", "正在制定计划"), "planned": ("the plan waits for you", "计划等待你确认"),
    "researching": ("researching", "正在研究"), "writing": ("writing the report", "正在写报告"), "done": ("finished", "已完成"),
    "stopped": ("stopped", "已停止"), "cancelled": ("ended without a report", "已结束，没有报告"),
}
STOPPED = {
    "person": ("you stopped it", "你停止了它"), "failed": ("the reply failed", "回复失败"), "restart": ("OpenProgram ended meanwhile", "OpenProgram 中途退出"),
    "limit": ("a limit was reached", "达到上限"), "no_plan": ("the reply held no plan", "回复中没有计划"),
    "no_report": ("the reply ended without a report", "回复结束时没有写出报告"), "not_started": ("its message was not sent", "消息没有发出"),
}



def status_text(item: dict | None, chinese: bool | None = None) -> str:
    """Where a research stands, for a command line; in the reader's language unless ``chinese`` says one."""
    chinese = current() == "zh" if chinese is None else chinese
    at = 1 if chinese else 0
    if item is None:
        return ("本对话没有研究。用 /research <问题> 开始。" if chinese else "This conversation has no research. Begin one: /research <question>")
    word = STATUS.get(item["status"], (item["status"],) * 2)[at]
    if item["status"] == "stopped" and item.get("reason") in STOPPED:
        word += f" ({STOPPED[item['reason']][at]})"
    spent, limits = item.get("spent") or {}, item.get("limits") or {}
    minutes = state.seconds(item) / 60

    def of(value: str, limit: Any, unit: str = "") -> str:
        return f"{value}/{limit:g}{unit}" if limit else f"{value}{unit}"

    cost = f"{'' if spent.get('cost_known', True) else '≥'}${float(spent.get('cost_usd') or 0):.2f}"
    lines = [f"{item['title']} — {word}"]
    plan = item.get("plan") or {}
    lines += [f"  {number}. {question}" for number, question in enumerate(plan.get("questions") or [], 1)]
    numbers = (f"{int(item.get('search_count') or 0)} 次搜索，来源 {of(str(len(item.get('sources') or [])), limits.get('sources'))}，"
               f"时间 {of(f'{minutes:.1f}', limits.get('minutes'), ' 分钟')}，费用 {of(cost, limits.get('cost_usd'))}" if chinese else
               f"{int(item.get('search_count') or 0)} searches, sources {of(str(len(item.get('sources') or [])), limits.get('sources'))}, "
               f"time {of(f'{minutes:.1f}', limits.get('minutes'), ' min')}, cost {of(cost, limits.get('cost_usd'))}")
    lines.append(f"  {numbers}")
    report = item.get("report")
    if report:
        lines.append(f"  报告：引用 {report['cited']} 个来源，{report['unsourced_count']} 句无来源。/research report 显示它。" if chinese else
                     f"  Report: {report['cited']} sources cited, {report['unsourced_count']} statements without one. /research report shows it.")
    follow = {"planned": "/research start · /research plan … · /research cancel", "researching": "/research finish",
              "stopped": "/research continue · /research finish · /research cancel"}.get(item["status"])
    return "\n".join([*lines, f"  {follow}"] if follow else lines)


def _limits(words: list[str]) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for word in words:
        name, separator, value = word.partition("=")
        key = _LIMIT_NAMES.get(name.lstrip("-").lower())
        if not separator or key is None:
            raise state.ResearchError(f"Not a limit: {word}. Write minutes=30 cost=5 sources=60",
                                      f"不是上限：{word}。写法：minutes=30 cost=5 sources=60")
        values[key] = value.strip().lstrip("$")
    return state.checked_limits(values)


def _question(raw: str) -> tuple[str, dict, bool | None]:
    """The question with the options in front of it."""
    limits: dict[str, Any] = {}
    review: bool | None = None
    rest = raw.strip()
    while True:
        option = re.match(r"--(now|plan|question|minutes|time|cost|sources)(?:(?:\s+|=)(\S+))?(?:\s+|$)", rest)
        if option is None:
            unknown = re.match(r"--[a-z][\w-]*", rest)
            if unknown:
                raise state.ResearchError(f"Unknown option {unknown[0]}. There are --now, --plan, --minutes 30, --cost 5 and --sources 60; "
                                          "--question before a question that begins with --.",
                                          f"未知的选项 {unknown[0]}。可用的有 --now、--plan、--minutes 30、--cost 5、--sources 60；"
                                          "问题本身以 -- 开头时，在前面写 --question。")
            return rest, limits, review
        name = option[1]
        if name in ("now", "plan", "question"):
            rest = rest[2 + len(name):].lstrip()
            if name == "question":
                return rest, limits, review
            review = name == "plan"
            continue
        limits.update(_limits([f"{name}={option[2] or ''}"]))
        rest = rest[option.end():]


def _plan(session_id: str, branch_id: str | None, words: str) -> dict:
    item = control.current(session_id, branch_id)
    if item is None:
        raise state.ResearchError("This conversation has no research.",
                                  "本对话没有研究。")
    questions = list((item.get("plan") or {}).get("questions") or [])
    head, _, rest = words.strip().partition(" ")
    rest = rest.strip()
    if head == "title" and rest:
        return control.set_plan(session_id, item["id"], title=rest, questions=questions or [rest])
    if head == "add" and rest:
        return control.set_plan(session_id, item["id"], questions=[*questions, rest])
    number = rest if head == "remove" else head
    if not number.isdigit() or not 1 <= int(number) <= len(questions) or (head != "remove" and not rest):
        raise state.ResearchError("Write: /research plan 2 <question>, plan add <question>, plan remove 2, or plan title <title>",
                                  "写法：/research plan 2 <问题>、plan add <问题>、plan remove 2 或 plan title <标题>")
    if head == "remove":
        questions.pop(int(number) - 1)
    else:
        questions[int(number) - 1] = rest
    return control.set_plan(session_id, item["id"], questions=questions)


def _report(session_id: str, item: dict | None, words: list[str], chinese: bool, scoped: bool) -> str:
    report = control.read_report(session_id, item["id"]) if item else None
    if report is None:
        return "这项研究还没有报告。" if chinese else "This research has no report yet."
    language = report.get("language") or "en"
    form = words[0].lower() if words and words[0].lower() in export.FORMATS else ""
    target = " ".join(words[1:] if form else words)
    if not form and not target:
        return export.markdown(report, language)
    if scoped:
        # A file is written on this computer: that is for the owner to ask for, at a client of this computer.
        return ("这里不能写入文件。所有者可以在 OpenProgram 中保存报告。" if chinese else
                "A file cannot be written from here. The owner can save the report in OpenProgram.")
    from pathlib import Path

    form = form or Path(target).suffix.lstrip(".").lower()
    if form not in export.FORMATS:
        raise state.ResearchError(f"The format is one of {', '.join(export.FORMATS)}.", f"格式只能是 {'、'.join(export.FORMATS)}。")
    path = Path(target).expanduser() if target else Path(export.file_name(report, form))
    if not path.is_absolute():
        from openprogram.host.runtime_facts import session_workdir

        path = Path(session_workdir(session_id) or Path.home()) / path
    if path.exists():
        raise state.ResearchError(f"{path} exists already. Name another file.", f"{path} 已存在，请换一个文件名。")
    from openprogram.host.resources.page_pdf import NoBrowser

    try:
        content = export.export(report, form, language)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as file:
            file.write(content)
    except NoBrowser as exc:
        raise state.ResearchError(str(exc), "生成 PDF 需要 Chrome、Edge 或 Chromium，此电脑上没有安装。可以用 /research report html 保存网页，"
                                            "在浏览器中打开后选择“打印”，再存为 PDF。") from exc
    except (OSError, RuntimeError) as exc:
        raise state.ResearchError(f"The report was not written to {path}: {exc}", f"报告没有写入 {path}：{exc}") from exc
    return f"报告已写入 {path}" if chinese else f"The report was written to {path}"


def research_command(session_ctx: dict, raw_args: str) -> dict:
    """The handler of ``register_shared_builtin``: ``text`` is shown, ``send_text`` begins a turn."""
    session_id = str((session_ctx or {}).get("session_id") or "")
    branch_id = (session_ctx or {}).get("branch_id") or _branch(session_id)
    raw = (raw_args or "").strip()
    # In the client's language; from a client that has not said one, in that of the research.
    language = told()
    chinese = (language or state.language_of(raw)) == "zh"
    if not session_id:
        return {"text": "没有打开的对话。" if chinese else "No active conversation."}
    if not language:
        chinese = chinese or (state.current(session_id, branch_id) or {}).get("language") == "zh"
    try:
        return _run(session_id, branch_id, raw, chinese, bool((session_ctx or {}).get("scoped")))
    except state.ResearchError as exc:
        text = exc.zh if chinese else str(exc)
        # What was typed left the input box: it is given back with the reason.
        return {"text": f"{text}\n\n/research {raw}" if raw and begins_question(raw) else text}


def _branch(session_id: str) -> str | None:
    from openprogram.runtime.context.session_database import default_db

    return (default_db().get_session(session_id) or {}).get("active_branch_id") if session_id else None


def begins_question(raw: str) -> bool:
    """Whether what follows the command is a question: "report" and the like can begin one, so a control
    stands alone or with what it takes."""
    words = raw.split()
    head = words[0].lower() if words else "status"
    alone = head in {"status", "help", "start", "continue", "finish", "write", "cancel", "end", "clear"} and len(words) <= 1
    takes = (head in {"limits", "limit"} and all("=" in word for word in words[1:])
             or head == "plan" and bool(re.match(r"(add|remove|title|\d+)\b", " ".join(words[1:])))
             or head == "report" and (len(words) == 1 or words[1].lower() in export.FORMATS
                                      or bool(re.search(r"\.(md|html|pdf|docx)[\"']?$", raw, re.IGNORECASE))))
    return not (alone or takes)


def _run(session_id: str, branch_id: str | None, raw: str, chinese: bool, scoped: bool) -> dict:
    if begins_question(raw):
        question, limits, review = _question(raw)
        if not question:
            raise state.ResearchError("Write what to find out: /research <question>",
                                      "请写出要研究的问题：/research <问题>")
        control.check_free(session_id, branch_id)
        _, message = control.begin(session_id, question, branch_id=branch_id, limits=limits, review=review)
        return {"send_text": message}
    words = raw.split()
    head = words[0].lower() if words else "status"
    item = control.current(session_id, branch_id)
    if head == "help":
        return {"text": HELP_ZH if chinese else HELP}
    if head == "status" or item is None:
        return {"text": status_text(item, chinese)}
    if head in {"start", "continue"}:
        control.check_free(session_id, branch_id)
        return {"send_text": control.start(session_id, item["id"])[1]}
    if head in {"finish", "write"}:
        if item["status"] not in ("researching", "writing"):
            control.check_free(session_id, branch_id)
        _, message = control.finish(session_id, item["id"])
        if message:
            return {"send_text": message}
        return {"text": "搜索已结束，正在根据已阅读的内容写报告。" if chinese else "Searching has ended; the report is being written from what was read."}
    if head in {"cancel", "end", "clear"}:
        control.cancel(session_id, item["id"])
        return {"text": "研究已结束，已阅读的内容会保留。" if chinese else "The research has ended. What was read stays."}
    if head == "plan":
        return {"text": status_text(_plan(session_id, branch_id, raw[len(words[0]):]), chinese)}
    if head in {"limits", "limit"}:
        if len(words) > 1:
            item = control.set_limits(session_id, item["id"], _limits(words[1:]))
        return {"text": (f"上限：{notes.limits_text(item['limits'], True)}" if chinese else f"Limits: {notes.limits_text(item['limits'])}")}
    try:
        rest = shlex.split(raw[len(words[0]):], posix=False)
    except ValueError:
        rest = words[1:]
    return {"text": _report(session_id, item, [word.strip("\"'") for word in rest], chinese, scoped)}


__all__ = ["HELP", "STATUS", "STOPPED", "begins_question", "research_command", "status_text"]
