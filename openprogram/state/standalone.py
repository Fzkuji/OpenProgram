"""Whether the running code is a script's run rather than the host's.

A script that imports ``openprogram`` and calls an ``Agent`` uses the SDK as a
library. Such a run is not one of the host's conversations, so it must not
write into the profile directory (``~/.openprogram`` by default): no event
log, no conversation index, no project registry, no memory workspace. It
also reads none of what the profile keeps for its owner personally: memory,
the global AGENTS.md, the output style, extra folders, installed skills.

A run on a model the script brought itself (``Runtime(call=...)``) does not
open the profile at all, not even its settings: the profile's owner may not
be the one running it. Once the run builds a model from the profile (its
providers and credentials), it is the owner's, and the settings are read.

The runtime marks a run as a script's when it opens one with no host turn
around it (``openprogram.runtime.agent.scopes.runtime.execution_scope``); the
host marks its own with :func:`host_run`. Code below the runtime checks the
mark here before it touches the profile directory.
"""
from __future__ import annotations

import contextvars
from contextlib import contextmanager
from typing import Iterator


class _ScriptRun:
    """One script run; shared by everything the run starts."""

    __slots__ = ("profile_open",)

    def __init__(self, profile_open: bool) -> None:
        self.profile_open = profile_open


# None: not marked; False: the host's run; a _ScriptRun: a script's run.
_mark: contextvars.ContextVar[_ScriptRun | bool | None] = contextvars.ContextVar(
    "openprogram_standalone_run", default=None
)


def is_standalone_run() -> bool:
    """True inside a run that a script started with no host turn around it."""
    return isinstance(_mark.get(), _ScriptRun)


def profile_closed() -> bool:
    """True inside a script's run that has not used the profile's model."""
    run = _mark.get()
    return isinstance(run, _ScriptRun) and not run.profile_open


def open_profile() -> None:
    """The script's run now uses a model built from the profile: read its settings."""
    run = _mark.get()
    if isinstance(run, _ScriptRun):
        run.profile_open = True


@contextmanager
def standalone_run(*, profile_open: bool = False) -> Iterator[None]:
    """Mark the code inside as a script's run, unless it is already marked."""
    if _mark.get() is not None:
        yield
        return
    token = _mark.set(_ScriptRun(profile_open))
    try:
        yield
    finally:
        _mark.reset(token)


@contextmanager
def host_run() -> Iterator[None]:
    """Mark the code inside as the host's own, such as ``openprogram run``.

    A run inside keeps the host's event log, settings and memory even
    though no conversation turn is bound around it.
    """
    token = _mark.set(False)
    try:
        yield
    finally:
        _mark.reset(token)


__all__ = ["host_run", "is_standalone_run", "open_profile", "profile_closed", "standalone_run"]
