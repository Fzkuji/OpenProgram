"""RFC 9728 / RFC 8414 / RFC 7591 / RFC 8707 / OAuth 2.1 PKCE HTTP endpoints for MCP & A2A."""
from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import re
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

from openprogram.state.protocols.oauth21 import (
    AUTH_CODE_TTL_S,
    OAuth21Error,
    get_oauth21_store,
    normalize_resource,
)

_log = logging.getLogger(__name__)
_MAX_OAUTH_BODY_BYTES = 32_768
_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.\[\]:-]{1,253}$")
_OAUTH_ALLOWED_SCOPES = frozenset({"mcp:invoke", "mcp:read", "mcp:write", "a2a:invoke", "a2a:read"})
_KNOWN_PRM_MOUNTS = frozenset({"v1/mcp", "api/mcp/http", "a2a"})
_VALID_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")


def _is_loopback_client(host: str) -> bool:
    clean = host.strip().lower()
    if clean in {"localhost", "127.0.0.1", "::1"}:
        return True
    try:
        return ipaddress.ip_address(clean).is_loopback
    except ValueError:
        return False


def canonical_origin(request: Request) -> str:
    """Derive sanitized ``scheme://host[:port]`` from the incoming HTTP request."""
    url_scheme = (request.url.scheme or "http").lower()
    client_host = request.client.host if request.client else ""
    if client_host and _is_loopback_client(str(client_host)):
        fwd = str(request.headers.get("x-forwarded-proto") or "").strip().lower()
        if fwd in {"http", "https"}:
            url_scheme = fwd
    if url_scheme not in {"http", "https"}:
        url_scheme = "http"
    raw_host = str(request.headers.get("host") or request.url.netloc or "127.0.0.1:18100").strip()
    if not _SAFE_HOST_RE.fullmatch(raw_host):
        raw_host = "127.0.0.1:18100"
    try:
        parsed = urlsplit(f"{url_scheme}://{raw_host.lower()}")
        host = (parsed.hostname or "").lower()
        port = parsed.port
        host_fmt = f"[{host}]" if ":" in host else host
        default_port = 443 if url_scheme == "https" else 80
        netloc = host_fmt if (port is None or port == default_port) else f"{host_fmt}:{port}"
        return f"{url_scheme}://{netloc}"
    except ValueError:
        return f"{url_scheme}://{raw_host.lower()}"


def build_www_authenticate_header(
    origin: str,
    resource_path: str = "/v1/mcp",
    *,
    scope: str = "mcp:invoke",
    error: str | None = None,
) -> str:
    """Build RFC 9728 ``WWW-Authenticate`` challenge pointing to protected resource metadata."""
    clean_path = "/" + str(resource_path or "").strip().lstrip("/")
    if clean_path == "/":
        clean_path = ""
    meta_url = f"{origin.rstrip('/')}/.well-known/oauth-protected-resource{clean_path}"
    safe_scope = " ".join(s for s in str(scope or "").split() if s and '"' not in s)
    parts = [
        'Bearer realm="OpenProgram"',
        f'resource_metadata="{meta_url}"',
    ]
    if safe_scope:
        parts.append(f'scope="{safe_scope}"')
    if error:
        clean_err = re.sub(r"[^a-zA-Z0-9_.-]", "", str(error))
        if clean_err:
            parts.append(f'error="{clean_err}"')
    return ", ".join(parts)


def _protected_resource_doc(origin: str, resource_path: str) -> dict[str, Any]:
    norm_path = "/" + str(resource_path or "").strip().lstrip("/")
    resource = f"{origin.rstrip('/')}{norm_path}" if norm_path != "/" else f"{origin.rstrip('/')}/v1/mcp"
    scopes = ["a2a:read", "a2a:invoke"] if norm_path.startswith("/a2a") else ["mcp:invoke", "mcp:read", "mcp:write"]
    return {
        "resource": resource,
        "authorization_servers": [origin.rstrip("/")],
        "bearer_methods_supported": ["header"],
        "scopes_supported": scopes,
        "resource_name": "OpenProgram Runtime",
    }


def _auth_server_metadata_doc(origin: str) -> dict[str, Any]:
    base = origin.rstrip("/")
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "revocation_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "scopes_supported": sorted(_OAUTH_ALLOWED_SCOPES),
        "client_id_metadata_document_supported": True,
    }


_CIMD_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _is_valid_cimd_redirect_uri(uri: Any) -> bool:
    if not isinstance(uri, str) or not uri.strip() or len(uri) > 2048:
        return False
    try:
        parsed = urlsplit(uri.strip())
    except ValueError:
        return False
    if parsed.username or parsed.password or parsed.fragment or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if parsed.scheme == "https":
        return True
    if parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"}:
        return True
    return False


async def resolve_client_id_metadata_document(client_id_url: str) -> dict[str, Any] | None:
    """Fetch and validate an MCP 2025-11-25 Client ID Metadata Document (CIMD) over HTTPS."""
    import time
    import httpcore
    import httpx
    from openprogram.host.security.safe_http_network import AsyncDecisionNetworkBackend
    from openprogram.host.security.url_policy import URLPolicyError, URLTrustClass, evaluate_url

    class _PinnedCIMDTransport(httpx.AsyncHTTPTransport):
        def __init__(self, decision: Any) -> None:
            self._pool = httpcore.AsyncConnectionPool(
                ssl_context=httpx.create_ssl_context(verify=True, trust_env=False),
                network_backend=AsyncDecisionNetworkBackend(decision),
                http1=True,
                max_connections=4,
                max_keepalive_connections=2,
            )

    clean = str(client_id_url or "").strip()
    if not clean.startswith("https://") or len(clean) > 2048:
        return None
    now = time.monotonic()
    cached = _CIMD_CACHE.get(clean)
    if cached is not None and (now - cached[0]) < 300.0:
        return dict(cached[1])
    try:
        decision = await asyncio.to_thread(
            evaluate_url,
            "mcp.oauth21.cimd",
            "GET",
            clean,
            trust_class=URLTrustClass.UNTRUSTED_PUBLIC,
            allowed_schemes=frozenset({"https"}),
            allowed_methods=frozenset({"GET"}),
        )
    except URLPolicyError as exc:
        raise OAuth21Error("invalid_client", f"CIMD client_id blocked by URL policy: {exc}") from exc
    try:
        async with httpx.AsyncClient(
            transport=_PinnedCIMDTransport(decision),
            timeout=5.0,
            follow_redirects=False,
        ) as client:
            resp = await client.get(decision.normalized_url, headers={"Accept": "application/json"})
            if resp.status_code != 200 or len(resp.content) > _MAX_OAUTH_BODY_BYTES:
                raise OAuth21Error("invalid_client", "failed fetching valid CIMD metadata document")
            doc = resp.json()
    except OAuth21Error:
        raise
    except Exception as exc:
        raise OAuth21Error("invalid_client", f"CIMD fetch error: {exc}") from exc
    if not isinstance(doc, dict) or str(doc.get("client_id") or "").strip() != clean:
        raise OAuth21Error("invalid_client", "CIMD client_id does not match document URL")
    uris = doc.get("redirect_uris")
    if not isinstance(uris, list) or not uris or not all(_is_valid_cimd_redirect_uri(u) for u in uris):
        raise OAuth21Error("invalid_client_metadata", "CIMD redirect_uris must be valid http loopback or https URLs")
    if len(_CIMD_CACHE) >= 256:
        _CIMD_CACHE.clear()
    _CIMD_CACHE[clean] = (now, doc)
    return dict(doc)


async def _resolve_client_with_cimd(
    store: Any,
    client_id: str,
    *,
    workspace_id: str | None = None,
    org_id: str | None = None,
) -> Any:
    if client_id.startswith("https://"):
        cimd_doc = await resolve_client_id_metadata_document(client_id)
        if cimd_doc is not None:
            return await asyncio.to_thread(
                store.upsert_cimd_client,
                client_id=client_id,
                client_name=str(cimd_doc.get("client_name") or client_id)[:120],
                redirect_uris=list(cimd_doc.get("redirect_uris") or []),
                scope=str(cimd_doc.get("scope") or "mcp:invoke mcp:read"),
                workspace_id=workspace_id,
                org_id=org_id,
            )
    return await asyncio.to_thread(store.get_client, client_id)


def _parse_basic_client_creds(request: Request) -> tuple[str | None, str | None]:
    auth = str(request.headers.get("authorization") or "").strip()
    if not auth.lower().startswith("basic "):
        return None, None
    b64_part = auth[6:].strip()
    try:
        decoded = base64.b64decode(b64_part, validate=True).decode("utf-8")
    except Exception:
        return None, None
    if ":" not in decoded:
        return None, None
    cid, secret = decoded.split(":", 1)
    return cid, secret


async def _read_bounded_body(request: Request) -> bytes:
    raw_len = request.headers.get("content-length")
    if raw_len is not None:
        try:
            if int(raw_len) > _MAX_OAUTH_BODY_BYTES:
                raise OAuth21Error("invalid_request", "request payload too large", status_code=413)
        except ValueError:
            pass
    raw = await request.body()
    if len(raw) > _MAX_OAUTH_BODY_BYTES:
        raise OAuth21Error("invalid_request", "request payload too large", status_code=413)
    return raw


def _parse_form_or_json(raw: bytes, content_type: str) -> dict[str, Any]:
    if not raw or not raw.strip():
        return {}
    ctype = str(content_type or "").lower()
    if "application/x-www-form-urlencoded" in ctype or (not ctype and raw.strip()[:1] not in (b"{", b"[")):
        parsed = parse_qs(raw.decode("utf-8", errors="replace"), keep_blank_values=False)
        return {k: v[-1] for k, v in parsed.items() if v}
    try:
        obj = json.loads(raw)
    except ValueError as exc:
        raise OAuth21Error("invalid_request", f"malformed JSON body: {exc}") from exc
    if not isinstance(obj, dict):
        raise OAuth21Error("invalid_request", "body must be a JSON object")
    return obj


def _extract_caller_authority(request: Request) -> tuple[dict[str, Any] | None, bool]:
    from openprogram.runtime.permissions.authority import AuthorityError, owner_authority
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS, normalize_authority

    state = request.scope.get("state") if isinstance(request.scope, dict) else None
    authority = state.get("authority") if isinstance(state, dict) else None
    if not isinstance(authority, dict):
        return None, False
    norm = normalize_authority(authority)
    if not norm:
        return None, False
    principal_id = norm.get("principal_id")
    if not isinstance(principal_id, str) or not principal_id:
        return None, False
    if norm.get("speaker_kind") in SCOPED_SPEAKER_KINDS:
        return authority, False
    if norm.get("authority_tier") == "owner":
        try:
            if norm == owner_authority(principal_id):
                return authority, True
        except AuthorityError:
            return None, False
    return None, False


def register_oauth21_routes(app: FastAPI) -> None:
    """Register MCP 2025-11-25 OAuth 2.1 metadata, DCR, authorize, token & revoke endpoints."""

    @app.get("/.well-known/oauth-protected-resource")
    async def well_known_prm_root(request: Request):
        origin = canonical_origin(request)
        return JSONResponse(
            _protected_resource_doc(origin, "/v1/mcp"),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/.well-known/oauth-protected-resource/{resource_path:path}")
    async def well_known_prm_subpath(request: Request, resource_path: str):
        clean_mount = str(resource_path or "").strip().strip("/")
        if clean_mount not in _KNOWN_PRM_MOUNTS:
            return JSONResponse({"error": "unknown_protected_resource"}, status_code=404, headers={"Cache-Control": "no-store"})
        origin = canonical_origin(request)
        return JSONResponse(
            _protected_resource_doc(origin, clean_mount),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/.well-known/oauth-authorization-server")
    async def well_known_as(request: Request):
        origin = canonical_origin(request)
        return JSONResponse(
            _auth_server_metadata_doc(origin),
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/oauth/register")
    async def oauth_register(request: Request):
        try:
            raw = await _read_bounded_body(request)
            payload = json.loads(raw) if raw and raw.strip() else {}
            if not isinstance(payload, dict):
                raise OAuth21Error("invalid_client_metadata", "registration payload must be an object")
            store = get_oauth21_store()
            authority, _is_owner = _extract_caller_authority(request)
            ws_id = str(authority.get("workspace_id") or "default") if isinstance(authority, dict) else None
            org_id = str(authority.get("org_id")) if isinstance(authority, dict) and authority.get("org_id") else None
            rec, secret = await asyncio.to_thread(
                store.register_client,
                client_name=str(payload.get("client_name") or "MCP Client"),
                redirect_uris=payload.get("redirect_uris") or [],
                grant_types=payload.get("grant_types"),
                response_types=payload.get("response_types"),
                token_endpoint_auth_method=str(payload.get("token_endpoint_auth_method") or "none"),
                scope=str(payload.get("scope") or "mcp:invoke"),
                workspace_id=ws_id,
                org_id=org_id,
            )
            return JSONResponse(
                rec.to_metadata(client_secret=secret),
                status_code=201,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
        except OAuth21Error as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers={"Cache-Control": "no-store"})
        except ValueError as exc:
            return JSONResponse(
                {"error": "invalid_client_metadata", "error_description": str(exc)},
                status_code=400,
                headers={"Cache-Control": "no-store"},
            )

    async def _handle_authorize(request: Request):
        from openprogram.state.authority import authority_has_scope, extract_tenant_context

        authority, is_owner = _extract_caller_authority(request)
        if authority is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401, headers={"Cache-Control": "no-store"})
        if not is_owner and not (
            authority_has_scope(authority, "mcp:manage")
            or authority_has_scope(authority, "keys:manage")
            or authority_has_scope(authority, "mcp:invoke")
            or authority_has_scope(authority, "a2a:invoke")
        ):
            return JSONResponse({"error": "forbidden"}, status_code=403, headers={"Cache-Control": "no-store"})

        if request.method == "POST":
            try:
                raw = await _read_bounded_body(request)
                params = _parse_form_or_json(raw, request.headers.get("content-type", ""))
            except OAuth21Error as exc:
                return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers={"Cache-Control": "no-store"})
        else:
            params = dict(request.query_params)

        response_type = str(params.get("response_type") or "").strip()
        if response_type != "code":
            return JSONResponse(
                {"error": "unsupported_response_type", "error_description": "only response_type=code is supported"},
                status_code=400,
            )
        client_id = str(params.get("client_id") or "").strip()
        redirect_uri = str(params.get("redirect_uri") or "").strip()
        code_challenge = str(params.get("code_challenge") or "").strip()
        code_challenge_method = str(params.get("code_challenge_method") or "").strip()
        state = str(params.get("state") or "")
        origin = canonical_origin(request)
        raw_resource = str(params.get("resource") or "").strip() or f"{origin}/v1/mcp"
        raw_scope = str(params.get("scope") or "mcp:invoke").strip()
        req_scopes = [s for s in raw_scope.split() if s]

        if not req_scopes or any(s not in _OAUTH_ALLOWED_SCOPES for s in req_scopes):
            return JSONResponse(
                {"error": "invalid_scope", "error_description": "unsupported scope requested"},
                status_code=400,
            )
        for s in req_scopes:
            if not is_owner and not authority_has_scope(authority, s):
                return JSONResponse(
                    {"error": "invalid_scope", "error_description": f"caller lacks requested scope: {s}"},
                    status_code=403,
                )

        ctx = extract_tenant_context(authority)
        ws_id = str(ctx.get("workspace_id") or "default")
        org_id = ctx.get("org_id")
        principal_id = str(ctx.get("principal_id") or "owner/local")
        store = get_oauth21_store()

        try:
            norm_res = normalize_resource(raw_resource)
        except OAuth21Error as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers={"Cache-Control": "no-store"})

        if request.method == "GET":
            if code_challenge_method != "S256" or not _VALID_CHALLENGE_RE.fullmatch(code_challenge):
                return JSONResponse(
                    {"error": "invalid_request", "error_description": "valid S256 code_challenge required"},
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )
            try:
                client_rec = await _resolve_client_with_cimd(
                    store, client_id, workspace_id=ws_id, org_id=str(org_id) if isinstance(org_id, str) and org_id else None,
                )
            except OAuth21Error as exc:
                return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers={"Cache-Control": "no-store"})
            if client_rec is None:
                return JSONResponse(
                    {"error": "invalid_client", "error_description": "unknown client_id"},
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )
            if redirect_uri not in client_rec.redirect_uris:
                return JSONResponse(
                    {"error": "invalid_request", "error_description": "redirect_uri is not registered for this client"},
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )
            reg_scopes = set(client_rec.scope.split())
            if reg_scopes and "*" not in reg_scopes and any(s not in reg_scopes for s in req_scopes):
                return JSONResponse(
                    {"error": "invalid_scope", "error_description": "requested scope exceeds registered client scope"},
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )
            consent_token = await asyncio.to_thread(
                store.create_consent_challenge,
                principal_id=principal_id,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                resource=norm_res,
                scopes=req_scopes,
            )
            return JSONResponse(
                {
                    "consent_required": True,
                    "consent_token": consent_token,
                    "client_id": client_id,
                    "client_name": client_rec.client_name,
                    "redirect_uri": redirect_uri,
                    "resource": norm_res,
                    "scope": " ".join(req_scopes),
                    "state": state,
                    "expires_in": 300,
                },
                status_code=200,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

        if client_id.startswith("https://") and await asyncio.to_thread(store.get_client, client_id) is None:
            try:
                await _resolve_client_with_cimd(
                    store, client_id, workspace_id=ws_id, org_id=str(org_id) if isinstance(org_id, str) and org_id else None,
                )
            except OAuth21Error as exc:
                return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers={"Cache-Control": "no-store"})

        has_bearer = str(request.headers.get("authorization") or "").strip().lower().startswith("bearer ")
        if not has_bearer:
            if str(params.get("approved", "true")).strip().lower() in {"0", "false", "no"}:
                return JSONResponse(
                    {"error": "access_denied", "error_description": "authorization request denied by user"},
                    status_code=403,
                    headers={"Cache-Control": "no-store"},
                )
            consent_token = str(params.get("consent_token") or "").strip()
            ok = await asyncio.to_thread(
                store.consume_consent_challenge,
                consent_token,
                principal_id=principal_id,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                resource=norm_res,
                scopes=req_scopes,
            )
            if not ok:
                return JSONResponse(
                    {"error": "invalid_request", "error_description": "valid single-use consent_token is required for browser authorization"},
                    status_code=400,
                    headers={"Cache-Control": "no-store"},
                )

        try:
            code = await asyncio.to_thread(
                store.create_authorization_code,
                client_id=client_id,
                redirect_uri=redirect_uri,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                resource=norm_res,
                scopes=req_scopes,
                principal_id=principal_id,
                workspace_id=ws_id,
                org_id=str(org_id) if isinstance(org_id, str) and org_id else None,
                is_owner=is_owner,
            )
        except OAuth21Error as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers={"Cache-Control": "no-store"})

        if str(params.get("redirect") or "").lower() in {"1", "true", "yes"}:
            parts = urlsplit(redirect_uri)
            q = parse_qs(parts.query, keep_blank_values=True)
            q["code"] = [code]
            if state:
                q["state"] = [state]
            target = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q, doseq=True), ""))
            return RedirectResponse(target, status_code=302, headers={"Cache-Control": "no-store"})

        return JSONResponse(
            {
                "code": code,
                "state": state,
                "redirect_uri": redirect_uri,
                "resource": norm_res,
                "scope": " ".join(req_scopes),
                "expires_in": int(AUTH_CODE_TTL_S),
            },
            headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
        )

    app.get("/oauth/authorize")(_handle_authorize)
    app.post("/oauth/authorize")(_handle_authorize)

    @app.post("/oauth/token")
    async def oauth_token(request: Request):
        try:
            raw = await _read_bounded_body(request)
            params = _parse_form_or_json(raw, request.headers.get("content-type", ""))
            basic_cid, basic_secret = _parse_basic_client_creds(request)
            client_id = str(basic_cid or params.get("client_id") or "").strip()
            client_secret = basic_secret if basic_cid is not None else (
                str(params["client_secret"]) if params.get("client_secret") is not None else None
            )
            grant_type = str(params.get("grant_type") or "").strip()
            store = get_oauth21_store()
            if client_id.startswith("https://") and await asyncio.to_thread(store.get_client, client_id) is None:
                await _resolve_client_with_cimd(store, client_id)
            if grant_type == "authorization_code":
                token_doc = await asyncio.to_thread(
                    store.exchange_authorization_code,
                    code=str(params.get("code") or ""),
                    client_id=client_id,
                    redirect_uri=str(params.get("redirect_uri") or ""),
                    code_verifier=str(params.get("code_verifier") or ""),
                    client_secret=client_secret,
                    resource=str(params["resource"]) if params.get("resource") is not None else None,
                )
            elif grant_type == "refresh_token":
                token_doc = await asyncio.to_thread(
                    store.exchange_refresh_token,
                    refresh_token=str(params.get("refresh_token") or ""),
                    client_id=client_id,
                    client_secret=client_secret,
                    scope=str(params["scope"]) if params.get("scope") is not None else None,
                    resource=str(params["resource"]) if params.get("resource") is not None else None,
                )
            else:
                raise OAuth21Error("unsupported_grant_type", f"unsupported grant_type: {grant_type}")
            return JSONResponse(
                token_doc,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )
        except OAuth21Error as exc:
            return JSONResponse(
                exc.to_dict(),
                status_code=exc.status_code,
                headers={"Cache-Control": "no-store", "Pragma": "no-cache"},
            )

    @app.post("/oauth/revoke")
    async def oauth_revoke(request: Request):
        try:
            raw = await _read_bounded_body(request)
            params = _parse_form_or_json(raw, request.headers.get("content-type", ""))
            basic_cid, basic_secret = _parse_basic_client_creds(request)
            client_id = str(basic_cid or params.get("client_id") or "").strip() or None
            client_secret = basic_secret if basic_cid is not None else (
                str(params["client_secret"]) if params.get("client_secret") is not None else None
            )
            revoked = await asyncio.to_thread(
                get_oauth21_store().revoke_token,
                str(params.get("token") or ""),
                client_id=client_id,
                client_secret=client_secret,
            )
            return JSONResponse(
                {"revoked": bool(revoked)},
                headers={"Cache-Control": "no-store"},
            )
        except OAuth21Error as exc:
            return JSONResponse(exc.to_dict(), status_code=exc.status_code, headers={"Cache-Control": "no-store"})


__all__ = [
    "build_www_authenticate_header",
    "canonical_origin",
    "register_oauth21_routes",
    "resolve_client_id_metadata_document",
]
