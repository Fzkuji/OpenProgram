"""One conversation turn answered by the person's ``cursor-agent``.

A ``cursor-agent`` chat synced from Cursor goes on there: each turn is one
``cursor-agent -p --resume <chat id>`` run in the chat's folder (Cursor keeps
a chat under the folder it was made in, so magpie resumes one the same way),
and what it writes (``client``) becomes the chat's frames and cards: thinking
and text as they come, each tool call by OpenProgram's own tool name
(``tool_names.named_call``, as a synced chat's calls are named), and its
result. A conversation started here on Cursor starts a chat with
``cursor-agent create-chat`` in the conversation's folder. Stop ends the
process. The Cursor editor's own chats cannot be resumed by ``cursor-agent``
and are never put on this engine.

Full access runs it with ``--force``, which lets it run any command it was
not told to refuse; in every other mode it runs without, and a command it is
not allowed to run is refused by Cursor, which the call's card says. Pictures
are not passed on: the message says so.

The chat is kept per branch in the conversation's ``harness_threads``, with
the ids of the turns it ran (``own_turns``: the person's messages in the
chat's ``store.db``, read back once the turn ends, ``cursor.turn_ids``), so
the app sync does not write them twice; turns said here and not in the chat
reach it as a handoff transcript before the message. ``cursor-agent`` has no
fork, so a new branch starts a chat with one.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Optional

from openprogram.runtime.harnesses import folder_files, handoff, launch, split_ref, turn_files
from openprogram.runtime.harnesses.cursor import client

_log = logging.getLogger(__name__)

PROVIDER = "cursor-harness"
HARNESS_ID = "cursor"
LABEL = "Cursor"
_OWN_TURNS_KEPT = 1000
#: How often a running turn looks at Stop while it waits for the next line.
POLL_SECONDS = 0.1
#: How long a run may take to write its first line (a run waiting for a sign-in writes none).
FIRST_EVENT_SECONDS = 120.0
#: A turn's longest run.
TURN_SECONDS = 6 * 60 * 60
#: What a card of a command Cursor refused says, outside Full access.
REFUSED_NOTE = ("Cursor did not run this: outside Full access it refuses what it is not allowed to run. "
                "Choose Full access to let it run.")


class CursorEngine:
    """The engine registered for ``cursor-harness``."""

    provider = PROVIDER
    label = LABEL
    keeps_helper_threads_apart = True

    def run_turn(self, *, req, history, on_event, cancel_event, assistant_msg_id,
                 ordered_blocks_out, execution_context) -> tuple[str, dict, list[dict]]:
        return CursorTurn(
            req=req, history=history or [], on_event=on_event, cancel_event=cancel_event,
            assistant_msg_id=assistant_msg_id or f"{req.user_msg_id}_reply",
            ordered_blocks_out=ordered_blocks_out,
        ).run()


def _error_reason(message: str):
    from openprogram.models.providers.failures.errors import ErrorReason
    text = message.lower()
    if "rate limit" in text or "usage limit" in text or "quota" in text or "429" in text:
        return ErrorReason.RATE_LIMIT
    if client.signs_in(message) or "login" in text or "authenticat" in text or "401" in text:
        return ErrorReason.AUTHENTICATION
    return ErrorReason.PROVIDER_INTERNAL


def _failure(message: str, reason=None, model: Optional[str] = None):
    from openprogram.models.providers.failures.errors import LLMError
    return LLMError(message=f"{LABEL}: {message}", reason=reason or _error_reason(message),
                    provider=PROVIDER, model=model)


def _signed_out(model: Optional[str] = None):
    from openprogram.models.providers.failures.errors import ErrorReason
    return _failure(client.SIGN_IN_MESSAGE, ErrorReason.AUTHENTICATION, model)


class CursorTurn:
    def __init__(self, *, req, history, on_event, cancel_event, assistant_msg_id, ordered_blocks_out) -> None:
        self.req = req
        self.history = history
        self.on_event = on_event
        self.cancel_event = cancel_event or threading.Event()
        self.assistant_msg_id = assistant_msg_id
        self.blocks: list[dict] = ordered_blocks_out if ordered_blocks_out is not None else []
        self.tool_calls: list[dict] = []
        self.usage: dict = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
                            "provider_request_count": 0, "agent_iteration_count": 0, "context_tokens": 0}
        _, self.model_id = split_ref(getattr(req, "model_override", None))
        from openprogram.runtime.harnesses.permissions import has_deny_rules
        from openprogram.runtime.permissions.modes import global_default_permission
        self.permission_mode = str(getattr(req, "permission_mode", None) or global_default_permission())
        self.force = self.permission_mode == "bypass" and not has_deny_rules(req)
        self.chat_id: Optional[str] = None
        self.cwd: Optional[str] = None
        self.before: list[str] = []
        self.taken = False  # cursor-agent took the message: its chat holds it
        self.open_cards: dict[str, dict] = {}
        self.run_: Optional[client.Run] = None
        self.thread_key = handoff.thread_key(req, history)

    # -- frames and blocks ------------------------------------------------

    def _emit(self, event: dict) -> None:
        self.on_event({"type": "chat_response", "data": {
            "type": "stream_event", "session_id": self.req.session_id,
            "msg_id": self.req.user_msg_id, "event": event,
        }})

    def _add_text(self, kind: str, text: str) -> None:
        """Text as it comes, in pieces of one passage."""
        if not text:
            return
        last = self.blocks[-1] if self.blocks else None
        if last is not None and last.get("type") == kind:
            last["text"] += text
        else:
            block = {"type": kind, "text": text}
            if last is None or last.get("type") == "tool":
                block["round_start"] = True
            self.blocks.append(block)
        self._emit({"type": kind, "text": text})

    def _start_card(self, call_id: str, tool: str, arguments: Any) -> None:
        if not call_id or call_id in self.open_cards:
            return
        if not isinstance(arguments, dict):
            arguments = {"input": arguments}
        shown = json.dumps(arguments, ensure_ascii=False, default=str)
        block = {"type": "tool", "tool": tool, "tool_call_id": call_id, "input": shown}
        last = self.blocks[-1] if self.blocks else None
        if last is None or last.get("type") == "tool":
            block["round_start"] = True
        self.blocks.append(block)
        self.open_cards[call_id] = block
        self._emit({"type": "tool_use", "tool": tool, "input": shown, "tool_call_id": call_id})

    def _end_card(self, call_id: str, result: str, is_error: bool = False, outcome: str = "success",
                  details: Optional[dict] = None) -> None:
        block = self.open_cards.pop(call_id, None)
        if block is None:
            return
        from openprogram.runtime.conversation.event_parsing import STORED_DETAILS_KEY, STORED_RESULT_KEY, shorten
        shown = shorten(result)
        event = {"type": "tool_result", "tool": block["tool"], "result": shown, "is_error": is_error,
                 "outcome": outcome, "tool_call_id": call_id}
        if shown != result:
            event[STORED_RESULT_KEY] = result
        if details is not None:
            event[STORED_DETAILS_KEY] = details
        self.tool_calls.append({"id": call_id, "tool_call_id": call_id, "tool": block["tool"],
                                "input": block["input"], "result": shown, "is_error": is_error, "outcome": outcome})
        self._emit(event)

    # -- the chat ---------------------------------------------------------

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

    def _text(self, note: Optional[str]) -> str:
        from openprogram.runtime.harnesses.permissions import plan_mode_prefix
        from openprogram.state.messages.attachment_markers import format_for_outside
        from openprogram.state.authority import render_outside_input
        raw_text = format_for_outside(self.req.user_text or "", strip_images=False)
        text = handoff.with_outside_notes(self.req, render_outside_input(self.req, raw_text))
        images = [a for a in self.req.attachments or [] if isinstance(a, dict) and a.get("type") == "image"]
        if images:
            # Never dropped unsaid: the agent can tell the person it did not see them.
            text += (f"\n\n[{len(images)} attached image{'s' if len(images) > 1 else ''} could not be passed on "
                     f"to {LABEL}.]")
        parts = [p for p in (plan_mode_prefix(self.req), note, text) if p]
        return "\n\n".join(parts)

    def _open(self, db, binary: str, *, start_over: bool = False) -> str:
        """The branch's chat (a new one when it has none, or ``start_over``), its folder, and
        the message to send it; the record of it kept."""
        import os
        key = self.thread_key
        records = handoff.read_records(db, self.req.session_id, PROVIDER)
        plan = handoff.plan_thread(records, key, self.history, getattr(self.req, "user_text", None))
        if start_over:
            plan = handoff.ThreadPlan("start", missed=list(self.history))
        cwd = self._workdir()
        if plan.action == "resume" and plan.thread_id:
            record = next((r for r in records.values()
                           if isinstance(r, dict) and r.get("thread_id") == plan.thread_id), {})
            imported = (db.get_session(self.req.session_id) or {}).get("imported_from") or {}
            # A chat is found only from the folder it was made in.
            folder = record.get("cwd") or (imported.get("cwd") if isinstance(imported, dict) else None)
            if folder and os.path.isdir(str(folder)) and str(folder) != cwd:
                cwd = str(folder)
                folder_files.require(PROVIDER, LABEL, cwd, resumed=True)
            chat_id, missed, created = str(plan.thread_id), plan.missed, False
        else:
            chat_id, missed, created = None, list(self.history) if plan.action == "fork" else plan.missed, True
        try:
            # Before the chat is made: a message that cannot be sent leaves none behind.
            text = handoff.argument_text(missed, self._text, lambda text: self._argv(
                binary, text, chat_id or "00000000-0000-0000-0000-000000000000"))
        except launch.CommandLineError as exc:
            from openprogram.models.providers.failures.errors import ErrorReason
            raise _failure(str(exc), ErrorReason.INVALID_REQUEST, self.model_id) from exc
        if chat_id is None:
            try:
                chat_id = client.create_chat(binary, cwd)
            except client.CursorError as exc:
                raise (_signed_out(self.model_id) if exc.signed_out else _failure(str(exc), model=self.model_id)) from exc
        self.chat_id, self.cwd = chat_id, cwd
        record: dict = {"thread_id": chat_id, "cwd": cwd}
        if (records.get(key) or {}).get("thread_id") != chat_id:
            record.update(seen=None if created else handoff.resumed_position(self.history, plan),
                          own_turns=[], shared=False)
        handoff.write_record(db, self.req.session_id, PROVIDER, key, record)
        self.before = self._turn_ids()
        return text

    def _argv(self, binary: str, text: str, chat_id: Optional[str]) -> list[str]:
        return client.turn_args(binary, text, chat_id=chat_id, model=self._model(), force=self.force)

    def _model(self) -> Optional[str]:
        """The ``--model`` asked for: a listed one; Auto, or a synced chat's own model, which
        Cursor names otherwise, leaves the chat on Cursor's choice."""
        model = str(self.model_id or "")
        listed = {m["id"] for m in client.MODELS}
        return model if model in listed and model != "auto" else None

    def _turn_ids(self) -> list[str]:
        from openprogram.state.store.session.external_import import cursor
        store = cursor.cli_store(self.chat_id or "")
        return cursor.turn_ids(store) if store is not None else []

    def run(self) -> tuple[str, dict, list[dict]]:
        from openprogram.models.providers.failures.errors import ErrorReason, LLMError
        from openprogram.runtime.context.session_database import default_db

        binary = client.binary_path()
        if binary is None:
            raise LLMError(message="Cursor's cursor-agent is not installed on this computer.",
                           reason=ErrorReason.INVALID_REQUEST, provider=PROVIDER, model=self.model_id)
        if self.cancel_event.is_set():
            return "", self.usage, self.tool_calls
        if not client.signed_in():
            raise _signed_out(self.model_id)  # never run into its "press any key to sign in" screen
        db = default_db()
        marked: Optional[tuple[str, str]] = None
        finished = False
        try:
            text = self._open(db, binary)
            marked = (PROVIDER, str(self.chat_id))
            handoff.enter_running(marked)
            try:
                finished = self._follow(binary, text)
            except _Gone:
                # The chat is gone from Cursor (deleted, or its folder moved): a new one takes the
                # conversation so far as its handoff, and later turns go on in it.
                _log.warning("Cursor chat %s not resumed; starting a new one", self.chat_id)
                handoff.leave_running(marked)
                text = self._open(db, binary, start_over=True)
                marked = (PROVIDER, str(self.chat_id))
                handoff.enter_running(marked)
                finished = self._follow(binary, text, retry=False)
        finally:
            if self.run_ is not None:
                self.run_.stop()
            for call_id in list(self.open_cards):
                self._end_card(call_id, "Stopped", True, "cancelled")
            if self.chat_id:
                self._remember(db, seen=finished)
            if marked:
                handoff.leave_running(marked)
        from openprogram.state.messages.reply_text import reply_text
        return reply_text(self.blocks).strip(), self.usage, self.tool_calls

    def _follow(self, binary: str, text: str, *, retry: bool = True) -> bool:
        """Run the turn and show what it writes; True once it ended or was stopped."""
        turn_files.ready(self.cwd)
        try:
            run = self.run_ = client.Run(self._argv(binary, text, self.chat_id), binary=binary,
                                         cwd=str(self.cwd))
        except client.CursorError as exc:
            raise _failure(str(exc), model=self.model_id) from exc
        started = time.monotonic()
        heard = False
        while True:
            if self.cancel_event.is_set():
                run.stop()
                return True
            if time.monotonic() - started > TURN_SECONDS:
                raise _failure("the turn ran too long", model=self.model_id)
            event, ended = run.next_event(POLL_SECONDS)
            if ended:
                break
            if event is None:
                if client.signs_in(run.tail()):
                    run.stop()
                    raise _signed_out(self.model_id)
                if not heard and time.monotonic() - started > FIRST_EVENT_SECONDS:
                    raise _failure("cursor-agent did not answer", model=self.model_id)
                continue
            heard = True
            if self._event(event):
                return True
        code = run.wait()
        if self.cancel_event.is_set():
            return True
        said = run.tail()
        if client.signs_in(said):
            raise _signed_out(self.model_id)
        lowered = said.lower()
        if retry and not self.taken and ("not found" in lowered or "no chat" in lowered or "does not exist" in lowered):
            raise _Gone()
        last = said.splitlines()[-1] if said else f"cursor-agent ended (exit {code})"
        if not self.blocks and not self.tool_calls or code:
            raise _failure(last, model=self.model_id)
        return True  # it ended with no ``result`` line, having answered

    def _event(self, event: dict) -> bool:
        """Show one line; whether the turn ended with it."""
        kind = event.get("type")
        if kind == "system":
            if event.get("subtype") == "init":
                self.taken = True
        elif kind == "user":
            self.taken = True
        elif kind == "thinking":
            if event.get("subtype") in (None, "delta") and isinstance(event.get("text"), str):
                self._add_text("thinking", event["text"])
        elif kind == "assistant":
            if event.get("model_call_id") and "timestamp_ms" not in event:
                return False  # the text again before a call (streaming partial output)
            message = event.get("message") if isinstance(event.get("message"), dict) else {}
            content = message.get("content")
            parts = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
            text = "".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("type") == "text")
            if text:
                self.usage["provider_request_count"] = max(1, self.usage["provider_request_count"])
                self._add_text("text", text)
        elif kind == "tool_call":
            self._tool_call(event)
        elif kind == "result":
            self.usage["agent_iteration_count"] += 1
            if event.get("is_error") or (event.get("subtype") not in (None, "success")):
                message = str(event.get("result") or event.get("error") or event.get("subtype") or "the turn failed")
                if client.signs_in(message):
                    raise _signed_out(self.model_id)
                raise _failure(message.strip().splitlines()[0] if message.strip() else "the turn failed",
                               model=self.model_id)
            if not any(b.get("type") == "text" for b in self.blocks) and isinstance(event.get("result"), str):
                self._add_text("text", event["result"])
            return True
        else:
            _log.debug("cursor-agent line of type %r left out", kind)
        return False

    def _tool_call(self, event: dict) -> None:
        from openprogram.state.store.session.external_import.model import CURSOR
        from openprogram.state.store.session.external_import.tool_names import named_call
        call_id = str(event.get("call_id") or "")
        call = event.get("tool_call") if isinstance(event.get("tool_call"), dict) else {}
        kind, body = _kind(call)
        args = body.get("args") if isinstance(body.get("args"), dict) else {}
        if kind == "function":
            raw = body.get("arguments")
            try:
                args = json.loads(raw) if isinstance(raw, str) else (raw if isinstance(raw, dict) else {})
            except json.JSONDecodeError:
                args = {"arguments": raw}
            name = str(body.get("name") or "tool")
        else:
            name, args = _as_cursor_call(kind, args)
        tool, arguments, _ = named_call(CURSOR, name, args)
        if not call_id:
            call_id = f"{self.chat_id}:{len(self.tool_calls) + len(self.open_cards)}"
        if event.get("subtype") == "started":
            self._start_card(call_id, tool, arguments)
            return
        if event.get("subtype") != "completed":
            return
        if call_id not in self.open_cards:
            self._start_card(call_id, tool, arguments)  # its start was not written
        result, is_error, refused = _result(kind, body.get("result"))
        outcome, details = "error" if is_error else "success", None
        if refused and not self.force:
            from openprogram.runtime.permissions import refusal
            result = f"{REFUSED_NOTE}\n\n{result}".strip()
            outcome, details = "not_started", refusal.details(refusal.outside_agent(tool, arguments, "AGENT_DENIED"))
        _, _, shown = named_call(CURSOR, name, args, result)
        self._end_card(call_id, shown or "", is_error, outcome, details)

    def _remember(self, db, *, seen: bool) -> None:
        try:
            key = self.thread_key
            before = set(self.before)
            ran = [t for t in self._turn_ids() if t not in before]
            accepted = bool(self.taken or ran or self.blocks or self.tool_calls)
            record = handoff.read_records(db, self.req.session_id, PROVIDER).get(key) or {}
            own = list(record.get("own_turns") or []) if record.get("thread_id") == self.chat_id else []
            own = (own + [t for t in ran if t not in own])[-_OWN_TURNS_KEPT:]
            update: dict = {"thread_id": self.chat_id, "cwd": self.cwd, "own_turns": own}
            if seen and (not self.cancel_event.is_set() or accepted):
                update.update(seen=self.assistant_msg_id, at=time.time())
            elif not seen and (self.taken or ran):
                update.update(handoff.held_record(self.history, getattr(self.req, "user_msg_id", None),
                                                  getattr(self.req, "user_text", None)))
            handoff.write_record(db, self.req.session_id, PROVIDER, key, update)
        except Exception:  # noqa: BLE001 - the next turn hands off what it cannot tell
            _log.warning("Cursor chat record not kept for %s", self.req.session_id, exc_info=True)


class _Gone(Exception):
    """The chat a turn resumes is not in Cursor."""


def _kind(call: dict) -> tuple[str, dict]:
    """A ``tool_call``'s kind (``shellToolCall`` → ``shell``, or ``function``) and its body."""
    for key, body in call.items():
        if isinstance(body, dict) and (key.endswith("ToolCall") or key == "function"):
            return key.removesuffix("ToolCall"), body
    for key, body in call.items():
        if isinstance(body, dict):
            return key, body
    return "tool", {}


def _first(args: dict, *keys: str) -> Any:
    for key in keys:
        if args.get(key) not in (None, ""):
            return args[key]
    return None


def _kept(**fields: Any) -> dict:
    return {k: v for k, v in fields.items() if v is not None}


def _todo_status(value: Any) -> str:
    status = str(value or "pending").lower().removeprefix("todo_status_")
    return {"inprogress": "in_progress", "done": "completed"}.get(status, status)


def _as_cursor_call(kind: str, args: dict) -> tuple[str, dict]:
    """A ``cursor-agent`` call as the Cursor tool ``named_call`` knows, with its arguments."""
    if kind == "shell":
        return "run_terminal_command_v2", _kept(command=_first(args, "command", "cmd"),
                                                workdir=_first(args, "workingDirectory", "cwd", "workdir"))
    if kind == "read":
        return "read_file_v2", _kept(path=_first(args, "path", "targetFile", "target_file"),
                                     offset=args.get("offset"), limit=args.get("limit"))
    if kind == "write":
        return "write", _kept(file_path=_first(args, "path", "filePath", "file_path"),
                              contents=_first(args, "fileText", "contents", "content"))
    if kind == "edit":
        old = _first(args, "oldString", "old_string", "search")
        new = _first(args, "newString", "new_string", "replace")
        if isinstance(old, str) and isinstance(new, str):
            return "search_replace", _kept(file_path=_first(args, "path", "filePath", "file_path"),
                                           old_string=old, new_string=new,
                                           replace_all=True if args.get("replaceAll") else None)
        return "edit_file", args  # no text to show the change by: Cursor's own card
    if kind == "grep":
        return "ripgrep_raw_search", _kept(pattern=_first(args, "pattern", "query"), path=args.get("path"),
                                           glob=_first(args, "glob", "include"))
    if kind == "glob":
        return "glob_file_search", _kept(globPattern=_first(args, "globPattern", "pattern"),
                                         targetDirectory=_first(args, "targetDirectory", "path"))
    if kind == "ls":
        return "list_dir_v2", _kept(targetDirectory=_first(args, "path", "targetDirectory", "target_directory"))
    if kind in ("todo", "updateTodos"):
        todos = [{**t, "status": _todo_status(t.get("status"))} for t in args.get("todos") or [] if isinstance(t, dict)]
        return "todo_write", {**args, "todos": todos}
    if kind == "mcp" and args.get("toolName"):
        return "mcp-call", args
    return kind or "tool", args


def _result(kind: str, result: Any) -> tuple[str, bool, bool]:
    """A call's result as text, whether it failed, and whether Cursor refused to run it."""
    if not isinstance(result, dict):
        return ("" if result is None else str(result)), False, False
    success = result.get("success")
    if isinstance(success, dict):
        if kind == "shell":
            output = _first(success, "interleavedOutput", "stdout", "output") or ""
            stderr = success.get("stderr") if success.get("interleavedOutput") is None else None
            text = "\n".join(str(p) for p in (output, stderr) if p)
            code = success.get("exitCode")
            failed = isinstance(code, int) and code != 0
            return (text or (f"Exit code {code}" if failed else "")), failed, False
        if kind == "read" and isinstance(success.get("content"), str):
            return success["content"], False, False
        if kind == "write" and success.get("path"):
            lines = success.get("linesCreated")
            return f"Wrote {success['path']}" + (f" ({lines} lines)" if lines is not None else ""), False, False
        return json.dumps(success, ensure_ascii=False), False, False
    if success is not None:
        return str(success), False, False
    for key, value in result.items():
        refused = any(word in key.lower() for word in ("reject", "denied", "permission"))
        if isinstance(value, dict):
            text = str(_first(value, "message", "error", "reason", "stderr") or json.dumps(value, ensure_ascii=False))
        else:
            text = "" if value is None else str(value)
        if isinstance(value, dict) and value.get("command") and refused:
            text = text or f"Not allowed: {value['command']}"
        return text or key, True, refused or "not allowed" in text.lower()
    return "", False, False
