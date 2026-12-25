"""How a research takes part in the turns of its conversation.

Registered when the package loads (``runtime/conversation/turn_hooks``):

* ``turn_scope``: a turn of a research's stage, and the helper agents it
  starts, work for one ``running.Run``;
* ``turn_events``: searches run by the model's provider and the calls of an
  outside agent, which do not pass OpenProgram's own tool calls;
* ``turn_notes`` / ``outside_notes``: what the agent does at this stage;
* ``reply_ended``: a plan or a report given as the reply itself;
* ``execution_terminal``: a stage whose turn ended without its result stops;
* ``turn_prompt`` and ``task_command``: a research that a scheduled task
  begins (``unattended``), whose turn gets no notes beside its message.

``tool.result`` is where OpenProgram's own calls are read: the number of a
source goes back to the model with the text. The rewriter is registered while
a research runs and only then.
"""
from __future__ import annotations

import json
import logging
import threading
from contextlib import contextmanager
from typing import Any

from openprogram.host._platform.lean_imports import on_use
from openprogram.runtime.conversation import turn_hooks

from . import running, state, unattended

# Loaded when a research runs, not with the tools.
ledger = on_use(f"{__package__}.ledger")

_log = logging.getLogger(__name__)

OWNER = "research"
_rewriter: Any = None
_rewriter_users = 0
_lock = threading.Lock()


def _counts(request: Any) -> bool:
    """Whether a turn is the conversation's own work: no check of a Goal, no check-in, no step of an update.

    A run of a scheduled task counts when it began the research itself."""
    from openprogram.runtime.permissions.identity import check_in

    return not (getattr(request, "goal_verification", None) or check_in(request)
                or str(getattr(request, "source", "") or "").startswith("self_update_")
                or getattr(request, "background", False) and unattended.of_turn(request) is None)


def _helper(request: Any) -> bool:
    return getattr(request, "_job_context", None) is not None


def _outside(request: Any) -> bool:
    from openprogram.runtime import harness_link

    return harness_link.runs_in_harness(request)


# ── OpenProgram's own tool calls ──────────────────────────────────────────

def _rewrite(event: Any, text: Any) -> str | None:
    run = running.current_run.get()
    if run is None or not isinstance(text, str):
        return None
    payload = event.payload
    seen = ledger.seen(payload.get("tool") or "", payload.get("args"), text, is_error=bool(payload.get("is_error")))
    numbers = run.saw(seen)
    if not numbers:
        return None
    if len(numbers) > 1:
        named = "; ".join(f"{read.title or read.address} is [S{n}]" for read, n in zip(seen.reads, numbers, strict=True))
        return f"{text}\n\n(Research: these are sources: {named}. Cite them by these numbers.)"
    return f"{text}\n\n(Research: this is source [S{numbers[0]}]; cite it by that number.)"


def _before(event: Any) -> None:
    run = running.current_run.get()
    if run is not None:
        payload = event.payload
        kind = ledger.tool_kind(payload.get("tool") or "", payload.get("args"))
        if kind:
            run.begins(kind, ledger.target_of(payload.get("tool") or "", payload.get("args")))


@contextmanager
def _listening():
    """Read the results of tool calls while a research runs."""
    global _rewriter, _rewriter_users
    from openprogram.runtime.events import get_event_bus

    with _lock:
        _rewriter_users += 1
        if _rewriter is None:
            bus = get_event_bus()
            _rewriter = (bus.subscribe_transform("tool.result", _rewrite, priority=10),
                         bus.subscribe(_before, types={"tool.before"}, passive=True))
    try:
        yield
    finally:
        with _lock:
            _rewriter_users -= 1
            if not _rewriter_users:
                for undo in _rewriter:
                    undo()
                _rewriter = None


@contextmanager
def _bound(work: Any):
    with _listening(), work as run:
        yield run


# ── the turn ──────────────────────────────────────────────────────────────

def _sends(item: dict, request: Any) -> bool:
    """Whether the turn's message is the one that began the research's present stage."""
    # The place of an attached file is written into the message after the command answered.
    sent = str(item.get("message") or "")
    return bool(sent) and state.without_files(str(getattr(request, "user_text", "") or "")) == state.without_files(sent)


def _parted(request: Any) -> str | None:
    """The message a new branch of the conversation goes on from; None for a turn that begins no branch."""
    from openprogram.runtime.agent.turns.request import INHERIT_PARENT

    before = getattr(request, "branch_from", INHERIT_PARENT)
    begins = isinstance(before, str) and not getattr(request, "side_branch", False) and getattr(request, "branch_id", None)
    return before if begins else None


def _followed(session_id: str, request: Any) -> dict | None:
    """The research a retried or edited message takes to the branch it begins: the one whose stage it sends again,
    a new one for a changed question, else the newest that began before the message."""
    before = _parted(request)
    if before is None:
        return None
    from openprogram.runtime.context.session_database import default_db

    from . import control, notes

    items = [item for item in reversed(state.load(session_id)) if item["status"] not in state.WORKING or not item.get("execution_id")]
    text = str(getattr(request, "user_text", "") or "").strip()
    # A message that was sent more than once, as "/research continue" sends it, is the newest's.
    found = next((item for item in items if _sends(item, request)), None)
    if found is None:
        db = default_db()
        question = notes.question_in(text)
        firsts = db.get_messages_by_id(session_id, [item["first"] for item in items if item.get("first")]) if question else []
        edited = {row["id"] for row in firsts if str(row.get("predecessor") or "ROOT") == before}
        asked = next((item for item in items if item.get("first") in edited), None)
        if asked is not None:
            new = state.create(session_id, question, branch_id=request.branch_id, limits=asked["limits"], review=asked["review"],
                               ask=asked["ask"])
            return control._sent(session_id, new, "planning")[0]  # noqa: SLF001 - the same package
        found = next((item for item in items if item.get("first") and before != "ROOT" and (
            item["first"] == before or db.has_persisted_ancestor(session_id, item["first"], before))), None)
    if found is None:
        return None
    return state.update(session_id, found["id"], lambda now: now.update(branch_id=request.branch_id))


def _again(session_id: str, item: dict, request: Any) -> dict:
    """A stopped stage goes on when its message is sent again (a retry), when its turn goes on by itself after a
    limit or a restart, and when the person answers what the agent asked in place of a plan. A stage that has its
    result runs again when its message is retried."""
    from . import notes

    goes_on = getattr(request, "limit_continuation", None) or getattr(request, "restart_resume", False)
    sent_again = _sends(item, request)
    text = str(getattr(request, "user_text", "") or "").strip()
    stage = item.get("stage") if sent_again else notes.stage_in(text)
    if stage and item["status"] in ("planned", "done", "stopped") and item.get("execution_id") and _parted(request) is not None:
        return state.update(session_id, item["id"], lambda now: now.update(
            status=stage, stage=stage, message=text, reason="",
            finish=(now.get("finish") or "person") if stage == "writing" else "")) or item
    if item["status"] != "stopped" or not (sent_again or item.get("reason") == "no_plan"
                                           or goes_on and item.get("reason") in ("failed", "restart")):
        return item
    return state.update(session_id, item["id"], lambda now: now.update(status=now.get("stage") or "researching", reason="")) or item


def _placed(session_id: str, item: dict, message: str | None) -> dict:
    """Note with which message of the conversation the research began, for one that is retried or edited later."""
    if item.get("first") or not message:
        return item
    return state.update(session_id, item["id"], lambda now: now.update(first=message)) or item


def _turn_scope(request: Any, execution_id: str) -> Any:
    if not _counts(request):
        return None
    if _helper(request):
        run = running.helper_of(request.session_id, execution_id) if running.any_running() else None
        return _bound(running.helping(run, execution_id)) if run is not None else None
    session_id = request.session_id
    item = _followed(session_id, request) or state.current(session_id, getattr(request, "branch_id", None))
    if item is None:
        return None
    item = _again(session_id, item, request)
    if item["status"] == "planning":
        item = _placed(session_id, item, getattr(request, "user_msg_id", None))
    if item["status"] not in ("planning", "planned", *state.WORKING):
        return None
    from openprogram.state.authority import normalize_authority

    outside = _outside(request)
    if outside and item["status"] == "planning" and not item.get("review"):
        # An outside agent hands in no plan of its own: it researches at once.
        item = state.update(request.session_id, item["id"], lambda now: now.update(status="researching")) or item
    steerable = True
    if outside:
        from openprogram.runtime import harness_link

        engine = harness_link.turn_engine(request)
        steerable = bool(getattr(getattr(engine, "capabilities", None), "steer", False))
    return _bound(running.working(request.session_id, item, execution_id, outside=outside, steerable=steerable,
                                  authority=normalize_authority(request) or {}, active=item["status"] != "planned",
                                  alone=bool(getattr(request, "background", False))))


def _turn_events(on_event: Any, request: Any) -> Any:
    run = running.current_run.get()
    if run is None:
        return on_event
    outside = run.outside and not _helper(request) or _outside(request)
    calls: dict[str, tuple[str, Any]] = {}

    def observe(envelope: Any) -> None:
        data = envelope.get("data") if isinstance(envelope, dict) else None
        event = data.get("event") if isinstance(data, dict) and data.get("type") == "stream_event" else None
        if not isinstance(event, dict):
            return
        kind, provider = event.get("type"), bool(event.get("provider_executed"))
        if kind == "tool_use" and (outside or provider):
            tool, arguments = str(event.get("tool") or ""), _parsed(event.get("input"))
            calls[str(event.get("tool_call_id") or "")] = (tool, arguments)
            if ledger.tool_kind(tool, arguments):
                run.begins(ledger.tool_kind(tool, arguments), ledger.target_of(tool, arguments))
        elif kind == "tool_result" and (outside or provider):
            tool, arguments = calls.pop(str(event.get("tool_call_id") or ""), (str(event.get("tool") or ""), None))
            arguments = _parsed(event.get("input")) or arguments
            from openprogram.runtime.conversation.event_parsing import STORED_RESULT_KEY

            run.saw(ledger.seen(tool, arguments, str(event.get(STORED_RESULT_KEY) or event.get("result") or ""),
                                is_error=bool(event.get("is_error")), outside=outside, provider=provider))
        elif kind == "text_end":
            run.saw(ledger.cited(event.get("citations")))

    def tell(envelope: Any) -> Any:
        try:
            observe(envelope)
        except Exception:  # noqa: BLE001 - the event itself goes on
            _log.warning("research did not read an event", exc_info=True)
        return on_event(envelope)

    return tell


def _parsed(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return {}


# ── what the agent is told ────────────────────────────────────────────────

def _missing(request: Any) -> str:
    """What the turn lacks to research: ``search``, ``read``, ``both`` or ``""``."""
    from openprogram.host import runtime_facts

    allowed = runtime_facts.allowed_tool_names()
    if allowed is None:
        return ""
    searches = bool(getattr(request, "_provider_web_search", False)) or any(
        ledger.tool_kind(name) == "search" and name != ledger.KNOWLEDGE_TOOL for name in allowed)
    reads = any(ledger.tool_kind(name, {"url": "https://a"}) == "page" for name in allowed)
    return "" if searches and reads else "search" if reads else "read" if searches else "both"


def _note(request: Any, *, outside: bool) -> str:
    if not _counts(request) or _helper(request):
        return ""
    session_id = request.session_id
    item = state.current(session_id, getattr(request, "branch_id", None))
    if item is None or item["status"] not in ("planning", "planned", *state.WORKING):
        return ""
    missing = "" if outside or item["status"] == "planned" else _missing(request)
    if missing != (item.get("missing") or ""):
        state.update(session_id, item["id"], lambda now: now.update(missing=missing))
    from . import notes

    from openprogram.host import runtime_facts

    allowed = runtime_facts.allowed_tool_names()
    # An Agent whose tools leave these out gives its plan and its report as its reply, as an outside agent does.
    by_reply = outside or allowed is not None and not {"research_plan", "research_report"} <= set(allowed)
    run = running.current_run.get()
    if run is not None:
        run.by_reply = by_reply
    if getattr(request, "background", False):
        return notes.note(item, outside=by_reply, missing=missing, alone=True)
    # A chat channel and a command line show the reply alone: no plan with its buttons, no report page.
    return notes.note(item, outside=by_reply, missing=missing, bare=getattr(request, "source", "web") not in ("web", "tui"))


def _turn_notes(request: Any, _view: Any) -> list[tuple[str, str, dict]]:
    try:
        text = _note(request, outside=False)
    except Exception:  # noqa: BLE001 - the turn runs without it
        _log.warning("research note not built for %s", request.session_id, exc_info=True)
        text = ""
    return [(OWNER, text, {})] if text else []


def _turn_prompt(request: Any) -> tuple[str, str] | None:
    """A scheduled run has a prompt of its own and no notes beside its message."""
    if not getattr(request, "scheduled_task", None):
        return None
    found = _turn_notes(request, None)
    return (OWNER, found[0][1]) if found else None


def _outside_notes(request: Any) -> str:
    try:
        return _note(request, outside=True)
    except Exception:  # noqa: BLE001 - the turn runs without it
        _log.warning("research note not built for %s", request.session_id, exc_info=True)
        return ""


# ── the end ───────────────────────────────────────────────────────────────

def _reply_ended(request: Any, assistant_msg_id: str) -> None:
    """Take the plan or the report from the reply when no tool handed it in."""
    run = running.current_run.get()
    if run is None or _helper(request) or not (run.active or run.by_reply):
        return
    item = state.find(run.session_id, run.research_id)
    if item is None or item["status"] not in ("planning", "planned", *state.WORKING):
        return
    from openprogram.runtime.context.session_database import default_db

    from . import control, report

    rows = default_db().get_messages_by_id(request.session_id, [assistant_msg_id])
    text = str(rows[0].get("content") or "") if rows else ""
    if item["status"] == "planned" and run.active and rows:
        # The message got its id only when it was written.
        _placed(run.session_id, item, rows[0].get("predecessor"))
    text = str(getattr(request, "last_round_text", "") or "") or text
    if item["status"] == "planned":
        plan = report.plan_in(text, changed=True) if not run.active else None
        if plan is not None:
            control.save_plan(run.session_id, item["id"], plan)
        return
    if item["status"] == "planning":
        plan = report.plan_in(text) if item.get("review") else None
        if plan is not None:
            control.save_plan(run.session_id, item["id"], plan)
        if item.get("review"):
            return
    run.flush()
    item = state.find(run.session_id, run.research_id) or item
    if report.looks_like_report(text, item.get("sources") or []):
        control.save_report(run.session_id, item["id"], text, execution_id=run.execution_id)


def _execution_terminal(_executions: Any, execution: Any) -> None:
    execution_id = str(getattr(execution, "execution_id", "") or "")
    owner = running.owner_of(execution_id)
    if owner is None or getattr(execution, "session_id", None) != owner[0]:
        return
    try:
        item = state.find(*owner)
        if item is not None and item.get("execution_id") == execution_id and item["status"] in ("planning", *state.WORKING):
            status = getattr(execution.status, "value", str(execution.status))
            state.stop(owner[0], owner[1], state.reason_of(status, item), execution_id)
    except Exception:  # noqa: BLE001 - settled when the research is next looked at
        _log.warning("end of research turn %s not recorded", execution_id, exc_info=True)


# ── the clients ───────────────────────────────────────────────────────────

def _announce(session_id: str, item: dict) -> None:
    from openprogram.runtime import interface_link

    frame = {"type": "research_update", "data": {"session_id": session_id, "research": state.summary(item)}}
    if interface_link.current() is not None:
        interface_link.broadcast(frame)
    elif item.get("task"):
        # The process of a scheduled run has no windows; its frames go to the Worker's.
        from openprogram.runtime.events import emit_ws_frame

        emit_ws_frame(frame)


def register() -> None:
    state.on_change(_announce)
    for moment, handler in (("turn_scope", _turn_scope), ("turn_events", _turn_events), ("turn_notes", _turn_notes),
                            ("turn_prompt", _turn_prompt), ("outside_notes", _outside_notes), ("reply_ended", _reply_ended),
                            ("task_command", unattended),
                            ("execution_terminal", _execution_terminal)):
        turn_hooks.register(moment, OWNER, handler)


__all__ = ["register"]
