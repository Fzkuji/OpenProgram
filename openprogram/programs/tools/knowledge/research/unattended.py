"""A research begun by a scheduled task: ``/research <question>`` as the task's prompt.

Nobody is there to see a plan, to answer a question or to raise a limit, so
such a research begins at once, asks nothing and always has a time limit that
leaves room to write the report within a scheduled run's own limit. The report
is the run's result: it goes where the task's message goes, as a Word file.
A run that ends without a report counts as failed, with the reason.

Registered as the ``task_command`` of the runtime's turn moments; the
Scheduler (``runtime/scheduler``) calls it when a task is saved, when a run
begins and when it has ended.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from openprogram.host._platform.lean_imports import on_use

from . import command, control, notes, state

# Loaded when a report is sent, not with the tools.
export = on_use(f"{__package__}.export")

_log = logging.getLogger(__name__)

_COMMAND = re.compile(r"/(?:deep-)?research(?=\s|$)", re.IGNORECASE)
#: Left of a scheduled run's time for the last search and the report.
WRITING_MINUTES = 20
#: A reply longer than this is the report itself, which the file holds; the message has its first paragraph.
_MESSAGE_CHARS = 1500


def most_minutes() -> int:
    """The longest time a scheduled research may search."""
    from openprogram.runtime.scheduler.time_limits import SCHEDULED_RUN_LIMIT_S

    return int(SCHEDULED_RUN_LIMIT_S // 60) - WRITING_MINUTES


def handles(text: str) -> bool:
    return bool(_COMMAND.match(str(text or "").strip()))


def _parsed(text: str) -> tuple[str, dict[str, Any]]:
    """(the question, the limits written before it); ``ResearchError`` says why a task cannot run it."""
    raw = _COMMAND.sub("", str(text or "").strip(), count=1).strip()
    if not command.begins_question(raw):
        raise state.ResearchError(
            "Write the question after /research. In a task it begins a new research; status, start, finish, plan, limits, report and "
            "cancel are for the research of a conversation. A question that begins with such a word goes after --question.",
            "请在 /research 后写出问题。在任务中它会开始一项新的研究；status、start、finish、plan、limits、report 和 cancel "
            "用于对话中的研究。问题以这些词开头时，在前面写 --question。")
    question, limits, review = command._question(raw)  # noqa: SLF001 - the same package
    if not question:
        raise state.ResearchError("Write what to find out: /research <question>", "请写出要研究的问题：/research <问题>")
    if review:
        raise state.ResearchError("Leave out --plan: a task runs with nobody there to approve a plan.",
                                  "请去掉 --plan：任务运行时没有人确认计划。")
    if (limits.get("minutes") or 0) > most_minutes():
        raise state.ResearchError(f"A research in a task can search for {most_minutes()} minutes at most, so that its report is "
                                  "written within the 2 hours of a scheduled run.",
                                  f"任务中的研究最多搜索 {most_minutes()} 分钟，这样报告才能在定时运行的 2 小时内写完。")
    return question, limits


def check(text: str) -> None:
    """Refuse a task whose prompt cannot run; ``ValueError`` with ``zh`` for the person."""
    if handles(text):
        _parsed(text)


def begin(session_id: str, branch_id: str | None, text: str, task_id: str, beside: str = "") -> dict[str, str] | None:
    """Begin the research of a task's run; ``None`` for a prompt that is none.

    ``beside`` is what the run's message has after the prompt (the event that started it). The answer
    has the ``message`` of the run, or ``busy``, why this run is left out."""
    if not handles(text):
        return None
    question, limits = _parsed(text)
    before = control.current(session_id, branch_id)
    if before is not None and before["status"] in ("planning", *state.WORKING):
        return {"busy": state.say(before, "a research is going on in the task's branch", "任务的分支中有一项研究正在进行")}
    if before is not None and before["status"] in state.OPEN:
        # A run that was stopped left it, or the person did; each run is a research of its own. What was read stays.
        state.update(session_id, before["id"], lambda now: now.update(stage=now["status"], status="cancelled", reason="replaced"))
    limits = {**control.default_limits(), **limits}
    limits["minutes"] = min(limits.get("minutes") or most_minutes(), most_minutes())
    item = state.create(session_id, question, branch_id=branch_id, limits=limits, review=False, ask=False)
    message = notes.message(item, "planning") + beside
    state.update(session_id, item["id"], lambda now: now.update(task=task_id, message=message, stage="planning", execution_id=None))
    return {"message": message}


def of_turn(request: Any) -> dict | None:
    """The research a run of a task works on, for its own turn and for one that goes on with it."""
    task = getattr(request, "scheduled_task", None)
    task_id = str(task.get("id") or "") if isinstance(task, dict) else ""
    if not task_id:
        return None
    item = next((one for one in reversed(state.load(request.session_id)) if one.get("task")), None)
    if item is None or item["task"] != task_id:
        return None
    goes_on = getattr(request, "restart_resume", False) or getattr(request, "limit_continuation", None)
    sent = state.without_files(str(getattr(request, "user_text", "") or ""))
    return item if goes_on or sent == state.without_files(str(item.get("message") or "")) else None


def outcome(session_id: str, execution_id: str, reply: str) -> dict[str, Any] | None:
    """What the run has for the person: ``text`` and ``files``, or ``failed``; ``None`` for a run without a research."""
    item = next((one for one in reversed(state.load(session_id))
                 if one.get("task") and (one.get("execution_id") == execution_id or execution_id in (one.get("executions") or []))), None)
    if item is None:
        return None
    report = control.read_report(session_id, item["id"]) if item["status"] == "done" else None
    if report is None:
        en, zh = command.STOPPED.get(item.get("reason") or "no_report", command.STOPPED["no_report"])
        said = " ".join(str(reply or "").split())[:300]
        return {"failed": state.say(item, f"The research ended without a report: {en}", f"研究结束时没有报告：{zh}") + (f". {said}" if said else "")}
    text = _message(item, report, str(reply or "").strip())
    marker, files = _file(session_id, report)
    return {"text": f"{text}\n\n{marker}".strip(), "files": files}


def _message(item: dict, report: dict, reply: str) -> str:
    """The message beside the report: the agent's own words, or the report's first paragraph when its reply was the report."""
    from openprogram.runtime.scheduler.task_branch import is_quiet, unable_reason

    if len(reply) > _MESSAGE_CHARS or is_quiet(reply) or unable_reason(reply) is not None:
        blocks = [block.strip() for block in export.MARKS.sub("", report["text"]).split("\n\n")]
        first = next((block for block in blocks if block and not block.startswith(("#", "|", "```"))), "")
        reply = f"**{report['title']}**\n\n{first[:_MESSAGE_CHARS]}".strip()
    limit = report.get("partial")
    if limit in state.LIMIT_NAMES:
        en, zh = state.LIMIT_NAMES[limit]
        reply += "\n\n" + state.say(item, f"The search ended at the limit of {en}; the report names what stays open.",
                                    f"搜索因达到{zh}上限而结束；报告中列出了尚未解决的问题。")
    return reply


def _file(session_id: str, report: dict) -> tuple[str, list[str]]:
    """The report as a file the conversation keeps: its marker, and its path. A web page where Word cannot be written."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.messages.attachment_markers import format_marker
    from openprogram.state.store.session.files.held import hold

    folder = default_db()._session_dir(session_id)
    for form in ("docx", "html"):
        try:
            content, name = export.export(report, form, report.get("language") or "en"), export.file_name(report, form)
            path = hold(folder, content, name=name, type=export.FORMATS[form], attached=True)
            return format_marker(name, path, len(content)), [str(path)]
        except Exception:  # noqa: BLE001 - the report itself is kept, and the message still goes out
            _log.warning("report of %s not written as %s", session_id, form, exc_info=True)
    return "", []


__all__ = ["WRITING_MINUTES", "begin", "check", "handles", "most_minutes", "of_turn", "outcome"]
