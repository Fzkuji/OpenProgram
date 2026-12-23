"""A draft's pre-send settings must not cost it the project it picked.

Choosing a model before the first message stores it with
``update_session``, which makes the record ahead of
``create_session``. The first message then names the picked project; the
conversation still has to land in that project, keeping the model pick.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from openprogram.runtime.context.session_database import SessionDB


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db = SessionDB(tmp_path / "sessions.sqlite")
    monkeypatch.setattr("openprogram.runtime.context.session_database.default_db", lambda: db)
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    return db


def _project(tmp_path: Path, name: str):
    from openprogram.state.store.project import project_store as P
    (tmp_path / name).mkdir(exist_ok=True)
    return P.resolve_project(tmp_path / name, name=name)


def test_settings_stored_before_the_first_message_do_not_create_the_session(env):
    db = env
    db.update_session("local_draft", provider_override="deepseek", model_override="flash")

    assert db.is_created("local_draft") is False

    db.create_session("local_draft", "main")
    assert db.is_created("local_draft") is True


def test_a_draft_with_stored_settings_lands_in_the_picked_project(env, tmp_path: Path):
    db = env
    from openprogram.state.store.project import project_store as P
    proj = _project(tmp_path, "paper")
    db.update_session("local_draft", provider_override="deepseek", model_override="flash")

    db.create_session("local_draft", "main", project_id=proj.id)

    assert P.project_for_session("local_draft").id == proj.id
    meta = db.read_disk_meta("local_draft")
    assert meta["project_id"] == proj.id
    assert meta["id"] == "local_draft"
    assert meta["provider_override"] == "deepseek"
    assert meta["model_override"] == "flash"


def test_a_conversation_with_history_counts_as_created_and_keeps_its_project(env, tmp_path: Path):
    db = env
    db.update_session("s1", title="kept")
    db.append_message("s1", {
        "id": "u1", "role": "user", "content": "hi",
        "timestamp": 0, "predecessor": None,
    })
    assert db.is_created("s1") is True
    before = db.read_disk_meta("s1").get("project_id")

    db.create_session("s1", "main", project_id=_project(tmp_path, "elsewhere").id)

    meta = db.read_disk_meta("s1")
    assert (meta["title"], meta.get("project_id")) == ("kept", before)


def test_a_missing_session_is_not_created(env):
    assert env.is_created("nope") is False
