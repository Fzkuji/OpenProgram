"""Durable OAuth 2.1 + PKCE S256 + RFC 7591 DCR + RFC 8707 Resource Indicator store."""
from __future__ import annotations

from collections import OrderedDict
import base64
from dataclasses import dataclass
import hashlib
import hmac
import json
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE
from openprogram.state.paths import get_state_dir
from openprogram.state.relational import (
    RelationalStore,
    SchemaMigration,
    configured_relational_dialect,
    open_relational_store,
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_VALID_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_VALID_VERIFIER_RE = re.compile(r"^[A-Za-z0-9._~-]{43,128}$")
_AUTH_METHODS = frozenset({"none", "client_secret_post", "client_secret_basic"})
_MCP_HTTP_EQUIV_PATHS = frozenset({"/v1/mcp", "/api/mcp/http"})

ACCESS_TOKEN_TTL_S = 3600.0
REFRESH_TOKEN_TTL_S = 30 * 86400.0
AUTH_CODE_TTL_S = 120.0
MAX_REGISTERED_CLIENTS = 2000

_SQL_V1 = """
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    client_name TEXT NOT NULL,
    redirect_uris_json TEXT NOT NULL,
    grant_types_json TEXT NOT NULL,
    response_types_json TEXT NOT NULL,
    token_endpoint_auth_method TEXT NOT NULL,
    client_secret_hash TEXT,
    scope TEXT NOT NULL,
    workspace_id TEXT,
    org_id TEXT,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oauth_clients_created
    ON oauth_clients(created_at ASC);

CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    code_challenge_method TEXT NOT NULL,
    resource TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    org_id TEXT,
    is_owner INTEGER NOT NULL DEFAULT 0,
    family_id TEXT NOT NULL,
    expires_at REAL NOT NULL,
    used_at REAL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oauth_codes_expires
    ON oauth_codes(expires_at);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    token_type TEXT NOT NULL,
    family_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    resource TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    workspace_id TEXT NOT NULL,
    org_id TEXT,
    is_owner INTEGER NOT NULL DEFAULT 0,
    expires_at REAL NOT NULL,
    revoked_at REAL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_family
    ON oauth_tokens(family_id);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_client
    ON oauth_tokens(client_id);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_expires
    ON oauth_tokens(expires_at);
"""

_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create OAuth 2.1 clients, codes, and token tables",
        sql_sqlite=_SQL_V1,
        sql_postgres=_SQL_V1,
    ),
)


class OAuth21Error(ValueError):
    """Structured OAuth 2.1 error mapped cleanly to HTTP/JSON error codes."""

    def __init__(self, error: str, description: str, *, status_code: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status_code = status_code

    def to_dict(self) -> dict[str, str]:
        return {"error": self.error, "error_description": self.description}


def _sha256_hex(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _s256_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def validate_redirect_uri(uri: str) -> str:
    """Validate an OAuth 2.1 redirect URI (HTTPS or loopback HTTP only, no fragments)."""
    raw = str(uri or "").strip()
    if not raw or len(raw) > 2048:
        raise OAuth21Error("invalid_redirect_uri", "redirect_uri must be 1..2048 chars")
    if any(ch.isspace() or ord(ch) < 32 for ch in raw):
        raise OAuth21Error("invalid_redirect_uri", "redirect_uri contains invalid characters")
    parsed = urlsplit(raw)
    if parsed.fragment:
        raise OAuth21Error("invalid_redirect_uri", "redirect_uri must not contain a fragment")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host:
        raise OAuth21Error("invalid_redirect_uri", "redirect_uri must include a host")
    if parsed.username or parsed.password:
        raise OAuth21Error("invalid_redirect_uri", "redirect_uri must not embed credentials")
    if scheme == "https":
        return raw
    if scheme == "http" and host in _LOOPBACK_HOSTS:
        return raw
    raise OAuth21Error(
        "invalid_redirect_uri",
        "redirect_uri must use https or loopback http (localhost / 127.0.0.1 / ::1)",
    )


def normalize_resource(resource: str | None) -> str:
    """Normalize an RFC 8707 resource indicator URI."""
    raw = str(resource or "").strip()
    if not raw:
        return ""
    if len(raw) > 2048 or any(ord(ch) < 32 or ch.isspace() for ch in raw):
        raise OAuth21Error("invalid_target", "resource URI contains invalid characters")
    parsed = urlsplit(raw)
    if parsed.fragment:
        raise OAuth21Error("invalid_target", "resource URI must not include a fragment")
    if parsed.query:
        raise OAuth21Error("invalid_target", "resource URI must not include a query string")
    if parsed.username is not None or parsed.password is not None:
        raise OAuth21Error("invalid_target", "resource URI must not include userinfo")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not host:
        raise OAuth21Error("invalid_target", "resource URI must be an http(s) URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise OAuth21Error("invalid_target", "resource URI contains invalid port") from exc
    host_fmt = f"[{host}]" if ":" in host else host
    default_port = 443 if scheme == "https" else 80
    netloc = host_fmt if (port is None or port == default_port) else f"{host_fmt}:{port}"
    path = parsed.path.rstrip("/") or "/"
    return f"{scheme}://{netloc}{path}"


def resource_matches(bound_resource: str, expected_resource: str) -> bool:
    """Enforce RFC 8707 audience match with explicit MCP/A2A mount rules (fail-closed)."""
    if not bound_resource or not expected_resource:
        return False
    try:
        bound = normalize_resource(bound_resource)
        expected = normalize_resource(expected_resource)
    except OAuth21Error:
        return False
    if bound == expected:
        return True
    pb = urlsplit(bound)
    pe = urlsplit(expected)
    if pb.scheme == pe.scheme and pb.netloc == pe.netloc:
        if pb.path in _MCP_HTTP_EQUIV_PATHS and pe.path in _MCP_HTTP_EQUIV_PATHS:
            return True
        if pb.path in _MCP_HTTP_EQUIV_PATHS and (
            pe.path == "/api/mcp/elicitations" or pe.path.startswith("/api/mcp/elicitations/")
        ):
            return True
        if pb.path == "/a2a" and (
            pe.path == "/a2a" or pe.path.startswith("/a2a/") or pe.path.startswith("/api/a2a/")
        ):
            return True
    return False


@dataclass(frozen=True)
class OAuthClientRecord:
    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]
    grant_types: tuple[str, ...]
    response_types: tuple[str, ...]
    token_endpoint_auth_method: str
    scope: str
    workspace_id: str | None
    org_id: str | None
    created_at: float

    def to_metadata(self, *, client_secret: str | None = None) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "client_id": self.client_id,
            "client_name": self.client_name,
            "redirect_uris": list(self.redirect_uris),
            "grant_types": list(self.grant_types),
            "response_types": list(self.response_types),
            "token_endpoint_auth_method": self.token_endpoint_auth_method,
            "scope": self.scope,
            "client_id_issued_at": int(self.created_at),
        }
        if client_secret is not None:
            doc["client_secret"] = client_secret
            doc["client_secret_expires_at"] = 0
        return doc


class OAuth21Store:
    """Durable store for OAuth 2.1 DCR clients, PKCE codes & rotating tokens."""

    def __init__(
        self,
        db_path: Path | None = None,
        *,
        store: RelationalStore | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._consent_challenges: "OrderedDict[str, tuple[float, dict[str, Any]]]" = OrderedDict()
        self.dialect = configured_relational_dialect() if store is None else store.dialect
        resolved = db_path or (get_state_dir() / "auth" / "mcp_oauth21.db")
        self.db_path = resolved
        if store is not None:
            self._store = store
        else:
            resolved.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
            self._store = open_relational_store("mcp_oauth21", resolved)
        self._store.apply_migrations("mcp_oauth21", _MIGRATIONS)

    def create_consent_challenge(
        self,
        *,
        principal_id: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        resource: str,
        scopes: tuple[str, ...] | list[str],
        ttl_s: float = 300.0,
    ) -> str:
        tok = f"op_consent_{secrets.token_urlsafe(24)}"
        now = time.time()
        exp = now + max(30.0, min(600.0, float(ttl_s)))
        record = {
            "principal_id": str(principal_id),
            "client_id": str(client_id),
            "redirect_uri": str(redirect_uri),
            "code_challenge": str(code_challenge),
            "resource": str(resource),
            "scopes": tuple(scopes),
        }
        with self._lock:
            for k in [k for k, (t, _r) in self._consent_challenges.items() if t <= now]:
                self._consent_challenges.pop(k, None)
            self._consent_challenges[tok] = (exp, record)
            while len(self._consent_challenges) > 1024:
                self._consent_challenges.popitem(last=False)
        return tok

    def consume_consent_challenge(
        self,
        token: str,
        *,
        principal_id: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        resource: str,
        scopes: tuple[str, ...] | list[str],
    ) -> bool:
        raw = str(token or "").strip()
        if not raw:
            return False
        now = time.time()
        with self._lock:
            item = self._consent_challenges.pop(raw, None)
        if item is None:
            return False
        exp, rec = item
        if exp <= now:
            return False
        return (
            rec["principal_id"] == str(principal_id)
            and rec["client_id"] == str(client_id)
            and rec["redirect_uri"] == str(redirect_uri)
            and rec["code_challenge"] == str(code_challenge)
            and rec["resource"] == str(resource)
            and tuple(rec["scopes"]) == tuple(scopes)
        )

    def _prune_expired_tokens_locked(self, now: float) -> None:
        self._store.execute(
            "DELETE FROM oauth_tokens WHERE (revoked_at IS NOT NULL OR expires_at <= ?) AND expires_at < ?",
            (now - 300.0, now - 300.0),
        )
        self._store.execute(
            "DELETE FROM oauth_tokens WHERE revoked_at IS NOT NULL AND revoked_at < ?",
            (now - 86400.0,),
        )

    def close(self) -> None:
        with self._lock:
            self._store.close()

    def register_client(
        self,
        *,
        client_name: str,
        redirect_uris: list[str] | tuple[str, ...],
        grant_types: list[str] | tuple[str, ...] | None = None,
        response_types: list[str] | tuple[str, ...] | None = None,
        token_endpoint_auth_method: str = "none",
        scope: str = "mcp:invoke",
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> tuple[OAuthClientRecord, str | None]:
        name = str(client_name or "").strip()[:120] or "OpenProgram MCP Client"
        if not isinstance(redirect_uris, (list, tuple)) or not redirect_uris:
            raise OAuth21Error("invalid_redirect_uri", "redirect_uris must be a non-empty list")
        if len(redirect_uris) > 16:
            raise OAuth21Error("invalid_redirect_uri", "at most 16 redirect_uris are permitted")
        clean_uris = tuple(dict.fromkeys(validate_redirect_uri(u) for u in redirect_uris))

        auth_method = str(token_endpoint_auth_method or "none").strip().lower()
        if auth_method not in _AUTH_METHODS:
            raise OAuth21Error(
                "invalid_client_metadata",
                f"unsupported token_endpoint_auth_method: {auth_method}",
            )

        raw_grants = tuple(
            dict.fromkeys(str(g).strip() for g in (grant_types or ("authorization_code", "refresh_token")) if str(g).strip())
        )
        allowed_grants = {"authorization_code", "refresh_token"}
        if not raw_grants or any(g not in allowed_grants for g in raw_grants):
            raise OAuth21Error("invalid_client_metadata", "unsupported grant_types")

        raw_resp = tuple(
            dict.fromkeys(str(r).strip() for r in (response_types or ("code",)) if str(r).strip())
        )
        if raw_resp != ("code",):
            raise OAuth21Error("invalid_client_metadata", "only response_types=['code'] is supported")

        client_id = f"op_cid_{secrets.token_urlsafe(16)}"
        plain_secret: str | None = None
        secret_hash: str | None = None
        if auth_method != "none":
            plain_secret = f"op_cs_{secrets.token_urlsafe(24)}"
            secret_hash = _sha256_hex(plain_secret)

        now = time.time()
        clean_scope = " ".join(s for s in str(scope or "mcp:invoke").split() if s) or "mcp:invoke"
        with self._lock, self._store.transaction():
            self._prune_expired_tokens_locked(now)
            cnt_row = self._store.fetchone("SELECT COUNT(*) AS cnt FROM oauth_clients")
            cnt = int(cnt_row["cnt"]) if cnt_row is not None else 0
            if cnt >= MAX_REGISTERED_CLIENTS:
                stale_cutoff = now - 7 * 86400.0
                stale_rows = self._store.fetchall(
                    """
                    SELECT c.client_id
                    FROM oauth_clients c
                    WHERE c.created_at < ?
                      AND NOT EXISTS (
                          SELECT 1 FROM oauth_tokens t
                          WHERE t.client_id = c.client_id
                            AND t.revoked_at IS NULL
                            AND t.expires_at > ?
                      )
                    ORDER BY c.created_at ASC
                    LIMIT ?
                    """,
                    (stale_cutoff, now, (cnt - MAX_REGISTERED_CLIENTS) + 1),
                )
                for old in stale_rows:
                    oid = str(old["client_id"])
                    self._store.execute("DELETE FROM oauth_tokens WHERE client_id = ?", (oid,))
                    self._store.execute("DELETE FROM oauth_codes WHERE client_id = ?", (oid,))
                    self._store.execute("DELETE FROM oauth_clients WHERE client_id = ?", (oid,))
                cnt_after_row = self._store.fetchone("SELECT COUNT(*) AS cnt FROM oauth_clients")
                cnt_after = int(cnt_after_row["cnt"]) if cnt_after_row is not None else 0
                if cnt_after >= MAX_REGISTERED_CLIENTS:
                    raise OAuth21Error(
                        "temporarily_unavailable",
                        "client registration capacity reached",
                        status_code=429,
                    )
            self._store.execute(
                """
                INSERT INTO oauth_clients (
                    client_id, client_name, redirect_uris_json, grant_types_json,
                    response_types_json, token_endpoint_auth_method, client_secret_hash,
                    scope, workspace_id, org_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    client_id,
                    name,
                    json.dumps(list(clean_uris)),
                    json.dumps(list(raw_grants)),
                    json.dumps(list(raw_resp)),
                    auth_method,
                    secret_hash,
                    clean_scope,
                    workspace_id,
                    org_id,
                    now,
                ),
            )
            rec = OAuthClientRecord(
            client_id=client_id,
            client_name=name,
            redirect_uris=clean_uris,
            grant_types=raw_grants,
            response_types=raw_resp,
            token_endpoint_auth_method=auth_method,
            scope=clean_scope,
            workspace_id=workspace_id,
            org_id=org_id,
            created_at=now,
        )
        return rec, plain_secret

    def upsert_cimd_client(
        self,
        *,
        client_id: str,
        client_name: str,
        redirect_uris: list[str] | tuple[str, ...],
        scope: str = "mcp:invoke mcp:read",
        workspace_id: str | None = None,
        org_id: str | None = None,
    ) -> OAuthClientRecord:
        """Persist or refresh an MCP 2025-11-25 public CIMD client record by HTTPS ``client_id``."""
        cid = str(client_id or "").strip()
        if not cid.startswith("https://") or len(cid) > 2048:
            raise OAuth21Error("invalid_client", "CIMD client_id must be an https:// URL")
        name = str(client_name or "").strip()[:120] or cid[:120]
        if not isinstance(redirect_uris, (list, tuple)) or not redirect_uris:
            raise OAuth21Error("invalid_redirect_uri", "redirect_uris must be a non-empty list")
        if len(redirect_uris) > 16:
            raise OAuth21Error("invalid_redirect_uri", "at most 16 redirect_uris are permitted")
        clean_uris = tuple(dict.fromkeys(validate_redirect_uri(u) for u in redirect_uris))
        clean_scope = " ".join(s for s in str(scope or "mcp:invoke mcp:read").split() if s) or "mcp:invoke mcp:read"
        raw_grants = ("authorization_code", "refresh_token")
        raw_resp = ("code",)
        now = time.time()
        with self._lock, self._store.transaction():
            self._prune_expired_tokens_locked(now)
            existing = self._store.fetchone(
                "SELECT created_at, workspace_id, org_id FROM oauth_clients WHERE client_id = ?",
                (cid,),
            )
            created_at = float(existing["created_at"]) if existing is not None else now
            eff_ws = (
                str(existing["workspace_id"])
                if existing is not None and existing["workspace_id"] is not None
                else workspace_id
            )
            eff_org = (
                str(existing["org_id"])
                if existing is not None and existing["org_id"] is not None
                else org_id
            )
            self._store.execute(
                """
                INSERT INTO oauth_clients (
                    client_id, client_name, redirect_uris_json, grant_types_json,
                    response_types_json, token_endpoint_auth_method, client_secret_hash,
                    scope, workspace_id, org_id, created_at
                ) VALUES (?, ?, ?, ?, ?, 'none', NULL, ?, ?, ?, ?)
                ON CONFLICT (client_id) DO UPDATE SET
                    client_name = excluded.client_name,
                    redirect_uris_json = excluded.redirect_uris_json,
                    grant_types_json = excluded.grant_types_json,
                    response_types_json = excluded.response_types_json,
                    token_endpoint_auth_method = 'none',
                    client_secret_hash = NULL,
                    scope = excluded.scope
                """,
                (
                    cid,
                    name,
                    json.dumps(list(clean_uris)),
                    json.dumps(list(raw_grants)),
                    json.dumps(list(raw_resp)),
                    clean_scope,
                    eff_ws,
                    eff_org,
                    created_at,
                ),
            )
        return OAuthClientRecord(
            client_id=cid,
            client_name=name,
            redirect_uris=clean_uris,
            grant_types=raw_grants,
            response_types=raw_resp,
            token_endpoint_auth_method="none",
            scope=clean_scope,
            workspace_id=eff_ws,
            org_id=eff_org,
            created_at=created_at,
        )

    def get_client(self, client_id: str) -> OAuthClientRecord | None:
        cid = str(client_id or "").strip()
        if not cid:
            return None
        with self._lock:
            row = self._store.fetchone(
                """
                SELECT client_id, client_name, redirect_uris_json, grant_types_json,
                       response_types_json, token_endpoint_auth_method, scope,
                       workspace_id, org_id, created_at
                FROM oauth_clients WHERE client_id = ?
                """,
                (cid,),
            )
        if row is None:
            return None
        return OAuthClientRecord(
            client_id=str(row["client_id"]),
            client_name=str(row["client_name"]),
            redirect_uris=tuple(json.loads(str(row["redirect_uris_json"]))),
            grant_types=tuple(json.loads(str(row["grant_types_json"]))),
            response_types=tuple(json.loads(str(row["response_types_json"]))),
            token_endpoint_auth_method=str(row["token_endpoint_auth_method"]),
            scope=str(row["scope"]),
            workspace_id=str(row["workspace_id"]) if row["workspace_id"] is not None else None,
            org_id=str(row["org_id"]) if row["org_id"] is not None else None,
            created_at=float(row["created_at"]),
        )

    def _authenticate_client_locked(self, client_id: str, client_secret: str | None) -> Any:
        cid = str(client_id or "").strip()
        if not cid:
            raise OAuth21Error("invalid_client", "missing client_id", status_code=401)
        row = self._store.fetchone(
            "SELECT * FROM oauth_clients WHERE client_id = ?",
            (cid,),
        )
        if row is None:
            raise OAuth21Error("invalid_client", "unknown client_id", status_code=401)
        auth_method = str(row["token_endpoint_auth_method"])
        expected_hash = row["client_secret_hash"]
        if auth_method != "none":
            if not client_secret or not expected_hash:
                raise OAuth21Error("invalid_client", "client_secret required", status_code=401)
            if not hmac.compare_digest(_sha256_hex(str(client_secret)), str(expected_hash)):
                raise OAuth21Error("invalid_client", "invalid client credentials", status_code=401)
        return row

    def create_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        resource: str,
        scopes: tuple[str, ...] | list[str],
        principal_id: str,
        workspace_id: str = "default",
        org_id: str | None = None,
        is_owner: bool = False,
    ) -> str:
        method = str(code_challenge_method or "").strip()
        if method != "S256":
            raise OAuth21Error("invalid_request", "code_challenge_method must be S256")
        challenge = str(code_challenge or "").strip()
        if not _VALID_CHALLENGE_RE.fullmatch(challenge):
            raise OAuth21Error("invalid_request", "invalid PKCE code_challenge")
        norm_res = normalize_resource(resource)
        clean_scopes = tuple(dict.fromkeys(str(s).strip() for s in scopes if str(s).strip()))
        if not clean_scopes:
            raise OAuth21Error("invalid_scope", "at least one authorized scope is required")

        plain_code = f"op_ac_{secrets.token_urlsafe(32)}"
        code_hash = _sha256_hex(plain_code)
        family_id = f"fam_{secrets.token_urlsafe(12)}"
        now = time.time()
        with self._lock, self._store.transaction():
            client_row = self._store.fetchone(
                "SELECT client_id, redirect_uris_json, scope FROM oauth_clients WHERE client_id = ?",
                (str(client_id or "").strip(),),
            )
            if client_row is None:
                raise OAuth21Error("invalid_client", "unknown client_id", status_code=400)
            allowed_uris = json.loads(str(client_row["redirect_uris_json"]))
            if redirect_uri not in allowed_uris:
                raise OAuth21Error("invalid_request", "redirect_uri is not registered for this client")
            registered_scopes = set(str(client_row["scope"] or "").split())
            if registered_scopes and "*" not in registered_scopes:
                disallowed = [s for s in clean_scopes if s not in registered_scopes]
                if disallowed:
                    raise OAuth21Error(
                        "invalid_scope",
                        f"requested scope not allowed for client: {' '.join(disallowed)}",
                    )
            self._store.execute("DELETE FROM oauth_codes WHERE expires_at < ?", (now - 60.0,))
            self._store.execute(
                """
                INSERT INTO oauth_codes (
                    code_hash, client_id, redirect_uri, code_challenge, code_challenge_method,
                    resource, scopes_json, principal_id, workspace_id, org_id, is_owner,
                    family_id, expires_at, used_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    code_hash,
                    str(client_row["client_id"]),
                    redirect_uri,
                    challenge,
                    "S256",
                    norm_res,
                    json.dumps(list(clean_scopes)),
                    str(principal_id or "owner/local"),
                    str(workspace_id or "default"),
                    org_id,
                    1 if is_owner else 0,
                    family_id,
                    now + AUTH_CODE_TTL_S,
                    now,
                ),
            )
        return plain_code

    def _mint_token_pair_locked(
        self,
        *,
        family_id: str,
        client_id: str,
        resource: str,
        scopes: tuple[str, ...],
        principal_id: str,
        workspace_id: str,
        org_id: str | None,
        is_owner: bool,
        now: float,
    ) -> dict[str, Any]:
        self._prune_expired_tokens_locked(now)
        access_plain = f"op_mcp_at_{secrets.token_urlsafe(32)}"
        refresh_plain = f"op_mcp_rt_{secrets.token_urlsafe(32)}"
        scopes_json = json.dumps(list(scopes))
        owner_int = 1 if is_owner else 0
        for tok_type, plain, ttl in (
            ("access", access_plain, ACCESS_TOKEN_TTL_S),
            ("refresh", refresh_plain, REFRESH_TOKEN_TTL_S),
        ):
            self._store.execute(
                """
                INSERT INTO oauth_tokens (
                    token_hash, token_type, family_id, client_id, resource,
                    scopes_json, principal_id, workspace_id, org_id, is_owner,
                    expires_at, revoked_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    _sha256_hex(plain),
                    tok_type,
                    family_id,
                    client_id,
                    resource,
                    scopes_json,
                    principal_id,
                    workspace_id,
                    org_id,
                    owner_int,
                    now + ttl,
                    now,
                ),
            )
        out: dict[str, Any] = {
            "access_token": access_plain,
            "token_type": "Bearer",
            "expires_in": int(ACCESS_TOKEN_TTL_S),
            "refresh_token": refresh_plain,
            "scope": " ".join(scopes),
        }
        if resource:
            out["resource"] = resource
        return out

    def exchange_authorization_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        client_secret: str | None = None,
        resource: str | None = None,
    ) -> dict[str, Any]:
        raw_code = str(code or "").strip()
        verifier = str(code_verifier or "").strip()
        if not raw_code:
            raise OAuth21Error("invalid_grant", "missing authorization code")
        if not _VALID_VERIFIER_RE.fullmatch(verifier):
            raise OAuth21Error("invalid_grant", "invalid PKCE code_verifier")
        req_resource = normalize_resource(resource) if resource else ""
        code_hash = _sha256_hex(raw_code)
        now = time.time()

        replay_err: OAuth21Error | None = None
        token_pair: dict[str, Any] | None = None
        with self._lock, self._store.transaction():
            self._authenticate_client_locked(client_id, client_secret)
            row = self._store.fetchone("SELECT * FROM oauth_codes WHERE code_hash = ?", (code_hash,))
            if row is None:
                raise OAuth21Error("invalid_grant", "invalid authorization code")
            if str(row["client_id"]) != str(client_id):
                raise OAuth21Error("invalid_grant", "authorization code client mismatch")
            if row["used_at"] is not None:
                self._store.execute(
                    "UPDATE oauth_tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL",
                    (now, str(row["family_id"])),
                )
                replay_err = OAuth21Error("invalid_grant", "authorization code replay detected")
            else:
                if float(row["expires_at"]) <= now:
                    raise OAuth21Error("invalid_grant", "authorization code expired")
                if str(row["redirect_uri"]) != str(redirect_uri or "").strip():
                    raise OAuth21Error("invalid_grant", "redirect_uri mismatch")
                bound_resource = str(row["resource"] or "")
                if req_resource and bound_resource and not resource_matches(bound_resource, req_resource):
                    raise OAuth21Error("invalid_target", "resource parameter mismatch")
                eff_resource = bound_resource or req_resource
                computed_challenge = _s256_challenge(verifier)
                if not hmac.compare_digest(computed_challenge, str(row["code_challenge"])):
                    raise OAuth21Error("invalid_grant", "PKCE verification failed")

                cur = self._store.execute(
                    "UPDATE oauth_codes SET used_at = ? WHERE code_hash = ? AND used_at IS NULL",
                    (now, code_hash),
                )
                if cur.rowcount != 1:
                    self._store.execute(
                        "UPDATE oauth_tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL",
                        (now, str(row["family_id"])),
                    )
                    replay_err = OAuth21Error("invalid_grant", "authorization code already consumed")
                else:
                    scopes = tuple(json.loads(str(row["scopes_json"])))
                    token_pair = self._mint_token_pair_locked(
                        family_id=str(row["family_id"]),
                        client_id=str(row["client_id"]),
                        resource=eff_resource,
                        scopes=scopes,
                        principal_id=str(row["principal_id"]),
                        workspace_id=str(row["workspace_id"]),
                        org_id=str(row["org_id"]) if row["org_id"] is not None else None,
                        is_owner=bool(int(row["is_owner"])),
                        now=now,
                    )
        if replay_err is not None:
            raise replay_err
        assert token_pair is not None
        return token_pair

    def exchange_refresh_token(
        self,
        *,
        refresh_token: str,
        client_id: str,
        client_secret: str | None = None,
        scope: str | None = None,
        resource: str | None = None,
    ) -> dict[str, Any]:
        raw_rt = str(refresh_token or "").strip()
        if not raw_rt:
            raise OAuth21Error("invalid_grant", "missing refresh_token")
        rt_hash = _sha256_hex(raw_rt)
        req_resource = normalize_resource(resource) if resource else ""
        now = time.time()

        replay_err: OAuth21Error | None = None
        token_pair: dict[str, Any] | None = None
        with self._lock, self._store.transaction():
            self._authenticate_client_locked(client_id, client_secret)
            row = self._store.fetchone(
                "SELECT * FROM oauth_tokens WHERE token_hash = ? AND token_type = 'refresh'",
                (rt_hash,),
            )
            if row is None or str(row["client_id"]) != str(client_id):
                raise OAuth21Error("invalid_grant", "invalid refresh_token")
            if row["revoked_at"] is not None:
                self._store.execute(
                    "UPDATE oauth_tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL",
                    (now, str(row["family_id"])),
                )
                replay_err = OAuth21Error("invalid_grant", "refresh_token reuse detected")
            else:
                if float(row["expires_at"]) <= now:
                    raise OAuth21Error("invalid_grant", "refresh_token expired")

                bound_resource = str(row["resource"] or "")
                if req_resource and bound_resource and not resource_matches(bound_resource, req_resource):
                    raise OAuth21Error("invalid_target", "resource parameter mismatch")
                eff_resource = bound_resource or req_resource

                granted_scopes = tuple(json.loads(str(row["scopes_json"])))
                if scope is not None and scope.strip():
                    req_scopes = tuple(dict.fromkeys(s for s in scope.split() if s))
                    if any(s not in granted_scopes for s in req_scopes):
                        raise OAuth21Error("invalid_scope", "requested scope exceeds original grant")
                    eff_scopes = req_scopes
                else:
                    eff_scopes = granted_scopes

                cur = self._store.execute(
                    """
                    UPDATE oauth_tokens
                    SET revoked_at = ?
                    WHERE token_hash = ? AND token_type = 'refresh' AND revoked_at IS NULL
                    """,
                    (now, rt_hash),
                )
                if cur.rowcount != 1:
                    self._store.execute(
                        "UPDATE oauth_tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL",
                        (now, str(row["family_id"])),
                    )
                    replay_err = OAuth21Error("invalid_grant", "refresh_token already rotated")
                else:
                    token_pair = self._mint_token_pair_locked(
                        family_id=str(row["family_id"]),
                        client_id=str(row["client_id"]),
                        resource=eff_resource,
                        scopes=eff_scopes,
                        principal_id=str(row["principal_id"]),
                        workspace_id=str(row["workspace_id"]),
                        org_id=str(row["org_id"]) if row["org_id"] is not None else None,
                        is_owner=bool(int(row["is_owner"])),
                        now=now,
                    )
        if replay_err is not None:
            raise replay_err
        assert token_pair is not None
        return token_pair

    def revoke_token(
        self,
        token: str,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
    ) -> bool:
        raw = str(token or "").strip()
        if not raw:
            return False
        tok_hash = _sha256_hex(raw)
        now = time.time()
        with self._lock, self._store.transaction():
            if client_id:
                self._authenticate_client_locked(client_id, client_secret)
            row = self._store.fetchone(
                "SELECT token_type, family_id, client_id FROM oauth_tokens WHERE token_hash = ?",
                (tok_hash,),
            )
            if row is None:
                return False
            if client_id and str(row["client_id"]) != str(client_id):
                raise OAuth21Error("invalid_client", "token does not belong to client", status_code=403)
            if str(row["token_type"]) == "refresh":
                self._store.execute(
                    "UPDATE oauth_tokens SET revoked_at = ? WHERE family_id = ? AND revoked_at IS NULL",
                    (now, str(row["family_id"])),
                )
            else:
                self._store.execute(
                    "UPDATE oauth_tokens SET revoked_at = ? WHERE token_hash = ? AND revoked_at IS NULL",
                    (now, tok_hash),
                )
        return True

    def verify_access_token(
        self,
        token: str,
        *,
        expected_resource: str | None = None,
    ) -> dict[str, Any] | None:
        raw = str(token or "").strip()
        if not raw.startswith("op_mcp_at_"):
            return None
        tok_hash = _sha256_hex(raw)
        now = time.time()
        with self._lock:
            row = self._store.fetchone(
                """
                SELECT client_id, resource, scopes_json, principal_id, workspace_id,
                       org_id, is_owner, expires_at, revoked_at
                FROM oauth_tokens
                WHERE token_hash = ? AND token_type = 'access'
                """,
                (tok_hash,),
            )
        if row is None or row["revoked_at"] is not None or float(row["expires_at"]) <= now:
            return None
        bound_resource = str(row["resource"] or "")
        if not bound_resource:
            return None
        if expected_resource is not None:
            if not resource_matches(bound_resource, expected_resource):
                return None
        scopes = tuple(json.loads(str(row["scopes_json"])))
        client_id = str(row["client_id"])
        principal_id = str(row["principal_id"])
        is_owner = bool(int(row["is_owner"]))
        ws_id = str(row["workspace_id"] or "default")
        org_id = str(row["org_id"]) if row["org_id"] is not None else None
        return {
            "speaker_kind": "oauth_client",
            "speaker_id": client_id,
            "speaker_display": f"oauth:{client_id}",
            "principal_id": principal_id,
            "authority_tier": "paired",
            "interaction": "api",
            "role": "paired",
            "scopes": scopes,
            "workspace_id": ws_id,
            "org_id": org_id,
            "client_id": client_id,
            "oauth_resource": bound_resource,
            "oauth_is_owner": is_owner,
        }


_DEFAULT_STORE: OAuth21Store | None = None
_STORE_LOCK = threading.Lock()


def get_oauth21_store() -> OAuth21Store:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is None:
            _DEFAULT_STORE = OAuth21Store()
        return _DEFAULT_STORE


def reset_oauth21_store() -> None:
    global _DEFAULT_STORE
    with _STORE_LOCK:
        if _DEFAULT_STORE is not None:
            try:
                _DEFAULT_STORE.close()
            finally:
                _DEFAULT_STORE = None


__all__ = [
    "ACCESS_TOKEN_TTL_S",
    "AUTH_CODE_TTL_S",
    "OAuth21Error",
    "OAuth21Store",
    "OAuthClientRecord",
    "REFRESH_TOKEN_TTL_S",
    "get_oauth21_store",
    "normalize_resource",
    "reset_oauth21_store",
    "resource_matches",
    "validate_redirect_uri",
]
