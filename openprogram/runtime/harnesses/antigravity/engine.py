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
message as the app keeps its own. A message sent while the turn runs goes into
the conversation at once, and the turn ends with the reply to the last one the
app took. Stop stops the app's turn. What the agent may do without asking is the
app's own setting, which a message here cannot change.

agy: each turn is one ``agy -p`` in the conversation's folder, the first
starting a conversation and later ones resuming it (``-r <id>``); the steps
it writes show as it runs, as the app's do (a first turn's conversation is
found as its folder appears), and the envelope it prints at the end settles
the reply, the usage and the actions agy's permissions denied (shown in the
reply as agy reports them). A headless run reads nothing once it is started, so
a message sent meanwhile goes to another run of the same turn (``-r <id>``) when
it ends. What it may do is agy's own ``settings.json``; Plan mode runs it with
``--mode plan``. Stop ends the process. Pictures are not passed on, and the
message says so.

The Antigravity conversation is kept per branch in the conversation's
``harness_threads``, like a Codex thread (a helper's under ``agent:<its first
message>``, apart from its caller's branch), with the ids of the turns it ran
(``own_turns``: the steps of the person's messages) so the app sync does not
write them twice; turns said here and not in Antigravity reach it as a
handoff transcript before the message. Antigravity has no fork, so a new
branch starts a conversation with one.
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from openprogram.runtime.harnesses import folder_files, handoff, launch, steering, turn_files
from openprogram.runtime.harnesses.antigravity import agy, client
from openprogram.runtime.harnesses.failure import agent_failed, not_installed
from openprogram.runtime.harnesses.turn import HarnessTurn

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
#: How much of a message is compared with what the transcript says was sent.
_COMPARED = 200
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
            ordered_blocks_out=ordered_blocks_out, execution_context=execution_context,
        ).run()


@dataclass(eq=False)
class _Sent:
    """A message sent into the app's conversation while its turn ran."""

    message_id: str
    text: str
    pictures: list[tuple[str, bytes]]


def _words(text: Any) -> str:
    return " ".join(str(text or "").split())


def _unfinished(step: dict) -> bool:
    """Whether a step is still being written (one that went on in the background is done)."""
    from openprogram.state.store.session.external_import import antigravity
    return (step.get("status") not in (None, "DONE", "ERROR", "CANCELED", "CANCELLED")
            and not antigravity.is_background_handoff(step))


def _without_pictures(text: str, count: int) -> str:
    """``text`` for agy, which takes no pictures. They are never dropped unsaid: the agent
    can tell the person it did not see them."""
    if not count:
        return text
    return f"{text}\n\n[{count} attached image{'s' if count > 1 else ''} could not be passed on to {LABEL}.]"


class AntigravityTurn(HarnessTurn):
    def __init__(self, *, req, history, on_event, cancel_event, assistant_msg_id, ordered_blocks_out,
                 execution_context: Optional[dict] = None) -> None:
        super().__init__(req=req, history=history, on_event=on_event, cancel_event=cancel_event,
                         assistant_msg_id=assistant_msg_id, ordered_blocks_out=ordered_blocks_out,
                         execution_context=execution_context)
        self.cid: Optional[str] = None
        #: The steps of the person's messages this turn sent.
        self.own: list[str] = []
        #: Whether the message the turn (or its present agy run) sent is in the transcript.
        self.taken = False
        #: Messages sent mid-turn that the transcript does not show yet.
        self.waiting: list[_Sent] = []
        #: Every message of the turn, oldest first, and those the conversation did not get.
        self.messages: list[str] = [str(getattr(req, "user_msg_id", None) or "")]
        self.untold: list[str] = []
        #: The turn's first message as the app was sent it.
        self.first = ""
        #: A message came while calls had no result yet.
        self.interrupted = False
        #: The person wrote in the app itself: the steps up to the next message in
        #: ``waiting`` answer that and are not this turn's.
        self.theirs = False
        #: Whether the turn has its reply and only waits for a message in ``waiting``.
        self.idle = False
        self.last_sign = time.monotonic()
        self.via = APP
        self.key = _thread_key(req, history)
        self.cwd: Optional[str] = None
        self.left_work = False  # a command or timer Antigravity put into its background
        self.run_: Optional[agy.Run] = None

    # -- frames and blocks ------------------------------------------------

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
        super()._start_card(call_id, tool, arguments)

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

    @staticmethod
    def _is_agy_home(path: Path) -> bool:
        return path.name in ("antigravity-cli", "antigravity-acp")

    def _home(self) -> Path:
        imported_home = self._imported_home()
        if imported_home is not None and self._is_agy_home(imported_home) == (self.via == AGY):
            return imported_home
        return agy.home() if self.via == AGY else client.home()

    def _transcript(self, cid: str) -> Path:
        from openprogram.state.store.session.external_import.antigravity import TRANSCRIPT
        return self._home() / "brain" / cid / TRANSCRIPT

    def _text(self, note: Optional[str], *, has_pictures: bool = False) -> str:
        from openprogram.runtime.harnesses.permissions import plan_mode_prefix
        from openprogram.state.messages.attachment_markers import format_for_outside
        from openprogram.state.authority import render_outside_input
        raw_text = format_for_outside(
            self.req.user_text or "",
            strip_images=has_pictures and self.via != AGY,
        )
        text = handoff.with_outside_notes(self.req, render_outside_input(self.req, raw_text))
        if self.via == AGY:
            text = _without_pictures(text, len(self._images()))
            return f"{note}\n\n{text}" if note else text
        parts = [p for p in (plan_mode_prefix(self.req), note, text) if p]
        return "\n\n".join(parts)

    def _images(self) -> list[dict]:
        """The person's attached images."""
        return [a for a in getattr(self.req, "attachments", None) or []
                if isinstance(a, dict) and a.get("type") == "image"]

    def _pictures(self, images: list[dict]) -> list[tuple[str, bytes]]:
        """``images`` as they are sent: (media type, bytes)."""
        import base64
        import mimetypes
        found: list[tuple[str, bytes]] = []
        for attachment in images:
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

    def _is_private(self) -> bool:
        """A private conversation runs in agy where it is installed: the app would keep its copy."""
        from openprogram.runtime.context.session_database import default_db
        return bool((default_db().get_session(self.req.session_id) or {}).get("private"))

    def _way(self, records: dict, plan: "handoff.ThreadPlan") -> tuple[str, "handoff.ThreadPlan"]:
        """Which way the turn goes (the app or agy), and how it reaches its thread."""
        binary = agy.binary_path()
        if plan.action == "resume" and plan.thread_id:
            cid = str(plan.thread_id)
            record = next((r for r in records.values() if isinstance(r, dict) and r.get("thread_id") == cid), {})
            imported_home = self._imported_home()
            via = record.get("via") or (AGY if (
                (imported_home is not None and self._is_agy_home(imported_home))
                or ((agy.home() / "brain" / cid).is_dir() and not (client.home() / "brain" / cid).is_dir())
            ) else APP)
            if via == AGY and binary is None and client.installed():
                return APP, handoff.ThreadPlan("start", missed=list(self.history))
            if via == APP and binary is not None and not client.installed():
                return AGY, handoff.ThreadPlan("start", missed=list(self.history))
            return via, plan
        if binary is not None and (self.key.startswith("agent:") or self._is_private() or client.hub() is None):
            return AGY, plan
        if not client.installed():
            from openprogram.models.providers.failures.errors import ErrorReason, LLMError
            raise LLMError(**not_installed(LABEL, HARNESS_ID),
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
        pictures = self._pictures(self._images())
        if plan.action == "resume" and plan.thread_id:
            cid = str(plan.thread_id)
            before = _last_step(self._transcript(cid))
            self.first = self._text(handoff.handoff_text(plan.missed) if plan.missed else None,
                                    has_pictures=bool(pictures))
            turn_files.ready(None)
            client.send(cid, self.first, pictures)
            created = False
        else:
            missed = list(self.history) if plan.action == "fork" else plan.missed
            row = db.get_session(self.req.session_id) or {}
            cid = client.create(
                title=str(row.get("title") or "") or None,
                model=_starting_model(self.model_id, getattr(self.req, "thinking_effort", None)),
            )
            self.first = self._text(handoff.handoff_text(missed) if missed else None, has_pictures=bool(pictures))
            turn_files.ready(None)
            client.send(cid, self.first, pictures)
            before, created = -1, True
        self._bind(db, records, cid, created=created, plan=plan)
        return cid, before

    def run(self) -> tuple[str, dict, list[dict]]:
        from openprogram.runtime.context.session_database import default_db
        if self.cancel_event.is_set():
            return "", self.usage, self.tool_calls
        db = default_db()
        self.key, records, plan = handoff.resolve_turn_plan(db, self.req, PROVIDER, self.history)
        self.via, plan = self._way(records, plan)
        marked: list[tuple[str, str]] = []
        finished = False
        try:
            if self.via == AGY:
                finished = self._run_agy(db, records, plan, marked)
                turn_files.goes_on(self.left_work)
            else:
                try:
                    cid, before = self._open(db, records, plan)
                except client.AntigravityError as exc:
                    raise self._failed(exc) from exc
                self.cid = cid
                marked.append((PROVIDER, cid))
                handoff.enter_running(marked[0])
                turn_files.goes_on()  # The app works by itself; a stopped or failed turn need not be over there.
                self._follow(cid, before)
                turn_files.goes_on(self.cancel_event.is_set() or self.left_work)
                finished = True
        finally:
            if self.run_ is not None:
                self.run_.stop()
            self._close_cards()
            if self.cid:
                self._remember(db, seen=finished)
            for mark in marked:
                handoff.leave_running(mark)
        from openprogram.state.messages.reply_text import reply_text
        return reply_text(self.blocks).strip(), self.usage, self.tool_calls

    def _failed(self, said: object = "", reason=None):
        return agent_failed(LABEL, HARNESS_ID, PROVIDER, said, model=self.model_id, reason=reason)

    def _follow(self, cid: str, before: int) -> None:
        """Show the turn's steps as the app writes them, and pass on what the person sends
        meanwhile, until the reply with no call that leaves no message waiting."""
        from openprogram.models.providers.failures.errors import ErrorReason
        path = self._transcript(cid)
        shown: set[int] = set()
        started = self.last_sign = time.monotonic()
        while True:
            if self.cancel_event.is_set():
                try:
                    client.cancel(cid)
                except client.AntigravityError:
                    _log.info("Antigravity turn in %s not stopped", cid, exc_info=True)
                self._keep_own(path, before, shown)
                return
            if time.monotonic() - started > TURN_SECONDS:
                raise self._failed("the turn ran too long", ErrorReason.TIMEOUT)
            self._steer(cid)
            if self._show(path, before, shown):
                self._steer(cid)  # sent while the reply was read: still this turn's
                if not self.waiting:
                    return
                self.idle = True
            if self.idle:
                self._send_again(cid)
            if (self.idle or not self.taken) and time.monotonic() - self.last_sign > SENT_SECONDS:
                raise self._failed("the message did not reach the conversation", ErrorReason.TIMEOUT)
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
            # A step under way, this turn's or the one the conversation was at when the
            # message was sent, can hold back a message for as long as it runs.
            if (index > before or index == order[-1]) and _unfinished(steps[index]):
                self.last_sign = time.monotonic()
        for index in order:
            if index <= before or index in shown:
                continue
            step = steps[index]
            if not whole and _unfinished(step):
                break  # being written: read whole once done, and the ones after it then
            shown.add(index)
            self.last_sign = time.monotonic()
            if self._step(index, step):
                return True
        return False

    # -- the person's messages ---------------------------------------------

    def _steered(self) -> "list[steering.Steer]":
        steered = list(steering.taken(self.req, self.execution_context, assistant_msg_id=self.assistant_msg_id,
                                      blocks=self.blocks, on_event=self.on_event))
        self.messages += [steer.message_id for steer in steered]
        self.untold += [steer.message_id for steer in steered]
        return steered

    def _steer(self, cid: str) -> None:
        """Send what the person said since the last look into the running conversation."""
        from openprogram.state.messages.attachment_markers import format_for_outside
        for steer in self._steered():
            pictures = self._pictures(steer.images)
            sent = _Sent(steer.message_id, format_for_outside(steer.text, strip_images=bool(pictures)), pictures)
            self.waiting.append(sent)
            try:
                self._send(cid, sent)
            except client.AntigravityError:
                # The turn goes on without it, and it is sent once more after the reply.
                _log.warning("message not sent into the Antigravity conversation %s", cid, exc_info=True)

    def _send(self, cid: str, sent: "_Sent") -> None:
        client.send(cid, sent.text, sent.pictures)
        self.untold.remove(sent.message_id)
        self.last_sign = time.monotonic()

    def _send_again(self, cid: str) -> None:
        for sent in self.waiting:
            if sent.message_id in self.untold:
                try:
                    self._send(cid, sent)
                except client.AntigravityError as exc:
                    raise self._failed(exc) from exc

    def _is_ours(self, index: int, step: dict) -> bool:
        """Whether the person's message at ``index`` is one this turn sent, kept as its own then."""
        from openprogram.state.store.session.external_import import antigravity
        said = _words(antigravity.request_text(step.get("content")))
        if not self.taken:
            # The turn's own message; what follows it is one sent before the app took it.
            first = _words(self.first)
            said = f"{said} ".partition(f"{first} ")[2].strip() if first else said
        found = [s for s in self.waiting if _words(s.text) == said][:1]
        # The app may put messages that waited together in one.
        found = found or [s for s in self.waiting
                          if s.text.strip() and f" {_words(s.text)} "[:_COMPARED] in f" {said} "]
        if self.taken:
            # A message of pictures alone has no words to know it by.
            found = found or [s for s in self.waiting if not s.text.strip()][:1]
            if not found:
                return False
        self.waiting = [s for s in self.waiting if s not in found]
        got = {s.message_id for s in found}
        self.untold = [] if self.via == AGY else [m for m in self.untold if m not in got]
        self.taken, self.idle = True, False
        turn = antigravity.turn_id(index)
        if turn not in self.own:
            self.own.append(turn)
        return True

    def _opens_turn(self, step: dict) -> bool:
        """Whether ``step`` is a message of the person's (agy names another source for the
        one it was started with)."""
        return step.get("type") == "USER_INPUT" and (
            step.get("source") == "USER_EXPLICIT" or (self.via == AGY and not self.taken))

    def _keep_own(self, path: Path, before: int, shown: set[int]) -> None:
        """Keep the messages a stopped turn sent that the transcript has and it did not show,
        so the app sync does not write them twice."""
        from openprogram.state.store.session.external_import import antigravity
        try:
            order, steps = antigravity._read_steps(path)
        except OSError:
            return
        for index in order:
            if index > before and index not in shown and self._opens_turn(steps[index]):
                self._is_ours(index, steps[index])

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
        """Answer the turn with an ``agy -p``, and what the person sends while one runs with
        another after it; True once the last ended or was stopped."""
        import os
        from openprogram.state.messages.attachment_markers import format_for_outside
        binary = agy.binary_path()
        if binary is None:
            from openprogram.models.providers.failures.errors import ErrorReason, LLMError
            raise LLMError(**not_installed("agy", HARNESS_ID),
                           reason=ErrorReason.INVALID_REQUEST, provider=PROVIDER, model=self.model_id)
        resume = plan.action == "resume" and bool(plan.thread_id)
        self.cwd = self._workdir()
        if resume:
            record = next((r for r in records.values()
                           if isinstance(r, dict) and r.get("thread_id") == plan.thread_id), {})
            imported = (db.get_session(self.req.session_id) or {}).get("imported_from") or {}
            folder = record.get("cwd") or (imported.get("cwd") if isinstance(imported, dict) else None)
            if folder and os.path.isdir(str(folder)) and str(folder) != self.cwd:
                self.cwd = str(folder)
                folder_files.require(PROVIDER, LABEL, self.cwd, resumed=True)
            missed = plan.missed
        else:
            missed = list(self.history) if plan.action == "fork" else plan.missed
        from openprogram.runtime.harnesses.permissions import effective_mode
        plan_mode = effective_mode(self.req) == "plan"
        model, effort = agy.model_and_effort(
            self.model_id,
            agy.models(binary),
            effort=getattr(self.req, "thinking_effort", None),
        )

        def argv_of(text: str) -> list[str]:
            return agy.turn_args(binary, text, conversation_id=str(plan.thread_id) if resume else self.cid,
                                 plan=plan_mode, model=model, effort=effort)

        def fitted(missed: list[dict], text_of: Callable[[Optional[str]], str]) -> str:
            try:
                return handoff.argument_text(missed, text_of, argv_of)
            except launch.CommandLineError as exc:
                from openprogram.models.providers.failures.errors import ErrorReason
                raise self._failed(exc, ErrorReason.INVALID_REQUEST) from exc

        text = fitted(missed, self._text)
        if resume:
            self.cid = str(plan.thread_id)
            self._bind(db, records, self.cid, created=False, plan=plan)
            marked.append((PROVIDER, self.cid))
            handoff.enter_running(marked[-1])
        while True:
            self._agy_round(argv_of(text), binary, text, db, records, plan, marked)
            if self.cancel_event.is_set():
                return True
            self.untold = []
            if self.cid is None:
                return True
            steered = self._steered()
            if not steered:
                return True
            self._close_cards()
            said = "\n\n".join(_without_pictures(format_for_outside(s.text), len(s.images)) for s in steered)
            text = fitted([], lambda _note, said=said: said)
            self.taken = False

    def _agy_round(self, argv: list[str], binary: str, text: str, db, records: dict, plan: "handoff.ThreadPlan",
                   marked: list) -> None:
        """One ``agy -p``, shown until it ended or was stopped."""
        from openprogram.models.providers.failures.errors import ErrorReason, no_sign_in
        brain = agy.home() / "brain"
        resumed = self.cid is not None
        before = _last_step(self._transcript(self.cid)) if resumed else -1
        there = _folders(brain)
        first_block, base = len(self.blocks), dict(self.usage)
        turn_files.ready(self.cwd)
        try:
            run = self.run_ = agy.Run(argv, binary=binary, cwd=self.cwd)
        except agy.AgyError as exc:
            raise self._failed(exc) from exc
        started = time.monotonic()
        shown: set[int] = set()
        while True:
            if self.cancel_event.is_set():
                run.stop()
                if self.cid is not None:
                    self._keep_own(self._transcript(self.cid), before, shown)
                return
            if time.monotonic() - started > TURN_SECONDS:
                raise self._failed("the turn ran too long", ErrorReason.TIMEOUT)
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
            if not self.taken and time.monotonic() - started > FIRST_STEP_SECONDS and no_sign_in(run.tail()):
                run.stop()
                raise self._failed(reason=ErrorReason.AUTHENTICATION)
            time.sleep(POLL_SECONDS)
        code = run.wait()
        if self.cancel_event.is_set():
            return
        envelope = run.envelope()
        cid = str((envelope or {}).get("conversation_id") or "") or None
        if cid and cid != self.cid:
            if self.cid is None:
                self.cid = cid
                self._bind(db, records, cid, created=not resumed, plan=plan)
                marked.append((PROVIDER, cid))
                handoff.enter_running(marked[-1])
            else:
                _log.warning("agy answered in %s, not %s", cid, self.cid)
        if self.cid is not None:
            self._show(self._transcript(self.cid), before, shown, whole=True)
        self._settle(envelope, code, run.tail(), base=base, first_block=first_block)

    def _settle(self, envelope: Optional[dict], code: Optional[int], said: str, *, base: dict,
                first_block: int) -> None:
        """The envelope's reply, usage and denied actions, added to the runs before it (their
        usage ``base``, its own blocks from ``first_block``); a failed run fails the turn."""
        from openprogram.models.providers.failures.errors import ErrorReason, no_sign_in
        if envelope is None:
            if code == agy.TIMEOUT_EXIT:
                raise self._failed("agy stopped the turn at its time limit (--print-timeout)", ErrorReason.TIMEOUT)
            if no_sign_in(said):
                raise self._failed(reason=ErrorReason.AUTHENTICATION)
            last = said.strip().splitlines()[-1] if said.strip() else f"agy ended (exit {code}) without an answer"
            raise self._failed(last)
        from openprogram.runtime.harnesses.usage import antigravity_result

        turns = antigravity_result(self.usage, envelope, base=base)
        for count in ("agent_iteration_count", "provider_request_count"):
            self.usage[count] = max(self.usage[count], base[count] + turns)
        response = str(envelope.get("response") or "").strip()
        denied = agy.denied_lines(envelope.get("denied_actions"))
        status = str(envelope.get("status") or "").upper()
        if status != "SUCCESS":
            message = response or str(envelope.get("error") or "") or said or "the turn failed"
            if code == agy.TIMEOUT_EXIT:
                message = "agy stopped the turn at its time limit (--print-timeout)"
            if denied:
                message += "\n\n" + _denied_note(denied)
            raise self._failed(message.strip().splitlines()[0] if not denied else message.strip(),
                               ErrorReason.TIMEOUT if code == agy.TIMEOUT_EXIT else None)
        from openprogram.state.messages.reply_text import reply_text
        if response and response not in reply_text(self.blocks[first_block:]):
            self._add_text("text", response)
        if denied:
            self._add_text("text", _denied_note(denied))

    def _step(self, index: int, step: dict) -> bool:
        """Show one step; whether the turn ended with it."""
        from openprogram.state.store.session.external_import import antigravity
        kind, source = step.get("type"), step.get("source")
        if self._opens_turn(step):
            ours = self._is_ours(index, step)
            self.theirs = self.via == APP and not ours
            self.interrupted = bool(self.open_cards)
            return not ours  # the person wrote again in the app: this turn is over
        answers = source == "MODEL" and kind == "PLANNER_RESPONSE"
        if self.interrupted and answers:
            # The model went on without the results still missing.
            self._close_cards()
            self.interrupted = False
        # A call made before a message typed in the app still gets its result.
        if not self.taken or (self.theirs and not (self.interrupted and source == "MODEL")):
            return False
        if answers:
            self.usage["agent_iteration_count"] += 1
            self.usage["provider_request_count"] += 1
            from openprogram.runtime.harnesses.usage import antigravity_step

            antigravity_step(self.usage, step)
            if step.get("thinking"):
                self._add_text("thinking", str(step["thinking"]))
            if step.get("content"):
                self._add_text("text", str(step["content"]))
            calls = [c for c in step.get("tool_calls") or [] if isinstance(c, dict)]
            for k, call in enumerate(calls):
                self._start_card(f"{self.cid}:{index}:{k}", str(call.get("name") or "tool"), call.get("args"))
            return not calls and not self.open_cards
        if source == "MODEL":  # a call's result, in the order they were made
            self.left_work = self.left_work or antigravity.is_background_handoff(step)
            if self.open_cards:
                from openprogram.state.store.session.external_import.model import ANTIGRAVITY
                from openprogram.state.store.session.external_import.tool_names import named_call
                call_id, tool = next(iter(self.open_cards.items()))
                _, _, result = named_call(ANTIGRAVITY, str(tool.get("tool")), {}, antigravity._result(step.get("content")))
                self._end_card(call_id, result or "", step.get("status") == "ERROR",
                               "error" if step.get("status") == "ERROR" else "success")
            return False
        if source == "SYSTEM" and kind == "ERROR_MESSAGE":
            raise self._failed(str(step.get("content") or "the turn failed").strip().splitlines()[0])
        return False

    def _remember(self, db, *, seen: bool) -> None:
        # A message the conversation did not get is told with the next turn, like any it missed.
        held = self.messages[self.messages.index(self.untold[0]) - 1] if self.untold else self.messages[-1]
        try:
            update: dict = {"thread_id": self.cid, "own_turns": list(self.own), "via": self.via}
            if self.cwd:
                update["cwd"] = self.cwd
            if seen:
                update.update(seen=held if self.untold else self.assistant_msg_id, at=time.time())
            elif self.own:
                update.update(handoff.held_record(self.history, held, getattr(self.req, "user_text", None)))
            handoff.write_record(db, self.req.session_id, PROVIDER, self.key, update)
            if seen and self.via == APP and self.cid:
                self._reconcile_executed_model(db)
        except Exception:  # noqa: BLE001 - the next turn hands off what it cannot tell
            _log.warning("Antigravity conversation record not kept for %s", self.req.session_id, exc_info=True)

    def _reconcile_executed_model(self, db) -> None:
        """Align the branch's recorded model and effort with what Antigravity App actually ran.

        When the user switches model/effort in Antigravity App before replying from OpenProgram,
        or when a resumed App conversation stays on its App-side model, read the executed step's
        model+effort from the conversation database and update OpenProgram's branch config so the
        UI always stays in sync with Antigravity.
        """
        if not self.cid or self.key.startswith("agent:"):
            return
        from openprogram.state.store.session.branch_config import config_for_branch
        from openprogram.state.store.session.external_import import antigravity_db, bring

        details = antigravity_db.step_model_details(self._home() / "conversations" / f"{self.cid}.db")
        if not details:
            return
        raw_model, raw_label = details[max(details)]
        actual_model, actual_effort = client.parse_model_selection(raw_model, raw_label)
        if not actual_model:
            return
        row = db.get_session(self.req.session_id) or {}
        branch_id = getattr(self.req, "branch_id", None) or row.get("active_branch_id")
        current = config_for_branch(row, branch_id)
        if current.get("harness") != HARNESS_ID and current.get("provider_override") != PROVIDER:
            return
        updates: dict[str, Any] = {}
        if actual_model != current.get("model_override"):
            updates["model_override"] = actual_model
        if actual_effort and actual_effort != current.get("thinking_effort"):
            updates["thinking_effort"] = actual_effort
        elif actual_model.startswith("gemini-pro-orchestrator") and current.get("thinking_effort") is not None:
            updates["thinking_effort"] = None
        if not updates:
            return
        db.update_branch_config(self.req.session_id, branch_id, updates)
        bring.notify_settings_changed(self.req.session_id)


def _thread_key(req: Any, history: list[dict]) -> str:
    """Where the turn's thread is kept: its branch, or for a helper the ``agent`` tool started
    (which runs on its caller's branch) ``agent:<the helper's first message>``, so a helper
    never takes its caller's thread and a message to it later finds its own."""
    return handoff.thread_key(req, history)


def _folders(brain: Path) -> set[str]:
    try:
        return {p.name for p in brain.iterdir() if p.is_dir()}
    except OSError:
        return set()


def _new_conversation(brain: Path, there: set[str], text: str) -> Optional[str]:
    """The conversation a first headless run started: a folder new since it started whose
    first message is the one sent."""
    from openprogram.state.store.session.external_import import antigravity
    want = _words(text)[:_COMPARED]
    for cid in sorted(_folders(brain) - there):
        try:
            order, steps = antigravity._read_steps(brain / cid / antigravity.TRANSCRIPT)
        except OSError:
            continue
        first = next((steps[i] for i in order if steps[i].get("type") == "USER_INPUT"), None)
        if first is None:
            continue
        said = _words(antigravity.request_text(first.get("content")))
        if want and (want in said or (said and said[:_COMPARED] in _words(text))):
            return cid
    return None


def _denied_note(lines: list[str]) -> str:
    listed = "\n".join(f"- {line}" for line in lines)
    return ("Antigravity did not run these: its permissions (`permissions.allow` in agy's settings.json) "
            f"do not allow them, and a headless run cannot ask.\n\n{listed}")


def _starting_model(
    model_id: Optional[str],
    effort: Optional[str] = None,
    *,
    catalog: Optional[list[dict[str, Any]]] = None,
) -> Optional[str]:
    """The concrete ``CreateConversation`` model argument for ``model_id`` and ``effort``.

    Supports concrete catalog models (combining base model + thinking effort such as
    ``gemini-4-neon`` + ``xhigh`` -> ``gemini-4-neon-xhigh``), Orchestrator variants,
    already effort-qualified IDs, legacy tier aliases (``flash``, ``pro``, ``flash_lite``),
    and synced database model names mapped onto a supported tier when not in the catalog;
    ``None`` leaves the App on its default.
    """
    raw = str(model_id or "").strip()
    if not raw or raw.lower() in ("default", "auto"):
        return None
    if raw in client.TIER_ALIASES:
        return raw

    entries = list(catalog) if catalog is not None else (client.discover_models() or list(client.MODELS))

    # Direct match on a variant (e.g. gemini-pro-orchestrator-neon) — variants have fixed effort.
    for entry in entries:
        for variant in entry.get("variants") or []:
            if variant.get("id") == raw:
                return raw

    canonical_base, embedded_effort = client.parse_model_selection(raw)
    matched = next((e for e in entries if e.get("id") == raw), None)
    if matched is None and canonical_base and canonical_base != raw:
        matched = next((e for e in entries if e.get("id") == canonical_base), None)

    if matched is not None:
        efforts = [str(lv) for lv in matched.get("efforts") or [] if lv]
        if not efforts:
            return str(matched["id"])
        chosen = client.nearest_effort(
            effort or embedded_effort,
            efforts,
            default=matched.get("default_effort"),
        )
        return f"{matched['id']}-{chosen}" if chosen else str(matched["id"])

    # Synced conversation model outside the active catalog (e.g. gemini-3.1-flash-lite-preview):
    # map to a tier alias when its tokens match, otherwise let the App use its default.
    named = agy._tokens(raw)
    matches = [alias for alias in client.TIER_ALIASES if agy._tokens(alias) <= named]
    return max(matches, key=lambda i: len(agy._tokens(i))) if matches else None


def _last_step(path: Path) -> int:
    from openprogram.state.store.session.external_import import antigravity
    try:
        order, _ = antigravity._read_steps(path)
    except OSError:
        return -1
    return max(order, default=-1)
