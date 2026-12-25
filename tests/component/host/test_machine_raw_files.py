"""``/files/raw`` and the document route for files on a WSL distribution or an SSH host. The machine's client is a
stand-in over this computer's POSIX shell (``machine_stand_in``)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from openprogram.host.machines import remote as machine_files, status
from openprogram.host.machines.remote import RemoteFS
from openprogram.interfaces.server.routes.files import documents
from openprogram.interfaces.server.websocket_actions.files import remote
from tests.component.host.machine_stand_in import KINDS, set_up, shell_folder

pytestmark = pytest.mark.skipif(shell_folder() is None, reason="needs a POSIX shell")
CONTENT = bytes(range(256)) * 5_000


@pytest.fixture(params=KINDS)
def box(request, tmp_path, monkeypatch):
    from fastapi import FastAPI, Header

    status.forget()
    value = set_up(request.param, tmp_path, monkeypatch)
    app = FastAPI()
    documents.register(app)

    @app.get("/files/raw")
    def raw(path: str, asked: str = Header("", alias="Range")):
        return remote.raw_response(remote.target(value.project.id), path, asked)

    value.get = lambda path, **headers: TestClient(app).get("/files/raw", params={"path": path}, headers=headers)
    value.document = lambda path: TestClient(app).get(
        "/api/documents/content", params={"project_id": value.project.id, "path": path})
    (value.folder / "a 片.mp4").write_bytes(CONTENT)
    yield value
    status.forget()


def test_a_file_larger_than_what_is_read_at_once_is_sent_whole(box, monkeypatch):
    monkeypatch.setattr(machine_files, "MAX_READ_BYTES", 100_000)
    answer = box.get("a 片.mp4")
    assert answer.status_code == 200, answer.text
    assert answer.content == CONTENT and answer.headers["content-type"] == "video/mp4"
    assert (answer.headers["content-length"], answer.headers["accept-ranges"]) == (str(len(CONTENT)), "bytes")
    # A document is edited in the page, so it is read at once: the page is told that it is too large.
    refused = box.document("a 片.mp4")
    assert refused.status_code == 413 and refused.json()["error"] == "PAYLOAD_TOO_LARGE"


@pytest.mark.parametrize("asked, first, last", [
    ("bytes=0-", 0, len(CONTENT) - 1), ("bytes=1000-1999", 1000, 1999), ("bytes=-10", len(CONTENT) - 10, len(CONTENT) - 1),
    (f"bytes=1279990-{10 ** 9}", 1279990, len(CONTENT) - 1), (f"bytes=-{10 ** 9}", 0, len(CONTENT) - 1),
])
def test_a_video_is_read_from_where_the_player_asks(box, asked, first, last):
    answer = box.get("a 片.mp4", Range=asked)
    assert (answer.status_code, answer.headers["content-range"]) == (206, f"bytes {first}-{last}/{len(CONTENT)}")
    assert answer.content == CONTENT[first:last + 1]


def test_what_cannot_be_sent_says_why(box):
    (box.folder / "empty.txt").write_bytes(b"")
    (box.folder / "folder").mkdir()
    beyond = box.get("a 片.mp4", Range=f"bytes={len(CONTENT)}-")
    assert (beyond.status_code, beyond.headers["content-range"]) == (416, f"bytes */{len(CONTENT)}")
    assert box.get("a 片.mp4", Range="bytes=0-1,5-6").content == CONTENT
    assert (box.get("empty.txt").status_code, box.get("empty.txt").content) == (200, b"")
    assert [box.get(path).status_code for path in ("missing.mp4", "folder", "", "../x")] == [404, 404, 404, 403]
    if box.method == "ssh":
        box.state.up = False
        away = box.get("a 片.mp4")
        assert away.status_code == 503 and "cannot be reached" in away.text


def test_a_page_that_leaves_ends_the_command(box):
    fs = RemoteFS(box.machine())
    file = fs.get(f"{box.project.path}/a 片.mp4")
    assert file.size == len(CONTENT) and CONTENT.startswith(file.read(1000))
    file.close()
    assert file._client.poll() is not None and file.read() == b""
