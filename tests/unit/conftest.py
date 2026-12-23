import sys
from pathlib import Path

import pytest

from tests.support.unit_runtime import reject_unit_background_threads


@pytest.fixture(autouse=True)
def _unit_runtime_boundary(monkeypatch):
    with reject_unit_background_threads(monkeypatch, direct_calls_only=True):
        yield
        # The process's connection thread lives as long as the process. A test
        # that sent a model request ends it, as the end of the process would.
        provider_loop = sys.modules.get("openprogram.models.providers.http_transport.provider_loop")
        if provider_loop is not None:
            provider_loop.shutdown()


@pytest.fixture(autouse=True)
def _task_runner_owns_worker_lock(request, monkeypatch):
    """Unit JobRunners model code executing inside the locked worker."""
    path = Path(str(request.node.path))
    if path.name in {"test_resource_governance.py", "test_worker_lock.py"}:
        yield
        return
    monkeypatch.setattr(
        "openprogram.host.worker.lock.is_held_by", lambda _pid: True,
    )
    yield


@pytest.fixture(autouse=True)
def _no_server_hooks(monkeypatch):
    """A server an earlier test of this process made forwards audit entries; a unit test has none."""
    audit = sys.modules.get("openprogram.state.audit_chain")
    if audit is not None:
        monkeypatch.setattr(audit, "_AUDIT_ENTRY_HOOKS", [])
