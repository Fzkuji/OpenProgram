"""Resource admission, limits and job diagnostics."""
from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

from openprogram.runtime.jobs.resource_governance.limits import (
    ResourceLimitError,
    ResourceLimits,
    ResolvedResourceLimits,
    global_resource_limits,
    resolve_resource_limits,
    save_session_resource_limits,
    scheduler_capacity,
    session_resource_limits,
)
from openprogram.runtime.jobs.resource_governance.contracts import (
    AdmissionDecision,
    AdmissionRejected,
    DispatchClaim,
    ReconcileResult,
    ReservationDecision,
    JobResourceView,
)

if TYPE_CHECKING:
    from openprogram.runtime.jobs.resource_governance.governor import (
        ResourceGovernor as ResourceGovernor,
    )
    from openprogram.runtime.jobs.resource_governance.views import (
        build_job_resource_view as build_job_resource_view,
    )

# Heavy governance modules (SQLite tables, execution store, usage ledger /
# pydantic) load on first attribute access so importing lightweight limits or
# contracts during worker/CLI startup pays zero governance import overhead.
_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ResourceGovernor": (
        "openprogram.runtime.jobs.resource_governance.governor",
        "ResourceGovernor",
    ),
    "build_job_resource_view": (
        "openprogram.runtime.jobs.resource_governance.views",
        "build_job_resource_view",
    ),
}

__all__ = [
    "ResourceLimitError",
    "ResourceLimits",
    "ResolvedResourceLimits",
    "AdmissionDecision",
    "AdmissionRejected",
    "DispatchClaim",
    "ReconcileResult",
    "ReservationDecision",
    "ResourceGovernor",
    "JobResourceView",
    "build_job_resource_view",
    "global_resource_limits",
    "resolve_resource_limits",
    "save_session_resource_limits",
    "scheduler_capacity",
    "session_resource_limits",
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
