"""The application service starts after the server listens; its requests wait for it."""
from __future__ import annotations

import logging
import threading

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_an_application_request_waits_until_the_service_has_recovered(tmp_path, monkeypatch):
    from openprogram.interfaces.server.server_runtime import first_page

    first_page.reset()
    monkeypatch.setenv("HOME", str(tmp_path))
    from openprogram.interfaces.server.routes.catalog import applications
    from openprogram.programs._host.ui.service import ApplicationService

    release, recovering = threading.Event(), threading.Event()
    real = ApplicationService.recover

    def slow_recover(self):
        recovering.set()
        assert release.wait(30)
        return real(self)

    monkeypatch.setattr(ApplicationService, "recover", slow_recover)
    app = FastAPI()
    applications.register(app)
    answers: list[int] = []
    with TestClient(app) as client:
        # Nothing has asked for an application, and no page has loaded: the
        # service waits. The first request starts it and waits for it.
        assert not recovering.wait(0.5)
        waiting = threading.Thread(target=lambda: answers.append(client.get("/api/applications").status_code))
        waiting.start()
        assert recovering.wait(30)
        waiting.join(0.5)
        assert waiting.is_alive() and not answers
        release.set()
        waiting.join(30)
        assert answers == [200]
        assert isinstance(app.state.applications, ApplicationService)


def test_until_recovery_succeeds_applications_answer_503_naming_it_and_a_request_retries_it(
        tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("HOME", str(tmp_path))
    from openprogram.interfaces.server.routes.catalog import applications
    from openprogram.programs._host.ui.service import ApplicationService

    # No timed retry inside this test: only requests ask for another attempt.
    monkeypatch.setattr(applications, "RECOVERY_RETRY_SECONDS", (600.0, 600.0))
    attempts: list[int] = []

    def flaky(self):
        attempts.append(1)
        if len(attempts) < 3:
            raise RuntimeError("operations table unreadable")

    monkeypatch.setattr(ApplicationService, "recover", flaky)
    from openprogram.interfaces.server.routes.control import resources

    app = FastAPI()
    applications.register(app)
    resources.register(app)
    with caplog.at_level(logging.WARNING, logger=applications.__name__), TestClient(app) as client:
        first = client.get("/api/applications")
        assert first.status_code == 503
        assert first.json()["error"] == "applications_unavailable"
        assert "operations table unreadable" in first.json()["message"]
        # The resource entries wait on the same recovery.
        resource = client.post("/api/resources/application.x/list", json={})
        assert resource.status_code == 503 and "operations table unreadable" in resource.json()["message"]
        assert len(attempts) == 2
        # The next request retries, and is answered by the recovered service.
        assert client.get("/api/applications").status_code == 200
        assert len(attempts) == 3
        assert client.get("/api/applications").status_code == 200
        assert len(attempts) == 3
    messages = [record.getMessage() for record in caplog.records]
    assert any("not recovered" in message for message in messages)
    assert any(record.exc_info and "operations table unreadable" in str(record.exc_info[1]) for record in caplog.records)


def test_a_failed_recovery_is_retried_after_a_while_without_a_request(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv("HOME", str(tmp_path))
    from openprogram.interfaces.server.routes.catalog import applications
    from openprogram.programs._host.ui.service import ApplicationService

    monkeypatch.setattr(applications, "RECOVERY_RETRY_SECONDS", (0.05, 0.1))
    attempts: list[int] = []
    recovered = threading.Event()

    def flaky(self):
        attempts.append(1)
        if len(attempts) < 3:
            raise RuntimeError("operations table unreadable")
        recovered.set()

    monkeypatch.setattr(ApplicationService, "recover", flaky)
    app = FastAPI()
    applications.register(app)
    with TestClient(app) as client:
        assert client.get("/api/applications").status_code == 503
        assert recovered.wait(30)
        deadline = time.monotonic() + 30
        while client.get("/api/applications").status_code != 200:
            assert time.monotonic() < deadline
        assert len(attempts) == 3


def test_the_service_starts_once_the_first_page_has_its_conversations(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    from openprogram.interfaces.server.routes.catalog import applications
    from openprogram.interfaces.server.server_runtime import first_page
    from openprogram.programs._host.ui.service import ApplicationService

    first_page.reset()
    recovered = threading.Event()
    monkeypatch.setattr(ApplicationService, "recover", lambda self: recovered.set())
    app = FastAPI()
    applications.register(app)
    try:
        with TestClient(app):
            assert not recovered.wait(0.5)
            first_page.mark()
            assert recovered.wait(30)
    finally:
        first_page.reset()


def test_a_worker_stopped_before_the_service_was_needed_stops_at_once(tmp_path, monkeypatch):
    import time

    monkeypatch.setenv("HOME", str(tmp_path))
    from openprogram.interfaces.server.routes.catalog import applications
    from openprogram.interfaces.server.server_runtime import first_page

    first_page.reset()
    app = FastAPI()
    applications.register(app)
    began = time.monotonic()
    with TestClient(app):
        pass
    assert time.monotonic() - began < first_page.FALLBACK_SECONDS / 2
    assert not hasattr(app.state, "applications")
