from __future__ import annotations

import hashlib
import json
import base64
import mimetypes
import os
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from openprogram.host._platform.filesystem import register_web_media_types
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.programs.applications.office_editor.install import OFFICE_DOWNLOAD_BYTES


def _pack(root: Path) -> None:
    assets = {
        "office-host.html": b"<!doctype html><script>window.officeHost = true</script>",
        "reset.html": b"<!doctype html><title>reset</title>",
        "document_editor_service_worker.js": b"importScripts('/sw.js');",
        "sw.js": b"self.addEventListener('fetch', () => {});",
        "plugins.json": b"{}",
        "themes.json": b"{}",
        "onlyoffice-runtime-assets.json": b"{\"version\":1}",
        "web-apps/apps/api/documents/api.js": b"window.DocsAPI = {};",
        "wasm/x2t/x2t.wasm": b"\0asm\r\nfirst\r\n\x1arest" * 100,
        "fonts/example.woff2": b"font",
        "npm/public-api.js": b"export const editor = true;",
    }
    for relative, content in assets.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
    manifest = {
        "version": 1,
        "packageVersion": "0.3.34",
        "hostBuildId": "office-host-test",
        "source": "d15d12b6945be4d8b0f3aa1806120e740d2950ee",
        "licenses": ["LICENSE"],
        "assets": [
            {"path": path, "bytes": len(content), "sha256": hashlib.sha256(content).hexdigest()}
            for path, content in assets.items()
        ],
    }
    (root / "openprogram-office-assets.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "LICENSE").write_text("license", encoding="utf-8")


@pytest.fixture
def boundary_app(tmp_path: Path, monkeypatch):
    from openprogram.interfaces.server import optional_features
    from openprogram.programs._host import services
    from openprogram.programs.applications.office_editor.assets import OfficeAssetPack
    from openprogram.programs.applications.office_editor.feature import OfficeFeature
    from openprogram.programs.applications.office_editor.service import OfficeEditorService
    from openprogram.state import paths as state_paths

    root = tmp_path / "office"
    _pack(root)
    pack = OfficeAssetPack.from_root(root)
    service = OfficeEditorService(pack)
    # An install from a document is the Features page's download of the Office row.
    monkeypatch.setattr(state_paths, "get_state_dir", lambda: tmp_path / "state")
    monkeypatch.setattr(services, "load_programs", lambda: None)
    monkeypatch.setattr(optional_features, "_features", lambda: list(optional_features._provided_features()))
    monkeypatch.setattr(optional_features, "_announce", lambda: None)
    monkeypatch.setattr(optional_features, "_jobs", {})
    withdraw = services.provide("application:office_editor", "feature.office", OfficeFeature(service))
    app = FastAPI()
    app.state.office = service

    from openprogram.interfaces.server.routes.files.office_assets import register
    register(app, office=lambda: app.state.office)

    @app.get("/api/x")
    async def api():
        return {"ok": True}

    state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )
    app.state.owner_auth = state
    yield OwnerAuthMiddleware(app, auth_state=state, office=lambda: app.state.office), pack
    withdraw()


def test_valid_office_host_assets_are_public_and_manifest_bound(boundary_app):
    app, _ = boundary_app
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        response = client.get(
            "/office-host.html",
            headers={"host": "host-abc.office.localhost:18100"},
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "connect-src 'self'" in response.headers["content-security-policy"]
    assert "frame-ancestors 'self' http://127.0.0.1:18100" in response.headers["content-security-policy"]
    assert "set-cookie" not in response.headers


def test_the_selection_plugin_is_served_beside_the_pack_on_the_editors_origin(boundary_app):
    import re

    from openprogram.programs.applications.office_editor import host

    app, _ = boundary_app
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        offered = client.get("/api/documents/office-host?session_id=abc", headers={
            "origin": "http://127.0.0.1:18100", "authorization": "Bearer " + app.auth_state.token}).json()["selection"]
        office = {"host": "host-abc.office.localhost:18100"}
        config = client.get(offered["configUrl"], headers=office)
        folder = offered["configUrl"].removesuffix("config.json")
        page = client.get(folder + config.json()["variations"][0]["url"] + "?lang=en", headers=office)
        script = client.get(folder + re.search(r'src="([^"]+)"', page.text)[1], headers=office)
        assert client.get(folder + "README.md", headers=office).status_code == 404
        assert client.get(offered["configUrl"]).status_code != 200, "only the editor's origin has it"
    assert [response.status_code for response in (config, page, script)] == [200, 200, 200]
    # The three places that name the plugin agree, or the editor never lets it speak.
    assert offered["plugin"] == config.json()["guid"] == host.SELECTION_PLUGIN and f'"{host.SELECTION_PLUGIN}"' in script.text
    assert script.headers["content-type"].startswith("text/javascript") and page.headers["content-type"].startswith("text/html")
    assert "script-src 'self'" in page.headers["content-security-policy"] and "'self' http://127.0.0.1:18100" in page.headers["content-security-policy"]
    assert script.headers["cache-control"] == "no-store", "an update of the App changes it while the pack stays"


@pytest.mark.parametrize("path", ("wasm/x2t/x2t.wasm", "web-apps/apps/api/documents/api.js"))
def test_an_asset_arrives_byte_for_byte(boundary_app, path):
    app, pack = boundary_app
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        response = client.get(f"/{path}", headers={"host": "host-abc.office.localhost:18100"})
    assert response.content == (pack.root / path).read_bytes()
    assert int(response.headers["content-length"]) == len(response.content)


@pytest.mark.skipif(os.name != "nt", reason="only Windows keeps media types in the registry")
def test_a_script_keeps_its_type_whatever_the_registry_says(boundary_app):
    app, _ = boundary_app
    mimetypes.add_type("text/plain", ".js")  # What reading such a registry value leaves behind.
    try:
        with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
            response = client.get("/sw.js", headers={"host": "host-abc.office.localhost:18100"})
    finally:
        mimetypes.init()
        register_web_media_types()
    assert response.headers["content-type"].startswith("text/javascript")


def test_missing_office_pack_is_unavailable(boundary_app):
    app, pack = boundary_app
    pack.available = False
    pack.unavailable_reason = "managed runtime unavailable"
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        response = client.get(
            "/api/documents/office-host",
            headers={
                "origin": "http://127.0.0.1:18100",
                "host": "127.0.0.1:18100",
                "authorization": "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
            },
        )
    assert response.status_code == 200
    assert response.json()["available"] is False


def test_office_host_rejects_unknown_paths_methods_and_main_api(boundary_app):
    app, _ = boundary_app
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        headers = {"host": "host-abc.office.localhost:18100"}
        assert client.get("/../api/x", headers=headers).status_code in {404, 503}
        assert client.get("/unknown.js", headers=headers).status_code == 404
        assert client.post("/office-host.html", headers=headers).status_code == 405
        assert client.get("/api/x", headers={**headers, "authorization": "Bearer invalid"}).status_code == 404
        assert client.get("/office-host.html", headers={"host": "evil.office.localhost:18100"}).status_code == 403


@pytest.mark.parametrize(("field", "value"), (("source", "wrong-source"), ("packageVersion", "9.9.9")))
def test_unverified_source_or_package_closes_assets_and_availability(boundary_app, field, value):
    app, pack = boundary_app
    manifest_path = pack.root / "openprogram-office-assets.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest[field] = value
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    invalid = __import__("openprogram.programs.applications.office_editor.assets", fromlist=["OfficeAssetPack"]).OfficeAssetPack.from_root(pack.root)
    app.app.state.office.pack = invalid
    auth = {
        "origin": "http://127.0.0.1:18100",
        "host": "127.0.0.1:18100",
        "authorization": "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
    }
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        availability = client.get("/api/documents/office-host", headers=auth)
        asset = client.get("/office-host.html", headers={"host": "host-abc.office.localhost:18100"})
    assert invalid.available is False
    assert availability.status_code == 200
    assert availability.json()["available"] is False
    assert asset.status_code == 503


@pytest.mark.parametrize("kind", ("host_build_id", "asset_count", "license_count", "manifest_bytes"))
def test_manifest_bounds_close_assets_and_availability(boundary_app, kind):
    app, pack = boundary_app
    manifest_path = pack.root / "openprogram-office-assets.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if kind == "host_build_id":
        manifest["hostBuildId"] = "x" * 129
    elif kind == "asset_count":
        manifest["assets"] = manifest["assets"] * 1200
    elif kind == "license_count":
        manifest["licenses"] = ["LICENSE"] * 257
    else:
        manifest["padding"] = "x" * (4 * 1024 * 1024)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    invalid = __import__("openprogram.programs.applications.office_editor.assets", fromlist=["OfficeAssetPack"]).OfficeAssetPack.from_root(pack.root)
    app.app.state.office.pack = invalid
    auth = {
        "origin": "http://127.0.0.1:18100",
        "host": "127.0.0.1:18100",
        "authorization": "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
    }
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        availability = client.get("/api/documents/office-host", headers=auth)
        asset = client.get("/office-host.html", headers={"host": "host-abc.office.localhost:18100"})
    assert invalid.available is False
    assert availability.json()["available"] is False
    assert asset.status_code == 503


def test_availability_rejects_remote_allowed_origin_but_accepts_local_main_origin(boundary_app):
    app, pack = boundary_app
    state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=("https://remote.example",),
    )
    app.auth_state = state
    app.app.state.owner_auth = state
    token = "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    with TestClient(app, base_url="https://remote.example", client=("127.0.0.1", 50000)) as remote:
        remote_response = remote.get(
            "/api/documents/office-host?session_id=abc",
            headers={"origin": "https://remote.example", "authorization": token},
        )
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as local:
        local_response = local.get(
            "/api/documents/office-host?session_id=abc",
            headers={"origin": "http://127.0.0.1:18100", "authorization": token},
        )
    assert remote_response.json() == {"available": False, "reason": "local_main_origin_required"}
    assert local_response.json()["available"] is True


def test_parent_module_is_authenticated_and_uses_verified_pack(boundary_app):
    from openprogram.programs.applications.office_editor.assets import OFFICE_PATCH_SHA256
    app, pack = boundary_app
    url = f"/api/documents/office-module/{OFFICE_PATCH_SHA256}.js"
    auth = {"authorization": "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")}
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        assert client.get(url).status_code == 401
        response = client.get(url, headers=auth)
        assert response.status_code == 200
        assert response.content == b"export const editor = true;"
        assert "javascript" in response.headers["content-type"]
        (pack.root / "npm/public-api.js").write_bytes(b"tampered")
        assert client.get(url, headers=auth).status_code == 503
        assert client.get("/api/documents/office-module/unknown.js", headers=auth).status_code == 404


def test_missing_office_offers_install_without_downloading(boundary_app):
    app, pack = boundary_app
    pack.available = False
    auth = {"authorization": "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")}
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        response = client.get('/api/documents/office-host?session_id=abc', headers=auth)
        assert response.json()['installable'] is True
        assert response.json()['downloadBytes'] == OFFICE_DOWNLOAD_BYTES
        assert client.post('/api/documents/office-install').status_code == 401


def test_explicit_install_retries_and_activates_host_without_restart(boundary_app, monkeypatch):
    from copy import copy
    import openprogram.programs.applications.office_editor.install as installer
    app, pack = boundary_app
    installed = copy(pack)
    pack.available = False
    calls = []
    def download(progress=None):
        calls.append(True)
        if len(calls) == 1: raise OSError('offline')
        return installed
    monkeypatch.setattr(installer, 'download_office_pack', download)
    auth = {"authorization": "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
            "origin": "http://127.0.0.1:18100"}
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        assert client.get('/api/documents/office-host?session_id=abc', headers=auth).json()['installable']
        assert not calls
        assert client.post('/api/documents/office-install', headers=auth).status_code == 503
        assert not app.app.state.office.pack.available
        assert client.post('/api/documents/office-install', headers=auth).json()['installed']
        assert client.post('/api/documents/office-install', headers=auth).json()['installed']
        assert len(calls) == 2
        assert client.get('/api/documents/office-host?session_id=abc', headers=auth).json()['available']
        assert client.get('/office-host.html', headers={'host':'host-abc.office.localhost:18100'}).status_code == 200


def test_install_for_a_version_no_release_serves_says_which_update_brings_office(boundary_app, monkeypatch):
    import openprogram.programs.applications.office_editor.install as installer
    app, pack = boundary_app
    pack.available = False
    def download(progress=None):
        raise installer.OfficeArchiveUnpublished('1.2.0')
    monkeypatch.setattr(installer, 'download_office_pack', download)
    auth = {"authorization": "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
            "origin": "http://127.0.0.1:18100"}
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        response = client.post('/api/documents/office-install', headers=auth)
    assert response.status_code == 503
    body = response.json()
    assert body['code'] == 'office_release_missing'
    assert body['version'] == '1.2.0' and body['updateTo'] == '1.3.0'
    assert 'Update OpenProgram to 1.3.0 or newer' in body['error']


def test_an_install_cancelled_on_the_features_page_offers_the_install_again(boundary_app, monkeypatch):
    from openprogram.interfaces.server import optional_features
    import openprogram.programs.applications.office_editor.install as installer
    app, pack = boundary_app
    pack.available = False

    def download(progress=None):
        # Cancel on the Features page stops the download at its next report.
        with optional_features._lock:
            optional_features._jobs["office"]["cancel"] = True
        progress(0.1)
    monkeypatch.setattr(installer, 'download_office_pack', download)
    auth = {"authorization": "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
            "origin": "http://127.0.0.1:18100"}
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        response = client.post('/api/documents/office-install', headers=auth)
    assert response.status_code == 409 and response.json()['code'] == 'office_install_cancelled'
    assert "office" not in optional_features._jobs


def test_concurrent_install_requests_download_once(boundary_app, monkeypatch):
    import asyncio
    from copy import copy
    import httpx
    import openprogram.programs.applications.office_editor.install as installer
    app, pack = boundary_app
    installed = copy(pack)
    pack.available = False
    calls = []
    def download(progress=None):
        calls.append(True)
        return installed
    monkeypatch.setattr(installer, 'download_office_pack', download)
    auth = {"authorization": "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
            "origin": "http://127.0.0.1:18100"}
    async def requests():
        transport = httpx.ASGITransport(app=app, client=('127.0.0.1', 50000))
        async with httpx.AsyncClient(transport=transport, base_url='http://127.0.0.1:18100', headers=auth) as client:
            responses = await asyncio.gather(*(client.post('/api/documents/office-install') for _ in range(3)))
        assert all(response.json().get('installed') for response in responses)
    asyncio.run(requests())
    assert len(calls) == 1


def test_install_rejects_authenticated_remote_origin(boundary_app, monkeypatch):
    import openprogram.programs.applications.office_editor.install as installer
    app, _ = boundary_app
    state = OwnerAuthState.from_raw_token(bytes(range(32)), owner_principal_id='owner/install/0123456789abcdef',
        bind_host='127.0.0.1', port=18100, allowed_origins=('https://remote.example',))
    app.auth_state = state
    app.app.state.owner_auth = state
    calls = []
    monkeypatch.setattr(installer, 'download_office_pack', lambda progress=None: calls.append(True))
    token = 'Bearer ' + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip('=')
    try:
        with TestClient(app, base_url='https://remote.example', client=('127.0.0.1', 50000)) as client:
            response = client.post('/api/documents/office-install', headers={'origin':'https://remote.example','authorization':token})
        assert response.status_code == 403
        assert response.json()['reason'] == 'local_main_origin_required'
        assert not calls
    finally:
        state.close()


def test_disabled_office_editor_leaves_download_only(boundary_app):
    app, _ = boundary_app
    app.app.state.office = None
    auth = {"authorization": "Bearer " + base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("="),
            "origin": "http://127.0.0.1:18100"}
    from openprogram.programs.applications.office_editor.assets import OFFICE_PATCH_SHA256
    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        assert client.get("/api/documents/office-host?session_id=abc", headers=auth).json() == {
            "available": False, "reason": "office_editor_disabled"}
        install = client.post("/api/documents/office-install", headers=auth)
        assert install.status_code == 404 and install.json()["code"] == "office_editor_disabled"
        assert client.get(f"/api/documents/office-module/{OFFICE_PATCH_SHA256}.js", headers=auth).status_code == 404
        # No isolated Office origin exists: its Host is refused like any other.
        assert client.get("/office-host.html", headers={"host": "host-abc.office.localhost:18100"}).status_code in {400, 403}
        assert client.get("/api/x", headers=auth).json() == {"ok": True}


def test_runtime_deferred_verification_verifies_on_first_serve_and_rejects_same_size_tamper(tmp_path: Path):
    from openprogram.programs.applications.office_editor.assets import OfficeAssetPack
    from openprogram.programs.applications.office_editor.service import OfficeEditorService

    root = tmp_path / "office-deferred"
    _pack(root)
    pack = OfficeAssetPack.from_root(root, verify_contents=False)
    assert pack.available
    assert "office-host.html" in pack.verified
    assert "npm/public-api.js" in pack.verified
    assert "wasm/x2t/x2t.wasm" not in pack.verified

    service = OfficeEditorService(pack)
    app = FastAPI()
    state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )
    wrapped = OwnerAuthMiddleware(app, auth_state=state, office=lambda: service)
    host_headers = {"host": "host-abc.office.localhost:18100"}
    with TestClient(wrapped, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        first = client.get("/wasm/x2t/x2t.wasm", headers=host_headers)
        assert first.status_code == 200
        assert first.content == (root / "wasm/x2t/x2t.wasm").read_bytes()
        assert "wasm/x2t/x2t.wasm" in pack.verified
        assert first.headers["accept-ranges"] == "bytes"
        etag = first.headers["etag"]
        revalidated = client.get("/wasm/x2t/x2t.wasm", headers={**host_headers, "if-none-match": etag})
        assert revalidated.status_code == 304

    # Same-length tampering before first serve must still be caught by SHA-256 and never sent.
    tampered_root = tmp_path / "office-tampered"
    _pack(tampered_root)
    target = tampered_root / "wasm/x2t/x2t.wasm"
    original = target.read_bytes()
    st = target.stat()
    target.write_bytes(b"X" * len(original))
    os.utime(target, ns=(st.st_atime_ns, st.st_mtime_ns))
    tampered_pack = OfficeAssetPack.from_root(tampered_root, verify_contents=False)
    assert tampered_pack.available
    assert "wasm/x2t/x2t.wasm" not in tampered_pack.verified
    tampered_app = OwnerAuthMiddleware(FastAPI(), auth_state=state, office=lambda: OfficeEditorService(tampered_pack))
    with TestClient(tampered_app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        denied = client.get("/wasm/x2t/x2t.wasm", headers=host_headers)
    assert denied.status_code == 503
    assert b"XXXX" not in denied.content
    state.close()


def test_office_host_ignores_stale_brotli_and_supports_range_head_without_loopback_gzip(tmp_path: Path):
    from openprogram.interfaces.server import frontend
    from openprogram.programs.applications.office_editor.assets import OfficeAssetPack
    from openprogram.programs.applications.office_editor.service import OfficeEditorService

    root = tmp_path / "office-br"
    _pack(root)
    stale_html_br = b"stale-unpatched-html-br"
    stale_wasm_br = b"stale-brotli-payload"
    (root / "office-host.html.br").write_bytes(stale_html_br)
    (root / "wasm/x2t/x2t.wasm.br").write_bytes(stale_wasm_br)
    manifest_path = root / "openprogram-office-assets.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for rel, content in (("office-host.html.br", stale_html_br), ("wasm/x2t/x2t.wasm.br", stale_wasm_br)):
        manifest["assets"].append({
            "path": rel,
            "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        })
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    pack = OfficeAssetPack.from_root(root)
    service = OfficeEditorService(pack)
    app = FastAPI()
    state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )
    app.add_middleware(OwnerAuthMiddleware, auth_state=state, office=lambda: service)
    frontend.mount_frontend(app)
    host_headers = {"host": "host-abc.office.localhost:18100"}

    expected_html = (root / "office-host.html").read_bytes()
    expected_wasm = (root / "wasm/x2t/x2t.wasm").read_bytes()
    expected_script_hash = base64.b64encode(hashlib.sha256(b"window.officeHost = true").digest()).decode()

    with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
        # Stale .br siblings must NEVER be substituted for patched HTML or JS/WASM files.
        with client.stream("GET", "/office-host.html", headers={**host_headers, "accept-encoding": "gzip, deflate, br"}) as html_resp:
            html_wire = b"".join(html_resp.iter_raw())
        assert html_resp.status_code == 200
        assert "content-encoding" not in html_resp.headers
        assert html_wire == expected_html
        assert f"'sha256-{expected_script_hash}'" in html_resp.headers["content-security-policy"]

        with client.stream("GET", "/wasm/x2t/x2t.wasm", headers={**host_headers, "accept-encoding": "gzip, br"}) as wasm_resp:
            wasm_wire = b"".join(wasm_resp.iter_raw())
        assert wasm_resp.status_code == 200
        assert "content-encoding" not in wasm_resp.headers
        assert wasm_resp.headers["content-type"] == "application/wasm"
        assert wasm_wire == expected_wasm

        # Byte-range requests serve uncompressed 206 Partial Content.
        ranged = client.get("/wasm/x2t/x2t.wasm", headers={**host_headers, "accept-encoding": "br", "range": "bytes=0-15"})
        assert ranged.status_code == 206
        assert "content-encoding" not in ranged.headers
        assert ranged.headers["content-range"] == f"bytes 0-15/{len(expected_wasm)}"
        assert ranged.content == expected_wasm[:16]

        bad_range = client.get("/wasm/x2t/x2t.wasm", headers={**host_headers, "range": "bytes=999999-"})
        assert bad_range.status_code == 416

        head = client.head("/wasm/x2t/x2t.wasm", headers={**host_headers, "accept-encoding": "identity"})
        assert head.status_code == 200
        assert int(head.headers["content-length"]) == len(expected_wasm)
        assert head.content == b""
    state.close()
