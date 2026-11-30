"""One conversation turn answered by the person's own Antigravity app.

A conversation synced from Antigravity goes on there: the person's message
is sent into the same Antigravity conversation, as typed in the app
(``client.send``), and what the agent does is read from its transcript as
it writes it (each step whole: its thinking and reply, a call, a result),
shown here as the chat's frames and cards with OpenProgram's own tool names.
A conversation started here on Antigravity starts one in the app
(``client.create``, then the message as any other). Attached pictures go with the
message as the app keeps its own. Stop stops the app's turn. What the agent may
do without asking is the app's own setting, which a message here cannot change.

The Antigravity conversation is kept per branch in the conversation's
``harness_threads``, like a Codex thread, with the ids of the turns it ran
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
from openprogram.runtime.harnesses.antigravity import client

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


class AntigravityEngine:
    provider = PROVIDER
    label = LABEL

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

    def _transcript(self, cid: str) -> Path:
        from openprogram.state.store.session.external_import.antigravity import TRANSCRIPT
        return client.home() / "brain" / cid / TRANSCRIPT

    def _text(self, note: Optional[str]) -> str:
        from openprogram.state.authority import render_outside_input
        text = render_outside_input(self.req, self.req.user_text or "")
        return f"{note}\n\n{text}" if note else text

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

    def _open(self, db) -> tuple[str, int]:
        """Send the message into the branch's Antigravity conversation (a new one when it has
        none); the conversation and the last step written before it."""
        key = handoff.branch_key(self.req)
        records = handoff.read_records(db, self.req.session_id, PROVIDER)
        plan = handoff.plan_thread(records, key, self.history, getattr(self.req, "user_text", None))
        if plan.action == "resume" and plan.thread_id:
            cid = str(plan.thread_id)
            before = _last_step(self._transcript(cid))
            client.send(cid, self._text(handoff.handoff_text(plan.missed) if plan.missed else None), self._pictures())
            created = False
        else:
            missed = list(self.history) if plan.action == "fork" else plan.missed
            row = db.get_session(self.req.session_id) or {}
            cid = client.create(title=str(row.get("title") or "") or None, model=_starting_model(self.model_id))
            client.send(cid, self._text(handoff.handoff_text(missed) if missed else None), self._pictures())
            before, created = -1, True
        record: dict = {"thread_id": cid}
        if (records.get(key) or {}).get("thread_id") != cid:
            record.update(seen=None if created else handoff.resumed_position(self.history, plan),
                          own_turns=[], shared=False)
        handoff.write_record(db, self.req.session_id, PROVIDER, key, record)
        return cid, before

    def run(self) -> tuple[str, dict, list[dict]]:
        from openprogram.runtime.context.session_database import default_db
        if self.cancel_event.is_set():
            return "", self.usage, self.tool_calls
        db = default_db()
        marked: Optional[tuple[str, str]] = None
        finished = False
        try:
            try:
                cid, before = self._open(db)
            except client.AntigravityError as exc:
                raise _failure(str(exc)) from exc
            self.cid = cid
            marked = (PROVIDER, cid)
            handoff.enter_running(marked)
            self._follow(cid, before)
            finished = True
        finally:
            for call_id in list(self.open_cards):
                self._end_card(call_id, "Stopped", True, "cancelled")
            if self.cid:
                self._remember(db, seen=finished)
            if marked:
                handoff.leave_running(marked)
        from openprogram.state.reply_text import reply_text
        return reply_text(self.blocks).strip(), self.usage, self.tool_calls

    def _follow(self, cid: str, before: int) -> None:
        """Show the turn's steps as the app writes them, until its reply with no call."""
        from openprogram.state.store.session.external_import import antigravity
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
            try:
                order, steps = antigravity._read_steps(path)
            except OSError:
                order, steps = [], {}
            for index in order:
                if index <= before or index in shown:
                    continue
                step = steps[index]
                if step.get("status") not in (None, "DONE", "ERROR", "CANCELED", "CANCELLED"):
                    break  # being written: read whole once done, and the ones after it then
                shown.add(index)
                if self._step(index, step):
                    return
            if self.own is None and time.monotonic() - sent_at > SENT_SECONDS:
                raise _failure("the message did not reach the conversation")
            time.sleep(POLL_SECONDS)

    def _step(self, index: int, step: dict) -> bool:
        """Show one step; whether the turn ended with it."""
        from openprogram.state.store.session.external_import import antigravity
        kind, source = step.get("type"), step.get("source")
        if kind == "USER_INPUT" and source == "USER_EXPLICIT":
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
            key = handoff.branch_key(self.req)
            own = list((handoff.read_records(db, self.req.session_id, PROVIDER).get(key) or {}).get("own_turns") or [])
            if self.own and self.own not in own:
                own = (own + [self.own])[-_OWN_TURNS_KEPT:]
            update: dict = {"thread_id": self.cid, "own_turns": own}
            if seen:
                update.update(seen=self.assistant_msg_id, at=time.time())
            elif self.own:
                update.update(handoff.held_record(self.history, getattr(self.req, "user_msg_id", None),
                                                  getattr(self.req, "user_text", None)))
            handoff.write_record(db, self.req.session_id, PROVIDER, key, update)
        except Exception:  # noqa: BLE001 - the next turn hands off what it cannot tell
            _log.warning("Antigravity conversation record not kept for %s", self.req.session_id, exc_info=True)


def _starting_model(model_id: Optional[str]) -> Optional[str]:
    """The model a new conversation starts on: one the app offers (a synced conversation's
    own model, which the app names otherwise, starts on the app's default)."""
    return model_id if any(model["id"] == model_id for model in client.MODELS) else None


def _last_step(path: Path) -> int:
    from openprogram.state.store.session.external_import import antigravity
    try:
        order, _ = antigravity._read_steps(path)
    except OSError:
        return -1
    return max(order, default=-1)
