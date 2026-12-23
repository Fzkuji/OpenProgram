"""One ``project.json`` for each project: no change is lost, and none is mixed with another's.

The worker, the CLI and agent subprocesses all read, change and write
projects. A file that cannot be read is kept for recovery, a failed read is
no empty project, and writers in different processes keep each other's
changes. Reading takes no lock.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from openprogram.state.store.catalog import open_catalog
from openprogram.state.store.project import project_store as projects, registry
from openprogram.state.store.session.files.session_lock import registry_file_lock
from openprogram.state.store.session.session_store import SessionStore

REPO_ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture
def state(tmp_path, monkeypatch) -> Path:
    state = tmp_path / ".openprogram"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    return state


def _project(tmp_path: Path, name: str) -> projects.Project:
    (tmp_path / name).mkdir(exist_ok=True)
    return projects.resolve_project(tmp_path / name, name=name)


def _file(state: Path, project_id: str) -> Path:
    return state / "projects" / project_id / "project.json"


def _publish(path: Path, value: object) -> None:
    """Replace a file as another process does: with a whole new one."""
    temporary = path.with_name(path.name + ".other")
    temporary.write_text(json.dumps(value), encoding="utf-8")
    os.replace(temporary, path)


def _everything_below(folder: Path) -> dict[str, tuple[int, int, int]]:
    return {str(path.relative_to(folder)): (info.st_ino, info.st_size, info.st_mtime_ns)
            for path in folder.rglob("*") if path.is_file() for info in (path.stat(),)}


def test_a_project_has_one_file_and_no_other_project_is_in_it(state, tmp_path):
    a, b = _project(tmp_path, "a"), _project(tmp_path, "b")
    before = _file(state, b.id).read_bytes()
    projects.update_project(a.id, {"name": "Renamed"})
    assert json.loads(_file(state, a.id).read_text(encoding="utf-8"))["name"] == "Renamed"
    assert _file(state, b.id).read_bytes() == before
    assert not list((state / "projects").glob("*.json"))
    assert "session_ids" not in json.loads(before)


def test_moving_a_conversation_changes_one_field_one_row_and_no_file(state, tmp_path, monkeypatch):
    """However many projects and conversations there are."""
    made = [_project(tmp_path, f"p{number}") for number in range(20)]
    store = SessionStore(state / "projects")
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: store)
    try:
        for number in range(40):
            store.create_session(f"s{number}", "main", project_id=made[number % 10].id, title=f"t{number}")
            store.append_message(f"s{number}", {"id": f"u{number}", "role": "user", "content": "hi"})
        folder = store._session_dir("s3")
        (folder / "files").mkdir(exist_ok=True)
        (folder / "files" / "note.txt").write_text("kept", encoding="utf-8")
        conversation = store._open("s3")[1]
        catalog = store.catalog
        facts = "SELECT * FROM conversation ORDER BY id"
        rows = {row["id"]: dict(row) for row in catalog.ask(lambda db: [dict(zip([c[0] for c in found.description], line))
                                                                       for found in (db.execute(facts),) for line in found])}
        items = conversation.ask(lambda db: {(s, k): v for s, k, v in db.execute("SELECT space, key, value FROM item")})
        nodes = conversation.ask(lambda db: list(db.execute("SELECT * FROM node ORDER BY n")))
        files = {path: facts for path, facts in _everything_below(state).items() if "sqlite" not in path}

        assert store.move_session("s3", made[15].id)["moved"]

        after = conversation.ask(lambda db: {(s, k): v for s, k, v in db.execute("SELECT space, key, value FROM item")})
        assert {key for key in items.keys() | after.keys() if items.get(key) != after.get(key)} == {("field", "project")}
        assert conversation.ask(lambda db: list(db.execute("SELECT * FROM node ORDER BY n"))) == nodes
        now = {row["id"]: dict(row) for row in catalog.ask(lambda db: [dict(zip([c[0] for c in found.description], line))
                                                                      for found in (db.execute(facts),) for line in found])}
        assert {id for id in rows if rows[id] != now[id]} == {"s3"}
        assert {key for key, value in rows["s3"].items() if now["s3"][key] != value} <= {"project", "size", "stamp", "changed"}
        assert {path: facts for path, facts in _everything_below(state).items() if "sqlite" not in path} == files
        assert store._session_dir("s3") == folder
        assert projects.conversation_ids(made[15].id) == ["s3"]
        assert "s3" not in projects.conversation_ids(made[3].id)
    finally:
        store.close()


def test_two_processes_that_change_two_projects_lose_neither_change(state, tmp_path):
    """Each writes its own project many times, and both write one more they share."""
    a, b, shared = (_project(tmp_path, name) for name in ("a", "b", "shared"))
    script = textwrap.dedent(
        """
        import sys
        from openprogram.state.store.project import project_store as projects, registry
        own, shared, tag, count = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
        for index in range(count):
            projects.update_project(own, {"name": f"{tag}-{index}"})
            with registry.changing():
                found = registry.row(shared)
                registry.save({**found, "noted": [*found.get("noted", []), f"{tag}-{index}"]})
        """
    )
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "PYTHONPATH": str(REPO_ROOT)}
    env.pop("OPENPROGRAM_PROFILE", None)
    children = [subprocess.Popen([sys.executable, "-c", script, own.id, shared.id, tag, "20"], cwd=REPO_ROOT, env=env)
                for own, tag in ((a, "a"), (b, "b"))]
    assert [child.wait(timeout=60) for child in children] == [0, 0]
    assert (projects.get_project(a.id).name, projects.get_project(b.id).name) == ("a-19", "b-19")
    noted = json.loads(_file(state, shared.id).read_text(encoding="utf-8"))["noted"]
    assert sorted(noted) == sorted(f"{tag}-{index}" for tag in "ab" for index in range(20))
    assert not list((state / "projects").rglob("*.unreadable-*"))


def test_an_unreadable_file_is_kept_and_costs_only_its_project(state, tmp_path):
    a, b = _project(tmp_path, "a"), _project(tmp_path, "b")
    path = _file(state, a.id)
    half = path.read_bytes()[:20]
    path.write_bytes(half)
    assert projects.get_project(a.id) is None
    assert [project.id for project in projects.list_projects() if not project.is_default] == [b.id]
    kept = list(path.parent.glob("project.json.unreadable-*"))
    assert [found.read_bytes() for found in kept] == [half] and not path.exists()


def test_a_file_replaced_before_the_lock_is_not_set_aside(state, tmp_path, monkeypatch):
    from contextlib import contextmanager

    path = _file(state, _project(tmp_path, "a").id)
    good = json.loads(path.read_text(encoding="utf-8"))
    path.write_text("[1, 2]", encoding="utf-8")
    real = registry.changing

    @contextmanager
    def another_was_first():
        _publish(path, good)
        with real():
            yield

    monkeypatch.setattr(registry, "changing", another_was_first)
    assert registry.row(good["id"])["name"] == "a"
    assert not list(path.parent.glob("*.unreadable-*"))


def test_a_failed_read_writes_nothing(state, tmp_path, monkeypatch):
    project = _project(tmp_path, "a")
    path = _file(state, project.id)
    original = path.read_bytes()
    real = Path.read_bytes

    def failing(self):
        if self == path:
            raise PermissionError("synthetic read failure")
        return real(self)

    registry._read.clear()
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", failing)
        with pytest.raises(projects.ProjectStoreError):
            projects.update_project(project.id, {"name": "b"})
        with pytest.raises(projects.ProjectStoreError):
            projects.list_projects()
    assert path.read_bytes() == original


def test_a_reader_waits_for_nobody(state, tmp_path):
    project = _project(tmp_path, "a")
    with registry_file_lock(state / "projects", "projects-registry"):
        started = time.monotonic()
        assert projects.get_project(project.id).name == "a"
        assert project.id in [found.id for found in projects.list_projects()]
        assert time.monotonic() - started < 1.0


def test_a_change_of_another_process_is_seen(state, tmp_path):
    project = _project(tmp_path, "a")
    path = _file(state, project.id)
    known = json.loads(path.read_text(encoding="utf-8"))
    _publish(path, {**known, "name": "b"})
    assert projects.get_project(project.id).name == "b"
    # Written in place, with the same size and time: a file this young is read again.
    before = path.stat()
    path.write_text(path.read_text(encoding="utf-8").replace('"b"', '"c"'), encoding="utf-8")
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert projects.get_project(project.id).name == "c"
    path.unlink()
    assert projects.get_project(project.id) is None


def test_a_settled_file_is_read_once_and_what_it_held_is_nobodys(state, tmp_path, monkeypatch):
    project = _project(tmp_path, "a")
    old = time.time_ns() - 60 * 1_000_000_000
    os.utime(_file(state, project.id), ns=(old, old))
    registry._read.clear()
    loads = []
    real = registry._load
    monkeypatch.setattr(registry, "_load", lambda path: loads.append(path) or real(path))
    for _ in range(20):
        projects.get_project(project.id).name = "mine"
    assert projects.get_project(project.id).name == "a"
    assert len(loads) == 1


def test_an_id_does_not_lead_out_of_the_projects(state, tmp_path):
    (state / "project.json").write_text('{"name": "outside"}', encoding="utf-8")
    for id in ("..", "../projects", "", ".trash", "a/b", "a\\b", "a\0b", None):
        assert registry.row(id) is None


def test_what_a_newer_version_keeps_in_the_file_stays(state, tmp_path):
    project = _project(tmp_path, "a")
    path = _file(state, project.id)
    _publish(path, {**json.loads(path.read_text(encoding="utf-8")), "colour": "green"})
    projects.update_project(project.id, {"name": "b"})
    assert json.loads(path.read_text(encoding="utf-8"))["colour"] == "green"


def test_the_catalog_has_the_projects(state, tmp_path):
    from openprogram.state.store.record import open_record
    open_record("s1", create=True, root=state / "conversations").close()
    project = _project(tmp_path, "a")
    projects.update_project(project.id, {"name": "b"})
    named = open_catalog(state / "conversations").ask(lambda db: dict(db.execute("SELECT id, facts FROM project")))
    assert json.loads(named[project.id])["name"] == "b"
