"""An application operation keeps its end status after execution retention
deleted its execution record (30 days after the end)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from openprogram.programs._host.ui import service as service_module
from openprogram.programs._host.ui import state


class _NoExecutions:
    def get_execution(self, _execution_id):
        return None


@pytest.mark.parametrize(
    ("result", "error", "status"),
    [
        (json.dumps({"rows": 3}), None, "completed"),
        (json.dumps(None), None, "completed"),
        (None, "The application failed", "failed"),
        (None, service_module._WORKER_STOPPED, "interrupted"),
        (None, None, "cancelled"),
    ],
)
def test_an_operation_whose_execution_was_deleted_reports_how_it_ended(
    tmp_path, monkeypatch, result, error, status,
):
    monkeypatch.setattr(state, "home", lambda: tmp_path)
    monkeypatch.setattr(state, "get_instance", lambda key: {"id": key, "app_id": "app-1"})
    monkeypatch.setattr(service_module.catalog, "get", lambda _app_id: {"id": "app-1"})
    monkeypatch.setattr(service_module, "default_store", lambda: _NoExecutions())
    with state.connect() as db:
        db.execute(
            "INSERT INTO operations(id,instance_id,request_key,fingerprint,definition,operation,input,result,error) "
            "VALUES(?,?,?,?,?,?,?,?,?)",
            ("app_old", "instance-1", "key", "f", "{}", "run", "{}", result, error),
        )
    application = service_module.ApplicationService.__new__(service_module.ApplicationService)

    described = application.describe("app_old")

    assert described["status"] == status
    assert described["error"] == error


def test_a_run_read_as_completed_has_its_result(tmp_path, monkeypatch):
    """It may end between the two reads a description takes."""
    monkeypatch.setattr(state, "home", lambda: tmp_path)
    monkeypatch.setattr(state, "get_instance", lambda key: {"id": key, "app_id": "app-1"})
    monkeypatch.setattr(service_module.catalog, "get", lambda _app_id: {"id": "app-1"})
    with state.connect() as db:
        db.execute(
            "INSERT INTO operations(id,instance_id,request_key,fingerprint,definition,operation,input) "
            "VALUES('app_run','instance-1','key','f','{}','run','{}')")

    class _EndsNow:
        def get_execution(self, _execution_id):
            with state.connect() as db:
                db.execute("UPDATE operations SET result=? WHERE id='app_run'", (json.dumps("text"),))
            return SimpleNamespace(status=service_module.Status.COMPLETED)

    monkeypatch.setattr(service_module, "default_store", lambda: _EndsNow())
    application = service_module.ApplicationService.__new__(service_module.ApplicationService)

    described = application.describe("app_run")

    assert (described["status"], described["result"]) == ("completed", "text")
