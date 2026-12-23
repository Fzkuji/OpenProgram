"""Explicit host-only capabilities exposed to user Programs that integrate with OpenProgram.

Standalone Programs should import only from :mod:`openprogram` and
:mod:`openprogram.mcp`. The symbols re-exported here belong to host-integrated
applications (scheduler, project store, package discovery, process ownership, host
sandbox, usage metering, call-site registration) and are guarded by repository contract tests.
"""

from __future__ import annotations

from openprogram.host._platform.process_ownership import ProcessTreeOwner, run_with_deadline
from openprogram.host.sandbox import validate_read_path, validate_write_path
from openprogram.models.usage import register_usage_hook
from openprogram.programs._host.packages import load_user_packages
from openprogram.runtime.agent.scopes.site import add_program_root
from openprogram.runtime.agent.scopes.state import _current_runtime
from openprogram.runtime.scheduler import service as scheduler_service
from openprogram.runtime.scheduler.time_limits import SCHEDULED_RUN_LIMIT_S
from openprogram.state.store.project.project_store import list_projects


def current_runtime():
    """Return the active runtime bound to the current execution scope, or None."""
    return _current_runtime.get(None)


__all__ = [
    "ProcessTreeOwner",
    "SCHEDULED_RUN_LIMIT_S",
    "add_program_root",
    "current_runtime",
    "list_projects",
    "load_user_packages",
    "register_usage_hook",
    "run_with_deadline",
    "scheduler_service",
    "validate_read_path",
    "validate_write_path",
]
