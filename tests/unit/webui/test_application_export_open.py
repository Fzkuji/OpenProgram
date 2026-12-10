"""Tests for /api/applications/exports/open and ~/Applications folder creation."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys

from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.host._platform import file_manager
from openprogram.interfaces.server.routes.catalog import applications
from openprogram.programs._host.ui import export


def test_open_command_per_platform():
    assert file_manager.open_command("/Users/a/Demo.app", platform="darwin") == ["open", "/Users/a/Demo.app"]
    assert file_manager.open_command(r"C:\Apps\Demo", platform="win32") == ["cmd", "/c", "start", "", r"C:\Apps\Demo"]
    assert file_manager.open_command(
        "/tmp/Demo", platform="linux", which=lambda _: "/usr/bin/xdg-open", environ={"DISPLAY": ":0"},
    ) == ["/usr/bin/xdg-open", "/tmp/Demo"]


def test_export_open_guarded_by_session_exports_and_darwin_apps_mkdir(monkeypatch, tmp_path):
    launched: list[list[str]] = []

    def fake_export(app_id, output, **kwargs):
        out = Path(output).expanduser() / f"{app_id}.app"
        return {"path": str(out), "size": 4096}

    monkeypatch.setattr(export, "export", fake_export)
    monkeypatch.setattr(subprocess, "Popen", lambda cmd: launched.append(list(cmd)))

    app = FastAPI()
    applications.register(app)
    client = TestClient(app)

    # Arbitrary path not in exported set must be rejected
    assert client.post("/api/applications/exports/open", json={"path": "/Applications/Safari.app"}).status_code == 404

    r = client.post("/api/applications/meeting/export", json={"output": str(tmp_path)})
    assert r.status_code == 200
    exported_path = r.json()["path"]

    r_open = client.post("/api/applications/exports/open", json={"path": exported_path})
    assert r_open.status_code == 200
    assert r_open.json() == {"ok": True}
    assert len(launched) == 1

    if sys.platform == "darwin":
        apps_dir = Path("~/Applications").expanduser()
        r_mac = client.post("/api/applications/meeting/export", json={"output": "~/Applications"})
        assert r_mac.status_code == 200
        assert apps_dir.is_dir()
