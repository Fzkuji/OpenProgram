"""Running checked steps on a target: the one path an action call and a step of code both take."""
from __future__ import annotations

import time

from openprogram.runtime.agent.tool_execution import ToolReturn

from .. import errors, trace
from . import locks
from ..actions import vocabulary
from ..contract import Call, Provider, Steps, refused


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
        with locks.held(provider.lock(subject, steps), cancelled=waiting):
            lock_recorded = True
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
    return result


__all__ = ["run_steps"]
