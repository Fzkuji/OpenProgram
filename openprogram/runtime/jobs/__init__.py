"""Async job lifecycle — explicit Job entity, worker pool, cancel.

See ``docs/design/runtime/async-job-lifecycle.md`` for the full design.

Public surface:

  * :class:`Job` / :class:`JobStatus` — entity + state machine
  * :func:`get_runner` — process-wide singleton JobRunner
  * :class:`JobRunner` — thread-pool executor with cancel + persistence

Status transitions (one-way):

  pending → queued → running → completed
                            ↘ cancelled
                            ↘ errored

The runner submits work to a ``ThreadPoolExecutor`` and keeps a
parallel ``threading.Event`` per job for cancel signalling. Each
state transition rewrites ``jobs.json``, a value of the session's record.
"""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from openprogram.runtime.jobs.types import (
    Job,
    JobStatus,
    TERMINAL_STATUSES,
    is_terminal,
    can_transition,
)

# Register the Job hooks with the execution control plane.
from openprogram.runtime.jobs import execution_hooks as _execution_hooks  # noqa: E402,F401

if TYPE_CHECKING:
    from openprogram.runtime.jobs.runner import (
        JobRunner as JobRunner,
        get_runner as get_runner,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "JobRunner": ("openprogram.runtime.jobs.runner", "JobRunner"),
    "get_runner": ("openprogram.runtime.jobs.runner", "get_runner"),
}

__all__ = [
    "Job",
    "JobStatus",
    "TERMINAL_STATUSES",
    "is_terminal",
    "can_transition",
    "JobRunner",
    "get_runner",
]


def __getattr__(name: str):
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
