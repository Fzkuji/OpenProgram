"""A changed file in a paired folder leads to one sync of its pairs."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from openprogram.host._platform import changes, file_events
from openprogram.operations.mesh import workspace_sync, workspace_watcher
from tests.support.file_notices import tell


@pytest.fixture
def paired(tmp_path, monkeypatch):
    monkeypatch.setattr(file_events, "_watched", [])
    synced = []

    async def reconcile(_coord, pair_id):
        synced.append(pair_id)

    monkeypatch.setattr(workspace_watcher, "reconcile_sync_pair_remote", reconcile)
    pairs = []
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        pairs.append({"pair_id": name, "local_root": str(tmp_path / name), "status": "active"})
    coord = SimpleNamespace(store=lambda: SimpleNamespace(list_sync_pairs=lambda: pairs))
    return SimpleNamespace(root=tmp_path.resolve(), pairs=pairs, coord=coord, synced=synced)


async def _synced(paired, count):
    for _ in range(3000):
        if len(paired.synced) >= count:
            break
        await asyncio.sleep(0.01)
    return paired.synced


def test_changes_are_synced_once_and_what_a_sync_wrote_is_not(paired):
    async def main():
        watcher = workspace_watcher.MeshWorkspaceWatcher(debounce_s=0.05)
        try:
            await watcher.refresh_watches(paired.coord)
            one, two = paired.root / "one", paired.root / "two"
            assert {entry.path for entry in file_events._watched} == {str(one), str(two)}
            tell(one / "a.py", one / "b.py", one / "node_modules" / "x.js", two / ".git" / "index")
            assert await _synced(paired, 1) == ["one"]
            workspace_sync.record_suppressed_sync_paths(two, ["applied.py"])
            tell(two / "applied.py")
            tell(two / "mine.py")
            assert await _synced(paired, 2) == ["one", "two"]
            assert watcher.stats()["events_suppressed"] == 1
            changes.signal(workspace_watcher._TOPIC)  # anything may have changed
            assert sorted((await _synced(paired, 4))[2:]) == ["one", "two"]
            # A pair that is paused is watched no more.
            paired.pairs[0]["status"] = "paused"
            await watcher.refresh_watches(paired.coord)
            assert {entry.path for entry in file_events._watched} == {str(two)}
        finally:
            await watcher.stop()
        assert file_events._watched == [] and workspace_watcher._TOPIC not in changes._listeners

    asyncio.run(main())
