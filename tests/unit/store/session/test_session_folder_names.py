"""A conversation with any id has a folder and a lock on every system: Windows forbids some characters in a file name."""
from __future__ import annotations

import os

import pytest

from openprogram.host._platform.filesystem import name_kept_by_windows
from openprogram.programs._host.ui import service as service_module
from openprogram.state.store.record.record import folder_name, id_of
from openprogram.state.store.session.files.session_lock import session_lock_path
from openprogram.state.store.session.session_store import SessionStore


@pytest.mark.parametrize("session_id", [
    "app:key1", "trigger:key1", "a:b", "a?b", "a*b", "a|b", 'a"b', "a<b", "a\nb", "a.", "a ", "CON", "nul.txt", "Ab"])
def test_an_id_with_characters_windows_forbids_is_stored_and_opens_again(tmp_path, session_id):
    name = folder_name(session_id)
    assert name_kept_by_windows(name, windows=True) == name and id_of(name) == session_id
    store = SessionStore(tmp_path / "projects")
    store.create_session(session_id, "main", title="Kept")
    store.close()
    reopened = SessionStore(tmp_path / "projects")
    assert reopened.get_session(session_id)["title"] == "Kept"
    assert reopened._session_dir(session_id).name == name
    reopened.close()


@pytest.mark.parametrize("session_id", ["app:key1", "trigger:key1", "a?b", "a*b", "a|b", 'a"b', "a<b", "a\nb", "a.", "a "])
def test_a_conversation_with_any_id_is_kept_on_this_system(tmp_path, session_id):
    store = SessionStore(tmp_path / "projects")
    store.create_session(session_id, "main", title="Kept")
    store.append_message(session_id, {"id": "u1", "role": "user", "content": "hello"})
    reopened = SessionStore(tmp_path / "projects")
    assert reopened.get_session(session_id)["title"] == "Kept"
    assert [row["id"] for row in reopened.list_sessions(limit=9)] == [session_id]


@pytest.mark.skipif(os.name != "nt", reason="Windows file names")
def test_two_ids_with_a_colon_have_a_lock_file_each(tmp_path):
    """After a colon Windows reads the name of a stream of one file."""
    for session_id in ("app:key1", "app:key2"):
        session_lock_path(session_id, tmp_path).touch()
    assert len(os.listdir(tmp_path / ".locks")) == 2


def test_an_application_operation_is_admitted_into_the_run_store(tmp_path, monkeypatch):
    """Submitting an operation writes its run into a conversation of the instance."""
    import asyncio

    from openprogram.programs._host.ui import state
    from openprogram.runtime.execution.store import default_store

    app = {"id": "notes", "digest": "d", "path": str(tmp_path), "operations": {"read": {}}}
    instance = {"id": "ab" * 32, "app_id": "notes"}
    monkeypatch.setattr(state, "home", lambda: tmp_path)
    monkeypatch.setattr(state, "get_instance", lambda _key: instance)
    monkeypatch.setattr(state, "refresh_instance_location", lambda _key: instance)
    monkeypatch.setattr(service_module.catalog, "get", lambda _app_id: app)
    monkeypatch.setattr(service_module.catalog, "package_digest", lambda _path: "d")

    async def no_process(self, *_args):
        return None

    monkeypatch.setattr(service_module.ApplicationService, "_execute", no_process)

    async def submit():
        return await service_module.ApplicationService().submit(instance["id"], "read", {}, "key-1")

    accepted = asyncio.run(submit())
    record = default_store().get_execution(accepted["id"])
    assert record.session_id == f"app:{instance['id']}"
