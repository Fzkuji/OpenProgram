"""A release ends only over what shows that it does not serve, and nothing left behind can refuse the next one."""
from __future__ import annotations

from dataclasses import replace
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from openprogram.operations.self_update import UpdatePhase
from openprogram.operations.self_update.control import official_update, switch
from openprogram.operations.self_update.control.switch import CommitIncomplete, Failed
from openprogram.operations.self_update.trial import engine
from openprogram.operations.self_update.verification import system_probe
from openprogram.operations.self_update.versions import pointer as pointers

from .test_official_update import ReleaseHost
from .test_switch import BASE_SHA, CANDIDATE_SHA, NEW, OLD, UPDATE, Machine, _live_host, machine  # noqa: F401


@pytest.fixture
def release(machine: Machine) -> Machine:  # noqa: F811
    """The same update, installing an official release."""
    _as(machine, kind="official", task="", worktree_id="none")
    for version, commit in ((OLD, "1" * 40), (NEW, CANDIDATE_SHA)):
        path = machine.layout.version(version) / "version.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "commit": commit}))
    machine.host = _release_host(machine)
    return machine


def _release_host(machine: Machine) -> ReleaseHost:  # noqa: F811
    host = ReleaseHost(machine.layout)
    host.tip = BASE_SHA
    return host


def _as(machine: Machine, **changes) -> None:
    path = machine.store.root / UPDATE / "request.json"
    data = json.loads(path.read_text())
    path.write_text(json.dumps({**data, **changes}))


def _clock(monkeypatch) -> list[float]:
    """Time that passes only by sleeping."""
    now = [1000.0]
    monkeypatch.setattr(switch, "time", SimpleNamespace(
        time=lambda: now[0], monotonic=lambda: now[0], strftime=time.strftime, gmtime=time.gmtime, sleep=lambda seconds: now.__setitem__(0, now[0] + max(seconds, 0.01))))
    return now


def _answers(monkeypatch, host, replies) -> None:
    """Each probe gets the next reply; the last one repeats."""
    queue = list(replies)

    def probe(*_args, **_kwargs):
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(system_probe, "_probe_system", probe)
    monkeypatch.setattr(host, "_target", lambda *_args, **_kwargs: None)


def _reply(pid: int = 321, **gate):
    return {"system_gate": {"worker_pid": pid, **gate}, "doctor": {}, "observation": {"body": json.dumps({"subsystems": {}})}}


def _log(machine: Machine) -> str:
    path = machine.layout.root / "recovery.log"
    return path.read_text(encoding="utf-8") if path.exists() else ""


SILENT = system_probe.SystemProbeError("system probe failed: health")


# Before the switch -------------------------------------------------------------


def test_a_running_version_that_does_not_answer_can_still_be_replaced_by_a_release(release, monkeypatch) -> None:
    host = _live_host(release, shell=False)
    _answers(monkeypatch, host, [SILENT])
    reference = host.probe_old(release.store.load(UPDATE))
    assert reference["gate"]["candidate_sha"] == "1" * 40 and "health" in reference["unanswered"]
    assert "does not answer" in _log(release)


def test_a_change_made_here_still_needs_an_answering_version(machine: Machine, monkeypatch) -> None:  # noqa: F811
    host = _live_host(machine, shell=False)
    _answers(monkeypatch, host, [SILENT])
    with pytest.raises(Failed, match="nothing to return to"):
        host.probe_old(machine.store.load(UPDATE))


def test_a_trial_that_asks_for_it_copies_the_data_before_the_switch(release) -> None:
    release.host.trial = lambda record, version: {"isolation": "sandbox", "checks": [], "backup": True}
    release.drive()
    assert release.phase is UpdatePhase.SUCCEEDED and "snapshot_databases" in release.host.calls


def test_a_damaged_database_is_copied_as_it_is(release) -> None:
    state = release.layout.root.parent
    (state / "good.db").unlink(missing_ok=True)
    with sqlite3.connect(state / "good.db") as good:
        good.execute("CREATE TABLE t (x)")
    good.close()
    damaged = b"SQLite format 3\x00" + b"\xff" * 5000
    (state / "bad.db").write_bytes(damaged)
    backup = switch.LiveHost(release.store, release.layout).snapshot_databases(UPDATE)
    copied = switch.Path(backup)
    assert (copied / "bad.db").read_bytes() == damaged and (copied / "good.db").is_file()


# The trial ---------------------------------------------------------------------


def _trial(advisory, tmp_path):
    run = object.__new__(engine._Run)
    run.request = SimpleNamespace(advisory=advisory)
    run.result = engine.TrialResult(isolation="sandbox", passed=False)
    run.evidence = tmp_path
    return run


def test_a_check_of_this_computer_is_noted_and_asks_for_a_copy_of_the_data(tmp_path, monkeypatch) -> None:
    run = _trial(engine.ENVIRONMENT_CHECKS, tmp_path)
    recorded = []
    monkeypatch.setattr(run, "_record", lambda name, *args, **fields: recorded.append((name, args, fields)), raising=False)
    run._advise("desktop_smoke", "the window did not answer")
    assert not run.result.backup
    run._advise("schema_guard", "rows of browser_resource_meta were rewritten")
    assert run.result.backup and len(run.result.notes) == 2
    assert [name for name, _, _ in recorded] == ["desktop_smoke", "schema_guard"]


def test_only_a_rescue_goes_on_after_a_trial_that_did_not_pass(release, monkeypatch) -> None:
    host = _live_host(release, shell=False)
    failed = engine.TrialResult(isolation="sandbox", passed=False, failed_check="migration", reason="it stopped")
    monkeypatch.setattr(engine, "run_trial", lambda request: failed)
    record = release.store.load(UPDATE)
    with pytest.raises(Failed, match="migration: it stopped"):
        host.trial(record, NEW)
    rescued = replace(record, state=replace(record.state, detail={**record.state.detail, "rescue": True}))
    report = host.trial(rescued, NEW)
    assert report["untested"] == "migration: it stopped" and report["backup"] is True


# After the switch --------------------------------------------------------------


def test_a_release_gets_time_to_answer_and_a_lost_subsystem_is_only_noted(release, monkeypatch) -> None:
    _clock(monkeypatch)
    host = _live_host(release, shell=False)
    _answers(monkeypatch, host, [SILENT, SILENT, _reply(doctor_regressed=["check_browser"])])
    record = release.store.load(UPDATE)
    gate = host.probe_candidate(record, NEW, CANDIDATE_SHA, {"doctor": {}, "subsystems": {"scheduler": {"status": "running"}}})
    assert gate == {"worker_pid": 321}, "the stored gate keeps its shape"
    assert "check_browser" in _log(release) and "scheduler" in _log(release)


def test_a_release_that_never_answers_goes_back(release, monkeypatch) -> None:
    _clock(monkeypatch)
    host = _live_host(release, shell=False)
    _answers(monkeypatch, host, [SILENT])
    with pytest.raises(system_probe.SystemProbeError):
        host.probe_candidate(release.store.load(UPDATE), NEW, CANDIDATE_SHA, {})


def test_the_restored_version_is_waited_for(release, monkeypatch) -> None:
    _clock(monkeypatch)
    host = _live_host(release, shell=False)
    monkeypatch.setattr(host, "_target", lambda *_args, **_kwargs: None)
    replies = iter([SILENT, SILENT, {"candidate_sha": "1" * 40}])

    def probe(*_args, **_kwargs):
        reply = next(replies)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(system_probe, "probe_instance", probe)
    assert host.probe_restored(release.store.load(UPDATE), "1" * 40, {}) == {"candidate_sha": "1" * 40}


@pytest.mark.parametrize("replies, outcome", [
    ([_reply(), SILENT, SILENT, _reply()], None),
    ([_reply(1), _reply(2), _reply(2), _reply(3)], None),
    ([_reply(1), _reply(2), _reply(3), _reply(4)], "restarted"),
    ([_reply(), SILENT], "stopped answering"),
])
def test_probation_of_a_release_fails_only_over_silence_or_repeated_restarts(release, monkeypatch, replies, outcome) -> None:
    now = _clock(monkeypatch)
    host = _live_host(release, shell=False)
    pointers.activate(release.layout, 1, version=NEW, base=pointers.read(release.layout).base,
                      update_id=UPDATE, deadline=int(time.time()) + 600, writer="test")
    _answers(monkeypatch, host, replies)
    first = replies[0]["system_gate"]["worker_pid"]
    run = lambda: host.probation(release.store.load(UPDATE), NEW, CANDIDATE_SHA, first, {}, now[0] + 60)  # noqa: E731
    if outcome is None:
        run()
    else:
        with pytest.raises(Failed, match=outcome):
            run()


def test_an_app_that_did_not_relaunch_in_time_does_not_undo_a_release(release, monkeypatch) -> None:
    _clock(monkeypatch)
    host = _live_host(release, shell=True)
    host.shell_handshake(release.store.load(UPDATE), NEW)
    assert "did not start again in time" in _log(release)
    assert not (release.layout.root / switch.SHELL_RELAUNCH).exists()


def test_a_history_that_cannot_be_written_does_not_hold_the_slot(release) -> None:
    release.host.fail["go_back_local"] = OSError("read-only file system")
    for _ in range(switch.COMMIT_ATTEMPTS - 1):
        with pytest.raises(CommitIncomplete):
            release.drive()
        assert release.phase is UpdatePhase.VERIFYING
    release.drive()
    assert release.phase is UpdatePhase.SUCCEEDED and release.pointer.version == NEW
    assert "history was not written" in release.host.recovery_line


# What an earlier update left ---------------------------------------------------


def test_an_update_whose_controller_is_gone_is_ended(release, monkeypatch) -> None:
    monkeypatch.setattr(switch, "controller_process", lambda store, record: None)
    (release.layout.root / "switching").write_text("{}")
    official_update.free_slot(release.store, release.host)
    assert release.phase is UpdatePhase.ABORTED and release.store.load_active() is None
    release.assert_nothing_left_closed()


def test_a_living_controller_keeps_the_slot(release, monkeypatch) -> None:
    monkeypatch.setattr(switch, "controller_process", lambda store, record: 4242)
    official_update.free_slot(release.store, release.host)
    assert release.phase is UpdatePhase.BUILDING


def test_a_switch_left_in_the_middle_is_finished(release, monkeypatch) -> None:
    monkeypatch.setattr(switch, "controller_process", lambda store, record: None)
    release.host.fail["probe_candidate"] = KeyboardInterrupt()
    with pytest.raises(KeyboardInterrupt):
        release.drive()
    assert release.phase is UpdatePhase.VERIFYING
    official_update.free_slot(release.store, _release_host(release))
    assert release.phase is UpdatePhase.SUCCEEDED and release.pointer.version == NEW


@pytest.mark.parametrize("damage", ["state", "active"])
def test_unreadable_records_are_set_aside(release, damage) -> None:
    path = release.store.root / (f"{UPDATE}/state.json" if damage == "state" else "active.json")
    path.write_text("{ not json")
    official_update.free_slot(release.store, release.host)
    active = release.store.load_active()
    assert active is None or active.request.update_id == UPDATE
    assert any(entry.name.startswith(".damaged-") for entry in release.store.root.iterdir())


# The repository every update is built from ---------------------------------------


def _git(repository, *arguments, **options):
    from openprogram.operations.self_update.official import repository as official

    return official.git_output(repository, *arguments, **options)


@pytest.fixture
def history(tmp_path):
    """A store whose line holds an official update and one commit of the owner's, with its backup."""
    from openprogram.host._platform.runtime_layout import Layout
    from openprogram.operations.self_update.official import repository

    layout = Layout(tmp_path / "runtime")
    layout.root.mkdir()
    repository._start_repository(layout.repo)
    tree = _git(layout.repo, "mktree", input="")
    who = {"GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@example.invalid"}
    seed = _git(layout.repo, "commit-tree", tree, "-m", "seed", env=who)
    blob = _git(layout.repo, "hash-object", "-w", "--stdin", input="official")
    official = _git(layout.repo, "commit-tree", _git(layout.repo, "mktree", input=f"100644 blob {blob}\tfile\n"), "-p", seed,
                    "-m", f"OpenProgram 1\n\nOfficial-Commit: {'d' * 40}", env=who)
    mine = _git(layout.repo, "commit-tree", tree, "-p", official, "-m", "mine", env=who)
    _git(layout.repo, "update-ref", "refs/heads/local", mine)
    backups = layout.root / "repo-backups"
    backups.mkdir()
    _git(layout.repo, "bundle", "create", str(backups / "1.bundle"), "refs/heads/local")
    return layout, official, mine


def _damage(layout) -> None:
    for path in (layout.repo / "objects").rglob("*"):
        if path.is_file():
            path.chmod(0o644)
            path.write_bytes(b"")


def test_a_sound_repository_is_left_alone(history) -> None:
    from openprogram.operations.self_update.official import repository

    assert repository.rebuild_if_damaged(history[0]) is None


def test_a_damaged_repository_comes_back_from_its_backup_with_the_owners_commits(history) -> None:
    from openprogram.operations.self_update.official import repository

    layout, official, mine = history
    _damage(layout)
    assert "1.bundle" in repository.rebuild_if_damaged(layout)
    assert _git(layout.repo, "rev-parse", "local") == mine and _git(layout.repo, "rev-parse", "release") == official
    assert repository.local_official(layout, "d" * 40) == official
    assert [path.name for path in layout.root.glob("repo.damaged-*")]


def test_without_a_readable_backup_the_line_starts_again(history) -> None:
    from openprogram.operations.self_update.official import repository

    layout, _, _ = history
    _damage(layout)
    (layout.root / "repo-backups" / "1.bundle").write_bytes(b"not a bundle")
    assert "starts again" in repository.rebuild_if_damaged(layout)
    assert _git(layout.repo, "rev-parse", "local") == _git(layout.repo, "rev-parse", "release")
    assert repository.rebuild_if_damaged(layout) is None, "what was rebuilt is sound"
