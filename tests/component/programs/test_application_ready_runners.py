"""Runners started ahead: an operation starts on one that already loaded its backend."""
import asyncio
import json
import sys
import time

import pytest

from openprogram.programs._host.ui import windows
from openprogram.programs._host.ui.service import ApplicationService


@pytest.fixture(autouse=True)
def _no_window():
    windows._shown.clear()
    yield
    windows._shown.clear()


def _app(tmp_path, digest="d1"):
    root = tmp_path / "app"
    root.mkdir(exist_ok=True)
    (root / "backend.py").write_text(
        "import os, pathlib, time\nLOADED = time.time()\n"
        "pathlib.Path(__file__).with_name(f'loaded-{os.getpid()}').touch()\n"
        "operations = {'when': lambda value, context: {'loaded': LOADED, 'echo': value['x']}}\n")
    return {"id": "test.ready", "path": str(root), "digest": digest, "capabilities": [],
            "backend": {"kind": "python", "entry": "backend:operations"},
            "operations": {"when": {"output": {"type": "object"}}}}


def _service():
    service = ApplicationService.__new__(ApplicationService)
    service.ready, service.used, service.unused_timer = {}, {}, None
    return service


def test_a_ready_runner_has_loaded_the_backend_before_its_operation(tmp_path):
    service, app = _service(), _app(tmp_path)
    service._refill(app, sys.executable)
    assert len(service.ready[app["id"]]) == ApplicationService.READY
    # The runners load while nobody waits.
    deadline = time.monotonic() + 30
    while len(list((tmp_path / "app").glob("loaded-*"))) < ApplicationService.READY:
        assert time.monotonic() < deadline, "the ready runners did not load the backend"
        time.sleep(0.05)
    process, owner = service._take_ready(app, sys.executable)
    sent = time.time()
    service._send(process, {"run_id": "r1", "instance": {"id": "i1", "project_id": ""}, "definition": app,
                            "root": app["path"], "operation": "when", "input": {"x": 7}})
    event = json.loads(process.stdout.readline())
    process.wait(timeout=10)
    assert event["type"] == "result" and event["value"]["echo"] == 7
    assert event["value"]["loaded"] < sent       # imported before the request came
    service.drop_ready()


def test_runners_for_an_older_version_are_never_used(tmp_path):
    service = _service()
    old = _app(tmp_path, "d1")
    service._refill(old, sys.executable)
    stale = [process for _, process, _ in service.ready[old["id"]]]
    assert service._take_ready(_app(tmp_path, "d2"), sys.executable) is None
    for process in stale:
        process.wait(timeout=10)
    assert service.ready[old["id"]] == []


def test_a_ready_runner_whose_service_goes_away_exits(tmp_path):
    service, app = _service(), _app(tmp_path)
    service._refill(app, sys.executable)
    processes = [process for _, process, _ in service.ready[app["id"]]]
    for process in processes:
        process.stdin.close()
    for process in processes:
        assert process.wait(timeout=10) == 0


class _Runner:
    """A runner that loads nothing: what is counted is which ones are kept."""

    def __init__(self):
        self.ended, self.stdin = False, self

    def poll(self):
        return 0 if self.ended else None

    def close(self):
        self.ended = True

    def wait(self):
        return 0


@pytest.fixture
def counted(monkeypatch):
    """A service whose runners are counted; the runners alive by application."""
    from openprogram.host._platform import process_ownership
    from openprogram.programs._host.ui import catalog

    started = []

    class Owner:
        def popen(self, **_kwargs):
            started.append(_Runner())
            return started[-1]

        def terminate(self):
            pass

    monkeypatch.setattr(process_ownership, "ProcessTreeOwner", Owner)
    monkeypatch.setattr(catalog, "ensure_environment", lambda _app: sys.executable)
    service = _service()

    def alive():
        kept = {app: sum(1 for _, runner, _ in ready if not runner.ended) for app, ready in service.ready.items()}
        assert sum(kept.values()) == sum(1 for runner in started if not runner.ended), "a runner nobody holds is alive"
        return {app: count for app, count in kept.items() if count}

    return service, alive


def _named(name):
    return {"id": name, "path": "/a/" + name, "digest": "d", "backend": {"entry": "backend:operations"}}


def test_ready_runners_end_after_the_last_window_closed_and_come_back_with_the_next(counted, monkeypatch):
    service, alive = counted
    monkeypatch.setattr(ApplicationService, "KEPT_SECONDS", 0.2)

    async def windows_come_and_go():
        await service.prepare(_named("a"))
        service.shown_by("w1", ["a"])
        service.shown_by("w2", ["a"])
        await service.prepare(_named("b"))
        await asyncio.sleep(0.4)
        assert alive() == {"a": 2}, "no window shows b"
        service.shown_by("w1", [])
        await asyncio.sleep(0.4)
        assert alive() == {"a": 2}, "another window still shows it"
        service.shown_by("w2", ["c"])
        await asyncio.sleep(0.05)
        assert alive() == {"a": 2}, "a window closed and opened again finds them"
        await asyncio.sleep(0.4)
        assert alive() == {} and service.unused_timer is None and not service.used
        await service.prepare(_named("a"))
        assert alive() == {"a": 2}

    asyncio.run(windows_come_and_go())


def test_an_operation_without_a_window_keeps_its_runners_for_a_time_only(counted, monkeypatch):
    service, alive = counted
    monkeypatch.setattr(ApplicationService, "KEPT_SECONDS", 0.2)

    async def an_agent_runs_operations():
        for _ in range(3):
            service._refill(_named("a"), sys.executable)
            service.in_use("a")
            await asyncio.sleep(0.1)
            assert alive() == {"a": 2}
        await asyncio.sleep(0.3)
        assert alive() == {}

    asyncio.run(an_agent_runs_operations())


def test_ten_shown_applications_hold_the_set_total_and_the_last_used_ones_have_them(counted):
    service, alive = counted

    async def ten():
        for index in range(10):
            service.shown_by(f"w{index}", [str(index)])
            await service.prepare(_named(str(index)))
            assert sum(alive().values()) <= ApplicationService.READY_TOTAL
        assert alive() == {"5": 1, "6": 1, "7": 1, "8": 1, "9": 2}
        service.shown_by("w9", [])
        await service.close()
        assert alive() == {} and service.unused_timer is None

    service.tasks = {}
    asyncio.run(ten())
