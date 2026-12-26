"""The work a user asks for in Live Control: one ordinary Agent turn in their conversation does it.

A job starts that turn, takes corrections to it, stops it, and tells its answer
as soon as it ends. The turn is an ordinary one, without instructions of its
own. Each job has a thread of its own, on which all of this happens, so no
caller waits and a job goes on when the session that asked for it is gone.
"""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import json
import logging
import threading
import time
from typing import Any, Literal, Protocol
import uuid

from openprogram.host._platform import language
from openprogram.runtime.permissions.identity import LIVE_CONTROL as HANDOFF_AUTOMATION

from .frames import Frame
from .recall import recent_talk

_log = logging.getLogger(__name__)

SCREEN_TOOL = "computer_use"
# How long a job waits for another turn of its conversation to end.
WAIT_SECONDS = 600.0
_DETAIL_CHARS = 60
# How long a step waits for the user to finish speaking.
HOLD_S = 6.0
# How long the end of a job waits for the session that takes the place of its own.
ADOPTION_S = 10.0
_TEXT_CHARS = 300
# How many models a request is tried with.
MODELS = 3
NOT_SENT = "Not sent: the user has just added something. Read it first; it comes right after this result."
STOPPED = "Not sent: the user has stopped this work."

# ``done``: the Agent gave its answer; ``asking``: it ended with a question.
Status = Literal["queued", "running", "done", "asking", "failed", "stopped"]
_UNFINISHED = ("queued", "running")


class Listener(Protocol):
    """The live session a job tells of itself, on whatever thread it happens."""

    id: str

    def look(self) -> Frame | None: ...
    def newest(self) -> Frame | None: ...
    def job_changed(self, job: Job) -> None: ...
    def job_said(self, job: Job, text: str) -> None: ...
    def job_ended(self, job: Job) -> None: ...


@dataclass
class Job:
    id: str
    live_id: str
    conversation: str
    text: str
    reply_id: str = ""
    status: Status = "queued"
    doing: str = ""
    result: str = ""
    operates: bool = False
    execution_id: str = ""
    _live: Any = field(default=None, repr=False)
    # The user's words that no turn has yet: said while one runs, and those the next one is to begin with.
    _words: list[str] = field(default_factory=list, repr=False)
    _first: str = field(default="", repr=False)
    # Another session took the job over, and may not be ready to take pictures yet.
    _moved: bool = field(default=False, repr=False)
    _stopping: bool = field(default=False, repr=False)
    # The session was closed while nothing on the screen was operated.
    _unwatched: bool = field(default=False, repr=False)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)
    # Something above has changed: the job's thread looks again.
    _wake: threading.Event = field(default_factory=threading.Event, repr=False)
    # What the running turn was given besides its text: the id of the command and the words.
    _sent: list[tuple[str, str]] = field(default_factory=list, repr=False)
    # Words that it does not take get a turn of their own, and it goes on as planned.
    _steerable: bool = field(default=True, repr=False)
    # Set while steps may go; clear while the user speaks.
    _go: threading.Event = field(default_factory=threading.Event, repr=False)
    # The user has added something: a step planned before the Agent read it is not sent.
    _turned: bool = field(default=False, repr=False)
    # When it was asked for.
    _begun: float = field(default_factory=time.monotonic, repr=False)
    # The model that does the work now, and its name where another one is picked for the conversation.
    model: str = ""
    stand_in: str = ""

    def __post_init__(self) -> None:
        self._go.set()

    def steer(self, text: str) -> bool:
        """Correct or add to the work. The running turn takes it, or one more turn does; False when the job is over."""
        with self._lock:
            if self.status not in _UNFINISHED or self._stopping:
                return False
            self._words.append(text)
        self._wake.set()
        return True

    def stop(self) -> None:
        self._stopping = True
        self._go.set()
        self._wake.set()

    def hold(self) -> None:
        """The user begins to speak: no new step on the screen until their words are known."""
        self._go.clear()

    def release(self, steered: bool) -> None:
        """Go on. ``steered``: the words were for the work (given to ``steer`` first), so what was planned is void."""
        self._turned = self._turned or steered
        self._go.set()

    def _may_step(self) -> str | None:
        """Asked by each step before it is sent, on its own thread: None to go on, or what the Agent is told instead."""
        waited = not self._go.is_set()
        if waited and not self._go.wait(HOLD_S):
            # Nobody said how it ended, and one wait is enough for that.
            self._go.set()
        if self._stopping:
            return STOPPED
        if self._turned and self._steerable and (waited or self._unread()):
            return NOT_SENT
        self._turned = False
        return None

    def _unread(self) -> bool:
        """Whether the user said something that the running turn has not read yet."""
        with self._lock:
            waiting, sent = bool(self._words), [command_id for command_id, _ in self._sent]
        return waiting or not all(map(_taken, sent))

    def to_dict(self) -> dict[str, Any]:
        """``text``: the Agent's last words or the reason, where the status alone does not say enough."""
        text = " ".join(self.result.split()) if self.status in ("asking", "failed") else ""
        if len(text) > _TEXT_CHARS:
            # A question stands at the end, a reason at the beginning.
            text = f"{text[:_TEXT_CHARS - 1]}…" if self.status == "failed" else f"…{text[1 - _TEXT_CHARS:]}"
        return {"id": self.id, "status": self.status, "doing": self.doing, "text": text,
                "conversation": self.conversation, "stand_in": self.stand_in}


# ── the turn ─────────────────────────────────────────────────────────


def _model(conversation: str, tried: tuple[str, ...] = ()) -> str:
    from .service import work_model

    return work_model(conversation, tried)


def _name(model: str) -> str:
    from .service import model_name

    return model_name(model)


def _use(job: Job, model: str) -> str:
    from .service import stand_in

    job.model, job.stand_in = model, stand_in(model, job.conversation) if model else ""
    return model


def _rules(conversation: str) -> Any:
    """What the conversation allows and denies, with the screen allowed, for nobody can answer for it, and no window
    of a password manager: a misheard sentence must not open one."""
    from openprogram.programs.tools.computer_use.computer_use.desktop.cross_platform.protected_bundles import (
        OWN_PREFIX, SENSITIVE_BUNDLES, WINDOWS_PASSWORD_PROGRAMS,
    )
    from openprogram.runtime.conversation.session_settings.session_config import conversation_permission

    rules = conversation_permission(conversation)["permission_rules"]
    rules.allow.append(SCREEN_TOOL)
    # The programs have these names on a Mac too, some with a version after it.
    rules.deny += [f"{SCREEN_TOOL}(window {name})" for name in sorted(
        {bundle for bundle in SENSITIVE_BUNDLES if not bundle.startswith(OWN_PREFIX)}
        | {f"{program}*" for program in WINDOWS_PASSWORD_PROGRAMS})]
    return rules


def _start_turn(job: Job, text: str, note: str, pictures: list[bytes], model: str, *, msg_id: str, source: str,
                on_event: Callable[[dict], None], on_done: Callable[[Any], None]) -> str | None:
    """Start the turn once the conversation is free; its execution id, or None when it was not or the job was stopped."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.turn_admission.owner_turn import start_owner_turn_when_free
    from openprogram.runtime.permissions.authority import local_owner_authority

    return start_owner_turn_when_free(
        job.conversation, str((default_db().get_session(job.conversation) or {}).get("agent_id") or "main"), text,
        wait_s=WAIT_SECONDS, give_up_when=lambda: job._stopping, name=f"live-control-job-{job.id}", msg_id=msg_id,
        automation=HANDOFF_AUTOMATION, source=source, on_event=on_event, on_done=on_done, notify_on_pause=True,
        attachments=[{"type": "image", "media_type": "image/jpeg", "data": base64.b64encode(picture).decode("ascii")} for picture in pictures] or None,
        application_note=note or None, model_override=model, thinking_effort="low",
        # The talk is short and wants an answer in seconds: the long conversation around it is not sent. ``note`` has
        # what was said last.
        history_override=[],
        # The user watches it work. A model without a faster tier ignores this.
        service_tier="priority",
        # Nobody can answer a card: what would show one is refused at once, with a reason the Agent reads.
        authority={**local_owner_authority(), "interaction": "non-interactive"},
        # The conversation's rules stay, what it denies too. Its mode does not: "ask" could only refuse, and a
        # misheard sentence is no reason to run everything.
        permission_mode="auto", permission_rules=_rules(job.conversation))


def _state(execution_id: str) -> str:
    from openprogram.runtime.execution import default_store

    execution = default_store().get_execution(execution_id)
    return execution.status.value if execution is not None else ""


def _steer(execution_id: str, command_id: str, text: str) -> str:
    """Give ``text`` to the running turn; empty when it was accepted, else the code of the refusal."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.control.submission import submit_execution_control
    from openprogram.runtime.permissions.authority import local_owner_authority

    code = "not_found"
    for _ in range(5):
        if (execution := default_store().get_execution(execution_id)) is None:
            return "not_found"
        command, _execution = asyncio.run(submit_execution_control(
            {"type": "execution.command", "action": "execution.steer", "command_id": command_id,
             "execution_id": execution_id, "expected_version": execution.status_version, "payload": {"message": text}},
            "steer", actor=local_owner_authority(), surface=HANDOFF_AUTOMATION))
        code = str(command.get("rejection_code") or "") if isinstance(command, dict) else ""
        # The turn moved on between the reading and the command.
        if code != "stale_version":
            break
    return code


def _taken(command_id: str) -> bool:
    from openprogram.runtime.conversation.peer_agents.steer import taken

    return taken(command_id)


def _message_id(conversation: str, command_id: str) -> str:
    """The message the turn stores for a correction that it took (``loop_runner``)."""
    return hashlib.sha256(f"{conversation}:{command_id}".encode()).hexdigest()[:24]


def _cancel(job: Job) -> None:
    from openprogram.runtime.execution.run_control.cancellation import mark_cancelled

    mark_cancelled(job.conversation, execution_id=job.execution_id)


def _hold_steps(conversation: str, wait: Callable[[], str | None] | None) -> None:
    from openprogram.programs.tools.computer_use.computer_use.routing.dispatch import set_hold

    set_hold(conversation, wait)


def _write(name: str, *args: Any) -> None:
    """Call the history's ``name``. The work does not depend on it."""
    try:
        from . import history

        getattr(history, name)(*args)
    except Exception:
        _log.warning("live control: %s of a job was not written", name, exc_info=True)


def _asks(words: str) -> bool:
    """Whether the Agent ended with a question."""
    return words.rstrip(" \n*_`\"'”’」』)）").endswith(("?", "？", "؟"))


def _step_of(tool: str, args: dict[str, Any]) -> str:
    """A tool call in short raw words; of several steps the first."""
    from openprogram.runtime.permissions import refusal

    if tool != SCREEN_TOOL:
        return refusal.describe(tool, args)
    step = next((step for step in args.get("actions") or [args] if isinstance(step, dict) and step.get("action")), None)
    if args.get("code") or step is None:
        return tool
    given = {**step, **(step["args"] if isinstance(step.get("args"), dict) else {})}
    detail = next((" ".join(str(given[key]).split()) for key in ("text", "value", "url", "key", "app") if given.get(key)), "")
    return f'{step["action"]} "{detail[:_DETAIL_CHARS]}"' if detail else str(step["action"])


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    def submit(self, *, text: str, note: str, live: Listener, conversation: str,) -> Job:
        """Start the work on ``text``, the user's own words, with ``note``, what the voice made of them."""
        job = Job(id=uuid.uuid4().hex[:12], live_id=live.id, conversation=conversation, text=text, _live=live, _first=text)
        with self._lock:
            self._jobs[job.id] = job
        threading.Thread(target=self._run, args=(job, note, live.newest()), name=f"live-control-job-{job.id}", daemon=True).start()
        return job

    def running(self, live_id: str) -> Job | None:
        with self._lock:
            return next((job for job in reversed(self._jobs.values()) if job.live_id == live_id), None)

    def adopt(self, old_live_id: str, new_live_id: str) -> None:
        """The session goes on as another one (its microphone was switched) and the work with it."""
        with self._lock:
            for job in self._jobs.values():
                if job.live_id == old_live_id:
                    job.live_id, job._unwatched, job._moved = new_live_id, False, True

    def session_ended(self, live_id: str) -> None:
        """It is closed or paused: nothing works on the screen now, and work on files and commands goes on in the chat."""
        with self._lock:
            jobs = [job for job in self._jobs.values() if job.live_id == live_id]
        for job in jobs:
            job._unwatched = True
            if job.operates:
                job.stop()

    def session_returned(self, live_id: str) -> None:
        """A pause of the session is over, and the work may turn to the screen again."""
        with self._lock:
            for job in self._jobs.values():
                if job.live_id == live_id:
                    job._unwatched = False

    # ── the job's own thread ─────────────────────────────────────────

    def _run(self, job: Job, note: str, picture: Frame | None) -> None:
        with language.speaking(language.of_text(job.text)):
            try:
                self._work(job, note, picture)
            except Exception as exc:
                _log.warning("live control job %s failed", job.id, exc_info=True)
                if job.execution_id:
                    _cancel(job)
                job.result = str(exc)
                self._end(job, "failed")

    def _work(self, job: Job, note: str, picture: Frame | None) -> None:
        model = _use(job, _model(job.conversation))
        tried = (model,)
        if not model:
            job.result = language.tr(
                "No model that reads pictures can be used now. Connect one, or sign in again, in Settings > Model services.",
                "现在没有能用的看图模型。请到“设置 > 模型服务”连接一个，或者重新登录。")
            self._end(job, "failed")
            return
        text, source = job.text, "web"
        while True:
            # Read again for each turn: none sees the one before it.
            told = "\n\n".join(filter(None, (note, recent_talk(job.conversation))))
            status = self._turn(job, text, told, [picture.jpeg] if picture is not None else [], model, source)
            if (status == "failed" and job.execution_id and len(tried) < MODELS
                    and (other := _model(job.conversation, tried))):
                # The model could not be reached, its sign-in or its quota was over: the next one does the work. The user
                # did not say this one: the chat does not draw it and memory does not quote it.
                _log.warning("live control job %s: %s failed (%s), %s goes on", job.id, model, job.result[:200], other)
                model = _use(job, other)
                tried = (*tried, other)
                text, source = job.text, "live_control_followup"
            elif words := self._end(job, status):
                text, source = "\n".join(words), "web"
                job._first = text
            else:
                return
            picture = self._look(job)

    def _turn(self, job: Job, text: str, note: str, pictures: list[bytes], model: str, source: str) -> Status:
        """One turn, from its start to its end."""
        msg_id = f"lc_{uuid.uuid4().hex[:16]}"
        job.reply_id, job.execution_id = f"{msg_id}_reply", ""
        ended: list[Any] = []
        said: list[str] = []
        with job._lock:
            job._sent, job._steerable, job._turned = [], True, bool(job._words)

        def on_event(frame: dict) -> None:
            data = frame.get("data") or {}
            event = data.get("event") if data.get("type") == "stream_event" else None
            if isinstance(event, dict):
                self._heard(job, event, said)
            if job._words:
                job._wake.set()

        def on_done(result: Any) -> None:
            ended.append(result)
            job._wake.set()

        execution_id = _start_turn(job, text, note, pictures, model, msg_id=msg_id, source=source,
                                   on_event=on_event, on_done=on_done)
        if execution_id is None:
            if job._stopping:
                return "stopped"
            job.result = language.tr("The conversation was busy with other work.", "对话一直在忙别的事。")
            return "failed"
        job.execution_id, job._first = execution_id, ""
        _write("mark_spoken", job.conversation, msg_id, job.live_id)
        # Not before: until now another turn may have worked in this conversation.
        _hold_steps(job.conversation, job._may_step)
        try:
            self._change(job, status="running")
            while not ended:
                if job._stopping:
                    _cancel(job)
                    return "stopped"
                self._steer_turn(job)
                job._wake.wait()
                job._wake.clear()
        finally:
            _hold_steps(job.conversation, None)
            with job._lock:
                sent, job._sent = [(command_id, words, _taken(command_id)) for command_id, words in job._sent], []
                job._words[:0] = [words for _, words, taken in sent if not taken]
            for stored in (*(_message_id(job.conversation, command_id) for command_id, _, taken in sent if taken), job.reply_id):
                _write("mark_spoken", job.conversation, stored, job.live_id)
        return self._ending(job, ended[0])

    @staticmethod
    def _steer_turn(job: Job) -> None:
        while job._words and job._steerable:
            command_id = f"live_{uuid.uuid4().hex[:16]}"
            code = _steer(job.execution_id, command_id, job._words[0])
            if code == "invalid_state":
                return  # It has not begun, and is asked again with its next frame, or it has just ended.
            if code:
                job._steerable = False
                return
            with job._lock:
                job._sent.append((command_id, job._words.pop(0)))

    def _heard(self, job: Job, event: dict[str, Any], said: list[str]) -> None:
        if event.get("type") == "text":
            said.append(str(event.get("text") or ""))
        if event.get("type") != "tool_use":
            return
        text = "".join(said).strip()
        said.clear()
        if text:
            self._tell(job, "job_said", text)
        try:
            args = json.loads(event.get("input") or "{}")
        except ValueError:
            args = {}
        tool = str(event.get("tool") or "")
        step = _step_of(tool, args if isinstance(args, dict) else {})
        if tool == SCREEN_TOOL:
            if not job.operates:
                _log.info("live control job %s: first %s step (%s) %.1f s after it was asked for", job.id, tool,
                          step.partition(" ")[0], time.monotonic() - job._begun)
            job.operates = True
            if job._unwatched:
                job.stop()
        self._change(job, doing=step)

    def _ending(self, job: Job, result: Any) -> Status:
        """How the turn ended. ``None``: it never ran."""
        state = _state(job.execution_id)
        if job._stopping:
            return "stopped"
        if getattr(result, "failed", False) or state in ("failed", "interrupted", "reconciliation_required"):
            job.result = f"{_name(job.model)}: " + str(
                getattr(result, "error", "") or language.tr("the work broke off.", "工作中断了。"))
            return "failed"
        if result is None or state != "completed":
            return "stopped"  # In the chat, or saved there by a pause: it goes on from there.
        job.result = str(result.last_round_text or result.final_text or "").strip()
        return "asking" if _asks(job.result) else "done"

    def _end(self, job: Job, status: Status) -> list[str]:
        """End the job, or give back what the user said too late for its last turn and still wants done."""
        self._adopted(job)
        with job._lock:
            words, job._words = job._words, []
            if words and status not in ("failed", "stopped") and not job._stopping:
                return words
            job.status, job.doing = status, ""
        with self._lock:
            self._jobs.pop(job.id, None)
        # No turn has these, and the conversation is the only record.
        if unread := "\n".join(part for part in (job._first, *words) if part):
            _write("write_exchange", job.conversation, [
                {"role": "user", "text": unread, "item": job.id},
                {"role": "assistant", "item": job.id,
                 "text": job.result or language.tr("Stopped before this was done.", "还没做就停下了。")}], job.live_id)
        _log.info("live control job %s ended: %s", job.id, status)
        self._tell(job, "job_ended")
        return []

    # ── what the session is told ─────────────────────────────────────

    def _change(self, job: Job, **values: Any) -> None:
        with job._lock:
            if job.status not in _UNFINISHED or all(getattr(job, name) == value for name, value in values.items()):
                return
            for name, value in values.items():
                setattr(job, name, value)
        self._tell(job, "job_changed")

    def _tell(self, job: Job, name: str, *args: Any) -> None:
        if name == "job_said" and job.status not in _UNFINISHED:
            return
        try:
            getattr(self._live(job), name)(job, *args)
        except Exception:
            _log.warning("live control: a session was not told of job %s", job.id, exc_info=True)

    @staticmethod
    def _live(job: Job) -> Listener:
        """The session the job belongs to now; the one before it while that one is not there yet."""
        if job._live.id != job.live_id:
            from .session import get

            job._live = get(job.live_id) or job._live
        return job._live

    def _adopted(self, job: Job) -> None:
        """Wait while the job's session is closed for another one to take its place, which has not taken the job yet."""
        until = time.monotonic() + ADOPTION_S
        while (getattr(getattr(self._live(job), "killswitch", None), "reason", "") == "replaced"
               and time.monotonic() < until):
            time.sleep(0.05)

    def _look(self, job: Job) -> Frame | None:
        self._adopted(job)
        until = time.monotonic() + ADOPTION_S
        while True:
            try:
                frame = self._live(job).look()
            except Exception:
                _log.warning("live control: no picture for job %s", job.id, exc_info=True)
                frame = None
            # A session that has just begun takes pictures a moment later.
            if frame is not None or not job._moved or job._stopping or time.monotonic() >= until:
                job._moved = False
                return frame
            time.sleep(0.2)


_manager = JobManager()


def manager() -> JobManager:
    return _manager
