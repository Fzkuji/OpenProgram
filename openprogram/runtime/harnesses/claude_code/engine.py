"""One conversation turn run by the person's Claude Code.

A conversation's branch keeps one ``claude -p`` in stream-JSON mode,
started in the session's folder on the branch's Claude Code session
(``--resume``; a new branch of a session forks it with ``--fork-session``;
a conversation with none gets a new id with ``--session-id``), and each
turn is a user message sent into it. Model, effort and permission mode
change in the running process (``set_model``, ``apply_flag_settings``,
``set_permission_mode``); another session, folder or agent starts another
process. What Claude Code says becomes the chat's frames and cards:
thinking and text as they stream, tool calls and their results, context
use. Permission prompts reach the person as live waits; messages sent
while a turn runs go in as its next input; Stop is an ``interrupt``.
A turn lasts until the commands and subagents it left in the background end
and Claude Code has answered them: closing its process would end them.
This follows T3 Code and Paseo, which drive the same program through the
Agent SDK.

The session is Claude Code's own, saved in ``~/.claude/projects`` like
every other: ``claude --resume`` and the Claude app show these turns too.
A session kept in another config folder (another Claude account's,
``CLAUDE_CONFIG_DIR=~/.claude-work``) is resumed and forked with
``CLAUDE_CONFIG_DIR`` set to that folder, where Claude Code looks for it.
The uuids of the assistant records it wrote here are kept as
``own_turns``, so the app sync does not write them twice.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from openprogram.runtime.harnesses import handoff, split_ref, steering, turn_files
from openprogram.runtime.harnesses import machine as machines
from openprogram.runtime.harnesses.claude_code import account, client
from openprogram.runtime.harnesses.claude_code.client import ClaudeError, ClaudeProcess

_log = logging.getLogger(__name__)

PROVIDER = "claude-code-harness"
HARNESS_ID = "claude-code"
_OWN_TURNS_KEPT = 1000
#: How often the uuids a turn wrote are saved while it runs.
_OWN_SAVE_SECONDS = 1.0
#: How long after a ``result`` a turn waits for the turn a message it sent mid-turn started.
_STEER_FOLLOW_SECONDS = 120.0
#: How often a turn waiting for the Claude app's own turn in the session looks again.
APP_WAIT_SECONDS = 0.5
#: How long after that turn ends the app sync is given to write it here.
APP_SYNCED_SECONDS = 1.0
#: How long after a ``result`` a turn that took steering watches for such a turn to begin, when
#: Claude Code began a message after the steering (its request may have gone out before it).
_STEER_QUIET_SECONDS = 3.0
#: How long after a ``result`` a turn waits for a command Claude Code left in the background. A
#: server or a watcher never ends by itself; Claude Code's own limit for one is 30 minutes.
_BACKGROUND_COMMAND_SECONDS = 600.0
#: The same for its other background work (subagents, workflows), which ends by itself.
_BACKGROUND_WORK_SECONDS = 3600.0
#: How long the turn Claude Code takes on background work that ended may need to begin.
_FOLLOW_UP_SECONDS = 30.0
#: How long a Stop waits for the turn to end before the process is stopped (T3 Code).
CANCEL_GRACE_SECONDS = 10.0
#: OpenProgram's permission modes as Claude Code's own.
PERMISSION_MODES = {"ask": "default", "plan": "plan", "acceptEdits": "acceptEdits", "auto": "auto",
                    "bypass": "bypassPermissions"}
_EFFORT_ORDER = ["low", "medium", "high", "xhigh", "max"]
_MODEL_DEFAULTS = {"", "default", "auto"}
#: A branch model run through OpenProgram's own providers (the gateway).
GATEWAY_PREFIX = "openprogram:"
#: The context window of each model Claude Code last reported.
_windows: dict[str, int] = {}


def claude_effort(effort: Optional[str], supported: Optional[list[str]] = None) -> Optional[str]:
    """Claude Code's effort nearest OpenProgram's ``effort``; None keeps Claude Code's own.

    ``supported`` is the model's listed levels; None when unknown, [] for a model with none."""
    value = str(effort or "").strip().lower()
    if not value or value in ("auto", "default") or supported == []:
        return None
    value = {"off": "low", "none": "low", "minimal": "low"}.get(value, value)
    levels = [level for level in (_EFFORT_ORDER if supported is None else supported) if level in _EFFORT_ORDER]
    if value in levels:
        return value
    if value not in _EFFORT_ORDER or not levels:
        return None
    rank = _EFFORT_ORDER.index(value)
    return min(levels, key=lambda level: (abs(_EFFORT_ORDER.index(level) - rank), -_EFFORT_ORDER.index(level)))


def _error_reason(message: str):
    from openprogram.models.providers.failures.errors import ErrorReason
    from openprogram.models.providers.failures.limit_reset import is_plan_limit
    text = message.lower()
    if "rate limit" in text or "usage limit" in text or "credit balance" in text or "429" in text \
            or is_plan_limit(message):
        return ErrorReason.RATE_LIMIT
    if "log in" in text or "login" in text or "authenticat" in text or "401" in text:
        return ErrorReason.AUTHENTICATION
    if "prompt is too long" in text or "context" in text and "window" in text:
        return ErrorReason.CONTEXT_LENGTH
    if "overloaded" in text or "529" in text or "500" in text:
        return ErrorReason.PROVIDER_INTERNAL
    return ErrorReason.UNKNOWN


#: The plan windows of a ``rate_limit_event``, in the words the quota rows use.
_LIMIT_WINDOWS = {"five_hour": "5h", "seven_day": "Weekly", "seven_day_opus": "Weekly Opus",
                  "seven_day_sonnet": "Weekly Sonnet"}


def plan_limit_failure(message: str, info: Optional[dict]) -> Optional[dict]:
    """The failure cause of a turn Claude Code's plan limit ended, or None for any other error.

    ``info`` is the ``rate_limit_info`` of the last ``rate_limit_event`` Claude Code sent in
    the turn: its reset is exact, the sentence's is a clock time."""
    from openprogram.models.providers.failures.errors import CAUSE_QUOTA
    from openprogram.models.providers.failures.limit_reset import is_plan_limit, limit_name, reset_from_text
    rejected = isinstance(info, dict) and info.get("status") == "rejected"
    if not is_plan_limit(message) and not (rejected and "limit" in message.lower()):
        return None
    resets_at = info.get("resetsAt") if rejected else None
    if not isinstance(resets_at, (int, float)) or isinstance(resets_at, bool):
        resets_at = reset_from_text(message, time.time())
    limit = _LIMIT_WINDOWS.get(str(info.get("rateLimitType") or "")) if rejected else None
    return {"cause": CAUSE_QUOTA, "http_status": None, "provider": PROVIDER, "limit": limit or limit_name(message),
            "resets_at": float(resets_at) if resets_at else None, "account": None, "other_limits": []}


def _config_dir(session_id: Optional[str]) -> Optional[str]:
    """The config folder holding Claude Code session ``session_id`` when it is not the
    one a plain ``claude`` uses (``CLAUDE_CONFIG_DIR``, else ``~/.claude``), else None.

    A person with more than one Claude account runs Claude Code on a folder of each's
    (``CLAUDE_CONFIG_DIR=~/.claude-work``), and a session is kept in the folder it ran on;
    ``claude --resume`` looks only in the folder it runs on."""
    import os
    from openprogram.state.store.session.external_import import claude_code as transcripts
    if not session_id:
        return None
    home = transcripts.home_of(session_id)
    if home is None or os.path.realpath(home) == os.path.realpath(transcripts.default_home()):
        return None
    return str(home)


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
            elif isinstance(block, dict) and block.get("type") == "image":
                parts.append("[image]")
        return "\n".join(parts)
    return "" if content is None else str(content)


def _is_awaited(task: dict) -> bool:
    """Whether a turn waits for this background task, as ``claude -p`` does: not for Claude Code's
    own, nor for a command a subagent started, whose end is told to that subagent."""
    return not task.get("ambient") and not (task.get("parent_task_id") and task.get("task_type") == "local_bash")


class ClaudeCodeEngine:
    """The engine registered for ``claude-code-harness``."""

    provider = PROVIDER
    label = "Claude Code"
    keeps_helper_threads_apart = True

    def run_turn(self, *, req, history, on_event, cancel_event, assistant_msg_id,
                 ordered_blocks_out, execution_context) -> tuple[str, dict, list[dict]]:
        return ClaudeTurn(
            req=req, history=history or [], on_event=on_event, cancel_event=cancel_event,
            assistant_msg_id=assistant_msg_id or f"{req.user_msg_id}_reply",
            ordered_blocks_out=ordered_blocks_out, execution_context=execution_context,
        ).run()


class ClaudeTurn:
    def __init__(self, *, req, history, on_event, cancel_event, assistant_msg_id,
                 ordered_blocks_out, execution_context) -> None:
        self.req = req
        self.history = history
        self.on_event = on_event
        self.cancel_event = cancel_event or threading.Event()
        self.assistant_msg_id = assistant_msg_id
        self.blocks: list[dict] = ordered_blocks_out if ordered_blocks_out is not None else []
        self.execution_context = execution_context or {}
        self.tool_calls: list[dict] = []
        self.usage: dict = {
            "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
            "provider_request_count": 0, "agent_iteration_count": 0, "context_tokens": 0,
        }
        _, self.model_id = split_ref(getattr(req, "model_override", None))
        self.process: Optional[ClaudeProcess] = None
        #: The machine Claude Code runs on, or None for this computer (``harnesses.machine``).
        self.machine = machines.of_turn(req, PROVIDER, self.model_id)
        self.session_id: Optional[str] = None
        self.cwd: Optional[str] = None
        self.folder: Any = None  # the review of the folder's own files (``harnesses.folder_files``)
        self.own: list[str] = []
        self.last_message: Optional[str] = None
        self.streamed: set[str] = set()
        self.current_message: Optional[str] = None
        self.open_cards: dict[str, dict] = {}
        self.refused: dict[str, Any] = {}  # why a call was not let run, by its id (``permissions.refusal``)
        self.records: dict = {}
        self.reused = False
        self.live: Optional[client.Live] = None
        self.resumed_seen: Optional[str] = None
        self.marked: Optional[tuple[str, str]] = None
        self.last_steer_at = 0.0  # when a message was last sent mid-turn
        self.last_start_at = 0.0  # when Claude Code last began a message
        self.own_saved = 0
        self.own_saved_at = 0.0
        self.action = "start"  # how this turn reached its session: resume, fork or start
        # The Claude Code config folder the session lives in, when not the one a plain ``claude`` uses.
        self.config_dir: Optional[str] = None
        self.held_id: Optional[str] = None  # the last message sent mid-turn that Claude Code took
        self.inited = False  # the process announced its session
        self.fresh = False  # the session could not be resumed: this turn starts a new one
        self.thread_key = handoff.thread_key(req, history)
        self.background: dict[str, dict] = {}  # what runs in Claude Code's background, by task id
        self.foreground: dict[str, dict] = {}  # tasks a tool call waits for; they can move there
        self.background_listed = False  # Claude Code sends the whole set, so single events are not counted
        self.unanswered = 0  # background work that ended and Claude Code has not answered yet
        self.rate_limit: Optional[dict] = None  # the last ``rate_limit_event`` of this turn
        self.answer_by = 0.0  # when a turn that answers it should have begun

    # -- frames and blocks ------------------------------------------------

    def _emit(self, event: dict) -> None:
        self.on_event({"type": "chat_response", "data": {
            "type": "stream_event", "session_id": self.req.session_id,
            "msg_id": self.req.user_msg_id, "event": event,
        }})

    def _add_text(self, kind: str, text: str, message_id: Optional[str]) -> None:
        if not text:
            return
        last = self.blocks[-1] if self.blocks else None
        if last is not None and last.get("type") == kind:
            if (message_id != self.last_message and last["text"] and not last["text"][-1].isspace()
                    and not text[0].isspace()):
                text = "\n\n" + text  # another message: another passage
            last["text"] += text
        else:
            block = {"type": kind, "text": text}
            if last is None or last.get("type") == "tool":
                block["round_start"] = True
            self.blocks.append(block)
        self.last_message = message_id
        self._emit({"type": kind, "text": text})

    def _start_card(self, call_id: str, tool: str, arguments: Any) -> None:
        if not call_id or call_id in self.open_cards:
            return
        shown = json.dumps(arguments if arguments is not None else {}, ensure_ascii=False, default=str)
        block = {"type": "tool", "tool": tool, "tool_call_id": call_id, "input": shown}
        last = self.blocks[-1] if self.blocks else None
        if last is None or last.get("type") == "tool":
            block["round_start"] = True
        self.blocks.append(block)
        self.open_cards[call_id] = block
        self.last_message = None
        self._emit({"type": "tool_use", "tool": tool, "input": shown, "tool_call_id": call_id})

    def _end_card(self, call_id: str, result: str, is_error: bool, outcome: str) -> None:
        block = self.open_cards.pop(call_id, None)
        if block is None:
            return
        from openprogram.runtime.conversation.event_parsing import STORED_DETAILS_KEY, STORED_RESULT_KEY, shorten
        refused = self.refused.pop(call_id, None)
        if refused is not None:
            result, is_error, outcome = result or refused.text, True, "not_started"
        shown = shorten(result)
        event = {"type": "tool_result", "tool": block["tool"], "result": shown, "is_error": is_error,
                 "outcome": outcome, "tool_call_id": call_id}
        if shown != result:
            event[STORED_RESULT_KEY] = result
        if refused is not None:
            from openprogram.runtime.permissions.refusal import details
            event[STORED_DETAILS_KEY] = details(refused)
        self.tool_calls.append({"id": call_id, "tool_call_id": call_id, "tool": block["tool"],
                                "input": block["input"], "result": shown, "is_error": is_error, "outcome": outcome})
        self._emit(event)

    def _context(self, usage: dict, model: Optional[str]) -> None:
        used = sum(int(usage.get(key) or 0) for key in
                   ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if not used:
            return
        self.usage["context_tokens"] = used
        self.usage["agent_iteration_count"] += 1
        window = _windows.get(model or "") or _windows.get(self.model_id or "") or 0
        frame = {"type": "context_usage", "session_id": self.req.session_id, "msg_id": self.req.user_msg_id,
                 "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0},
                 "model": f"{PROVIDER}/{self.model_id}" if self.model_id else PROVIDER, "context_tokens": used}
        if window:
            frame["context_window"] = window
        self.on_event({"type": "chat_response", "data": frame})

    # -- setup ------------------------------------------------------------

    def _workdir(self) -> str:
        import os
        try:
            from openprogram.runtime.conversation.session_settings.workdir import runtime_location_for
            workdir = runtime_location_for(self.req.session_id, branch_id=getattr(self.req, "branch_id", None)).get("workdir")
            if workdir:
                return str(workdir)
        except Exception:  # noqa: BLE001
            _log.debug("workdir not resolved for %s", self.req.session_id, exc_info=True)
        return os.path.expanduser("~")

    def _plan(self) -> tuple[tuple, list[str], Optional[str]]:
        """The session the branch runs in: the process identity, the arguments that open it,
        and the handoff for its next message."""
        import os
        from openprogram.runtime.context.session_database import default_db

        db = default_db()
        key = self.thread_key
        records = handoff.read_records(db, self.req.session_id, PROVIDER, machines.id_of(self.machine))
        plan = handoff.plan_thread(records, key, self.history, getattr(self.req, "user_text", None))
        if self.fresh:
            plan = handoff.ThreadPlan("start", missed=list(self.history))
        self.action = plan.action
        self.records = records
        cwd = self._workdir()
        if plan.action in ("resume", "fork") and plan.thread_id:
            record = next((r for r in records.values()
                           if isinstance(r, dict) and r.get("thread_id") == plan.thread_id), {})
            imported = (db.get_session(self.req.session_id) or {}).get("imported_from") or {} if self.machine is None else {}
            # A session resumes only from the folder it was made in.
            folder = record.get("cwd") or (imported.get("cwd") if isinstance(imported, dict) else None)
            transcript = imported.get("path") if isinstance(imported, dict) else None
            if transcript and os.path.isfile(str(transcript)):
                import re as _re
                from openprogram.state.store.session.external_import import claude_code as _cc_import
                slug = os.path.basename(os.path.dirname(str(transcript)))
                current_slug = _re.sub(r"[^A-Za-z0-9]", "-", str(folder)) if folder else ""
                if current_slug != slug:
                    for origin_cwd in _cc_import.folders(Path(str(transcript))):
                        if os.path.isdir(origin_cwd):
                            if _re.sub(r"[^A-Za-z0-9]", "-", origin_cwd) == slug or not (folder and os.path.isdir(str(folder))):
                                folder = origin_cwd
                                break
            if folder and (self.machine is not None or os.path.isdir(str(folder))):
                cwd = str(folder)
        self.cwd = cwd
        self.config_dir = (_config_dir(plan.thread_id) if self.machine is None and plan.action in ("resume", "fork")
                           else None)
        note = handoff.handoff_text(plan.missed)
        agent = self._agent()
        # Claude Code's own effort comes back only in a new process: no request unsets one.
        own_effort = self._wanted()[1] is None
        if plan.action == "resume" and plan.thread_id:
            self.session_id = plan.thread_id
            # What the session it goes on in holds of this branch, for the branch's first record of it.
            self.resumed_seen = handoff.resumed_position(self.history, plan)
            return (plan.thread_id, cwd, agent, own_effort), ["--resume", plan.thread_id], note
        if plan.action == "fork" and plan.thread_id:
            # Its own id comes in the session's ``init`` message.
            return (f"fork:{plan.thread_id}:{uuid.uuid4()}", cwd, agent, own_effort), \
                ["--resume", plan.thread_id, "--fork-session"], note
        self.session_id = str(uuid.uuid4())
        return (self.session_id, cwd, agent, own_effort), ["--session-id", self.session_id], note

    def _agent(self) -> Optional[str]:
        from openprogram.runtime.harnesses import branch_setting
        agent = str(branch_setting(self.req, "harness_agent") or "")
        return agent.removeprefix("agent:") if agent.startswith("agent:") else None

    def _wanted(self) -> tuple[Optional[str], Optional[str], str]:
        """The branch's model, effort and permission mode in Claude Code's terms."""
        model = self.model_id if self.model_id and self.model_id.lower() not in _MODEL_DEFAULTS else None
        if model and model.startswith(GATEWAY_PREFIX):
            model = model[len(GATEWAY_PREFIX):]
        effort = claude_effort(getattr(self.req, "thinking_effort", None), self._listed_efforts())
        raw_mode = getattr(self.req, "permission_mode", None)
        if not raw_mode:
            from openprogram.runtime.permissions.modes import global_default_permission
            raw_mode = global_default_permission()
        mode = PERMISSION_MODES.get(str(raw_mode), PERMISSION_MODES["auto"])
        return model, effort, mode

    def _gateway_ref(self) -> Optional[str]:
        """``provider/model`` when the branch runs one of OpenProgram's models, else None."""
        model = str(self.model_id or "")
        return model[len(GATEWAY_PREFIX):] if model.startswith(GATEWAY_PREFIX) else None

    def _chat_key(self) -> str:
        return f"{self.req.session_id}:{self.thread_key}"

    @staticmethod
    def _tiers() -> dict:
        from openprogram.state.settings import setting_value
        tiers = setting_value("harnesses.claude_code.tiers") or {}
        return tiers if isinstance(tiers, dict) else {}

    def _gateway_marker(self) -> dict[str, str]:
        """The environment that tells a process on OpenProgram's model apart:
        its model and tiers are in its launch file, read only at start, so a
        process on another model or tiers is started again."""
        import hashlib
        import json
        launch = json.dumps([self._gateway_ref(), self._tiers()], sort_keys=True)
        return {"OPENPROGRAM_GATEWAY": hashlib.sha256(launch.encode("utf-8")).hexdigest()[:16]}

    def _needs_bypass_flag(self, mode: str) -> bool:
        """Whether Claude Code needs ``--allow-dangerously-skip-permissions`` at launch
        (either starting in bypass mode, or in plan mode over a bypass prior mode)."""
        if mode == "bypassPermissions":
            return True
        if mode == "plan":
            try:
                from openprogram.runtime.permissions.modes import global_default_permission
                from openprogram.runtime.permissions.state import permission_state

                state = permission_state(self.req.session_id, branch_id=getattr(self.req, "branch_id", None))
                target = state.get("before_plan") or global_default_permission()
                return PERMISSION_MODES.get(str(target), "") == "bypassPermissions"
            except Exception:
                return False
        return False

    def _folder_files_off(self) -> bool:
        """Whether the folder brings files for Claude Code that the person has not agreed to."""
        return bool(self.cwd) and bool(self._folder_review().for_engine())

    def _folder_review(self) -> Any:
        if self.folder is None:
            from openprogram.runtime.harnesses import folder_files
            self.folder = folder_files.review(PROVIDER, str(self.cwd), self.machine)
        return self.folder

    def _folder_settings(self) -> dict[str, Any]:
        """Settings that leave out instruction files Claude Code would come upon while it works."""
        from openprogram.state.store.project.folder_trust import claude_code_settings
        return claude_code_settings(self._folder_review()) if self.cwd else {}

    def _launch(self, binary: str, session_args: list[str], agent: Optional[str]) -> list[str]:
        model, effort, mode = self._wanted()
        argv = [*client.stream_args(binary), *session_args]
        if self._needs_bypass_flag(mode):
            argv.append("--allow-dangerously-skip-permissions")
        argv += ["--permission-mode", mode]
        if self._folder_files_off():
            # Neither the folder's settings, hooks and instructions nor its MCP servers, until the person agreed.
            argv += ["--setting-sources", "user", "--strict-mcp-config"]
        from openprogram.runtime.harnesses import host_tools
        if host_tools.current() is not None:
            # A server of the kind ``sdk`` is spoken to over this process's own stdio.
            argv += ["--mcp-config", json.dumps({"mcpServers": {
                host_tools.SERVER: {"type": "sdk", "name": host_tools.SERVER}}})]
        reference, more = self._gateway_ref(), self._folder_settings()
        if reference:
            # OpenProgram's model, through the gateway: a settings file of the
            # chat's own over the user's settings.json (magpie
            # claude_launch.go), so their file and a plain `claude` stay on
            # their own account, and other chats keep their own models
            from openprogram.models.gateway.agents.claude_code import launch_settings
            settings = str(launch_settings(reference, self._tiers(), self._chat_key(), more))
            argv += ["--settings", self._settings_there(reference) if self.machine is not None else settings]
        elif more:
            argv += ["--settings", json.dumps(more)]
        if model:
            argv += ["--model", model]
        if effort:
            argv += ["--effort", effort]
        if agent:
            argv += ["--agent", agent]
        return argv

    def _settings_there(self, reference: str) -> str:
        """The launch file on the machine, written as the process starts: its own copy names the
        gateway's address as the machine reaches it."""
        from openprogram.models.gateway.address import anthropic_base_url
        from openprogram.models.gateway.agents.claude_code import launch_document, launch_id
        base = machines.gateway_address(self.machine, anthropic_base_url())
        chat = self._chat_key()
        path = f"{machines.tools(self.machine).home}/.cache/openprogram/claude-launch/{launch_id(chat)}.json"
        self.files = {path: launch_document(reference, self._tiers(), chat, base_url=base,
                                             more=self._folder_settings())}
        self.direct = (machines.host_of(base),)
        return path

    def _env(self) -> Optional[dict[str, str]]:
        """What the process gets beside its usual environment."""
        # A process started without the folder's files is started again once they may be read.
        held = {"OPENPROGRAM_FOLDER_FILES": "off"} if self._folder_files_off() else {}
        if not held and (more := self._folder_settings()):
            import hashlib
            held = {"OPENPROGRAM_FOLDER_FILES": hashlib.sha256(json.dumps(more).encode("utf-8")).hexdigest()[:16]}
        if self._gateway_ref():
            # on OpenProgram's model the launch file blanks any key of its own;
            # the marker restarts a process moving onto, off or along the gateway
            return {**self._gateway_marker(), **held}
        if self.machine is None:
            env = account.key_env(self.config_dir, self.cwd)
            return {**(env or {}), **held} if held else env
        env = account.key_env_there(self.machine, str(self.cwd))
        return {**(env or {}), **held} if held else env

    def _process(self, binary: str, session_args: list[str], agent: Optional[str],
                 env: Optional[dict[str, str]]) -> ClaudeProcess:
        self.files, self.direct = {}, ()
        argv = self._launch(binary, session_args, agent)
        if self.machine is None:
            return ClaudeProcess(argv, cwd=self.cwd, env=env)
        return ClaudeProcess(argv, program=machines.program(
            self.machine, argv, cwd=str(self.cwd), env=env, files=self.files, direct=self.direct, chat=self._chat_key()))

    def _users_settings(self) -> dict[str, Any]:
        """Where ``launch_before`` and ``launch_after`` find the person's settings.json, when that is
        on another machine."""
        if self.machine is None:
            return {}
        import hashlib

        from openprogram.host.machines.remote import RemoteFS
        fs = RemoteFS(self.machine)
        path = f"{machines.tools(self.machine).home}/.claude/settings.json"
        was_read = ""

        def read() -> Optional[dict]:
            nonlocal was_read
            try:
                raw = fs.read_bytes(path)
                doc = json.loads(raw)
            except (OSError, ValueError):
                return None
            was_read = hashlib.sha256(raw).hexdigest()
            return doc if isinstance(doc, dict) else None

        # Replaced in one step, and only while it is what was read; a write that fails leaves it as it is.
        return {"read": read, "write": lambda text: fs.write_bytes(path, text.encode("utf-8"), expected=was_read or None)}

    def _configure(self, live: client.Live) -> None:
        """Bring a running process to the branch's model, effort and permission mode."""
        model, effort, mode = self._wanted()
        if model != live.model:
            live.process.control({"subtype": "set_model", "model": model or "default"})
            live.model = model
            live.effort = None  # a model change can reset the effort: set it again
        if effort != live.effort and effort:
            live.process.control({"subtype": "apply_flag_settings", "settings": {"effortLevel": effort}})
            live.effort = effort
        if mode != live.mode:
            live.process.control({"subtype": "set_permission_mode", "mode": mode})
            live.mode = mode

    def _is_private(self) -> bool:
        from openprogram.runtime.context.session_database import default_db
        return bool((default_db().get_session(self.req.session_id) or {}).get("private"))

    def _listed_efforts(self) -> Optional[list[str]]:
        try:
            from openprogram.runtime.harnesses.models import harness_model
            listed = harness_model(PROVIDER, self.model_id or "default", self.machine)
        except Exception:  # noqa: BLE001
            listed = None
        return list(listed.get("efforts") or []) if listed else None

    def _message_text(self, note: Optional[str], *, strip_images: bool = False) -> str:
        from openprogram.state.authority import render_outside_input
        raw_text = machines.message_text(self.req, self.machine, strip_images=strip_images)
        # Anyone but the local owner goes in the speaker envelope; a failure here must
        # not send their words as the owner's, so it is not caught.
        text = handoff.with_outside_notes(self.req, render_outside_input(self.req, raw_text))
        return f"{note}\n\n{text}" if note else text

    def _opening_message(self, note: Optional[str]) -> dict:
        """The person's message, with a uuid Claude Code keeps for its record: the app sync
        knows the turn as this engine's even when a Stop comes before any answer."""
        message_uuid = str(uuid.uuid4())
        if message_uuid not in self.own:
            self.own.append(message_uuid)
        images = self._images()
        message = self._user_message(self._message_text(note, strip_images=bool(images)), uuid=message_uuid)
        message["message"]["content"].extend(images)
        return message

    def _images(self) -> list[dict]:
        """The person's attached images, as the image blocks Claude Code reads."""
        import base64
        import mimetypes
        blocks: list[dict] = []
        for attachment in getattr(self.req, "attachments", None) or []:
            if not (isinstance(attachment, dict) and attachment.get("type") == "image"):
                continue
            # Chat attachments carry their data; a saved one may name only its file.
            data = attachment.get("data") if isinstance(attachment.get("data"), str) else None
            media = str(attachment.get("media_type") or attachment.get("mimeType") or "")
            if not data and attachment.get("path"):
                path = Path(str(attachment["path"]))
                media = media or mimetypes.guess_type(path.name)[0] or ""
                try:
                    data = base64.b64encode(path.read_bytes()).decode("ascii")
                except OSError:
                    _log.warning("attached image %s not read", path)
                    continue
            if not data or media not in ("image/png", "image/jpeg", "image/gif", "image/webp"):
                continue
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": media, "data": data}})
        return blocks

    def _user_message(self, text: str, **extra: Any) -> dict:
        return {"type": "user", "session_id": self.session_id or "", "parent_tool_use_id": None,
                "message": {"role": "user", "content": [{"type": "text", "text": text}]}, **extra}

    # -- the turn ---------------------------------------------------------

    def _open(self, binary: str) -> tuple[client.Live, Optional[str]]:
        """The conversation's running Claude Code, started or reused, and the handoff."""
        identity, session_args, note = self._plan()
        if self.machine is not None:
            identity = (*identity, self.machine.id, machines.connection_mark(self.machine))
        key = f"{self.req.session_id}:{self.thread_key}"
        env = self._env()
        if self.config_dir:
            # the session is kept in another config folder (another Claude account's):
            # Claude Code finds it, and writes the turn and a fork, only run on that folder
            env = {**(env or {}), "CLAUDE_CONFIG_DIR": self.config_dir}
        if self._is_private():
            # Claude Code's own memory notes nothing of a private conversation.
            env = {**(env or {}), "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
        live = client.pool().get(key, identity)
        if live is not None and _synced_since(self.records, self.session_id, live.loaded_at):
            # Turns were added outside since this process read the session (T3 Code).
            client.pool().release(key, live, broken=True)
            live = None
        if live is not None and live.env != env:
            # Signed in, or the Model Services key changed, since it started: start it again.
            client.pool().release(key, live, broken=True)
            live = None
        if live is not None and self._needs_bypass_flag(self._wanted()[2]) and not getattr(live, "allow_bypass", False):
            # Upgrading to bypassPermissions requires --allow-dangerously-skip-permissions at launch.
            client.pool().release(key, live, broken=True)
            live = None
        if live is not None:
            try:
                live.process.drop_pending()  # a turn reads only what comes after its message
                self._configure(live)
                self.reused = True
                return live, note
            except ClaudeError:
                # It stopped or cannot be changed: this turn starts a new one.
                client.pool().release(key, live, broken=True)
        self.reused = False
        mark = None
        if self._gateway_ref():
            # what the user's settings.json says of its model before Claude
            # Code starts, for launch_after (magpie ClaudeLaunchBefore)
            from openprogram.models.gateway.agents.claude_code import launch_before
            settings = self._users_settings()
            mark = launch_before(settings["read"]) if settings else launch_before()
        process = self._process(binary, session_args, identity[2], env)
        try:
            process.start()
        except OSError as exc:
            raise ClaudeError(f"Claude Code did not start: {exc}", exited=True) from exc
        live = client.Live(process, identity)
        live.env = env
        live.user_model = mark
        live.model, live.effort, live.mode = self._wanted()
        live.allow_bypass = self._needs_bypass_flag(live.mode)
        client.pool().put(key, live)
        return live, note

    def _wait_for_app(self) -> None:
        """Wait while the Claude app or a terminal is still answering in this conversation's
        Claude Code session.

        Two processes writing one session would fork it; the message sent here goes
        in once the other turn ends (Claude Code's registry says ``idle``,
        ``claude_live.registry``) and the app sync has written that turn here, so
        the handoff is planned from it. A Stop ends the wait and the turn."""
        from openprogram.runtime.context.session_database import default_db
        from openprogram.state.store.session.external_import.claude_live import registry
        if self.machine is not None:
            return  # the registry is of the sessions on this computer
        records = handoff.read_records(default_db(), self.req.session_id, PROVIDER)
        sessions = {str(r["thread_id"]) for r in records.values() if isinstance(r, dict) and r.get("thread_id")}
        if not sessions:
            return
        waited = False
        while not self.cancel_event.is_set():
            ours = client.pool().pids()
            found = registry()
            if not any((found.get(s) or {}).get("status") == "busy" and found[s].get("pid") not in ours
                       for s in sessions):
                break
            waited = True
            self.cancel_event.wait(APP_WAIT_SECONDS)
        if waited:
            self.cancel_event.wait(APP_SYNCED_SECONDS)

    def run(self) -> tuple[str, dict, list[dict]]:
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError

        if self.machine is not None:
            try:
                binary: Optional[str] = machines.binary(self.machine, HARNESS_ID, "Claude Code")
            except machines.MachineAgentError as exc:
                raise LLMError(message=str(exc), reason=ErrorReason.INVALID_REQUEST, provider=PROVIDER,
                               model=self.model_id) from exc
        else:
            binary = client.binary_path()
        if binary is None:
            raise LLMError(message="Claude Code is not installed on this computer.",
                           reason=ErrorReason.INVALID_REQUEST, provider=PROVIDER, model=self.model_id)
        key = f"{self.req.session_id}:{self.thread_key}"
        client.pool().wait_closed(key, self.cancel_event)
        self._wait_for_app()
        if self.cancel_event.is_set():
            return "", self.usage, self.tool_calls  # stopped before it started
        live: Optional[client.Live] = None
        finished = broken = False
        try:
            live, note = self._open(binary)
            self.live = live
            self.process = live.process
            self._mark()
            try:
                live.process.send(self._opening(note))
            except ClaudeError:
                if not self.reused:
                    raise
                # The kept process ended between turns: the turn goes to a new one.
                client.pool().release(key, live, broken=True)
                live = None
                live, note = self._open(binary)
                self.live = live
                self.process = live.process
                live.process.send(self._opening(note))
            try:
                result = self._drain()
            except ClaudeError as exc:
                if not self._unresumable(exc):
                    raise
                # The session is gone from Claude Code (deleted, or another folder): a new one
                # takes the conversation so far as its handoff, and later turns go on in it.
                _log.warning("Claude Code session %s not resumed; starting a new one", self.session_id)
                client.pool().release(key, live, broken=True)
                live = None
                self._start_over()
                live, note = self._open(binary)
                self.live = live
                self.process = live.process
                self._mark()
                live.process.send(self._opening(note))
                result = self._drain()
            if result is None:  # stopped
                finished = True
            elif result.get("is_error") and not self.cancel_event.is_set():
                message = str(result.get("result") or "").strip() or "; ".join(
                    str(e) for e in result.get("errors") or []) or str(result.get("subtype") or "error")
                reason = _error_reason(message)
                if reason == ErrorReason.AUTHENTICATION:
                    # The next turn starts afresh, with whatever sign-in or key there is by then,
                    # and the Harness menu shows the sign-in as it is now.
                    broken = True
                    if self.machine is None:
                        account.read_again(self.config_dir)
                    else:
                        account.read_again_there(self.machine)
                    if self.machine is not None:
                        message = f"{message} Sign in with `claude auth login` on {self.machine.name}."
                    elif "ANTHROPIC_API_KEY" not in (live.env or {}) and "claude auth login" not in message.lower():
                        message = f"{message} Sign in with `claude auth login` or add an Anthropic key in Model Services."
                raise LLMError(message=f"Claude Code: {message}", reason=reason,
                               provider=PROVIDER, model=self.model_id,
                               failure=plan_limit_failure(message, self.rate_limit))
            else:
                finished = True
            if self.session_id and live.identity[0] != self.session_id:
                live.identity = (self.session_id, *live.identity[1:])  # a fork now holds its own session
        except (machines.MachineAgentError, ConnectionError) as exc:
            raise LLMError(message=str(exc), reason=ErrorReason.INVALID_REQUEST, provider=PROVIDER,
                           model=self.model_id) from exc
        except ClaudeError as exc:
            broken = True
            if self.cancel_event.is_set():
                finished = True
            else:
                tail = self.process.stderr_tail().splitlines()[-1:] if self.process else []
                message = str(exc) + (f": {tail[0]}" if exc.exited and tail else "")
                raise LLMError(message=message, reason=_error_reason(message) if tail else ErrorReason.PROVIDER_INTERNAL,
                               provider=PROVIDER, model=self.model_id) from exc
        finally:
            for call_id in list(self.open_cards):
                self._end_card(call_id, "Stopped", True, "cancelled")
            if self.background:
                names = "; ".join(str(task.get("description") or task.get("task_type") or task_id)
                                  for task_id, task in self.background.items())
                self._add_text("text", "Still running in the background when this turn ended, "
                                       f"and stopped with it: {names}", None)
            if live is not None and getattr(live, "user_model", None) is not None:
                # what the turn's /model (or Claude Code's 1M rewrite) left in
                # the user's settings.json goes back (magpie ClaudeLaunchAfter)
                from openprogram.models.gateway.agents.claude_code import launch_after
                try:
                    launch_after(live.user_model, **self._users_settings())
                except Exception:  # noqa: BLE001 - the user's file is theirs to fix; the turn stands
                    _log.warning("Claude Code's model in settings.json not restored", exc_info=True)
            if live is not None:
                # A process that took steering may still hold a turn of it: no later turn reads that.
                # One with background work left does not close by itself.
                left = bool(self.background) or self.unanswered > 0 and self.cancel_event.is_set()
                client.pool().release(key, live, broken=broken or left or bool(self.last_steer_at)
                                      or not live.process.alive)
            if finished:
                self._remember_seen()
            elif self.own:
                self._save_own()  # what it wrote is the session's, though the turn failed
                held = self.held_id or getattr(self.req, "user_msg_id", None)
                if self.inited and held:
                    # The session holds the person's message (and any sent mid-turn): the next
                    # turn hands over only what follows; a retry of it goes on from ``prior``.
                    self._write_record(seen=False, holds=held)
            if self.marked:
                handoff.leave_running(self.marked)
        from openprogram.state.messages.reply_text import reply_text
        return reply_text(self.blocks).strip(), self.usage, self.tool_calls

    def _unresumable(self, exc: ClaudeError) -> bool:
        """Claude Code no longer has the session this turn resumes or forks: it said so and
        ended before starting it, and nothing was sent mid-turn that a new session would miss."""
        if not (exc.exited and not self.inited and not self.fresh and not self.reused
                and self.action in ("resume", "fork") and not self.last_steer_at
                and not self.cancel_event.is_set()):
            return False
        said = (self.process.stderr_tail() if self.process else "").lower()
        # The folder the session was made in can be gone from the machine; the project's is another then.
        moved = self.machine is not None and "is not there." in said and self.cwd != self._workdir()
        return "no conversation found" in said or moved

    def _start_over(self) -> None:
        self.fresh = True
        if self.marked:
            handoff.leave_running(self.marked)
            self.marked = None
        self.own = []
        self.own_saved = 0
        self.session_id = None
        self.resumed_seen = None

    def _opening(self, note: Optional[str]) -> dict:
        """The opening message, its uuid kept first: a sync reading it then knows it as this turn's."""
        message = self._opening_message(note)
        turn_files.ready(self.cwd)
        # A session started in place of one that is gone is kept once it begins (``init``).
        if self.session_id and not self.fresh:
            self._save_own()
        return message

    def _mark(self) -> None:
        """The app sync waits while this turn writes into the session (a fork's id comes with ``init``)."""
        if self.marked is None and self.session_id:
            self.marked = (PROVIDER, self.session_id)
            handoff.enter_running(self.marked)

    def _leave_plan(self) -> None:
        """An approved plan ends Plan here as it does in Claude Code, so the menu says what runs."""
        from openprogram.runtime.permissions.state import leave_plan
        try:
            mode = leave_plan(self.req.session_id, self.req, branch_id=getattr(self.req, "branch_id", None))
        except Exception:  # noqa: BLE001 - the next turn's mode is applied as chosen
            _log.warning("Plan not ended for %s", self.req.session_id, exc_info=True)
            return
        if not mode:
            return
        claude_mode = PERMISSION_MODES.get(mode, "default")
        try:
            assert self.process is not None
            # Not awaited: its answer arrives on the reader thread while this one drains.
            self.process.control_async({"subtype": "set_permission_mode", "mode": claude_mode})
        except ClaudeError:
            return
        if self.live is not None:
            self.live.mode = claude_mode

    def _remember_seen(self) -> None:
        self._write_record(seen=True)

    def _save_own(self) -> None:
        """Keep the uuids written so far, so the app sync never copies them back."""
        self.own_saved = len(self.own)
        self.own_saved_at = time.monotonic()
        self._write_record(seen=False)

    def _write_record(self, *, seen: bool, holds: Optional[str] = None) -> None:
        if not self.session_id or self.fresh and not self.inited:
            return  # a session started in place of a gone one that never began keeps the old record
        try:
            from openprogram.runtime.context.session_database import default_db
            db = default_db()
            key = self.thread_key
            record = handoff.read_records(db, self.req.session_id, PROVIDER, machines.id_of(self.machine)).get(key) or {}
            own = list(record.get("own_turns") or []) if record.get("thread_id") == self.session_id else []
            own = (own + [u for u in self.own if u not in own])[-_OWN_TURNS_KEPT:]
            update: dict = {"thread_id": self.session_id, "cwd": self.cwd, "own_turns": own}
            if self.machine is not None:
                update["machine"] = self.machine.id
            if seen:
                update.update(seen=self.assistant_msg_id, at=time.time())
            elif holds:
                update.update(handoff.held_record(self.history, holds, getattr(self.req, "user_text", None)))
            elif record.get("thread_id") != self.session_id:
                # A session resumed here has seen what its record said; a new one nothing yet.
                update.update(seen=self.resumed_seen)
            handoff.write_record(db, self.req.session_id, PROVIDER, key, update)
        except Exception:  # noqa: BLE001
            _log.warning("Claude Code session record not kept for %s", self.req.session_id, exc_info=True)

    def _drain(self) -> Optional[dict]:
        """Handle Claude Code's messages until its last ``result``; None when stopped."""
        assert self.process is not None
        stop_seen: Optional[float] = None
        steered = time.monotonic()
        ended: Optional[dict] = None  # a result, while another turn of Claude Code's may follow it
        ended_at = 0.0
        answer: Optional[dict] = None  # the last result that answered something
        while True:
            if ended is not None and (stop_seen is not None or not self._more_follows(ended, ended_at)):
                return ended
            if stop_seen is None and time.monotonic() - steered >= 0.5:
                steered = time.monotonic()
                self._steer()
            if self.cancel_event.is_set():
                if stop_seen is None:
                    stop_seen = time.monotonic()
                    try:
                        self.process.control_async({"subtype": "interrupt"})
                    except ClaudeError:
                        pass
                elif time.monotonic() - stop_seen > CANCEL_GRACE_SECONDS:
                    raise ClaudeError("Claude Code did not stop", exited=True)
            try:
                message = self.process.messages.get(timeout=0.1)
            except queue.Empty:
                continue
            kind = message.get("type")
            if kind == "openprogram/exited":
                if stop_seen is not None or ended is not None:
                    return None if ended is None else ended
                raise ClaudeError("Claude Code stopped unexpectedly", exited=True)
            if kind == "result":
                from openprogram.runtime.harnesses.usage import claude_result

                claude_result(self.usage, message)
                for model, info in (message.get("modelUsage") or {}).items():
                    if isinstance(info, dict) and info.get("contextWindow"):
                        _windows[model] = int(info["contextWindow"])
                if message.get("session_id"):
                    self.session_id = str(message["session_id"])
                if stop_seen is not None:
                    return None if message.get("is_error") else message
                if self._answers_background(message, first=answer is None):
                    self.unanswered = max(0, self.unanswered - 1)
                    if message.get("num_turns") == 0 and not message.get("is_error"):
                        # Completions answered together give one result each, all but the last empty.
                        message = answer or message
                answer = ended = message
                ended_at = time.monotonic()
                self.answer_by = ended_at + _STEER_QUIET_SECONDS
                continue
            if ended is not None and not message.get("parent_tool_use_id") and (
                    kind in ("assistant", "stream_event") or kind == "system" and message.get("subtype") == "init"):
                ended = None  # the turn that follows began
            if kind == "rate_limit_event":
                if isinstance(message.get("rate_limit_info"), dict):
                    self.rate_limit = message["rate_limit_info"]
            elif kind == "control_request":
                self._answer(message)
            elif kind == "system" and message.get("subtype") == "init" and message.get("session_id"):
                self.session_id = str(message["session_id"])
                self.inited = True
                self._mark()
                if self.fresh:
                    self._save_own()
            elif kind == "system":
                self._background(message)
            elif message.get("parent_tool_use_id"):
                continue  # a subagent's own steps: its outcome comes back as the tool's result
            elif kind == "stream_event":
                self._stream(message.get("event") or {})
            elif kind == "assistant":
                self._assistant(message)
            elif kind == "user":
                self._tool_results(message)

    def _more_follows(self, result: dict, ended_at: float) -> bool:
        """Whether, after ``result`` at ``ended_at``, Claude Code still has a turn to take here."""
        now = time.monotonic()
        failed = bool(result.get("is_error"))  # a failed turn waits for no background work
        for task in () if failed else self.background.values():
            limit = _BACKGROUND_COMMAND_SECONDS if task.get("task_type") == "local_bash" else _BACKGROUND_WORK_SECONDS
            # From the first result it outlived, so turns in between do not extend it.
            if now - task.setdefault("waited_from", now) < limit:
                return True
        if self.unanswered and not failed and now < self.answer_by:
            return True
        if not self.last_steer_at:
            return False
        # A message sent mid-turn may be answered as a turn of its own (T3 Code): this turn
        # goes on to that one's result. Surely so when it came after Claude Code last began a
        # message; maybe when its request was already out.
        pending = self.last_steer_at > self.last_start_at
        return now - max(ended_at, self.last_steer_at) < (_STEER_FOLLOW_SECONDS if pending else _STEER_QUIET_SECONDS)

    def _answers_background(self, result: dict, *, first: bool) -> bool:
        """Whether ``result`` ends a turn Claude Code took on background work that ended."""
        origin = result.get("origin")
        if isinstance(origin, dict):
            return origin.get("kind") == "task-notification"
        return not first and self.unanswered > 0  # a Claude Code that names no origin

    def _starts_in_background(self, task: dict) -> bool:
        """Whether a ``task_started`` is of background work. A Claude Code before 2.1.238 does not
        say it of a command or subagent; its tool call then does."""
        said = task.get("is_backgrounded")
        if isinstance(said, bool) or task.get("task_type") not in ("local_bash", "local_agent"):
            return said is not False
        card = self.open_cards.get(str(task.get("tool_use_id") or ""))
        return card is not None and json.loads(card["input"]).get("run_in_background") is True

    def _background(self, message: dict) -> None:
        """Keep the set of what runs in Claude Code's background.

        ``background_tasks_changed`` holds the whole set (Claude Code 2.1.203 and later);
        before the first one, and without them, ``task_started`` and its end are paired."""
        kind, task_id = message.get("subtype"), str(message.get("task_id") or "")
        if kind == "background_tasks_changed":
            self.background_listed = True
            before = self.background
            self.background = {}
            for task in message.get("tasks") or []:
                if isinstance(task, dict) and _is_awaited(task):
                    task_id = str(task.get("task_id") or "")
                    self.background[task_id] = {**before.get(task_id, {}), **task}
        elif kind == "task_notification":
            self.foreground.pop(task_id, None)
            if task_id in self.background:
                self.unanswered += 1
                self.answer_by = time.monotonic() + _FOLLOW_UP_SECONDS
                del self.background[task_id]
        elif self.background_listed:
            return
        elif kind == "task_started" and _is_awaited(message):
            held = self.background if self._starts_in_background(message) else self.foreground
            held[task_id] = {key: message.get(key) for key in ("description", "task_type")}
        elif kind == "task_updated" and (message.get("patch") or {}).get("is_backgrounded") and task_id in self.foreground:
            self.background[task_id] = self.foreground.pop(task_id)

    def _steer(self) -> None:
        """Messages the person sends while the turn runs go in as its next input (T3 Code, Paseo)."""
        for steer in steering.taken(self.req, self.execution_context, assistant_msg_id=self.assistant_msg_id,
                                    blocks=self.blocks, on_event=self.on_event, images=False):
            self.last_message = None
            assert self.process is not None
            steer_uuid = str(uuid.uuid4())
            self.own.append(steer_uuid)
            text = machines.message_text(self.req, self.machine, text=steer.text)
            self.process.send(self._user_message(text, priority="next", uuid=steer_uuid))
            self.last_steer_at = time.monotonic()
            self.held_id = steer.message_id

    def _stream(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "message_start":
            self.last_start_at = time.monotonic()
            self.current_message = str((event.get("message") or {}).get("id") or "") or None
        elif kind == "content_block_delta":
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                text, block = str(delta.get("text") or ""), "text"
            elif delta.get("type") == "thinking_delta":
                text, block = str(delta.get("thinking") or ""), "thinking"
            else:
                return
            if self.current_message:
                self.streamed.add(self.current_message)
            self._add_text(block, text, self.current_message)

    def _assistant(self, message: dict) -> None:
        if message.get("uuid"):
            self.own.append(str(message["uuid"]))
            if time.monotonic() - self.own_saved_at >= _OWN_SAVE_SECONDS:
                self._save_own()
        body = message.get("message") or {}
        message_id = str(body.get("id") or "") or None
        streamed = message_id in self.streamed
        for block in body.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "tool_use":
                from openprogram.state.store.session.external_import.claude_code import tool_name
                self._start_card(str(block.get("id") or ""), tool_name(str(block.get("name") or "tool")),
                                 block.get("input"))
            elif not streamed and kind == "text":
                self._add_text("text", str(block.get("text") or ""), message_id)
            elif not streamed and kind == "thinking":
                self._add_text("thinking", str(block.get("thinking") or ""), message_id)
        usage = body.get("usage")
        if isinstance(usage, dict):
            self._context(usage, body.get("model"))

    def _tool_results(self, message: dict) -> None:
        content = (message.get("message") or {}).get("content")
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                is_error = bool(block.get("is_error"))
                self._end_card(str(block.get("tool_use_id") or ""), _result_text(block.get("content")), is_error,
                               "error" if is_error else "completed")

    def _answer(self, message: dict) -> None:
        assert self.process is not None
        request = message.get("request") or {}
        request_id = str(message.get("request_id") or "")
        if request.get("subtype") == "mcp_message":
            self._host_tools(request_id, request)
            return
        if request.get("subtype") != "can_use_tool":
            self.process.send({"type": "control_response", "response": {
                "subtype": "error", "request_id": request_id,
                "error": f"OpenProgram does not handle {request.get('subtype')}"}})
            return
        tool = str(request.get("tool_name") or "tool")
        arguments = request.get("input") if isinstance(request.get("input"), dict) else {}
        # Its card's id, as the Agent SDK's protocol names it.
        call_id = str(request.get("tool_use_id") or "")
        deny = {"behavior": "deny", "message": "The person declined this."}
        from openprogram.runtime.harnesses import host_tools
        if host_tools.current() is not None and host_tools.is_own(tool):
            self.process.respond(request_id, {"behavior": "allow", "updatedInput": arguments})
            return  # decided when the call arrives, on the command it runs
        from openprogram.runtime.permissions import refusal
        from openprogram.runtime.permissions.approvals.live import ask_live_approval, live_owner_from
        owner = live_owner_from(self.execution_context, self.req.session_id, HARNESS_ID)
        if owner is None:
            self.refused[call_id] = refusal.outside_agent(tool, arguments, "NO_ONE_TO_APPROVE")
            self.process.respond(request_id, deny)
            return
        if tool == "AskUserQuestion" and isinstance(arguments.get("questions"), list):
            self._ask_questions(owner, request_id, call_id, arguments)
            return
        suggestions = request.get("permission_suggestions") or []
        from openprogram.state.store.session.external_import.claude_code import tool_name
        shown_tool, shown_arguments = tool_name(tool), arguments
        prompt, detail = f"允许执行 {shown_tool}？", str(request.get("decision_reason") or "")
        mode_allows = None
        if tool == "ExitPlanMode":
            # The plan itself is what is approved: shown as written, not as an argument list.
            prompt, detail, shown_arguments = "批准这个计划？", str(arguments.get("plan") or detail), {}
        else:
            # Claude Code asks when its own mode did not take (no auto mode on this
            # account, Bypass not allowed at launch) or was changed mid-turn: the
            # mode chosen here answers, not the person.
            from openprogram.runtime.harnesses.permissions import allowed_now, live_verdict
            verdict, why = live_verdict(self.req, tool=shown_tool, arguments=arguments)
            if verdict == "allow":
                self.process.respond(request_id, {"behavior": "allow", "updatedInput": arguments})
                return
            if verdict == "deny":
                self.refused[call_id] = refusal.outside_agent(shown_tool, arguments, why)
                self.process.respond(request_id, {"behavior": "deny",
                                                  "message": "A permission rule denies this."})
                return
            mode_allows = allowed_now(self.req, tool=shown_tool, arguments=arguments)
        decision = ask_live_approval(
            owner, tool=shown_tool, arguments=shown_arguments, prompt=prompt, detail=detail,
            reason=detail if tool != "ExitPlanMode" else "",
            allowed_scopes=("once", "session") if suggestions else ("once",),
            risk_level="high" if tool in ("Bash", "PowerShell") else "medium",
            publish=self.on_event, cancel_event=self.cancel_event, ended=self._gone(request_id),
            allowed_now=mode_allows, call=(self.assistant_msg_id, call_id),
        )
        if self._taken_back(request_id):
            return  # Claude Code took it back: an answer now would only interrupt what it went on with
        if decision.allowed:
            answer: dict = {"behavior": "allow", "updatedInput": arguments}
            if decision.scope in ("session", "always") and suggestions:
                answer["updatedPermissions"] = suggestions
            self.process.respond(request_id, answer)
            if tool == "ExitPlanMode":
                self._leave_plan()
        else:
            if decision.outcome == "deny":
                self.refused[call_id] = refusal.declined(shown_tool, shown_arguments, note=decision.note)
            self.process.respond(request_id, {**deny, "interrupt": decision.outcome != "deny"})


    def _host_tools(self, request_id: str, request: dict) -> None:
        """Answer an MCP message to OpenProgram's own server, off the turn's thread: a call can
        wait for the person, and Claude Code goes on writing meanwhile."""
        from openprogram.runtime.harnesses import host_tools
        access, process = host_tools.current(), self.process
        assert process is not None

        def run() -> None:
            reply = host_tools.answer(access, request.get("message")) if access is not None else None
            try:
                # A notification has nothing to answer; the control request still is answered.
                process.respond(request_id, {"mcp_response": reply or {"jsonrpc": "2.0", "result": {}}})
            except ClaudeError:
                _log.debug("Claude Code left before its call was answered", exc_info=True)

        threading.Thread(target=run, name="claude-host-tools", daemon=True).start()

    def _taken_back(self, request_id: str) -> bool:
        """Whether Claude Code withdrew the request; its id is forgotten, so a kept process
        reusing it later is answered."""
        withdrawn = self.process.withdrawn if self.process is not None else set()
        if request_id in withdrawn:
            withdrawn.discard(request_id)
            return True
        return False

    def _gone(self, request_id: str):
        """Whether a request waiting on the person is gone: Claude Code stopped, or took it back."""
        process = self.process
        return lambda: process is None or not process.alive or request_id in process.withdrawn

    def _ask_questions(self, owner, request_id: str, call_id: str, arguments: dict) -> None:
        """Claude Code's questions on OpenProgram's question card; the answers go back
        as the tool's ``answers`` (question text → the picked labels, comma-joined)."""
        from openprogram.runtime.permissions.approvals.live import ask_live_questions
        from openprogram.runtime.permissions.attended import stepped_away
        if stepped_away(self.req.session_id):
            self.process.respond(request_id, {"behavior": "deny", "message": (
                "The person is away (Unattended) and cannot be asked. Go on with your best judgement "
                "and say what you assumed.")})
            return
        asked = [q for q in arguments["questions"] if isinstance(q, dict) and q.get("question")]
        reply = ask_live_questions(owner, [_card_question(q) for q in asked],
                                   publish=self.on_event, cancel_event=self.cancel_event,
                                   ended=self._gone(request_id), call=(self.assistant_msg_id, call_id))
        if self._taken_back(request_id):
            return  # taken back by Claude Code: nothing to answer
        if reply.outcome == "answered":
            answers = {str(q["question"]): ", ".join(a) if isinstance(a, list) else str(a)
                       for q, a in zip(asked, reply.value)}
            self.process.respond(request_id, {"behavior": "allow",
                                              "updatedInput": {**arguments, "answers": answers}})
        elif reply.outcome == "declined":
            note = f"The person did not pick an answer and wrote instead: {reply.value}" if reply.value \
                else "The person declined to answer."
            self.process.respond(request_id, {"behavior": "deny", "message": note})
        else:
            self.process.respond(request_id, {"behavior": "deny", "message": "The person did not answer.",
                                              "interrupt": True})


def _card_question(question: dict) -> dict:
    """One of Claude Code's questions as OpenProgram's card asks it (as ``ask_user_question`` does)."""
    options = [o for o in question.get("options") or [] if isinstance(o, dict) and o.get("label")]
    hints = [f"  • {o['label']}: {o['description']}" for o in options if o.get("description")]
    return {
        "prompt": "\n".join([str(question["question"]), *hints]), "question_title": str(question["question"]),
        "options": [str(o["label"]) for o in options],
        "option_descriptions": {str(o["label"]): str(o["description"]) for o in options if o.get("description")},
        "multi": bool(question.get("multiSelect")), "allow_custom": True,
    }


def _synced_since(records: dict, session_id: Optional[str], since: float) -> bool:
    """The app sync moved ``session_id`` on after ``since``."""
    return bool(session_id) and any(
        isinstance(r, dict) and r.get("thread_id") == session_id and float(r.get("synced_at") or 0) > since
        for r in (records or {}).values())
