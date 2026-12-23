"""Backups in the App: listed, made by schedule, and restored by the worker that starts next."""
from __future__ import annotations

import io
import os
import tarfile
import time
from pathlib import Path

import pytest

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


def test_automatic_backups_follow_the_setting_and_keep_five(state, monkeypatch):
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
    # The newest automatic one is a day old: another is due, and only five stay.
    assert requests.take_due_backup()["kind"] == "auto"
    kinds = [row["kind"] for row in requests.list_backups()]
    assert kinds.count("auto") == requests.AUTOMATIC_KEPT
    assert mine["name"] in [row["name"] for row in requests.list_backups()], "a person's own backup stays"


def test_routes_make_list_save_and_delete(client, state):
    made = client.post("/api/backups", json={}).json()
    listed = client.get("/api/backups").json()
    assert [row["name"] for row in listed["backups"]] == [made["name"]]
    assert listed["automatic"] == "off" and listed["pending_restore"] is None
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
        ("GET", "/api/backups"), ("POST", "/api/backups/upload"), ("GET", "/api/backups/a.tar.gz/download"),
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
