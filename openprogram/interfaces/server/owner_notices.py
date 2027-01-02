"""Whether the owner is told that something happened, and where.

A conversation has a question or an approval waiting, a reply is done, a turn
failed, an Agent has a report, a reminder is due, someone in a chat app asks
to be paired: every such notice comes through :func:`tell`, and nothing else in
the Worker or a client decides about one. It goes to one place, the first of these that has the owner:

1. a window that is not hidden and shows the conversation: nothing is sent
   (a reminder is shown there too);
2. the desktop App, also with every window closed: its main process waits in
   ``POST /api/desktop/notices/next`` for the next notice and answers with what
   it did (:class:`_Desktop`);
3. the browsers and phones that take the notice through Web Push
   (``web_push.py``): when the App is not running, has its notifications off or
   says that nobody is at the computer;
4. the system notification of the Worker itself, when nothing above took it.

The App says ``shown`` (shown, or its window is in front), ``away`` (nobody is
at the computer; only answered when a phone can take the notice) or ``off``.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import Both, chinese_of

_log = logging.getLogger(__name__)

#: How long the desktop App has to say what it did with a notice.
ANSWER_SECONDS = 6.0
#: The App counts as running this long after a request of it ended: it asks again at once.
BETWEEN_SECONDS = 3.0
#: The longest one request of the App waits.
POLL_SECONDS = 15.0
_KEPT_KEYS = 500
_TITLE_CHARS = 120
_BODY_CHARS = 240

#: Turns whose answer goes back to where they were asked: a chat app or another program.
_ANSWERED_ELSEWHERE = frozenset({"acp", "mcp", "a2a"})


@dataclass
class _Asked:
    notice: dict[str, Any]
    answered: threading.Event = field(default_factory=threading.Event)
    answer: str = ""
    sent: bool = False


class _Desktop:
    """The desktop App's main process, which asks for one notice after the other."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._asked: OrderedDict[str, _Asked] = OrderedDict()
        self._waiting: dict[asyncio.Event, asyncio.AbstractEventLoop] = {}
        self._left_at = float("-inf")
        self._closed = False

    def _wake(self) -> None:
        for ready, loop in self._waiting.items():
            try:
                loop.call_soon_threadsafe(ready.set)
            except RuntimeError:  # the loop has ended
                pass

    def ask(self, notice: dict[str, Any]) -> str:
        """What the App did with ``notice``; ``""`` when it does not run or does not say."""
        asked = _Asked({**notice, "id": uuid.uuid4().hex})
        with self._lock:
            if self._closed or not self._waiting and time.monotonic() - self._left_at > BETWEEN_SECONDS:
                return ""
            self._asked[asked.notice["id"]] = asked
            self._wake()
        asked.answered.wait(ANSWER_SECONDS)
        with self._lock:
            # Taken back: the App must not show later what was sent elsewhere.
            self._asked.pop(asked.notice["id"], None)
            return asked.answer

    async def next(self, notice_id: str = "", result: str = "") -> dict[str, Any] | None:
        """The next notice for the App, or ``None`` after ``POLL_SECONDS``; ``result`` is what it did with the last."""
        ready, until = asyncio.Event(), time.monotonic() + POLL_SECONDS
        with self._lock:
            if (last := self._asked.get(notice_id)) is not None:
                last.answer = result
                last.answered.set()
            self._waiting[ready] = asyncio.get_running_loop()
        try:
            while True:
                with self._lock:
                    ready.clear()
                    if self._closed:
                        return None
                    for asked in self._asked.values():
                        if not asked.sent:
                            asked.sent = True
                            return asked.notice
                try:
                    await asyncio.wait_for(ready.wait(), until - time.monotonic())
                except TimeoutError:
                    return None
        finally:
            with self._lock:
                self._waiting.pop(ready, None)
                self._left_at = time.monotonic()

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def connected(self) -> bool:
        with self._lock:
            return not self._closed and (
                bool(self._waiting) or time.monotonic() - self._left_at <= BETWEEN_SECONDS
            )

    def close(self) -> None:
        """The Worker stops: the waiting request ends at once."""
        with self._lock:
            self._closed = True
            self._wake()

    def reopen(self) -> None:
        with self._lock:
            self._closed = False


desktop = _Desktop()
_told: OrderedDict[str, None] = OrderedDict()
_told_lock = threading.Lock()


# ── the App's switch, which holds for the Worker's own notification too ──


def _off_mark() -> Path:
    from openprogram.state.paths import get_state_dir

    return get_state_dir() / "desktop-notifications-off"


def desktop_switch(on: bool) -> None:
    """Keep whether notifications are on in the App, for when it does not run."""
    mark = _off_mark()
    if on:
        mark.unlink(missing_ok=True)
    elif not mark.exists():
        mark.touch()


# ── what is told ─────────────────────────────────────────────────────


def tell(
    kind: str,
    key: str,
    body: str,
    *,
    title: str = "",
    session_id: str = "",
    urgent: bool = False,
    allow_script_fallback: bool = True,
    allow_phones: bool = True,
) -> None:
    """Tell the owner once per ``key``, in the background.

    ``kind`` is ``attention``, ``replies``, ``failures``, ``report``, ``reminder`` or ``pairing``. ``title`` is
    the conversation's when left out. ``body`` may be a :class:`Both`. ``urgent``: also while they are looking.
    When ``allow_script_fallback`` is false, macOS delivery never falls back to ``osascript`` / Script Editor.
    When ``allow_phones`` is false, delivery stays on this computer instead of diverting to Web Push.
    """
    if allow_script_fallback and allow_phones:
        _start(key, lambda: _deliver(kind, key, title, body, session_id, urgent))
    else:
        _start(
            key,
            lambda: _deliver(
                kind,
                key,
                title,
                body,
                session_id,
                urgent,
                allow_script_fallback=allow_script_fallback,
                allow_phones=allow_phones,
            ),
        )


def _start(key: str, work: Any) -> None:
    with _told_lock:
        if key in _told:
            return
        _told[key] = None
        while len(_told) > _KEPT_KEYS:
            _told.popitem(last=False)

    def run() -> None:
        try:
            work()
        except Exception:  # noqa: BLE001 - the conversation itself shows what happened
            _log.warning("could not tell the owner of %s", key.partition(":")[0], exc_info=True)

    threading.Thread(target=run, name="owner-notice", daemon=True).start()


def on_event(event: Any) -> None:
    """Bus subscriber: the questions and the turns of every conversation."""
    if event.type == "question.asked":
        asked = event.payload
        prompt = str(asked.get("prompt") or asked.get("tool") or "").strip()
        body = Both(f"Needs your input: {prompt}", f"需要你的回复：{asked.get('prompt_zh') or prompt}") if prompt \
            else Both("Needs your input", "需要你的回复")
        tell("attention", f"question:{asked.get('id')}", body,
             session_id=str(asked.get("asked_in_session") or asked.get("session_id") or ""))
        return
    frame = event.payload.get("frame")
    if not isinstance(frame, dict) or frame.get("type") != "execution.updated":
        return
    execution = frame.get("execution") or {}
    session_id, status = str(execution.get("session_id") or ""), execution.get("status")
    if not session_id:
        return
    key = f"execution:{execution.get('execution_id')}:{execution.get('status_version')}"
    if status == "paused" and execution.get("reason_code") == "system_access_required":
        tell("attention", key, Both("Waiting for system access", "等待系统权限"), session_id=session_id)
    elif status in ("completed", "failed") and not execution.get("parent_execution_id"):
        kind, body = ("replies", Both("Finished", "已完成")) if status == "completed" \
            else ("failures", Both("Stopped with an error", "出错停止"))
        execution_id = str(execution.get("execution_id"))
        _start(key, lambda: _owner_waits_for(execution_id, kind) and _deliver(kind, key, "", body, session_id, False))


def _owner_waits_for(execution_id: str, kind: str) -> bool:
    """Whether the owner is told that this turn ended. Not of a Job, not of a check-in of an always-on Agent or
    a scheduled task's run, which report what is worth it, and not of a turn whose answer goes back to a chat
    app, a command or another program."""
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.branch_holder import stored_request
    from openprogram.runtime.execution.projections.foreground import CHANNEL_SOURCES

    store = default_store()
    if store.get_agent_turn_input(execution_id) is None:
        return False
    request = stored_request(store, execution_id)
    if request.get("background") or request.get("scheduled_task") or request.get("quiet_finish") and kind == "replies":
        return False
    return (request.get("source") not in CHANNEL_SOURCES | _ANSWERED_ELSEWHERE
            and request.get("interaction") != "non-interactive")


# ── where it goes ────────────────────────────────────────────────────


def _on_screen(session_id: str) -> bool:
    """Whether a window that is not hidden shows the conversation, also beside the one it is on."""
    from openprogram.interfaces.server import server
    from openprogram.runtime import interface_link

    if not session_id:
        return False
    if interface_link.session_on_screen(session_id):
        return True
    with server._ws_lock:
        connections = list(server._ws_connections)
    return any(getattr(ws, "_window_hidden", None) is False and session_id in (getattr(ws, "text_sessions", None) or ())
               for ws in connections)


def _conversation_title(session_id: str) -> str:
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.messages.attachment_markers import strip_markers

    row = default_db().get_session(session_id) if session_id else None
    return strip_markers(str((row or {}).get("title") or "")).strip()


def _covered(text: str) -> str:
    """``text`` without what the windows cover while personal information is hidden."""
    from openprogram.interfaces.server.routes.settings.interface_view import personal_names
    from openprogram.state.settings import setting_value

    if not setting_value("interface.hide_personal"):
        return text
    # A name of letters stands alone: "Will" is not in "Willow".
    names = "|".join(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])" if name.isascii() else re.escape(name)
                     for name in personal_names())
    pattern = r"[\w.%+*…-]+@[\w*…-]+(?:\.[\w*…-]+)+|(?<=/Users/)[^/\s]+|(?<=/home/)[^/\s]+|(?<=\\Users\\)[^\\\s]+"
    return re.sub(f"{pattern}|{names}" if names else pattern, "•••", text, flags=re.IGNORECASE)


def _shown(text: str, limit: int) -> dict[str, str]:
    """``text`` as a notification has it, in both languages."""
    def one(words: str) -> str:
        words = " ".join(_covered(words).split())
        return words if len(words) <= limit else words[:limit - 1] + "…"

    return {"en": one(str(text)), "zh": one(chinese_of(text) or str(text))}


def _deliver(
    kind: str,
    key: str,
    title: str,
    body: str,
    session_id: str,
    urgent: bool,
    *,
    allow_script_fallback: bool = True,
    allow_phones: bool = True,
) -> None:
    from openprogram.interfaces.server import web_push

    if not urgent and _on_screen(session_id):
        return
    title = title or _conversation_title(session_id) or "OpenProgram"
    titles, bodies = _shown(title, _TITLE_CHARS), _shown(body, _BODY_CHARS)
    phones = allow_phones and web_push.takes(kind)
    notice = {"title": titles, "body": bodies, "session_id": session_id, "urgent": urgent}
    answer = desktop.ask({**notice, "phones": phones})
    if answer == "shown" or phones and web_push.send(
            kind, session_id=session_id or None, tag=None if session_id else key):
        return
    if answer == "away":  # No phone took it: it stands on the computer for when they are back.
        answer = desktop.ask({**notice, "phones": False})
    if not answer and not _off_mark().exists():
        from openprogram.state.user import language

        reader = language.of_user()
        if allow_script_fallback:
            _system_notify(titles[reader], bodies[reader], session_id)
        else:
            _system_notify(titles[reader], bodies[reader], session_id, allow_script_fallback=False)


def _system_notify(
    title: str,
    body: str,
    session_id: str,
    *,
    allow_script_fallback: bool = True,
) -> None:
    """The Worker's own notification; none from a Worker that an update or a test starts beside the owner's."""
    if os.environ.get("OPENPROGRAM_TRIAL") == "1" or os.environ.get("PYTEST_CURRENT_TEST"):
        return
    from openprogram.runtime.scheduler import reminders

    if allow_script_fallback:
        reminders.system_notify(title, body, session_id)
    else:
        reminders.system_notify(title, body, session_id, allow_script_fallback=False)


__all__ = ["desktop", "desktop_switch", "on_event", "tell"]
