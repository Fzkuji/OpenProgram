"""Regression guards for lazy barrel exports that keep cold import fast."""
from __future__ import annotations

import json
import subprocess
import sys


def _probe_import(snippet: str) -> dict[str, object]:
    proc = subprocess.run(
        [sys.executable, "-c", snippet],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(proc.stdout)


def test_server_import_defers_heavy_governance_usage_and_runner_modules():
    data = _probe_import(
        """
import json, sys
import openprogram.interfaces.server.server

checked = [
    "openprogram.runtime.jobs.resource_governance.governor",
    "openprogram.models.usage.ledger",
    "openprogram.models.usage.event",
    "openprogram.runtime.jobs.runner.service",
    "pydantic",
]
print(json.dumps({mod: (mod in sys.modules) for mod in checked}))
"""
    )
    for mod, loaded in data.items():
        assert loaded is False, f"{mod} should remain lazily deferred on server import"


def test_subpackage_imports_do_not_eagerly_pull_heavy_siblings():
    data = _probe_import(
        """
import json, sys
import openprogram.runtime.jobs.runner.shared
import openprogram.runtime.agent.questions
import openprogram.models.usage.context

checked = [
    "openprogram.runtime.jobs.resource_governance.governor",
    "openprogram.models.usage.ledger",
    "openprogram.models.usage.event",
    "openprogram.runtime.agent.runtime",
    "openprogram.runtime.agent.invoke",
    "pydantic",
]
print(json.dumps({mod: (mod in sys.modules) for mod in checked}))
"""
    )
    for mod, loaded in data.items():
        assert loaded is False, f"{mod} should remain lazily deferred on subpackage import"


def test_lazy_barrels_resolve_all_public_exports_and_reject_unknown_attrs():
    data = _probe_import(
        """
import json
import openprogram.models.usage as usage
import openprogram.runtime.agent as agent_pkg
import openprogram.runtime.jobs as jobs_pkg
import openprogram.runtime.jobs.resource_governance as rg

def rejects_missing(mod):
    try:
        getattr(mod, "__nonexistent_lazy_attr__")
    except AttributeError:
        return True
    return False

result = {
    "rg_dir_has_governor": "ResourceGovernor" in dir(rg),
    "rg_governor": rg.ResourceGovernor.__name__,
    "rg_view": rg.build_job_resource_view.__name__,
    "rg_missing": rejects_missing(rg),
    "usage_dir_has_ledger": "UsageLedger" in dir(usage),
    "usage_ledger": usage.UsageLedger.__name__,
    "usage_event": usage.UsageEvent.__name__,
    "usage_missing": rejects_missing(usage),
    "jobs_dir_has_runner": "JobRunner" in dir(jobs_pkg),
    "jobs_runner": jobs_pkg.JobRunner.__name__,
    "jobs_get_runner": jobs_pkg.get_runner.__name__,
    "jobs_missing": rejects_missing(jobs_pkg),
    "agent_dir_has_agent": "Agent" in dir(agent_pkg),
    "agent_cls": agent_pkg.Agent.__name__,
    "agent_runtime": agent_pkg.Runtime.__name__,
    "agent_missing": rejects_missing(agent_pkg),
}
print(json.dumps(result))
"""
    )
    assert data == {
        "rg_dir_has_governor": True,
        "rg_governor": "ResourceGovernor",
        "rg_view": "build_job_resource_view",
        "rg_missing": True,
        "usage_dir_has_ledger": True,
        "usage_ledger": "UsageLedger",
        "usage_event": "UsageEvent",
        "usage_missing": True,
        "jobs_dir_has_runner": True,
        "jobs_runner": "JobRunner",
        "jobs_get_runner": "get_runner",
        "jobs_missing": True,
        "agent_dir_has_agent": True,
        "agent_cls": "Agent",
        "agent_runtime": "Runtime",
        "agent_missing": True,
    }
