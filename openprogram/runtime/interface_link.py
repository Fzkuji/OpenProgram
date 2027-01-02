"""The link between the core and the interface that shows live sessions.

Core code tells the open clients that something changed — a goal, a todo
list, a title, a branch, a native window, a streamed execution frame, the
context ring — without knowing which interface shows them. It also reads the
interface's in-memory state of an open session and finds the documentation
pages the interface ships. The Server
registers its implementation with :func:`register` when it loads; every core
call goes through the functions below.

With no interface registered (a CLI process, a test without the Server) the
notices go nowhere and :func:`live_session` reports no in-memory session,
which is what the Server does while no client is connected.

Frames sent here go straight to the clients. :func:`openprogram.runtime.events.emit_ws_frame`
is the bus route for producers that also want the frame in the event log;
these notices are high-volume or carry captures, so they skip the log.
"""
from __future__ import annotations

from typing import Any, Protocol


class InterfaceLink(Protocol):
    """The operations an interface implements for the core."""

    def record_turn_performance(self, kind: str, **fields: Any) -> None:
        """Queue one content-free timing sample in this Worker's local log."""

    def broadcast(self, frame: dict) -> None:
        """Send one ``{"type", "data"}`` frame to every connected client."""

    def broadcast_chat_response(self, session_id: str, msg_id: str, response: dict) -> None:
        """Send one ``chat_response`` envelope of a session to every client."""

    def refresh_context_stats(self, session_id: str, msg_id: str = "") -> None:
        """Re-estimate and send the context ring after the graph moved."""

    def context_used(self, session_id: str, branch_id: str, usage: dict, **report: Any) -> None:
        """Keep what a turn on ``branch_id`` reports of its requests' size."""

    def branches_changed(self, session_id: str) -> None:
        """Send the session's current branch list to every client."""

    def live_session(self, session_id: str) -> dict | None:
        """The interface's in-memory state of an open session, if any."""

    def session_on_screen(self, session_id: str) -> bool:
        """Whether a connected client shows the session in a window that is not hidden."""

    def tell_owner(self, kind: str, key: str, body: str, *, title: str, session_id: str, urgent: bool) -> None:
        """Tell the owner of a report, a reminder or a pairing request, once per key, where they are."""

    def document_file(self, page: str) -> str:
        """The installed file of one product documentation page, or ``""``."""

    def auto_unarchive_session(self, session_id: str) -> bool:
        """Restore an archived session because new activity arrived on it."""

    def run_state_changed(self, session_id: str) -> None:
        """Send the session's current run state to every client."""

    def start_waiting_messages(self) -> float | None:
        """Start the messages of a person whose branch is free; when to look again, ``None`` when none waits."""


_link: InterfaceLink | Any | None = None


def register(link: InterfaceLink | Any) -> None:
    """Make ``link`` the interface link of this process (the last one wins)."""
    global _link
    _link = link


def unregister(link: InterfaceLink | Any | None = None) -> None:
    """Drop the registered link, or only ``link`` when it is the current one."""
    global _link
    if link is None or _link is link:
        _link = None


def current() -> InterfaceLink | Any | None:
    return _link


def broadcast(frame: dict) -> None:
    """Send one frame to every connected client."""
    if _link is not None:
        _link.broadcast(frame)


def broadcast_chat_response(session_id: str, msg_id: str, response: dict) -> None:
    """Send one ``chat_response`` envelope; the interface may drop it after a stop."""
    if _link is not None:
        _link.broadcast_chat_response(session_id, msg_id, response)


def refresh_context_stats(session_id: str, msg_id: str = "") -> None:
    if _link is not None:
        _link.refresh_context_stats(session_id, msg_id)


def context_used(session_id: str, branch_id: str, usage: dict, *, msg_id: str = "", model: str | None = None,
                 context_window: int | None = None, ended: bool = False) -> None:
    """A turn that writes on ``branch_id`` measured a request (``usage``), answered by
    ``model`` in its ``context_window``. ``ended``: the usage of the whole turn, at its end."""
    if _link is not None:
        _link.context_used(session_id, branch_id, usage, msg_id=msg_id, model=model,
                           context_window=context_window, ended=ended)


def branches_changed(session_id: str) -> None:
    if _link is not None:
        _link.branches_changed(session_id)


def live_session(session_id: str) -> dict | None:
    return _link.live_session(session_id) if _link is not None else None


def session_on_screen(session_id: str) -> bool:
    """Whether a client shows the session now; a finished turn there is not unread."""
    return bool(_link.session_on_screen(session_id)) if _link is not None else False


def tell_owner(kind: str, key: str, body: str, *, title: str, session_id: str = "", urgent: bool = False) -> None:
    """Tell the owner where they are, once per ``key``; ``urgent`` also while they are looking.

    ``kind`` is ``report``, ``reminder``, ``attention`` or ``pairing``; the title and the body may be a ``Both``."""
    if _link is not None:
        _link.tell_owner(kind, key, body, title=title, session_id=session_id, urgent=urgent)


def document_file(page: str) -> str:
    """The installed file of a product documentation page (``capabilities/workflows/authoring``)."""
    return _link.document_file(page) if _link is not None else ""


def auto_unarchive_session(session_id: str) -> bool:
    """Restore an archived session when new activity arrives on it.

    With no interface registered nothing is restored and this reports False.
    """
    return bool(_link.auto_unarchive_session(session_id)) if _link is not None else False


def run_state_changed(session_id: str) -> None:
    """Send the session's current run state to every client.

    For a change no turn's own frame tells them: a restart decided whether an
    interrupted turn goes on."""
    if _link is not None:
        _link.run_state_changed(session_id)


def start_waiting_messages() -> float | None:
    """Start the messages of a person whose branch is free.

    The interface that took them starts them. When to look again without a
    signal: a time, infinity while they wait for something that is announced,
    ``None`` when none waits."""
    return _link.start_waiting_messages() if _link is not None else None
