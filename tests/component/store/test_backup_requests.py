"""Backups in the App: listed, made by schedule, and restored by the worker that starts next."""
from __future__ import annotations

import errno
import io
import os
import sqlite3
import tarfile
import threading
import time
from pathlib import Path

import pytest

from openprogram.operations import backup
from openprogram.operations import backup_requests as requests


@pytest.fixture()
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    state = home / ".openprogram"
    (state / "commands").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OPENPROGRAM_PROFILE", raising=False)
    import openprogram.state.paths as paths

    monkeypatch.setattr(paths, "_root_mode_checked", set())
    (state / "commands" / "a.json").write_text('{"id": 1}', encoding="utf-8")
    return state


@pytest.fixture()
def client(state: Path, monkeypatch: pytest.MonkeyPatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.routes.settings import backups as routes

    monkeypatch.setattr(routes, "require_owner", lambda _request: None)
    app = FastAPI()
    routes.register(app)
    return TestClient(app)


def _age(state: Path, name: str, seconds: float) -> None:
    moment = time.time() - seconds
    os.utime(state / "backups" / name, (moment, moment))


def test_the_next_worker_restores_and_says_so_once(state):
    made = requests.create()
    (state / "commands" / "a.json").write_text('{"id": 2}', encoding="utf-8")
    request_id = requests.request_restore(made["name"])
    assert requests.pending_restore() == request_id
    assert '"id": 2' in (state / "commands" / "a.json").read_text(encoding="utf-8"), "nothing changes before the restart"

    result = requests.apply_requested_restore()

    assert result["ok"] and result["id"] == request_id
    assert '"id": 1' in (state / "commands" / "a.json").read_text(encoding="utf-8")
    assert requests.last_restore() == result
    assert result["safety"] in [row["name"] for row in requests.list_backups() if row["kind"] == "pre-restore"]
    assert requests.pending_restore() is None
    assert requests.apply_requested_restore() is None


@pytest.mark.parametrize("ends_in, restored", [
    ("create_backup", False), ("_publish_restored", False), ("discard", True), ("_index_restored", True)])
def test_a_worker_that_ends_during_a_restore_has_the_next_one_say_so(state, monkeypatch, ends_in, restored):
    """The page that asked waits for the outcome of its request, whichever moment the worker is ended at."""
    from openprogram.operations.worker import runner

    archive = requests.create()["name"]
    (state / "commands" / "a.json").write_text('{"id": 2}', encoding="utf-8")
    request_id = requests.request_restore(archive)

    def killed(*_args, **_options):
        assert (state / requests.RUNNING_FILE).exists(), "the desktop App sees that a restore runs"
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(backup._RestoreJournal if ends_in == "discard" else backup, ends_in, killed)
        patch.setattr(backup, "_reverse", killed)     # a process that is killed puts nothing back
        with pytest.raises(SystemExit):
            requests.apply_requested_restore()
    assert requests.last_restore() is None and requests.pending_restore() is None

    runner._restore_if_requested()

    said = requests.last_restore()
    assert said["id"] == request_id and said["ok"] is restored and said["finished_at"]
    assert restored or said["code"] == "interrupted" and said["error"] and said["previous_state"] is True
    assert ("safety" in said) is (ends_in != "create_backup")
    assert f'"id": {1 if restored else 2}' in (state / "commands" / "a.json").read_text(encoding="utf-8")
    assert not (state / requests.RUNNING_FILE).exists()
    assert requests.apply_requested_restore() is None and requests.last_restore() == said


def test_a_request_left_long_ago_is_dropped(state, monkeypatch):
    requests.request_restore(requests.create()["name"])
    (state / "commands" / "a.json").write_text('{"id": 2}', encoding="utf-8")
    now = time.time()
    monkeypatch.setattr(requests.time, "time", lambda: now + requests.REQUEST_VALID_SECONDS + 5)
    assert requests.apply_requested_restore() is None
    assert '"id": 2' in (state / "commands" / "a.json").read_text(encoding="utf-8")
    assert requests.pending_restore() is None


def test_a_failed_restore_is_reported_and_leaves_the_state(state):
    made = requests.create()
    requests.request_restore(made["name"])
    (state / "backups" / made["name"]).write_bytes(b"cut short")
    (state / "commands" / "a.json").write_text('{"id": 2}', encoding="utf-8")
    result = requests.apply_requested_restore()
    assert result["ok"] is False and result["error"] and result["previous_state"] is True
    assert '"id": 2' in (state / "commands" / "a.json").read_text(encoding="utf-8")


@pytest.mark.parametrize("name", ["../config.json", "a.zip", "..\\x.tar.gz", "", "/etc/x.tar.gz", "missing.tar.gz"])
def test_only_archives_of_the_backups_directory_are_named(state, name):
    with pytest.raises(requests.BackupError) as refused:
        requests.archive_path(name)
    assert refused.value.code == "not_found"


def test_kinds_come_from_the_names(state):
    requests.create()
    requests.create(include_credentials=True)
    requests.create(label="auto")
    assert sorted(row["kind"] for row in requests.list_backups()) == ["auto", "manual", "with-keys"]


def test_an_automatic_backup_waits_a_day_for_running_tasks_to_end(state, monkeypatch):
    from openprogram.state.settings import setting_value

    assert setting_value(requests.SCHEDULE_SETTING) == "weekly", "without being asked for"
    working = {"value": True}
    monkeypatch.setattr(requests, "_is_working", lambda: working["value"])
    now = time.time()
    monkeypatch.setattr(requests, "_loaded_at", now)
    assert requests.take_due_backup(now) is None

    assert requests.take_due_backup(now + requests.WAIT_FOR_IDLE_SECONDS)["kind"] == "auto"
    working["value"] = False
    assert requests.take_due_backup(now + 6 * 86_400) is None
    assert requests.take_due_backup(now + 8 * 86_400)["kind"] == "auto"


def test_automatic_backups_follow_the_setting_and_keep_two(state, monkeypatch):
    schedule = {"value": "off"}
    monkeypatch.setattr("openprogram.state.settings.setting_value", lambda _key: schedule["value"])
    mine = requests.create()
    _age(state, mine["name"], 90 * 86_400)
    assert requests.take_due_backup() is None

    schedule["value"] = "daily"
    first = requests.take_due_backup()
    assert first["kind"] == "auto"
    assert requests.take_due_backup() is None, "one a day"
    for day in range(1, 7):
        copy = state / "backups" / f"default-auto-2026010{day}-000000.tar.gz"
        copy.write_bytes(b"x")
        _age(state, copy.name, day * 86_400)
    # Under a name of an earlier day: the next one is made within the same second here.
    earlier = state / "backups" / "default-auto-20260107-000000.tar.gz"
    (state / "backups" / first["name"]).rename(earlier)
    _age(state, earlier.name, 7 * 86_400)
    # The newest automatic one is a day old: another is due, and only two stay.
    assert requests.take_due_backup()["kind"] == "auto"
    kinds = [row["kind"] for row in requests.list_backups()]
    assert kinds.count("auto") == requests.AUTOMATIC_KEPT
    assert mine["name"] in [row["name"] for row in requests.list_backups()], "a person's own backup stays"


def test_an_automatic_backup_that_failed_is_not_repeated_at_every_look(state, monkeypatch):
    monkeypatch.setattr("openprogram.state.settings.setting_value", lambda _key: "daily")
    whole = backup.create_backup
    tried = []

    def full(**_options):
        tried.append(1)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(backup, "create_backup", full)
    with pytest.raises(requests.BackupError) as failed:
        requests.take_due_backup()
    assert failed.value.code == "disk_full" and requests.last_backup()["kind"] == "auto"
    assert requests.take_due_backup() is None and len(tried) == 1
    monkeypatch.setattr(backup, "create_backup", whole)
    # One that a person asks for is not held back, and is not the automatic one.
    requests.create()
    assert requests.take_due_backup()["kind"] == "auto"


@pytest.mark.parametrize("failure, code", [
    (lambda state: OSError(errno.ENOSPC, "No space left on device"), "disk_full"),
    (lambda state: PermissionError(errno.EACCES, "denied", str(state / "backups" / "x.tmp")), "not_writable"),
    (lambda state: PermissionError(errno.EACCES, "denied", str(state / "commands" / "a.json")), "source"),
    (lambda state: ValueError("odd"), "failed"),
])
def test_a_failure_has_a_reason_that_stays(client, state, monkeypatch, failure, code):
    from openprogram.state.files.private import PrivateAtomicWriteError

    def fail(**_options):
        # As ``create_backup`` raises it: the writer of the archive wraps what went wrong.
        cause = failure(state)
        raise PrivateAtomicWriteError("write", state / "backups" / "x", committed=False, cause=cause) from cause

    (state / "backups").mkdir()
    monkeypatch.setattr(backup, "create_backup", fail)
    reply = client.post("/api/backups", json={})
    assert reply.status_code == (507 if code == "disk_full" else 500) and reply.json()["code"] == code
    last = client.get("/api/backups").json()["last_backup"]
    assert (last["ok"], last["code"], last["error"]) == (False, code, reply.json()["error"])
    if code == "source":
        assert "a.json" in last["error"]


def test_a_full_disk_found_by_sqlite_is_a_full_disk(tmp_path, state):
    (state / "backups").mkdir()
    db = sqlite3.connect(tmp_path / "small.db")
    db.execute("PRAGMA max_page_count=2")
    db.execute("CREATE TABLE t (x)")
    with pytest.raises(sqlite3.OperationalError) as full:
        db.execute("INSERT INTO t VALUES (?)", ("x" * 100_000,))
    db.close()
    assert requests.explain(full.value).code == "disk_full"


def test_a_backups_folder_that_cannot_be_used_is_named_and_the_page_still_opens(client, state, monkeypatch):
    (state / "backups").write_text("a file is where the folder belongs", encoding="utf-8")
    reply = client.post("/api/backups", json={})
    assert reply.status_code == 500 and reply.json()["code"] == "folder_missing"
    page = client.get("/api/backups").json()
    assert str(state / "backups") in page["folder_error"] and page["backups"] == []
    assert page["last_backup"]["code"] == "folder_missing"
    # The reason is kept in English with its Chinese beside it; a refusal comes in the language of who asked.
    assert page["last_backup"]["error_zh"].startswith("备份文件夹不存在")
    from openprogram.interfaces.server.client_language import ClientLanguageMiddleware

    refused = type(client)(ClientLanguageMiddleware(client.app)).post("/api/backups", json={}, headers={"Accept-Language": "zh-CN"})
    assert refused.json() == {"error": page["last_backup"]["error_zh"], "code": "folder_missing"}
    monkeypatch.setattr("openprogram.state.settings.setting_value", lambda _key: "daily")
    with pytest.raises(requests.BackupError):
        requests.take_due_backup()
    assert (requests.last_backup()["kind"], requests.last_backup()["code"]) == ("auto", "folder_missing")


def test_one_backup_at_a_time_says_how_far_it_is_and_can_be_cancelled(client, state, monkeypatch):
    monkeypatch.setattr(backup.Meter, "EVERY_SECONDS", 0.0)
    reached, go_on = threading.Event(), threading.Event()
    write = tarfile.TarFile.addfile

    def slowly(self, info, fileobj=None):
        write(self, info, fileobj)
        if info.name == "commands/a.json":
            reached.set()
            go_on.wait(20)

    (state / "commands" / "b.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(tarfile.TarFile, "addfile", slowly)
    replies = []
    asking = threading.Thread(target=lambda: replies.append(client.post("/api/backups", json={})))
    asking.start()
    try:
        assert reached.wait(20)
        page = client.get("/api/backups").json()
        assert page["last_backup"] is None and page["running"]["kind"] == "manual"
        assert page["running"]["phase"] == "writing" and 0 < page["running"]["done"] <= page["running"]["total"]
        second = client.post("/api/backups", json={})
        assert (second.status_code, second.json()["code"]) == (409, "busy")
        with pytest.raises(requests.BackupError, match="being made"):
            requests.request_restore("a.tar.gz")
        assert client.post("/api/backups/cancel").json() == {"cancelled": True}
    finally:
        go_on.set()
        asking.join(20)
    assert (replies[0].status_code, replies[0].json()["code"]) == (409, "cancelled")
    page = client.get("/api/backups").json()
    assert page["running"] is None and page["backups"] == [] and page["last_backup"]["code"] == "cancelled"
    assert client.post("/api/backups/cancel").json() == {"cancelled": False}
    assert client.post("/api/backups", json={}).status_code == 200
    assert client.get("/api/backups").json()["last_backup"]["ok"] is True
    assert [path.name for path in (state / "backups").iterdir() if path.name.startswith(".")] == []


def test_a_backup_the_worker_did_not_finish_is_reported_and_its_files_go(state):
    left = state / "backups"
    (left / ".holding-x").mkdir(parents=True)
    (left / ".default-auto-20260101-000000.tar.gz.abc.tmp").write_bytes(b"half")
    (left / "default-auto-20260101-000000.tar.gz.lock").touch()
    kept = left / "default-20260101-000000.tar.gz"
    kept.write_bytes(b"x")
    requests._write_outcome({"kind": "auto", "started_at": 1.0, "pid": os.getpid()})
    assert requests.last_backup()["code"] == "interrupted"
    with backup._restore_state_lock(state):
        assert backup.remove_unfinished() is False, "somebody makes one"
    assert backup.remove_unfinished() is True
    assert list(left.iterdir()) == [kept]


def test_the_outcome_is_kept_when_the_disk_cannot_take_it(state, monkeypatch):
    def full(*_args, **_options):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(requests, "write_json_atomic", full)
    monkeypatch.setattr(backup, "create_backup", full)
    with pytest.raises(requests.BackupError):
        requests.create()
    assert requests.last_backup()["code"] == "disk_full"


def test_routes_make_list_save_and_delete(client, state):
    made = client.post("/api/backups", json={}).json()
    listed = client.get("/api/backups").json()
    assert [row["name"] for row in listed["backups"]] == [made["name"]]
    assert listed["automatic"] == "weekly" and listed["pending_restore"] is None
    saved = client.get(f"/api/backups/{made['name']}/download")
    assert saved.content == (state / "backups" / made["name"]).read_bytes()
    assert client.delete(f"/api/backups/{made['name']}").json() == {"ok": True}
    assert client.delete(f"/api/backups/{made['name']}").status_code == 404
    assert client.get("/api/backups").json()["backups"] == []


def test_an_upload_is_kept_only_when_it_is_a_backup(client, state):
    made = client.post("/api/backups", json={}).json()
    content = (state / "backups" / made["name"]).read_bytes()
    added = client.post("/api/backups/upload", content=content)
    assert added.status_code == 200 and added.json()["kind"] == "uploaded"

    other = io.BytesIO()
    with tarfile.open(fileobj=other, mode="w:gz") as archive:
        archive.addfile(tarfile.TarInfo("notes.txt"), io.BytesIO(b""))
    for refused in (b"not an archive", other.getvalue()):
        reply = client.post("/api/backups/upload", content=refused)
        assert reply.status_code == 422 and reply.json()["code"] == "unreadable"
    assert len(client.get("/api/backups").json()["backups"]) == 2
    assert not list((state / "backups").glob(".upload-*"))


def test_a_restore_asks_for_a_restart_and_leaves_no_request_without_one(client, monkeypatch):
    made = client.post("/api/backups", json={}).json()
    restarts = []
    monkeypatch.setattr(requests, "restart_worker_soon", lambda: restarts.append(1))
    reply = client.post(f"/api/backups/{made['name']}/restore")
    assert reply.status_code == 202 and requests.pending_restore() == reply.json()["id"] and restarts == [1]

    def refuse():
        raise OSError("no process")

    monkeypatch.setattr(requests, "restart_worker_soon", refuse)
    assert client.post(f"/api/backups/{made['name']}/restore").status_code == 500
    assert requests.pending_restore() is None


def test_only_the_owner_reaches_the_routes(state):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.routes.settings import backups as routes

    app = FastAPI()
    routes.register(app)
    client = TestClient(app)
    for method, path in (
        ("GET", "/api/backups"), ("POST", "/api/backups/cancel"), ("POST", "/api/backups/upload"), ("GET", "/api/backups/a.tar.gz/download"),
        ("POST", "/api/backups/a.tar.gz/restore"), ("DELETE", "/api/backups/a.tar.gz"),
        ("GET", "/api/diagnostics/report"), ("GET", "/api/diagnostics/bundle"),
    ):
        assert client.request(method, path).status_code == 403, path


def test_the_worker_restarts_from_a_process_of_its_own(monkeypatch, state):
    started = []
    monkeypatch.setattr("openprogram.operations.self_update.delivery.controller.spawn_detached",
                        lambda argv, env, log: started.append((argv, env)))
    monkeypatch.setenv("OPENPROGRAM_WORKER_PROCESS_PID", "1")
    requests.restart_worker_soon()
    argv, env = started[0]
    assert argv[-2:] == ["worker", "restart"] and "OPENPROGRAM_WORKER_PROCESS_PID" not in env
