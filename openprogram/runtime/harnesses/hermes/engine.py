"""One conversation turn run by Hermes Agent over ACP (``hermes acp``).

The turn is DeepSeek Harness's ACP turn (``harnesses.deepseek.engine``) with
Hermes's own calls: a saved session reopens with ``session/load`` (its
``session/resume`` starts another session when the id is unknown, without
saying so), the model is picked with ``session/set_model`` from the
``models`` its sessions offer, and the prompt's answer carries the turn's
token use (``usage``). Hermes streams a session's history back before it
answers ``session/load``, so none of it reaches the turn. Its dangerous
commands ask with ``session/request_permission`` about a check of their own
(``perm-check-N``), not the tool call, so the request opens no card.

The session is a real Hermes session in ``~/.hermes/state.db``, kept per
branch in the conversation's ``harness_threads``: a conversation synced from
Hermes continues its session, and a new chat starts one. Hermes writes the
person's message to the store as the turn starts; the ids of the turns it
wrote for the prompt (``external_import.hermes.user_turns``) are kept as
``own_turns``, so the app sync does not write them twice. A turn a terminal
has running in the session is waited for first (``HarnessTurn.wait_for_app``).
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Optional

from openprogram.runtime.harnesses.codex.client import AppServer, AppServerError
from openprogram.runtime.harnesses.deepseek.engine import DshTurn, _content_text
from openprogram.runtime.harnesses.hermes import client
from openprogram.runtime.harnesses.turn import own_turns

_log = logging.getLogger(__name__)

PROVIDER = "hermes-harness"
HARNESS_ID = "hermes"


class HermesEngine:
    """The engine registered for ``hermes-harness``."""

    provider = PROVIDER
    label = "Hermes"
    keeps_helper_threads_apart = True

    def run_turn(self, *, req, history, on_event, cancel_event, assistant_msg_id,
                 ordered_blocks_out, execution_context) -> tuple[str, dict, list[dict]]:
        from openprogram.runtime.harnesses.acp.engine import machine_engine
        there = machine_engine(HARNESS_ID, req)
        if there is not None:
            return there.run_turn(req=req, history=history, on_event=on_event, cancel_event=cancel_event,
                                  assistant_msg_id=assistant_msg_id, ordered_blocks_out=ordered_blocks_out,
                                  execution_context=execution_context)
        return HermesTurn(
            req=req, history=history or [], on_event=on_event, cancel_event=cancel_event,
            assistant_msg_id=assistant_msg_id or f"{req.user_msg_id}_reply",
            ordered_blocks_out=ordered_blocks_out, execution_context=execution_context,
        ).run()


def _arguments(update: dict) -> dict:
    """A tool call's arguments as Hermes shows them: ``rawInput`` when sent, else what its
    content says (a command's text) and the files it touches."""
    if isinstance(update.get("rawInput"), dict):
        return update["rawInput"]
    shown: dict = {}
    text = _content_text(update.get("content"))
    if text:
        shown["input"] = text
    paths = [str(loc.get("path")) for loc in update.get("locations") or [] if isinstance(loc, dict) and loc.get("path")]
    if paths:
        shown["paths"] = paths
    return shown


def _result_text(update: dict) -> str:
    """A tool's result: its text and each file it changed (ACP ``diff`` entries), else ``rawOutput``."""
    content = update.get("content")
    text = _content_text(content)
    changed = [str(c.get("path")) for c in content or [] if isinstance(c, dict) and c.get("type") == "diff" and c.get("path")]
    shown = "\n".join(part for part in (text, *(f"Changed {path}" for path in changed)) if part)
    raw = update.get("rawOutput")
    if not shown and raw is not None:
        shown = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
    return shown


class HermesTurn(DshTurn):
    provider = PROVIDER
    harness_id = HARNESS_ID
    label = "Hermes"
    acp: Any = client
    resume_method = "session/load"
    #: The session's turns as the prompt went, or None before, and what was sent.
    _before: Optional[list[tuple[str, str]]] = None
    _sent = ""

    def run(self) -> tuple[str, dict, list[dict]]:
        self.wait_for_app(PROVIDER)
        return super().run()

    def _app_answers(self, threads: dict[str, set[str]]) -> bool:
        from openprogram.models.gateway.agents.running import list_running
        from openprogram.state.store.session.external_import import hermes
        db = self._store()
        for session_id, own in threads.items():
            if hermes.activity(f"{db}#{session_id}") is None:
                continue
            turns = hermes.user_turns(db, session_id)
            # A turn is left open too by one that was stopped or killed: then nothing writes it.
            if turns and turns[-1][0] not in own and any(
                    " acp" not in command for _, command in list_running(r"(^|/)hermes( |$)")):
                return True
        return False

    def _store(self) -> Path:
        home = self._hermes_home()
        return home / "state.db" if home is not None else client.state_db()

    def _hermes_home(self) -> Optional[Path]:
        from openprogram.runtime.context.session_database import default_db
        try:
            imported = (default_db().get_session(self.req.session_id) or {}).get("imported_from") or {}
        except Exception:  # noqa: BLE001
            return None
        if not isinstance(imported, dict) or imported.get("agent") != self.harness_id or not imported.get("path"):
            return None
        path = Path(str(imported["path"]))
        if path.name == "state.db" and path.parent.is_dir():
            return path.parent
        return None

    def _launch(self) -> tuple[list[str], dict[str, str]]:
        home = self._hermes_home()
        if home is not None and home != client.hermes_home():
            return [], {"HERMES_HOME": str(home)}
        return [], {}

    def _options_of(self, answer: Any) -> list:
        if answer is None:
            # Hermes answers ``session/load`` of an unknown id with nothing.
            raise AppServerError("Hermes has no such session")
        return client.options_of(answer)

    def _remember_models(self, options: list) -> None:
        client.save_options(options)
        super()._remember_models(options)

    def _configure(self, server: AppServer, options: list) -> None:
        """Pick the branch's model for the session, where it differs; no effort is set over ACP."""
        model = self.model_id
        if not model or model.lower() in ("default", "auto"):
            return
        current = next((o.get("currentValue") for o in options if isinstance(o, dict) and o.get("id") == "model"), None)
        if current == model:
            return
        try:
            server.request("session/set_model", {"sessionId": self.session_id, "modelId": model}, timeout=120)
        except AppServerError as exc:
            if exc.exited:
                raise
            _log.info("Hermes kept its model for %s (%s)", self.session_id, exc)

    def _prompt(self, server: AppServer, note: Optional[str]) -> list[dict]:
        from openprogram.state.store.session.external_import import hermes
        blocks = super()._prompt(server, note)
        try:
            self._sent, self._before = blocks[0]["text"], hermes.user_turns(self._store(), self.session_id or "")
        except Exception:  # noqa: BLE001 - the app sync then tells this turn by its text
            _log.debug("Hermes store not read before the prompt", exc_info=True)
        return blocks

    def _drain(self) -> None:
        try:
            super()._drain()
        finally:
            self._own_rows()

    def _own_rows(self) -> None:
        """Keep the turns Hermes wrote for this prompt as the engine's own."""
        if self._before is None or not self.session_id or not self.prompt_sent.is_set():
            return
        from openprogram.state.store.session.external_import import hermes
        try:
            found = own_turns(self._sent, self._before, hermes.user_turns(self._store(), self.session_id))
        except Exception:  # noqa: BLE001
            _log.debug("Hermes turns not read for %s", self.session_id, exc_info=True)
            return
        self.message_ids += [turn for turn in found if turn not in self.message_ids]

    def _update(self, update: dict) -> None:
        kind = update.get("sessionUpdate")
        if kind == "user_message_chunk":
            return  # a prompt Hermes queued, sent as the person's: never this turn's reply
        if kind == "tool_call":
            self._start_card(str(update.get("toolCallId") or ""), str(update.get("title") or "tool"), _arguments(update))
        elif kind == "tool_call_update" and update.get("status") in ("completed", "failed"):
            failed = update["status"] == "failed"
            self._end_card(str(update.get("toolCallId") or ""), _result_text(update), failed,
                           "error" if failed else "completed")
        else:
            super()._update(update)
