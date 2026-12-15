"""A write lease another computer holds keeps a peer's write out.

Leases are keyed by the project's own id; the project's mesh id is
``node:project``, which a lease never carries, so the check must use the
project's own id for the lease to be found.
"""
from __future__ import annotations

import pytest

from openprogram.operations.mesh.continuity import get_mesh_continuity_hub, reset_mesh_continuity_hub
from openprogram.operations.mesh.remote_ops import execute_local_file_op
from openprogram.state.mesh_state import MeshStateStore


@pytest.fixture
def project(tmp_path):
    reset_mesh_continuity_hub()
    root = tmp_path / "app"
    root.mkdir()
    store = MeshStateStore(tmp_path / "mesh.sqlite")
    nid = store.get_identity().node_id
    store.upsert_projects(nid, [{"project_id": "app", "name": "App", "workdir": str(root)}])
    yield store, nid, root
    reset_mesh_continuity_hub()


def _write(store, nid, origin, **kw):
    return execute_local_file_op(store, project_id=f"{nid}:app", action="write", path="a.txt",
                                 content="new", origin_node_id=origin, **kw)


def test_a_lease_held_elsewhere_refuses_the_write(project):
    store, nid, root = project
    granted, _lease = get_mesh_continuity_hub().acquire_resource_lease("app", "a.txt", "node-holder")
    assert granted
    with pytest.raises(PermissionError, match="lease conflict"):
        _write(store, nid, "node-other")
    assert not (root / "a.txt").exists()


def test_the_holder_writes_with_its_fencing_token(project):
    store, nid, root = project
    granted, lease = get_mesh_continuity_hub().acquire_resource_lease("app", "a.txt", "node-holder")
    assert granted
    _write(store, nid, "node-holder", fencing_token=lease.fencing_token)
    assert (root / "a.txt").read_text() == "new"
