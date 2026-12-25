"""One conversation turn run by any ACP agent (``harnesses.acp.agents``).

The turn is the one the other ACP harnesses run (``deepseek.engine``, with
Gemini CLI's wait for a replayed history to end): the agent makes the model
calls and runs its own tools, its updates become the chat's text and cards,
its permission requests reach the person as live waits, Stop is
``session/cancel``, and the session is the agent's own, kept per branch in
the conversation's ``harness_threads`` and reopened for the next turn. An
agent that keeps no sessions gets the conversation so far with each message.

What differs between agents is read from what they send, not from their name:

* A tool call may be announced before its arguments are known (``pending``
  with an empty ``rawInput``); its card opens with the first update that has
  them, that says it runs, or that asks about it.
* A permission request may name a tool call that is announced only afterwards, or
  a check of the agent's own; it opens no card by itself.
* A tool call may come in one piece, already ``completed``.
* A request whose options are several one-time choices is a question (Pi's
  extensions ask so), put to the person on the question card.
"""
from __future__ import annotations

import logging
from typing import Any, Optional

from openprogram.runtime.harnesses.acp import agents, client
from openprogram.runtime.harnesses.codex.client import AppServer, AppServerError
from openprogram.runtime.harnesses.deepseek.engine import (
    DeepSeekHarnessEngine, DshTurn, _content_text, _error_reason, dsh_effort,
)
from openprogram.runtime.harnesses.gemini_cli.engine import GeminiTurn
from openprogram.runtime.harnesses.hermes.engine import _arguments, _result_text
from openprogram.runtime.harnesses.machine import kept_as, of_turn

_log = logging.getLogger(__name__)

#: The states of a tool call that ended.
_ENDED = ("completed", "failed")


def _joined(known: Optional[dict], update: dict) -> dict:
    """What is known of a call with what ``update`` says; a field that is ``null`` or ``{}`` says nothing."""
    return {**(known or {}), **{key: value for key, value in update.items() if value not in (None, {})}}


class _Agent:
    """What the shared turn asks of a harness's client module."""

    def __init__(self, agent_id: str) -> None:
        self.agent_id = agent_id

    def pool(self):
        return client.pool_of(self.agent_id)


class AcpEngine(DeepSeekHarnessEngine):
    """The engine registered for each ACP agent's provider."""

    def __init__(self, agent_id: str) -> None:
        agent = agents.on_machine(agent_id)
        self.agent_id = agent_id
        self.provider = f"{agent_id}-harness"
        self.label = agent.label if agent else agent_id
        self._turn = type("AcpAgentTurn", (AcpTurn,), {
            "provider": self.provider, "harness_id": agent_id, "label": self.label, "acp": _Agent(agent_id),
            "titles_commands": agent_id == "gemini-cli",
        })

    @property
    def turn(self) -> type:
        return self._turn


def machine_engine(agent_id: str, req: Any) -> Optional[AcpEngine]:
    """The engine that runs a turn of an agent with an engine of its own (Gemini CLI, Hermes) on the
    machine its conversation is on, or None for one on this computer. Their own engines read the
    sign-in, the saved sessions and the store of the install on this computer; what a turn on
    another machine needs is in the protocol."""
    return AcpEngine(agent_id) if of_turn(req, f"{agent_id}-harness") is not None else None


class AcpTurn(GeminiTurn):
    #: Whether this turn started the session, so its current values are the agent's defaults.
    _new_session = False

    def __init__(self, **values: Any) -> None:
        super().__init__(**values)
        self.machine = of_turn(self.req, self.provider, self.model_id)
        #: Tool calls announced without their arguments, by id: the announcement.
        self._announced: dict[str, dict] = {}
        #: Tool calls known only from a permission request.
        self._asked: dict[str, dict] = {}
        #: The newest output of each running call: an update names only what changed.
        self._output: dict[str, dict] = {}
        #: The content that came with the announcement of a call: its result when no update has one.
        self._first_content: dict[str, Any] = {}

    # -- the session ------------------------------------------------------

    def _launch(self) -> tuple[list[str], dict[str, str]]:
        return [], {}

    def _session(self, server: AppServer, fresh: bool) -> tuple[Optional[str], list]:
        self.resume_method = getattr(server, "reopen_method", None) or "session/load"
        return super()._session(server, fresh)

    def _options_of(self, answer: Any) -> list:
        return client.options_of(answer)

    def _remember_models(self, options: list) -> None:
        self._new_session = True  # called for a session this turn started
        self._keep_models(options, new_session=True)

    def _keep_models(self, options: list, *, new_session: bool) -> None:
        try:
            from openprogram.runtime.harnesses.models import remember_models
            rows = client.remember(kept_as(self.harness_id, self.machine), options, new_session=new_session,
                                   images=bool(getattr(self.server, "takes_images", True)))
            remember_models(self.harness_id, rows, self.machine)
        except Exception:  # noqa: BLE001 - the next session offers them again
            _log.debug("%s models not kept", self.label, exc_info=True)

    def _reason(self, message: str):
        from openprogram.models.providers.failures.errors import ErrorReason
        text = message.lower()
        if "not signed in" in text or "authentication" in text or "log in" in text or "login" in text:
            return ErrorReason.AUTHENTICATION
        return _error_reason(message)

    def _configure(self, server: AppServer, options: list) -> None:
        """Pick the branch's model and thinking level for the session, where they differ."""
        def choose(role: str, value: str, options: list) -> list:
            chosen = client.option(options, role) or {}
            if chosen.get("config_id"):
                answer = server.request("session/set_config_option", {
                    "sessionId": self.session_id, "configId": chosen["config_id"], "value": value}, timeout=120)
                return client.options_of(answer) or options
            server.request("session/set_model", {"sessionId": self.session_id, "modelId": value}, timeout=120)
            return [{**o, "currentValue": value} if o.get("id") == role else o for o in options]

        offered = client.option(options, "model")
        model = self.model_id
        if offered and model and model.lower() not in ("default", "auto") and offered.get("currentValue") != model:
            options = choose("model", model, options)
            # The levels are the chosen model's now.
            self._keep_models(options, new_session=False)
        elif offered is None and model and model.lower() not in ("default", "auto"):
            # Reopened without its models in the answer: the model may still be another one.
            try:
                options = choose("model", model, options)
            except AppServerError as exc:
                if exc.exited:
                    raise
                _log.info("%s kept its model for %s (%s)", self.label, self.session_id, exc)
        thinking = client.option(options, "reasoning_effort")
        if thinking:
            level = self._level(thinking, client.levels(options))
            if level and level != thinking.get("currentValue"):
                try:
                    options = choose("reasoning_effort", level, options)
                except AppServerError as exc:
                    if exc.exited:
                        raise
                    _log.info("%s kept its thinking level for %s (%s)", self.label, self.session_id, exc)
        server.__dict__.setdefault("options", {})[self.session_id] = options

    def _level(self, thinking: dict, levels: list[str]) -> Optional[str]:
        """The level this turn asks for: the one picked, else the model's own again, since a
        level set earlier stays with the session."""
        picked = str(getattr(self.req, "thinking_effort", None) or "").strip().lower()
        if picked == "off" and "off" not in levels and "none" in levels:
            return "none"
        if picked in levels:
            return picked
        nearest = dsh_effort(picked, levels) if levels else None
        if nearest:
            return nearest
        if any(row["value"] == "default" for row in thinking["options"]):
            return "default"
        return None if self._new_session else self._default_effort()

    # -- its updates ------------------------------------------------------

    def _update(self, update: dict) -> None:
        kind = update.get("sessionUpdate")
        if kind == "user_message_chunk":
            return  # the person's own words, not the reply
        if kind not in ("tool_call", "tool_call_update"):
            if kind in ("agent_message_chunk", "agent_thought_chunk"):
                self._open_announced()
            super()._update(update)
            return
        call_id = str(update.get("toolCallId") or "")
        status = update.get("status")
        if kind == "tool_call" and update.get("content"):
            shown = _content_text(update["content"])
            if not shown or shown != _arguments(update).get("input"):  # else it is the card's input
                self._first_content[call_id] = update["content"]
        if call_id not in self.open_cards:
            known = self._announced.get(call_id) or self._asked.get(call_id)
            if known is None and kind == "tool_call_update":
                return  # of a call that has ended, or one never announced
            call = _joined(known, update)
            if known and known.get("title"):
                call["title"] = known["title"]  # the tool's name; a later title says what it does
            if status in (None, "pending") and not _arguments(call):
                self._announced[call_id] = call
                return
            self._open_call(call_id, call)
        if kind == "tool_call_update":
            output = self._output.setdefault(call_id, {})
            output.update({k: update[k] for k in ("content", "rawOutput") if update.get(k) is not None})
        if status in _ENDED:
            failed = status == "failed"
            output = self._output.pop(call_id, None) or update
            result = _result_text(output) or _result_text({"content": self._first_content.get(call_id)})
            self._end_card(call_id, result, failed, "error" if failed else "completed")

    def _open_call(self, call_id: str, call: dict) -> None:
        self._announced.pop(call_id, None)
        self._asked.pop(call_id, None)
        self._start_card(call_id, str(call.get("title") or "tool"), _arguments(call))

    def _open_announced(self) -> None:
        for call_id, call in list(self._announced.items()):
            self._open_call(call_id, call)

    def _drain(self) -> None:
        try:
            super()._drain()
        finally:
            self._open_announced()  # what it never ran is shown, and ended with the turn

    # -- its requests -----------------------------------------------------

    def _answer(self, message: dict) -> None:
        params = message.get("params") or {}
        call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        call_id = str(call.get("toolCallId") or "")
        known = self._announced.get(call_id)
        if known is not None:
            self._open_call(call_id, {**_joined(known, call), "title": known.get("title") or call.get("title")})
        elif call_id and call_id not in self.open_cards:
            self._asked[call_id] = call
        choices = [o for o in params.get("options") or []
                   if isinstance(o, dict) and o.get("optionId") and o.get("name")]
        allowing = [o for o in choices if o.get("kind") == "allow_once"]
        if len(allowing) > 1 and call.get("kind") in (None, "", "other"):
            self._ask_choice(message, call_id, str(call.get("title") or self.label), choices)
            return
        if not allowing:
            always = next((o for o in choices if o.get("kind") == "allow_always"), None)
            if always is not None:
                # An agent that offers no one-time approval: its only one is what Allow means.
                message = {**message, "params": {**params, "options": [
                    *params["options"], {**always, "kind": "allow_once"}]}}
        if not call.get("rawInput"):
            # The content or the files it names say something of a call that has no card.
            message = {**message, "params": {**message["params"], "toolCall": {**call, "rawInput": _arguments(
                {key: value for key, value in call.items() if key != "rawInput"})}}}
        DshTurn._answer(self, message)

    def _ask_choice(self, message: dict, call_id: str, question: str, choices: list[dict]) -> None:
        """Put a request with several choices to the person as a question; no answer is
        ``cancelled``. No permission mode picks one for them."""
        from openprogram.runtime.permissions.approvals.live import ask_live_questions, live_owner_from
        from openprogram.runtime.permissions.attended import stepped_away
        assert self.server is not None
        cancelled = {"outcome": {"outcome": "cancelled"}}
        owner = live_owner_from(self.execution_context, self.req.session_id, self.harness_id)
        if owner is None or stepped_away(self.req.session_id):
            self.server.respond(message["id"], cancelled)
            return
        reply = ask_live_questions(
            owner, [{"prompt": question, "question_title": question, "options": [str(o["name"]) for o in choices],
                     "multi": False, "allow_custom": False}],
            publish=self.on_event, cancel_event=self.cancel_event,
            ended=lambda server=self.server: server is None or not server.alive,
            call=(self.assistant_msg_id, call_id),
        )
        answer = reply.value[0] if reply.outcome == "answered" and reply.value else None
        picked = answer[0] if isinstance(answer, list) and answer else answer
        chosen = next((o for o in choices if str(o["name"]) == str(picked)), None)
        self.server.respond(message["id"], cancelled if chosen is None else
                            {"outcome": {"outcome": "selected", "optionId": str(chosen["optionId"])}})
