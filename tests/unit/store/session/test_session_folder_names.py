"""A conversation's folder is named after its id, and Windows forbids some characters in it."""
from __future__ import annotations

import os

import pytest

from openprogram.programs._host.ui import service as service_module
from openprogram.state.store.session.files import placement
from openprogram.state.store.session.session_store import SessionStore

RUN = [{"t": "executions", "row": {"execution_id": "exe_1"}}]


@pytest.mark.parametrize("scope", ["app", "trigger"])
def test_a_scoped_conversation_stores_runs_on_this_system(tmp_path, scope):
    store = SessionStore(tmp_path / "projects")
    session_id = placement.scoped_session_id(scope, "key1")
    store.append_run_rows(session_id, RUN)
    assert SessionStore(tmp_path / "projects").read_run_rows(session_id) == [RUN]


@pytest.mark.skipif(os.name == "nt", reason="Windows folder names have no colon")
def test_a_stored_conversation_with_a_colon_still_opens(tmp_path):
    assert placement.scoped_session_id("app", "key1") == "app:key1"
    store = SessionStore(tmp_path / "projects")
    store.create_session("app:key1", "main", title="Kept")
    reopened = SessionStore(tmp_path / "projects")
    assert reopened.get_session("app:key1")["title"] == "Kept"


@pytest.mark.skipif(os.name != "nt", reason="POSIX folder names take these characters")
@pytest.mark.parametrize("session_id", ["a:b", "a?b", "a*b", "a|b", 'a"b', "a<b", "a\nb", "a.", "a "])
def test_windows_refuses_an_id_no_folder_can_have(tmp_path, session_id):
    store = SessionStore(tmp_path / "projects")
    with pytest.raises(ValueError, match="invalid session_id"):
        store.create_session(session_id, "main")
    with pytest.raises(ValueError, match="invalid session_id"):
        store.append_run_rows(session_id, RUN)
    assert store.get_session(session_id) is None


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
    assert record.session_id == placement.scoped_session_id("app", instance["id"])
