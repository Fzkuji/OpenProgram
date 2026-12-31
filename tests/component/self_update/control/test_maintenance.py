from __future__ import annotations

import os
from pathlib import Path
import threading
import time

import pytest

from openprogram.runtime.conversation import turn_runtime as D
from openprogram.runtime.agent.turns import request as agent_turn_request
from openprogram.operations.self_update import SelfUpdateStore, UpdatePhase, UpdateRequest
from openprogram.operations.self_update.control.maintenance import enter_maintenance
from openprogram.operations.self_update.control.maintenance import leave_maintenance
from openprogram.operations.self_update.control.maintenance import maintenance_blocks
from openprogram.operations.self_update.control.maintenance import turn_admission


def _ready(profile: Path, monkeypatch) -> None:
    from openprogram.state import paths

    monkeypatch.setattr(paths, "get_state_dir", lambda: profile)
    store = SelfUpdateStore()
    store.create(
        UpdateRequest(
            update_id="su_maintenance",
            session_id="session-1",
            origin_turn_id="turn-1",
            origin_assistant_id="turn-1_reply",
            agent_id="main",
            repo=os.path.abspath("/tmp/OpenProgram"),
            worktree_id="wt_candidate",
            base_sha="1" * 40,
            candidate_sha="2" * 40,
            changed_paths=("openprogram/feature.py",),
            pre_update_evidence=("git-status:clean",),
            goal="Add behavior",
            assertions=("Behavior works",),
        )
    )
    store.transition("su_maintenance", UpdatePhase.BUILDING)
    store.transition("su_maintenance", UpdatePhase.READY)
    store.transition("su_maintenance", UpdatePhase.ACTIVATING)


def _marker_of_an_older_version(update_id="su_maintenance") -> None:
    """A marker as versions before the version store wrote it: without a deadline."""
    store = SelfUpdateStore()
    store._write_json(store.root / "maintenance.json", {"schema": 1, "update_id": update_id, "entered_at": time.time()})


def test_maintenance_is_idempotent_and_owner_scoped(tmp_path, monkeypatch) -> None:
    profile = tmp_path / "profile"
    _ready(profile, monkeypatch)

    enter_maintenance("su_maintenance", deadline=time.time() + 60)
    enter_maintenance("su_maintenance", deadline=time.time() + 60)

    marker = profile / "self-updates" / "maintenance.json"
    assert os.name == "nt" or marker.stat().st_mode & 0o777 == 0o600
    assert maintenance_blocks("web") is True
    assert maintenance_blocks("self_update_verify") is False

    leave_maintenance("su_maintenance")
    assert marker.exists() is False
    assert maintenance_blocks("web") is False


def test_dispatcher_rejects_new_turn_without_persisting_it(tmp_path, monkeypatch) -> None:
    profile = tmp_path / "profile"
    _ready(profile, monkeypatch)
    _marker_of_an_older_version()
    monkeypatch.setattr(
        D,
        "_run_loop_blocking",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("model must not run")),
    )
    events: list[dict] = []
    request = agent_turn_request.TurnRequest(
        session_id="new-session",
        user_text="start work",
        agent_id="main",
        source="web",
    )

    result = D._process_turn_once(request, on_event=events.append)

    assert result.failed is True
    assert result.error_reason == "SELF_UPDATE_MAINTENANCE"
    assert events[-1]["data"]["reason_code"] == "SELF_UPDATE_MAINTENANCE"
    assert "did not run" in result.error and "approved update" not in result.error


def test_maintenance_symlink_fails_closed(tmp_path, monkeypatch) -> None:
    profile = tmp_path / "profile"
    _ready(profile, monkeypatch)
    marker = profile / "self-updates" / "maintenance.json"
    marker.symlink_to(tmp_path / "missing")

    assert maintenance_blocks("web") is True
    with pytest.raises(RuntimeError, match="symbolic link"):
        enter_maintenance("su_maintenance", deadline=time.time() + 60)


def test_new_update_cannot_replace_terminal_maintenance_owner(tmp_path, monkeypatch):
    from dataclasses import replace
    from openprogram.operations.self_update.types import ActiveUpdateError
    _ready(tmp_path / "profile", monkeypatch)
    store = SelfUpdateStore()
    request = store.load("su_maintenance").request
    _marker_of_an_older_version(request.update_id)
    store.transition(request.update_id, UpdatePhase.ABORTED)
    assert store.load_active() is None
    with pytest.raises(ActiveUpdateError, match="maintenance"):
        store.create(replace(request, update_id="su_next"))
    assert not (store.root / "su_next").exists()


def test_maintenance_cannot_enter_during_turn_admission(tmp_path, monkeypatch) -> None:
    profile = tmp_path / "profile"
    _ready(profile, monkeypatch)
    started = threading.Event()
    entered = threading.Event()

    def enter() -> None:
        started.set()
        enter_maintenance("su_maintenance", deadline=time.time() + 60)
        entered.set()

    with turn_admission("web") as admitted:
        assert admitted is True
        thread = threading.Thread(target=enter)
        thread.start()
        assert started.wait(1)
        assert not entered.wait(0.05)
    thread.join(timeout=2)
    assert entered.is_set()
    with turn_admission("web") as admitted:
        assert admitted is False


def test_dispatcher_marks_running_before_maintenance_can_enter(tmp_path, monkeypatch) -> None:
    from openprogram.runtime.context.session_database import SessionDB

    profile = tmp_path / "profile"
    _ready(profile, monkeypatch)
    db = SessionDB(tmp_path / "sessions")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr("openprogram.state.store.default_store", lambda: db)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: db)
    prepared = threading.Event()
    release_prepare = threading.Event()
    release_loop = threading.Event()
    entered = threading.Event()
    errors: list[BaseException] = []
    original_prepare = D.prepare_turn

    def prepare(**kwargs):
        result = original_prepare(**kwargs)
        prepared.set()
        assert release_prepare.wait(5)
        return result

    def loop(**_kwargs):
        assert release_loop.wait(5)
        return "done", {}, []

    def run_turn():
        try:
            D._process_turn_once(agent_turn_request.TurnRequest(
                session_id="foreground", user_text="work", agent_id="main", source="web",
            ))
        except BaseException as exc:
            errors.append(exc)

    def enter():
        enter_maintenance("su_maintenance", deadline=time.time() + 60)
        entered.set()

    monkeypatch.setattr(D, "prepare_turn", prepare)
    monkeypatch.setattr(D, "_run_loop_blocking", loop)
    turn = threading.Thread(target=run_turn)
    maintenance = threading.Thread(target=enter)
    turn.start()
    try:
        assert prepared.wait(5)
        maintenance.start()
        assert not entered.wait(0.05)
        release_prepare.set()
        assert entered.wait(5)
        assert db.get_session("foreground")["status"] == "running"
    finally:
        release_prepare.set()
        release_loop.set()
        turn.join(timeout=5)
        if maintenance.ident is not None:
            maintenance.join(timeout=5)
    assert not errors
