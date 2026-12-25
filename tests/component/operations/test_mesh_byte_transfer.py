"""Files of a project on a paired computer, whatever their size: the bytes travel in pieces
(``host.backend.mesh_transfer``). The paired computer is this one, with the real commands."""
from __future__ import annotations

import asyncio
import hashlib
import os
import tempfile
from types import SimpleNamespace

import pytest

from openprogram.host._platform import command_shell
from openprogram.host.backend.base import RunResult
from openprogram.host.backend.mesh import MeshExecutionBackend
from openprogram.host.machines import status
from openprogram.host.machines.remote import ChangedThere, RemoteFS
from openprogram.interfaces.server.websocket_actions.files import remote
from openprogram.operations.mesh import remote_ops
from openprogram.state.mesh_state import MeshStateStore

pytestmark = pytest.mark.skipif(command_shell.host_shell().is_powershell, reason="needs a POSIX shell")
#: More than a computer takes in one command, and than it answers to one.
CONTENT = os.urandom(200_000)


@pytest.fixture
def peer(tmp_path, monkeypatch):
    monkeypatch.setattr(remote_ops, "_audit_event", lambda **kwargs: None)
    monkeypatch.setattr(status, "note", lambda *said: None)
    folder, temporary = tmp_path / "it's a project", tmp_path / "temporary"
    folder.mkdir()
    temporary.mkdir()
    named = lambda path: command_shell.msys_path(str(path)) if os.name == "nt" else str(path)  # noqa: E731
    monkeypatch.setenv("TMPDIR", named(temporary))
    store = MeshStateStore(tmp_path / "mesh.sqlite")
    store.upsert_projects(store.get_identity().node_id, [
        {"project_id": "p", "name": "P", "workdir": str(folder), "repo_fingerprint": "f"}])
    here = SimpleNamespace(folder=folder, temporary=temporary, store=store, up=True, texts=[])

    def request(self, method, path, body=None, *, timeout_s=None):
        if not here.up:
            raise ConnectionError("mesh node 'node-b' unreachable")
        here.texts.append(body["command"][2])
        return 200, {"job": asyncio.run(remote_ops.execute_local_command(
            store, project_id="p", command=body["command"], timeout_s=body["timeout_s"]))}

    monkeypatch.setattr(MeshExecutionBackend, "_request_json", request)
    here.backend = MeshExecutionBackend("node-b", "p")
    here.fs = RemoteFS.__new__(RemoteFS)
    here.fs.machine, here.fs.backend = SimpleNamespace(id="peer"), here.backend
    here.path = lambda name: named(folder / name)
    return here


def test_a_file_of_any_size_is_read_and_written_whole(peer):
    path, digest = peer.path("a 片.bin"), hashlib.sha256(CONTENT).hexdigest()
    peer.fs.write_bytes(path, CONTENT)
    assert (peer.folder / "a 片.bin").read_bytes() == CONTENT
    assert peer.fs.read_bytes(path) == CONTENT
    peer.fs.write_bytes(path, CONTENT * 2, expected=digest)
    assert (peer.folder / "a 片.bin").read_bytes() == CONTENT * 2
    with pytest.raises(ChangedThere):
        peer.fs.write_bytes(path, CONTENT, expected=digest)
    assert (peer.folder / "a 片.bin").read_bytes() == CONTENT * 2
    # Linux takes no argument of 131,072 bytes or more.
    assert max(len(text) for text in peer.texts) < 131_072 - 100
    assert not any(peer.temporary.iterdir()) and [item.name for item in peer.folder.iterdir()] == ["a 片.bin"]
    assert peer.backend.run_bytes("cat; exit 5", data=CONTENT)[:2] == (5, CONTENT)


def test_an_image_or_a_video_of_the_project_is_shown(peer):
    from fastapi import FastAPI, Header
    from fastapi.testclient import TestClient

    (peer.folder / "a.mp4").write_bytes(CONTENT)
    (peer.folder / "empty.txt").write_bytes(b"")
    there = SimpleNamespace(fs=peer.fs, full=peer.path)
    app = FastAPI()

    @app.get("/raw")
    def raw(path: str, asked: str = Header("", alias="Range")):
        return remote.raw_response(there, path, asked)

    get = lambda path, **headers: TestClient(app).get("/raw", params={"path": path}, headers=headers)  # noqa: E731
    answer = get("a.mp4")
    assert answer.status_code == 200, answer.text
    assert answer.content == CONTENT
    answer = get("a.mp4", Range="bytes=1000-150999")
    assert (answer.status_code, answer.content) == (206, CONTENT[1000:151_000])
    assert get("a.mp4", Range="bytes=-10").content == CONTENT[-10:]
    assert get("a.mp4", Range="bytes=200000-").status_code == 416
    assert (get("empty.txt").status_code, get("empty.txt").content) == (200, b"")
    assert get("missing.mp4").status_code == 404
    peer.up = False
    assert get("a.mp4").status_code == 503


def test_a_file_replaced_while_it_is_read_ends_there(peer):
    (peer.folder / "a.bin").write_bytes(CONTENT)
    file = peer.fs.get(peer.path("a.bin"))
    begun = file.read()
    (peer.folder / "a.bin").write_bytes(b"another" * 50_000)
    assert CONTENT.startswith(begun) and file.read() == b"" == file.read()


def test_a_file_is_uploaded_into_the_project(peer):
    transfer = peer.fs.put(peer.path("new/big.bin"), len(CONTENT))
    for start in range(0, len(CONTENT), 70_000):
        assert transfer.write(CONTENT[start:start + 70_000])
    transfer.finish()
    assert (peer.folder / "new" / "big.bin").read_bytes() == CONTENT
    transfer = peer.fs.put(peer.path("new/big.bin"), 1)
    with pytest.raises(FileExistsError):
        transfer.write(b"x")
        transfer.finish()
    peer.fs.put(peer.path("empty"), 0).finish()
    assert (peer.folder / "empty").read_bytes() == b""

    transfer = peer.fs.put(peer.path("given-up.bin"), len(CONTENT))
    transfer.write(CONTENT)
    assert any(peer.temporary.iterdir())
    transfer.cancel()
    assert not transfer.write(b"more")
    transfer = peer.fs.put(peer.path("lost.bin"), len(CONTENT))
    peer.up = False
    assert not transfer.write(CONTENT)
    with pytest.raises(ConnectionError, match="unreachable"):
        transfer.finish()
    peer.up = True
    assert sorted(item.name for item in peer.folder.iterdir()) == ["empty", "new"]
    assert not any(peer.temporary.iterdir())


def test_an_answer_that_was_cut_or_altered_is_no_content(peer, monkeypatch):
    (peer.folder / "a.txt").write_bytes(b"x" * 3000)
    run = peer.backend.run
    for change in (lambda said: said[:1025], lambda said: said.replace("eHh4", "", 1), lambda said: said.replace("eHh4", "[hidden]", 1)):
        monkeypatch.setattr(peer.backend, "run", lambda command, timeout=30.0, change=change: RunResult(
            0, change(run(command, timeout).stdout), ""))
        with pytest.raises(OSError, match="cut or altered"):
            peer.fs.read_bytes(peer.path("a.txt"))


def test_a_computer_that_is_away_is_not_a_missing_file(peer):
    peer.up = False
    with pytest.raises(ConnectionError, match="unreachable"):
        peer.fs.stat(peer.path("a.txt"))


def test_the_record_of_commands_keeps_no_content(peer):
    peer.fs.write_bytes(peer.path("a.txt"), CONTENT)
    peer.fs.read_bytes(peer.path("a.txt"))
    jobs = peer.store.list_exec_jobs()
    assert len(jobs) == len(peer.texts)
    assert max(len(job["stdout"]) + sum(map(len, job["command"])) for job in jobs) < 8000
    assert any("a.txt" in job["command"][2] for job in jobs), "what was done is on record"
