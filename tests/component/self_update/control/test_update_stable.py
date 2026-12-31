"""Focused tests for scripts/local-instances/update-stable.py fast deploy flags & safety."""
from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess
import sys

import pytest

from openprogram.host._platform.runtime_layout import Layout
from openprogram.operations.self_update import SelfUpdateStore, UpdatePhase, UpdateRequest
from openprogram.operations.self_update.control import switch
from openprogram.operations.self_update.versions import pointer as pointers

from .test_switch import BASE, BASE_SHA, CANDIDATE_SHA, Host, NEW, OLD, _seal

SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "local-instances" / "update-stable.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("update_stable_test_mod", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_parse_args_defaults_and_fast_flags():
    mod = _load_script()
    default_args = mod.parse_args([])
    assert default_args.ref == "dev"
    assert default_args.observe == 120
    assert default_args.skip_trial is False

    fast_args = mod.parse_args(["--fast"])
    assert fast_args.observe == 15
    assert fast_args.skip_trial is True

    custom_fast = mod.parse_args(["HEAD", "--fast", "--observe", "30"])
    assert custom_fast.ref == "HEAD"
    assert custom_fast.observe == 30
    assert custom_fast.skip_trial is True

    observe_only = mod.parse_args(["--observe", "45"])
    assert observe_only.observe == 45
    assert observe_only.skip_trial is False

    with pytest.raises(SystemExit):
        mod.parse_args(["--observe", "-1"])


def test_smoke_probe_fails_on_broken_import(tmp_path: Path, monkeypatch):
    mod = _load_script()
    layout = Layout(tmp_path / "runtime")
    version_dir = layout.version("v_bad")
    python = version_dir / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    monkeypatch.setattr(mod, "SMOKE_IMPORTS", ("nonexistent_openprogram_module_xyz",))
    with pytest.raises(RuntimeError, match="import smoke probe failed"):
        mod._smoke_probe(layout, "v_bad")


def test_smoke_probe_passes_with_valid_imports(tmp_path: Path, monkeypatch):
    mod = _load_script()
    layout = Layout(tmp_path / "runtime")
    version_dir = layout.version("v_ok")
    python = version_dir / "venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    monkeypatch.setattr(mod, "SMOKE_IMPORTS", ("json", "pathlib"))
    mod._smoke_probe(layout, "v_ok")


def test_can_skip_trial_refuses_destructive_migration(tmp_path: Path):
    mod = _load_script()
    layout = Layout(tmp_path / "runtime")
    _seal(layout, OLD, commit=BASE_SHA)
    _seal(layout, NEW, commit=CANDIDATE_SHA)
    assert mod._can_skip_trial(layout, OLD, NEW) is True

    # Mark candidate with a destructive migration.
    manifest_path = layout.version(NEW) / "version.json"
    import json

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["destructive_migration"] = "drop-old-table"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    assert mod._can_skip_trial(layout, OLD, NEW) is False


def test_switch_controller_probation_seconds_and_live_callback_preserve_rollback(tmp_path: Path, monkeypatch):
    from openprogram.state import paths

    state = tmp_path / "state"
    monkeypatch.setattr(paths, "get_state_dir", lambda: state)
    layout = Layout(state / "runtime")
    layout.root.mkdir(parents=True)
    layout.repo.mkdir()
    _seal(layout, OLD, commit=BASE_SHA)
    _seal(layout, NEW, commit=CANDIDATE_SHA)
    pointers.create(
        layout,
        pointers.Pointer(generation=1, version=OLD, base=BASE, last_good=OLD, last_good_base=BASE, writer="test"),
    )
    store = SelfUpdateStore()
    req = UpdateRequest(
        update_id="su_fast_ok",
        session_id="official-update",
        origin_turn_id="official-update",
        origin_assistant_id="official-update",
        agent_id="main",
        repo=str(layout.repo),
        worktree_id="none",
        base_sha=BASE_SHA,
        candidate_sha=CANDIDATE_SHA,
        changed_paths=("openprogram/x.py",),
        pre_update_evidence=("official-version:" + NEW,),
        goal="fast deploy test",
        assertions=("ok",),
        kind="official",
        timeout_seconds=60,
        controller_version=OLD,
        candidate_version=NEW,
    )
    store.create(req)
    store.transition(req.update_id, UpdatePhase.TRIAL, expected_phase=UpdatePhase.PREPARING, detail={"turn_released": True})

    events = []
    observed_durations = []

    class TrackingHost(Host):
        def go_back_local(self, update_id, commit, expected, version):
            self._do("go_back_local")

        def probation(self, record, version, commit, pid, reference, until):
            observed_durations.append(round(until - __import__("time").time(), 1))
            return super().probation(record, version, commit, pid, reference, until)

    host = TrackingHost(layout)
    ctrl = switch.SwitchController(
        store,
        req.update_id,
        host,
        layout,
        probation_seconds=15,
        on_progress=lambda stage, current, total: events.append((stage, current, total)),
    )
    ctrl.advance()
    assert store.load(req.update_id).state.phase is UpdatePhase.SUCCEEDED
    assert ("live", host.pid, 15) in events
    assert observed_durations and 10 <= observed_durations[0] <= 16
    assert switch.PROBATION_SECONDS == 120  # Official default untouched!

    # Now verify failure during probation still rolls back automatically.
    req2 = UpdateRequest(
        update_id="su_fast_rb",
        session_id="official-update",
        origin_turn_id="official-update",
        origin_assistant_id="official-update",
        agent_id="main",
        repo=str(layout.repo),
        worktree_id="none",
        base_sha=CANDIDATE_SHA,
        candidate_sha=BASE_SHA,
        changed_paths=("openprogram/x.py",),
        pre_update_evidence=("official-version:" + OLD,),
        goal="fast rollback test",
        assertions=("rollback",),
        kind="official",
        timeout_seconds=60,
        controller_version=NEW,
        candidate_version=OLD,
    )
    store.create(req2)
    store.transition(req2.update_id, UpdatePhase.TRIAL, expected_phase=UpdatePhase.PREPARING, detail={"turn_released": True})
    host2 = Host(layout)
    host2.fail["probation"] = switch.Failed("worker crashed during observe")
    ctrl2 = switch.SwitchController(store, req2.update_id, host2, layout, probation_seconds=15)
    ctrl2.advance()
    assert store.load(req2.update_id).state.phase is UpdatePhase.ROLLED_BACK
    assert pointers.read(layout).version == NEW


def test_make_controller_fallback_for_older_switch_module():
    mod = _load_script()

    class LegacySwitch:
        PROBATION_SECONDS = 120

        class SwitchController:
            def __init__(self, store, update_id, host, layout, *, interactive=False, on_progress=None):
                self.kwargs = (store, update_id, host, layout, interactive, on_progress)

    legacy = LegacySwitch()
    ctrl = mod._make_controller(legacy, "s", "u", "h", "l", observe=15, on_progress=None)
    assert legacy.PROBATION_SECONDS == 15
    assert ctrl.kwargs[1] == "u"


def test_the_last_lines_say_what_the_checks_found(tmp_path: Path, monkeypatch, capsys):
    from types import SimpleNamespace

    from openprogram.host._platform import runtime_layout
    from openprogram.operations.self_update.control import official_update
    from openprogram.operations.self_update.official.replay import Verdict
    from openprogram.operations.self_update.versions import build
    from openprogram.state import paths

    mod = _load_script()
    monkeypatch.setattr(paths, "get_state_dir", lambda: tmp_path)
    layout = Layout(tmp_path / "runtime")
    layout.root.mkdir(parents=True)
    _seal(layout, OLD, commit=BASE_SHA)
    pointers.create(
        layout, pointers.Pointer(generation=1, version=OLD, base=BASE, last_good=OLD, last_good_base=BASE, writer="test"))
    monkeypatch.setattr(runtime_layout, "apply_base_environment", lambda: None)
    monkeypatch.setattr(runtime_layout, "current_runtime", lambda: SimpleNamespace(layout=layout, version=OLD))
    monkeypatch.setattr(build, "build_version", lambda *_args: SimpleNamespace(version=NEW))
    monkeypatch.setattr(switch.LiveHost, "trial", lambda *_args: {"notes": ["Worse in doctor than before: http."]})
    monkeypatch.setattr(switch.LiveHost, "retention", lambda _self: None)
    monkeypatch.setattr(switch.LiveHost, "running_worker", lambda _self: None)
    monkeypatch.setattr(switch, "take_next", lambda _store: None)

    def passed(step):
        return lambda self, version: (step(self.host, version), Verdict(True))[1]

    monkeypatch.setattr(official_update._Attempts, "trial", passed(lambda host, version: host.trial(None, version)))
    monkeypatch.setattr(official_update._Attempts, "activate", passed(
        lambda host, _version: host.note_recovery("su_1: worse in doctor after the switch: memory")))

    assert mod.install(CANDIDATE_SHA) == 0

    said = [line[9:] for line in capsys.readouterr().out.splitlines()]
    assert said[-3:] == ["What the checks found:", "  Worse in doctor than before: http.", "  worse in doctor after the switch: memory"]


def test_subprocess_help_runs_cleanly():
    done = subprocess.run([sys.executable, str(SCRIPT), "--help"], capture_output=True, text=True, check=True)
    assert "--fast" in done.stdout and "--observe" in done.stdout and "--skip-trial" in done.stdout
