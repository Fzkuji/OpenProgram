"""One conversation turn answered by the person's own Antigravity: its app, or its ``agy`` CLI.

Antigravity is one harness with two ways in, both the person's own install on
their own sign-in, writing the same transcript (``external_import.antigravity``):

* the app, over the local server it runs for its own agents (``client``);
* ``agy``, run headless once per turn (``agy -p … --output-format json``,
  ``agy.py``), which Antigravity's Terms allow from another harness since
  2026-12-01 (the conditions kept are in ``agy.py``).

A thread goes on the way it was made (``via`` on its record; a conversation
synced from agy's data folder is agy's). A new one is made in the app while
the app runs; otherwise in agy when it is installed, else in the app, which
is opened. A helper started by the ``agent`` tool always runs in agy when it
is installed: a headless run puts nothing in the person's app. A thread whose
way is gone (agy uninstalled, the app removed) starts again the other way with
the handoff.

The app: a conversation synced from Antigravity goes on there: the person's message
is sent into the same Antigravity conversation, as typed in the app
(``client.send``), and what the agent does is read from its transcript as
it writes it (each step whole: its thinking and reply, a call, a result),
shown here as the chat's frames and cards with OpenProgram's own tool names.
A conversation started here on Antigravity starts one in the app
(``client.create``, then the message as any other). Attached pictures go with the
message as the app keeps its own. Stop stops the app's turn. What the agent may
do without asking is the app's own setting, which a message here cannot change.

agy: each turn is one ``agy -p`` in the conversation's folder, the first
starting a conversation and later ones resuming it (``-r <id>``); the steps
it writes show as it runs, as the app's do (a first turn's conversation is
found as its folder appears), and the envelope it prints at the end settles
the reply, the usage and the actions agy's permissions denied (shown in the
reply as agy reports them). What it may do is agy's own ``settings.json``;
Plan mode runs it with ``--mode plan``. Stop ends the process. Pictures are not
passed on, and the message says so.

The Antigravity conversation is kept per branch in the conversation's
``harness_threads``, like a Codex thread (a helper's under ``agent:<its first
message>``, apart from its caller's branch), with the ids of the turns it ran
(``own_turns``: the step of the person's message) so the app sync does not
write them twice; turns said here and not in Antigravity reach it as a
handoff transcript before the message. Antigravity has no fork, so a new
branch starts a conversation with one.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any, Optional

from openprogram.runtime.harnesses import handoff, split_ref
from openprogram.runtime.harnesses.antigravity import agy, client

_log = logging.getLogger(__name__)

PROVIDER = "antigravity-harness"
HARNESS_ID = "antigravity"
LABEL = "Antigravity"
_OWN_TURNS_KEPT = 500
#: How often the transcript is looked at while a turn runs.
POLL_SECONDS = 0.25
#: How long the person's message may take to show in the transcript once sent.
SENT_SECONDS = 120.0
#: A turn's longest run.
TURN_SECONDS = 6 * 60 * 60
#: How long a headless run may go without starting its conversation before a sign-in
#: screen it printed is believed.
FIRST_STEP_SECONDS = 30.0
APP, AGY = "app", "agy"


class AntigravityEngine:
    provider = PROVIDER
    label = LABEL
    #: A helper the ``agent`` tool started runs beside its caller's branch
    #: (``advance_head=False``). Its thread is kept under ``agent:<its first
    #: message>`` (``_thread_key``), so the helper can neither resume nor
    #: overwrite the thread the caller's conversation is on, and it runs in agy.
    keeps_helper_threads_apart = True

    def run_turn(self, *, req, history, on_event, cancel_event, assistant_msg_id,
                 ordered_blocks_out, execution_context) -> tuple[str, dict, list[dict]]:
        return AntigravityTurn(
            req=req, history=history or [], on_event=on_event, cancel_event=cancel_event,
            assistant_msg_id=assistant_msg_id or f"{req.user_msg_id}_reply",
            ordered_blocks_out=ordered_blocks_out,
        ).run()


def _failure(message: str):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    return LLMError(message=f"{LABEL}: {message}", reason=ErrorReason.PROVIDER_INTERNAL, provider=PROVIDER)


class AntigravityTurn:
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
        self.cid: Optional[str] = None
        self.own: Optional[str] = None
        self.open_cards: dict[str, dict] = {}
        self.pending: list[str] = []
        self.via = APP
        self.key = _thread_key(req, history)
        self.cwd: Optional[str] = None
        self.run_: Optional[agy.Run] = None

    # -- frames and blocks ------------------------------------------------

    def _emit(self, event: dict) -> None:
        self.on_event({"type": "chat_response", "data": {
            "type": "stream_event", "session_id": self.req.session_id,
            "msg_id": self.req.user_msg_id, "event": event,
        }})

    def _add_text(self, kind: str, text: str) -> None:
        if not text:
            return
        last = self.blocks[-1] if self.blocks else None
        if last is not None and last.get("type") == kind:
            text = ("\n\n" if last["text"] and not last["text"][-1].isspace() else "") + text
            last["text"] += text
        else:
            block = {"type": kind, "text": text}
            if last is None or last.get("type") == "tool":
                block["round_start"] = True
            self.blocks.append(block)
        self._emit({"type": kind, "text": text})

    def _start_card(self, call_id: str, tool: str, arguments: Any) -> None:
        from openprogram.state.store.session.external_import.model import ANTIGRAVITY
        from openprogram.state.store.session.external_import.tool_names import named_call
        tool, arguments, _ = named_call(ANTIGRAVITY, tool, arguments)
        if not isinstance(arguments, dict):
            arguments = {"input": arguments}
        shown = json.dumps(arguments, ensure_ascii=False, default=str)
        block = {"type": "tool", "tool": tool, "tool_call_id": call_id, "input": shown}
        last = self.blocks[-1] if self.blocks else None
        if last is None or last.get("type") == "tool":
            block["round_start"] = True
        self.blocks.append(block)
        self.open_cards[call_id] = block
        self.pending.append(call_id)
        self._emit({"type": "tool_use", "tool": tool, "input": shown, "tool_call_id": call_id})

    def _end_card(self, call_id: str, result: str, is_error: bool = False, outcome: str = "success") -> None:
        block = self.open_cards.pop(call_id, None)
        if call_id in self.pending:
            self.pending.remove(call_id)
        if block is None:
            return
        from openprogram.runtime.conversation.event_parsing import STORED_RESULT_KEY, shorten
        shown = shorten(result)
        event = {"type": "tool_result", "tool": block["tool"], "result": shown, "is_error": is_error,
                 "outcome": outcome, "tool_call_id": call_id}
        if shown != result:
            event[STORED_RESULT_KEY] = result
        self.tool_calls.append({"id": call_id, "tool_call_id": call_id, "tool": block["tool"],
                                "input": block["input"], "result": shown, "is_error": is_error, "outcome": outcome})
        self._emit(event)

    # -- the conversation -------------------------------------------------

    def _imported_home(self) -> Optional[Path]:
        from openprogram.runtime.context.session_database import default_db
        try:
            imported = (default_db().get_session(self.req.session_id) or {}).get("imported_from") or {}
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(imported, dict) or imported.get("agent") != HARNESS_ID or not imported.get("path"):
            return None
        path = Path(str(imported["path"]))
        if "brain" in path.parts:
            idx = path.parts.index("brain")
            candidate = Path(*path.parts[:idx])
            if candidate.is_dir():
                return candidate
        return None

    def _home(self) -> Path:
        imported_home = self._imported_home()
        if imported_home is not None:
            return imported_home
        return agy.home() if self.via == AGY else client.home()

    def _transcript(self, cid: str) -> Path:
        from openprogram.state.store.session.external_import.antigravity import TRANSCRIPT
        return self._home() / "brain" / cid / TRANSCRIPT

    def _text(self, note: Optional[str], *, has_pictures: bool = False) -> str:
        from openprogram.runtime.harnesses.permissions import plan_mode_prefix
        from openprogram.state.attachment_markers import format_for_outside
        from openprogram.state.authority import render_outside_input
        raw_text = format_for_outside(
            self.req.user_text or "",
            strip_images=has_pictures and self.via != AGY,
        )
        text = render_outside_input(self.req, raw_text)
        if self.via == AGY:
            images = [a for a in getattr(self.req, "attachments", None) or []
                      if isinstance(a, dict) and a.get("type") == "image"]
            if images:
                # Never dropped unsaid: the agent can tell the person it did not see them.
                text += (f"\n\n[{len(images)} attached image{'s' if len(images) > 1 else ''} could not be passed on "
                         f"to {LABEL}.]")
            return f"{note}\n\n{text}" if note else text
        parts = [p for p in (plan_mode_prefix(self.req), note, text) if p]
        return "\n\n".join(parts)

    def _pictures(self) -> list[tuple[str, bytes]]:
        """The person's attached images: (media type, bytes)."""
        import base64
        import mimetypes
        found: list[tuple[str, bytes]] = []
        for attachment in getattr(self.req, "attachments", None) or []:
            if not (isinstance(attachment, dict) and attachment.get("type") == "image"):
                continue
            # Chat attachments carry their data; a saved one may name only its file.
            media = str(attachment.get("media_type") or attachment.get("mimeType") or "")
            try:
                if isinstance(attachment.get("data"), str) and attachment["data"]:
                    data = base64.b64decode(attachment["data"])
                elif attachment.get("path"):
                    path = Path(str(attachment["path"]))
                    media = media or mimetypes.guess_type(path.name)[0] or ""
                    data = path.read_bytes()
                else:
                    continue
            except (OSError, ValueError):
                _log.warning("attached image not read for %s", self.req.session_id)
                continue
            if data and media in ("image/png", "image/jpeg", "image/gif", "image/webp"):
                found.append((media, data))
        return found

    def _way(self, records: dict, plan: "handoff.ThreadPlan") -> tuple[str, "handoff.ThreadPlan"]:
        """Which way the turn goes (the app or agy), and how it reaches its thread."""
        binary = agy.binary_path()
        if plan.action == "resume" and plan.thread_id:
            cid = str(plan.thread_id)
            record = next((r for r in records.values() if isinstance(r, dict) and r.get("thread_id") == cid), {})
            imported_home = self._imported_home()
            via = record.get("via") or (AGY if (
                (imported_home is not None and (imported_home.name in ("antigravity-cli", "antigravity-acp")))
                or ((agy.home() / "brain" / cid).is_dir() and not (client.home() / "brain" / cid).is_dir())
            ) else APP)
            if via == AGY and binary is None and client.installed():
                return APP, handoff.ThreadPlan("start", missed=list(self.history))
            if via == APP and binary is not None and not client.installed():
                return AGY, handoff.ThreadPlan("start", missed=list(self.history))
            return via, plan
        if binary is not None and (self.key.startswith("agent:") or client.hub() is None):
            return AGY, plan
        if not client.installed():
            from openprogram.models.providers.failures.errors import ErrorReason, LLMError
            raise LLMError(message="Antigravity is not installed on this computer: install the Antigravity app, "
                                   "or its agy CLI and run `agy` once to sign in.",
                           reason=ErrorReason.INVALID_REQUEST, provider=PROVIDER, model=self.model_id)
        return APP, plan

    def _bind(self, db, records: dict, cid: str, *, created: bool, plan: "handoff.ThreadPlan") -> None:
        """Keep conversation ``cid`` as the branch's thread."""
        record: dict = {"thread_id": cid, "via": self.via}
        if self.cwd:
            record["cwd"] = self.cwd
        if (records.get(self.key) or {}).get("thread_id") != cid:
            record.update(seen=None if created else handoff.resumed_position(self.history, plan),
                          own_turns=[], shared=False)
        handoff.write_record(db, self.req.session_id, PROVIDER, self.key, record)

    def _open(self, db, records: dict, plan: "handoff.ThreadPlan") -> tuple[str, int]:
        """Send the message into the branch's Antigravity conversation in the app (a new one
        when it has none); the conversation and the last step written before it."""
        pictures = self._pictures()
        if plan.action == "resume" and plan.thread_id:
            cid = str(plan.thread_id)
            before = _last_step(self._transcript(cid))
            client.send(
                cid,
                self._text(handoff.handoff_text(plan.missed) if plan.missed else None, has_pictures=bool(pictures)),
                pictures,
            )
            created = False
        else:
            missed = list(self.history) if plan.action == "fork" else plan.missed
            row = db.get_session(self.req.session_id) or {}
            cid = client.create(title=str(row.get("title") or "") or None, model=_starting_model(self.model_id))
            client.send(
                cid,
                self._text(handoff.handoff_text(missed) if missed else None, has_pictures=bool(pictures)),
                pictures,
            )
            before, created = -1, True
        self._bind(db, records, cid, created=created, plan=plan)
        return cid, before

    def run(self) -> tuple[str, dict, list[dict]]:
        from openprogram.runtime.context.session_database import default_db
        if self.cancel_event.is_set():
            return "", self.usage, self.tool_calls
        db = default_db()
        records = handoff.read_records(db, self.req.session_id, PROVIDER)
        plan = handoff.plan_thread(records, self.key, self.history, getattr(self.req, "user_text", None))
        self.via, plan = self._way(records, plan)
        marked: list[tuple[str, str]] = []
        finished = False
        try:
            if self.via == AGY:
                finished = self._run_agy(db, records, plan, marked)
            else:
                try:
                    cid, before = self._open(db, records, plan)
                except client.AntigravityError as exc:
                    raise _failure(str(exc)) from exc
                self.cid = cid
                marked.append((PROVIDER, cid))
                handoff.enter_running(marked[0])
                self._follow(cid, before)
                finished = True
        finally:
            if self.run_ is not None:
                self.run_.stop()
            for call_id in list(self.open_cards):
                self._end_card(call_id, "Stopped", True, "cancelled")
            if self.cid:
                self._remember(db, seen=finished)
            for mark in marked:
                handoff.leave_running(mark)
        from openprogram.state.reply_text import reply_text
        return reply_text(self.blocks).strip(), self.usage, self.tool_calls

    def _follow(self, cid: str, before: int) -> None:
        """Show the turn's steps as the app writes them, until its reply with no call."""
        path = self._transcript(cid)
        shown: set[int] = set()
        sent_at = time.monotonic()
        while True:
            if self.cancel_event.is_set():
                try:
                    client.cancel(cid)
                except client.AntigravityError:
                    _log.info("Antigravity turn in %s not stopped", cid, exc_info=True)
                return
            if time.monotonic() - sent_at > TURN_SECONDS:
                raise _failure("the turn ran too long")
            if self._show(path, before, shown):
                return
            if self.own is None and time.monotonic() - sent_at > SENT_SECONDS:
                raise _failure("the message did not reach the conversation")
            time.sleep(POLL_SECONDS)

    def _show(self, path: Path, before: int, shown: set[int], *, whole: bool = False) -> bool:
        """Show the steps written after ``before`` not yet shown; whether the turn ended with
        one. A step still being written waits, with the ones after it, unless ``whole``."""
        from openprogram.state.store.session.external_import import antigravity
        try:
            order, steps = antigravity._read_steps(path)
        except OSError:
            return False
        for index in order:
            if index <= before or index in shown:
                continue
            step = steps[index]
            if not whole and step.get("status") not in (None, "DONE", "ERROR", "CANCELED", "CANCELLED"):
                break  # being written: read whole once done, and the ones after it then
            shown.add(index)
            if self._step(index, step):
                return True
        return False

    # -- agy ----------------------------------------------------------------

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

    def _run_agy(self, db, records: dict, plan: "handoff.ThreadPlan", marked: list) -> bool:
        """Answer the turn with one ``agy -p``; True once it ended or was stopped."""
        import os
        binary = agy.binary_path()
        if binary is None:
            raise _failure("agy is not installed on this computer")
        resume = plan.action == "resume" and bool(plan.thread_id)
        self.cwd = self._workdir()
        if resume:
            record = next((r for r in records.values()
                           if isinstance(r, dict) and r.get("thread_id") == plan.thread_id), {})
            imported = (db.get_session(self.req.session_id) or {}).get("imported_from") or {}
            folder = record.get("cwd") or (imported.get("cwd") if isinstance(imported, dict) else None)
            if folder and os.path.isdir(str(folder)):
                self.cwd = str(folder)
            missed = plan.missed
        else:
            missed = list(self.history) if plan.action == "fork" else plan.missed
        text = self._text(handoff.handoff_text(missed) if missed else None)
        brain = agy.home() / "brain"
        before, there = -1, _folders(brain)
        if resume:
            self.cid = str(plan.thread_id)
            before = _last_step(self._transcript(self.cid))
            self._bind(db, records, self.cid, created=False, plan=plan)
            marked.append((PROVIDER, self.cid))
            handoff.enter_running(marked[-1])
        plan_mode = str(getattr(self.req, "permission_mode", None) or "") == "plan"
        argv = agy.turn_args(binary, text, conversation_id=self.cid, plan=plan_mode,
                             model=agy.model_arg(self.model_id, agy.models(binary)))
        try:
            run = self.run_ = agy.Run(argv, cwd=self.cwd)
        except agy.AgyError as exc:
            raise _failure(str(exc)) from exc
        started = time.monotonic()
        shown: set[int] = set()
        while True:
            if self.cancel_event.is_set():
                run.stop()
                return True
            if time.monotonic() - started > TURN_SECONDS:
                raise _failure("the turn ran too long")
            if self.cid is None:
                cid = _new_conversation(brain, there, text)
                if cid is not None:
                    self.cid = cid
                    self._bind(db, records, cid, created=True, plan=plan)
                    marked.append((PROVIDER, cid))
                    handoff.enter_running(marked[-1])
            if self.cid is not None:
                self._show(self._transcript(self.cid), before, shown)
            if run.poll() is not None:
                break
            if self.own is None and time.monotonic() - started > FIRST_STEP_SECONDS and agy.signs_in(run.tail()):
                run.stop()
                raise _signed_out(self.model_id)
            time.sleep(POLL_SECONDS)
        code = run.wait()
        if self.cancel_event.is_set():
            return True
        envelope = run.envelope()
        cid = str((envelope or {}).get("conversation_id") or "") or None
        if cid and cid != self.cid:
            if self.cid is None:
                self.cid = cid
                self._bind(db, records, cid, created=not resume, plan=plan)
                marked.append((PROVIDER, cid))
                handoff.enter_running(marked[-1])
            else:
                _log.warning("agy answered in %s, not %s", cid, self.cid)
        if self.cid is not None:
            self._show(self._transcript(self.cid), before, shown, whole=True)
        self._settle(envelope, code, run.tail())
        return True

    def _settle(self, envelope: Optional[dict], code: Optional[int], said: str) -> None:
        """The envelope's reply, usage and denied actions; a failed run fails the turn."""
        if envelope is None:
            if code == agy.TIMEOUT_EXIT:
                raise _failure("agy stopped the turn at its time limit (--print-timeout)")
            if agy.signs_in(said):
                raise _signed_out(self.model_id)
            last = said.strip().splitlines()[-1] if said.strip() else f"agy ended (exit {code}) without an answer"
            raise _failure(last)
        usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}

        def number(*keys: str) -> int:
            for key in keys:
                try:
                    if usage.get(key) is not None:
                        return int(usage[key])
                except (TypeError, ValueError):
                    pass
            return 0
        if usage:
            self.usage["input_tokens"] = number("input_tokens", "prompt_tokens")
            self.usage["output_tokens"] = (number("output_tokens", "completion_tokens", "candidates_tokens")
                                           + number("thinking_tokens"))
            self.usage["cache_read_tokens"] = number("cache_read_tokens", "cached_tokens")
        try:
            turns = int(envelope.get("num_turns") or 0)
        except (TypeError, ValueError):
            turns = 0
        self.usage["agent_iteration_count"] = max(self.usage["agent_iteration_count"], turns)
        self.usage["provider_request_count"] = max(self.usage["provider_request_count"], turns)
        response = str(envelope.get("response") or "").strip()
        denied = agy.denied_lines(envelope.get("denied_actions"))
        status = str(envelope.get("status") or "").upper()
        if status != "SUCCESS":
            message = response or str(envelope.get("error") or "") or said or "the turn failed"
            if code == agy.TIMEOUT_EXIT:
                message = "agy stopped the turn at its time limit (--print-timeout)"
            if denied:
                message += "\n\n" + _denied_note(denied)
            if agy.signs_in(message):
                raise _signed_out(self.model_id)
            raise _failure(message.strip().splitlines()[0] if not denied else message.strip())
        from openprogram.state.reply_text import reply_text
        if response and response not in reply_text(self.blocks):
            self._add_text("text", response)
        if denied:
            self._add_text("text", _denied_note(denied))

    def _step(self, index: int, step: dict) -> bool:
        """Show one step; whether the turn ended with it."""
        from openprogram.state.store.session.external_import import antigravity
        kind, source = step.get("type"), step.get("source")
        if kind == "USER_INPUT" and (source == "USER_EXPLICIT" or (self.via == AGY and self.own is None)):
            if self.own is None:
                self.own = antigravity.turn_id(index)
                return False
            return True  # the person wrote again in the app: this turn is over
        if self.own is None:
            return False
        if source == "MODEL" and kind == "PLANNER_RESPONSE":
            self.usage["agent_iteration_count"] += 1
            self.usage["provider_request_count"] += 1
            for ours, theirs in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"),
                                 ("cache_read_tokens", "cache_read_tokens")):
                try:
                    self.usage[ours] += int(step.get(theirs) or 0)
                except (TypeError, ValueError):
                    pass
            try:
                self.usage["context_tokens"] = int(step.get("input_tokens") or 0) + int(step.get("cache_read_tokens") or 0)
            except (TypeError, ValueError):
                pass
            if step.get("thinking"):
                self._add_text("thinking", str(step["thinking"]))
            if step.get("content"):
                self._add_text("text", str(step["content"]))
            calls = [c for c in step.get("tool_calls") or [] if isinstance(c, dict)]
            for k, call in enumerate(calls):
                self._start_card(f"{self.cid}:{index}:{k}", str(call.get("name") or "tool"), call.get("args"))
            return not calls and not self.pending
        if source == "MODEL":  # a call's result, in the order they were made
            if self.pending:
                from openprogram.state.store.session.external_import.model import ANTIGRAVITY
                from openprogram.state.store.session.external_import.tool_names import named_call
                call_id = self.pending[0]
                tool = self.open_cards[call_id]
                _, _, result = named_call(ANTIGRAVITY, str(tool.get("tool")), {}, antigravity._result(step.get("content")))
                self._end_card(call_id, result or "", step.get("status") == "ERROR",
                               "error" if step.get("status") == "ERROR" else "success")
            return False
        if source == "SYSTEM" and kind == "ERROR_MESSAGE":
            raise _failure(str(step.get("content") or "the turn failed").strip().splitlines()[0])
        return False

    def _remember(self, db, *, seen: bool) -> None:
        try:
            record = handoff.read_records(db, self.req.session_id, PROVIDER).get(self.key) or {}
            own = list(record.get("own_turns") or []) if record.get("thread_id") == self.cid else []
            if self.own and self.own not in own:
                own = (own + [self.own])[-_OWN_TURNS_KEPT:]
            update: dict = {"thread_id": self.cid, "own_turns": own, "via": self.via}
            if self.cwd:
                update["cwd"] = self.cwd
            if seen:
                update.update(seen=self.assistant_msg_id, at=time.time())
            elif self.own:
                update.update(handoff.held_record(self.history, getattr(self.req, "user_msg_id", None),
                                                  getattr(self.req, "user_text", None)))
            handoff.write_record(db, self.req.session_id, PROVIDER, self.key, update)
        except Exception:  # noqa: BLE001 - the next turn hands off what it cannot tell
            _log.warning("Antigravity conversation record not kept for %s", self.req.session_id, exc_info=True)


def _thread_key(req: Any, history: list[dict]) -> str:
    """Where the turn's thread is kept: its branch, or for a helper the ``agent`` tool started
    (which runs on its caller's branch) ``agent:<the helper's first message>``, so a helper
    never takes its caller's thread and a message to it later finds its own."""
    spawned = [m for m in history or [] if isinstance(m, dict) and m.get("id")
               and (m.get("source") == "agent_spawn" or m.get("spawn_branch_root"))]
    if spawned:
        return f"agent:{spawned[-1]['id']}"
    if getattr(req, "source", None) == "agent_spawn" and getattr(req, "user_msg_id", None):
        return f"agent:{req.user_msg_id}"
    return handoff.branch_key(req)


def _folders(brain: Path) -> set[str]:
    try:
        return {p.name for p in brain.iterdir() if p.is_dir()}
    except OSError:
        return set()


def _new_conversation(brain: Path, there: set[str], text: str) -> Optional[str]:
    """The conversation a first headless run started: a folder new since it started whose
    first message is the one sent."""
    from openprogram.state.store.session.external_import import antigravity
    want = " ".join(text.split())[:200]
    for cid in sorted(_folders(brain) - there):
        try:
            order, steps = antigravity._read_steps(brain / cid / antigravity.TRANSCRIPT)
        except OSError:
            continue
        first = next((steps[i] for i in order if steps[i].get("type") == "USER_INPUT"), None)
        if first is None:
            continue
        said = " ".join(antigravity.request_text(first.get("content")).split())
        if want and (want in said or (said and said[:200] in " ".join(text.split()))):
            return cid
    return None


def _denied_note(lines: list[str]) -> str:
    listed = "\n".join(f"- {line}" for line in lines)
    return ("Antigravity did not run these: its permissions (`permissions.allow` in agy's settings.json) "
            f"do not allow them, and a headless run cannot ask.\n\n{listed}")


def _signed_out(model: Optional[str] = None):
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError
    return LLMError(message=f"{LABEL}: {agy.SIGN_IN_MESSAGE}", reason=ErrorReason.AUTHENTICATION,
                    provider=PROVIDER, model=model)


def _starting_model(model_id: Optional[str]) -> Optional[str]:
    """The model a new conversation starts on: one the app offers, or the one it offers
    that a synced conversation's own model stands for (its database names the Gemini model,
    ``gemini-3.1-flash-lite`` for the app's ``flash_lite``); None starts on the app's default."""
    if any(model["id"] == model_id for model in client.MODELS):
        return model_id
    named = agy._tokens(str(model_id or ""))
    matches = [m["id"] for m in client.MODELS if agy._tokens(m["id"]) <= named]
    return max(matches, key=lambda i: len(agy._tokens(i))) if matches else None


def _last_step(path: Path) -> int:
    from openprogram.state.store.session.external_import import antigravity
    try:
        order, _ = antigravity._read_steps(path)
    except OSError:
        return -1
    return max(order, default=-1)
