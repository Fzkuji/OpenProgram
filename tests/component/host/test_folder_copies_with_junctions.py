"""Junctions of Windows in the folders that a snapshot, an archive and a migration copy."""
from __future__ import annotations

import io
import os
import tarfile

import pytest

if os.name != "nt":
    pytest.skip("junctions", allow_module_level=True)

import _winapi

from openprogram.host._platform import filesystem
from openprogram.host.backend.sandbox_snapshots import LocalCowSandboxDriver, SandboxSnapshotRegistry


@pytest.fixture
def workspace(tmp_path):
    """Two packages that name each other, as npm makes them in a workspace, and a folder kept elsewhere."""
    root, shared = tmp_path / "workspace", tmp_path / "shared"
    shared.mkdir()
    (shared / "data.txt").write_text("original", encoding="utf-8")
    for name, other in (("a", "b"), ("b", "a")):
        (root / name / "node_modules").mkdir(parents=True)
        (root / name / "index.js").write_text("original", encoding="utf-8")
        _winapi.CreateJunction(str(root / name), str(root / name / "node_modules" / "self"))
    for name, other in (("a", "b"), ("b", "a")):
        _winapi.CreateJunction(str(root / other), str(root / name / "node_modules" / other))
    _winapi.CreateJunction(str(shared), str(root / "shared"))
    return root


def _write_through_every_link(folder):
    for name in ("a/node_modules/b/index.js", "b/node_modules/a/index.js", "shared/data.txt"):
        assert (folder / name).read_text(encoding="utf-8") == "original"
        (folder / name).write_text("changed", encoding="utf-8")


def _originals(folder):
    return {(folder / name).read_text(encoding="utf-8") for name in ("a/index.js", "b/index.js", "shared/data.txt")}


def test_a_write_in_a_sandbox_reaches_neither_the_snapshot_nor_the_workspace(workspace, tmp_path):
    driver, registry = LocalCowSandboxDriver(), SandboxSnapshotRegistry(tmp_path / "snapshots.sqlite")
    snapshot, fork, restored = tmp_path / "snapshot", tmp_path / "fork", tmp_path / "restored"
    try:
        driver.snapshot(workspace, snapshot, registry=registry)
        driver.fork(snapshot, fork, registry=registry)
        driver.restore(snapshot, restored)
        for folder in (fork, restored):
            _write_through_every_link(folder)
            assert _originals(folder) == {"changed"}
            assert _originals(snapshot) == _originals(workspace) == {"original"}
    finally:
        registry.close()


def test_an_archive_of_a_folder_holds_each_file_once(workspace):
    from openprogram.state.object_store import pack_directory_tar_gz

    raw, _digest = pack_directory_tar_gz(workspace)
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        assert archive.getnames() == ["a", "a/index.js", "a/node_modules", "b", "b/index.js", "b/node_modules"]


def test_a_migrated_folder_is_whole_and_its_junctions_lead_into_it(workspace, tmp_path):
    from openprogram.state.store.session.files import migration

    staged, final = tmp_path / "staging" / "session", tmp_path / "final"
    inventory = migration._inventory_tree(workspace)
    assert {row["rel"]: row["target"] for row in inventory if row["kind"] == "symlink"}[
        os.path.join("a", "node_modules", "b")] == os.path.join(".", "b")
    migration._copy_tree(workspace, staged, moved_to=final)
    migration._fsync_tree(staged)
    migration._verify_inventory(staged, inventory, moved_to=final)
    os.rename(staged, final)
    migration._verify_inventory(final, inventory)
    assert os.path.samefile(final / "a" / "node_modules" / "b", final / "b")
    assert os.path.samefile(final / "shared", tmp_path / "shared")


@pytest.mark.parametrize("copy", ["build", "switch"])
def test_an_update_copies_a_folder_whose_junctions_lead_in_circles(workspace, tmp_path, copy):
    from openprogram.operations.self_update.control import switch
    from openprogram.operations.self_update.versions import build

    (build._clone_tree if copy == "build" else switch._copy_tree)(workspace, tmp_path / "copy")
    assert os.path.samefile(tmp_path / "copy" / "a" / "node_modules" / "b", tmp_path / "copy" / "b")
    assert filesystem.is_directory_link(tmp_path / "copy" / "shared")
