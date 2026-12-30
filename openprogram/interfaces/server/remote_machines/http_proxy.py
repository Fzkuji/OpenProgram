"""Forward REST API requests for remote machines' sessions and projects.

WebSocket commands are forwarded by :mod:`openprogram.interfaces.server.remote_machines.forward`.
This module extends parity to HTTP REST endpoints (`/api/session/...`,
`/api/sessions/...`, `/api/projects/...`, `/api/chat/...`, `/api/file-*`,
`/files/raw`, `/api/documents/...`, etc.) so opening, exporting, reading files
from, or managing branches of a paired machine's conversation or project works
without returning local 404s.

``OwnerAuthMiddleware`` runs before this middleware and the routes, which check
scopes and conversation access, run after it. Local authentication
headers/cookies are stripped and replaced with the paired peer's device bearer
token (`Authorization: Bearer <token>`) and a loop-guard header
(`X-OpenProgram-Remote-Hop: 1`), so the other computer takes every forwarded
request as its owner's. Only a request with the owner's access is therefore
forwarded. Any other one is answered by this computer's routes: they refuse
what the credential may not do and otherwise answer as for a conversation this
computer does not have.
"""
from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import re
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode
from weakref import WeakKeyDictionary

import anyio
from starlette.responses import JSONResponse, Response

from openprogram.host._platform.asyncio import run_in_background
from openprogram.host._platform.lean_imports import on_use
from openprogram.interfaces.server.remote_machines import links, mesh_bridge
from openprogram.interfaces.server.ws_protocol import REMOTE_HOP_HEADER

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_log = logging.getLogger(__name__)

REMOTE_SESSION_HEADER = "x-openprogram-session-id"
_MAX_BODY_PEEK_BYTES = 4 * 1024 * 1024

_LOCAL_ONLY_PATHS = frozenset(
    {
        "/api/auth",
        "/api/devices",
        "/api/projects/logo-capabilities",
        "/api/projects/logos/generate-all",
        "/api/app-import",
        "/api/sessions/import",
        "/api/sessions/import/candidates",
        "/api/sessions/archive",
        "/api/sessions/unarchive",
        "/api/sessions/delete",
        "/api/computer-use/call",
        # A link is served by the computer that made it; one that names another computer's conversation is refused.
        "/api/shares",
        # This computer compares and moves itself, also for a conversation that is on the other one.
        "/api/own-computers",
    }
)
_LOCAL_ONLY_PREFIXES = (
    "/api/auth/",
    "/api/devices/",
    "/api/app-import/",
    "/api/remote-access",
    "/api/shares/",
    "/api/own-computers/",
)
_IGNORED_SESSION_SEGMENTS = frozenset({"archive", "unarchive", "delete", "import"})

_SESSION_PATH_RE = re.compile(r"^/api/sessions?/([^/]+)(/.*)?$")
_PROJECT_ENCODED_RE = re.compile(r"^/api/projects/([^/]+)(/.*)?$")
_PROJECT_SLASH_RE = re.compile(r"^/api/projects/@([^/]+)/([^/]+)(/.*)?$")
_EXECUTION_COMMAND_RE = re.compile(r"^/api/execution/command/([^/]+)(/.*)?$")
_EXECUTION_PATH_RE = re.compile(r"^/api/execution/([^/]+)(/.*)?$")
_EXECUTION_ACTION_SEGMENTS = frozenset({"steer", "pause", "resume", "cancel", "wait", "revision", "command"})

_STRIPPED_REQUEST_HEADERS = frozenset(
    {
        "host",
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "cookie",
        "authorization",
        "origin",
        "referer",
        "content-length",
        REMOTE_HOP_HEADER,
        REMOTE_SESSION_HEADER,
    }
)

_STRIPPED_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "transfer-encoding",
        "content-encoding",
        "content-length",
        "set-cookie",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "upgrade",
    }
)


_AMBIGUOUS_SESSION = ""
_MAX_POOLED_CLIENTS_PER_LOOP = 8


class _PooledClient:
    __slots__ = ("client_cls", "client", "uses", "retired")

    def __init__(self, client_cls: Any, client: Any) -> None:
        self.client_cls = client_cls
        self.client = client
        self.uses = 0
        self.retired = False


_POOLED_CLIENTS: WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[tuple[bool, str | None], _PooledClient]
] = WeakKeyDictionary()


def _client_timeout(*, is_local: bool):
    return httpx.Timeout(connect=4.0 if is_local else 12.0, read=60.0, write=30.0, pool=8.0)


def _schedule_close(client: Any) -> None:
    aclose = getattr(client, "aclose", None)
    if not callable(aclose) or getattr(client, "is_closed", False):
        return
    run_in_background(aclose(), what="closing retired remote HTTP proxy client")


@contextlib.asynccontextmanager
async def _pooled_client(*, is_local: bool, proxy: str | None):
    """Yield a loop-scoped pooled httpx.AsyncClient keyed by ``(is_local, proxy)``."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        async with httpx.AsyncClient(
            trust_env=False,
            proxy=proxy,
            timeout=_client_timeout(is_local=is_local),
            follow_redirects=False,
        ) as client:
            yield client
        return

    bucket = _POOLED_CLIENTS.get(loop)
    if bucket is None:
        bucket = {}
        _POOLED_CLIENTS[loop] = bucket

    client_cls = httpx.AsyncClient
    key = (is_local, proxy)
    entry = bucket.get(key)
    if entry is not None and (entry.client_cls is not client_cls or getattr(entry.client, "is_closed", False)):
        bucket.pop(key, None)
        entry.retired = True
        if entry.uses == 0:
            _schedule_close(entry.client)
        entry = None

    if entry is None:
        # Retire superseded non-None proxies for the same locality tier so switching
        # proxy ports/providers takes effect immediately and closes stale pools safely.
        if proxy is not None:
            for old_key in [k for k in bucket if k[0] == is_local and k[1] is not None and k != key]:
                old_entry = bucket.pop(old_key)
                old_entry.retired = True
                if old_entry.uses == 0:
                    _schedule_close(old_entry.client)
        client = client_cls(
            trust_env=False,
            proxy=proxy,
            timeout=_client_timeout(is_local=is_local),
            follow_redirects=False,
        )
        entry = _PooledClient(client_cls, client)
        bucket[key] = entry
        while len(bucket) > _MAX_POOLED_CLIENTS_PER_LOOP:
            evict_key = next(iter(bucket))
            if evict_key == key:
                break
            evicted = bucket.pop(evict_key)
            evicted.retired = True
            if evicted.uses == 0:
                _schedule_close(evicted.client)
    else:
        bucket[key] = bucket.pop(key)

    entry.uses += 1
    try:
        yield entry.client
    finally:
        entry.uses -= 1
        if entry.retired and entry.uses == 0:
            _schedule_close(entry.client)


async def close_http_clients() -> None:
    """Close pooled httpx.AsyncClient instances bound to the current event loop."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    bucket = _POOLED_CLIENTS.pop(loop, None)
    if not bucket:
        return
    for entry in bucket.values():
        entry.retired = True
        aclose = getattr(entry.client, "aclose", None)
        if callable(aclose) and not getattr(entry.client, "is_closed", False):
            try:
                await aclose()
            except Exception:
                _log.debug("remote HTTP proxy client close failed", exc_info=True)


def resolve_remote_http_target(
    path: str,
    query_items: list[tuple[str, str]],
    *,
    body_json: dict[str, Any] | None = None,
    session_header: str | None = None,
) -> tuple[str, str, list[tuple[str, str]], dict[str, Any] | None] | None:
    """Resolve ``(machine_id, upstream_path, upstream_query, upstream_body_json)`` or ``None``."""
    if not (path.startswith("/api/") or path == "/files/raw"):
        return None
    if path in _LOCAL_ONLY_PATHS or path.startswith(_LOCAL_ONLY_PREFIXES):
        return None

    session_match = _SESSION_PATH_RE.match(path)
    refs = [unquote(session_match.group(1))] if session_match else []
    refs.extend(value for key, value in query_items if key in ("session_id", "conversation_session_id"))
    if isinstance(body_json, dict):
        refs.extend(body_json.get(key) for key in ("session_id", "conversation_session_id"))
    refs.append(session_header.strip() if isinstance(session_header, str) else None)
    from .forward import _is_local

    if any(isinstance(sid, str) and links.ambiguous(sid) and not _is_local(sid) for sid in refs):
        return _AMBIGUOUS_SESSION, path, query_items, body_json

    machine_id: str | None = None
    rewritten_path = path

    def _session_owner(sid: str) -> str | None:
        owner = links.owner_of(sid) or mesh_bridge.mesh_owner_of(sid)
        return None if owner is not None and _is_local(sid) else owner

    if session_match is not None:
        raw_sid = unquote(session_match.group(1))
        if raw_sid not in _IGNORED_SESSION_SEGMENTS:
            owner = _session_owner(raw_sid)
            if owner is not None:
                machine_id = owner

    if machine_id is None:
        slash_match = _PROJECT_SLASH_RE.match(path)
        if slash_match is not None:
            cand_key = f"@{unquote(slash_match.group(1))}/{unquote(slash_match.group(2))}"
            split = links.split_project_key(cand_key)
            if split is not None:
                machine_id = split[0]
                rest = slash_match.group(3) or ""
                rewritten_path = f"/api/projects/{quote(split[1], safe='')}{rest}"
        else:
            enc_match = _PROJECT_ENCODED_RE.match(path)
            if enc_match is not None:
                raw_pid = unquote(enc_match.group(1))
                split = links.split_project_key(raw_pid)
                if split is not None:
                    machine_id = split[0]
                    rest = enc_match.group(2) or ""
                    rewritten_path = f"/api/projects/{quote(split[1], safe='')}{rest}"

    rewritten_query: list[tuple[str, str]] = []
    for k, v in query_items:
        if k in ("session_id", "conversation_session_id") and v:
            owner = _session_owner(v)
            if owner is not None:
                if machine_id is not None and machine_id != owner:
                    return None
                machine_id = owner
            rewritten_query.append((k, v))
        elif k == "project_id" and v:
            split = links.split_project_key(v)
            if split is not None:
                if machine_id is not None and machine_id != split[0]:
                    return None
                machine_id = split[0]
                rewritten_query.append((k, split[1]))
            else:
                rewritten_query.append((k, v))
        else:
            rewritten_query.append((k, v))

    rewritten_body: dict[str, Any] | None = None
    if isinstance(body_json, dict):
        for sid_key in ("session_id", "conversation_session_id"):
            sid_val = body_json.get(sid_key)
            if isinstance(sid_val, str) and sid_val:
                owner = _session_owner(sid_val)
                if owner is not None:
                    if machine_id is not None and machine_id != owner:
                        return None
                    machine_id = owner
        pid_val = body_json.get("project_id")
        if isinstance(pid_val, str) and pid_val:
            split = links.split_project_key(pid_val)
            if split is not None:
                if machine_id is not None and machine_id != split[0]:
                    return None
                machine_id = split[0]
                rewritten_body = copy.copy(body_json)
                rewritten_body["project_id"] = split[1]
                sid_val = body_json.get("session_id")
                if isinstance(sid_val, str) and sid_val and links.owner_of(sid_val) is None:
                    links.claim(sid_val, machine_id)

    if machine_id is None:
        cmd_match = _EXECUTION_COMMAND_RE.match(path)
        if cmd_match is not None:
            machine_id = links.command_owner(unquote(cmd_match.group(1)))
        if machine_id is None:
            exec_match = _EXECUTION_PATH_RE.match(path)
            if exec_match is not None:
                seg = unquote(exec_match.group(1))
                if seg not in _EXECUTION_ACTION_SEGMENTS:
                    machine_id = links.execution_owner(seg)
        if machine_id is None and isinstance(body_json, dict):
            eid = body_json.get("execution_id")
            cid = body_json.get("command_id")
            machine_id = links.execution_owner(eid) or links.command_owner(cid)
        if machine_id is None and isinstance(session_header, str) and session_header:
            machine_id = _session_owner(session_header.strip())

    if machine_id is None:
        return None
    if isinstance(body_json, dict):
        links.claim_execution(body_json.get("execution_id"), machine_id)
        links.claim_command(body_json.get("command_id"), machine_id)
    return machine_id, rewritten_path, rewritten_query, rewritten_body


def _proof_trusted(proof_mod: Any, route: str, token: str, proxy: str | None) -> bool:
    return proof_mod.trusted(route, token, proxy=proxy)


async def forward_http_request(
    *,
    machine_id: str,
    method: str,
    path: str,
    query_items: list[tuple[str, str]],
    headers: list[tuple[bytes, bytes]],
    body: bytes,
) -> Response:
    """Forward an authenticated HTTP request to a paired remote machine's Worker."""
    if machine_id == _AMBIGUOUS_SESSION:
        return JSONResponse({"detail": "Session ID is shared by multiple computers."}, status_code=409)

    from openprogram.host.machines import get_machine, proof
    from openprogram.host.machines.peer import credential, is_paired, proxy_for_route

    machine = get_machine(machine_id)
    if machine is None or not machine.enabled or not is_paired(machine):
        if await anyio.to_thread.run_sync(mesh_bridge.is_mesh_peer, machine_id):
            return await mesh_bridge.proxy_http_via_mesh(
                machine_id,
                method,
                path,
                query_items,
                headers,
                body,
            )
        return JSONResponse(
            {"detail": f"remote machine '{machine_id}' is unavailable"},
            status_code=503,
        )

    routes, token = credential(machine)
    known = links.route_of(machine_id)
    if known and known in routes:
        routes = [known] + [route for route in routes if route != known]
    if not routes or not token:
        if await anyio.to_thread.run_sync(mesh_bridge.is_mesh_peer, machine_id):
            return await mesh_bridge.proxy_http_via_mesh(
                machine_id,
                method,
                path,
                query_items,
                headers,
                body,
            )
        return JSONResponse(
            {"detail": f"remote machine '{machine_id}' has no route or credential"},
            status_code=503,
        )

    fwd_headers: list[tuple[str, str]] = []
    for raw_k, raw_v in headers:
        key = raw_k.decode("latin-1")
        if key.lower() in _STRIPPED_REQUEST_HEADERS:
            continue
        fwd_headers.append((key, raw_v.decode("latin-1")))
    fwd_headers.append(("authorization", f"Bearer {token}"))
    fwd_headers.append((REMOTE_HOP_HEADER, "1"))

    qs = urlencode(query_items, doseq=True)
    suffix = f"{path}?{qs}" if qs else path

    for route in routes:
        url = route.rstrip("/") + suffix
        is_local = links._is_local_route(route)
        proxy = None if is_local else await anyio.to_thread.run_sync(proxy_for_route, route)
        try:
            if not await anyio.to_thread.run_sync(_proof_trusted, proof, route, token, proxy):
                continue
            async with _pooled_client(is_local=is_local, proxy=proxy) as client:
                upstream = await client.request(
                    method,
                    url,
                    headers=fwd_headers,
                    content=body,
                )
        except (httpx.TransportError, OSError):
            _log.debug("remote HTTP forward to %s via %s failed", machine_id, route, exc_info=True)
            continue

        links.note_route(machine_id, route)
        resp_headers = {
            k: v
            for k, v in upstream.headers.items()
            if k.lower() not in _STRIPPED_RESPONSE_HEADERS
        }
        if upstream.status_code < 400 and (
            path.startswith(("/api/execution/", "/api/session/")) or path == "/api/questions"
        ):
            _claim_response_refs(upstream.content, machine_id)
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            headers=resp_headers,
        )

    if await anyio.to_thread.run_sync(mesh_bridge.is_mesh_peer, machine_id):
        return await mesh_bridge.proxy_http_via_mesh(
            machine_id,
            method,
            path,
            query_items,
            headers,
            body,
        )
    return JSONResponse(
        {"detail": f"remote machine '{machine_id}' unreachable"},
        status_code=502,
    )


def _claim_response_refs(content: bytes, machine_id: str) -> None:
    if not content or len(content) > _MAX_BODY_PEEK_BYTES:
        return
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return
    if not isinstance(payload, dict):
        return
    candidates = [payload]
    for key in ("snapshot", "execution", "command", "data"):
        sub = payload.get(key)
        if isinstance(sub, dict):
            candidates.append(sub)
    items = payload.get("items")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict):
                candidates.append(item)
                if isinstance(item.get("snapshot"), dict):
                    candidates.append(item["snapshot"])
    # A question read after a reconnect: its answer names only the execution.
    if isinstance(payload.get("questions"), list):
        candidates.extend(item for item in payload["questions"] if isinstance(item, dict))
    for obj in candidates:
        links.claim_execution(obj.get("execution_id"), machine_id)
        links.claim_command(obj.get("command_id"), machine_id)


async def _read_all_body(receive) -> tuple[bytes, bool]:
    chunks: list[bytes] = []
    more_body = True
    while more_body:
        message = await receive()
        msg_type = message.get("type")
        if msg_type == "http.disconnect":
            return b"".join(chunks), True
        if msg_type != "http.request":
            continue
        chunk = message.get("body", b"")
        if chunk:
            chunks.append(chunk)
        more_body = bool(message.get("more_body", False))
    return b"".join(chunks), False


def _replay_receive(body: bytes, original_receive):
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return await original_receive()

    return receive


class RemoteMachineHttpProxyMiddleware:
    """ASGI middleware proxying remote-machine REST calls after owner authentication."""

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers: list[tuple[bytes, bytes]] = list(scope.get("headers") or ())
        if any(k.lower() == REMOTE_HOP_HEADER.encode("latin-1") for k, _ in headers):
            await self.app(scope, receive, send)
            return

        path = scope.get("path") or ""
        if not (path.startswith("/api/") or path == "/files/raw"):
            await self.app(scope, receive, send)
            return

        from openprogram.interfaces.server.rbac import limited_access

        # Before a target is looked for: looking for one also records which
        # computer the executions and conversations the request names are on.
        if limited_access(scope):
            await self.app(scope, receive, send)
            return

        query_items = parse_qsl(
            (scope.get("query_string") or b"").decode("latin-1"),
            keep_blank_values=True,
        )
        session_header = next(
            (
                v.decode("latin-1").strip()
                for k, v in headers
                if k.lower() == REMOTE_SESSION_HEADER.encode("latin-1")
            ),
            None,
        )
        resolved = await mesh_bridge.find_owner(
            resolve_remote_http_target, path, query_items, session_header=session_header)

        buffered_body: bytes | None = None
        if (
            resolved is None
            and scope.get("method") == "POST"
            and path.startswith(("/api/chat/", "/api/execution/"))
        ):
            content_type = ""
            content_length = 0
            for raw_k, raw_v in headers:
                low = raw_k.lower()
                if low == b"content-type":
                    content_type = raw_v.decode("latin-1").lower()
                elif low == b"content-length":
                    try:
                        content_length = int(raw_v.decode("latin-1"))
                    except ValueError:
                        content_length = 0
            if "application/json" in content_type and content_length <= _MAX_BODY_PEEK_BYTES:
                buffered_body, disconnected = await _read_all_body(receive)
                if len(buffered_body) <= _MAX_BODY_PEEK_BYTES:
                    try:
                        parsed = json.loads(buffered_body.decode("utf-8"))
                    except (UnicodeDecodeError, ValueError):
                        parsed = None
                    if isinstance(parsed, dict):
                        resolved = await mesh_bridge.find_owner(
                            resolve_remote_http_target,
                            path,
                            query_items,
                            body_json=parsed,
                            session_header=session_header,
                        )
                if resolved is None:
                    replay = receive if disconnected else _replay_receive(buffered_body, receive)
                    await self.app(scope, replay, send)
                    return

        if resolved is None:
            await self.app(scope, receive, send)
            return

        machine_id, upstream_path, upstream_query, rewritten_body_json = resolved
        if rewritten_body_json is not None:
            body = json.dumps(rewritten_body_json, ensure_ascii=False).encode("utf-8")
            headers = [
                (k, v) for k, v in headers if k.lower() != b"content-type"
            ] + [(b"content-type", b"application/json")]
        elif buffered_body is not None:
            body = buffered_body
        else:
            body, _ = await _read_all_body(receive)

        response = await forward_http_request(
            machine_id=machine_id,
            method=scope.get("method") or "GET",
            path=upstream_path,
            query_items=upstream_query,
            headers=headers,
            body=body,
        )
        await response(scope, receive, send)
