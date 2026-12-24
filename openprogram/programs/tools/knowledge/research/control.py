"""What a person does with a research, from every client.

An action that needs the agent (``start``, ``continue``, ``write``) moves the
research to its stage and returns the message that begins the turn; the client
sends it as a message of the conversation, so the turn has the model, effort,
tools and permissions chosen there. The others are done at once.
"""
from __future__ import annotations

import time
from typing import Any

from . import notes, running, state
from .state import ResearchError

#: The limits of a new research, by the setting that holds each.
LIMIT_SETTINGS = {"minutes": "research.max_minutes", "cost_usd": "research.max_cost_usd", "sources": "research.max_sources"}
MAX_QUESTIONS = 20


def default_limits() -> dict[str, Any]:
    from openprogram.state.settings import setting_value

    # A setting above the most a limit can be is that most: it does not keep a research from beginning.
    return state.checked_limits({key: min(setting_value(name) or 0, state.LIMIT_MAX[key]) for key, name in LIMIT_SETTINGS.items()})


def current(session_id: str, branch_id: str | None = None) -> dict | None:
    """The research the conversation is at, with a stage whose turn died stopped."""
    return state.settled(session_id, state.current(session_id, branch_id))


def begin(session_id: str, question: str, *, branch_id: str | None = None, limits: dict | None = None,
          review: bool | None = None) -> tuple[dict, str]:
    """A new research and the message its planning turn begins with."""
    from openprogram.state.settings import setting_value

    waiting = current(session_id, branch_id)
    if waiting is not None and waiting["status"] == "planning" and _unsent(waiting) and waiting["question"] == str(question).strip():
        return waiting, waiting["message"]
    if review is None:
        review = bool(setting_value("research.review_plan"))
    item = state.create(session_id, question, branch_id=branch_id, review=review, ask=bool(setting_value("research.ask_first")),
                        limits={**default_limits(), **state.checked_limits(limits or {})})
    return _sent(session_id, item, "planning")


def _sent(session_id: str, item: dict, stage: str) -> tuple[dict, str]:
    text = notes.message(item, stage)
    changed = state.update(session_id, item["id"], lambda now: now.update(message=text, stage=stage, execution_id=None))
    return changed or item, text


def _unsent(item: dict) -> bool:
    """Whether the message that begins the present stage did not become a turn yet: it can be sent again."""
    return not item.get("execution_id") and bool(item.get("message")) and item.get("stage") == item.get("status")


def check_free(session_id: str, branch_id: str | None = None) -> None:
    """Refuse to begin a stage while a reply is being written: its message could not be sent."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.projections.foreground import active_foreground_task

    store = default_store()
    task = active_foreground_task(store, session_id, selected_branch=branch_id)
    execution = store.get_execution(task["execution_id"]) if task else None
    if execution is not None and state.runs(execution):
        raise ResearchError("The agent is still answering in this conversation. Send this again when the reply has ended, or stop it first.",
                            "Agent 正在本对话中回复。请在回复结束后再发送，或者先停止它。")


def _idle(session_id: str, item: dict) -> None:
    if item.get("status") in ("planning", *state.WORKING):
        raise ResearchError("The agent is working on this research. Stop it first.",
                            "Agent 正在进行这项研究，请先停止。")


def start(session_id: str, research_id: str | None = None) -> tuple[dict, str]:
    """Begin or go on with the research of the plan."""
    item = _get(session_id, research_id)
    if item["status"] in ("planning", "researching") and _unsent(item):
        return item, item["message"]
    _idle(session_id, item)
    if item["status"] not in ("planned", "stopped"):
        raise ResearchError("This research has ended. Begin a new one: /research <question>",
                            "这项研究已结束。可以开始新的：/research <问题>")
    if not item.get("plan"):
        # The planning turn ended without a plan: it is planned again.
        item = state.update(session_id, item["id"], lambda now: now.update(status="planning", reason="", finish="")) or item
        return _sent(session_id, item, "planning")

    def change(now: dict) -> None:
        now.update(finish="", reason="")
        if running.over(now):
            raise ResearchError("A limit of this research is reached. Raise or remove it, or write the report: /research write",
                                "这项研究已达到上限。请提高或取消上限，或者写报告：/research write")
        now["status"] = "researching"

    item = state.update(session_id, item["id"], change) or item
    return _sent(session_id, item, "researching")


def write(session_id: str, research_id: str | None = None) -> tuple[dict, str]:
    """A report from what was read so far, by a new turn."""
    item = _get(session_id, research_id)
    if item["status"] == "writing" and _unsent(item):
        return item, item["message"]
    _idle(session_id, item)
    if item["status"] == "done":
        raise ResearchError("The report is written: /research report shows it. Ask for a change in an ordinary message.",
                            "报告已写好：/research report 可显示它。需要修改时，直接发送普通消息即可。")
    if not item.get("sources"):
        raise ResearchError("Nothing was read yet, so there is nothing to write from.",
                            "还没有阅读任何来源，没有可以写报告的内容。")
    item = state.update(session_id, item["id"], lambda now: now.update(
        status="writing", finish=now.get("finish") or "person", reason="")) or item
    return _sent(session_id, item, "writing")


def finish(session_id: str, research_id: str | None = None) -> tuple[dict, str]:
    """End searching now and have the report written: by the turn that runs, else by a new one."""
    item = _get(session_id, research_id)
    if item["status"] != "researching":
        if item["status"] == "writing" and not _unsent(item):
            return item, ""
        return write(session_id, item["id"])

    def change(now: dict) -> bool | None:
        if now.get("status") != "researching":
            return False
        now.update(status="writing", finish="person")
        return None

    item = state.update(session_id, item["id"], change) or item
    run = running.run_of(session_id, item["id"])
    if run is not None:
        run.tell_finish("person")
    return item, ""


def cancel(session_id: str, research_id: str | None = None) -> dict:
    """End a research without a report. What was read stays."""
    item = _get(session_id, research_id)
    if item["status"] not in state.OPEN:
        raise ResearchError("This research has ended already.",
                            "这项研究已经结束。")
    execution_id = item.get("execution_id") if item["status"] in ("planning", *state.WORKING) else None
    item = state.update(session_id, item["id"], lambda now: now.update(
        stage=now["status"], status="cancelled", reason="person")) or item
    if execution_id:
        from openprogram.runtime.execution.run_control.cancellation import cancel_execution

        cancel_execution(execution_id)
    return item


def set_plan(session_id: str, research_id: str | None = None, *, title: Any = None, questions: Any = None, approach: Any = None,
             revision: int | None = None) -> dict:
    """Change the plan while the agent does not work on it."""
    item = _get(session_id, research_id)
    if item["status"] not in ("planned", "stopped"):
        raise ResearchError("The plan can be changed before the research starts or after it was stopped.",
                            "只能在研究开始之前或停止之后更改计划。")

    def change(now: dict) -> None:
        if revision is not None and (now.get("plan") or {}).get("revision") != revision:
            raise ResearchError("The plan changed meanwhile. Look at it again before you change it.",
                                "计划在此期间已变化，请重新查看后再更改。")
        plan = dict(now.get("plan") or {"title": now["title"], "questions": [], "approach": "", "revision": 0})
        given = checked_plan(plan["title"] if title is None else title, plan["questions"] if questions is None else questions,
                             plan["approach"] if approach is None else approach)
        now["plan"] = {**given, "revision": int(plan.get("revision") or 0) + 1, "by": "person"}
        now["title"] = given["title"] or now["title"]

    return state.update(session_id, item["id"], change) or item


def checked_plan(title: Any, questions: Any, approach: Any) -> dict:
    if isinstance(questions, str):
        questions = questions.splitlines()
    if not isinstance(questions, list):
        raise ResearchError("questions must be a list of texts")
    kept = [" ".join(str(question).split())[:500] for question in questions if str(question).strip()]
    if not kept:
        raise ResearchError("A plan needs at least one question.",
                            "计划至少需要一个问题。")
    if len(kept) > MAX_QUESTIONS:
        raise ResearchError(f"A plan has at most {MAX_QUESTIONS} questions.", f"计划最多包含 {MAX_QUESTIONS} 个问题。")
    return {"title": state.title_of(str(title or "")), "questions": kept, "approach": " ".join(str(approach or "").split())[:1000]}


def set_limits(session_id: str, research_id: str | None, values: dict) -> dict:
    """Change limits, also while the agent searches. A lower one takes hold at the next call."""
    item = _get(session_id, research_id)
    if item["status"] not in state.OPEN:
        raise ResearchError("This research has ended.",
                            "这项研究已结束。")
    limits = state.checked_limits(values)
    if not limits:
        raise ResearchError("Name a limit: minutes=30 cost=5 sources=60 (0 removes it)",
                            "请写出上限：minutes=30 cost=5 sources=60（0 表示取消）")
    changed = state.update(session_id, item["id"], lambda now: now["limits"].update(limits)) or item
    run = running.run_of(session_id, item["id"])
    if run is not None:
        run.look()
    return changed


def remove(session_id: str, research_id: str) -> dict:
    item = _get(session_id, research_id)
    _idle(session_id, item)
    return state.delete(session_id, item["id"])


def _get(session_id: str, research_id: str | None) -> dict:
    item = state.settled(session_id, state.require(session_id, research_id))
    if item is None:
        raise ResearchError("This conversation has no research.",
                            "本对话没有研究。")
    return item


# ── what the agent hands in ───────────────────────────────────────────────

def save_plan(session_id: str, research_id: str, plan: dict, *, start_now: bool = False) -> dict:
    """The agent's plan. It waits for the person unless they asked to go on without seeing it."""
    given = checked_plan(plan.get("title"), plan.get("questions"), plan.get("approach"))

    def change(now: dict) -> None:
        if now["status"] not in ("planning", "planned", *state.WORKING):
            raise ResearchError("There is no research to plan. The person begins one with /research <question>.")
        now["plan"] = {**given, "revision": int((now.get("plan") or {}).get("revision") or 0) + 1, "by": "agent"}
        now["title"] = given["title"] or now["title"]
        if now["status"] in ("planning", "planned"):
            now["status"] = "researching" if start_now or not now.get("review") else "planned"

    item = state.update(session_id, research_id, change)
    if item is None:
        raise ResearchError("This research was removed.")
    return item


def save_report(session_id: str, research_id: str, markdown: str, title: str = "", *, execution_id: str = "") -> dict:
    """Check and store a report; what the check found. A second text of the same turn replaces the first."""
    import json

    from . import report

    item = state.require(session_id, research_id)
    if not str(markdown or "").strip():
        raise ResearchError("The report is empty.")
    found = report.analyse(markdown, item.get("sources") or [],
                           lambda n: state.read_part(session_id, research_id, f"source-{n}.txt") or "")
    if not found["text"].strip():
        raise ResearchError("The report holds nothing but a title or a list of sources.")
    found["title"] = state.title_of(title) if title.strip() else found["title"] or item["title"]
    versions = item.get("versions") or []
    same = bool(versions and execution_id and versions[-1].get("execution_id") == execution_id)
    number = versions[-1]["version"] if same else (versions[-1]["version"] if versions else 0) + 1
    stamp = time.time()
    document = {**found, "version": number, "created_at": stamp, "partial": item.get("finish") or "", "sources": item.get("sources") or [],
                "question": item["question"], "language": item.get("language") or "en"}
    state.write_part(session_id, research_id, f"report-{number}.json", json.dumps(document, ensure_ascii=False))
    entry = {"version": number, "created_at": stamp, "title": found["title"], "execution_id": execution_id,
             "cited": len(found["cited"]), **{key: found[key] for key in ("statements", "unsourced_count", "own_count", "figures_count")}}
    dropped: list[int] = []

    def change(now: dict) -> None:
        kept = [one for one in now.get("versions") or [] if one["version"] != number] + [entry]
        dropped.extend(one["version"] for one in kept[:-state.MAX_VERSIONS])
        now.update(status="done", reason="", title=found["title"], report=entry, versions=kept[-state.MAX_VERSIONS:])

    state.update(session_id, research_id, change)
    run = running.run_of(session_id, research_id)
    if run is not None:
        run.reported = True
    for old in dropped:
        state.remove_part(session_id, research_id, f"report-{old}.json")
    return document


def read_report(session_id: str, research_id: str, version: int | None = None) -> dict | None:
    """A stored report; the newest without a version."""
    import json

    item = state.require(session_id, research_id)
    number = version or (item.get("report") or {}).get("version")
    content = state.read_part(session_id, research_id, f"report-{int(number)}.json") if number else None
    return json.loads(content) if content else None


__all__ = ["begin", "cancel", "check_free", "checked_plan", "current", "default_limits", "finish", "read_report", "remove", "save_plan", "save_report",
           "set_limits", "set_plan", "start", "write"]
