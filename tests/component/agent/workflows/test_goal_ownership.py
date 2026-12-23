from __future__ import annotations

import importlib
import subprocess
import sys
import time

import pytest

from openprogram.runtime.context.session_database import SessionDB


def test_ownership_is_shared_across_processes_and_released(tmp_path):
    from openprogram.programs.tools.planning.goal.ownership import goal_owner

    db = SessionDB(tmp_path / "sessions")
    script = (
        "import sys; from openprogram.runtime.context.session_database import SessionDB; "
        "from openprogram.programs.tools.planning.goal.ownership import goal_owner\n"
        "with goal_owner(SessionDB(sys.argv[1]), 's') as owned: print(owned)\n"
    )

    def probe():
        return subprocess.run(
            [sys.executable, "-c", script, str(db.root_path)],
            text=True,
            capture_output=True,
            timeout=10,
            check=True,
        ).stdout.strip()

    with goal_owner(db, "s"):
        assert probe() == "False"
    # A store that opens clears idle lock files off-thread and holds each one
    # for an instant while it does, so the released lock is asked for again.
    assert "True" in {probe() for _ in range(5)}


def test_live_goal_owner_survives_sibling_startup(tmp_path, monkeypatch):
    import openprogram.programs.tools.planning.goal as goal_pkg
    from openprogram.runtime.execution.projections.dag import reconcile_interrupted_runs

    db = SessionDB(tmp_path / "sessions")
    db.create_session("s", "main")
    monkeypatch.setattr(goal_pkg, "_db", lambda: db)
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr(goal_pkg, "_emit_goal_update", lambda *_a, **_k: None)
    goal_pkg.save_goal("s", {"text": "task", "status": "running", "version": 0})
    db.update_session("s", status="running")
    ownership = importlib.import_module("openprogram.programs.tools.planning.goal.ownership")
    with ownership.goal_owner(db, "s") as acquired:
        assert acquired
        assert reconcile_interrupted_runs() == 0
        assert goal_pkg.load_goal("s")["status"] == "running"
        assert db.get_session("s")["status"] == "running"
        with ownership.goal_owner(SessionDB(tmp_path / "sessions"), "s") as second:
            assert not second
    assert reconcile_interrupted_runs() == 2
    assert goal_pkg.load_goal("s")["status"] == "paused_recoverable"


@pytest.mark.timeout(15)
def test_abrupt_owner_exit_releases_lock(tmp_path):
    from openprogram.programs.tools.planning.goal.ownership import goal_owner

    db = SessionDB(tmp_path / "sessions")
    script = (
        "import sys; from openprogram.runtime.context.session_database import SessionDB; "
        "from openprogram.programs.tools.planning.goal.ownership import goal_owner\n"
        "with goal_owner(SessionDB(sys.argv[1]), 's') as owned:\n"
        " print(owned, flush=True)\n"
        " sys.stdin.read()\n"
    )
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(db.root_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "True"
        with goal_owner(db, "s") as acquired:
            assert not acquired
        process.kill()
        process.wait(timeout=5)
        # A virtual environment's python.exe on Windows only starts the
        # interpreter, which ends just after it.
        deadline = time.monotonic() + 5
        while True:
            with goal_owner(db, "s") as acquired:
                if acquired or time.monotonic() >= deadline:
                    break
            time.sleep(0.05)
        assert acquired
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        process.stdin.close()
        process.stdout.close()


def test_an_open_refused_during_a_removal_is_tried_again(tmp_path, monkeypatch):
    """Windows refuses to open a lock file that is being removed."""
    from pathlib import Path

    from openprogram.host._platform import filesystem
    from openprogram.programs.tools.planning.goal.ownership import goal_owner
    from openprogram.state.store.session.files import session_lock

    db = SessionDB(tmp_path / "sessions")
    monkeypatch.setattr(filesystem, "is_sharing_violation", lambda error: isinstance(error, PermissionError))
    refused = []
    path_open = Path.open

    def flaky(self, *args, **kwargs):
        if self.suffix == ".lock" and self not in refused:
            refused.append(self)
            raise PermissionError(13, "Permission denied", str(self))
        return path_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", flaky)
    with goal_owner(db, "s") as owned:
        assert owned
    with session_lock.registry_file_lock(tmp_path, "registry"):
        pass
    assert len(refused) == 2

    def flaky_builtin(path, *args, **kwargs):
        if path not in refused:
            refused.append(path)
            raise PermissionError(13, "Permission denied", str(path))
        return open(path, *args, **kwargs)

    monkeypatch.setattr(session_lock, "open", flaky_builtin, raising=False)
    with session_lock.session_interprocess_lock("conversation", root=tmp_path / "locks"):
        pass
    assert len(refused) == 3
