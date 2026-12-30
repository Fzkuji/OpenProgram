"""One conversation turn run by Codex through ``codex app-server``.

Codex makes the model calls and runs the commands, edits, searches and MCP
calls in its own sandbox; this module streams what it does as the chat's
frames and cards, routes its approval requests to the person as live waits,
forwards Stop as ``turn/interrupt`` and steering as ``turn/steer``. The
thread is a real Codex session (``codex resume <id>`` continues it), kept
per branch; turns it did not run reach it as a handoff transcript.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from types import SimpleNamespace
from typing import Any, Optional

from openprogram.runtime.harnesses import handoff, steering, turn_files
from openprogram.runtime.harnesses import machine as machines
from openprogram.runtime.harnesses.codex import items as codex_items, rate_limits
from openprogram.runtime.harnesses.codex.client import AppServer, AppServerError, pool
from openprogram.runtime.harnesses.failure import agent_failed, stopped
from openprogram.runtime.harnesses.thinking_effort import _LEVEL_ORDER
from openprogram.runtime.harnesses.turn import HarnessTurn
from openprogram.runtime.permissions import tool_profiles
from openprogram.runtime.permissions.approvals.card_text import MORE_ACCESS

_log = logging.getLogger(__name__)

PROVIDER = "codex-harness"
#: The Codex turn ids a thread record keeps of the turns run here, so a sync
#: of the thread from the Codex app does not write them twice.
_OWN_TURNS_KEPT = 500
#: A model id that runs OpenProgram's own model through the local gateway.
GATEWAY_PREFIX = "openprogram:"
#: How long a Stop waits for Codex to end the turn before its process is stopped.
INTERRUPT_GRACE_SECONDS = 5.0
#: How often a running turn looks for steering.
STEER_POLL_SECONDS = 0.5
#: Backoff delays (seconds) when ``thread/resume`` hits a transient writer lock or SQLite lock.
RESUME_RETRY_DELAYS: tuple[float, ...] = (0.25, 0.5, 1.0, 1.5)
#: The context window assumed until Codex reports its own.
DEFAULT_CONTEXT_WINDOW = 272_000

#: OpenProgram's permission modes in Codex's own terms (never emulated):
#: (approvalPolicy, sandbox mode, sandbox policy type, approvals reviewer).
PERMISSION_MODES: dict[str, tuple[str, str, str, Optional[str]]] = {
    "ask": ("untrusted", "read-only", "readOnly", None),
    "plan": ("untrusted", "read-only", "readOnly", None),
    "acceptEdits": ("on-request", "workspace-write", "workspaceWrite", None),
    "auto": ("on-request", "workspace-write", "workspaceWrite", "auto_review"),
    "bypass": ("never", "danger-full-access", "dangerFullAccess", None),
}

#: OpenProgram's effort names Codex does not use, as the nearest Codex level.
#: OpenProgram's "off" is Codex's "none" (the nearest level a model lists, when it has no "none").
_EFFORT_ALIASES = {"off": "none", "auto": None, "default": None}

_MODEL_DEFAULTS = {"", "default", "auto"}


def permission_settings(mode: Optional[str]) -> dict:
    if not mode:
        from openprogram.runtime.permissions.modes import global_default_permission
        resolved = global_default_permission()
    else:
        resolved = str(mode)
    approval, sandbox, policy, reviewer = PERMISSION_MODES.get(resolved, PERMISSION_MODES["auto"])
    return {"approvalPolicy": approval, "sandbox": sandbox, "sandboxPolicy": {"type": policy},
            "approvalsReviewer": reviewer or "user"}


#: The efforts every Codex model takes, for a turn sent before Codex was read.
_COMMON_EFFORTS = ("low", "medium", "high")


def codex_effort(effort: Optional[str], supported: Optional[list[str]] = None) -> Optional[str]:
    """The Codex reasoning effort for OpenProgram's ``effort``; None keeps the model's default."""
    if not effort:
        return None
    value = str(effort).strip().lower()
    value = _EFFORT_ALIASES.get(value, value)
    if value is None:
        return None
    if supported is None:
        # Codex not read yet: the levels every Codex model takes, so none is refused.
        supported = list(_COMMON_EFFORTS)
    if not supported:
        return None  # a model with no effort levels takes none
    if value in supported:
        return value
    order = sorted(_LEVEL_ORDER, key=_LEVEL_ORDER.__getitem__)
    if value in order:
        rank = order.index(value)
        known = [level for level in supported if level in order]
        if known:
            return min(known, key=lambda level: (abs(order.index(level) - rank), -order.index(level)))
    return None


#: What Codex's own name for a failure (``codexErrorInfo``) says; the words of any other are read.
_REASONS = {
    "rateLimitExceeded": "rate_limit", "unauthorized": "auth",
    "contextWindowExceeded": "context", "serverOverloaded": "provider", "internalServerError": "provider",
    "badRequest": "invalid", "cyberPolicy": "policy", "httpConnectionFailed": "transport",
    "responseStreamDisconnected": "transport", "responseStreamConnectionFailed": "transport",
}


def _turn_error(error: Optional[dict], model: Optional[str], server: Any = None, machine: Any = None):
    from openprogram.models.providers.failures.errors import ErrorReason

    error = error or {}
    info = error.get("codexErrorInfo")
    message, spent = str(error.get("message") or "Codex could not finish this turn."), None
    kind = info if isinstance(info, str) else next(iter(info), "") if isinstance(info, dict) else ""
    if kind == "usageLimitExceeded":
        spent = rate_limits.spent_plan(server, message)
        message = ("Codex has reached its usage limit for your ChatGPT plan. "
                   "It resets later; you can pick another model meanwhile.")
    return agent_failed("Codex", "codex", PROVIDER, message, model=model, machine=machine, spent=spent,
                        reason=ErrorReason(_REASONS[kind]) if kind in _REASONS else None)


class CodexEngine:
    """The engine registered for ``codex-harness``."""

    provider = PROVIDER
    label = "Codex"
    keeps_helper_threads_apart = True

    def run_turn(self, *, req, history, on_event, cancel_event, assistant_msg_id,
                 ordered_blocks_out, execution_context) -> tuple[str, dict, list[dict]]:
        return CodexTurn(
            req=req, history=history or [], on_event=on_event, cancel_event=cancel_event,
            assistant_msg_id=assistant_msg_id or f"{req.user_msg_id}_reply",
            ordered_blocks_out=ordered_blocks_out, execution_context=execution_context,
        ).run()

    def compact(self, *, session_id: str, branch_id: str, history: list[dict], model_id: Optional[str],
                on_event: Any, cancel_event: Optional[threading.Event] = None) -> Optional[dict]:
        return CodexCompaction(
            session_id=session_id, branch_id=branch_id, history=history or [],
            model_id=model_id, on_event=on_event, cancel_event=cancel_event,
        ).run()


def _launch_spec(model_id: Optional[str], machine: Any = None) -> tuple[list[str], dict[str, str], Optional[str]]:
    """Extra ``app-server`` arguments, environment, and the model id Codex is sent."""
    if not model_id or model_id.strip().lower() in _MODEL_DEFAULTS:
        return [], {}, None
    if model_id.startswith(GATEWAY_PREFIX):
        reference = model_id[len(GATEWAY_PREFIX):]
        try:
            from openprogram.models.gateway.launch import codex_launch
        except ImportError as exc:
            raise AppServerError(
                "Running OpenProgram's models in Codex needs the local model gateway, "
                "which this version does not have yet.") from exc
        if machine is None:
            args, env = codex_launch(reference)
        else:
            from openprogram.models.gateway.address import openai_base_url
            args, env = codex_launch(reference, base_url=machines.gateway_address(machine, openai_base_url()))
        return list(args), dict(env), reference
    return [], {}, model_id


def _fallback_session_cwd(
    session_id: str,
    branch_id: Optional[str] = None,
    *,
    record_cwd: Optional[str] = None,
) -> Optional[str]:
    """Fallback working directory from the thread record or ``imported_from.cwd``
    when the session sits in the default unbound project with no worktree."""
    import os

    candidates: list[Any] = []
    if record_cwd:
        candidates.append(record_cwd)
    try:
        from openprogram.runtime.context.session_database import default_db

        db = default_db()
        records = handoff.read_records(db, session_id, PROVIDER, "")
        if isinstance(records, dict):
            if branch_id and isinstance(records.get(branch_id), dict):
                candidates.append(records[branch_id].get("cwd"))
            for rec in records.values():
                if isinstance(rec, dict) and rec.get("cwd"):
                    candidates.append(rec.get("cwd"))
        get_meta = getattr(db, "get_session_meta", None)
        session_meta = (get_meta(session_id) if callable(get_meta) else db.get_session(session_id)) or {}
        imported = session_meta.get("imported_from")
        if isinstance(imported, dict) and imported.get("cwd"):
            candidates.append(imported.get("cwd"))
    except Exception:  # noqa: BLE001
        _log.debug("fallback cwd lookup skipped for %s", session_id, exc_info=True)
    for folder in candidates:
        if isinstance(folder, str) and folder and os.path.isdir(folder):
            return str(folder)
    return None


def _path_within_project(folder: str, project: Any) -> bool:
    from pathlib import Path

    try:
        target = Path(folder).expanduser().resolve()
    except (OSError, RuntimeError):
        return False
    roots: list[Any] = []
    if getattr(project, "path", None):
        roots.append(project.path)
    for extra in getattr(project, "source_folders", None) or ():
        if extra:
            roots.append(extra)
    for raw in roots:
        try:
            root = Path(str(raw)).expanduser().resolve()
        except (OSError, RuntimeError):
            continue
        if target == root or root in target.parents:
            return True
    return False


def _imported_codex_cwd(session_id: str, bound_project: Any) -> Optional[str]:
    """Return a Codex-imported session's original live ``imported_from.cwd`` when it is still
    in the local project it was auto-placed into (not manually moved to another project), so
    ``thread/resume`` does not overwrite Codex's original directory."""
    import os

    try:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.project import project_store as _projects

        if not _projects.folder_is_here(bound_project):
            return None
        db = default_db()
        get_meta = getattr(db, "get_session_meta", None)
        session_meta = (get_meta(session_id) if callable(get_meta) else db.get_session(session_id)) or {}
        imported = session_meta.get("imported_from")
        if not (isinstance(imported, dict) and imported.get("agent") == "codex"):
            return None
        folder = imported.get("cwd")
        if not (isinstance(folder, str) and folder and os.path.isdir(folder)):
            return None
        placed = imported.get("placed_project_id")
        project_id = getattr(bound_project, "id", None)
        if placed:
            if placed != project_id:
                return None
        elif not _path_within_project(folder, bound_project):
            return None
        return str(folder)
    except Exception:  # noqa: BLE001
        _log.debug("imported codex cwd lookup skipped for %s", session_id, exc_info=True)
        return None


def _workdir_for(
    session_id: str,
    branch_id: Optional[str],
    *,
    record_cwd: Optional[str] = None,
) -> str:
    import os

    resolved: Optional[str] = None
    has_worktree = False
    bound_project: Any = None
    try:
        from openprogram.runtime.conversation.session_settings.workdir import runtime_location_for
        from openprogram.state.store.project import project_store as _projects
        from openprogram.state.worktree.context import current_worktree_path

        loc = runtime_location_for(session_id, branch_id=branch_id)
        workdir = loc.get("workdir")
        if workdir:
            resolved = str(workdir)
        bound_project = _projects.project_for_session(session_id) if session_id else None
        has_worktree = bool(current_worktree_path() or loc.get("worktree") is not None)
    except Exception:  # noqa: BLE001 - the server's folder is never a conversation's
        _log.debug("workdir not resolved for %s", session_id, exc_info=True)

    if not has_worktree:
        has_explicit_project = bound_project is not None and not getattr(bound_project, "is_default", False)
        if not has_explicit_project:
            fallback = _fallback_session_cwd(session_id, branch_id, record_cwd=record_cwd)
            if fallback:
                return fallback
        else:
            preserved = _imported_codex_cwd(session_id, bound_project)
            if preserved:
                return preserved
    return resolved or os.path.expanduser("~")


def _leave_instructions_out(common: dict, session_id: str, branch_id: Optional[str], machine: Any) -> bool:
    """Whether the folder brings instruction files that the person has not agreed to: ``common``, the parameters that
    open a thread, leave them out then. While its settings or skills wait, the turn does not begin."""
    from openprogram.runtime.conversation.session_settings.workdir import runtime_location_for
    from openprogram.runtime.harnesses import folder_files
    cwd = common["cwd"]
    found = folder_files.require(PROVIDER, "Codex", cwd, machine, resumed=cwd != str(
        runtime_location_for(session_id, branch_id=branch_id).get("workdir")))
    if found is None or not any(item.kind == "instructions" for item in found.for_engine()):
        return False
    common["config"] = {**(common.get("config") or {}), "project_doc_max_bytes": 0}
    return True


def _there(machine: Any, model_id: Optional[str], cwd: str) -> dict[str, Any]:
    """What the pool takes for a process on ``machine`` (``start_app_server``); nothing for this computer."""
    if machine is None:
        return {}
    direct: tuple[str, ...] = ()
    if str(model_id or "").startswith(GATEWAY_PREFIX):
        from openprogram.models.gateway.address import openai_base_url
        direct = (machines.host_of(machines.gateway_address(machine, openai_base_url())),)
    return {"machine": machine, "cwd": cwd, "direct": direct}


def _invalid(error: Exception, model_id: Optional[str]):
    """The error of a turn whose Codex cannot run on its machine."""
    from openprogram.models.providers.failures.errors import ErrorReason
    return agent_failed("Codex", "codex", PROVIDER, error, model=model_id, reason=ErrorReason.INVALID_REQUEST)


def _listed_model_for(req: Any, model_id: Optional[str], machine: Any = None) -> Optional[dict]:
    """The listed model the turn runs: the branch's, or Codex's default one for Auto."""
    try:
        from openprogram.runtime.harnesses.models import cached_harness, harness_model
        listed = harness_model(PROVIDER, model_id, machine)
        if listed is None and str(model_id or "").strip().lower() in _MODEL_DEFAULTS:
            profile_model = _profile_model(req) if machine is None else None
            if profile_model:
                return harness_model(PROVIDER, profile_model)
            listed = next((m for m in (cached_harness(PROVIDER, machine) or {}).get("models") or []
                           if m.get("default")), None)
        return listed
    except Exception:  # noqa: BLE001 - an unread listing only loses the effort check
        return None


def _agent_for(req: Any, listed: Optional[dict], machine: Any = None) -> tuple[list[str], dict]:
    """The branch's Codex agent choice: launch arguments (a profile) and
    thread/turn parameters (a personality, for a model that takes one)."""
    from openprogram.runtime.harnesses import branch_setting
    choice = branch_setting(req, "harness_agent")
    kind, _, value = choice.partition(":") if isinstance(choice, str) else ("", "", "")
    args = ["-c", f"profile={json.dumps(value)}"] if kind == "profile" and value else []
    if listed is None or not listed.get("personality"):
        return args, {}
    if machine is not None and not (kind == "personality" and value):
        return args, {}  # its config.toml is on that machine, and says it to Codex there
    if args:
        return args, {"personality": _profile_personality(value) or _configured_personality()}
    if kind == "personality" and value:
        return [], {"personality": value}
    return [], {"personality": _configured_personality()}


#: For a thread that began while the folder's instruction files waited for the person's agreement.
_FOLDER_FILES_NOTE = ("The person has now agreed to the instruction files of this folder. Read the AGENTS.md files "
                      "that apply to the working directory and follow them from here on.")


def _is_active_writer_error(exc: AppServerError) -> bool:
    return "already has an active writer" in str(exc).lower()


def _is_missing_thread_error(exc: AppServerError, *, machine: Any = None) -> bool:
    """Whether Codex explicitly reported that the thread no longer exists (so starting a new
    thread with a handoff is appropriate). Transient errors, timeouts, and writer locks are
    NOT missing-thread errors and must never silently spawn an orphan thread."""
    text = str(exc).lower()
    if any(phrase in text for phrase in (
        "no rollout found",
        "thread not found",
        "session not found",
        "no conversation found",
    )):
        return True
    # On another machine OpenProgram never modifies Codex's files to switch providers; a thread
    # saved on an unconfigured provider there starts over with a handoff.
    if machine is not None:
        data = exc.data if isinstance(exc.data, dict) else {}
        if data.get("type") == "modelProviderNotConfigured" or (
            "model provider" in text and "not configured" in text
        ):
            return True
    return False


def _is_transient_resume_error(exc: AppServerError) -> bool:
    text = str(exc).lower()
    return _is_active_writer_error(exc) or any(
        phrase in text for phrase in ("database is locked", "sqlite", "disk i/o error", "temporarily unavailable")
    )


def _active_writer_error(thread_id: str) -> AppServerError:
    return AppServerError(
        f"Codex thread {thread_id} is currently open in another Codex app or CLI process "
        "(active writer lock) and cannot be resumed here yet. Close or switch away from "
        "this conversation in Codex / ChatGPT Desktop, then send the message again.",
        zh=f"Codex 对话 {thread_id} 当前正在另一个 Codex 应用或 CLI 进程中打开（存在活跃写入锁），"
           "暂时无法在这里继续。请在 Codex / ChatGPT 桌面端关闭或切换到其他对话后，再重新发送消息。",
    )


def _resume_thread(
    server: AppServer,
    thread_id: str,
    params: dict[str, Any],
    *,
    pool_key: str,
    cancel_event: threading.Event,
    machine: Any = None,
) -> Optional[bool]:
    """Resume ``thread_id`` on ``server``.

    Returns ``True`` when resumed, ``False`` when cancelled while waiting on a transient lock,
    or ``None`` when Codex reports the thread no longer exists. Any other failure (including a
    persistent active writer lock held by Codex / ChatGPT Desktop) raises ``AppServerError``
    so the caller never silently spawns an orphan thread or overwrites ``harness_threads``.
    """
    delays = (0.0, *RESUME_RETRY_DELAYS)
    last_exc: Optional[AppServerError] = None
    for attempt, delay in enumerate(delays):
        if delay > 0 and cancel_event.wait(delay):
            return False
        pool().wait_closed(pool_key, cancel_event, thread_id=thread_id)
        if cancel_event.is_set():
            return False
        try:
            server.request("thread/resume", {"threadId": thread_id, "excludeTurns": True, **params})
            return True
        except AppServerError as exc:
            if exc.exited:
                raise
            if _is_missing_thread_error(exc, machine=machine):
                _log.info("Codex thread %s no longer exists (%s); starting another", thread_id, exc)
                return None
            if _is_transient_resume_error(exc) and attempt + 1 < len(delays):
                last_exc = exc
                _log.debug(
                    "Codex thread %s resume blocked (%s); retrying (%d/%d)",
                    thread_id, exc, attempt + 1, len(delays) - 1,
                )
                continue
            if _is_active_writer_error(exc):
                _log.warning("Codex thread %s not resumed after retries: %s", thread_id, exc)
                raise _active_writer_error(thread_id) from exc
            _log.warning("Codex thread %s failed to resume: %s", thread_id, exc)
            raise
    if last_exc is not None:
        if _is_active_writer_error(last_exc):
            raise _active_writer_error(thread_id) from last_exc
        raise last_exc
    return False


def _fork_thread(
    server: AppServer,
    thread_id: str,
    common: dict[str, Any],
    *,
    machine: Any = None,
) -> Optional[str]:
    """Fork ``thread_id`` on ``server``; returns the new thread id, or ``None`` only when the
    source thread no longer exists or this Codex CLI does not implement ``thread/fork``."""
    params = {"threadId": thread_id, "excludeTurns": True, **common}
    try:
        answer = server.request("thread/fork", params)
    except AppServerError as exc:
        if exc.exited:
            raise
        if "excludeturns" in str(exc).lower():
            params.pop("excludeTurns", None)
            try:
                answer = server.request("thread/fork", params)
            except AppServerError as retry_exc:
                if retry_exc.exited:
                    raise
                exc = retry_exc
            else:
                return ((answer or {}).get("thread") or {}).get("id")
        if _is_missing_thread_error(exc, machine=machine) or exc.code == -32601 or "unknown thread/fork" in str(exc).lower():
            _log.info("Codex thread %s not forked (%s); starting another", thread_id, exc)
            return None
        _log.warning("Codex thread %s failed to fork: %s", thread_id, exc)
        raise
    return ((answer or {}).get("thread") or {}).get("id")


class CodexTurn(HarnessTurn):
    """The state of one turn: the frames sent, the blocks kept, the usage counted."""

    def __init__(self, *, req, history, on_event, cancel_event, assistant_msg_id,
                 ordered_blocks_out, execution_context) -> None:
        super().__init__(req=req, history=history, on_event=on_event, cancel_event=cancel_event,
                         assistant_msg_id=assistant_msg_id, ordered_blocks_out=ordered_blocks_out,
                         execution_context=execution_context)
        self.messages: "queue.Queue[dict]" = queue.Queue()
        self._last_token_total: dict | None = None
        self.thread_id: Optional[str] = None
        self.turn_id: Optional[str] = None
        #: Every Codex turn this one started (a steer that became a followup starts another).
        self.turn_ids: list[str] = []
        self.base_seen: Optional[str] = None  # the last message the thread holds, before this turn
        #: The thread this turn writes into while it runs, for the app sync to wait on.
        self.marked: Optional[tuple[str, str]] = None
        self.items: dict[str, dict] = {}
        self.resolved_requests: set[str] = set()  # Codex settled them itself (``serverRequest/resolved``)
        self.streamed: set[str] = set()
        self.text_item: Optional[str] = None
        self.plan_updates = 0
        self.followups: list[list[dict]] = []
        self.followup_ids: list[str] = []  # the steering messages the follow-up turn carries
        self.held_id: Optional[str] = None  # the last message Codex took this turn
        self.pending_ids: list[str] = []  # steering messages waiting for a follow-up turn
        self.last_error: Optional[dict] = None
        self.context_window = DEFAULT_CONTEXT_WINDOW
        self.server: Optional[AppServer] = None
        #: The machine Codex runs on, or None for this computer (``harnesses.machine``).
        self.machine = machines.of_turn(req, PROVIDER, self.model_id)
        self.thread_key = handoff.thread_key(req, history)
        self.pool_key = f"{req.session_id}:{self.thread_key}"
        self._record_cwd: Optional[str] = None
        self._last_cwd: Optional[str] = None

    # -- frames and blocks ------------------------------------------------

    def _add_text(self, kind: str, delta: str) -> None:
        if not delta:
            return
        last = self.blocks[-1] if self.blocks else None
        if last is not None and last.get("type") == kind:
            last["text"] += delta
        else:
            block = {"type": kind, "text": delta}
            if self._round_start():
                block["round_start"] = True
            self.blocks.append(block)
        self._emit({"type": kind, "text": delta})

    def _text_delta(self, item_id: str, delta: str) -> None:
        if self.text_item != item_id:
            last = self.blocks[-1] if self.blocks else None
            # Two messages in a row are two passages.
            if (self.text_item is not None and last is not None and last.get("type") == "text"
                    and last["text"] and not last["text"][-1].isspace() and delta and not delta[0].isspace()):
                delta = "\n\n" + delta
            self.text_item = item_id
        self.streamed.add(item_id)
        self._add_text("text", delta)

    def _start_item(self, item_id: str, card: codex_items.ItemCard) -> None:
        if item_id not in self.open_cards:
            self._start_card(item_id, card.tool, card.arguments, provider_executed=card.provider_executed)
            self.text_item = None

    def _plan(self, plan: list, explanation: Optional[str]) -> None:
        self.plan_updates += 1
        call_id = f"plan-{self.turn_id or 'turn'}-{self.plan_updates}"
        card = codex_items.ItemCard("todo_write", codex_items.plan_input(plan, explanation))
        self._start_item(call_id, card)
        self._end_card(call_id, codex_items.plan_text(plan), False, "completed")

    def _usage(self, token_usage: dict) -> None:
        last = token_usage.get("last") or {}
        window = token_usage.get("modelContextWindow")
        if isinstance(window, int) and window > 0:
            self.context_window = window
        if not isinstance(last, dict):
            return

        def count(key: str) -> int | None:
            value = last.get(key)
            return value if type(value) is int and value >= 0 else None

        prompt = count("inputTokens")
        output = count("outputTokens")
        if prompt is None and output is None:
            return
        # A thread can repeat the same cumulative notification. Equal
        # per-call usage on two distinct requests is still counted twice.
        total = token_usage.get("total")
        if isinstance(total, dict) and total:
            if self._last_token_total == total:
                return
            self._last_token_total = dict(total)
        cached = count("cachedInputTokens") or 0
        written = count("cacheWriteInputTokens") or 0
        from openprogram.runtime.harnesses.usage import add_counts

        add_counts(
            self.usage, input_tokens=max(0, prompt - cached - written) if prompt is not None else None,
            cache_read_tokens=count("cachedInputTokens"), cache_write_tokens=count("cacheWriteInputTokens"),
            output_tokens=output,
        )
        prompt, output = prompt or 0, output or 0
        self.usage["provider_request_count"] += 1
        self.usage["agent_iteration_count"] += 1
        self.usage["context_tokens"] = prompt
        self.on_event({"type": "chat_response", "data": {
            "type": "context_usage", "session_id": self.req.session_id, "msg_id": self.req.user_msg_id,
            "usage": {"input_tokens": max(0, prompt - cached - written), "output_tokens": output,
                      "cache_read_tokens": cached, "cache_write_tokens": written},
            "model": f"{PROVIDER}/{self.model_id}" if self.model_id else PROVIDER,
            "context_window": self.context_window,
        }})

    # -- setup ------------------------------------------------------------

    def _cwd(self) -> str:
        cwd = _workdir_for(
            self.req.session_id,
            getattr(self.req, "branch_id", None) or self.thread_key,
            record_cwd=self._record_cwd,
        )
        self._last_cwd = cwd
        return cwd

    def _launch(self) -> tuple[list[str], dict[str, str], Optional[str]]:
        """Extra ``app-server`` arguments, environment, and the model id Codex is sent."""
        from openprogram.runtime.harnesses import host_tools
        args, env, model = _launch_spec(self.model_id, self.machine)
        access = host_tools.current()
        if access is not None:
            own_args, own_env = access.codex_launch()
            args, env = [*args, *own_args], {**env, **own_env}
        return args, env, model

    def _listed_model(self) -> Optional[dict]:
        """The listed model the turn runs: the branch's, or Codex's default one for Auto."""
        return _listed_model_for(self.req, self.model_id, self.machine)

    def _supported_efforts(self) -> Optional[list[str]]:
        if str(self.model_id or "").startswith(GATEWAY_PREFIX):
            # An OpenProgram model run through Codex: the gateway maps every level for it,
            # clamping models without ``ultra`` or ``persistent`` down the ladder in thinking_spec.
            return ["none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra", "persistent"]
        model = self._listed_model()
        return list(model.get("efforts") or []) if model else None

    def _default_effort(self) -> Optional[str]:
        """The model's own effort, sent for Auto so one set earlier on the thread does not stay."""
        model = str(self.model_id or "")
        if model.startswith(GATEWAY_PREFIX):
            provider, _, inner = model[len(GATEWAY_PREFIX):].partition("/")
            try:
                from openprogram.runtime.harnesses.thinking_effort import get_thinking_config_for_model
                default = get_thinking_config_for_model(provider, inner).get("default")
            except Exception:  # noqa: BLE001 - the gateway then uses the model's default
                default = None
            return codex_effort(default, self._supported_efforts()) if default else None
        listed = self._listed_model()
        if listed is None:
            return "medium"  # Codex not read yet: its usual default, which every model takes
        return listed.get("default_effort") if listed.get("efforts") else None

    def _agent(self) -> tuple[list[str], dict]:
        """The branch's Codex agent choice: launch arguments (a profile) and
        thread/turn parameters (a personality, for a model that takes one)."""
        return _agent_for(self.req, self._listed_model(), self.machine)

    def _thread(self, server: AppServer, fresh: bool, model: Optional[str], cwd: str,
                settings: dict) -> Optional[str]:
        """Open the branch's thread; returns the handoff for its first input, if any."""
        from openprogram.runtime.context.session_database import default_db

        db = default_db()
        key = self.thread_key
        records = handoff.read_records(db, self.req.session_id, PROVIDER, machines.id_of(self.machine))
        plan = handoff.plan_thread(records, key, self.history, getattr(self.req, "user_text", None))
        own = records.get(key) if isinstance(records, dict) else None
        if (plan.action == "start" and isinstance(own, dict) and own.get("thread_id")
                and not own.get("seen") and not own.get("shared")):
            # The branch's thread never finished a turn (its first message was stopped or
            # failed): it goes on there, told everything said since.
            plan = handoff.ThreadPlan("resume", own["thread_id"], list(self.history))
        common = {"cwd": cwd, "approvalPolicy": settings["approvalPolicy"], "sandbox": settings["sandbox"],
                  "approvalsReviewer": settings["approvalsReviewer"], **settings.get("extra", {})}
        if model:
            common["model"] = model
        if (db.get_session(self.req.session_id) or {}).get("private"):
            # Codex's own memory neither reads into a private conversation nor learns from it.
            common["config"] = {**(common.get("config") or {}), "memories.use_memories": False,
                                "memories.generate_memories": False}
        files_off = _leave_instructions_out(common, self.req.session_id, getattr(self.req, "branch_id", None), self.machine)
        loaded: set = server.__dict__.setdefault("loaded_threads", set())
        loaded_at: dict = server.__dict__.setdefault("loaded_at", {})
        note: Optional[str] = None
        thread_id: Optional[str] = None
        if plan.action == "resume":
            thread_id = plan.thread_id
            now_on = not files_off and bool((own or {}).get("folder_files_off"))
            if thread_id in loaded and not fresh and (
                    now_on or _synced_since(records, thread_id, loaded_at.get(thread_id, 0))):
                # The Codex app added turns since this process read the thread, or
                # the person agreed to the folder's files: the resume reads both again.
                try:
                    server.request("thread/unsubscribe", {"threadId": thread_id})
                except AppServerError as exc:
                    if exc.exited:
                        raise
                loaded.discard(thread_id)
            if fresh or thread_id not in loaded:
                resumed = _resume_provider(self.machine, thread_id, model)
                try:
                    outcome = _resume_thread(
                        server,
                        str(thread_id),
                        {**resumed, **common},
                        pool_key=self.pool_key,
                        cancel_event=self.cancel_event,
                        machine=self.machine,
                    )
                except AppServerError:
                    # If this branch already owns the thread, record retry metadata (without
                    # advancing ``seen``) so a UI retry on a new sibling branch resumes the
                    # existing thread once unlocked instead of forking it.
                    if (isinstance(own, dict) and own.get("thread_id") == thread_id
                            and not own.get("shared") and own.get("own_turns")):
                        handoff.write_record(
                            db, self.req.session_id, PROVIDER, key,
                            handoff.retry_record(self.history, getattr(self.req, "user_text", None)),
                        )
                    raise
                if outcome is False:
                    return None  # cancelled while waiting on a transient writer lock
                if outcome is None:
                    thread_id, plan = None, handoff.ThreadPlan("start", missed=list(self.history))
            note = handoff.handoff_text(plan.missed) if thread_id else None
            if thread_id and now_on:
                # A resumed thread keeps the instructions it began with.
                note = "\n\n".join(part for part in (note, _FOLDER_FILES_NOTE) if part)
        elif plan.action == "fork":
            thread_id = _fork_thread(server, str(plan.thread_id), common, machine=self.machine)
            if not thread_id:
                plan = handoff.ThreadPlan("start", missed=list(self.history))
        if thread_id is None:
            instructions = handoff.handoff_text(plan.missed)
            answer = server.request("thread/start", {
                **common, **({"developerInstructions": instructions} if instructions else {}),
            })
            thread_id = ((answer or {}).get("thread") or {}).get("id")
            if not thread_id:
                raise AppServerError("Codex did not start a thread", zh="Codex 没有开始对话")
        if thread_id not in loaded:
            loaded_at[thread_id] = time.time()
        loaded.add(thread_id)
        self.thread_id = thread_id
        # What the thread holds of the conversation before this turn: a new thread got all of it
        # with its instructions; a resumed one what came before the handoff it has yet to read.
        if plan.action == "start":
            self.base_seen = str(self.history[-1].get("id") or "") or None if self.history else None
        else:
            self.base_seen = handoff.resumed_position(self.history, plan)
        # The record starts where the thread is, so a turn that ends before Codex begins
        # leaves it resumable from there.
        # A thread resumed from this branch's own record already has its position (a sync may
        # even have moved it since); one taken up from another record gets it here.
        own_thread = (records.get(key) or {}).get("thread_id") if isinstance(records, dict) else None
        start_seen = self.base_seen if plan.action != "resume" or own_thread != thread_id else None
        self._record_cwd = cwd
        handoff.write_record(db, self.req.session_id, PROVIDER, key,
                             {"thread_id": thread_id, "cwd": cwd, **({"seen": start_seen} if start_seen else {}),
                              **({"folder_files_off": files_off} if files_off or (own or {}).get("folder_files_off") else {}),
                              **({"machine": self.machine.id} if self.machine is not None else {})})
        return note

    def _input(self, note: Optional[str]) -> list[dict]:
        from openprogram.state.authority import render_outside_input
        image_entries: list[dict] = []
        for attachment in self.req.attachments or []:
            if self.machine is not None:
                url = _image_url(attachment)
                if url:
                    image_entries.append({"type": "image", "url": url})
                continue
            path = _image_file(attachment, self.req.session_id)
            if path:
                image_entries.append({"type": "localImage", "path": path})
        raw_text = machines.message_text(self.req, self.machine, strip_images=bool(image_entries))
        # Anyone but the local owner goes in the speaker envelope; a failure here must
        # not send their words as the owner's, so it is not caught.
        text = handoff.with_outside_notes(self.req, render_outside_input(self.req, raw_text))
        entries: list[dict] = []
        if note:
            entries.append({"type": "text", "text": note})
        entries.append({"type": "text", "text": text})
        entries.extend(image_entries)
        return entries

    def _resolve_thread_key(self) -> None:
        """Align omitted ``req.branch_id`` and sole ``active_branch_id`` onto the same branch
        thread record so CLI/API and Web/Desktop turns do not fork each other."""
        if self.thread_key.startswith("agent:"):
            return
        try:
            from openprogram.runtime.context.session_database import default_db

            db = default_db()
            records = handoff.read_records(db, self.req.session_id, PROVIDER, machines.id_of(self.machine))
            resolved = handoff.resolve_thread_key(db, self.req, self.history, records)
            if resolved != self.thread_key:
                self.thread_key = resolved
                self.pool_key = f"{self.req.session_id}:{self.thread_key}"
        except Exception:  # noqa: BLE001 - keep default key on lookup error
            _log.debug("Codex thread key resolution skipped for %s", self.req.session_id, exc_info=True)

    # -- the turn ---------------------------------------------------------

    def run(self) -> tuple[str, dict, list[dict]]:
        self._resolve_thread_key()
        try:
            extra_args, env, model = self._launch()
        except machines.MachineAgentError as exc:
            raise _invalid(exc, self.model_id) from exc
        agent_args, agent_params = self._agent()
        pool().wait_closed(self.pool_key, self.cancel_event)
        if self.cancel_event.is_set():
            return "", self.usage, self.tool_calls  # stopped before it started
        try:
            server, fresh = pool().acquire(self.pool_key, extra_args=[*extra_args, *agent_args], env=env,
                                           **_there(self.machine, self.model_id, self._cwd() if self.machine else ""))
        except (AppServerError, machines.MachineAgentError) as exc:
            if self.machine is None:
                raise
            raise _invalid(exc, self.model_id) from exc
        self.server = server
        if fresh:
            rate_limits.watch(server)
        unlisten = server.listen(self._listen)
        crashed = False
        finished = False
        try:
            cwd = self._cwd()
            settings = permission_settings(getattr(self.req, "permission_mode", None))
            note = self._thread(server, fresh, model, cwd, {**settings, "extra": agent_params})
            if self.thread_id is None and self.cancel_event.is_set():
                return "", self.usage, self.tool_calls
            # The app sync leaves the thread alone while this turn writes into it.
            self.marked = (PROVIDER, str(self.thread_id))
            handoff.enter_running(self.marked)
            # An effort stays with the thread: Auto asks for the model's own again.
            effort = codex_effort(getattr(self.req, "thinking_effort", None), self._supported_efforts()) \
                or self._default_effort()
            inputs = self._input(note)
            while True:
                params = {"threadId": self.thread_id, "input": inputs, "cwd": cwd,
                          "approvalPolicy": settings["approvalPolicy"],
                          "approvalsReviewer": settings["approvalsReviewer"],
                          "sandboxPolicy": settings["sandboxPolicy"], **agent_params}
                if model:
                    params["model"] = model
                if effort:
                    params["effort"] = effort
                self.turn_id = None
                if self.cancel_event.is_set():
                    break
                turn_files.ready(cwd)
                answer = server.request("turn/start", params)
                self.turn_id = self.turn_id or ((answer or {}).get("turn") or {}).get("id")
                self._note_turn()
                self.held_id = (self.followup_ids or [None])[-1] or self.held_id or self.req.user_msg_id
                self.followup_ids = []
                completed = self._drain()
                if completed is None:  # stopped
                    break
                status = completed.get("status")
                if status == "failed":
                    raise _turn_error(completed.get("error") or self.last_error, self.model_id, server, self.machine)
                if status == "interrupted" or self.cancel_event.is_set() or not self.followups:
                    break
                inputs = [entry for followup in self.followups for entry in followup]
                self.followups.clear()
                self.followup_ids = self.pending_ids
                self.pending_ids = []
            finished = True
        except AppServerError as exc:
            crashed = exc.exited or not server.alive
            if self.cancel_event.is_set() and crashed:
                finished = True  # stopped by ending the process; the reply so far is kept
            else:
                if not crashed:
                    raise agent_failed("Codex", "codex", PROVIDER, exc, model=self.model_id,
                                       machine=self.machine) from exc
                from openprogram.models.providers.failures.errors import ErrorReason, LLMError
                raise LLMError(**stopped("Codex", *server.stderr_tail().splitlines()[-1:]),
                               reason=ErrorReason.PROVIDER_INTERNAL, provider=PROVIDER, model=self.model_id) from exc
        finally:
            unlisten()
            if self.open_cards and server.alive:
                turn_files.goes_on()  # A command Codex keeps in its background.
            self._close_cards()
            if crashed or not server.alive:
                pool().discard(self.pool_key, server)
            else:
                pool().release(self.pool_key, server)
            # The turns it started are the thread's, though it failed; a failed turn
            # leaves no reply the thread saw, so the next one tells it.
            self._remember_seen(finished)
            if self.marked:
                handoff.leave_running(self.marked)
        from openprogram.state.messages.reply_text import reply_text
        return reply_text(self.blocks).strip(), self.usage, self.tool_calls

    def _note_turn(self) -> None:
        if self.turn_id and self.turn_id not in self.turn_ids:
            self.turn_ids.append(self.turn_id)

    def _remember_seen(self, finished: bool = True) -> None:
        if not self.thread_id or not (finished or self.turn_ids):
            return
        try:
            from openprogram.runtime.context.session_database import default_db
            db = default_db()
            key = self.thread_key
            records = handoff.read_records(db, self.req.session_id, PROVIDER, machines.id_of(self.machine))
            own = list((records.get(key) or {}).get("own_turns") or [])
            own = (own + [t for t in self.turn_ids if t not in own])[-_OWN_TURNS_KEPT:]
            values: dict = {
                "thread_id": self.thread_id,
                "own_turns": own,
                **({"cwd": self._last_cwd} if self._last_cwd else {}),
            }
            # Seen only once Codex began a turn: a message stopped before it reached the
            # thread goes in with the next turn's handoff.
            if not finished and self.turn_ids and self.held_id:
                # Codex took the message (and any sent mid-turn), then the turn failed: the
                # thread holds them, so the next turn hands over only what follows. ``prior``
                # is where it was before, for a retry of the message (a new id) to go on there.
                values.update(handoff.held_record(self.history, str(self.held_id),
                                                  getattr(self.req, "user_text", None)))
            elif not (finished and self.turn_ids) and self.base_seen:
                # Stopped before Codex began, or failed: the next turn resumes from where the
                # thread was and hands this message over again.
                values["seen"] = self.base_seen
            if finished and self.turn_ids:
                values.update({"seen": self.assistant_msg_id, "at": time.time(),
                               **({"last_turn_id": self.turn_id} if self.turn_id else {})})
            handoff.write_record(db, self.req.session_id, PROVIDER, key, values)
        except Exception:  # noqa: BLE001 - the next turn hands off what it cannot tell
            _log.warning("Codex thread record not kept for %s", self.req.session_id, exc_info=True)

    def _listen(self, message: dict) -> bool:
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        thread = params.get("threadId")
        if thread and self.thread_id and thread != self.thread_id:
            return False
        method = message.get("method")
        if method == "serverRequest/resolved" and "requestId" in params:
            # Settled elsewhere (the turn was interrupted in the Codex app): its card is taken back.
            self.resolved_requests.add(str(params["requestId"]))
        if "id" in message and method not in _ANSWERED_REQUESTS:
            return False  # the client's default answer
        self.messages.put(message)
        return True

    def _drain(self) -> Optional[dict]:
        """Handle Codex's messages until the turn completes; None when it was stopped."""
        stop_seen: Optional[float] = None
        interrupted = False
        next_steer = time.monotonic()
        while True:
            if self.cancel_event.is_set():
                stop_seen = stop_seen or time.monotonic()
                if not interrupted and self.turn_id:
                    # Sent once the turn has an id, however early the Stop came.
                    interrupted = True
                    try:
                        assert self.server is not None
                        self.server.request("turn/interrupt", {"threadId": self.thread_id, "turnId": self.turn_id},
                                            timeout=INTERRUPT_GRACE_SECONDS)
                    except AppServerError:
                        _log.debug("Codex interrupt not answered", exc_info=True)
                if time.monotonic() - stop_seen > INTERRUPT_GRACE_SECONDS:
                    # Codex did not end the turn: stop its process and what it runs.
                    assert self.server is not None
                    self.server.kill()
                    return None
            elif self.turn_id and time.monotonic() >= next_steer:
                next_steer = time.monotonic() + STEER_POLL_SECONDS
                self._steer()
            try:
                message = self.messages.get(timeout=0.1)
            except queue.Empty:
                continue
            completed = self._handle(message)
            if completed is not None:
                if (interrupted and completed.get("id") == self.turn_id
                        and completed.get("status") == "interrupted"):
                    self.usage["cancellation"] = "acknowledged"
                return None if (self.cancel_event.is_set() and completed.get("status") != "failed") else completed

    def _handle(self, message: dict) -> Optional[dict]:
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "openprogram/exited":
            raise AppServerError("Codex stopped", exited=True)
        if "id" in message:
            self._answer(message)
            return None
        if method == "turn/started":
            self.turn_id = self.turn_id or (params.get("turn") or {}).get("id")
            self._note_turn()
        elif method == "item/agentMessage/delta":
            self._text_delta(str(params.get("itemId") or ""), str(params.get("delta") or ""))
        elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
            item_id = str(params.get("itemId") or "")
            kind = "summary" if method.endswith("summaryTextDelta") else "raw"
            first = self.items.setdefault(item_id, {}).setdefault("reasoning", kind)
            if first == kind:
                self.streamed.add(item_id)
                self.text_item = None
                self._add_text("thinking", str(params.get("delta") or ""))
        elif method == "item/reasoning/summaryPartAdded":
            item_id = str(params.get("itemId") or "")
            if item_id in self.streamed:
                self._add_text("thinking", "\n\n")
        elif method == "item/started":
            self._item_started(params.get("item") or {})
        elif method == "item/commandExecution/outputDelta":
            item_id = str(params.get("itemId") or "")
            if item_id in self.open_cards:
                self.written.setdefault(item_id, []).append(str(params.get("delta") or ""))
        elif method == "item/completed":
            self._item_completed(params.get("item") or {})
        elif method == "turn/plan/updated":
            self._plan(list(params.get("plan") or []), params.get("explanation"))
        elif method == "thread/tokenUsage/updated":
            if self.turn_id and params.get("turnId") and params["turnId"] != self.turn_id:
                return None
            token_usage = params.get("tokenUsage")
            if isinstance(token_usage, dict):
                self._usage(token_usage)
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            if self.turn_id and turn.get("id") and turn["id"] != self.turn_id:
                return None
            return turn
        elif method == "error":
            if not params.get("willRetry"):
                self.last_error = params.get("error") or {}
        return None

    def _item_started(self, item: dict) -> None:
        item_id = str(item.get("id") or "")
        if not item_id:
            return
        self.items.setdefault(item_id, {})["item"] = item
        card = codex_items.card_for(item)
        if card is not None:
            self._start_item(item_id, card)

    def _item_completed(self, item: dict) -> None:
        item_id = str(item.get("id") or "")
        kind = item.get("type")
        if kind == "agentMessage":
            if item_id not in self.streamed:
                self._text_delta(item_id, str(item.get("text") or ""))
            return
        if kind == "reasoning":
            if item_id not in self.streamed:
                self.text_item = None
                self._add_text("thinking", codex_items.reasoning_text(item))
            return
        card = codex_items.card_for(item)
        if card is None or not item_id:
            return
        result, is_error, outcome = codex_items.result_of(item)
        self._start_item(item_id, card)
        if outcome == "completed" or kind == "commandExecution" and outcome != "not_started":
            self.refused.pop(item_id, None)  # the command ran, and what was declined is a part of it
        elif outcome == "not_started" and self.refused.get(item_id) is None and not self.cancel_event.is_set():
            from openprogram.runtime.permissions.refusal import outside_agent
            self.refused[item_id] = outside_agent(card.tool, card.arguments, "AGENT_DENIED")
        if card.provider_executed:
            self.open_cards[item_id]["input"] = card.input
        self._end_card(item_id, result, is_error, outcome)

    # -- Codex's requests -------------------------------------------------

    def _answer(self, message: dict) -> None:
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        assert self.server is not None
        from openprogram.runtime.permissions.approvals.live import ask_live_approval, live_owner_from

        owner = live_owner_from(self.execution_context, self.req.session_id, "codex")
        if method == "item/tool/requestUserInput":
            self._ask_questions(owner, message["id"], params)
            return
        if method == "item/permissions/requestApproval":
            self._ask_permissions(owner, message["id"], params)
            return
        if owner is None:
            self.server.respond(message["id"], {"decision": "decline"})
            return
        item_id = str(params.get("itemId") or "")
        started = (self.items.get(item_id) or {}).get("item") or {}
        reason = str(params.get("reason") or "")
        if method == "item/commandExecution/requestApproval":
            command = codex_items.shown_command(params.get("command") or started.get("command"))
            tool, arguments = "bash", {"command": command,
                                       **({"workdir": params["cwd"]} if params.get("cwd") else {})}
        else:
            changes = started.get("changes") or []
            arguments = {"input": codex_items.patch_envelope(changes)}
            paths = [str(c.get("path")) for c in changes if isinstance(c, dict) and c.get("path")]
            if paths:
                arguments["path"] = paths[0]
            tool = "apply_patch"
        from openprogram.runtime.harnesses.permissions import allowed_now, live_verdict
        verdict = live_verdict(self.req, tool=tool, arguments=arguments)
        if verdict.outcome != "ask":
            # Codex asks when its own reviewer did not take the call, or the mode
            # was changed mid-turn: the mode chosen here answers, not the person.
            if verdict.refusal is not None:
                self.refused[item_id] = verdict.refusal
            self.server.respond(message["id"], {"decision": "accept" if verdict.outcome == "allow" else "decline"})
            return
        decision = self.ask(
            ask_live_approval, owner, item_id, tool=tool, arguments=arguments,
            reason=reason, write_root=str(params.get("grantRoot") or "") if tool == "apply_patch" else "",
            allowed_scopes=("once", "session"),
            ended=self._gone(message["id"]), allowed_now=allowed_now(self.req, tool=tool, arguments=arguments),
        )
        if str(message["id"]) in self.resolved_requests:
            self.refused.pop(item_id, None)  # it says itself how the item ends
            return  # Codex settled it itself
        if decision.allowed:
            answer = "acceptForSession" if decision.scope in ("session", "always") else "accept"
        elif decision.outcome == "deny":
            from openprogram.runtime.permissions.refusal import declined
            self.refused[item_id] = declined(tool, arguments, note=decision.note)
            answer = "decline"
        else:
            answer = "cancel"
        self.server.respond(message["id"], {"decision": answer})

    def _gone(self, request_id: Any):
        """Whether a request waiting on the person is gone: Codex stopped, or settled it itself."""
        server = self.server
        return lambda: server is None or not server.alive or str(request_id) in self.resolved_requests

    def _ask_questions(self, owner, request_id: Any, params: dict) -> None:
        """Codex's questions on OpenProgram's question card; answers go back by question id."""
        from openprogram.runtime.permissions.approvals.live import ask_live_questions
        from openprogram.runtime.permissions.attended import stepped_away
        assert self.server is not None
        # A secret (a token, a password) is never put on a card that keeps its answer.
        asked = [q for q in params.get("questions") or []
                 if isinstance(q, dict) and q.get("id") and q.get("question") and not q.get("isSecret")]
        if owner is None or not asked or stepped_away(self.req.session_id):
            self.server.respond(request_id, {"answers": {}})  # no one to ask: Codex goes on without
            return
        cards = [{
            "prompt": "\n".join([str(q["question"]), *(f"  • {o['label']}: {o['description']}"
                                                       for o in q.get("options") or []
                                                       if isinstance(o, dict) and o.get("label") and o.get("description"))]),
            "question_title": str(q["question"]),
            "options": [str(o["label"]) for o in q.get("options") or [] if isinstance(o, dict) and o.get("label")],
            "option_descriptions": {str(o["label"]): str(o["description"]) for o in q.get("options") or []
                                    if isinstance(o, dict) and o.get("label") and o.get("description")},
            "multi": False, "allow_custom": bool(q.get("isOther")) or not q.get("options"),
        } for q in asked]
        reply = ask_live_questions(owner, cards, publish=self.on_event, cancel_event=self.cancel_event,
                                   ended=self._gone(request_id))
        if str(request_id) in self.resolved_requests:
            return  # Codex settled it itself
        answers: dict = {}
        if reply.outcome == "answered":
            for q, a in zip(asked, reply.value):
                picked = [str(x) for x in a] if isinstance(a, list) else [str(a)]
                answers[str(q["id"])] = {"answers": [p for p in picked if p]}
        elif reply.outcome == "declined" and reply.value:
            answers[str(asked[0]["id"])] = {"answers": [str(reply.value)]}  # what the person wrote instead
        self.server.respond(request_id, {"answers": answers})

    def _ask_permissions(self, owner, request_id: Any, params: dict) -> None:
        """More access than the sandbox gives (network, folders): asked like any approval."""
        from openprogram.runtime.permissions.approvals.live import ask_live_approval
        assert self.server is not None
        wanted = {k: v for k, v in (params.get("permissions") or {}).items() if v}
        refused = {"permissions": {}, "scope": "turn"}
        if owner is None or not wanted:
            self.server.respond(request_id, refused)
            return
        from openprogram.runtime.harnesses.permissions import allowed_now, current_request, has_deny_rules
        current = current_request(self.req)
        if str(getattr(current, "permission_mode", "")) == "bypass" and not has_deny_rules(current):
            # Bypass chosen mid-turn: the sandbox this turn started with is still in force.
            self.server.respond(request_id, {"permissions": wanted, "scope": "turn"})
            return
        decision = ask_live_approval(
            owner, tool=MORE_ACCESS, arguments=wanted,
            reason=str(params.get("reason") or ""), allowed_scopes=("once", "session"),
            publish=self.on_event, cancel_event=self.cancel_event, ended=self._gone(request_id),
            allowed_now=allowed_now(self.req, tool=MORE_ACCESS, arguments=wanted),
            call=(self.assistant_msg_id, str(params.get("itemId") or "")),
        )
        if str(request_id) in self.resolved_requests:
            return  # Codex settled it itself
        if decision.allowed:
            self.server.respond(request_id, {"permissions": wanted,
                                             "scope": "session" if decision.scope in ("session", "always") else "turn"})
        else:
            self.server.respond(request_id, refused)

    # -- steering ---------------------------------------------------------

    def _steer(self) -> None:
        for steer in steering.taken(self.req, self.execution_context, assistant_msg_id=self.assistant_msg_id,
                                    blocks=self.blocks, on_event=self.on_event):
            self.text_item = None
            if self.machine is None:
                images = [{"type": "localImage", "path": str(image["path"])} for image in steer.images]
            else:
                urls = (_image_url({**image, "type": "image"}) for image in steer.images)
                images = [{"type": "image", "url": url} for url in urls if url]
            text = machines.message_text(self.req, self.machine, strip_images=bool(images), text=steer.text)
            entries = [{"type": "text", "text": text}, *images]
            try:
                assert self.server is not None
                self.server.request("turn/steer", {"threadId": self.thread_id,
                                                   "expectedTurnId": self.turn_id, "input": entries})
                self.held_id = steer.message_id
            except AppServerError as exc:
                if exc.exited:
                    raise
                # The turn ended meanwhile: the steer starts the next one.
                self.followups.append(entries)
                self.pending_ids.append(steer.message_id)


#: The name on the card of a request for more access than the sandbox gives.
tool_profiles.register(MORE_ACCESS, tool_profiles.ToolProfile(danger=lambda _args: "access beyond the sandbox"))

#: Codex's requests this engine answers itself; the rest get the client's default answer.
_ANSWERED_REQUESTS = frozenset({"item/commandExecution/requestApproval", "item/fileChange/requestApproval",
                                "item/permissions/requestApproval", "item/tool/requestUserInput"})


class CodexCompaction:
    """Compacts an existing Codex thread via ``thread/compact/start``."""

    def __init__(self, *, session_id: str, branch_id: str, history: list[dict],
                 model_id: Optional[str], on_event: Any,
                 cancel_event: Optional[threading.Event] = None) -> None:
        self.session_id = session_id
        self._explicit_branch = bool(branch_id)
        self.branch_id = branch_id or "main"
        self.history = history
        self.model_id = model_id
        self.on_event = on_event or (lambda _ev: None)
        self.cancel_event = cancel_event or threading.Event()
        self.req = SimpleNamespace(
            session_id=session_id,
            branch_id=self.branch_id,
            model_override=f"{PROVIDER}/{model_id}" if model_id else PROVIDER,
        )
        self.pool_key = f"{session_id}:{self.branch_id}"
        self.messages: "queue.Queue[dict]" = queue.Queue()
        self.server: Optional[AppServer] = None
        self.thread_id: Optional[str] = None
        self.turn_id: Optional[str] = None
        self.marked: Optional[tuple[str, str]] = None
        self.compacting = False
        self.last_error: Optional[dict] = None
        self.latest_context_tokens = 0
        self.context_window = DEFAULT_CONTEXT_WINDOW

    def _tokens_before(self, sess: dict) -> tuple[int, bool]:
        """Return ``(tokens_before, from_recorded_usage)`` for pre-compaction context size."""
        usage = sess.get("_usage") or {}
        if isinstance(usage, str):
            try:
                usage = json.loads(usage)
            except ValueError:
                usage = {}
        if isinstance(usage, dict):
            prompt = int(usage.get("last_prompt_tokens") or 0) + int(usage.get("last_cache_read_tokens") or 0)
            if prompt > 0:
                return prompt, True
        try:
            from openprogram.runtime.context.token_accounting.session_stats import estimate_total_used
            total, _ = estimate_total_used(self.session_id, sess.get("head_id"))
            if total > 0:
                return int(total), False
        except Exception:  # noqa: BLE001 - falls back to raw history estimate
            _log.debug("tokens_before estimate fallback failed for %s", self.session_id, exc_info=True)
        from openprogram.runtime.context.token_accounting.tokens import estimate_history_tokens
        return int(estimate_history_tokens(self.history)), False

    def _emit_failed(self, error: str, *, cancelled: bool, tokens_before: int,
                     started: float) -> dict:
        self.on_event({"type": "chat_response", "data": {
            "type": "compaction_failed",
            "session_id": self.session_id,
            "user_initiated": True,
            "trigger": "manual",
            "cancelled": cancelled,
            "held": False,
            "no_op": True,
            "error": error,
            "tokens_before": tokens_before,
            "tokens_after": tokens_before,
            "duration_ms": int((time.time() - started) * 1000) if started else 0,
        }})
        return {
            "summary": "",
            "covered_count": 0,
            "summary_id": "",
            "native_harness": True,
            "cancelled": cancelled,
            "error": error,
        }

    def _listen(self, message: dict) -> bool:
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        thread = params.get("threadId")
        if thread and self.thread_id and thread != self.thread_id:
            return False
        if "id" in message:
            return False
        if message.get("method") != "openprogram/exited" and not self.compacting:
            return False
        self.messages.put(message)
        return True

    def _drain(self) -> Optional[dict]:
        stop_seen: Optional[float] = None
        interrupted = False
        while True:
            if self.cancel_event.is_set():
                stop_seen = stop_seen or time.monotonic()
                if not interrupted and self.turn_id and self.thread_id and self.server is not None:
                    interrupted = True
                    try:
                        self.server.request(
                            "turn/interrupt",
                            {"threadId": self.thread_id, "turnId": self.turn_id},
                            timeout=INTERRUPT_GRACE_SECONDS,
                        )
                    except AppServerError:
                        _log.debug("Codex compaction interrupt not answered", exc_info=True)
                if time.monotonic() - stop_seen > INTERRUPT_GRACE_SECONDS:
                    if self.server is not None:
                        self.server.kill()
                    return None
            try:
                message = self.messages.get(timeout=0.1)
            except queue.Empty:
                continue
            completed = self._handle(message)
            if completed is not None:
                return None if (self.cancel_event.is_set() and completed.get("status") != "failed") else completed

    def _handle(self, message: dict) -> Optional[dict]:
        method = message.get("method")
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if method == "openprogram/exited":
            raise AppServerError("Codex stopped", exited=True)
        if method == "turn/started":
            self.turn_id = self.turn_id or (params.get("turn") or {}).get("id")
        elif method == "thread/compacted":
            self.turn_id = self.turn_id or params.get("turnId")
        elif method == "thread/tokenUsage/updated":
            token_usage = params.get("tokenUsage") or {}
            window = token_usage.get("modelContextWindow")
            if isinstance(window, int) and window > 0:
                self.context_window = window
            last = token_usage.get("last") or {}
            prompt = int(last.get("inputTokens") or 0)
            if prompt > 0:
                self.latest_context_tokens = prompt
        elif method == "error":
            if not params.get("willRetry"):
                self.last_error = params.get("error") or {}
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            if self.turn_id and turn.get("id") and turn["id"] != self.turn_id:
                return None
            return turn
        return None

    def run(self) -> Optional[dict]:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.runtime.harnesses import branch_setting

        from openprogram.models.providers.failures.errors import LLMError

        db = default_db()
        try:
            machine = machines.of_session(self.session_id)
        except machines.MachineAgentError:
            return None  # no Codex to ask: OpenProgram compacts the conversation itself
        records = handoff.read_records(db, self.session_id, PROVIDER, machines.id_of(machine))
        resolved_branch = handoff.resolve_thread_key(
            db,
            SimpleNamespace(session_id=self.session_id, branch_id=self.branch_id if self._explicit_branch else None),
            self.history,
            records,
        )
        if resolved_branch != self.branch_id:
            self.branch_id = resolved_branch
            self.req.branch_id = self.branch_id
            self.pool_key = f"{self.session_id}:{self.branch_id}"
        plan = handoff.plan_thread(records, self.branch_id, self.history)
        if plan.action not in ("resume", "fork") or not plan.thread_id:
            return None

        sess = db.get_session(self.session_id) or {}
        active_branch_id = sess.get("active_branch_id")
        tokens_before, tokens_before_recorded = self._tokens_before(sess)
        started = time.time()

        try:
            extra_args, env, model = _launch_spec(self.model_id, machine)
        except (AppServerError, machines.MachineAgentError) as exc:
            return self._emit_failed(str(exc), cancelled=False, tokens_before=tokens_before, started=started)
        agent_args, agent_params = _agent_for(self.req, _listed_model_for(self.req, self.model_id, machine), machine)
        cwd = _workdir_for(self.session_id, self.branch_id)
        settings = permission_settings(branch_setting(self.req, "permission_mode"))

        pool().wait_closed(self.pool_key, self.cancel_event, thread_id=plan.thread_id)
        if self.cancel_event.is_set():
            return self._emit_failed(
                "Compaction cancelled; history unchanged",
                cancelled=True, tokens_before=tokens_before, started=started,
            )

        try:
            server, fresh = pool().acquire(self.pool_key, extra_args=[*extra_args, *agent_args], env=env,
                                           **_there(machine, self.model_id, cwd))
        except (AppServerError, machines.MachineAgentError) as exc:
            if machine is None:
                raise
            return self._emit_failed(str(exc), cancelled=False, tokens_before=tokens_before, started=started)
        self.server = server
        if fresh:
            rate_limits.watch(server)
        unlisten = server.listen(self._listen)
        crashed = False
        completed: Optional[dict] = None
        fallback_to_dag = False
        error_message: Optional[str] = None
        cancelled = False

        try:
            common = {
                "cwd": cwd,
                "approvalPolicy": settings["approvalPolicy"],
                "sandbox": settings["sandbox"],
                "approvalsReviewer": settings["approvalsReviewer"],
                **agent_params,
            }
            if model:
                common["model"] = model
            _leave_instructions_out(common, self.session_id, self.branch_id, machine)
            loaded: set = server.__dict__.setdefault("loaded_threads", set())
            loaded_at: dict = server.__dict__.setdefault("loaded_at", {})
            thread_id: Optional[str] = None

            if plan.action == "resume":
                thread_id = plan.thread_id
                if thread_id in loaded and not fresh and _synced_since(records, thread_id, loaded_at.get(thread_id, 0)):
                    try:
                        server.request("thread/unsubscribe", {"threadId": thread_id})
                    except AppServerError as exc:
                        if exc.exited:
                            raise
                    loaded.discard(thread_id)
                if fresh or thread_id not in loaded:
                    resumed = _resume_provider(machine, thread_id, model)
                    outcome = _resume_thread(
                        server,
                        str(thread_id),
                        {**resumed, **common},
                        pool_key=self.pool_key,
                        cancel_event=self.cancel_event,
                        machine=machine,
                    )
                    if outcome is False:
                        cancelled = True
                        thread_id = None
                    elif outcome is None:
                        _log.info("Codex thread %s no longer exists for compaction; falling back to DAG", thread_id)
                        fallback_to_dag = True
                        return None
            else:
                thread_id = _fork_thread(server, str(plan.thread_id), common, machine=machine)
                if not thread_id:
                    fallback_to_dag = True
                    return None
                base_seen = handoff.resumed_position(self.history, plan)
                handoff.write_record(
                    db, self.session_id, PROVIDER, self.branch_id,
                    {"thread_id": thread_id, **({"seen": base_seen} if base_seen else {}),
                     **({"machine": machine.id} if machine is not None else {})},
                )

            if cancelled or thread_id is None:
                cancelled = True
            else:
                if thread_id not in loaded:
                    loaded_at[thread_id] = time.time()
                loaded.add(thread_id)
                self.thread_id = thread_id

                if self.cancel_event.is_set():
                    cancelled = True
                else:
                    self.marked = (PROVIDER, str(thread_id))
                    handoff.enter_running(self.marked)
                    self.on_event({"type": "chat_response", "data": {
                        "type": "compaction_started",
                        "session_id": self.session_id,
                        "user_initiated": True,
                        "trigger": "manual",
                        "tokens_before": tokens_before,
                    }})
                    self.compacting = True
                    server.request("thread/compact/start", {"threadId": thread_id})
                    completed = self._drain()
                    if completed is None or completed.get("status") == "interrupted" or (
                        self.cancel_event.is_set() and completed.get("status") != "failed"
                    ):
                        cancelled = True
                    elif completed.get("status") == "failed":
                        error_message = _turn_error(completed.get("error") or self.last_error or {
                            "message": "Codex could not compact this thread."}, self.model_id, server, machine).message
        except AppServerError as exc:
            crashed = exc.exited or not server.alive
            if self.cancel_event.is_set() and crashed:
                cancelled = True
            else:
                tail = server.stderr_tail().splitlines()[-1:] if crashed else []
                error_message = (
                    str(exc) if not crashed
                    else "Codex stopped unexpectedly" + (f": {tail[0]}" if tail else ".")
                )
        except LLMError as exc:    # the folder's settings wait for the person (``folder_files``)
            error_message = exc.message
        finally:
            unlisten()
            if crashed or not server.alive:
                pool().discard(self.pool_key, server)
            else:
                pool().release(self.pool_key, server)
            if self.turn_id and self.thread_id:
                try:
                    handoff.write_record(db, self.session_id, PROVIDER, self.branch_id, {
                        "thread_id": self.thread_id,
                        "own_turns": [self.turn_id],
                        "last_turn_id": self.turn_id,
                    })
                except Exception:  # noqa: BLE001 - best-effort turn tracking
                    _log.warning("Codex compaction turn record not kept for %s", self.session_id, exc_info=True)
            if self.marked:
                handoff.leave_running(self.marked)

        if fallback_to_dag:
            return None
        if cancelled:
            return self._emit_failed(
                "Compaction cancelled; history unchanged",
                cancelled=True, tokens_before=tokens_before, started=started,
            )
        if error_message is not None:
            return self._emit_failed(
                error_message,
                cancelled=False, tokens_before=tokens_before, started=started,
            )

        # When tokens_before came from recorded Codex usage, require Codex's
        # reported post-compaction size to shrink so stale pre-compaction usage
        # is ignored. When tokens_before fell back to OpenProgram's local
        # estimate, Codex's own prompt size is on a different scale, so accept
        # Codex's authoritative thread/tokenUsage/updated directly.
        tokens_after = (
            self.latest_context_tokens
            if (
                self.latest_context_tokens > 0
                and (
                    not tokens_before_recorded
                    or tokens_before <= 0
                    or self.latest_context_tokens < tokens_before
                )
            )
            else 0
        )
        from openprogram.runtime.context.token_accounting import measure
        from openprogram.runtime.context.token_accounting.usage import default_tracker
        from openprogram.runtime.events import emit_safe

        measure.forget(self.session_id, branch_id=active_branch_id)
        default_tracker.record_compaction(self.session_id)
        if tokens_after > 0:
            default_tracker.record_turn(
                self.session_id,
                usage={
                    "context_tokens": tokens_after,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                },
                branch_id=active_branch_id,
            )
            self.on_event({"type": "chat_response", "data": {
                "type": "context_usage",
                "session_id": self.session_id,
                "msg_id": "compact",
                "usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "cache_read_tokens": 0,
                    "cache_write_tokens": 0,
                },
                "model": f"{PROVIDER}/{self.model_id}" if self.model_id else PROVIDER,
                "context_window": self.context_window,
                "context_tokens": tokens_after,
            }})
        emit_safe(
            "context.compacted",
            "system",
            {
                "ok": True,
                "tokens_before": tokens_before,
                "tokens_after": tokens_after,
                "reason": "manual",
                "harness": PROVIDER,
            },
            {"session": self.session_id},
        )
        self.on_event({"type": "chat_response", "data": {
            "type": "compaction_finished",
            "error": None,
            "session_id": self.session_id,
            "user_initiated": True,
            "trigger": "manual",
            "cancelled": False,
            "held": False,
            "no_op": False,
            "summary_id": "",
            "summarised_count": 0,
            "summarised_tokens": 0,
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
            "duration_ms": int((time.time() - started) * 1000),
            "fell_back_to_structural": False,
            "used_previous_summary": False,
            "harness": PROVIDER,
            "harness_label": CodexEngine.label,
        }})
        return {
            "summary": "",
            "covered_count": 0,
            "summary_id": "",
            "native_harness": True,
            "tokens_before": tokens_before,
            "tokens_after": tokens_after,
        }


def _image_url(attachment: Any) -> Optional[str]:
    """An attached image as a ``data:`` address, for a Codex that cannot open this computer's files."""
    if not (isinstance(attachment, dict) and attachment.get("type") == "image"):
        return None
    import base64
    import mimetypes
    from pathlib import Path
    data, media = attachment.get("data"), str(attachment.get("media_type") or "")
    if not (isinstance(data, str) and data) and attachment.get("path"):
        path = Path(str(attachment["path"]))
        media = media or mimetypes.guess_type(path.name)[0] or ""
        try:
            data = base64.b64encode(path.read_bytes()).decode("ascii")
        except OSError:
            _log.warning("attached image %s not read", path)
    return f"data:{media or 'image/png'};base64,{data}" if isinstance(data, str) and data else None


def _image_file(attachment: Any, session_id: str) -> Optional[str]:
    """A local file Codex reads an attached image from: its own, or its data kept with
    the conversation's files."""
    if not (isinstance(attachment, dict) and attachment.get("type") == "image"):
        return None
    if attachment.get("path"):
        return str(attachment["path"])
    data = attachment.get("data")
    if not isinstance(data, str) or not data:
        return None
    try:
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.session.files.media import save
        kept = save(default_db()._session_dir(session_id), data, str(attachment.get("media_type") or "image/png"))
        return kept and str(kept["path"])
    except Exception:  # noqa: BLE001 - an image that cannot be kept is skipped, the turn goes on
        _log.warning("attached image not kept for Codex", exc_info=True)
        return None


def _synced_since(records: dict, thread_id: str, since: float) -> bool:
    """A sync from the Codex app moved ``thread_id`` on after ``since``."""
    return any(isinstance(r, dict) and r.get("thread_id") == thread_id
               and float(r.get("synced_at") or 0) > since for r in (records or {}).values())


def _resume_provider(machine: Any, thread_id: Optional[str], model: Optional[str]) -> dict[str, str]:
    """Parameters for ``thread/resume`` that name the provider the turn runs on. The threads of this
    computer are moved to it in their files; those of another machine are not touched, and one
    Codex does not resume starts over with a handoff."""
    if machine is None:
        _match_provider(thread_id, model)
        return {}
    if model and "/" in str(model):
        from openprogram.models.gateway.agents.codex import PROVIDER_ID
        return {"modelProvider": PROVIDER_ID}
    return {}


def _match_provider(thread_id: Optional[str], model: Optional[str]) -> None:
    """Save the thread on the provider this turn runs on: Codex resumes a
    thread only on the provider it was saved with (after magpie)."""
    if not thread_id:
        return
    try:
        from openprogram.state.store.session.external_import import codex, codex_threads
        from openprogram.models.gateway.agents.codex import PROVIDER_ID
        home = codex.default_home()
        saved = codex_threads.saved_provider(home, thread_id)
        if saved is None:
            return
        gateway = bool(model) and "/" in str(model)
        if gateway and saved != PROVIDER_ID:
            codex_threads.move_provider(home, PROVIDER_ID, thread_ids=[thread_id])
        elif not gateway and saved == PROVIDER_ID:
            # its gateway replies written so OpenAI takes the thread (codex_portable)
            from openprogram.state.store.session.external_import.codex_portable import port_thread
            port_thread(home, thread_id)
            codex_threads.move_provider(home, _configured_provider(home), thread_ids=[thread_id])
    except Exception:  # noqa: BLE001 - an unmoved thread starts a new one with the handoff
        _log.info("Codex thread %s kept on its provider", thread_id, exc_info=True)


def _profile_model(req: Any) -> Optional[str]:
    """The model the branch's Codex profile sets in config.toml, if it is on one."""
    from openprogram.runtime.harnesses import branch_setting
    choice = branch_setting(req, "harness_agent")
    if not (isinstance(choice, str) and choice.startswith("profile:")):
        return None
    try:
        import tomllib
        from openprogram.state.store.session.external_import import codex
        config = tomllib.loads((codex.default_home() / "config.toml").read_text(encoding="utf-8-sig"))
        value = ((config.get("profiles") or {}).get(choice.partition(":")[2]) or {}).get("model")
    except Exception:  # noqa: BLE001
        value = None
    return value if isinstance(value, str) and value else None


def _profile_personality(profile: str) -> Optional[str]:
    """The personality a Codex profile sets in config.toml, if any."""
    try:
        import tomllib
        from openprogram.state.store.session.external_import import codex
        config = tomllib.loads((codex.default_home() / "config.toml").read_text(encoding="utf-8-sig"))
        value = ((config.get("profiles") or {}).get(profile) or {}).get("personality")
    except Exception:  # noqa: BLE001
        value = None
    return value if isinstance(value, str) and value else None


def _configured_personality() -> str:
    """The personality Codex's config.toml sets, else Codex's default."""
    try:
        import tomllib
        from openprogram.state.store.session.external_import import codex
        value = tomllib.loads((codex.default_home() / "config.toml").read_text(encoding="utf-8-sig")).get("personality")
    except Exception:  # noqa: BLE001
        value = None
    return value if isinstance(value, str) and value else "pragmatic"


def _configured_provider(home) -> str:
    """The provider Codex's config.toml names, else ``openai``."""
    try:
        import tomllib
        value = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig")).get("model_provider")
    except Exception:  # noqa: BLE001
        value = None
    from openprogram.models.gateway.agents.codex import PROVIDER_ID
    return value if isinstance(value, str) and value and value != PROVIDER_ID else "openai"
