"""Workspace sync with files the other computer cannot hold, or holds under another name."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from openprogram.operations.mesh import workspace_sync
from openprogram.operations.mesh.coordinator import MeshCoordinator
from openprogram.operations.mesh.relay_rpc import build_local_mesh_relay_dispatch
from openprogram.state.mesh_state import ALL_PEER_PERMISSIONS, MeshStateStore


class _Computer:
    """One of two paired computers; ``other`` answers its requests in this process."""

    def __init__(self, folder: Path, name: str) -> None:
        self.folder = folder / name
        self.folder.mkdir()
        self.db = MeshStateStore(db_path=folder / f"{name}.db")
        self.node = self.db.update_identity(display_name=name, mesh_id="m").node_id
        self.coord = MeshCoordinator(store=self.db)
        self.coord.set_relay_rpc(self)
        self.dispatch = build_local_mesh_relay_dispatch(self.coord)
        self.pair = f"pair-{name}"

    def join(self, other: "_Computer") -> None:
        self.other = other
        self.db.upsert_peer(node_id=other.node, mesh_id="m", display_name="other", routes=(),
                            permissions=tuple(ALL_PEER_PERMISSIONS), status="online")
        self.db.upsert_projects(self.node, [{"project_id": "p", "name": "p", "workdir": str(self.folder)}])
        self.db.upsert_sync_pair(self.pair, repo_fingerprint="f", local_project_id="p", peer_node_id=other.node)

    async def call_peer(self, _peer, method, path, body, *, timeout_s=20.0):
        return await self.other.dispatch(self.other.db.get_peer(self.node), method, path, body)

    def sync(self) -> dict:
        return asyncio.run(workspace_sync.reconcile_sync_pair_remote(self.coord, self.pair))

    def write(self, name: str, text: str) -> None:
        (self.folder / name).parent.mkdir(parents=True, exist_ok=True)
        (self.folder / name).write_text(text, encoding="utf-8")

    def files(self) -> dict[str, str]:
        workspace_sync.invalidate_merkle_stat_cache()
        return {name: (self.folder / name).read_text(encoding="utf-8")
                for name in workspace_sync.compute_workspace_merkle(self.folder).files}


@pytest.fixture
def computers(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_sync, "get_state_dir", lambda: tmp_path / "state")
    one, two = _Computer(tmp_path, "one"), _Computer(tmp_path, "two")
    one.join(two)
    two.join(one)
    return one, two


@pytest.fixture
def refused(monkeypatch):
    """A name that neither computer accepts from the other; a file of that name exists where a test writes it."""
    monkeypatch.setattr(workspace_sync, "_refused_name", lambda rel: "not here" if rel == "docs/odd.md" else None)
    return {"docs/odd.md": "not here"}


@pytest.mark.parametrize("starts", ["holder", "other"])
def test_a_refused_file_stays_on_its_computer_while_the_others_sync(computers, refused, starts):
    holder, other = computers
    first = holder if starts == "holder" else other
    holder.write("docs/odd.md", "only here")
    holder.write("docs/a.md", "a")
    other.write("b.md", "b")
    for _ in range(3):
        report = first.sync()
        assert report["refused_files"] == refused and report["pair"]["status"] == "incomplete"
        assert "docs/odd.md" not in report["delta"]["push_paths"] + report["delta"]["pull_paths"]
        assert holder.files() == {"docs/odd.md": "only here", "docs/a.md": "a", "b.md": "b"}
        assert other.files() == {"docs/a.md": "a", "b.md": "b"}
        assert workspace_sync.refused_sync_files(first.db) == {first.pair: refused}
    (holder.folder / "docs" / "odd.md").rename(holder.folder / "docs" / "even.md")
    report = first.sync()
    assert report["refused_files"] == {} and report["pair"]["status"] == "synced"
    assert other.files() == holder.files() == {"docs/even.md": "only here", "docs/a.md": "a", "b.md": "b"}


@pytest.mark.parametrize("choice, chosen", [
    ("accept_local", "from one\n"), ("accept_remote", "from two\n"), ("custom", "from both\n")])
def test_a_resolved_conflict_reaches_the_peer_and_records_no_other_file(computers, refused, choice, chosen):
    one, two = computers
    one.write("same.md", "from one\n")
    two.write("same.md", "from two\n")
    one.write("docs/odd.md", "only here")
    report = one.sync()
    assert report["pair"]["status"] == "conflict" and report["refused_files"] == refused
    one.write("later.md", "written after the last sync")
    events = workspace_sync.subscribe_sync_events()
    workspace_sync.resolve_sync_conflict(
        one.db, one.pair, "same.md", local_root=one.folder, resolution=choice, custom_content="from both\n")
    workspace_sync.unsubscribe_sync_events(events)
    event = events.get_nowait()
    assert (event["type"], event["pair_id"], event["conflict_count"]) == ("sync.reconciled", one.pair, 0)
    for _ in range(2):
        one.sync()
        assert one.files()["same.md"] == two.files()["same.md"] == chosen
        assert one.files()["later.md"] == two.files()["later.md"] == "written after the last sync"
        assert one.files()["docs/odd.md"] == "only here" and "docs/odd.md" not in two.files()


def test_a_baseline_with_a_refused_file_deletes_nothing(computers, refused):
    """The two computers exchange their stores, and with them a baseline."""
    one, two = computers
    one.write("docs/odd.md", "only here")
    digest = hashlib.sha256(b"only here").hexdigest()
    two.db.put_crdt("mesh_sync_base", workspace_sync._base_manifest_key(two.pair), {"docs/odd.md": digest})
    assert two.sync()["delta"]["delete_remote_paths"] == []
    assert one.files() == {"docs/odd.md": "only here"}


def _send(sender: _Computer, writes: dict[str, str], deletes=(), **more) -> tuple[int, dict]:
    items = [{"rel_path": name, "sha256": hashlib.sha256(text.encode()).hexdigest(),
              "content_b64": base64.b64encode(text.encode()).decode()} for name, text in writes.items()]
    path = f"/api/mesh/nodes/{sender.other.node}/sync/apply"
    body = {"project_id": "p", "writes": items, "deletes": list(deletes), "lamport_ts": 5, **more}
    return asyncio.run(sender.call_peer(sender.other.node, "POST", path, body))


def test_a_sender_that_would_record_the_file_as_synced_gets_an_error(computers, refused):
    one, two = computers
    status, _ = _send(one, {"docs/odd.md": "x"})
    assert status == 403
    status, answer = _send(one, {"docs/odd.md": "x", "a.md": "a"}, reports_refused=True)
    assert status == 200 and answer["applied"]["refused"] == refused and two.files() == {"a.md": "a"}


def test_the_pair_list_names_the_refused_files(computers, refused, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from openprogram.interfaces.server.routes.identity import mesh_fabric

    one, _ = computers
    one.write("docs/odd.md", "only here")
    one.sync()
    app = FastAPI()
    app.state.mesh_coordinator = one.coord
    monkeypatch.setattr(mesh_fabric, "_require_operator", lambda *a, **k: (SimpleNamespace(), None))
    mesh_fabric.register(app)
    with TestClient(app) as client:
        (pair,) = client.get("/api/mesh/sync/pairs").json()["pairs"]
    assert pair["refused_files"] == refused and pair["status"] == "incomplete"


def test_a_new_case_of_a_name_keeps_the_file(computers):
    one, two = computers
    one.write("Readme.md", "text")
    one.write("Docs/x.md", "x")
    one.sync()
    (one.folder / "Readme.md").rename(one.folder / "README.md")
    (one.folder / "Docs").rename(one.folder / "docs")
    for _ in range(2):
        one.sync()
        found = [one.files(), two.files()]
        if sys.platform == "darwin":  # Its folders keep their first case; the files stay.
            found = [{name.casefold().replace("readme", "README"): text for name, text in files.items()} for files in found]
        assert found == [{"README.md": "text", "docs/x.md": "x"}] * 2


@pytest.mark.skipif(sys.platform != "win32", reason="names Windows does not allow")
def test_windows_takes_every_file_it_can_hold(computers):
    one, two = computers
    bad = ["what?.md", "12:30.md", "trail.", "trail ", "back\\slash.md", "dir|/x.md"]
    two.write("Docs/mine.md", "mine")
    status, answer = _send(one, {**dict.fromkeys(bad, "x"), "A.md": "first", "a.md": "second", "docs/new.md": "new", " lead.md": "l"},
                           deletes=["gone?.md"], reports_refused=True)
    assert status == 200 and sorted(answer["applied"]["refused"]) == sorted([*bad, "a.md", "docs/new.md"])
    assert all("Windows" in reason for reason in answer["applied"]["refused"].values())
    assert two.files() == {"Docs/mine.md": "mine", "A.md": "first", " lead.md": "l"}


def test_a_folder_with_an_ignored_file_gets_its_new_case(computers):
    one, two = computers
    one.write("Docs/x.md", "x")
    one.write(".gitignore", "*.log\n")
    one.sync()
    two.write("Docs/run.log", "only here")
    (one.folder / "Docs").rename(one.folder / "docs")
    for _ in range(2):
        assert one.sync()["refused_files"] == {}
        assert {name.casefold(): text for name, text in two.files().items()} == {"docs/x.md": "x", ".gitignore": "*.log\n"}
        assert (two.folder / "Docs" / "run.log").read_text(encoding="utf-8") == "only here"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows opens a file by a name in another case")
def test_a_file_stays_when_a_folder_of_its_name_arrives(computers):
    one, two = computers
    two.write("docs", "a file")
    status, answer = _send(one, {"Docs/x.md": "x", "b.md": "b"}, reports_refused=True)
    assert status == 200 and list(answer["applied"]["refused"]) == ["Docs/x.md"]
    assert two.files() == {"docs": "a file", "b.md": "b"}


@pytest.mark.parametrize("name", ["../two/a.md", "../out.md", "docs/../../out.md"])
def test_a_path_out_of_the_folder_is_forbidden(computers, name):
    one, two = computers
    status, _ = _send(one, {name: "x"}, reports_refused=True)
    assert status == 403 and two.files() == {} and not (two.folder.parent / "out.md").exists()
