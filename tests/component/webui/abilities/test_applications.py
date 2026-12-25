from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient


def test_application_register_open_and_revoke(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    from openprogram.interfaces.server.routes.catalog import applications

    source = tmp_path / "source"
    source.mkdir()
    (source / "index.html").write_text("<h1>Calculator</h1>")
    (source / "application.json").write_text(json.dumps({
        "id": "local.calculator", "title": "Calculator", "version": "1.0.0",
        "ui": {"root": ".", "entry": "index.html"}, "scope": "global",
    }))
    app = FastAPI()
    applications.register(app)
    with TestClient(app) as client:
        installed = client.post("/api/applications/install", json={"path": str(source)})
        assert installed.status_code == 200, installed.text
        assert client.get("/api/applications").json()["applications"][0]["id"] == "local.calculator"
        opened = client.post("/api/applications/local.calculator/open", json={}).json()
        assert opened["instance_id"]
        html = client.get(opened["ui_url"])
        assert "Calculator" in html.text
        assert "sandbox allow-scripts" in html.headers["content-security-policy"]
        # The UI is served from the source directory: nothing was copied.
        assert not (tmp_path / ".openprogram" / "applications" / "versions").exists()
        (source / "index.html").write_text("changed in the source")
        assert "changed in the source" in client.get(opened["ui_url"]).text
        assert client.delete("/api/applications/local.calculator").status_code == 200
        assert client.get(opened["ui_url"]).status_code == 404


def test_upgrade_rejects_schema_changes_and_storage_conflicts(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    from openprogram.interfaces.server.routes.catalog import applications
    source = tmp_path / 'versioned'
    source.mkdir()
    definition = {'id': 'test.versioned', 'title': 'Versioned', 'version': '1', 'capabilities': ['storage.app']}
    (source / 'index.html').write_text('<!doctype html><h1>Original</h1>')
    (source / 'application.json').write_text(json.dumps(definition))
    app = FastAPI()
    applications.register(app)
    with TestClient(app) as client:
        assert client.post('/api/applications/install', json={'path': str(source)}).status_code == 200
        opened = client.post('/api/applications/test.versioned/open', json={}).json()
        state_url = '/api/application-instances/' + opened['instance_id'] + '/state'
        assert client.put(state_url, json={'value': {'note': 'preserved'}, 'version': 0}).status_code == 200
        assert client.put(state_url, json={'value': {'note': 'lost'}, 'version': 0}).status_code == 400
        definition['dataSchema'] = 2
        (source / 'application.json').write_text(json.dumps(definition))
        assert client.post('/api/applications/install', json={'path': str(source), 'replace': True}).status_code == 400
        assert 'Original' in client.get(opened['ui_url']).text
        assert client.get(state_url).json()['value'] == {'note': 'preserved'}
        assert client.patch('/api/applications/test.versioned', json={'enabled': False}).status_code == 200
        assert client.get(opened['ui_url']).status_code == 404
        assert client.post('/api/applications/test.versioned/open', json={}).status_code == 404

        assert client.delete('/api/applications/test.versioned').status_code == 200
        rejected = client.post('/api/applications/install', json={'path': str(source), 'replace': True})
        assert rejected.status_code == 400
        assert 'migration' in rejected.json()['error']
        definition['dataSchema'] = 1
        definition['scope'] = 'project'
        (source / 'application.json').write_text(json.dumps(definition))
        rejected = client.post('/api/applications/install', json={'path': str(source), 'replace': True})
        assert rejected.status_code == 400
        assert 'migration' in rejected.json()['error']
        definition['scope'] = 'global'
        (source / 'application.json').write_text(json.dumps(definition))
        assert client.post('/api/applications/install', json={'path': str(source), 'replace': True}).status_code == 200
        restored = client.post('/api/applications/test.versioned/open', json={}).json()
        assert restored['instance_id'] == opened['instance_id']
        assert client.get(state_url).json()['value'] == {'note': 'preserved'}


def test_application_environments_seed_from_the_real_python_behind_a_named_launcher(tmp_path, monkeypatch):
    import sys
    from openprogram.programs._host.ui import catalog
    from openprogram.operations.self_update.github_release import detect

    base = tmp_path / "python"
    real = base / ("python.exe" if sys.platform == "win32" else f"bin/python{sys.version_info[0]}.{sys.version_info[1]}")
    real.parent.mkdir(parents=True)
    real.write_text("")
    monkeypatch.setattr(detect, "managed_runtime_root", lambda: None)
    monkeypatch.setattr(sys, "base_prefix", str(base))
    monkeypatch.setattr(sys, "executable", str(tmp_path / "OpenProgram Dev.app" / "Contents" / "MacOS" / "OpenProgram Dev"))
    assert catalog.base_interpreter() == str(real)

    real.unlink()
    assert catalog.base_interpreter() == sys.executable


def _stub_venv_runner(calls, delay=0.0):
    import time
    from pathlib import Path

    def fake_run(cmd, check=False, capture_output=False, timeout=None):
        if len(cmd) >= 3 and cmd[1:3] == ["-m", "venv"]:
            calls.append(list(cmd))
            if delay:
                time.sleep(delay)
            env_dir = Path(cmd[-1])
            base = Path(cmd[0])
            py = env_dir / ("Scripts/python.exe" if base.suffix == ".exe" else "bin/python")
            py.parent.mkdir(parents=True, exist_ok=True)
            if not py.exists() and not py.is_symlink():
                py.symlink_to(base)
            (env_dir / "lib" / "python3.12" / "site-packages").mkdir(parents=True, exist_ok=True)
            (env_dir / "pyvenv.cfg").write_text(f"home = {base.parent}\n", encoding="utf-8")
        return None

    return fake_run


def test_ensure_environment_rebuilds_when_python_symlink_is_broken(tmp_path, monkeypatch):
    import site
    import subprocess
    from openprogram.programs._host.ui import catalog

    base = tmp_path / "base" / "bin" / "python3.12"
    base.parent.mkdir(parents=True)
    base.write_text("")
    missing = tmp_path / "gone" / "bin" / "python3.12"

    monkeypatch.setattr(catalog, "home", lambda: tmp_path / "rt")
    monkeypatch.setattr(catalog, "base_interpreter", lambda: str(base))
    monkeypatch.setattr(site, "getsitepackages", lambda: [str(tmp_path / "host-site")])

    defn = {"id": "test.broken", "backend": {"kind": "python", "entry": "b:ops", "dependencies": []}}
    key = catalog.environment_key(defn)
    exe = catalog.python_path(key)
    env_dir = exe.parent.parent
    exe.parent.mkdir(parents=True)
    exe.symlink_to(missing)
    (env_dir / ".openprogram-ready").write_text(key, encoding="utf-8")

    calls = []
    monkeypatch.setattr(subprocess, "run", _stub_venv_runner(calls))

    got = catalog.ensure_environment(defn)
    assert got == exe
    assert got.is_file()
    assert got.resolve() == base.resolve()
    assert len(calls) == 1
    assert (env_dir / ".openprogram-ready").read_text(encoding="utf-8") == f"{key}\n{base.resolve()}\n"


def test_ensure_environment_rebuilds_when_base_interpreter_changes(tmp_path, monkeypatch):
    import site
    import subprocess
    from openprogram.programs._host.ui import catalog

    base_v1 = tmp_path / "v1" / "bin" / "python3.12"
    base_v2 = tmp_path / "v2" / "bin" / "python3.12"
    for b in (base_v1, base_v2):
        b.parent.mkdir(parents=True)
        b.write_text("")

    current = [str(base_v1)]
    monkeypatch.setattr(catalog, "home", lambda: tmp_path / "rt")
    monkeypatch.setattr(catalog, "base_interpreter", lambda: current[0])
    monkeypatch.setattr(site, "getsitepackages", lambda: [str(tmp_path / "host-site")])

    calls = []
    monkeypatch.setattr(subprocess, "run", _stub_venv_runner(calls))

    defn = {"id": "test.upgrade", "backend": {"kind": "python", "entry": "b:ops", "dependencies": []}}
    key = catalog.environment_key(defn)
    exe = catalog.ensure_environment(defn)
    env_dir = exe.parent.parent
    assert exe.resolve() == base_v1.resolve()
    assert len(calls) == 1

    # Switching base_interpreter (even while base_v1 still exists) forces a rebuild.
    current[0] = str(base_v2)
    exe = catalog.ensure_environment(defn)
    assert exe.resolve() == base_v2.resolve()
    assert len(calls) == 2

    # Legacy key-only marker that already points to base_v2 is upgraded in place without rebuilding.
    ready = env_dir / ".openprogram-ready"
    ready.write_text(key, encoding="utf-8")
    exe = catalog.ensure_environment(defn)
    assert len(calls) == 2
    assert ready.read_text(encoding="utf-8") == f"{key}\n{base_v2.resolve()}\n"

    # Legacy key-only marker pointing at stale base_v1 is rebuilt against base_v2.
    ready.write_text(key, encoding="utf-8")
    exe.unlink()
    exe.symlink_to(base_v1)
    exe = catalog.ensure_environment(defn)
    assert len(calls) == 3
    assert exe.resolve() == base_v2.resolve()


def test_ensure_environment_refreshes_host_pth_without_rebuilding(tmp_path, monkeypatch):
    import site
    import subprocess
    from openprogram.programs._host.ui import catalog

    base = tmp_path / "base" / "bin" / "python3.12"
    base.parent.mkdir(parents=True)
    base.write_text("")

    sites = [[str(tmp_path / "site1")]]
    monkeypatch.setattr(catalog, "home", lambda: tmp_path / "rt")
    monkeypatch.setattr(catalog, "base_interpreter", lambda: str(base))
    monkeypatch.setattr(site, "getsitepackages", lambda: sites[0])

    calls = []
    monkeypatch.setattr(subprocess, "run", _stub_venv_runner(calls))

    defn = {"id": "test.pth", "backend": {"kind": "python", "entry": "b:ops", "dependencies": []}}
    exe = catalog.ensure_environment(defn)
    pth = exe.parent.parent / "lib" / "python3.12" / "site-packages" / "openprogram-host.pth"
    assert pth.read_text(encoding="locale") == f"{tmp_path / 'site1'}\n"
    assert len(calls) == 1

    sites[0] = [str(tmp_path / "site2")]
    exe2 = catalog.ensure_environment(defn)
    assert exe2 == exe
    assert len(calls) == 1
    assert pth.read_text(encoding="locale") == f"{tmp_path / 'site2'}\n"


def test_ensure_environment_serializes_concurrent_builds(tmp_path, monkeypatch):
    import site
    import subprocess
    from concurrent.futures import ThreadPoolExecutor
    from openprogram.programs._host.ui import catalog

    base = tmp_path / "base" / "bin" / "python3.12"
    base.parent.mkdir(parents=True)
    base.write_text("")

    monkeypatch.setattr(catalog, "home", lambda: tmp_path / "rt")
    monkeypatch.setattr(catalog, "base_interpreter", lambda: str(base))
    monkeypatch.setattr(site, "getsitepackages", lambda: [str(tmp_path / "host-site")])

    calls = []
    monkeypatch.setattr(subprocess, "run", _stub_venv_runner(calls, delay=0.05))

    defn = {"id": "test.concurrent", "backend": {"kind": "python", "entry": "b:ops", "dependencies": []}}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: catalog.ensure_environment(defn), range(2)))

    assert results[0] == results[1]
    assert results[0].is_file()
    assert len(calls) == 1
