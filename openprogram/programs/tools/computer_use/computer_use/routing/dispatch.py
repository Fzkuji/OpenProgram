"""Running checked steps on a target: the one path an action call and a step of code both take."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
import logging
import threading
import time
from typing import Callable

from openprogram.runtime.agent.tool_execution import ToolReturn

from .. import errors, trace
from . import locks
from ..actions import vocabulary
from ..contract import Call, Provider, Steps, refused

_log = logging.getLogger(__name__)

# conversation -> what its steps wait for
_holds: dict[str, Callable[[], str | None]] = {}
# A wait that ends within this keeps the locks: given back between any two steps, they would let another agent in.
_AT_ONCE_SECONDS = 0.05


def set_hold(conversation: str, wait: Callable[[], str | None] | None) -> None:
    """Have every step of the conversation that is not a read wait for ``wait()`` before it goes out; None ends it.

    ``wait`` answers None when the step may go out, or a text: that step and
    the ones after it are then not sent, and the text is the result. It is
    called on a thread of its own, so it may block, and it ends by itself.
    """
    if wait is None:
        _holds.pop(conversation, None)
    else:
        _holds[conversation] = wait


class _Hold:
    """What a call's steps wait for. ``text`` is why the rest is not sent, "" while they go on."""

    def __init__(self, call: Call, check: Callable[[], None]) -> None:
        from openprogram.runtime.agent.turns.request import get_turn_request

        self.conversation, self.check = call.conversation, check
        # Parallel voice turns share a conversation but never a pause or cancellation.
        # Capture the binding before the wait runs on its own thread.
        self.wait = _holds.get(getattr(get_turn_request(), "user_msg_id", None))
        self.text = ""
        self.keys: ExitStack | None = None
        self.take: Callable[[], None] = lambda: None

    def __call__(self, action: str) -> bool:
        wait = self.wait or _holds.get(self.conversation)
        if wait is None or action in vocabulary.READS:
            return True
        answer: list[str | None] = []

        def ask() -> None:
            try:
                answer.append(wait())
            except Exception:
                _log.warning("the hold of a step failed; the step goes out", exc_info=True)

        # On a thread, so that a call stopped meanwhile ends at once.
        asking = threading.Thread(target=ask, name="computer-use-hold", daemon=True)
        asking.start()
        asking.join(_AT_ONCE_SECONDS)
        if asking.is_alive():
            if self.keys is not None:
                self.keys.close()
            while asking.is_alive():
                self.check()
                asking.join(_AT_ONCE_SECONDS)
            try:
                self.take()
            except locks.Busy as exc:
                answer = [f"Not sent: another agent took over for {exc.seconds:g} s meanwhile. Read the state first."]
        self.text = (answer[0] if answer else None) or ""
        return not self.text


def held_back(call: Call, action: str, check: Callable[[], None] | None = None) -> ToolReturn | None:
    """The answer to a call whose first step may not go out, or None."""
    hold = _Hold(call, check or call.check)
    return None if hold(action) else _not_sent(hold.text)


def _not_sent(text: str) -> ToolReturn:
    return ToolReturn(text=text, json_data={"action_dispatched": False, "held": True})


def run_steps(provider: Provider, subject: dict, steps: Steps, call: Call) -> ToolReturn:
    """Run checked steps on a target, holding the locks its provider asks for; a coded failure is the answer."""
    def waiting() -> None:
        try:
            call.check()
        except errors.CallError:
            raise
        except Exception as exc:
            # Code's broker stops a step with a plain error (deadline, stop, revoke); while it waits, nothing was sent.
            raise errors.Timeout(f"stopped while waiting for {provider.address()}: {exc}; nothing was sent") from exc

    active = trace.current()
    if active is not None:
        for action, _ in steps:
            active.note_step(action)
        if provider.family == "browser":
            active.note_delivery("page", default=True)
        elif provider.family == "screen":
            active.note_delivery("foreground", default=True)

    lock_started = time.monotonic()
    lock_recorded = False
    try:
        # Before the locks: other agents go on working while this call waits.
        stopped = held_back(call, steps[0][0], waiting)
        if stopped is not None:
            return stopped
        lock_started = time.monotonic()
        hold = _Hold(call, waiting)
        with ExitStack() as keys:
            wanted = provider.lock(subject, steps)
            hold.keys, hold.take = keys, lambda: keys.enter_context(locks.held(wanted, cancelled=waiting))
            hold.take()
            lock_recorded = True
            call.hold = hold
            if active is not None:
                active.add_lock_ms((time.monotonic() - lock_started) * 1000.0)
            if len(steps) == 1:
                action, step = steps[0]
                if action in vocabulary.LISTS:
                    result = provider.list(vocabulary.LISTS[action], subject, step, call)
                elif action == "get_state":
                    result = provider.get_state(subject, step, call)
                else:
                    result = provider.act(subject, steps, call)
            else:
                result = provider.act(subject, steps, call)
    except locks.Busy as exc:
        if not lock_recorded and active is not None:
            active.add_lock_ms((time.monotonic() - lock_started) * 1000.0)
        err = errors.ScreenBusy(
            f"another agent has been operating {provider.address()} for {exc.seconds:g} s; nothing was sent. "
            "Try again when it is done.")
        trace.fail_error(err)
        return refused(err)
    except errors.CallError as exc:
        if not lock_recorded and active is not None:
            active.add_lock_ms((time.monotonic() - lock_started) * 1000.0)
        trace.fail_error(exc)
        return refused(exc)
    if active is not None and result.is_error:
        active.observe_result(result)
    if hold.text:
        return replace(result, text=f"{hold.text}\n\n{result.text or ''}".rstrip())
    return result


__all__ = ["held_back", "run_steps", "set_hold"]
