"""Inline media MIME types in ``/api/file-raw`` for external import roots."""
from __future__ import annotations

import mimetypes
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.interfaces.server.routes.files import file_search
from tests.support.conversations import keep_conversation

SID_CODEX = "local_cx_1"


def _write(path: Path, data: bytes = b"\x00\x01\x02\x03") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "home"
    state = home / ".openprogram"
    project_dir = tmp_path / "other-project"
    project_dir.mkdir(parents=True)
    cwd_dir = tmp_path / "codex-cwd"
    cwd_dir.mkdir(parents=True)

    keep_conversation(
        state, SID_CODEX,
        imported_from={"agent": "codex", "source_id": "cx-1", "cwd": str(cwd_dir)},
    )

    monkeypatch.setattr("openprogram.state.paths.get_state_dir", lambda: state)
    monkeypatch.setattr(
        "openprogram.state.store.session.session_store.shared._default_store", None)

    from openprogram.state.store.project import project_store
    bound = SimpleNamespace(id="proj-other", path=str(project_dir), is_default=False, machine_id="local")
    monkeypatch.setattr(project_store, "project_for_session", lambda _sid: bound)
    monkeypatch.setattr(project_store, "folder_is_here", lambda _proj: True)
    return SimpleNamespace(home=home, state=state, project_dir=project_dir, cwd_dir=cwd_dir)


@pytest.mark.parametrize("ext,expected_mime", [
    (".mp4", "video/mp4"),
    (".mov", "video/quicktime"),
    (".webm", "video/webm"),
    (".m4v", "video/mp4"),
    (".ogv", "video/ogg"),
    (".mp3", "audio/mpeg"),
    (".wav", "audio/wav"),
    (".m4a", "audio/mp4"),
    (".ogg", "audio/ogg"),
    (".flac", "audio/flac"),
    (".aac", "audio/aac"),
    (".webp", "image/webp"),
    (".avif", "image/avif"),
])
def test_file_raw_serves_media_with_inline_mime_types(env, monkeypatch, ext: str, expected_mime: str) -> None:
    media = _write(env.cwd_dir / f"sample{ext}", b"\x00\x01\x02\x03")
    # Simulate an OS whose mimetypes database does not know the extension.
    monkeypatch.setattr(mimetypes, "guess_type", lambda _path: (None, None))
    app = FastAPI()
    file_search.register(app)
    client = TestClient(app)

    res = client.get("/api/file-raw", params={"path": str(media), "session_id": SID_CODEX})
    assert res.status_code == 200
    assert res.headers["content-type"].split(";")[0] == expected_mime
    assert "content-disposition" not in res.headers
