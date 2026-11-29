"""Recovery after terminal state persistence but before maintenance removal."""
import json

import pytest

from openprogram.operations.self_update import UpdatePhase
from openprogram.operations.self_update.control import supervisor
from openprogram.operations.self_update.control.maintenance import maintenance_blocks
from tests.component.agent import async_job_support as _async_job_support
from tests.component.self_update.verification import test_system_probe as _test_system_probe
from tests.component.self_update.verification import test_verification_channel as _test_verification_channel
from tests.component.self_update.delivery.test_install_transaction import phase
from tests.component.self_update.delivery import test_install_transaction as _test_install_transaction
from tests.component.self_update.recovery.test_commit_recovery import run, interrupt, expire
from tests.component.self_update.recovery import test_commit_recovery as _test_commit_recovery
from tests.component.config.test_distribution_release._support import MACOS_DESKTOP_INSTALL

# Shared pytest fixtures, bound at module level so pytest collects them here.
store_fixture = _async_job_support.store_fixture
live = _test_system_probe.live
verifier = _test_verification_channel.verifier
installation = _test_install_transaction.installation
accepted = _test_commit_recovery.accepted

pytestmark = [pytest.mark.macos, MACOS_DESKTOP_INSTALL]


def terminal(v, monkeypatch, outcome):
    if outcome == "rolled_back":
        interrupt(v, monkeypatch, "before")
        expire(monkeypatch)
    leave = supervisor.leave_maintenance
    def interrupted(_):
        raise SystemExit("before maintenance cleanup")
    monkeypatch.setattr(supervisor, "leave_maintenance", interrupted)
    with pytest.raises(SystemExit, match="before maintenance cleanup"):
        run(v)
    monkeypatch.setattr(supervisor, "leave_maintenance", leave)
    assert v.v.store.load(v.v.request.update_id).state.phase.value == outcome
    assert v.v.store.load_active() is None
    assert maintenance_blocks("web")
    v.commands.clear()


@pytest.mark.slow
@pytest.mark.parametrize("outcome", ["succeeded", "rolled_back"])
@pytest.mark.parametrize("concurrent", [False, True])
def test_terminal_controller_reentry_clears_only_after_fresh_verification(accepted, monkeypatch, outcome, concurrent):
    v = accepted
    terminal(v, monkeypatch, outcome)
    before = {name: (v.update / name).read_bytes() for name in ("state.json", "events.jsonl", "verifier-grant-1.json")}
    journal = (v.transaction / "transaction.json").read_bytes()
    expire(monkeypatch)
    if concurrent:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            assert list(pool.map(lambda _: run(v), range(2))) == [0, 0]
    else:
        assert run(v) == 0
    assert not maintenance_blocks("web")
    assert all((v.update / name).read_bytes() == content for name, content in before.items())
    assert (v.transaction / "transaction.json").read_bytes() == journal
    assert len(v.v.runner.list_jobs("p1")) == 1
    receipt = json.loads((v.update / "maintenance-cleanup-1.json").read_text())
    assert receipt["phase"] == outcome and receipt["system_gate"]["checks"]["doctor"] is True
    assert v.commands == ["--verify-terminal:committed" if outcome == "succeeded" else "--verify-terminal:rolled_back"] * 2
    assert run(v) == 0  # No new probe or installer command after cleanup.
    assert len(v.commands) == 2


@pytest.mark.slow
@pytest.mark.parametrize("damage", ["decision", "journal", "app", "doctor", "owner", "evidence_during_probe"])
def test_terminal_cleanup_preserves_maintenance_on_changed_evidence(accepted, monkeypatch, damage):
    from openprogram.operations.self_update.verification import system_probe
    v = accepted
    terminal(v, monkeypatch, "succeeded")
    state = (v.update / "state.json").read_bytes()
    if damage == "decision":
        (v.update / "commit-1.json").rename(v.update / "retained-commit.json")
    elif damage == "journal":
        value = json.loads((v.transaction / "transaction.json").read_text())
        value["phase"] = "committing"
        v.v.store._write_json(v.transaction / "transaction.json", value)
    elif damage == "app":
        (v.target / "drift").write_text("changed")
    elif damage == "doctor":
        v.v.flags["doctor"] = False
    elif damage == "owner":
        value = json.loads((v.v.store.root / "maintenance.json").read_text())
        value["update_id"] = "su_another"
        v.v.store._write_json(v.v.store.root / "maintenance.json", value)
    else:
        probe = system_probe.probe_committed_system
        def changed(record):
            result = probe(record)
            (v.update / "commit-1.json").rename(v.update / "retained-commit.json")
            return result
        monkeypatch.setattr(system_probe, "probe_committed_system", changed)
    assert run(v) == 1
    assert maintenance_blocks("web")
    assert (v.update / "state.json").read_bytes() == state
    assert (v.update / "maintenance-error-1.json").is_file()
    assert all(command.startswith("--verify-terminal:") for command in v.commands)


def test_manual_recovery_is_not_automatically_cleared(accepted, monkeypatch):
    v = accepted
    v.v.store.transition(v.v.request.update_id, UpdatePhase.NEEDS_MANUAL_RECOVERY)
    assert run(v) == 1
    assert maintenance_blocks("web")
    assert v.commands == []


@pytest.mark.parametrize("reason", ["quiescence", "cancel"])
def test_aborted_prepared_transaction_recovers_without_activation(live, installation, monkeypatch, reason):
    import hashlib
    import os
    from openprogram.interfaces.server.routes.settings import system as system_routes
    from openprogram.operations.self_update import SelfUpdateStore
    from tests.component.self_update.delivery.test_install_transaction import INSTALLER, prepare
    record, _, _ = live
    store = SelfUpdateStore()
    native, artifact, target, tmp = installation
    transaction = prepare(native, artifact)
    # Keep the active fixture's event history intact; prepare a separate request.
    from dataclasses import replace
    store.transition(record.request.update_id, UpdatePhase.NEEDS_MANUAL_RECOVERY)
    request = replace(record.request, update_id="su_aborted")
    store.create(request)
    store.transition(request.update_id, UpdatePhase.BUILDING)
    store.transition(request.update_id, UpdatePhase.READY, detail={"transaction_dir": str(transaction)})
    from openprogram.operations.self_update.control.maintenance import enter_maintenance
    enter_maintenance(request.update_id)
    if reason == "cancel":
        import asyncio
        from openprogram.runtime.permissions import authority
        from openprogram.programs.tools.system import self_update as public_tools
        from tests.component.programs.tools.test_self_update_tools import _request
        from openprogram.operations.self_update import candidate_source
        monkeypatch.setattr(candidate_source, "owner_principal_id", authority.owner_principal_id)
        turn = _request(session_id=request.session_id)
        monkeypatch.setattr(public_tools, "_turn_context", lambda: (turn, "a1"))
        result = asyncio.run(public_tools.self_update.execute("cancel-recovery", {"action": "cancel", "update_id": request.update_id}, None, None))
        assert not result.is_error
    else:
        supervisor._abort(store, request.update_id, UpdatePhase.READY, "quiescence timed out")
    directory = store.root / request.update_id
    installer = directory / "controller/install-app.sh"
    installer.parent.mkdir()
    installer.write_bytes(INSTALLER.read_bytes())
    digest = hashlib.sha256(installer.read_bytes()).hexdigest()
    monkeypatch.setattr(supervisor, "_validate_transaction_path", lambda value: transaction if value == transaction else pytest.fail("wrong transaction"))
    native_run = supervisor.subprocess.run
    modes = []
    def fixture_run(args, **kwargs):
        if args[:2] == ["/bin/bash", str(installer)]:
            modes.append(args[2])
            kwargs["env"] = {"DESTDIR": str(target.parent.parent), "HOME": str(tmp / "home"),
                             "TMPDIR": str(tmp / "tmp"), "PATH": os.environ["PATH"]}
        return native_run(args, **kwargs)
    monkeypatch.setattr(supervisor.subprocess, "run", fixture_run)
    monkeypatch.setattr(system_routes, "_HEAD_SHA", "3" * 40 + "-dirty")
    expire(monkeypatch)
    journal = (transaction / "transaction.json").read_bytes()
    assert supervisor.run_supervisor(request.update_id, state_root=store.root, installer_sha256=digest) == 0
    assert not maintenance_blocks("web")
    assert phase(transaction) == "prepared" and (transaction / "transaction.json").read_bytes() == journal
    assert store.load(request.update_id).state.phase is UpdatePhase.ABORTED
    assert store.load(request.update_id).state.detail["transaction_dir"] == str(transaction)
    assert modes == ["--verify-terminal:prepared"] * 2
    receipt = json.loads((directory / "maintenance-cleanup-1.json").read_text())
    assert receipt["system_gate"]["candidate_sha"] == "3" * 40 + "-dirty"
    assert receipt["system_gate"]["checks"]["doctor"] is True
    assert store.load(request.update_id).state.dispatch is None
    assert not (directory / "verifier-grant-1.json").exists()
