"""What retention keeps and removes."""
import json
import os
import threading
import time

import pytest

from openprogram.host._platform import runtime_layout
from openprogram.operations.self_update.versions import pointer, retention, store
from openprogram.operations.worker import runner
from openprogram.state.worktree.store import load_worktree, save_worktree
from openprogram.state.worktree.types import Worktree, WorktreeStatus
from tests.support.sealed_versions import BASE, make_layout, make_version, point_at

COMMIT = "a" * 40
DAY = 86400


@pytest.fixture
def layout(tmp_path):
    root = make_layout(tmp_path / "state" / "runtime")
    return root


@pytest.fixture
def state(layout):
    return layout.root.parent


def _committed(monkeypatch, *names):
    monkeypatch.setattr(store, "committed_versions", lambda _layout: set(names))


def _names(count):
    return [f"202611{day:02d}T000000Z-aaaaaaaaaaaa" for day in range(1, count + 1)]


def _write_update(state, name, phase, **request):
    directory = state / "self-updates" / name
    directory.mkdir(parents=True)
    (directory / "request.json").write_text(json.dumps(request))
    (directory / "state.json").write_text(json.dumps({"phase": phase}))
    return directory


def test_the_good_set_and_five_recent_are_kept(layout, state, monkeypatch):
    names = _names(10)
    for name in names:
        make_version(layout, name)
    point_at(layout, names[-1], last_good=names[-2], last_good_base=BASE, previous_good=names[0], previous_good_base=BASE)
    _committed(monkeypatch, *names)
    plan = retention.plan(layout, state)
    assert not plan.held
    assert set(plan.versions) == set(names[1:5])
    retention.run(layout, state)
    remaining = {item["id"] for item in store.list_versions(layout)}
    assert remaining == set(names) - set(names[1:5])
    assert not any(layout.trash.iterdir())


def test_nothing_is_touched_while_the_slot_is_held(layout, state, monkeypatch):
    names = _names(8)
    for name in names:
        make_version(layout, name)
    point_at(layout, names[-1])
    _committed(monkeypatch, *names)
    _write_update(state, "u1", "trial", candidate_version=names[0])
    unused = layout.toolchain / "old-lock"
    unused.mkdir(parents=True)
    os.utime(unused, (0, 0))
    plan = retention.run(layout, state)
    assert plan.held
    assert len(store.list_versions(layout)) == 8
    assert unused.is_dir()


def test_recent_boot_records_keep_a_version(layout, state, monkeypatch):
    names = _names(8)
    for name in names:
        make_version(layout, name)
    point_at(layout, names[-1])
    _committed(monkeypatch, *names)
    layout.boot.mkdir()
    layout.attempts(names[0]).write_text("1\n")
    assert names[0] not in retention.plan(layout, state).versions


def test_a_failed_candidate_goes_after_seven_days(layout, state, monkeypatch):
    make_version(layout, "failed")
    make_version(layout, "good")
    point_at(layout, "good")
    _committed(monkeypatch, "good")
    assert retention.plan(layout, state).versions == []
    later = time.time() + retention.FAILED_CANDIDATE_SECONDS + 1
    assert retention.plan(layout, state, now=later).versions == ["failed"]


def test_only_the_newest_three_candidates_are_kept(layout, state, monkeypatch):
    names = _names(12)
    for name in names:
        make_version(layout, name)
    point_at(layout, names[0], last_good=names[0], last_good_base=BASE)
    _committed(monkeypatch, names[0], names[5])
    (state / "self-updates").mkdir(parents=True)
    (state / "self-updates" / "queue.json").write_text(json.dumps({"schema": 1, "entries": [
        {"request": {"update_id": f"su_{name}", "candidate_version": name, "controller_version": names[0]}}
        for name in (names[1], names[-1])
    ]}))
    retention.run(layout, state)
    kept = {item["id"] for item in store.list_versions(layout)}
    # What a switch committed and what a waiting update needs stay beside the three.
    assert kept == {names[0], names[5], names[1], names[-1], *names[-4:-1]}


def test_a_candidate_goes_and_what_its_update_recorded_stays(layout, state, monkeypatch):
    """The diagnosis, the logs and the trial's evidence are read after the update ended."""
    names = _names(5)
    for name in names:
        make_version(layout, name)
    point_at(layout, names[-1])
    _committed(monkeypatch, names[-1])
    update = _write_update(state, "u1", "aborted", candidate_version=names[0], task="t1")
    records = [update / "request.json", update / "diagnosis" / "report.json", layout.trials / "u1" / "candidate.log",
               layout.attempts(names[0]), layout.recovery_log]
    for record in records[1:]:
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_text("kept")
    os.utime(layout.attempts(names[0]), (0, 0))
    assert retention.run(layout, state).versions == [names[0]]
    assert all(record.is_file() for record in records)


def test_what_builds_have_not_used_for_a_while_goes(layout, state, monkeypatch):
    make_version(layout, "good")
    point_at(layout, "good")
    _committed(monkeypatch, "good")
    quick, slow = {".staging-cut-short", "a-lock"}, {"build-home", "cache/npm", "cache/uv"}
    (layout.toolchain / "a-lock" / "node_modules").mkdir(parents=True)
    for name in quick | slow | {"cache"}:
        (layout.toolchain / name).mkdir(parents=True, exist_ok=True)
    for name in quick | slow | {"cache"}:
        os.utime(layout.toolchain / name, (1000, 1000))

    def due(days):
        return set(retention.idle_toolchain(layout, now=1000 + days * DAY))

    assert [due(2.9), due(3), due(29.9), due(30)] == [set(), quick, quick, quick | slow]
    os.utime(layout.toolchain / "a-lock")
    plan = retention.run(layout, state)
    assert set(plan.toolchain) == {".staging-cut-short"} | slow
    left = sorted(entry.relative_to(layout.toolchain).as_posix() for entry in layout.toolchain.rglob("*"))
    assert left == ["a-lock", "a-lock/node_modules", "cache"]
    assert plan.remaining == [] and not any(layout.trash.iterdir())


def test_a_store_that_never_built_has_no_toolchain(layout):
    assert retention.idle_toolchain(layout) == []


def test_the_worker_starts_without_waiting_for_the_removal(layout, state, monkeypatch, capsys):
    """Hundreds of thousands of files can be due, and channels and schedules start after this."""
    running, finish, passes = threading.Event(), threading.Event(), []

    def remove(of_layout, of_state):
        running.set()
        assert finish.wait(10)
        passes.append((of_layout, of_state))
        raise RuntimeError("the disk went away")

    monkeypatch.setattr(runtime_layout, "current_runtime", lambda: runtime_layout.CurrentRuntime(layout, "good"))
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(retention, "run", remove)
    runner._clean_finished_updates()
    assert running.wait(10) and passes == []
    finish.set()
    for thread in threading.enumerate():
        if thread.name == "version-cleanup":
            thread.join(10)
    assert passes == [(layout, state)]
    assert "old versions were not removed: RuntimeError: the disk went away" in capsys.readouterr().out


def test_unreferenced_bases_and_frontends_go(layout, state, monkeypatch):
    names = _names(7)
    for name in names[:-1]:
        make_version(layout, name)
    make_version(layout, names[-1], frontend="new")
    point_at(layout, names[-1])
    _committed(monkeypatch, *names)
    (layout.bases / "py3.11-aaaaaaaaaaaaaaaa").mkdir()
    old_frontend = layout.frontends / "abandoned.zip"
    old_frontend.write_bytes(b"")
    plan = retention.run(layout, state)
    assert plan.bases == ["py3.11-aaaaaaaaaaaaaaaa"]
    assert not (layout.bases / "py3.11-aaaaaaaaaaaaaaaa").exists()
    assert (layout.bases / BASE).is_dir()
    assert not old_frontend.exists()
    assert len(list(layout.frontends.iterdir())) == 2


def test_finished_work_goes_and_aborted_work_after_fourteen_days(layout, state, monkeypatch):
    make_version(layout, "good")
    point_at(layout, "good")
    _committed(monkeypatch, "good")
    for task in ("done", "failed", "open"):
        (layout.work / task).mkdir(parents=True)
    _write_update(state, "u1", "succeeded", task="done")
    _write_update(state, "u2", "aborted", task="failed")
    assert retention.plan(layout, state).work == ["done"]
    later = time.time() + retention.ABORTED_WORK_SECONDS + 1
    assert retention.plan(layout, state, now=later).work == ["done", "failed"]
    for task in ("done", "open"):
        save_worktree(Worktree(id=f"wt_{task}", source_repo=str(layout.repo), worktree_path=str(layout.work / task),
                               branch_name=task, base_ref="local", parent_session="s1"))
    retention.run(layout, state)
    assert not (layout.work / "done").exists()
    assert (layout.work / "open").is_dir()
    # The conversation that made it no longer works there.
    assert load_worktree("wt_done").status is WorktreeStatus.KEPT
    assert load_worktree("wt_open").status is WorktreeStatus.ACTIVE


def test_unknown_history_deletes_nothing(layout, state, monkeypatch):
    make_version(layout, "good")
    point_at(layout, "good")
    monkeypatch.setattr(store, "committed_versions", lambda _layout: None)
    assert retention.plan(layout, state).held


def test_a_version_a_waiting_update_needs_is_kept(layout, state, monkeypatch):
    names = _names(7)
    for name in names:
        make_version(layout, name)
    point_at(layout, names[-1])
    _committed(monkeypatch, *names)
    (state / "self-updates").mkdir(parents=True)
    (state / "self-updates" / "queue.json").write_text(json.dumps({"schema": 1, "entries": [
        {"request": {"update_id": "su_q", "candidate_version": names[0], "controller_version": names[-1]}},
    ]}))
    assert names[0] not in retention.plan(layout, state).versions


def test_the_version_an_open_app_loaded_is_kept(layout, state, monkeypatch):
    names = _names(7)
    for name in names:
        make_version(layout, name)
    point_at(layout, names[-1])
    _committed(monkeypatch, *names)
    (layout.root / "shell.json").write_text(json.dumps({"pid": os.getpid(), "versionId": names[0]}))
    assert names[0] not in retention.plan(layout, state).versions
    (layout.root / "shell.json").write_text(json.dumps({"pid": 2 ** 22 + 1, "versionId": names[0]}))
    assert names[0] in retention.plan(layout, state).versions


def test_retention_excludes_builds_from_plan_through_discard(layout, state, monkeypatch):
    make_version(layout, "current")
    point_at(layout, "current")
    _committed(monkeypatch, "current")
    orphan = layout.bases / "py3.11-aaaaaaaaaaaaaaaa"
    orphan.mkdir()
    checked = []
    plan, discard = retention.plan, retention._discard

    def check_plan(*args, **kwargs):
        with store.build_lock(layout, wait=False) as acquired:
            checked.append(("plan", acquired))
        return plan(*args, **kwargs)

    def check_discard(*args):
        with store.build_lock(layout, wait=False) as acquired:
            checked.append(("discard", acquired))
        return discard(*args)

    monkeypatch.setattr(retention, "plan", check_plan)
    monkeypatch.setattr(retention, "_discard", check_discard)
    assert retention.run(layout, state).bases == [orphan.name]
    assert checked == [("plan", False), ("discard", False)]


def test_cancelling_a_build_releases_only_its_own_installation(layout, state, monkeypatch):
    make_version(layout, "current")
    point_at(layout, "current")
    other = make_layout(state / "other")
    make_version(other, "current")
    point_at(other, "current")
    _committed(monkeypatch, "current")
    with pytest.raises(KeyboardInterrupt):
        with store.build_lock(layout), store.build_lock(layout):
            assert retention.run(layout, state).held
            assert not retention.run(other, state).held
            raise KeyboardInterrupt
    assert not retention.run(layout, state).held
