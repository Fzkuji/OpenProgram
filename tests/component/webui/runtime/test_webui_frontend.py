"""webui/frontend.py — static-export serving + build gate (single-port)."""
from __future__ import annotations

import gzip
import mimetypes
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openprogram.host._platform.filesystem import register_web_media_types
from openprogram.interfaces.server import frontend


@pytest.fixture()
def out_tree(tmp_path, monkeypatch):
    """A fake apps/web/out/ export plus monkeypatched locators."""
    wd = tmp_path / "web"
    out = wd / "out"
    (out / "_next" / "static" / "chunks").mkdir(parents=True)
    (out / "_next" / "static" / "chunks" / "app.js").write_text("js")
    (out / "_next" / "static" / "app.css").write_text("css")
    (out / "icons").mkdir()
    (out / "icons" / "mark.svg").write_text("<svg></svg>")
    (out / "icons" / "icon-512.png").write_bytes(b"png")
    (out / "fonts").mkdir()
    (out / "fonts" / "inter.woff2").write_bytes(b"woff2")
    (out / "index.html").write_text("<html>index</html>")
    (out / "chat.html").write_text("<html>chat</html>")
    (out / "skills.html").write_text("<html>skills</html>")
    (out / "settings").mkdir()
    (out / "settings" / "providers.html").write_text("<html>providers</html>")
    monkeypatch.setattr(frontend, "web_dir", lambda: wd)
    monkeypatch.setattr(frontend, "out_dir", lambda: out)
    return wd, out


@pytest.fixture()
def client(out_tree):
    from fastapi import FastAPI
    from fastapi.responses import Response, StreamingResponse
    from fastapi.testclient import TestClient

    app = FastAPI()

    @app.get("/api/ping")
    async def ping():
        return {"pong": True}

    @app.get("/api/events")
    async def events():
        return StreamingResponse(
            iter(["data: " + ("event" * 200) + "\n\n"]),
            media_type="text/event-stream",
        )

    @app.get("/api/precompressed")
    async def precompressed():
        return Response(
            gzip.compress(b"already encoded" * 100),
            media_type="text/plain",
            headers={"Content-Encoding": "gzip"},
        )

    @app.get("/api/file-raw")
    async def file_raw():
        return Response(b"\x89PNG\r\n\x1a\n" + b"png" * 400, media_type="image/png")

    @app.get("/files/raw")
    async def files_raw():
        return Response(b"wOF2" + b"font" * 400, media_type="font/woff2")

    frontend.mount_frontend(app)
    return TestClient(app)


def test_api_routes_win_over_catch_all(client):
    r = client.get("/api/ping")
    assert r.status_code == 200
    assert r.json() == {"pong": True}


def test_html_served_with_no_cache(client):
    r = client.get("/chat")
    assert r.status_code == 200
    assert "chat" in r.text
    assert r.headers["cache-control"] == "no-cache"


@pytest.mark.skipif(os.name != "nt", reason="only Windows keeps media types in the registry")
def test_a_script_is_served_as_one_whatever_the_registry_says(out_tree):
    mimetypes.add_type("text/plain", ".js")  # What reading such a registry value leaves behind.
    try:
        app = FastAPI()
        frontend.mount_frontend(app)
        response = TestClient(app).get("/_next/static/chunks/app.js")
    finally:
        mimetypes.init()
        register_web_media_types()
    assert response.headers["content-type"].startswith("text/javascript")


def test_next_static_immutable_cache(client):
    r = client.get("/_next/static/chunks/app.js")
    assert r.status_code == 200
    assert "immutable" in r.headers["cache-control"]


def _store(out, path, source):
    """A file as a build leaves it: with its compressed files beside it."""
    target = out / path.lstrip("/")
    target.write_bytes(source)
    target.with_name(target.name + ".gz").write_bytes(gzip.compress(source, 9, mtime=0))
    target.with_name(target.name + ".br").write_bytes(b"br:" + target.name.encode())
    return target


def _raw(client, path, accept, **headers):
    with client.stream("GET", path, headers={"Accept-Encoding": accept, **headers}) as response:
        return response, b"".join(response.iter_raw())


@pytest.mark.parametrize("path", ["/_next/static/chunks/app.js", "/_next/static/app.css"])
def test_another_computer_gets_the_files_compressed_at_build(client, out_tree, path):
    _wd, out = out_tree
    source = b"const payload = 'compressible';\n" * 400
    stored = _store(out, path, source)

    for accept, coding, body in (
        ("gzip, deflate, br, zstd", "br", stored.with_name(stored.name + ".br").read_bytes()),
        ("gzip, deflate", "gzip", stored.with_name(stored.name + ".gz").read_bytes()),
        ("identity", None, source),
    ):
        response, sent = _raw(client, path, accept)
        assert response.status_code == 200
        assert response.headers.get("content-encoding") == coding
        assert sent == body
        assert int(response.headers["content-length"]) == len(body)
        plain, _ = _raw(client, path, "identity")
        assert response.headers["content-type"] == plain.headers["content-type"]
        assert response.headers["cache-control"] == plain.headers["cache-control"]
        assert ("Accept-Encoding" in response.headers.get("vary", "")) or coding is None


def test_this_computer_gets_the_files_themselves(client, out_tree, monkeypatch):
    _wd, out = out_tree
    source = b"const payload = 'compressible';\n" * 400
    _store(out, "/_next/static/chunks/app.js", source)
    monkeypatch.setattr("openprogram.interfaces.server.ws_protocol.crosses_a_network", lambda _scope: False)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    frontend.mount_frontend(app)
    response, sent = _raw(TestClient(app), "/_next/static/chunks/app.js", "gzip, br")
    assert "content-encoding" not in response.headers
    assert sent == source


def test_a_file_without_compressed_ones_is_sent_as_it_is(client, out_tree):
    _wd, out = out_tree
    source = b"const payload = 'compressible';\n" * 400
    (out / "_next" / "static" / "chunks" / "app.js").write_bytes(source)
    response, sent = _raw(client, "/_next/static/chunks/app.js", "gzip, br")
    assert "content-encoding" not in response.headers
    assert sent == source


def test_other_text_is_compressed_when_it_is_sent(client, out_tree):
    _wd, out = out_tree
    source = b'<svg><path d="M0 0h10v10"/></svg>' * 400
    (out / "icons" / "mark.svg").write_bytes(source)
    response = client.get("/icons/mark.svg", headers={"Accept-Encoding": "gzip"})
    assert response.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in response.headers["vary"]
    assert response.content == source


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("/icons/icon-512.png", b"\x89PNG\r\n\x1a\n" + b"compressed-png" * 400),
        ("/fonts/inter.woff2", b"wOF2" + b"compressed-font" * 400),
    ],
)
def test_precompressed_static_formats_are_not_gzipped(client, out_tree, path, source):
    _wd, out = out_tree
    (out / path.lstrip("/")).write_bytes(source)

    response = client.get(path, headers={"Accept-Encoding": "gzip"})

    assert response.status_code == 200
    assert "content-encoding" not in response.headers
    assert response.content == source


@pytest.mark.parametrize(
    ("path", "query"),
    [
        ("/api/file-raw", {"path": "image.png"}),
        ("/files/raw", {"path": "font.woff2"}),
    ],
)
def test_precompressed_response_mime_is_not_gzipped(client, path, query):
    response = client.get(
        path,
        params=query,
        headers={"Accept-Encoding": "gzip"},
    )

    assert response.status_code == 200
    assert "content-encoding" not in response.headers


@pytest.mark.parametrize(
    ("accept_encoding", "compressed"),
    [
        ("gzip;q=0", False),
        ("GZip", True),
        ("gzip;q=0, *;q=1", False),
        ("gzip;q=0.5, *;q=0", True),
        ("br;q=1, *;q=0.5", True),
    ],
)
def test_gzip_accept_encoding_quality(client, out_tree, accept_encoding, compressed):
    _wd, out = out_tree
    source = b"const payload = 'compressible';\n" * 400
    stored = _store(out, "/_next/static/chunks/app.js", source)
    stored.with_name(stored.name + ".br").unlink()

    response = client.get(
        "/_next/static/chunks/app.js",
        headers={"Accept-Encoding": accept_encoding},
    )

    assert response.status_code == 200
    assert (response.headers.get("content-encoding") == "gzip") is compressed
    assert response.content == source


def test_gzip_excludes_sse_and_preserves_existing_encoding(client):
    events = client.get("/api/events", headers={"Accept-Encoding": "gzip"})
    assert events.status_code == 200
    assert "content-encoding" not in events.headers

    encoded = client.get(
        "/api/precompressed",
        headers={"Accept-Encoding": "gzip"},
    )
    assert encoded.status_code == 200
    assert encoded.headers["content-encoding"] == "gzip"
    assert encoded.content == b"already encoded" * 100


def test_spa_fallback_nearest_ancestor_page(client):
    # /skills/<name> has no exported file — falls back to skills.html.
    assert "skills" in client.get("/skills/pdf").text
    # nested ancestor: /settings/providers/<id> → settings/providers.html
    assert "providers" in client.get("/settings/providers/openai").text


def test_spa_fallback_unknown_path_serves_chat_shell(client):
    r = client.get("/s/abc123")
    assert r.status_code == 200
    assert "chat" in r.text


def test_path_traversal_falls_back(client):
    r = client.get("/..%2f..%2fetc%2fpasswd")
    assert r.status_code == 200
    assert "passwd" not in r.text


def test_build_gate_skips_when_fresh(out_tree, monkeypatch):
    calls = []
    monkeypatch.setattr(frontend, "_run", lambda *a, **k: calls.append(a))
    frontend.ensure_frontend_built()  # out/index.html newer than sources
    assert calls == []


def test_build_gate_rebuilds_when_stale(out_tree, monkeypatch):
    wd, out = out_tree
    app_dir = wd / "app"
    app_dir.mkdir()
    src = app_dir / "page.tsx"
    src.write_text("x")
    import os
    future = (out / "index.html").stat().st_mtime + 100
    os.utime(src, (future, future))

    calls = []

    def fake_run(cmd, cwd, what):
        calls.append(what)

    monkeypatch.setattr(frontend, "_run", fake_run)
    monkeypatch.setattr(frontend.shutil, "which", lambda _: "/usr/bin/npm")
    frontend.ensure_frontend_built()
    assert calls == ["npm install", "npm workspace build"]


def test_build_gate_errors_without_out_and_npm(out_tree, monkeypatch):
    wd, out = out_tree
    import shutil as _sh
    _sh.rmtree(out)
    (wd / "app").mkdir(exist_ok=True)
    monkeypatch.setattr(frontend.shutil, "which", lambda _: None)
    with pytest.raises(RuntimeError, match="npm is not in PATH"):
        frontend.ensure_frontend_built()


def test_installed_package_prefers_bundled_frontend(tmp_path, monkeypatch):
    bundled = (
        tmp_path
        / "site-packages"
        / "openprogram" / "interfaces" / "server"
        / "_frontend"
    )
    bundled.mkdir(parents=True)
    (bundled / "index.html").write_text("bundled", encoding="utf-8")
    checkout = tmp_path / "checkout" / "web" / "out"
    checkout.mkdir(parents=True)
    (checkout / "index.html").write_text("checkout", encoding="utf-8")

    monkeypatch.setattr(frontend, "packaged_out_dir", lambda: bundled)
    monkeypatch.setattr(frontend, "repo_out_dir", lambda: checkout)
    monkeypatch.setattr(frontend, "web_dir", lambda: checkout.parent)

    assert frontend.out_dir() == bundled


def test_unknown_api_path_is_404_not_spa(client):
    r = client.get("/api/definitely-not-a-route")
    assert r.status_code == 404
    assert "text/html" not in r.headers.get("content-type", "")


def test_head_on_pages_matches_get_without_body(client):
    # Next.js <Link> prefetch issues HEAD for every page route; a GET-only
    # catch-all answered 405 and filled the console on each load.
    for path in ("/chat", "/skills/pdf", "/s/abc123"):
        get = client.get(path)
        head = client.head(path)
        assert head.status_code == 200, path
        assert head.content == b"", path
        assert head.headers["content-type"] == get.headers["content-type"], path
        assert head.headers["cache-control"] == get.headers["cache-control"], path


def test_head_on_unknown_api_path_is_404(client):
    r = client.head("/api/definitely-not-a-route")
    assert r.status_code == 404


@pytest.mark.parametrize("events", [False, True], ids=["poll", "events"])
def test_watch_frontend_reports_a_replaced_export_once(tmp_path, monkeypatch, events):
    import asyncio
    import shutil
    from openprogram.host._platform import changes, file_events

    out = tmp_path / "_frontend"
    out.mkdir()
    (out / "chat.html").write_text("old")
    monkeypatch.setattr(frontend, "out_dir", lambda: out)
    reported = []

    async def scenario():
        loop = asyncio.get_running_loop()
        stop, notified = asyncio.Event(), asyncio.Event()
        checked, missing = asyncio.Event(), asyncio.Event()
        present = frontend._present_export

        def observe():
            version = present()
            loop.call_soon_threadsafe((checked if version else missing).set)
            return version

        def report(version):
            reported.append(version)
            notified.set()

        monkeypatch.setattr(frontend, "_present_export", observe)
        task = asyncio.create_task(frontend.watch_frontend(stop, report, interval=0.02))
        try:
            async with asyncio.timeout(20):
                await checked.wait()
                assert reported == []
                staged = tmp_path / "staged"
                staged.mkdir()
                (staged / "chat.html").write_text("new export")
                shutil.rmtree(out)
                if not events:
                    # Polling sees the gap. File events may combine both changes.
                    await missing.wait()
                assert reported == []
                staged.rename(out)
                await notified.wait()
                # Only after the real change was reported, check the same export again.
                checked.clear()
                if events:
                    changes.signal(frontend._EXPORT_TOPIC)
                await checked.wait()
        finally:
            stop.set()
            await task

    assert not changes.file_events_available()
    try:
        if events:
            file_events.start()
        assert changes.file_events_available() is events
        asyncio.run(scenario())
    finally:
        if events:
            file_events.stop()
    assert reported == [frontend.export_id()] and reported[0]


def test_watch_frontend_looks_when_a_file_says_so_and_not_on_a_timer(tmp_path, monkeypatch):
    import asyncio
    from openprogram.host._platform import changes
    from openprogram.interfaces.server import frontend

    out = tmp_path / "_frontend"
    out.mkdir()
    (out / "chat.html").write_text("old")
    monkeypatch.setattr(frontend, "out_dir", lambda: out)
    monkeypatch.setattr(changes, "file_events_available", lambda: True)
    looks, reported, present = [], [], frontend._present_export
    monkeypatch.setattr(frontend, "_present_export", lambda: (looks.append(1), present())[1])

    async def scenario():
        stop = asyncio.Event()
        task = asyncio.create_task(frontend.watch_frontend(stop, reported.append, interval=0.02))
        await asyncio.sleep(0.4)
        assert len(looks) == 1
        (out / "chat.html").write_text("new export")
        changes.signal(frontend._EXPORT_TOPIC)
        await asyncio.sleep(0.2)
        assert len(looks) == 2 and reported == [frontend.export_id()]
        stop.set()
        await task

    asyncio.run(scenario())


def test_a_script_replaced_on_disk_is_sent_anew(client, out_tree):
    _wd, out = out_tree
    source = b"export const chunk = 'cached';\n" * 400
    _store(out, "/_next/static/chunks/app.js", source)

    first = client.get("/_next/static/chunks/app.js", headers={"Accept-Encoding": "gzip"})
    second = client.get("/_next/static/chunks/app.js", headers={"Accept-Encoding": "gzip"})
    for resp in (first, second):
        assert resp.status_code == 200
        assert resp.headers["content-encoding"] == "gzip"
        assert "Accept-Encoding" in resp.headers["vary"]
        assert "immutable" in resp.headers["cache-control"]
        assert resp.content == source

    updated = b"export const chunk = 'updated';\n" * 420
    _store(out, "/_next/static/chunks/app.js", updated)
    third = client.get("/_next/static/chunks/app.js", headers={"Accept-Encoding": "gzip"})
    assert third.status_code == 200
    assert third.content == updated


def test_scripts_are_found_without_comparing_the_api_routes(client):
    """Each script of a page was compared with about 600 API routes first,
    on the event loop, while the page's own requests waited."""
    from starlette.routing import Match

    path = "/_next/static/chunks/app.js"
    scope = {"type": "http", "method": "GET", "path": path, "root_path": "", "headers": [], "query_string": b""}
    first = client.app.router.routes[0]
    assert first.matches(scope)[0] is Match.FULL
    for other in ("/api/x", "/_next/image", "/chat"):
        assert first.matches({**scope, "path": other})[0] is not Match.FULL
    assert client.head(path).status_code == client.get(path).status_code


def test_pdfjs_document_assets_are_public_cacheable_with_etag_and_304(out_tree):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState

    _wd, out = out_tree
    pdfjs_dir = out / "document-assets" / "pdfjs"
    pdfjs_dir.mkdir(parents=True, exist_ok=True)
    payload = b"export const pdfjs = true;\n" * 40
    (pdfjs_dir / "pdf.mjs").write_bytes(payload)

    app = FastAPI()
    state = OwnerAuthState.from_raw_token(
        bytes(range(32)),
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=(),
    )
    app.add_middleware(OwnerAuthMiddleware, auth_state=state)
    frontend.mount_frontend(app)
    try:
        with TestClient(app, base_url="http://127.0.0.1:18100", client=("127.0.0.1", 50000)) as client:
            first = client.get("/document-assets/pdfjs/pdf.mjs")
            assert first.status_code == 200
            assert first.content == payload
            assert first.headers["cache-control"] == "public, max-age=86400"
            etag = first.headers["etag"]
            assert etag
            second = client.get("/document-assets/pdfjs/pdf.mjs", headers={"If-None-Match": etag})
            assert second.status_code == 304
            assert second.content == b""
            head = client.head("/document-assets/pdfjs/pdf.mjs")
            assert head.status_code == 200
            assert int(head.headers["content-length"]) == len(payload)
    finally:
        state.close()


@pytest.mark.parametrize("media_type", [
    "application/wasm",
    "font/ttf",
    "font/otf",
    "font/collection",
    "application/font-sfnt",
])
def test_precompressed_media_types_skip_gzip_for_wasm_and_fonts(media_type):
    assert frontend._is_precompressed_media_type(media_type) is True
