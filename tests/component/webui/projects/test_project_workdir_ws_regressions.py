"""Targeted WS regressions for project/workdir normalization and freeze guards."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path

import pytest

from openprogram.interfaces.server.websocket_actions import project as ws_project
from openprogram.runtime.context.session_database import SessionDB
from openprogram.state.store.project import project_store as projects


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))


def _reply(ws: FakeWS, kind: str) -> dict:
    frames = [f for f in ws.sent if f.get("type") == kind]
    assert frames, f"no {kind} frame in {ws.sent}"
    return frames[0]["data"]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    db = SessionDB(state / "projects")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    monkeypatch.setattr("openprogram.state.store.session.session_store.default_store", lambda: db)
    monkeypatch.setattr(ws_project, "_projects_changed", lambda _pid=None: None)
    return db


@pytest.mark.skipif(os.name == "nt", reason="POSIX directory symlink regression")
def test_workdirs_normalize_symlinks_deduplicate_main_project_and_remove_by_alias(
    env: SessionDB, tmp_path: Path,
):
    main_real = tmp_path / "main-real"
    extra_real = tmp_path / "extra-real"
    main_real.mkdir()
    extra_real.mkdir()
    main_link = tmp_path / "main-link"
    extra_link = tmp_path / "extra-link"
    main_link.symlink_to(main_real, target_is_directory=True)
    extra_link.symlink_to(extra_real, target_is_directory=True)

    proj = projects.resolve_project(main_real, name="main")
    env.create_session("s1", "main", project_id=proj.id)

    # Adding a symlink to extra stores its resolved realpath.
    ws_add = FakeWS()
    asyncio.run(ws_project.handle_add_session_workdir(
        ws_add, {"session_id": "s1", "path": str(extra_link)}))
    added = _reply(ws_add, "session_workdir_added")
    assert added["ok"] is True
    assert added["path"] == str(extra_real.resolve())
    assert _reply(ws_add, "session_workdirs")["workdirs"] == [
        str(main_real.resolve()),
        str(extra_real.resolve()),
    ]

    # Adding the main project directory via symlink must not duplicate it in _resolve_workdirs.
    ws_dup = FakeWS()
    asyncio.run(ws_project.handle_add_session_workdir(
        ws_dup, {"session_id": "s1", "path": str(main_link)}))
    assert _reply(ws_dup, "session_workdirs")["workdirs"] == [
        str(main_real.resolve()),
        str(extra_real.resolve()),
    ]

    # Removing extra via its realpath removes the entry even if added via symlink (and vice versa).
    ws_rm = FakeWS()
    asyncio.run(ws_project.handle_remove_session_workdir(
        ws_rm, {"session_id": "s1", "path": str(extra_link)}))
    assert _reply(ws_rm, "session_workdir_removed")["ok"] is True
    assert _reply(ws_rm, "session_workdirs")["workdirs"] == [str(main_real.resolve())]


def test_remove_session_workdir_rejects_empty_inputs(env: SessionDB):
    ws = FakeWS()
    asyncio.run(ws_project.handle_remove_session_workdir(ws, {"session_id": "s1", "path": ""}))
    data = _reply(ws, "session_workdir_removed")
    assert data["ok"] is False
    assert data["error"] == "session_id and path are required"


def test_binding_is_frozen_fails_closed_when_db_raises(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(
        "openprogram.runtime.context.session_database.default_db",
        lambda: (_ for _ in ()).throw(RuntimeError("db down")),
    )
    assert ws_project._binding_is_frozen("s1", "any-project") is True


def test_concurrent_move_session_serializes_project_history(env: SessionDB, tmp_path: Path):
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "c").mkdir()
    a = projects.resolve_project(tmp_path / "a", name="a")
    b = projects.resolve_project(tmp_path / "b", name="b")
    c = projects.resolve_project(tmp_path / "c", name="c")
    env.create_session("s1", "main", project_id=a.id)
    env.append_message("s1", {"id": "u1", "role": "user", "content": "hi", "predecessor": None})

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(env.move_session, "s1", b.id)
        f2 = pool.submit(env.move_session, "s1", b.id)
        r1, r2 = f1.result(timeout=15), f2.result(timeout=15)

    assert sorted([r1["moved"], r2["moved"]]) == [False, True]
    assert env.get_session("s1")["project_history"] == [a.id]

    r3 = env.move_session("s1", c.id)
    assert r3 == {"from_project_id": b.id, "project_id": c.id, "moved": True}
    assert env.get_session("s1")["project_history"] == [a.id, b.id]
