"""Run an admitted turn: the one launch for every kind of turn.

A typed turn, a retry, a function run, a compared model and a turn nobody
typed all start here. The branch is taken before the turn is admitted
(``branch_holder.take``); its claim then belongs to the run, which gives it
back when the last work of the turn is done. A turn admitted from inside the
one before it (a Goal's next turn) has no claim yet: it waits for its branch
in ``CanonicalAgentEntry.activate`` and gets one when it starts.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import threading
from collections.abc import Callable
from typing import Any

from openprogram.runtime.execution.branch_holder import Claim

_log = logging.getLogger(__name__)


def run_turn(adapter: Any, admission: Any, claim: Claim) -> Any:
    """Activate an admitted turn on this thread and wait for its end.

    Returns what ``adapter.activate`` returns: ``None`` when a stop reached
    the turn before it ran. The claim follows the turn and stays the
    caller's to release."""
    def started(_active: Any) -> None:
        if claim.execution_id is None:
            claim.bind(admission.execution_id)
        claim.tell()

    if claim.given and claim.execution_id is None:
        claim.bind(admission.execution_id)
    return asyncio.run(adapter.activate(admission, on_activated=started))


def start_turn(adapter: Any, admission: Any, claim: Claim | None = None, *, name: str = "turn",
               last_work: Callable[[Any, Exception | None], None] | None = None,
               on_done: Callable[[Any], None] | None = None,
               context: contextvars.Context | None = None) -> None:
    """Run an admitted turn on a thread of its own, which owns ``claim`` from here on.

    ``last_work(activated, error)`` is what is left to do on the branch when
    the turn has ended, ``on_done(activated)`` runs once the branch is free
    (``activated`` as :func:`run_turn` returns it). ``context`` holds the
    context variables of the thread. When the thread cannot be started, the
    turn ends as failed, the branch is given back and the cause is raised.
    """
    held = claim if claim is not None else Claim(admission.session_id)

    def run() -> None:
        activated = error = None
        try:
            activated = run_turn(adapter, admission, held)
        except Exception as exc:
            # The turn ended as failed where it could not start (``CanonicalAgentEntry.activate``).
            error = exc
            _log.warning("%s of session %s ended with an error", name, held.session_id, exc_info=True)
        finally:
            try:
                if last_work is not None:
                    last_work(activated, error)
            except Exception:
                _log.warning("last work of %s of session %s failed", name, held.session_id, exc_info=True)
            finally:
                held.release()
        if on_done is not None:
            on_done(activated)

    try:
        if claim is not None:
            claim.bind(admission.execution_id)
            claim.tell()
        thread = threading.Thread(target=run if context is None else lambda: context.run(run), name=name, daemon=True)
        thread.start()
    except BaseException as exc:
        adapter.fail_admission(admission, failure_text=f"{type(exc).__name__}: {exc}")
        held.release()
        raise


__all__ = ["run_turn", "start_turn"]
