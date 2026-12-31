"""What the turns of all outside agents have in common: their state, their calls' cards, and how a call ends.

A call ends as what is known of it, by the outcomes OpenProgram's own agent writes
(``state/messages/call_state.py``):

* one that was refused, or that the agent asked about without getting a yes, was not run;
* one that wrote output had begun: a stop cuts it off, and what it wrote is kept;
* of any other that is open when its turn ends nothing says whether it began: it was stopped.

Design: docs/reference/design/integrations/harness-engines.html
"""
from __future__ import annotations

import json
import threading
from typing import Any, Callable, Optional

from openprogram.runtime.harnesses import handoff, host_tools, split_ref

#: How often it is looked whether the app's own turn is over, and how long the sync then has to write it here.
APP_WAIT_SECONDS = 0.5
APP_SYNCED_SECONDS = 1.0


def own_turns(sent: str, before: list[tuple[str, str]], now: list[tuple[str, str]]) -> list[str]:
    """The ids of the turns the message ``sent`` opened in the agent's conversation, of its turns
    (id, what the person said) as they were ``before`` and are ``now``. One the person wrote in the app
    meanwhile is not among them; an earlier one the agent copied as it compacted is. All that came
    where none reads as the message."""
    def words(text: str) -> str:
        return " ".join((text or "").split())

    known, copies = {turn for turn, _ in before}, {words(text) for _, text in before}
    came = [(turn, words(text)) for turn, text in now if turn not in known]
    mine = words(sent)
    if all(text != mine for _, text in came):
        return [turn for turn, _ in came]
    return [turn for turn, text in came if text == mine or text in copies]


class HarnessTurn:
    """One turn of a conversation in an outside agent."""

    def __init__(self, *, req, history, on_event, cancel_event, assistant_msg_id, ordered_blocks_out,
                 execution_context=None) -> None:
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
        self.last_message: Optional[str] = None
        self.open_cards: dict[str, dict] = {}
        #: The calls that were not let run, by id: the refusal (``permissions.refusal``), or None for
        #: one the agent asked about and got no yes for.
        self.refused: dict[str, Any] = {}
        #: What each open call has written so far, in pieces.
        self.written: dict[str, list[str]] = {}
        #: The calls of OpenProgram's own tools that have arrived here, by id.
        self.host_calls: set[str] = set()
        access = host_tools.current()
        if access is not None:
            access.turn = self  # a call of OpenProgram's own tools is asked about and refused as any other

    def wait_for_app(self, provider: str) -> None:
        """Wait while the agent's app or a terminal is still answering in this conversation's thread.

        Two programs writing one thread would fork it or mix two turns; the message sent here goes in
        once the other turn is over and the app sync has written it here, so the handoff is planned
        from it. A Stop ends the wait and the turn."""
        from openprogram.runtime.context.session_database import default_db
        records = handoff.read_records(default_db(), self.req.session_id, provider, "")
        threads = {str(r["thread_id"]): set(r.get("own_turns") or ())
                   for r in records.values() if isinstance(r, dict) and r.get("thread_id")}
        waited = False
        while threads and not self.cancel_event.is_set() and self._app_answers(threads):
            waited = True
            self.cancel_event.wait(APP_WAIT_SECONDS)
        if waited:
            self.cancel_event.wait(APP_SYNCED_SECONDS)

    def _app_answers(self, threads: dict[str, set[str]]) -> bool:
        """Whether a turn that is not from here runs in one of ``threads`` (each with the ids of its
        turns that are)."""
        return False

    def _emit(self, event: dict) -> None:
        self.on_event({"type": "chat_response", "data": {
            "type": "stream_event", "session_id": self.req.session_id,
            "msg_id": self.req.user_msg_id, "event": event,
        }})

    def _round_start(self) -> bool:
        """A block opens a model response when it is the turn's first or follows a call."""
        last = self.blocks[-1] if self.blocks else None
        return last is None or last.get("type") == "tool"

    def _start_card(self, call_id: str, tool: str, arguments: Any, *, provider_executed: bool = False) -> None:
        if not call_id or call_id in self.open_cards:
            return
        if not isinstance(arguments, dict):
            arguments = {} if arguments is None else {"input": arguments}
        # A card's input is its arguments as JSON, as OpenProgram's own tools' are.
        shown = json.dumps(arguments, ensure_ascii=False, default=str)
        block = {"type": "tool", "tool": tool, "tool_call_id": call_id, "input": shown}
        if provider_executed:
            block["provider_executed"] = True
        if self._round_start():
            block["round_start"] = True
        self.blocks.append(block)
        self.open_cards[call_id] = block
        self.last_message = None
        if not provider_executed:
            self._emit({"type": "tool_use", "tool": tool, "input": shown, "tool_call_id": call_id})

    def card_of(self, tool: str, arguments: dict) -> str:
        """The open call of the agent's that is this call of a tool OpenProgram gives it, by id: an
        agent that calls the tool does not name its own call. "" when it has shown none."""
        for call_id, block in list(self.open_cards.items()):
            if (call_id not in self.host_calls and tool in block["tool"] and host_tools.is_own(block["tool"], arguments)
                    and json.loads(block["input"]) == arguments):
                self.host_calls.add(call_id)
                return call_id
        return ""

    def ask(self, ask: Callable[..., Any], owner: Any, call_id: str, *asked: Any, **card: Any) -> Any:
        """Ask the person about a call with ``ask`` (``approvals/live.py``). It has not begun while
        they are asked, and does not when they give no answer."""
        self.refused.setdefault(call_id, None)
        said = ask(owner, *asked, publish=self.on_event, cancel_event=self.cancel_event,
                   call=(self.assistant_msg_id, call_id), **card)
        if said.outcome != "cancelled" and self.refused[call_id] is None:
            del self.refused[call_id]
        return said

    def _end_card(self, call_id: str, result: str, is_error: bool, outcome: str) -> None:
        """End a call with what the agent says of it, and what is known here of whether it ran."""
        block = self.open_cards.pop(call_id, None)
        if block is None:
            return
        from openprogram.runtime.conversation.event_parsing import STORED_DETAILS_KEY, STORED_RESULT_KEY, shorten
        from openprogram.runtime.execution.run_control.stop_reasons import NOT_RUN_TEXT
        begun = bool(self.written.pop(call_id, None))
        unanswered = call_id in self.refused and not begun
        refused = self.refused.pop(call_id, None)
        if refused is not None:
            result, is_error, outcome = result or refused.text, True, "not_started"
        elif is_error and (unanswered or outcome == "not_started" and not begun):
            result, outcome = NOT_RUN_TEXT, "not_started"
        elif is_error and self.cancel_event.is_set():
            outcome = "cancelled"  # the error is what the stop made of a call that was open
        shown = shorten(result)
        event = {"type": "tool_result", "tool": block["tool"], "result": shown, "is_error": is_error,
                 "outcome": outcome, "tool_call_id": call_id}
        if block.get("provider_executed"):
            block.update(result=shown, is_error=is_error, outcome=outcome)
            event.update(provider_executed=True, input=block["input"])
        else:
            if shown != result:
                event[STORED_RESULT_KEY] = result
            if refused is not None:
                from openprogram.runtime.permissions.refusal import details
                event[STORED_DETAILS_KEY] = details(refused)
            self.tool_calls.append({"id": call_id, "tool_call_id": call_id, "tool": block["tool"],
                                    "input": block["input"], "result": shown, "is_error": is_error, "outcome": outcome})
        self._emit(event)

    def _close_cards(self) -> None:
        """End the calls the agent left open, as the turn is over."""
        for call_id in list(self.open_cards):
            wrote = "".join(self.written.get(call_id, ())).rstrip()
            said = "" if self.refused.get(call_id) else "Stopped"
            self._end_card(call_id, "\n\n".join(filter(None, (wrote, said))), True, "cancelled")


__all__ = ["HarnessTurn", "own_turns"]
