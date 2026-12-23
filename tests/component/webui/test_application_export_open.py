"""Tests for /api/applications/exports/open and ~/Applications folder creation."""
from __future__ import annotations

from pathlib import Path
import sys
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from openprogram.host._platform import file_manager
from openprogram.interfaces.server.routes.catalog import applications
from openprogram.programs._host.ui import export


def test_open_command_per_platform():
    assert file_manager.open_command("/Users/a/Demo.app", platform="darwin") == ["open", "/Users/a/Demo.app"]
    # A folder: its launcher starts, instead of the file manager showing the folder.
    assert file_manager.open_command(r"C:\R&D\Demo", platform="win32")[-1][1:-1] == r'"C:\R&D\Demo\run.cmd"'
    command = file_manager.open_command("/tmp/Demo", platform="linux", environ={"DISPLAY": ":0"})
    assert [part.replace("\\", "/") for part in command] == ["/bin/sh", "/tmp/Demo/run.sh"]
    with pytest.raises(file_manager.NoFileManager):
        file_manager.open_command("/tmp/Demo", platform="linux", environ={})


@pytest.mark.skipif(sys.platform == "darwin", reason="an export is an .app there")
@pytest.mark.parametrize("folder", ["R&D", "with space", "100% (x)"])
def test_an_exported_folder_starts_its_launcher(folder, monkeypatch, tmp_path):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("OPENPROGRAM_PROFILE", "dev")
    monkeypatch.setenv("PYTHONHOME", "elsewhere")
    target = tmp_path / folder / "Demo"
    target.mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        file_manager.open_application(str(target))
    (target / "run.cmd").write_text(
        '@echo off\r\n>"%~dp0started" echo [%OPENPROGRAM_PROFILE%%PYTHONHOME%]\r\n', encoding="ascii", newline="")
    (target / "run.sh").write_text(
        'echo "[$OPENPROGRAM_PROFILE$PYTHONHOME]" > "$(dirname "$0")/started"\n', encoding="ascii", newline="\n")
    file_manager.open_application(str(target))
    started = target / "started"
    deadline = time.monotonic() + 30
    while not started.exists() or not started.read_text():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert started.read_text().strip() == "[]"


def test_export_open_guarded_by_session_exports_and_darwin_apps_mkdir(monkeypatch, tmp_path):
    launched: list[list[str]] = []

    def fake_export(app_id, output, **kwargs):
        out = Path(output).expanduser() / f"{app_id}.app"
        out.mkdir(parents=True, exist_ok=True)
        for launcher in ("run.cmd", "run.sh"):
            (out / launcher).write_text("", encoding="utf-8")
        return {"path": str(out), "size": 4096}

    monkeypatch.setattr(export, "export", fake_export)
    monkeypatch.setattr(file_manager.subprocess, "Popen", lambda cmd, **_options: launched.append(list(cmd)))
    monkeypatch.setenv("DISPLAY", ":0")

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
        monkeypatch.setenv("HOME", str(tmp_path))
        apps_dir = Path("~/Applications").expanduser()
        r_mac = client.post("/api/applications/meeting/export", json={"output": "~/Applications"})
        assert r_mac.status_code == 200
        assert apps_dir.is_dir()
