"""``openprogram versions restore-data``: read-only files, a restore that fails, and a killed worker."""
import importlib.util
import sqlite3

import pytest

from tests.support.sealed_versions import REPOSITORY

_spec = importlib.util.spec_from_file_location(
    "bootstrap_versions_restore", REPOSITORY / "scripts/release/bootstrap/versions.py")
versions_tool = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(versions_tool)


@pytest.fixture
def state(tmp_path):
    (tmp_path / "state" / "runtime").mkdir(parents=True)
    return tmp_path / "state"


def _a_backup(state, files):
    for name, content in files.items():
        for folder, value in ((state / "backups" / "pre-switch-u1", content), (state, f"live {name}")):
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            (folder / name).write_text(value)
    return state / "backups" / "pre-switch-u1"


def test_restore_data_replaces_read_only_files(state):
    """Git writes its objects read-only, and the memory folder is a Git repository."""
    backup = _a_backup(state, {"config.json": "old", "memory/.git/objects/62/ba73": "object", "projects/p.json": "old"})
    for folder in (backup, state):
        (folder / "memory/.git/objects/62/ba73").chmod(0o444)

    assert versions_tool.main(["--root", str(state / "runtime"), "restore-data", "pre-switch-u1"]) == 0

    assert (state / "config.json").read_text() == (state / "projects/p.json").read_text() == "old"
    assert (state / "memory/.git/objects/62/ba73").read_text() == "object"
    safety = next((state / "backups").glob("before-restore-*"))
    assert (safety / "memory/.git/objects/62/ba73").read_text().startswith("live")
    assert not list(state.rglob("*.tmp"))


def test_a_restore_that_fails_leaves_the_data_as_it_was_and_starts_the_worker(state, monkeypatch, capsys):
    backup = _a_backup(state, {"a.json": "old", "z.json": "old"})
    (backup / "new.json").write_text("only in the backup")
    (backup / "new.json").chmod(0o444)
    for folder, value in ((backup, "old"), (state, "live")):
        database = sqlite3.connect(folder / "b.db")
        database.execute("create table t (v)")
        database.execute("insert into t values (?)", (value,))
        database.commit()
        database.close()
    copy, started = versions_tool.shutil.copy2, []

    def refuse_the_last(source, target):
        if "pre-switch-u1" in str(source) and str(source).endswith("z.json"):
            raise PermissionError(13, "Permission denied", str(source))
        return copy(source, target)

    monkeypatch.setattr(versions_tool.shutil, "copy2", refuse_the_last)
    monkeypatch.setattr(versions_tool, "BUSY_SECONDS", 0)
    monkeypatch.setattr(versions_tool, "_start_worker", lambda root, state: started.append(root) or True)

    assert versions_tool.main(["--root", str(state / "runtime"), "restore-data", "pre-switch-u1"]) == 1

    assert started == [state / "runtime"]
    assert (state / "a.json").read_text() == "live a.json" and (state / "z.json").read_text() == "live z.json"
    assert not (state / "new.json").exists()
    live = sqlite3.connect(state / "b.db")
    assert live.execute("select v from t").fetchall() == [("live",)]
    live.close()
    safety = next((state / "backups").glob("before-restore-*"))
    assert str(safety) in capsys.readouterr().err


@pytest.mark.parametrize("name", ["usage.db", "conversations/c/record.sqlite"])
def test_restore_data_keeps_what_a_killed_worker_left_in_the_write_ahead_log(state, tmp_path, name):
    backup = _a_backup(state, {})
    lists = [state / f"{made}{suffix}" for made in ("catalog.sqlite", "search.sqlite") for suffix in ("", "-wal", "-shm")]
    for path in lists:
        path.write_text("newer than the backup")
    for folder in (backup, tmp_path, state):
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
    for folder, value in ((backup, "old"), (tmp_path, "live")):
        database = sqlite3.connect(folder / name)
        database.execute("pragma journal_mode = wal")
        database.execute("create table t (v)")
        database.execute("insert into t values (?)", (value,))
        database.commit()
        if folder == tmp_path:  # Copied while it is open, as a worker that was killed leaves it.
            for suffix in ("", "-wal"):
                (state / f"{name}{suffix}").write_bytes((tmp_path / f"{name}{suffix}").read_bytes())
        database.close()

    assert versions_tool.main(["--root", str(state / "runtime"), "restore-data", "pre-switch-u1"]) == 0

    safety = next((state / "backups").glob("before-restore-*"))
    for folder, value in ((state, "old"), (safety, "live")):
        database = sqlite3.connect(folder / name)
        assert database.execute("select v from t").fetchall() == [(value,)]
        database.close()
    assert not any(path.exists() for path in lists), "the worker makes the lists again from what was restored"

    safety.rename(safety.with_name("before-restore-earlier"))
    assert versions_tool.main(["--root", str(state / "runtime"), "restore-data", "before-restore-earlier"]) == 0
    database = sqlite3.connect(state / name)
    assert database.execute("select v from t").fetchall() == [("live",)], "a restore can be taken back"
    database.close()
