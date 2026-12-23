"""Startup reconciliation publishes invalidation without idle discovery."""
import asyncio

from openprogram.state.store.project import project_store as projects
from openprogram.state.store.project.discovery import run_discovery


def test_background_move_updates_registry_and_notifies(tmp_path, monkeypatch):
    monkeypatch.setattr('openprogram.state.paths.get_state_dir', lambda: tmp_path / 'state')
    old = tmp_path / 'old'; old.mkdir()
    project = projects.resolve_project(old)
    old.rename(tmp_path / 'new')
    async def exercise():
        stop = asyncio.Event()
        notices = []
        def notify():
            notices.append(projects.get_project(project.id).path)
            stop.set()
        await asyncio.wait_for(run_discovery(stop, notify), timeout=30)
        assert notices == [str(tmp_path / 'new')]
    asyncio.run(exercise())


def test_startup_reconciles_once_then_waits_for_shutdown(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        'openprogram.state.store.project.discovery.reconcile_registered_projects',
        lambda: calls.append("reconcile") or [])
    async def exercise():
        stop = asyncio.Event()
        stop.set()
        await asyncio.wait_for(run_discovery(stop, lambda: calls.append("notify")), timeout=30)
    asyncio.run(exercise())
    assert calls == ["reconcile"]
