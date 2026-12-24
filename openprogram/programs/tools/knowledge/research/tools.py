"""The agent's three tools of a research: the plan, the sources read, the report."""
from __future__ import annotations

from openprogram.programs._host.runtime import ToolReturn, function

#: The most text of a source given at once.
SOURCE_CHARS = 30_000


def _here() -> tuple[str, dict]:
    """The conversation and the research its turn works on."""
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.execution.run_control import get_current_session_id

    from . import state
    from .running import current_run

    run = current_run.get()
    if run is not None:
        run.flush()  # what the calls just before this one read
        item = state.find(run.session_id, run.research_id)
        if item is not None:
            return run.session_id, item
    session_id = get_current_session_id() or ""
    item = state.current(session_id, getattr(get_turn_request(), "branch_id", None)) if session_id else None
    if item is None:
        raise state.ResearchError("This conversation has no research. The person begins one with /research <question>.")
    return session_id, item


def _own_turn() -> None:
    """Plan and report are the conversation's own agent's to hand in, not a helper's, who knows a part."""
    from .running import is_helper
    from .state import ResearchError

    if is_helper.get():
        raise ResearchError("The agent that started you hands in the plan and the report. End your reply with your findings and "
                            "the [S..] numbers of their sources.")


def _refused(exc: Exception) -> ToolReturn:
    return ToolReturn(text=f"Error: {exc}", is_error=True)


@function(name="research_plan", toolset=["research"], unsafe_in=["wechat", "telegram"], description=(
    "Hand in or change the plan of the in-depth research this conversation is at (/research). Only when a research note asks for it. "
    "questions: 3 to 7 questions the report answers, each one sentence. start=true begins the research, only when the person said so."))
def research_plan(title: str = "", questions: list[str] | None = None, approach: str = "", start: bool = False) -> str | ToolReturn:
    from . import control, notes, state
    from .running import current_run

    try:
        _own_turn()
        session_id, item = _here()
        plan = item.get("plan") or {}
        if item["status"] == "planned" and start and not questions:
            title, questions, approach = plan.get("title", ""), plan.get("questions"), plan.get("approach", "")
        before = item["status"]
        item = control.save_plan(session_id, item["id"], {"title": title, "questions": questions, "approach": approach}, start_now=start)
    except state.ResearchError as exc:
        return _refused(exc)
    if item["status"] == "planned":
        return "The plan is shown to the person, who can change it and starts the research. Do not start it; end your reply with one sentence."
    run = current_run.get()
    if before == "planned" and run is not None and not run.active:
        run.activate()
    return "The plan is saved. Go on with the research now.\n\n" + notes.note(item, alone=run is not None and run.alone)


@function(name="research_sources", toolset=["research"], unsafe_in=["wechat", "telegram"], description=(
    "The sources read in this conversation's in-depth research. Without number: the list with their numbers. With number: the text that "
    "was read, from offset on. find: only the passages that hold these words."))
def research_sources(number: int | None = None, offset: int = 0, find: str = "") -> str | ToolReturn:
    from . import state

    try:
        session_id, item = _here()
    except state.ResearchError as exc:
        return _refused(exc)
    sources = item.get("sources") or []
    if number is None:
        if not sources:
            return "Nothing was read yet."
        return "\n".join(f"[S{source['n']}] {source.get('title') or ''} — {source['address']} ({source['kind']}, {source.get('length') or 0} characters)"
                         for source in sources)
    source = next((one for one in sources if one["n"] == number), None)
    if source is None:
        return ToolReturn(text=f"Error: there is no source S{number}.", is_error=True)
    text = state.read_part(session_id, item["id"], f"source-{number}.txt") or ""
    head = f"[S{number}] {source.get('title') or ''} — {source['address']}\n\n"
    if not text:
        return head + "Its text is not kept here: it was read by the provider's search or by an outside agent."
    if find.strip():
        words = find.casefold().split()
        passages = [part.strip() for part in text.split("\n") if all(word in part.casefold() for word in words)]
        return head + ("\n\n".join(passages)[:SOURCE_CHARS] or "No passage holds all these words.")
    part = text[max(0, offset):max(0, offset) + SOURCE_CHARS]
    more = max(0, offset) + len(part)
    return head + part + (f"\n\n[{len(text) - more} more characters: offset={more}]" if more < len(text) else "")


@function(name="research_report", toolset=["research"], unsafe_in=["wechat", "telegram"], description=(
    "Hand in the report of this conversation's in-depth research, or a changed version of it: the whole text in Markdown. Cite sources "
    "by their numbers, [S3], and mark your own conclusions with [own]. It is checked against what was read and shown to the person as a page."))
def research_report(markdown: str, title: str = "") -> str | ToolReturn:
    from openprogram.runtime.execution.run_control import get_current_execution_id

    from . import control, state

    try:
        _own_turn()
        session_id, item = _here()
        if item["status"] == "planned" or item["status"] == "planning" and item.get("review"):
            raise state.ResearchError("The research has not begun. The person starts it from the plan.")
        if item["status"] == "cancelled":
            raise state.ResearchError("The person ended this research without a report.")
        found = control.save_report(session_id, item["id"], markdown, title, execution_id=get_current_execution_id() or "")
    except state.ResearchError as exc:
        return _refused(exc)
    return report_answer(found)


def report_answer(found: dict) -> str:
    """What the check found, for the agent to correct."""
    lines = [f"The report is saved as version {found['version']} and shown to the person: {len(found['cited'])} sources cited, "
             f"{found['statements']} statements checked."]

    def listed(title: str, entries: list[str], count: int) -> None:
        if entries:
            lines.append(f"{title} ({count}):")
            lines.extend(f"- {entry[:240]}" for entry in entries[:15])

    listed("Statements without a source that was read", found["unsourced"], found["unsourced_count"])
    listed("Figures that stand in none of the cited sources",
           [f"{', '.join(entry['figures'])}: {entry['text']}" for entry in found["figures"]], found["figures_count"])
    listed("Numbers cited that no source has", found["unknown"], len(found["unknown"]))
    listed("Addresses named that were not read", found["unread"], len(found["unread"]))
    if len(lines) > 1:
        lines.append("Correct what you can and call research_report once more with the whole text; what stays is marked for the reader. "
                     "Do not add a citation that does not support its statement.")
    lines.append("Then end with a reply of at most five sentences and do not repeat the report.")
    return "\n".join(lines)


__all__ = ["report_answer", "research_plan", "research_report", "research_sources"]
