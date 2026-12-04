"""Unit tests for project logo persistence in project_store."""
from __future__ import annotations

import json

import pytest

from openprogram.state.store.project import project_store as store


@pytest.fixture
def isolated_projects(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "projects_dir", lambda: tmp_path)
    monkeypatch.setattr(store, "_registry_path", lambda: tmp_path / "projects.json")
    monkeypatch.setattr(store, "_snapshot", None, raising=False)
    store._write_registry({
        "p1": {"id": "p1", "name": "Alpha", "path": str(tmp_path / "alpha")},
    })
    return tmp_path


def test_set_read_replace_and_clear_project_logo(isolated_projects):
    png_bytes = b"\x89PNG\r\n\x1a\n" + b"payload-1"
    updated = store.set_project_logo("p1", png_bytes, "image/png")

    assert updated.logo_file == "logo.png"
    assert len(updated.logo_version) == 12
    assert (isolated_projects / "p1" / "logo.png").read_bytes() == png_bytes

    loaded = store.read_project_logo("p1")
    assert loaded == (png_bytes, "image/png", updated.logo_version)

    # Replacing with WebP removes stale logo.png.
    webp_bytes = b"RIFF\x00\x00\x00\x00WEBP" + b"payload-2"
    replaced = store.set_project_logo("p1", webp_bytes, "image/webp")
    assert replaced.logo_file == "logo.webp"
    assert replaced.logo_version != updated.logo_version
    assert not (isolated_projects / "p1" / "logo.png").exists()
    assert (isolated_projects / "p1" / "logo.webp").read_bytes() == webp_bytes

    # Clearing removes files on disk and clears registry metadata.
    cleared = store.clear_project_logo("p1")
    assert cleared.logo_file == ""
    assert cleared.logo_version == ""
    assert not (isolated_projects / "p1" / "logo.webp").exists()
    assert store.read_project_logo("p1") is None


def test_set_project_logo_validation_and_persistence(isolated_projects):
    with pytest.raises(ValueError, match="unsupported project logo media type"):
        store.set_project_logo("p1", b"abc", "image/svg+xml")

    with pytest.raises(ValueError, match="empty"):
        store.set_project_logo("p1", b"", "image/png")

    with pytest.raises(ValueError, match="maximum size"):
        store.set_project_logo("p1", b"x" * (store.MAX_LOGO_BYTES + 1), "image/png")

    with pytest.raises(ValueError, match="unknown project"):
        store.set_project_logo("missing", b"\x89PNG\r\n\x1a\n123", "image/png")

    # Unknown logo filename in raw registry JSON is ignored cleanly.
    raw = json.loads((isolated_projects / "projects.json").read_text(encoding="utf-8"))
    raw["p1"]["logo_file"] = "../escape.png"
    (isolated_projects / "projects.json").write_text(json.dumps(raw), encoding="utf-8")
    store._snapshot = None
    assert store.get_project("p1").logo_file == ""
    assert store.read_project_logo("p1") is None
