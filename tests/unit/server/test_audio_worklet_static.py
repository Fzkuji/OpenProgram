"""Unit tests for public /audio/ worklet serving and frontend public/ source tracking."""
from __future__ import annotations

import asyncio
import os

from openprogram.interfaces.server import frontend, owner_auth


def test_audio_worklet_path_is_public_without_owner_cookie_while_api_stays_protected() -> None:
    assert "/audio/" in owner_auth._PUBLIC_STATIC_PREFIXES
    assert owner_auth._public_shell({"type": "http", "method": "GET", "path": "/audio/pcm-capture.worklet.js"}) is True
    assert owner_auth._public_shell({"type": "http", "method": "HEAD", "path": "/audio/pcm-capture.worklet.js"}) is True
    # Mutating methods on /audio/ and API endpoints stay protected:
    assert owner_auth._public_shell({"type": "http", "method": "POST", "path": "/audio/pcm-capture.worklet.js"}) is False
    assert owner_auth._public_shell({"type": "http", "method": "GET", "path": "/api/live-control/status"}) is False
    assert owner_auth._public_shell({"type": "http", "method": "POST", "path": "/api/live-control/sessions"}) is False


def test_owner_auth_middleware_serves_audio_worklet_without_credentials_and_blocks_api() -> None:
    reached: list[str] = []

    async def inner_app(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    auth_state = owner_auth.OwnerAuthState.from_raw_token(
        b"\x11" * 32,
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18200,
        allowed_origins=(),
    )
    middleware = owner_auth.OwnerAuthMiddleware(inner_app, auth_state)

    async def call(path: str, method: str = "GET") -> int:
        statuses: list[int] = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(message):
            if message["type"] == "http.response.start":
                statuses.append(int(message["status"]))

        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "scheme": "http",
            "client": ("127.0.0.1", 51234),
            "headers": [(b"host", b"127.0.0.1:18200")],
            "query_string": b"",
            "state": {},
        }
        await middleware(scope, receive, send)
        return statuses[0]

    assert asyncio.run(call("/audio/pcm-capture.worklet.js")) == 200
    assert asyncio.run(call("/audio/pcm-capture.worklet.js", method="HEAD")) == 200
    assert reached == ["/audio/pcm-capture.worklet.js", "/audio/pcm-capture.worklet.js"]
    assert asyncio.run(call("/audio/pcm-capture.worklet.js", method="POST")) == 401
    assert asyncio.run(call("/api/live-control/status")) == 401
    assert reached == ["/audio/pcm-capture.worklet.js", "/audio/pcm-capture.worklet.js"]


def test_frontend_source_roots_track_public_audio_worklet_mtime(tmp_path) -> None:
    assert "public" in frontend._SOURCE_ROOTS

    app_dir = tmp_path / "app"
    app_dir.mkdir()
    page = app_dir / "page.tsx"
    page.write_text("export default function Page() { return null; }\n", encoding="utf-8")
    os.utime(page, (1000.0, 1000.0))

    audio_dir = tmp_path / "public" / "audio"
    audio_dir.mkdir(parents=True)
    worklet = audio_dir / "pcm-capture.worklet.js"
    worklet.write_text("// worklet\n", encoding="utf-8")
    os.utime(worklet, (2000.0, 2000.0))

    assert frontend._newest_source_mtime(tmp_path) == 2000.0
