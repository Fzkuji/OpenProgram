"""The ``chat`` action's last phase: hand the admitted turn to its run.

A failure here ends the turn and gives back what the earlier phases took: the
surface bindings and the branch.
"""
from __future__ import annotations

import logging
import asyncio
from dataclasses import dataclass
from typing import Any, Callable

_log = logging.getLogger(__name__)


@dataclass
class _AdmittedTurn:
    """An admitted turn: what launch and every unwinding path need."""
    session_id: str
    msg_id: str
    conv: dict
    adapter: Any
    admission: Any
    surface_context: Any
    release_surface_bindings: Callable[[Any], None]
    execution_id: Any
    # The branch the turn has, taken before it was admitted.
    claim: Any
    # A turn on a recorded branch that is not selected.
    side_branch_id: Any = None
    branch_from: Any = None
    # The branch the turn was admitted on, selected then or not. It runs and
    # writes there whatever the person selects meanwhile.
    branch_id: Any = None
    # For whom the turn runs; the other models of a comparison run for the same.
    authority: Any = None


def _auto_unarchive_on_turn(_s, session_id: str) -> None:
    """Restore an archived session to the active list when a new turn launches."""
    from openprogram.interfaces.server.websocket_actions.session.batch import auto_unarchive_session

    auto_unarchive_session(session_id)


def _unarchive(_s, session_id: str) -> None:
    def unarchive() -> None:
        try:
            _auto_unarchive_on_turn(_s, session_id)
        except Exception:
            # Runs off-loop; the turn goes on in the archived conversation.
            _log.warning("session %s was not unarchived", session_id, exc_info=True)

    try:
        asyncio.get_running_loop().run_in_executor(None, unarchive)
    except RuntimeError:
        unarchive()


def _release_surface(turn: _AdmittedTurn) -> None:
    try:
        turn.release_surface_bindings(turn.surface_context)
    except Exception:
        _log.warning("could not release chat surface for %s", turn.session_id, exc_info=True)


def _launch(_s, turn: _AdmittedTurn) -> None:
    """Tell every client that the turn runs, then start it."""
    from openprogram.runtime.conversation.turn_admission.start_turn import start_turn

    try:
        start_turn(turn.adapter, turn.admission, turn.claim, name="chat turn",
                   last_work=lambda _activated, _error: _release_surface(turn))
    except BaseException:
        _release_surface(turn)
        raise
    if not turn.side_branch_id:
        _unarchive(_s, turn.session_id)
