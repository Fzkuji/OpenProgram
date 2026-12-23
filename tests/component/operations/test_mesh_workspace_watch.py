"""A local change in a paired workspace folder reaches the sync, whatever separator its path has."""
from __future__ import annotations

import asyncio
import os
import time
from types import SimpleNamespace

import pytest

from openprogram.host._platform import file_events
from openprogram.operations.mesh import workspace_sync, workspace_watcher


@pytest.fixture
def watching(monkeypatch):
    """The hub of this process follows what the test registers, and nothing else."""
    monkeypatch.setattr(file_events, "_watched", [])
    file_events.start()
    yield
    file_events.stop()


def test_a_changed_file_starts_a_sync(tmp_path, monkeypatch, watching) -> None:
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / ".git").mkdir()
    synced = []

    async def reconcile(_coord, pair_id):
        synced.append(pair_id)

    monkeypatch.setattr(workspace_watcher, "reconcile_sync_pair_remote", reconcile)
    pairs = [{"pair_id": "pair", "local_root": str(root), "status": "active"}]
    coord = SimpleNamespace(store=lambda: SimpleNamespace(list_sync_pairs=lambda: pairs))

    async def until(count: int, change) -> None:
        end = time.monotonic() + 40
        while len(synced) < count:
            assert time.monotonic() < end
            change()
            await asyncio.sleep(0.3)

    async def watch() -> None:
        watcher = workspace_watcher.MeshWorkspaceWatcher(debounce_s=0.05)
        try:
            assert await watcher.refresh_watches(coord) == [str(root.resolve())]
            # The notice of a tool's own write needs no file event.
            await until(1, lambda: watcher.trigger_path(str(root / "src" / "a.py")) or synced or 1 / 0)
            assert not watcher.trigger_path(str(root / ".git" / "index"))
            assert not watcher.trigger_path(str(tmp_path / "project-other" / "a.py"))
            workspace_sync.record_suppressed_sync_paths(root, ["src/peer.py"], ttl_s=60)
            assert not watcher.trigger_path(str(root / "src" / "peer.py"))
            seen, number = len(synced), iter(range(10_000))
            await until(seen + 1, lambda: (root / "src" / "b.py").write_text(str(next(number))))
        finally:
            await watcher.stop()

    asyncio.run(watch())


def test_a_change_drops_only_its_own_cached_digest(tmp_path) -> None:
    root = str(tmp_path.resolve())
    entries = {"src/a.py": (0, 0, 0, 0, "x"), "b.py": (0, 0, 0, 0, "y")}
    workspace_sync._STAT_MERKLE_CACHE[(root, "p")] = entries
    try:
        workspace_sync.invalidate_merkle_stat_cache(tmp_path / "src" / "a.py")
        assert list(entries) == ["b.py"]
        workspace_sync.invalidate_merkle_stat_cache(tmp_path)
        assert not entries
    finally:
        workspace_sync._STAT_MERKLE_CACHE.pop((root, "p"), None)


def test_the_folder_above_a_synced_workspace_can_be_renamed(tmp_path, watching) -> None:
    root = tmp_path / "work" / "project"
    (root / "src").mkdir(parents=True)
    pairs = [{"pair_id": "pair", "local_root": str(root), "status": "active"}]
    coord = SimpleNamespace(store=lambda: SimpleNamespace(list_sync_pairs=lambda: pairs))

    async def rename_while_watched() -> None:
        watcher = workspace_watcher.MeshWorkspaceWatcher(debounce_s=0.05)
        try:
            await watcher.refresh_watches(coord)
            await asyncio.sleep(1.5)  # The hub places a registration in a thread of its own.
            os.rename(tmp_path / "work", tmp_path / "renamed")
        finally:
            await watcher.stop()

    asyncio.run(rename_while_watched())
    assert (tmp_path / "renamed" / "project" / "src").is_dir()
