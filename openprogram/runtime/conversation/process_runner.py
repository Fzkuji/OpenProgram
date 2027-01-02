"""Run a turn's Agent method tools in an isolated subprocess.

A stop then always ends the tool, whatever it is doing: the process group can
be killed. This is conversation engine code: the child rebuilds the turn's
``TurnRequest``, surface context and session bindings before it runs the tool.

Why this exists: on the worker's own thread a tool ends only at the next
place that looks at the stop, and a tool in the middle of a long computation
or a vision call may not reach one for a long time.

Design:
  - Parent calls ``run_agent_method_in_subprocess(...)``.
  - The process is one that waits with the runtime loaded
    (``prepared_process``), or a new one. We spawn
    (mp.get_context("spawn")) and pass snapshotted ContextVars,
    registry/sandbox/usage state explicitly so Cocoa/libomp/libdispatch stay safe.
  - Child puts itself in its own process group (``os.setpgrp``) so
    ``os.killpg(pgid, SIGKILL)`` reaches every grandchild (e.g. a
    Playwright browser, an mcp server) the tool spawned.
  - Events the wrapper would normally emit (placeholder, result) are
    funneled through an ``mp.Queue`` and re-emitted on the parent
    side by a small drain thread, so the WS clients keep seeing the
    same envelopes as before.
  - Stop = the parent tells the child, which ends its call like any stopped
    run: the command it waits for is stopped and its records are closed. What
    has not ended after ``STOP_GRACE_SECONDS`` is killed with its process
    group, and the parent closes the records it left open.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import os
import pickle
import queue
import shutil
import tempfile
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Optional

from openprogram.runtime.conversation import prepared_process
from openprogram.runtime.conversation.surface_context import (
    page_cleanup_failure as _page_cleanup_failure,
)
from openprogram.runtime.conversation.process_question_bridge import _bridge_question_to_parent
from openprogram.runtime.conversation.process_webtab_bridge import _WEBTAB_DRAIN_STOP, _WEBTAB_FINALIZE_TIMEOUT_SECONDS, _bridge_webtab_to_parent, _cleanup_bridged_webtabs, _new_child_webtab_bridge

_log = logging.getLogger(__name__)


def _report_envelope_key(kind: str) -> str:
    """The key that marks a Program's report forwarded from a tool subprocess."""
    return f"__op_{kind}__"


def _forwarded_reports(envelope: Any) -> Any | None:
    """The ``tool_subprocess_reports`` handler whose report ``envelope`` carries, if any."""
    if not isinstance(envelope, dict) or not any(
            key.startswith("__op_") and value for key, value in envelope.items() if isinstance(key, str)):
        return None
    from openprogram.runtime.conversation import turn_hooks
    for reports in turn_hooks.handlers("tool_subprocess_reports"):
        if envelope.get(_report_envelope_key(reports.kind)):
            return reports
    return None


#: How long a stopped call has to end by itself before its process is killed.
#: Enough to stop the command it waits for, and short of the 3.5 s a closed
#: Windows console leaves a stop.
STOP_GRACE_SECONDS = 2.0
#: A stop wakes the wait (``run_control.wakeups``); this only catches an event
#: that was set without it.
_STOP_BACKSTOP_SECONDS = 0.5


@dataclass(eq=False)
class _Running:
    """The live process of one call, and the queue that tells it to stop."""

    process: Any
    stop_queue: Any
    #: It was ended from outside; it did not die on its own.
    killed: bool = False

    def tell_to_stop(self) -> bool:
        if not self.process.is_alive():
            return False
        try:
            self.stop_queue.put("stop", block=False)
            return True
        except (queue.Full, ValueError, OSError):
            # Full or closed: the process is then killed when its grace is over.
            _log.debug("stop not sent to process %s", self.process.pid, exc_info=True)
            return False

    def kill(self) -> bool:
        """SIGKILL the process group (``taskkill /T`` on Windows)."""
        if not self.process.is_alive():
            return False
        self.killed = True
        from openprogram.host._platform.processes import kill_process_tree

        if kill_process_tree(self.process.pid):
            return True
        # Not the leader of a group yet, or already gone.
        try:
            self.process.kill()
            return True
        except Exception:
            return False


# execution_id → the processes running for it, oldest first. Code that a turn
# runs can start several Programs at once; a stop of the turn is for them all.
_active: dict[str, list[_Running]] = {}
_active_lock = threading.Lock()


class _ExecutionProcesses:
    """All processes of one execution, as the owner registry holds them."""

    def __init__(self, execution_id: str) -> None:
        self.execution_id = execution_id

    def is_alive(self) -> bool:
        return is_subprocess_alive("", execution_id=self.execution_id)

    def put(self, _message: str, block: bool = False) -> None:
        request_graceful_stop("", execution_id=self.execution_id)

    def kill(self) -> None:
        kill_active_subprocess("", execution_id=self.execution_id)

# Agentic tools that run under a wall-clock budget their caller may raise
# with ``max_seconds``. No shipped tool takes one today.
_BOUNDED_AGENTIC_TOOLS: set[str] = set()
_DEFAULT_AGENTIC_TIMEOUT_SECONDS = 300.0
AGENTIC_TIMEOUT_ENV = "OPENPROGRAM_AGENTIC_TIMEOUT_S"
_STOP_GRACE_MIN_SECONDS = 30.0
_STOP_GRACE_MAX_SECONDS = 120.0
_PROGRESS_STEPS = 12
_PROGRESS_RECENT = 8


def _default_agentic_timeout_seconds() -> float:
    raw = os.environ.get(AGENTIC_TIMEOUT_ENV, "").strip()
    if not raw:
        return _DEFAULT_AGENTIC_TIMEOUT_SECONDS
    try:
        return float(raw)
    except ValueError:
        logging.getLogger(__name__).warning(
            "%s=%r is not a number of seconds; using %g",
            AGENTIC_TIMEOUT_ENV, raw, _DEFAULT_AGENTIC_TIMEOUT_SECONDS,
        )
        return _DEFAULT_AGENTIC_TIMEOUT_SECONDS


def agentic_subprocess_timeout_seconds(
    tool_name: str, kwargs: dict | None,
) -> float | None:
    """Resolve the time budget of a bounded agentic call.

    An explicit ``max_seconds`` argument wins. Otherwise
    ``OPENPROGRAM_AGENTIC_TIMEOUT_S`` sets the default, which is 300 seconds
    when unset. Zero or a negative value means no budget.
    """
    if tool_name not in _BOUNDED_AGENTIC_TOOLS:
        return None
    raw = (kwargs or {}).get("max_seconds")
    value = _default_agentic_timeout_seconds() if raw is None else float(raw)
    return value if value > 0 else None


def agentic_stop_grace_seconds(budget_seconds: float) -> float:
    """Time an agent gets after its budget to stop and return its history."""
    return max(
        _STOP_GRACE_MIN_SECONDS,
        min(_STOP_GRACE_MAX_SECONDS, 0.2 * float(budget_seconds)),
    )


@dataclass(frozen=True)
class AgenticLimits:
    """How long one agentic call may run, and the arguments that enforce it.

    ``kwargs`` carries the budget as ``max_seconds`` so the agent stops on
    its own and returns its partial history. ``timeout_seconds`` is the
    later point where the parent kills the process if it has not stopped.
    """

    kwargs: dict
    budget_seconds: float | None
    timeout_seconds: float | None


def agentic_subprocess_limits(
    tool_name: str, kwargs: dict | None,
) -> AgenticLimits:
    args = dict(kwargs or {})
    budget = agentic_subprocess_timeout_seconds(tool_name, args)
    if budget is None:
        return AgenticLimits(args, None, None)
    if args.get("max_seconds") is None:
        args["max_seconds"] = budget
    return AgenticLimits(
        args, budget, budget + agentic_stop_grace_seconds(budget),
    )


def _stream_progress_line(data: dict) -> str:
    op = data.get("op")
    if data.get("kind") == "tool_ref" and op in {"block_started", "block_finished"}:
        state = "started" if op == "block_started" else (
            data.get("status") or "finished"
        )
        return f"tool {data.get('tool_name') or '?'} {state}"
    if op == "attempt_started":
        model = data.get("model") or data.get("provider") or ""
        return f"model call started{f' ({model})' if model else ''}"
    if op == "attempt_finished":
        return f"model call {data.get('status') or 'finished'}"
    if op == "node_finished":
        return f"call {data.get('status') or 'finished'}"
    return ""


def _tree_steps(tree: Any, limit: int) -> list[str]:
    """Flatten the latest execution tree into short, ordered step lines."""
    lines: list[str] = []

    def walk(node: Any, depth: int) -> None:
        if not isinstance(node, dict):
            return
        if depth:
            line = f"{'  ' * (depth - 1)}{node.get('name') or 'node'}: {node.get('status') or '?'}"
            duration = node.get("duration_ms")
            if isinstance(duration, (int, float)):
                line += f" ({duration / 1000:.1f} s)"
            error = str(node.get("error") or "").strip()
            if error:
                line += f" - {error.splitlines()[0][:160]}"
            lines.append(line)
        if depth < 3:
            for child in node.get("children") or []:
                walk(child, depth + 1)

    walk(tree, 0)
    return lines[-limit:]


class _ChildProgress:
    """A bounded summary of what an agentic child reported while it ran.

    The parent keeps it so a call stopped at its deadline still says how far
    it got: the latest execution tree, the last stream events, and how long
    the child had been silent.
    """

    def __init__(self) -> None:
        self.started = time.monotonic()
        self._lock = threading.Lock()
        self._tree: Any = None
        self._recent: deque[str] = deque(maxlen=_PROGRESS_RECENT)
        self._events = 0
        self._last_event: float | None = None

    def record(self, env: Any) -> None:
        if not isinstance(env, dict):
            return
        now = time.monotonic()
        line = ""
        tree = None
        data = env.get("data") if isinstance(env.get("data"), dict) else {}
        if env.get("__op_webtab__"):
            command = data.get("command") if isinstance(data.get("command"), dict) else {}
            line = f"page command {command.get('op') or '?'}"
        elif env.get("__op_question__"):
            line = "asked the user a question"
        elif env.get("type") == "chat_response":
            if data.get("type") == "execution_stream":
                line = _stream_progress_line(data)
            elif data.get("type") == "tree_update":
                tree = data.get("tree")
        with self._lock:
            self._events += 1
            self._last_event = now
            if tree is not None:
                self._tree = tree
            if line:
                self._recent.append(f"{now - self.started:.1f} s {line}")

    def report(self, now: float | None = None) -> dict:
        now = time.monotonic() if now is None else now
        with self._lock:
            return {
                "elapsed_seconds": round(now - self.started, 1),
                "events": self._events,
                "seconds_since_last_event": (
                    None if self._last_event is None
                    else round(max(0.0, now - self._last_event), 1)
                ),
                "steps": _tree_steps(self._tree, _PROGRESS_STEPS),
                "recent": list(self._recent),
            }


def _timeout_message(
    tool_name: str,
    timeout: float,
    budget: float | None,
    progress: dict,
) -> str:
    lines = [f"agentic subprocess timed out after {timeout:g} seconds"]
    if budget is not None:
        lines.append(
            f"{tool_name} did not stop within its {budget:g}-second budget "
            f"plus {timeout - budget:g} seconds to return, so it was stopped "
            "and its partial result was lost."
        )
    else:
        lines.append(f"{tool_name} was stopped at its {timeout:g}-second limit.")
    if progress["steps"]:
        lines.append("Last known steps:")
        lines.extend(f"  {step}" for step in progress["steps"])
    if progress["recent"]:
        lines.append("Recent activity (seconds after start):")
        lines.extend(f"  {item}" for item in progress["recent"])
    silent = progress["seconds_since_last_event"]
    if silent is None:
        lines.append("The process reported no progress before it was stopped.")
    else:
        lines.append(f"Its last report came {silent:g} seconds before the stop.")
    if tool_name in _BOUNDED_AGENTIC_TOOLS:
        lines.append(
            f"To allow more time, set {AGENTIC_TIMEOUT_ENV} (seconds, 0 removes "
            f"the limit) or pass max_seconds to {tool_name}; for a long task, "
            "split it into smaller requests."
        )
    return "\n".join(lines)


def _permission_rules_from_snapshot(snapshot: Optional[dict]):
    if snapshot is None:
        return None
    from openprogram.runtime.permissions.modes import PermissionRules
    return PermissionRules(
        allow=list(snapshot.get("allow") or []),
        deny=list(snapshot.get("deny") or []),
        ask=list(snapshot.get("ask") or []),
    )


# ---------------------------------------------------------------------------
# Child entry point
# ---------------------------------------------------------------------------

def _link_registration_modules() -> list[str]:
    """The modules whose import registered the parent's channel and speech links.

    The core never names an interface; it passes on whatever registered here
    so a spawned child can register the same implementations.
    """
    from openprogram.runtime import channel_link, speech_link

    modules: list[str] = []
    for link in (channel_link.current(), speech_link.current()):
        module = getattr(type(link), "__module__", None) if link is not None else None
        if module and module not in modules:
            modules.append(module)
    return modules


def _import_link_registrations(modules: list[str]) -> None:
    import importlib

    for module in modules:
        try:
            importlib.import_module(module)
        except Exception:
            logging.getLogger(__name__).warning(
                "link registration module %s did not import", module, exc_info=True,
            )


def _child_entry(
    tool_name: str,
    kwargs: dict,
    session_id: str,
    anchor_msg_id: str,
    work_dir: Optional[str],
    result_path: str,
    event_queue: "mp.Queue",
    parent_call_id: Optional[str] = None,
    answer_queue: "Optional[mp.Queue]" = None,
    stop_queue: "Optional[mp.Queue]" = None,
    response_format_snapshot: Optional[dict] = None,
    render_range: Optional[dict[str, int]] = None,
    usage_ctx_snapshot: Optional[dict] = None,
    sandbox_policy_snapshot: Optional[dict] = None,
    authority_snapshot: Optional[dict] = None,
    permission_rules_snapshot: Optional[dict] = None,
    surface_context_snapshot: Optional[dict] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    execution_id: Optional[str] = None,
    attempt_id: Optional[str] = None,
    generation: Optional[int] = None,
    model_setup_error: Optional[dict] = None,
    original_owner_input=None,
    permission_mode_snapshot: Optional[str] = None,
    link_registration_modules: Optional[list[str]] = None,
    function_place: Optional[tuple] = None,
    function_policy: Optional[str] = None,
    detached: bool = False,
    call_identity: Optional[dict] = None,
    branch_id: Optional[str] = None,
) -> None:
    # A new interpreter: the tool's own commands start here.
    from openprogram.host._platform import process_launcher
    process_launcher.install()
    from openprogram.runtime.execution.worker_calls import SubprocessWorkerCalls, use_worker_calls
    to_worker = SubprocessWorkerCalls(event_queue.put)
    use_worker_calls(to_worker, of_function=True)
    # Detach into our own process group so ``killpg`` from the parent
    # takes down every grandchild (browser, subprocess providers, ...).
    try:
        os.setpgrp()
    except (AttributeError, OSError):
        # os.setpgrp is absent on Windows and raises EPERM for a session
        # leader; the child then shares the parent's group and killpg is weaker.
        _log.debug("child could not detach into its own process group", exc_info=True)

    # ``spawn`` starts with a fresh interpreter. Pin it to the parent's
    # effective policy before any tool/runtime is created; later config edits
    # cannot widen an already-running child.
    from openprogram.host.sandbox import install_policy_snapshot
    install_policy_snapshot(sandbox_policy_snapshot or {"enabled": False})
    # The interfaces the parent had registered on the core's links (chat
    # channels, speech) register themselves when their module is imported;
    # a fresh interpreter has none of them until it imports the same modules.
    _import_link_registrations(link_registration_modules or [])
    if surface_context_snapshot is not None:
        from openprogram.runtime.conversation.surface_context import bind as _bind_surface
        _bind_surface(surface_context_snapshot)

    # Restore the parent's UsageContext, then override call_kind/call_label
    # with this subprocess's actual identity. The snapshot carries the
    # parent's session_id (valuable — keeps attribution to the session that
    # triggered this tool), but the parent's call_kind is typically "chat"
    # which is wrong for an Agent method subprocess. Set it to "exec"
    # with the tool's name as call_label so metering can tell Programs apart.
    try:
        from openprogram.models.usage.context import (
            apply_snapshot as _apply_uctx,
            _current as _usage_cur,
        )
        _apply_uctx(usage_ctx_snapshot)
        from openprogram.models.usage.context import current_usage_context
        _parent = current_usage_context()
        from dataclasses import replace
        _usage_cur.set(replace(_parent,
            call_kind="exec",
            call_label=tool_name,
            session_id=_parent.session_id or session_id,
            parent_session_id=_parent.parent_session_id,
            agent_id=_parent.agent_id,
        ))
    except Exception:
        # Usage attribution is optional; the call runs unattributed.
        _log.debug("usage context not applied in tool subprocess %s", tool_name, exc_info=True)

    # --- durable user-input subprocess bridge: answer side ---
    # The parent only forwards a terminal durable-wait projection.  It never
    # accepts or resolves a question locally; the child wakes its local thread
    # and reads the canonical row itself.
    def handle_webtab_answer(_message):
        return False

    if answer_queue is not None:
        try:
            from openprogram.runtime.agent.questions import get_question_registry
            from openprogram.runtime.permissions.approvals import secure_input
            from openprogram.host.resources import desktop_link

            parent_request, handle_webtab_answer = _new_child_webtab_bridge(
                event_queue
            )
            desktop_link.install_parent_bridge(parent_request)

            def _answer_pump() -> None:
                reg = get_question_registry()
                while True:
                    try:
                        msg = answer_queue.get()
                    except Exception:
                        return
                    if msg is None:  # shutdown sentinel
                        return
                    if handle_webtab_answer(msg) or to_worker.handle_message(msg):
                        continue
                    if secure_input.from_parent(msg, event_queue.put):
                        continue
                    try:
                        qid = msg.get("id")
                        if qid:
                            reg.deliver(qid, msg.get("outcome"), msg.get("value"))
                    except Exception:
                        # Pump thread must survive a malformed answer.
                        _log.debug("question answer not delivered: %r", msg, exc_info=True)

            threading.Thread(target=_answer_pump, daemon=True).start()
        except Exception:
            # Without the pump, runtime.ask questions in this child time out.
            _log.warning("question answer pump not started in tool subprocess", exc_info=True)
    # Marker so the wrapper inside the child uses orig_execute directly
    # instead of recursing into another subprocess.
    os.environ["OPENPROGRAM_IN_AGENTIC_SUBPROCESS"] = "1"
    # Spawn context: this interpreter registers the Programs itself. Loading
    # the host does; listing them for a model (``agent_tools``) would also look
    # for every outside agent on the machine, with a login shell.
    try:
        from openprogram.runtime import program_host
        program_host.host()
    except Exception:
        # The tool may still run; a missing registry shows up as an unknown tool.
        _log.warning("agent tool registry warm-up failed in subprocess", exc_info=True)

    # Subprocesses use ``spawn`` and start with empty ContextVars;
    # re-install the session-scoped values explicitly in the child.
    try:
        from openprogram.state.store import (
            SessionNodeWriter,
            _store as _store_var,
            _current_turn_id as _turn_id_var,
        )
        from openprogram.runtime.agent.scopes.state import (
            _current_runtime as _current_runtime_var,
        )
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.agent.runtime.factory import create_runtime
        from openprogram.runtime import program_host
        _get_tool = program_host.host().get
        from openprogram.runtime.conversation.turn_runtime import (
            _wrap_agentic_runtime_block,
        )
        from openprogram.runtime.agent.turns.request import TurnRequest
        from openprogram.runtime.execution.run_control import (
            set_current_session_id as _set_cid,
            set_current_execution_id as _set_eid,
        )

        db = default_db()
        _store_var.set(SessionNodeWriter(db, session_id))
        _turn_id_var.set(anchor_msg_id)
        _set_cid(session_id)
        # spawn does not copy ContextVars; restore the process owner's exact
        # id so child-created questions carry the same cancellation owner.
        _set_eid(execution_id or parent_call_id or session_id)
        if stop_queue is not None:
            _stop_when_told(stop_queue, session_id, execution_id or parent_call_id or session_id)

        from openprogram.runtime.conversation.turn_runtime.turn_context import _unavailable_runtime
        if model_setup_error is not None:
            from openprogram.models.providers.failures.errors import ErrorReason, LLMError
            rt = _unavailable_runtime(LLMError(
                message=model_setup_error["message"],
                reason=ErrorReason(model_setup_error["reason"]),
                retryable=model_setup_error["retryable"],
            ))
        else:
            try:
                # Forced calls may omit selection entirely. This child must
                # never detect a global provider or fill a default model.
                if not provider or provider == "auto" or not model:
                    from openprogram.runtime.conversation.model_tools import _raise_model_unavailable
                    _raise_model_unavailable(None)
                rt = create_runtime(provider=provider, model=model)
            except Exception as error:
                rt = _unavailable_runtime(
                    error, model=f"{provider}/{model}" if provider and model else "unavailable",
                    provider=provider,
                )
        if response_format_snapshot is not None:
            from openprogram.runtime.agent.runtime import _current_response_format
            from openprogram.models.providers.structured_output import normalize_response_format
            _current_response_format.set(
                normalize_response_format(response_format_snapshot)
            )
        # --- user-input subprocess bridge: ask side ---
        # Send runtime.ask questions UP to the parent through ``event_queue``
        # (this child's own EventBus has no WS subscriber). The parent's drain
        # thread intercepts the ``__op_question__`` envelope, registers it on
        # the parent registry + draws the frontend card, and routes the answer
        # back via ``answer_queue`` (picked up by the answer-pump above).
        if answer_queue is not None and hasattr(rt, "set_question_transport"):
            try:
                from openprogram.runtime.agent.questions import QueueTransport
                rt.set_question_transport(QueueTransport(event_queue))
            except Exception:
                # Questions then use the child's own bus and time out unanswered.
                _log.warning("question transport not bridged for session %s", session_id, exc_info=True)
        if work_dir:
            try:
                abs_wd = os.path.abspath(os.path.expanduser(work_dir))
                os.makedirs(abs_wd, exist_ok=True)
                from openprogram.state.worktree.context import set_worktree
                set_worktree(abs_wd)
                if hasattr(rt, "set_workdir"):
                    rt.set_workdir(abs_wd)
            except Exception:
                # The tool runs in the inherited cwd.
                _log.warning("work dir %s not applied in subprocess for session %s", work_dir, session_id, exc_info=True)
        _current_runtime_var.set(rt)

        tool = _get_tool(tool_name)
        if tool is None:
            with open(result_path, "wb") as f:
                pickle.dump({"error": f"tool not found: {tool_name}"}, f)
            return

        from openprogram.runtime.permissions.modes import global_default_permission
        req = TurnRequest(
            session_id=session_id,
            branch_id=branch_id,
            user_text="",
            agent_id="main",
            source="web",
            model_override=f"{provider}/{model}" if provider and model else None,
            render_range=render_range,
            surface_context=surface_context_snapshot,
            detached=detached,
            permission_mode=global_default_permission() if permission_mode_snapshot is None else permission_mode_snapshot,
            permission_rules=_permission_rules_from_snapshot(
                permission_rules_snapshot
            ),
            **(authority_snapshot or {}),
        )
        # Same context the dispatcher binds in-process: an inner
        # AgentSession created inside this tool inherits it.
        from openprogram.runtime.agent.turns.request import set_turn_request
        set_turn_request(req)
        from openprogram.runtime.agent.tool_defaults import _host_default_toolset
        _host_default_toolset.set("full")
        from openprogram.runtime.conversation.turn_admission.turn_request_context import set_original_owner_input
        set_original_owner_input(original_owner_input)

        # Bridge child-side on_event into the parent via the queue.
        def _on_event(env: dict) -> None:
            try:
                event_queue.put(env, block=False)
            except (queue.Full, ValueError):
                # Queue.put(block=False) raises Full when full and ValueError once
                # closed; a dropped stream event is not worth failing the tool.
                _log.debug("child event dropped for session %s", session_id, exc_info=True)

        # Agentic functions run in a spawned process whose EventBus has no
        # Web subscriber. Forward the existing typed goal.update event through
        # the same parent event queue used by stream updates; this keeps Goal
        # state live without adding a Goal-specific transport.
        try:
            from openprogram.runtime.events import get_event_bus

            def _forward_goal_update(event) -> None:
                payload = dict(getattr(event, "payload", None) or {})
                _on_event({"type": "goal_update", "data": payload})

            get_event_bus().subscribe(
                _forward_goal_update,
                types={"goal.update"},
            )
        except Exception:
            # Goal state then refreshes only when the call finishes.
            _log.debug("goal update forwarding not installed for session %s", session_id, exc_info=True)

        # A native app window the child operates goes to the parent, which
        # owns the conversation's preview state and the App connection.
        try:
            from openprogram.host.resources.native_window import forward_to_parent
            forward_to_parent(lambda observed: _on_event({"__op_native_window__": True, "data": observed}))
        except Exception:
            # Optional preview: the parent just does not follow native windows.
            _log.debug("native window forwarding not installed for session %s", session_id, exc_info=True)
        # So does what Programs report from the child (what it does on a
        # browser Page), for the preview to follow.
        from openprogram.runtime.conversation import turn_hooks
        for reports in turn_hooks.handlers("tool_subprocess_reports"):
            try:
                envelope_key = _report_envelope_key(reports.kind)
                reports.forward(lambda reported, key=envelope_key: _on_event({key: True, "data": reported}))
            except Exception:
                # Optional preview: the parent just does not follow these reports.
                _log.debug("%s forwarding not installed for session %s", reports.kind, session_id, exc_info=True)

        wrapped = _wrap_agentic_runtime_block(tool, req, _on_event, anchor_msg_id)

        import asyncio
        from openprogram.runtime.agent.scopes.state import (
            _render_range_override, on_first_body,
        )
        loop = asyncio.new_event_loop()
        render_range_token = _render_range_override.set(render_range)
        try:
            # If parent passed its own call_id (LLM-driven path: this is
            # the LLM's tool_call_id), reuse it so the placeholder we
            # write here upserts the same row the parent wrote, and the
            # nested Agent method nodes anchor under the same
            # runtime_id the parent's build_exec_dag looks up. Without
            # this the subprocess generated ``forced_<random>`` and we
            # ended up with two placeholders for one call — the parent's
            # was empty, the subprocess's had the tree, but the UI showed
            # the parent's.
            if parent_call_id:
                call_id = parent_call_id
            else:
                import uuid as _uuid
                call_id = f"forced_{_uuid.uuid4().hex[:8]}"
            from openprogram.runtime.tool_calls import identity
            identity.take_over(call_identity)
            from contextlib import nullcontext
            from openprogram.runtime.agent.durable_steps import subprocess_function_execution
            binding = (
                subprocess_function_execution(
                    function_place, attempt_id=attempt_id, generation=generation, call_key=parent_call_id or anchor_msg_id,
                    policy=function_policy,
                    on_admitted=None if parent_call_id else _report_function_admitted(event_queue),
                )
                if function_place is not None and getattr(tool, "_resumable", False)
                else nullcontext()
            )
            from openprogram.runtime.agent.questions import (
                live_program_questions, send_live_questions_to_parent,
            )
            if attempt_id is not None:
                send_live_questions_to_parent(
                    lambda data: event_queue.put({"__op_live_question__": True, "data": data}, block=False)
                )
            question_binding = (
                live_program_questions(
                    execution_id=execution_id, attempt_id=attempt_id,
                    generation=generation, producer_id=f"process:{os.getpid()}",
                ) if attempt_id is not None else nullcontext()
            )
            with binding, question_binding:
                on_first_body(lambda: _on_event(prepared_process.loaded_modules()))
                result = loop.run_until_complete(
                    wrapped.execute(call_id, dict(kwargs or {}), None, None)
                )
                _on_event(prepared_process.loaded_modules(ended=True))
        finally:
            _render_range_override.reset(render_range_token)
            try:
                loop.close()
            except Exception:
                # Teardown of a finished loop; the result is already in hand.
                _log.debug("tool subprocess event loop close failed", exc_info=True)

        try:
            text_out = "".join(
                c.text for c in (result.content or [])
                if hasattr(c, "text") and isinstance(c.text, str)
            )
        except Exception:
            text_out = ""
        # Return the id of the real top-level ``code`` node this call just
        # wrote (not a placeholder id — placeholders are no longer
        # persisted). The top-level node is the one named ``tool_name``
        # whose caller is NOT itself a code node (fn-form → caller ==
        # "ROOT"; LLM-driven → caller == llm-reply id). Nested
        # sub-functions are also code + may even share the name, but their
        # ``caller`` points at a code node, so excluding those isolates
        # the top-level invocation. Take the max-seq match in case the
        # session already holds earlier calls of the same function.
        real_id = None
        try:
            graph = db.graph(session_id)
            real_id = next((
                n.id for n in graph.named(tool_name)
                if n.is_code()
                and not (n.caller in graph.nodes and graph.nodes[n.caller].is_code())
            ), None)
        except Exception:
            real_id = None
        # A completed Python invocation may still return a failed tool result
        # (for example a browser timeout). Preserve that failure across IPC.
        failed = bool(getattr(result, "is_error", False))
        payload = {"ok": not failed, "runtime_msg_id": real_id, "text": text_out}
        if failed:
            payload["error"] = text_out or "Agentic tool returned an error"
        with open(result_path, "wb") as f:
            pickle.dump(payload, f)
    except BaseException as e:  # noqa: BLE001
        from openprogram.runtime.agent.durable_steps import FunctionCompatibilityError, FunctionSuspended
        # A recoverable invocation can fail before its wrapper is entered (for
        # example, an unavailable retained dependency or runtime credential).
        # Preserve its completed steps and pending result destination.
        if isinstance(e, Exception) and attempt_id is not None:
            from openprogram.runtime.agent.durable_steps import (
                FunctionCompatibilityError, subprocess_function_execution,
            )
            from openprogram.runtime.execution.function_steps import FunctionSteps
            recovery_key = parent_call_id or anchor_msg_id
            if function_place and FunctionSteps(function_place).settled_at_boundary(recovery_key):
                try:
                    with subprocess_function_execution(
                        function_place, attempt_id=attempt_id, generation=generation,
                        call_key=recovery_key, policy=function_policy,
                    ):
                        raise FunctionCompatibilityError(f"{type(e).__name__}: {e}")
                except FunctionSuspended as suspended:
                    e = suspended
        outcome = (
            {"function_suspended": True, "call_key": parent_call_id or anchor_msg_id,
             "incompatible": isinstance(e, FunctionCompatibilityError)}
            if isinstance(e, FunctionSuspended)
            else {"error": f"{type(e).__name__}: {e}"}
        )
        try:
            with open(result_path, "wb") as f:
                pickle.dump(outcome, f)
        except (OSError, pickle.PicklingError):
            # The parent then reports "subprocess died without writing result".
            _log.warning("error result not written to %s", result_path, exc_info=True)


def _stop_when_told(stop_queue, session_id: str, execution_id: str) -> None:
    """Give this process a stop of its own, set by the message its parent sends.

    Everything the call runs asks it, as it asks the turn's in the Worker: the
    next model request or tool call is not made, and a command being waited for
    is stopped.
    """
    from openprogram.runtime.execution.run_control.binding import _current_token
    from openprogram.runtime.execution.run_control.tokens import CancellationToken

    token = CancellationToken(session_id, execution_id)
    _current_token.set(token)

    def wait() -> None:
        try:
            stop_queue.get()
        except Exception:
            return  # the parent is gone
        token.cancel()

    threading.Thread(target=wait, daemon=True, name="program-stop").start()


def _report_function_admitted(event_queue):
    def report(call_key: str, policy: str) -> None:
        event_queue.put({"__op_function_admitted__": True,
                         "data": {"call_key": call_key, "policy": policy}}, block=False)
    return report


# ---------------------------------------------------------------------------
# Parent API
# ---------------------------------------------------------------------------

def _function_process_settings(
    session_id: str, execution_id: str, attempt_id: str | None,
) -> tuple[tuple | None, str | None]:
    """Where a function subprocess records its steps, and which code it may use."""
    if attempt_id is None:
        return None, None
    from openprogram.runtime.agent.durable_steps import default_policy
    from openprogram.runtime.execution import default_store

    store = default_store()
    return tuple(store.steps_place(session_id, execution_id)), default_policy(store, execution_id)


def _deliver_pending_pause(execution_id: str, attempt_id: str | None, generation: int | None) -> None:
    """A pause accepted while the subprocess was starting reaches it here."""
    if attempt_id is None:
        return
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.model import CommandKind, CommandStatus

    store = default_store()
    if store.list_commands(execution_id, kinds=(CommandKind.PAUSE,),
                           statuses=(CommandStatus.ACCEPTED, CommandStatus.APPLYING)):
        store.function_steps(execution_id).request("pause", generation)


def _pause_incompatible_function(execution_id: str, attempt_id: str) -> None:
    """The child found its saved progress cannot continue; pause the execution here."""
    from concurrent.futures import ThreadPoolExecutor
    from openprogram.runtime.agent.durable_steps import request_incompatible_pause
    from openprogram.runtime.execution import default_control_service, default_store

    # This thread may be running under an event loop that cannot be re-entered.
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(
            request_incompatible_pause, default_store(), execution_id, attempt_id,
            service=default_control_service(),
        ).result()


class _Stop:
    """Follows the event that cancels one call while the parent waits for its process."""

    def __init__(self, running: _Running, cancel_event: Any) -> None:
        self._running = running
        self._event = cancel_event
        self._wakeup: int | None = None
        self._lock = threading.Lock()
        #: When the process is killed; None while the call goes on.
        self.kill_at: float | None = None

    def __enter__(self) -> "_Stop":
        if self._event is not None:
            from openprogram.runtime.execution.run_control import wakeups

            try:
                self._wakeup = wakeups.register(self._event, self.look)
            except TypeError:
                pass  # cannot be referenced weakly: the wait looks at it
        return self

    def __exit__(self, *_exc: Any) -> None:
        if self._wakeup is not None:
            from openprogram.runtime.execution.run_control import wakeups

            wakeups.unregister(self._wakeup)

    def look(self) -> None:
        """Tell the process once the call was cancelled; runs in the thread that cancels it."""
        if self._event is None or not self._event.is_set():
            return
        with self._lock:
            if self.kill_at is not None:
                return
            self.kill_at = time.monotonic() + STOP_GRACE_SECONDS
        self._running.tell_to_stop()

    def grace_is_over(self, now: float) -> bool:
        return self.kill_at is not None and now >= self.kill_at


def _recorded_as(
    anchor_msg_id: str, parent_call_id: str | None, execution_id: str, attempt_id: str | None,
    call_identity: dict | None = None,
) -> list[str]:
    """The ids the child's own call can have in the session (``scopes.call.CallScope``)."""
    from openprogram.runtime.agent.durable_steps import function_node_id
    from openprogram.runtime.agent.scopes.state import tool_node_id

    caller, _, card = (anchor_msg_id or "").partition("|node:")
    if card:
        return [card]
    ids = [] if attempt_id is None else [function_node_id(execution_id, parent_call_id or anchor_msg_id)]
    if caller and parent_call_id:
        ids.append(tool_node_id(caller, (call_identity or {}).get("occurrence_id") or parent_call_id))
    return ids


def _close_records_left_open(
    session_id: str, tool_name: str, anchor_msg_id: str, recorded_as: list[str],
    status: str, error: str | None, on_event: Any,
) -> None:
    """Write the end a killed child could not write, and show it."""
    try:
        from openprogram.runtime.execution.projections.dag import live_progress
        from openprogram.runtime.execution.run_control import close_open_records

        if close_open_records(session_id, recorded_as, status, error=error) and on_event is not None:
            caller = (anchor_msg_id or "").partition("|node:")[0]
            # Its last act is to send the tree as it is now.
            with live_progress(session_id, "" if caller.startswith("pred:") else caller, tool_name,
                               on_event=on_event):
                pass
    except Exception:
        # The next start of the Worker closes them (``reconcile_interrupted_runs``).
        _log.warning("records of a killed %s left open in session %s", tool_name, session_id, exc_info=True)


def _capture_sandbox_snapshot() -> dict:
    from openprogram.host.sandbox import policy_snapshot
    return policy_snapshot()


def _process_for(
    tool_name: str, cancel_event: Any, call: tuple, parent_call_id: str | None, context: tuple,
) -> tuple[Any, Any, Any, Any] | None:
    """The process that runs a call, and its queues for events, answers and the stop.

    ``None`` when the call was cancelled while a prepared process was still loading.

    ``call``, ``parent_call_id`` and ``context`` are what ``_child_entry`` takes
    before, between and after the queues.
    """
    prepared = prepared_process.take(tool_name, cancel_event)
    if prepared is not None:
        if prepared.run((call, parent_call_id, context)):
            return prepared.process, prepared.event_queue, prepared.answer_queue, prepared.stop_queue
        prepared.discard()
    if cancel_event is not None and cancel_event.is_set():
        return None
    # ``spawn`` (not fork) because the parent worker has already loaded
    # PyTorch/libomp + (potentially) Cocoa frameworks; fork()'ing leaves
    # libdispatch / libomp in an unsafe state and the child SIGSEGVs the
    # first time it does a BLAS call.
    ctx = mp.get_context("spawn")
    event_queue: mp.Queue = ctx.Queue()
    # parent→child answer channel (user-input-requests.md Phase 2): the
    # child blocks in runtime.ask; the parent routes the user's reply back
    # through this queue so the child's local registry can wake the call.
    answer_queue: mp.Queue = ctx.Queue()
    # parent→child stop channel: one message stops what the child runs
    # (``_stop_when_told``).
    stop_queue: mp.Queue = ctx.Queue()
    p = ctx.Process(
        target=_child_entry,
        args=(*call, event_queue, parent_call_id, answer_queue, stop_queue, *context),
        daemon=False,
    )
    p.start()
    return p, event_queue, answer_queue, stop_queue


def run_agent_method_in_subprocess(
    *,
    tool_name: str,
    kwargs: dict,
    session_id: str,
    anchor_msg_id: str,
    work_dir: Optional[str] = None,
    on_event: Optional[Callable[[dict], None]] = None,
    parent_call_id: Optional[str] = None,
    execution_id: Optional[str] = None,
    attempt_id: Optional[str] = None,
    generation: Optional[int] = None,
    keeps_steps: bool = True,
    cancel_event: Optional[threading.Event] = None,
    authority: Optional[dict] = None,
    permission_rules_snapshot: Optional[dict] = None,
    surface_context_snapshot: Optional[dict] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    response_format=None,
    render_range: Optional[dict[str, int]] = None,
    timeout_seconds: Optional[float] = None,
    budget_seconds: Optional[float] = None,
    model_setup_error: Optional[dict] = None,
    original_owner_input=None,
    permission_mode_snapshot: Optional[str] = None,
    detached: bool = False,
    call_identity: Optional[dict] = None,
    branch_id: Optional[str] = None,
) -> dict:
    """Run a single Agent method tool in a spawned subprocess.

    Blocks until the child exits (normally, via the optional wall-clock
    timeout, via ``cancel_event``, or via SIGKILL from
    ``kill_active_subprocess``). Returns whatever the child wrote to its result
    file, or a killed marker if it died without writing.

    A resumable Program of a turn saves its steps, stops between two of them
    for a pause, and goes on from there. With ``keeps_steps`` false it runs
    through: whoever called it could not go on with the result.

    ``cancel_event`` is what stops this call: the turn's stop, or an event of
    its own when only this call can be given up. Once it is set the child is
    told, and killed when it has not ended after ``STOP_GRACE_SECONDS``. Set
    it with ``wakeups.set_and_fire`` so the wait hears it at once.

    ``call_identity`` (``tool_calls.identity.for_another_process``) says which
    call of a model this is, for the record the child writes of it; None when
    no model made it.

    ``branch_id`` is the branch of the turn that made the call, whose settings
    the sub-agents and conversations the tool starts take.

    ``timeout_seconds`` is the hard limit. ``budget_seconds`` is the budget
    the tool itself was given (see :func:`agentic_subprocess_limits`); it
    only shapes the message of a timeout, which also carries the progress
    the child reported.
    """
    if (attempt_id is None) != (generation is None):
        raise ValueError("attempt_id and generation must be supplied together")
    if attempt_id is not None and not execution_id:
        raise ValueError("exact execution_id is required with attempt binding")
    eid = execution_id or parent_call_id or session_id

    def close_records(status: str, error: str | None = None) -> None:
        _close_records_left_open(
            session_id, tool_name, anchor_msg_id,
            _recorded_as(anchor_msg_id, parent_call_id, eid, attempt_id, call_identity),
            status, error, on_event,
        )

    if cancel_event is not None and cancel_event.is_set():
        # Cancelled before it started: nothing runs, and its card ends here.
        close_records("cancelled")
        return {"killed": True}

    result_dir = tempfile.mkdtemp(prefix="op_subproc_")
    result_path = os.path.join(result_dir, "result.pkl")

    # Snapshot the parent's UsageContext so the child can restore it after
    # spawn (spawn doesn't copy contextvars). Best-effort — the child
    # operates unattributed if the metering module is unavailable.
    try:
        from openprogram.models.usage.context import snapshot as _uctx_snapshot
        usage_ctx_snapshot: Optional[dict] = _uctx_snapshot()
    except Exception:
        usage_ctx_snapshot = None
    sandbox_policy_snapshot = _capture_sandbox_snapshot()
    response_format_snapshot = (
        response_format.model_dump(mode="json")
        if hasattr(response_format, "model_dump")
        else response_format
    )

    function_place, function_policy = (
        _function_process_settings(session_id, eid, attempt_id) if keeps_steps else (None, None))
    given = _process_for(
        tool_name, cancel_event,
        (tool_name, dict(kwargs or {}), session_id, anchor_msg_id, work_dir, result_path),
        parent_call_id,
        (response_format_snapshot,
         render_range, usage_ctx_snapshot, sandbox_policy_snapshot,
         authority, permission_rules_snapshot, surface_context_snapshot,
         provider, model, eid, attempt_id, generation, model_setup_error,
         original_owner_input, permission_mode_snapshot,
         _link_registration_modules(), function_place, function_policy, detached,
         call_identity, branch_id),
    )
    if given is None:
        shutil.rmtree(result_dir, ignore_errors=True)
        close_records("cancelled")
        prepared_process.prepare_next()
        return {"killed": True}
    p, event_queue, answer_queue, stop_queue = given

    running = _Running(p, stop_queue)
    with _active_lock:
        _active.setdefault(eid, []).append(running)
    _deliver_pending_pause(eid, attempt_id, generation)
    try:
        from openprogram.runtime.execution.run_control import register_execution_owner
        processes = _ExecutionProcesses(eid)
        register_execution_owner(
            eid, session_id, process=processes, stop_queue=processes,
        )
    except Exception:
        # Run control then cannot stop this execution by id; the local
        # _active registry still can.
        _log.warning("execution owner %s not registered for session %s", eid, session_id, exc_info=True)

    # Drain events from the queue and forward to parent's on_event
    # while the child runs. Stops when the child exits + the queue
    # drains.
    webtab_finalizing = threading.Event()
    # qids this subprocess has asked about, so kill/cleanup can decline
    # them (and their parent-side waiter threads exit).
    pending_qids: set[str] = set()
    pending_qids_lock = threading.Lock()
    tracked_webtabs: dict[str, dict] = {}
    webtab_cleanup_lock = threading.Lock()
    bridge_cleanup_failures: list[dict] = []
    active_native_controls: dict[int, str] = {}
    native_controls_lock = threading.Lock()
    surface_snapshot = surface_context_snapshot or {}
    allowed_window_id = str(
        surface_snapshot.get("origin_window_id")
        or surface_snapshot.get("window_id")
        or ""
    )
    allowed_webtab_bindings = {
        str(item.get("binding_id"))
        for item in surface_snapshot.get("surfaces") or []
        if isinstance(item, dict)
        and item.get("binding_id")
        and (
            not item.get("window_id")
            or str(item.get("window_id")) == allowed_window_id
        )
    }

    progress = _ChildProgress()
    from openprogram.runtime.execution.worker_calls import WorkerCallServer
    worker_call_server = WorkerCallServer(answer_queue, p.is_alive)
    from openprogram.runtime.permissions.approvals.secure_input import ChildForms
    child_forms = ChildForms(answer_queue.put)

    def _handle(env) -> None:
        if prepared_process.note_modules(env):
            return
        try:
            progress.record(env)
        except Exception:
            # Progress is diagnostic; the event is still handled below.
            _log.debug("child progress not recorded for execution %s", eid, exc_info=True)
        if worker_call_server.handle_message(env) or child_forms.answered(env):
            return
        if isinstance(env, dict) and env.get("__op_webtab__"):
            data = env.get("data") or {}
            with webtab_cleanup_lock:
                if webtab_finalizing.is_set():
                    answer_queue.put({
                        "__op_webtab_result__": True,
                        "req_id": data.get("req_id"),
                        "result": {
                            "ok": False,
                            "reason_code": "page_context_stale",
                            "error": "agent subprocess already terminated",
                        },
                    })
                    return
                result = _bridge_webtab_to_parent(
                    data,
                    answer_queue,
                    tracked_webtabs,
                    allowed_window_id=allowed_window_id,
                    allowed_bindings=allowed_webtab_bindings,
                    session_id=session_id,
                )
                if result.get("reason_code") == "page_cleanup_failed":
                    bridge_cleanup_failures.append({
                        "error": str(
                            result.get("error")
                            or "Page cleanup could not be confirmed"
                        ),
                    })
            return
        # Intercept the user-input bridge envelope: a question the child
        # raised via runtime.ask. Register it on the PARENT registry +
        # broadcast to the frontend, and arrange to route the answer back
        # through ``answer_queue``.
        if isinstance(env, dict) and env.get("__op_live_question__"):
            _bridge_question_to_parent(
                env.get("data") or {}, answer_queue,
                pending_qids, pending_qids_lock,
                parent_session_id=session_id,
                execution_id=eid,
                attempt_id=attempt_id,
                generation=generation,
                producer_id=f"process:{p.pid}",
                forms=child_forms,
            )
            return
        if isinstance(env, dict) and env.get("__op_function_admitted__"):
            from openprogram.runtime.agent.durable_steps import publish_function_checkpoint
            from openprogram.runtime.execution import default_store
            data = env.get("data") or {}
            publish_function_checkpoint(
                default_store(), eid, attempt_id, str(data["call_key"]), str(data["policy"]),
            )
            return
        if isinstance(env, dict) and env.get("__op_native_window__"):
            try:
                from openprogram.host.resources.native_window import (
                    record_action_point, record_control, record_operated_window, record_used_application,
                )
                data = env.get("data")
                if isinstance(data, dict) and data.get("kind") == "action":
                    record_action_point(data, session_id=session_id)
                elif isinstance(data, dict) and data.get("kind") == "control":
                    wid = data.get("window_id")
                    if type(wid) is int:
                        with native_controls_lock:
                            if data.get("active") is True:
                                active_native_controls[wid] = str(data.get("app_name") or "")
                            else:
                                active_native_controls.pop(wid, None)
                    record_control(data, session_id=session_id)
                elif isinstance(data, dict) and data.get("kind") == "application":
                    record_used_application(data, session_id=session_id, execution_id=eid)
                elif isinstance(data, dict):
                    record_operated_window(data, session_id=session_id, execution_id=eid)
            except Exception:
                # Optional preview state; the drain thread must keep running.
                _log.debug("native window report failed for execution %s", eid, exc_info=True)
            return
        forwarded = _forwarded_reports(env)
        if forwarded is not None:
            try:
                forwarded.report(env.get("data") or {}, execution_id=eid)
            except Exception:
                logging.getLogger(__name__).debug("forwarded %s report failed", forwarded.kind, exc_info=True)
            return
        # execution_stream.v1: parent validates identity against the launch
        # record, then forwards. Do not reallocate revision here.
        if (
            isinstance(env, dict)
            and env.get("type") == "chat_response"
            and isinstance(env.get("data"), dict)
            and env["data"].get("type") == "execution_stream"
        ):
            try:
                from openprogram.runtime.agent.runtime.execution_stream import (
                    validate_and_forward_envelope,
                )
                validate_and_forward_envelope(
                    env,
                    session_id=session_id,
                    execution_id=eid,
                    generation=generation,
                    on_event=on_event,
                )
            except Exception:
                # Drain thread must survive a rejected or failed envelope.
                _log.warning("execution stream envelope dropped for execution %s", eid, exc_info=True)
            return
        try:
            if on_event:
                on_event(env)
        except Exception:
            # Caller callback: the drain thread must keep running.
            _log.warning("on_event callback failed for execution %s", eid, exc_info=True)

    def _drain() -> None:
        while True:
            try:
                env = event_queue.get(timeout=0.05)
            except Exception:
                if webtab_finalizing.is_set():
                    return
                continue
            if isinstance(env, dict) and env.get(_WEBTAB_DRAIN_STOP):
                return
            _handle(env)

    drain_thread = threading.Thread(target=_drain, daemon=True)
    drain_thread.start()

    timed_out = False
    # The process was told to stop because the call was cancelled.
    stopped = False
    stopped_at: float | None = None
    page_cleanup_failures: list[dict] = []
    try:
        timeout = None if timeout_seconds is None else max(0.1, float(timeout_seconds))
        started = time.monotonic()
        if cancel_event is None and timeout is None:
            # Preserve the blocking process contract for callers that do not
            # opt into canonical cancellation or a timeout.
            p.join()
        elif cancel_event is None and timeout is not None:
            # With no cooperative cancellation channel there is no need to
            # poll.  A single bounded join also avoids a busy loop for
            # Process implementations whose timed join returns immediately
            # (for example, the lightweight process doubles used by callers).
            p.join(timeout)
            if p.is_alive():
                timed_out = True
                stopped_at = time.monotonic()
                running.kill()
                p.join(timeout=5)
        else:
            with _Stop(running, cancel_event) as stop:
                while p.is_alive():
                    stop.look()
                    now = time.monotonic()
                    timed_out = timeout is not None and now - started >= timeout
                    if timed_out or stop.grace_is_over(now):
                        stopped_at = now
                        running.kill()
                        p.join(timeout=5)
                        break
                    limits = [_STOP_BACKSTOP_SECONDS]
                    if timeout is not None:
                        limits.append(started + timeout - now)
                    if stop.kill_at is not None:
                        limits.append(stop.kill_at - now)
                    p.join(max(0.01, min(limits)))
                stopped = stop.kill_at is not None and not timed_out
    finally:
        # No Page command may begin after this point. A command already waiting
        # for the renderer holds ``webtab_cleanup_lock``; the bounded drain wait
        # lets it publish its Page identity before exact final cleanup.
        webtab_finalizing.set()
        try:
            event_queue.put({_WEBTAB_DRAIN_STOP: True}, block=False)
        except (queue.Full, ValueError):
            # Queue.put(block=False): Full or closed; the drain thread then stops on
            # its own timeout.
            _log.debug("webtab drain stop not queued for execution %s", eid, exc_info=True)
        # Only this process's live questions die with its call stack.
        # Predeclared durable waits belong to restart recovery instead.
        if attempt_id is not None:
            from openprogram.runtime.execution import default_store
            from openprogram.runtime.execution.waits import DurableWaitStore
            DurableWaitStore(default_store()).cancel_live_waits(
                execution_id=eid, attempt_id=attempt_id, generation=generation,
                producer_id=f"process:{p.pid}",
            )
        page_cleanup_failures = []
        # Only this lock identifies a Page command already in flight. The
        # drain thread also delivers ordinary events, so its liveness must not
        # be reported as a Page cleanup failure.
        cleanup_lock_acquired = webtab_cleanup_lock.acquire(
            timeout=_WEBTAB_FINALIZE_TIMEOUT_SECONDS,
        )
        if cleanup_lock_acquired:
            try:
                # The in-flight bridge may have reported a cleanup failure
                # while this thread was waiting for the lock.
                page_cleanup_failures.extend(bridge_cleanup_failures)
                page_cleanup_failures.extend(
                    _cleanup_bridged_webtabs(tracked_webtabs)
                )
            finally:
                webtab_cleanup_lock.release()
        else:
            page_cleanup_failures.append({
                "error": "Page cleanup was still in progress",
            })
        try:
            drain_thread.join(timeout=0.5)
        except RuntimeError:
            # Thread.join raises RuntimeError only for a thread never started.
            _log.debug("drain thread not joined for execution %s", eid, exc_info=True)
        with native_controls_lock:
            lingering_controls = list(active_native_controls.items())
            active_native_controls.clear()
        if lingering_controls and session_id:
            try:
                from openprogram.host.resources.native_window import note_control
                for wid, app_name in lingering_controls:
                    note_control(
                        {"window_id": wid, "app_name": app_name, "active": False, "frame": None},
                        owner=(session_id, eid),
                    )
            except Exception:
                _log.debug("native control teardown failed for execution %s", eid, exc_info=True)
        with _active_lock:
            left = [other for other in _active.get(eid, ()) if other is not running]
            if left:
                _active[eid] = left
            else:
                _active.pop(eid, None)
        if not left:
            try:
                from openprogram.runtime.execution.run_control import release_execution_processes
                release_execution_processes(eid)
            except Exception:
                # Run control keeps a stale owner entry until its own sweep.
                _log.warning("execution owner %s not released", eid, exc_info=True)

    # Pick up the result, if any.
    out: dict
    stopped = not timed_out and (stopped or running.killed)
    if timed_out:
        report = progress.report(stopped_at)
        out = {
            "error": _timeout_message(tool_name, timeout, budget_seconds, report),
            "killed": True,
            "timed_out": True,
            "progress": report,
        }
    else:
        try:
            with open(result_path, "rb") as f:
                out = pickle.load(f)
        except Exception:
            out = {"killed": True}
            if not stopped:
                out["error"] = "subprocess died without writing result"
    if out.get("killed"):
        # It wrote no result, so it did not close its records either.
        close_records("cancelled" if stopped else "error", out.get("error"))
    try:
        shutil.rmtree(result_dir, ignore_errors=True)
    except OSError:
        # Leaves a temp dir behind; nothing else depends on it.
        _log.debug("result dir %s not removed", result_dir, exc_info=True)

    if p.exitcode is not None and p.exitcode < 0:
        # Killed by signal (negative exitcode = -signum on POSIX).
        out.setdefault("killed", True)
        out.setdefault("signal", -p.exitcode)
    if page_cleanup_failures:
        cleanup_result = _page_cleanup_failure(str(
            page_cleanup_failures[0].get("error")
            or "Page cleanup could not be confirmed"
        ))
        cleanup_result["cleanup_failures"] = page_cleanup_failures
        out.update(cleanup_result)
        out["page_cleanup_failed"] = True
        out["page_cleanup_result"] = cleanup_result
    if out.get("incompatible") and attempt_id is not None:
        _pause_incompatible_function(eid, attempt_id)
    prepared_process.prepare_next()
    return out


def _running_for(session_id: str, execution_id: str) -> list[_Running]:
    """The processes of one exact execution; a session alone names none."""
    del session_id
    if not execution_id:
        raise ValueError("execution_id is required for process control")
    with _active_lock:
        return list(_active.get(execution_id, ()))


def is_subprocess_alive(
    session_id: str, *, execution_id: str,
) -> bool:
    """True if a subprocess of this execution is running."""
    return any(running.process.is_alive() for running in _running_for(session_id, execution_id))


def request_graceful_stop(
    session_id: str, *, execution_id: str,
) -> bool:
    """Tell every subprocess of this execution to stop what it runs."""
    return any([running.tell_to_stop() for running in _running_for(session_id, execution_id)])


def kill_active_subprocess(
    session_id: str, *, execution_id: str,
) -> bool:
    """SIGKILL the process group of every subprocess of this execution."""
    return any([running.kill() for running in _running_for(session_id, execution_id)])
