"""``code``: Python that drives the call's target, in the isolated GUI interpreter.

The interpreter is ``sandbox/runner.py``: a sandboxed child without
files, network or processes, stopped between calls. It reaches the host only
through ``sandbox/broker.py``, which records every primitive as an effect
of the running execution.

``cu`` is the call's target and nothing else: each call registers one broker
resource, for its own provider, and defines ``cu`` over it, so
``await cu.click(element=3)`` is the action call of the same name on the
target the call names. A step may leave out the subject the call names (the
application, the tab) and may not name another. Code is approved exactly as
an action call with that target and subject is, and every step takes its own
locks. ``cu.use(...)`` binds another target for the rest of the call when an
action call to it would run now without asking (its approval is held), so one
call can move data between two applications; code never asks the user.

One interpreter lives for one agent of a conversation, across its turns, so
variables carry from call to call and turn to turn, whatever their targets,
until the conversation goes away or the interpreter is idle for six hours.
"""
from __future__ import annotations

from dataclasses import replace
import json
import logging
import math
from pathlib import Path
import threading
import time
from typing import Any, Callable

from openprogram.runtime.agent.tool_execution import ToolReturn
from openprogram.runtime.permissions import site_rules
from openprogram.runtime.permissions.site_rules import Gate

from .. import errors, site_access, trace
from ..actions import vocabulary
from ..contract import Approval, Call, Provider, refused
from ..routing.dispatch import run_steps

MAX_TIMEOUT = 120

_log = logging.getLogger(__name__)

_GUIDE = (Path(__file__).parent.parent / "guides" / "code.md").read_text(encoding="utf-8")

_PRELUDE = """
class _Cu:
    # The call's target: its actions as methods. dir() lists them and help() shows one.

    def __init__(self, handle, target, docs, names, own, others):
        self._handle, self._target, self._docs = handle, target, docs
        self._names, self._own, self._others = set(names), set(own), dict(others)

    def __dir__(self):
        return sorted([*self._docs, "use"])

    async def use(self, type="", app="", title="", tab="", device="", display=""):
        # Another target for the rest of this call, when it is already approved: its own cu.
        arguments = {"type": type, "app": app, "title": title, "tab": tab, "device": device, "display": display}
        value = (await ui.call(self._handle, "use", {k: v for k, v in arguments.items() if v}))["value"]
        return _Cu(*value["json_data"]["binding"])

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._own:
            raise AttributeError(f"cu is already this call's target, {self._target}: write cu.<action>(...), "
                                 f"not cu.{name}.<action>(...).")
        if name in self._others:
            calls = " or ".join(f'cu.use({target})' for target in self._others[name])
            raise AttributeError(f"cu is this call's target, {self._target}. Bind {name} with {calls}, which "
                                 f"returns its own cu.")
        if name not in self._names:
            raise AttributeError(f"UNKNOWN_ACTION: {self._target} has no action {name!r}. "
                                 f"Actions: {', '.join(sorted(self._docs))}.")
        handle = self._handle

        async def call(*values, **arguments):
            if values:
                if "_positional" in arguments:
                    raise TypeError(f"{name}() got multiple values for '_positional'")
                arguments = {**arguments, "_positional": list(values)}
            return (await ui.call(handle, name, arguments))["value"]
        call.__name__ = name
        call.__doc__ = self._docs.get(name)
        return call


cu = _Cu(*{binding})
"""

_lock = threading.Lock()
# slot -> (run identity, broker, runner, the execution using it now or None, when it was last used)
_runners: dict[str, tuple[tuple, Any, Any, str | None, float]] = {}
# An interpreter unused this long is stopped.
IDLE_SECONDS = 6 * 3600


class CodeError(RuntimeError):
    pass


def available() -> bool:
    """Whether code can run here: the isolated interpreter needs the macOS sandbox."""
    import sys
    from openprogram.host import sandbox
    return sys.platform == "darwin" and not sandbox.unavailable_reason()


def guide() -> str:
    """The code guide."""
    return _GUIDE


def _identity() -> tuple[str, str, int, str]:
    from openprogram.runtime.execution.run_control import get_current_execution_id
    from openprogram.runtime.agent.scopes.state import current_tool_call_id
    from openprogram.runtime.execution.control.shared import default_control_service

    execution_id = get_current_execution_id()
    invocation = current_tool_call_id()
    execution = default_control_service().executions.get_execution(execution_id) if execution_id else None
    if execution is None or not invocation:
        raise CodeError("code runs only inside a conversation turn")
    return execution_id, execution.current_attempt_id, execution.owner_lease.get("generation"), invocation


def _runner(session: str, operator: str):
    """This agent's interpreter, started on first use and kept across its runs.

    Each agent of a conversation (the conversation's own turns, and every
    agent it starts) has its own: one agent's code never replaces another's
    interpreter, whose variables and running operations would be lost with
    it. The conversation's turns share one agent, so variables carry from one
    turn to the next, as in a notebook; a later run takes the interpreter over
    between calls (``bind_execution``). A run that finds it busy with another
    run of the same agent gets one of its own for that run.
    """
    from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.broker import (GuiBroker,
        SubprocessGuiSteps)
    from openprogram.runtime.execution.worker_calls import in_function_subprocess
    from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.runner import GuiPythonRunner
    from openprogram.runtime.execution.control.shared import default_control_service

    execution_id, attempt_id, generation, invocation = _identity()
    key = (execution_id, attempt_id, generation)
    effects = SubprocessGuiSteps() if in_function_subprocess() else default_control_service().effects
    _reap()
    with _lock:
        slot = operator or session
        held = _runners.get(slot)
        if held and not held[2]._closed and held[0] != key and held[3] is not None:
            # Another run of this agent is using it right now.
            slot = run_slot(session, execution_id)
            held = _runners.get(slot)
        if held and not held[2]._closed:
            if held[0] == key:
                held[1].bind_invocation(invocation)
            else:
                held[1].bind_execution(effects=effects, execution_id=execution_id, attempt_id=attempt_id,
                                       generation=generation, invocation_id=invocation)
            _runners[slot] = (key, held[1], held[2], execution_id, time.monotonic())
            return held[1], held[2], slot
        if held:
            held[2].close()
        broker = GuiBroker(effects=effects, execution_id=execution_id,
                           attempt_id=attempt_id, generation=generation, invocation_id=invocation)
        runner = GuiPythonRunner(broker=broker)
        runner.__enter__()
        _runners[slot] = (key, broker, runner, execution_id, time.monotonic())
        return broker, runner, slot


def _done(slot: str) -> None:
    """The call using this slot's interpreter ended: another run of the agent may take it over."""
    with _lock:
        held = _runners.get(slot)
        if held:
            _runners[slot] = (*held[:3], None, time.monotonic())


def _reap() -> None:
    """Stop the interpreters nobody has used for ``IDLE_SECONDS``; their variables go with them."""
    now = time.monotonic()
    with _lock:
        idle = [slot for slot, held in _runners.items() if held[3] is None and now - held[4] > IDLE_SECONDS]
    for slot in idle:
        close(slot)


def close(slot: str) -> None:
    """Stop the interpreter ``_runner`` returned this slot for."""
    with _lock:
        held = _runners.pop(slot, None)
    if held:
        held[2].close()


def run_slot(session: str, execution: str) -> str:
    """The slot of the interpreter of a run that is an agent of its own (a job), whose operator key it is too."""
    return f"{session}\n{execution}"


def close_conversation(session: str) -> None:
    """Stop every interpreter of a conversation that is going away."""
    with _lock:
        slots = [slot for slot in _runners if slot.split("\n", 1)[0] == session]
    for slot in slots:
        close(slot)


def _split(surface: vocabulary.Surface, subject: dict, step: dict) -> tuple[dict, dict]:
    """A step's own arguments, and the subject it acts on: the call's, with what the step itself names.

    A step may leave out what the call names, or repeat it, but not name
    another: the call was approved for its own subject only.
    """
    shared = surface.table.shared
    own = {key: step[key] for key in step if key in shared}
    for key, value in own.items():
        if key in subject and str(value).strip().lower() != str(subject[key]).strip().lower():
            raise errors.BadArgument(f"this code call operates {key}={subject[key]!r}; a step cannot name "
                                     f"{key}={value!r}. Work on it takes a call of its own.")
    return {key: value for key, value in step.items() if key not in shared}, {**subject, **own}


def _step_of(surface: vocabulary.Surface, method: str, arguments: dict, subject: dict) -> tuple[str, dict, dict]:
    """Resolve positional arguments, check the step, and split its arguments from the call's subject."""
    resolved = vocabulary.resolve_positional(surface, method, arguments)
    action, step = vocabulary.check_step(surface, method, resolved)
    step, step_subject = _split(surface, subject, step)
    return action, step, step_subject


def _short_line(text: str, limit: int = 120) -> str:
    line = next((part.strip() for part in (text or "").splitlines() if part.strip()), "")
    return line if len(line) <= limit else line[:limit - 1] + "…"


class _StepTracker:
    """Thread-safe record of steps attempted during one code call."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[dict[str, str]] = []
        # Why the rest of the call's steps is not sent (``routing.dispatch.set_hold``); code that catches the
        # first refusal gets the same one again.
        self.held: ToolReturn | None = None

    def record(self, action: str, status: str, detail: str = "") -> dict[str, str]:
        entry = {"action": action, "status": status, "detail": detail}
        with self._lock:
            self._entries.append(entry)
        return entry

    def finish(self, entry: dict[str, str], status: str, detail: str = "") -> None:
        with self._lock:
            entry["status"] = status
            entry["detail"] = detail

    def snapshot(self) -> list[dict[str, str]]:
        with self._lock:
            return [dict(item) for item in self._entries]


def _adapter(provider: Provider, surface: vocabulary.Surface, method: str, subject: dict, session: str,
             operator: str, active_trace: trace.Trace | None = None,
             tracker: _StepTracker | None = None, sites: Gate | None = None) -> Callable:
    """One method of ``cu``: the action call of the same name, as one step with its own locks."""
    def run(arguments: dict, observation, context) -> ToolReturn:
        active = active_trace if active_trace is not None else trace.current()
        with trace.using(active):
            try:
                action, step, step_subject = _step_of(surface, method, arguments, subject)
            except errors.CallError as exc:
                if active is not None:
                    active.note_step(method)
                    active.fail_error(exc)
                if tracker is not None:
                    tracker.record(method, "failed", _short_line(exc.text()))
                return refused(exc)
            if action == "get_state" and "tree" in provider.capabilities:
                # Code parses what it reads, so a read is the whole tree, not the change since the last one.
                step.setdefault("full", True)
                step.setdefault("include", "tree")
            call = Call(conversation=session, agent=operator, deadline=context.deadline, check_cancelled=context.check,
                        images=False, sites=sites)
            before = active.step_count if active is not None else 0
            entry = tracker.record(action, "running") if tracker is not None else None
            try:
                if tracker is not None and tracker.held is not None and action not in vocabulary.READS:
                    result = tracker.held
                else:
                    result = run_steps(provider, step_subject, [(action, step)], call)
                if isinstance(result.json_data, dict) and result.json_data.get("held"):
                    result = replace(result, is_error=True)
                    if tracker is not None:
                        tracker.held = result
            except BaseException as exc:
                if entry is not None:
                    status = ("failed" if action in vocabulary.READS or getattr(exc, "action_dispatched", None) is False
                              else "unknown")
                    tracker.finish(entry, status, _short_line(str(exc)))
                raise
            text = result.text
            if result.is_error and not (text or "").strip():
                text = f"Error: {action} failed"
            if active is not None:
                if active.step_count == before:
                    active.note_step(action)
                    if result.is_error:
                        active.observe_result(result)
                if not result.is_error:
                    active.step_succeeded()
            if entry is not None:
                if not result.is_error:
                    if action not in vocabulary.READS and time.monotonic() >= context.deadline:
                        tracker.finish(entry, "unknown")
                    else:
                        tracker.finish(entry, "done")
                elif "OUTCOME_UNKNOWN" in text:
                    tracker.finish(entry, "unknown", _short_line(text))
                else:
                    tracker.finish(entry, "failed", _short_line(text))
            # Code reads text and data; screenshots come back to a model through action calls.
            return ToolReturn(text=text, json_data=result.json_data, is_error=result.is_error)
    return run


def _no_scripts() -> bool:
    """Whether page scripts stay out of this turn, by the permission decision's own rule: a turn nobody
    attends, or one that works from text the owner did not write."""
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.permissions import identity
    request = get_turn_request()
    return request is not None and (identity.unattended(request) or identity.outside_text(request))


# How a step of code is judged in Bypass: (action, its subject, its arguments) -> the decision's outcome.
Judge = Callable[[str, dict, dict], str]


def _computer_use_tool():
    """The registered ``computer_use`` tool, which the permission decision reads."""
    from openprogram.programs._host import runtime as registry
    return registry.get("computer_use")


def _unrestricted(tool_args: dict) -> bool:
    """Whether this turn is Bypass and the call may run: no grant to stay inside, whatever rule matched.

    ``tool_args`` is the whole call (device, type, app, args, code), as the permission decision reads it.
    """
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.permissions.policy import permission_decision
    request, tool = get_turn_request(), _computer_use_tool()
    return (request is not None and tool is not None and request.permission_mode == "bypass"
            and permission_decision(tool, request, tool_args).outcome == "allow")


def _as_action_calls(provider: Provider) -> Judge:
    """The decision each step of an unrestricted call gets as an action call of its own, so the owner's deny
    and ask rules still hold for the subject a step names. Read on the call's thread."""
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.permissions.policy import permission_decision
    request, tool = get_turn_request(), _computer_use_tool()

    def judge(action: str, step_subject: dict, step: dict) -> str:
        if request is None or tool is None:
            return "deny"
        return permission_decision(tool, request, {**provider.addressed(), "action": action,
                                                   "args": {**step_subject, **step}}).outcome
    return judge


def _validator(provider: Provider, surface: vocabulary.Surface, subject: dict, granted: Approval | None,
               no_scripts: bool = False, judge: Judge | None = None,
               rule_judge: Judge | None = None) -> Callable:
    """Keep code inside what its call was granted.

    ``granted`` is what the call itself was approved for. A step that would
    ask the user something else (another application, an upload that is
    approved alone) is refused: code cannot wait for an answer. The step is
    judged in our names, after the names of other tools are rewritten. In
    Bypass (``judge``) there is no grant to stay inside, and a step runs
    exactly when the same step as an action call would be allowed. When a
    window step asks nothing (``shown`` is None) while keeping a rule key
    (such as ``computer_use.allow_any_app``), it is still checked against the
    owner's deny and ask rules via ``_as_action_calls``.
    """
    from openprogram.runtime.permissions import refusal

    def validate(method: str, arguments: dict, observation) -> None:
        try:
            action, step, step_subject = _step_of(surface, method, arguments, subject)
        except errors.CallError:
            # Nothing runs: the adapter answers with what is wrong.
            return
        if judge is not None:
            if judge(action, step_subject, step) != "allow":
                raise refusal.code_scope(action, f"{action} is not allowed here as an action call; the owner's "
                                                 "rules refuse it or ask about it")
        else:
            needed = provider.approval(step_subject, [(action, step)])
            if needed is not None and needed.shown:
                held = granted.rule if granted is not None and granted.shown else None
                if needed.rule is None:
                    raise refusal.code_scope(action, f"{action} needs its own approval; call it as an action")
                if held is None:
                    raise refusal.code_scope(action, f"this code call was not approved for {needed.rule}; name it "
                                                     "in the call's args, or call it as an action")
                if needed.rule != held:
                    raise refusal.code_scope(action, f"this code call is approved for {held}; "
                                                     f"{action} asks for {needed.rule}")
            elif needed is not None and needed.rule and provider.family == "window":
                check_rule = rule_judge if rule_judge is not None else _as_action_calls(provider)
                if check_rule(action, step_subject, step) != "allow":
                    raise refusal.code_scope(action, f"{action} is not allowed here as an action call; the owner's "
                                                     "rules refuse it or ask about it")
        if no_scripts and provider.runs_page_script([(action, step)]):
            raise refusal.page_script(action)
    return validate


def _reads(surface: vocabulary.Surface, subject: dict) -> Callable[[str, dict], bool]:
    """Which methods only read, so a failed one applied nothing."""
    def reads(method: str, arguments: dict) -> bool:
        try:
            action, _, _ = _step_of(surface, method, arguments, subject)
        except errors.CallError:
            return vocabulary.canonical(surface.family, method)[0] in vocabulary.READS
        return action in vocabulary.READS
    return reads


def _docs(surface: vocabulary.Surface, guide_text: str) -> dict[str, str]:
    """Each action's line of the family guide, else its signature, as the docstring of its ``cu`` method."""
    import re
    fragments = [part.strip() for line in guide_text.splitlines() if line.startswith("- ")
                 for part in re.split(r";\s+|\.\s+(?=[a-z_]+[(:;]|[a-z_]+$)", line[2:])]
    docs = {}
    for action in surface.actions():
        docs[action] = next((fragment for fragment in fragments
                             if re.match(rf"{re.escape(action)}(\(|:|$|\s)", fragment)), surface.signature(action))
    return docs


# Other names a model writes after ``cu.`` for a type.
_ALIASES = {"window": ("app",), "browser": ("built_in_browser",)}


def _others(provider: Provider, session: str) -> dict[str, list[str]]:
    """Names a model might write after ``cu.`` for another type, each with how a call names the targets of that
    type listed now: ``screen`` may be ``device="lab", type="screen"`` only, never this computer's screen when
    that is not listed."""
    from ..routing import registry
    own = {provider.family, *_ALIASES.get(provider.family, ())}
    found: dict[str, list[str]] = {}
    for other in registry.providers(session).values():
        if other.family in own:
            # Another browser of the same type is named by its app: cu.chrome on OpenProgram's own browser.
            if other.target != provider.target and other.app and other.app not in own:
                found.setdefault(other.app, []).append(other.address())
            continue
        for name in (other.family, *_ALIASES.get(other.family, ())):
            found.setdefault(name, []).append(other.address())
    return {name: sorted(targets) for name, targets in sorted(found.items())}


def _binding(broker, provider: Provider, subject: dict, session: str, operator: str, *, no_scripts: bool,
             judge: Judge | None, opener: Callable | None, active_trace: trace.Trace | None = None,
             tracker: _StepTracker | None = None, rule_judge: Judge | None = None,
             sites: Gate | None = None) -> list:
    """Register ``provider`` with the broker for one call; what the interpreter builds a ``cu`` from."""
    from ..type_guides import _family_text
    surface = provider.surface()
    granted = provider.approval(subject, provider.opening(subject))
    names = [*surface.actions(), *vocabulary.carried(provider.family)]
    methods = {name: _adapter(provider, surface, name, subject, session, operator, active_trace=active_trace,
                              tracker=tracker, sites=sites)
               for name in names}
    reads = _reads(surface, subject)
    if opener is not None:
        methods["use"] = opener
    handle = broker.register(target=provider.target, methods=methods,
                             validate=_validator(provider, surface, subject, granted, no_scripts, judge,
                                                 rule_judge=rule_judge),
                             reads=lambda method, arguments: method == "use" or reads(method, arguments))
    own = sorted({provider.family, *_ALIASES.get(provider.family, ())})
    return [handle, provider.address(), _docs(surface, _family_text(provider.family)), names, own,
            _others(provider, session)]


def _allowed_now(provider: Provider, named: dict, subject: dict | None = None) -> bool:
    """Whether an action call to this target would run now without asking: its approval is held, or the turn
    is Bypass and the owner's rules allow it, and required OS system access is granted. Code cannot wait."""
    from openprogram.host.system_access import missing_access_error
    from openprogram.runtime.agent.turns.request import get_turn_request
    from openprogram.runtime.permissions.policy import permission_decision
    from .. import tool as tool_mod

    request, tool = get_turn_request(), _computer_use_tool()
    if request is None or tool is None:
        return False
    candidate: dict[str, Any] = {**provider.addressed()}
    subj = subject or {}
    if provider.family == "window":
        app = str(named.get("app") or subj.get("app") or "").strip()
        if not app:
            return False
        from ..providers.window import provider as window_provider
        if window_provider._is_refused_app(app):
            return False
        candidate["app"] = app
        title = str(named.get("title") or subj.get("window") or subj.get("window_id") or "").strip()
        if title:
            candidate["title"] = title
    elif provider.family == "screen":
        display = str(named.get("display") or subj.get("display") or "").strip()
        if display:
            candidate["display"] = display
    elif provider.family == "browser":
        title = str(named.get("title") or "").strip()
        tab = str(named.get("tab") or subj.get("tab") or "").strip()
        if title:
            candidate["title"] = title
        if tab:
            candidate["tab"] = tab
    found = tool_mod.facts(candidate)
    if found is None or not found.runs:
        return False
    if permission_decision(tool, request, candidate).outcome != "allow":
        return False
    if missing_access_error("computer_use", candidate) is not None:
        return False
    return True


def _check_cancelled() -> None:
    try:
        from openprogram.runtime.conversation.run_control import check_cancelled
    except ImportError:
        return
    check_cancelled()


def _parse_timeout(raw: Any) -> float:
    if raw is None:
        return 60.0
    if isinstance(raw, bool):
        raise errors.BadArgument("timeout must be a positive number of seconds.")
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        raise errors.BadArgument("timeout must be a positive number of seconds.") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise errors.BadArgument("timeout must be a positive number of seconds.")
    return seconds


def run(code: str, provider: Provider, subject: dict, session: str, *, timeout: float = 60, operator: str = "",
        tool_args: dict | None = None) -> ToolReturn:
    """Run ``code`` with ``cu`` bound to ``provider``, within ``subject``.

    ``cu.use(type=..., app=..., title=...)`` binds another target for the
    rest of the call, when an action call to it would run now without asking.
    """
    from contextlib import ExitStack
    from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.runner import GuiRunnerError
    from openprogram.host.sandbox import SandboxUnavailable
    from ..routing import registry

    timeout = min(_parse_timeout(timeout), float(MAX_TIMEOUT))
    operator = operator or session
    active_trace = trace.current()
    try:
        broker, runner, slot = _runner(session, operator)
    except (CodeError, SandboxUnavailable, PermissionError) as exc:
        if active_trace is not None:
            if isinstance(exc, PermissionError):
                active_trace.fail("permission", code="PERMISSION_MISSING", sent=False, explicit=False)
            else:
                active_trace.fail("code", sent=False, explicit=False)
        return ToolReturn(text=f"Error: code is unavailable here: {exc}", is_error=True)
    handles: list[str] = []
    stopped, result, unreported = None, None, 0
    # Read here, on the thread of the call: the broker checks each step on its own.
    no_scripts = _no_scripts()
    unrestricted = _unrestricted(tool_args or {**provider.addressed(), "args": subject, "code": code})
    judge = _as_action_calls(provider) if unrestricted else None
    # The owner's rules per website, read on this thread like the rest: each step checks the page it finds.
    from openprogram.runtime.agent.turns.request import get_turn_request
    build_gate = site_rules.gates("computer_use", session, get_turn_request())

    def gate(target: Provider, within: dict) -> Gate | None:
        if target.family != "browser":
            return None
        return build_gate(site_access.planned(target, within, [], True, session, operator))

    held = ExitStack()
    tracker = _StepTracker()

    def _same_subject(first: dict, second: dict) -> bool:
        left = {k: str(v).strip().lower() for k, v in first.items() if v not in (None, "")}
        right = {k: str(v).strip().lower() for k, v in second.items() if v not in (None, "")}
        return left == right

    def opener(arguments: dict, observation, context) -> ToolReturn:
        from .. import tool as tool_module
        named = {key: arguments.get(key) for key in ("device", "type", "app", "display", "title", "tab")}
        if not named.get("type") and any(named.get(key) for key in ("app", "display", "title", "tab")):
            named["type"] = provider.family
        try:
            other, other_subject = tool_module.code_target(named, session)
            if other.target == provider.target and _same_subject(other_subject, subject):
                raise errors.BadArgument("cu is already that target; cu.use names another one.")
            if not _allowed_now(other, named, other_subject):
                raise errors.PermissionMissing(
                    f"{other.address()} is not approved for this conversation yet, and code cannot ask: call it "
                    "once as an action call (computer_use(..., action=\"get_state\")), then use it here.")
            held.enter_context(registry.operating(other, Call(conversation=session, agent=operator,
                                                              check_cancelled=_check_cancelled)))
            other_action_judge = _as_action_calls(other)
            binding = _binding(broker, other, other_subject, session, operator, no_scripts=no_scripts,
                               judge=other_action_judge if unrestricted else None, opener=None,
                               active_trace=active_trace, tracker=tracker, rule_judge=other_action_judge,
                               sites=gate(other, other_subject))
        except errors.CallError as exc:
            if active_trace is not None:
                active_trace.fail_error(exc)
            return refused(exc)
        handles.append(binding[0])
        return ToolReturn(text=f"cu.use bound {other.address()}", json_data={"binding": binding})

    def _exec(src: str, limit: float, *, interrupt_on_limit: bool = False):
        import inspect
        params = inspect.signature(runner.execute).parameters
        has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        kwargs: dict[str, Any] = {"timeout": limit}
        if "check_cancelled" in params or has_var_kw:
            kwargs["check_cancelled"] = _check_cancelled
        if "interrupt_on_limit" in params or has_var_kw:
            kwargs["interrupt_on_limit"] = interrupt_on_limit
        return runner.execute(src, **kwargs)

    try:
        rule_judge = _as_action_calls(provider) if judge is None else None
        binding = _binding(broker, provider, subject, session, operator, no_scripts=no_scripts, judge=judge,
                           opener=opener, active_trace=active_trace, tracker=tracker, rule_judge=rule_judge,
                           sites=gate(provider, subject))
        handles.append(binding[0])
        prelude = _exec(_PRELUDE.replace("{binding}", repr(json.loads(json.dumps(binding)))), 10)
        if prelude.error:
            raise GuiRunnerError(prelude.error)
        result = _exec(code, timeout, interrupt_on_limit=True)
    except (GuiRunnerError, ValueError, PermissionError) as exc:
        close(slot)
        stopped = exc
    finally:
        for handle in handles:
            broker.revoke_resource(handle)
        held.close()
        # Steps this call leaves without a result are reported by the call itself.
        try:
            unreported = broker.settle()
        except Exception:
            _log.warning("could not settle the steps of a code call", exc_info=True)
        _done(slot)
    if stopped is not None:
        if active_trace is not None:
            if str(stopped) == "execution deadline exceeded":
                active_trace.fail("timeout", code="TIMEOUT", sent=bool(unreported))
            elif isinstance(stopped, PermissionError):
                active_trace.fail("permission", code="PERMISSION_MISSING", sent=bool(unreported))
            elif not active_trace.has_failure():
                active_trace.fail("code", sent=bool(unreported))
            elif unreported:
                active_trace.mark_sent()
        return ToolReturn(text=_stopped_text(stopped, timeout, unreported, tracker.snapshot()), is_error=True)
    if getattr(result, "stopped_reason", None):
        if active_trace is not None:
            if result.stopped_reason == "execution deadline exceeded":
                active_trace.fail("timeout", code="TIMEOUT", sent=bool(unreported))
            elif not active_trace.has_failure():
                active_trace.fail("code", sent=bool(unreported))
            elif unreported:
                active_trace.mark_sent()
        return ToolReturn(text=_soft_stopped_text(result, timeout, unreported, tracker.snapshot()), is_error=True)
    parts = []
    if result.stdout:
        parts.append(result.stdout.rstrip("\n"))
    if result.stderr:
        parts.append("stderr:\n" + result.stderr.rstrip("\n"))
    if result.truncated:
        parts.append("(printed text past 256 KB was dropped; print less)")
    if result.error:
        parts.append(f"Error: {result.error}")
        if active_trace is not None:
            if not active_trace.has_failure():
                active_trace.fail("code", sent=bool(unreported))
            elif unreported:
                active_trace.mark_sent()
    if unreported:
        parts.append(_UNREPORTED)
    return ToolReturn(text="\n".join(parts) or "Done (nothing printed).", is_error=result.error is not None)


_UNREPORTED = ("A step failed after it started, so it may or may not have been applied: read the current state "
               "before repeating it.")
_REASONS = {
    "execution deadline exceeded": "it ran longer than its {timeout:g} seconds (timeout takes up to 120)",
    "GUI operation limit exceeded": "it made more than 100 actions in one call",
    "output transport limit exceeded": "it printed more than 4 MB",
    "execution cancelled": "it was cancelled",
}


def _format_steps(entries: list[dict[str, str]], limit: int = 20) -> str:
    """Summarize up to ``limit`` steps attempted before a call stopped."""
    if not entries:
        return ""
    total = len(entries)
    if total > limit:
        shown = entries[-limit:]
        start = total - limit + 1
        header = f"Steps before stopping (last {limit} of {total}):"
    else:
        shown = entries
        start = 1
        header = f"Steps before stopping ({total}):"
    lines = [header]
    for index, item in enumerate(shown, start):
        status = item["status"]
        detail = item.get("detail", "")
        if status == "done":
            label = "done"
        elif status == "failed":
            label = f"failed ({detail})" if detail else "failed"
        elif status == "running":
            label = "outcome unknown (still running when stopped)"
        else:
            label = f"outcome unknown ({detail})" if detail else "outcome unknown"
        lines.append(f"{index}. {item['action']}: {label}")
    return "\n".join(lines)


def _stopped_text(exc: Exception, timeout: float, unreported: int,
                  steps: list[dict[str, str]] | None = None) -> str:
    """What the model reads when the interpreter had to stop: why, what is unknown, what is lost."""
    known = _REASONS.get(str(exc))
    reason = known.format(timeout=timeout) if known else str(exc)
    lines = [f"Error: the code was stopped: {reason}. The steps it had already made stay made."]
    if unreported:
        lines.append("The step that was running may or may not have been applied: read the current state before "
                     "repeating it.")
    lines.append("The interpreter starts again on the next code call, without the variables of this one.")
    text = " ".join(lines)
    progress = _format_steps(steps or [])
    if progress:
        text += "\n\n" + progress
    partial = getattr(exc, "stdout", "").strip()
    if partial:
        text += "\n\nOutput collected before stopping:\n" + partial
    return text


def _soft_stopped_text(result, timeout: float, unreported: int,
                       steps: list[dict[str, str]] | None = None) -> str:
    """What the model reads when a call hit its time or action limit and stopped cleanly, keeping variables."""
    known = _REASONS.get(result.stopped_reason)
    reason = known.format(timeout=timeout) if known else str(result.stopped_reason)
    lines = [f"Error: the code was stopped: {reason}. The steps it had already made stay made."]
    if unreported:
        lines.append("The step that was running may or may not have been applied: read the current state before "
                     "repeating it.")
    lines.append("The interpreter and its variables are kept for the next code call.")
    text = " ".join(lines)
    progress = _format_steps(steps or [])
    if progress:
        text += "\n\n" + progress
    if result.stdout and result.stdout.strip():
        text += "\n\nOutput collected before stopping:\n" + result.stdout.rstrip("\n")
    if result.stderr and result.stderr.strip():
        text += "\n\nstderr:\n" + result.stderr.rstrip("\n")
    if result.truncated:
        text += "\n(printed text past 256 KB was dropped; print less)"
    return text


__all__ = ["MAX_TIMEOUT", "close", "close_conversation", "guide", "run", "run_slot"]
