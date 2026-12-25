"""One conversation turn run by DeepSeek Harness over ACP.

DeepSeek Harness makes the model calls and runs its own tools; this module
sends the person's message as ``session/prompt`` and turns the session's
updates into the chat's frames and cards: committed thoughts and replies
(``agent_thought_chunk``, ``agent_message_chunk``), tool calls and their
results (``tool_call``, ``tool_call_update``) and context use
(``usage_update``). Its permission requests reach the person as live
waits, unless the branch runs with full access. Stop is ``session/cancel``.

The session is a real DeepSeek Harness session saved with the app's own,
kept per branch in the conversation's ``harness_threads`` like a Codex
thread: a conversation synced from the app continues its session, and
turns the session did not run reach it as a handoff transcript (ACP has
no fork, so a new branch starts a session with one). The ids of the
messages it wrote here are kept as ``own_turns`` so the app sync does
not write them twice.
"""
from __future__ import annotations

import json
import logging
import queue
import threading
import time
from typing import Any, Optional

from openprogram.runtime.harnesses import folder_files, handoff, split_ref, turn_files
from openprogram.runtime.harnesses.codex.client import AppServer, AppServerError
from openprogram.runtime.harnesses.deepseek import client
from openprogram.runtime.harnesses.machine import id_of

_log = logging.getLogger(__name__)

PROVIDER = "deepseek-harness"
HARNESS_ID = "deepseek-harness"
_OWN_TURNS_KEPT = 500
#: How long a Stop waits for the turn to end before the process is stopped.
CANCEL_GRACE_SECONDS = 8.0
#: A turn's longest wait for its prompt to settle.
PROMPT_TIMEOUT_SECONDS = 6 * 60 * 60
_EFFORT_ORDER = ["off", "minimal", "low", "medium", "high", "xhigh", "max"]


def dsh_effort(effort: Optional[str], supported: Optional[list[str]]) -> Optional[str]:
    """DeepSeek Harness's reasoning effort nearest OpenProgram's ``effort``; None keeps the session's."""
    value = str(effort or "").strip().lower()
    if not value or value in ("auto", "default"):
        return None
    value = {"none": "off"}.get(value, value)
    if not supported:
        return value
    if value in supported:
        return value
    if value not in _EFFORT_ORDER:
        return None
    rank = _EFFORT_ORDER.index(value)
    known = [level for level in supported if level in _EFFORT_ORDER]
    if not known:
        return None
    return min(known, key=lambda level: (abs(_EFFORT_ORDER.index(level) - rank), -_EFFORT_ORDER.index(level)))


def _error_reason(message: str):
    from openprogram.models.providers.failures.errors import ErrorReason
    text = message.lower()
    if "balance" in text or "quota" in text or "rate limit" in text or "429" in text:
        return ErrorReason.RATE_LIMIT
    if "unauthorized" in text or "api key" in text or "401" in text:
        return ErrorReason.AUTHENTICATION
    if "context" in text and ("length" in text or "window" in text):
        return ErrorReason.CONTEXT_LENGTH
    return ErrorReason.UNKNOWN


def _content_text(content: Any) -> str:
    """The text of ACP content: a block, a list of blocks, or tool-call content entries."""
    if isinstance(content, dict):
        if content.get("type") == "text":
            return str(content.get("text") or "")
        if content.get("type") == "content":
            return _content_text(content.get("content"))
        return ""
    if isinstance(content, list):
        return "\n".join(part for part in (_content_text(c) for c in content) if part)
    return ""


class DeepSeekHarnessEngine:
    """The engine registered for ``deepseek-harness``."""

    provider = PROVIDER
    label = "DeepSeek Harness"
    keeps_helper_threads_apart = True

    @property
    def turn(self) -> type:
        return DshTurn

    def run_turn(self, *, req, history, on_event, cancel_event, assistant_msg_id,
                 ordered_blocks_out, execution_context) -> tuple[str, dict, list[dict]]:
        return self.turn(
            req=req, history=history or [], on_event=on_event, cancel_event=cancel_event,
            assistant_msg_id=assistant_msg_id or f"{req.user_msg_id}_reply",
            ordered_blocks_out=ordered_blocks_out, execution_context=execution_context,
        ).run()


class DshTurn:
    """One turn in an ACP agent; another ACP agent's turn (Gemini CLI's) sets its own
    names, client module and session calls on a subclass."""

    provider = PROVIDER
    harness_id = HARNESS_ID
    label = "DeepSeek Harness"
    #: The client module: ``pool()``, ``model_id``, ``option_value``, ``read_options``.
    acp: Any = client
    #: The ACP call that reopens a saved session.
    resume_method = "session/resume"
    #: The machine the agent runs on, or None for this computer (``harnesses.machine``).
    machine: Any = None
    #: The session keeps the person's message once the prompt was sent, though the turn
    #: failed. Without it only messages the agent wrote (their ``messageId``) say so.
    holds_sent_prompt = False
    #: The agent sends a command as the title of its call, and no ``rawInput``.
    titles_commands = False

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
        self.messages: "queue.Queue[dict]" = queue.Queue()
        self.session_id: Optional[str] = None
        self.cwd: Optional[str] = None
        self.message_ids: list[str] = []
        self.last_message: Optional[str] = None
        self.open_cards: dict[str, dict] = {}
        self.refused: dict[str, Any] = {}  # why a call was not let run, by its id (``permissions.refusal``)
        #: The kind of each tool call, by id, from the update that named it.
        self.kinds: dict[str, str] = {}
        self.server: Optional[AppServer] = None
        self.thread_key = handoff.thread_key(req, history)
        self.pool_key = f"{req.session_id}:{self.thread_key}"
        self.prompt_sent = threading.Event()
        self.settled = False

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
            if message_id != self.last_message and last["text"] and not last["text"][-1].isspace():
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
        if call_id in self.open_cards:
            return
        if not isinstance(arguments, dict):
            arguments = {"input": arguments}
        # A card's input is its arguments as JSON, as OpenProgram's own tools' are.
        shown = json.dumps(arguments, ensure_ascii=False, default=str)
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

    def _context(self, used: int, size: int) -> None:
        self.usage["context_tokens"] = used
        self.usage["agent_iteration_count"] += 1
        self.on_event({"type": "chat_response", "data": {
            "type": "context_usage", "session_id": self.req.session_id, "msg_id": self.req.user_msg_id,
            "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0},
            "model": f"{self.provider}/{self.model_id}" if self.model_id else self.provider,
            "context_window": size, "context_tokens": used,
        }})

    # -- setup ------------------------------------------------------------

    def _launch(self) -> tuple[list[str], dict[str, str]]:
        """The process's extra arguments and environment: the person's own
        setup over OpenProgram's gateway while their dsh is on it."""
        return client.launch_args(), {}

    def _options_of(self, answer: Any) -> list:
        """The session's config options in an answer to ``session/new`` or its reopening."""
        return (answer or {}).get("configOptions") or []

    def _reason(self, message: str):
        return _error_reason(message)

    def _settled(self, answer: Any) -> None:
        """A matching ACP response carries the stop reason and optional token counts."""
        if not isinstance(answer, dict):
            return
        if self.cancel_event.is_set() and answer.get("stopReason") == "cancelled":
            self.usage["cancellation"] = "acknowledged"
        counts = answer.get("usage")
        if isinstance(counts, dict):
            from openprogram.runtime.harnesses.usage import add_counts

            add_counts(
                self.usage, input_tokens=counts.get("inputTokens"), output_tokens=counts.get("outputTokens"),
                cache_read_tokens=counts.get("cachedReadTokens"), cache_write_tokens=counts.get("cachedWriteTokens"),
            )

    def _reopened(self) -> None:
        """A saved session was reopened in this process."""

    def _remember_models(self, options: list) -> None:
        """Keep the models a live session offers as the harness's listing."""
        try:
            from openprogram.runtime.harnesses.models import remember_options
            remember_options(self.harness_id, options)
        except Exception:  # noqa: BLE001 - the listing is read again later
            _log.debug("%s models not kept", self.label, exc_info=True)

    def _workdir(self) -> str:
        import os
        try:
            from openprogram.runtime.conversation.session_settings.workdir import runtime_location_for
            workdir = runtime_location_for(self.req.session_id, branch_id=getattr(self.req, "branch_id", None)).get("workdir")
            if workdir:
                return str(workdir)
        except Exception:  # noqa: BLE001 - the server's folder is never a conversation's
            _log.debug("workdir not resolved for %s", self.req.session_id, exc_info=True)
        return os.path.expanduser("~")

    @staticmethod
    def _mcp_servers() -> list[dict]:
        """OpenProgram's tools for the conversation (``host_tools``), beside the agent's own servers."""
        from openprogram.runtime.harnesses import host_tools
        access = host_tools.current()
        return access.acp_servers() if access is not None else []

    def _session(self, server: AppServer, fresh: bool) -> tuple[Optional[str], list]:
        """Open the branch's session; returns the handoff for its prompt and its config options."""
        from openprogram.runtime.context.session_database import default_db

        db = default_db()
        key = self.thread_key
        records = handoff.read_records(db, self.req.session_id, self.provider, id_of(self.machine))
        plan = handoff.plan_thread(records, key, self.history, getattr(self.req, "user_text", None))
        loaded: set = server.__dict__.setdefault("loaded_sessions", set())
        loaded_at: dict = server.__dict__.setdefault("loaded_at", {})
        options: list = server.__dict__.setdefault("options", {}).get(plan.thread_id or "", [])
        note: Optional[str] = None
        session_id: Optional[str] = None
        cwd = self._workdir()
        if plan.action == "resume":
            session_id = plan.thread_id
            record = next((r for r in records.values() if isinstance(r, dict) and r.get("thread_id") == session_id), {})
            # A session resumes only in the folder it was made in.
            imported = (db.get_session(self.req.session_id) or {}).get("imported_from") or {} if self.machine is None else {}
            cwd = str(record.get("cwd") or (imported.get("cwd") if isinstance(imported, dict) else None) or cwd)
            if session_id in loaded and not fresh and _synced_since(records, session_id, loaded_at.get(session_id, 0)):
                # The app added turns since this process read the session.
                try:
                    server.request("session/close", {"sessionId": session_id})
                    loaded.discard(session_id)
                except AppServerError as exc:
                    if exc.exited:
                        raise
                    # Still open here: the turn goes on in it rather than in a new session.
                    _log.info("%s session %s not reloaded (%s)", self.label, session_id, exc)
            if cwd != self._workdir():
                # The conversation's folder was asked about before the turn (``execution.ExternalTurn``).
                folder_files.require(self.provider, self.label, cwd, self.machine, resumed=True)
            if fresh or session_id not in loaded:
                try:
                    answer = server.request(self.resume_method, {"sessionId": session_id, "cwd": cwd,
                                                                 "mcpServers": self._mcp_servers()}, timeout=120)
                    options = self._options_of(answer)
                    self._reopened()
                except AppServerError as exc:
                    if exc.exited:
                        raise
                    _log.info("%s session %s not resumed (%s); starting another", self.label, session_id, exc)
                    session_id, plan = None, handoff.ThreadPlan("start", missed=list(self.history))
                    cwd = self._workdir()
            note = handoff.handoff_text(plan.missed) if session_id else None
        created = session_id is None
        if session_id is None:
            missed = plan.missed if plan.action != "fork" else list(self.history)
            answer = server.request("session/new", {"cwd": cwd, "mcpServers": self._mcp_servers()}, timeout=120)
            session_id = (answer or {}).get("sessionId")
            if not session_id:
                raise AppServerError(f"{self.label} did not start a session")
            options = self._options_of(answer)
            note = handoff.handoff_text(missed)
        if session_id not in loaded:
            loaded_at[session_id] = time.time()
        loaded.add(session_id)
        server.__dict__["options"][session_id] = options
        self.session_id, self.cwd = session_id, cwd
        record: dict = {"thread_id": session_id, "cwd": cwd, **_machine_field(self.machine)}
        if (records.get(key) or {}).get("thread_id") != session_id:
            # This branch's first record of the session: a resumed one holds this branch's
            # history up to the handoff it has yet to read, a new one nothing yet.
            record.update(seen=None if created else handoff.resumed_position(self.history, plan),
                          own_turns=[], shared=False)
        handoff.write_record(db, self.req.session_id, self.provider, key, record)
        if created:
            # A new session's current model is the harness's default; a resumed one's is its own.
            self._remember_models(options)
        return note, options

    def _configure(self, server: AppServer, options: list) -> None:
        """Pick the branch's model and effort for the session, where they differ."""
        def current(options: list) -> dict:
            return {o.get("id"): o.get("currentValue") for o in options if isinstance(o, dict)}

        def setting(config_id: str, value: str) -> list:
            answer = server.request("session/set_config_option",
                                    {"sessionId": self.session_id, "configId": config_id, "value": value})
            return (answer or {}).get("configOptions") or options

        model = self.model_id
        on_gateway = getattr(self.acp, "gateway_model", None)
        if model and on_gateway is not None and on_gateway(model):
            model = None  # never through OpenProgram's own gateway: the session's own start
        if model and model.lower() not in ("default", "auto"):
            now = current(options).get("model")
            if not now or self.acp.model_id(str(now)) != model:
                options = setting("model", self.acp.option_value(model))
        now = current(options).get("model")
        own = self.acp.own_model() if on_gateway is not None and now and on_gateway(self.acp.model_id(str(now))) else ""
        if own:
            # a session the person's dsh started on the gateway goes on their own start here
            options = setting("model", self.acp.option_value(own))
        # The model's own effort levels, read after it is chosen.
        _, efforts, _ = self.acp.read_options(options)
        # A model with no effort levels takes none; Auto asks for the model's own again,
        # since an effort set earlier stays with the session.
        effort = (dsh_effort(getattr(self.req, "thinking_effort", None), efforts)
                  or self._default_effort()) if efforts else None
        if effort and current(options).get("reasoning_effort") != effort:
            options = setting("reasoning_effort", effort)
        server.__dict__.setdefault("options", {})[self.session_id] = options

    def _default_effort(self) -> Optional[str]:
        try:
            from openprogram.runtime.harnesses.models import harness_model
            listed = harness_model(self.provider, self.model_id or "default", self.machine)
            return (listed or {}).get("default_effort")
        except Exception:  # noqa: BLE001 - the session keeps its effort
            return None

    def _prompt_text(self, note: Optional[str], *, strip_images: bool = False) -> str:
        from openprogram.runtime.harnesses.machine import message_text
        from openprogram.state.authority import render_outside_input
        raw_text = message_text(self.req, self.machine, strip_images=strip_images)
        # Anyone but the local owner goes in the speaker envelope; a failure here must
        # not send their words as the owner's, so it is not caught.
        text = handoff.with_outside_notes(self.req, render_outside_input(self.req, raw_text))
        return f"{note}\n\n{text}" if note else text

    def _prompt(self, server: AppServer, note: Optional[str]) -> list[dict]:
        """The prompt's blocks: the text, and the attached images where the agent reads them."""
        images = [a for a in self.req.attachments or [] if isinstance(a, dict) and a.get("type") == "image"]
        blocks: list[dict] = []
        left = 0
        for image in images:
            data = image.get("data")
            if not data and image.get("path"):
                try:
                    import base64
                    from pathlib import Path
                    data = base64.b64encode(Path(str(image["path"])).read_bytes()).decode("ascii")
                except OSError:
                    data = None
            if getattr(server, "takes_images", False) and isinstance(data, str) and data:
                blocks.append({"type": "image", "data": data,
                               "mimeType": str(image.get("media_type") or "image/png").partition(";")[0]})
            else:
                left += 1
        text = self._prompt_text(note, strip_images=bool(blocks))
        if left:
            # Never dropped unsaid: the agent can tell the person it did not see them.
            text += (f"\n\n[{left} attached image{'s' if left > 1 else ''} could not be passed on "
                     f"to {self.label}.]")
        return [{"type": "text", "text": text}, *blocks]

    # -- the turn ---------------------------------------------------------

    def run(self) -> tuple[str, dict, list[dict]]:
        self.acp.pool().wait_closed(self.pool_key, self.cancel_event)
        if self.cancel_event.is_set():
            return "", self.usage, self.tool_calls  # stopped before it started
        extra_args, env = self._launch()
        there = {"machine": self.machine, "cwd": self._workdir()} if self.machine is not None else {}
        try:
            server, fresh = self.acp.pool().acquire(self.pool_key, extra_args=extra_args, env=env, **there)
        except AppServerError as exc:
            if self.machine is None:
                raise
            from openprogram.models.providers.failures.errors import ErrorReason, LLMError
            raise LLMError(message=str(exc), reason=ErrorReason.INVALID_REQUEST, provider=self.provider,
                           model=self.model_id) from exc
        self.server = server
        unlisten = server.listen(self._listen)
        crashed = finished = False
        marked: Optional[tuple[str, str]] = None
        try:
            note, options = self._session(server, fresh)
            marked = (self.provider, str(self.session_id))
            handoff.enter_running(marked)
            if self.cancel_event.is_set():
                return "", self.usage, self.tool_calls  # stopped before it was sent
            self._configure(server, options)
            if self.cancel_event.is_set():
                return "", self.usage, self.tool_calls
            outcome: dict = {}

            def prompt() -> None:
                try:
                    prompt_blocks = self._prompt(server, note)
                    if self.cancel_event.is_set():
                        return
                    self.prompt_sent.set()
                    outcome["answer"] = server.request("session/prompt", {
                        "sessionId": self.session_id,
                        "prompt": prompt_blocks,
                    }, timeout=PROMPT_TIMEOUT_SECONDS)
                except AppServerError as exc:
                    outcome["error"] = exc
                finally:
                    self.messages.put({"method": "openprogram/settled"})

            turn_files.ready(self.cwd)
            threading.Thread(target=prompt, name="dsh-prompt", daemon=True).start()
            self._drain()
            if "answer" in outcome:
                self._settled(outcome["answer"])
            error = outcome.get("error")
            if isinstance(error, AppServerError):
                if error.exited:
                    raise error
                if not self.cancel_event.is_set():
                    from openprogram.models.providers.failures.errors import LLMError
                    message = str(error).removeprefix("Internal error: ").removeprefix("turn failed: ")
                    raise LLMError(message=f"{self.label}: {message}", reason=self._reason(message),
                                   provider=self.provider, model=self.model_id)
            finished = True
        except AppServerError as exc:
            crashed = exc.exited or not server.alive or self.prompt_sent.is_set() and not self.settled
            if self.cancel_event.is_set() and crashed:
                finished = True
            else:
                from openprogram.models.providers.failures.errors import ErrorReason, LLMError
                tail = server.stderr_tail().splitlines()[-1:] if crashed else []
                said = str(exc) if str(exc).startswith(self.label) else f"{self.label}: {exc}"
                message = said if not crashed else f"{self.label} stopped unexpectedly" + (f": {tail[0]}" if tail else ".")
                raise LLMError(message=message, reason=ErrorReason.PROVIDER_INTERNAL if crashed else self._reason(str(exc)),
                               provider=self.provider, model=self.model_id) from exc
        except BaseException:
            # Anything else leaves a prompt running with nobody reading it: stop it and the process.
            if self.prompt_sent.is_set() and not self.settled:
                crashed = True
                try:
                    server.notify("session/cancel", {"sessionId": self.session_id})
                except AppServerError:
                    pass
            raise
        finally:
            unlisten()
            for call_id in list(self.open_cards):
                self._end_card(call_id, "Stopped", True, "cancelled")
            if crashed or not server.alive:
                self.acp.pool().discard(self.pool_key, server)
            else:
                self.acp.pool().release(self.pool_key, server)
            accepted = bool(
                self.message_ids
                or self.blocks
                or self.tool_calls
                or (self.holds_sent_prompt and self.prompt_sent.is_set())
            )
            if finished and (not self.cancel_event.is_set() or accepted):
                self._remember_seen()
            elif not finished and (self.message_ids or (self.holds_sent_prompt and self.prompt_sent.is_set())):
                # What it wrote is the session's, though the turn failed: the session holds the
                # person's message, so the next turn hands over only what comes after it.
                self._remember_seen(seen=False, holds=getattr(self.req, "user_msg_id", None))
            if marked:
                handoff.leave_running(marked)
        from openprogram.state.messages.reply_text import reply_text
        return reply_text(self.blocks).strip(), self.usage, self.tool_calls

    def _remember_seen(self, *, seen: bool = True, holds: Optional[str] = None) -> None:
        if not self.session_id:
            return
        try:
            from openprogram.runtime.context.session_database import default_db
            db = default_db()
            key = self.thread_key
            own = list((handoff.read_records(db, self.req.session_id, self.provider).get(key) or {}).get("own_turns") or [])
            own = (own + [m for m in self.message_ids if m not in own])[-_OWN_TURNS_KEPT:]
            update: dict = {"thread_id": self.session_id, "cwd": self.cwd, "own_turns": own, **_machine_field(self.machine)}
            if seen:
                update.update(seen=self.assistant_msg_id, at=time.time())
            elif holds:
                update.update(handoff.held_record(self.history, holds, getattr(self.req, "user_text", None)))
            handoff.write_record(db, self.req.session_id, self.provider, key, update)
        except Exception:  # noqa: BLE001 - the next turn hands off what it cannot tell
            _log.warning("%s session record not kept for %s", self.label, self.req.session_id, exc_info=True)

    def _listen(self, message: dict) -> bool:
        params = message.get("params") if isinstance(message.get("params"), dict) else {}
        if params.get("sessionId") and self.session_id and params["sessionId"] != self.session_id:
            return False
        if message.get("method") not in ("session/update", "session/request_permission", "openprogram/exited"):
            return False
        if message.get("method") == "session/update" and not self.prompt_sent.is_set():
            return True  # a late update of an earlier turn, not this one's
        self.messages.put(message)
        return True

    def _drain(self) -> None:
        stop_seen: Optional[float] = None
        while True:
            if self.cancel_event.is_set() and self.prompt_sent.is_set():
                if stop_seen is None:
                    stop_seen = time.monotonic()
                    try:
                        assert self.server is not None
                        self.server.notify("session/cancel", {"sessionId": self.session_id})
                    except AppServerError:
                        _log.debug("%s cancel not sent", self.label, exc_info=True)
                elif time.monotonic() - stop_seen > CANCEL_GRACE_SECONDS:
                    assert self.server is not None
                    self.server.kill()
                    return
            try:
                message = self.messages.get(timeout=0.1)
            except queue.Empty:
                continue
            method = message.get("method")
            if method == "openprogram/settled":
                self.settled = True
                return
            if method == "openprogram/exited":
                raise AppServerError(f"{self.label} stopped", exited=True)
            if method == "session/request_permission":
                self._answer(message)
            else:
                update = (message.get("params") or {}).get("update") or {}
                if update.get("toolCallId") and update.get("kind"):
                    self.kinds[str(update["toolCallId"])] = str(update["kind"])
                self._update(update)

    def _update(self, update: dict) -> None:
        kind = update.get("sessionUpdate")
        message_id = update.get("messageId")
        # Every message it writes, a tool call's too, so the app sync knows the turn as this one's.
        if message_id and str(message_id) not in self.message_ids:
            self.message_ids.append(str(message_id))
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            text = _content_text(update.get("content"))
            self._add_text("text" if kind == "agent_message_chunk" else "thinking", text, message_id)
        elif kind == "tool_call":
            self._start_card(str(update.get("toolCallId") or ""), str(update.get("title") or "tool"),
                             update.get("rawInput") if update.get("rawInput") is not None else {})
        elif kind == "tool_call_update":
            status = update.get("status")
            if status in ("completed", "failed"):
                result = _content_text(update.get("content"))
                if not result and update.get("rawOutput") is not None:
                    result = json.dumps(update["rawOutput"], ensure_ascii=False, default=str)
                self._end_card(str(update.get("toolCallId") or ""), result, status == "failed",
                               "error" if status == "failed" else "completed")
        elif kind == "usage_update":
            used, size = update.get("used"), update.get("size")
            if isinstance(used, int) and isinstance(size, int) and size > 0:
                self._context(used, size)

    def _answer(self, message: dict) -> None:
        assert self.server is not None
        params = message.get("params") or {}
        call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        call_id = str(call.get("toolCallId") or "")
        card = self.open_cards.get(call_id) or {}
        allow = {"outcome": {"outcome": "selected", "optionId": _option(params, "allow_once", "allow-once")}}
        reject = {"outcome": {"outcome": "selected", "optionId": _option(params, "reject_once", "reject-once")}}
        from openprogram.runtime.harnesses.permissions import (
            allowed_now, current_request, evaluate_harness_permission, names_a_tool,
        )
        # The request names its tool call and may leave out what the call's updates said (ACP
        # ``ToolCallUpdate``); the card may not exist yet.
        tool, known = str(call.get("title") or ""), str(card.get("tool") or "")
        if not tool or names_a_tool(known) and not names_a_tool(tool):
            tool = known or "tool"
        said = call.get("rawInput") if isinstance(call.get("rawInput"), dict) else {}
        arguments = {**_loads(card.get("input") or {}), **said}
        kind = str(call.get("kind") or self.kinds.get(call_id) or "")
        if self.titles_commands and kind == "execute" and "command" not in arguments:
            arguments["command"] = tool
        from openprogram.runtime.permissions import refusal
        # The mode chosen now: one changed while the turn runs decides this request.
        verdict, reason = evaluate_harness_permission(
            current_request(self.req), tool=tool, arguments=arguments, kind=kind,
        )
        from openprogram.runtime.harnesses import host_tools
        if host_tools.current() is not None and host_tools.is_own(tool, arguments):
            verdict = "allow"  # decided when the call arrives, on the command it runs
        if verdict == "allow":
            self.server.respond(message["id"], allow)
            return
        if verdict == "deny":
            self.refused[call_id] = refusal.outside_agent(tool, arguments, reason)
            self.server.respond(message["id"], reject)
            return
        from openprogram.runtime.permissions.approvals.live import ask_live_approval, live_owner_from
        owner = live_owner_from(self.execution_context, self.req.session_id, self.harness_id)
        if owner is None:
            self.refused[call_id] = refusal.outside_agent(tool, arguments, "NO_ONE_TO_APPROVE")
            self.server.respond(message["id"], reject)
            return
        decision = ask_live_approval(
            owner, tool=tool, arguments=arguments, prompt=f"允许执行 {tool}？", detail="",
            allowed_scopes=("once",), risk_level="high" if kind == "execute" else "medium",
            publish=self.on_event, cancel_event=self.cancel_event,
            ended=lambda server=self.server: server is None or not server.alive,
            allowed_now=allowed_now(self.req, tool=tool, arguments=arguments, kind=kind),
            call=(self.assistant_msg_id, call_id),
        )
        if decision.allowed:
            self.server.respond(message["id"], allow)
        elif decision.outcome == "deny":
            self.refused[call_id] = refusal.declined(tool, arguments, note=decision.note)
            self.server.respond(message["id"], reject)
        else:
            self.server.respond(message["id"], {"outcome": {"outcome": "cancelled"}})


def _machine_field(machine: Any) -> dict[str, str]:
    """What a thread record says of where its session is kept; nothing for this computer."""
    return {"machine": machine.id} if machine is not None else {}


def _option(params: dict, kind: str, fallback: str) -> str:
    """The id of the option of ``kind`` the request offers (ACP ``options``), else the usual one."""
    for option in params.get("options") or []:
        if isinstance(option, dict) and option.get("kind") == kind and option.get("optionId"):
            return str(option["optionId"])
    return fallback


def _loads(text: Any) -> dict:
    try:
        value = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        return {"input": text}
    return value if isinstance(value, dict) else {"input": value}


def _synced_since(records: dict, session_id: str, since: float) -> bool:
    """The app sync moved ``session_id`` on after ``since``."""
    return any(isinstance(r, dict) and r.get("thread_id") == session_id
               and float(r.get("synced_at") or 0) > since for r in (records or {}).values())
