"""OIDC / JWKS JWT bearer verification mapping identity claims into RBAC authorities."""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import logging
import os
import threading
import time
from typing import Any, Callable

_log = logging.getLogger(__name__)

import httpcore
import jwt
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from openprogram.host.security.safe_http_network import DecisionNetworkBackend
from openprogram.host.security.url_policy import URLPolicyError, URLTrustClass, evaluate_url, resolve_all
from openprogram.state.authority import ROLE_DEFAULT_SCOPES

_ROLE_PRECEDENCE = {"owner": 4, "admin": 3, "member": 2, "viewer": 1, "paired": 0}


class OIDCVerificationError(ValueError):
    """Raised when OIDC JWT validation fails."""


@dataclass(frozen=True)
class OIDCConfig:
    issuer: str
    audience: str
    jwks_url: str | None = None
    jwks_data: dict[str, Any] | None = None
    algorithms: tuple[str, ...] = ("RS256", "ES256")
    role_claim: str = "groups"
    role_map: dict[str, str] = field(
        default_factory=lambda: {
            "owner": "owner",
            "owners": "owner",
            "admin": "admin",
            "admins": "admin",
            "member": "member",
            "members": "member",
            "viewer": "viewer",
            "viewers": "viewer",
        }
    )
    default_role: str = "viewer"
    workspace_claim: str = "workspace_id"
    org_claim: str = "org_id"
    clock_skew_s: int = 60
    jwks_ttl_s: float = 300.0
    allow_private_jwks: bool = False


class OIDCVerifier:
    """Verifies signed OIDC RS256/ES256 JWTs against static or cached remote JWKS."""

    def __init__(
        self,
        config: OIDCConfig,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not config.issuer or not config.audience:
            raise ValueError("OIDC issuer and audience must be non-empty")
        if config.jwks_data is None and not config.jwks_url:
            raise ValueError("OIDCConfig requires jwks_data or jwks_url")
        self.config = config
        self._clock = clock
        self._lock = threading.Lock()
        self._cached_keys: dict[str, tuple[str, Any]] = {}
        self._cached_at: float = 0.0

    def _fetch_jwks(self) -> dict[str, Any]:
        if self.config.jwks_data is not None:
            return dict(self.config.jwks_data)
        url = str(self.config.jwks_url or "").strip()
        trust = URLTrustClass.OWNER_TOOL if self.config.allow_private_jwks else URLTrustClass.UNTRUSTED_PUBLIC
        schemes = (
            frozenset({"http", "https"})
            if self.config.allow_private_jwks
            else frozenset({"https"})
        )
        try:
            decision = evaluate_url(
                "oidc.jwks",
                "GET",
                url,
                trust_class=trust,
                allowed_schemes=schemes,
                allowed_methods=frozenset({"GET"}),
                allowed_ports=None if self.config.allow_private_jwks else frozenset({443}),
                resolver=resolve_all,
            )
        except URLPolicyError as exc:
            raise OIDCVerificationError(f"JWKS URL rejected ({exc})") from exc
        try:
            with httpcore.ConnectionPool(network_backend=DecisionNetworkBackend(decision)) as pool:
                resp = pool.request("GET", url, extensions={"timeout": {"connect": 5.0, "read": 5.0}})
                if int(resp.status) >= 400:
                    raise OIDCVerificationError(f"JWKS endpoint returned HTTP {resp.status}")
                data = json.loads(resp.read().decode("utf-8"))
        except OIDCVerificationError:
            raise
        except Exception as exc:
            raise OIDCVerificationError(f"JWKS fetch failed ({exc})") from exc
        if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
            raise OIDCVerificationError("JWKS response missing keys array")
        return data

    @staticmethod
    def _parse_jwk_map(jwks: dict[str, Any]) -> dict[str, tuple[str, Any]]:
        out: dict[str, tuple[str, Any]] = {}
        for jwk in jwks.get("keys") or ():
            if not isinstance(jwk, dict):
                continue
            kty = str(jwk.get("kty") or "").upper()
            kid = str(jwk.get("kid") or "_default")
            try:
                if kty == "RSA":
                    out[kid] = ("RS", RSAAlgorithm.from_jwk(json.dumps(jwk)))
                elif kty == "EC":
                    out[kid] = ("ES", ECAlgorithm.from_jwk(json.dumps(jwk)))
            except Exception as exc:
                raise OIDCVerificationError(f"invalid JWK for key {kid!r}: {exc}") from exc
        return out

    def _resolve_key(self, kid: str | None) -> Any:
        now = float(self._clock())
        with self._lock:
            stale = (now - self._cached_at) >= self.config.jwks_ttl_s or not self._cached_keys
            if not stale and kid and kid in self._cached_keys:
                return self._cached_keys[kid][1]
            if not stale and not kid and len(self._cached_keys) == 1:
                return next(iter(self._cached_keys.values()))[1]
        jwks = self._fetch_jwks()
        parsed = self._parse_jwk_map(jwks)
        with self._lock:
            self._cached_keys = parsed
            self._cached_at = now
        if kid:
            found = parsed.get(kid)
            if found is None:
                raise OIDCVerificationError(f"signing key {kid!r} not found in JWKS")
            return found[1]
        if len(parsed) == 1:
            return next(iter(parsed.values()))[1]
        if "_default" in parsed:
            return parsed["_default"][1]
        raise OIDCVerificationError("unable to select JWK without kid header")

    def _resolve_role(self, claims: dict[str, Any]) -> str:
        raw_groups = claims.get(self.config.role_claim)
        if raw_groups is None and self.config.role_claim != "roles":
            raw_groups = claims.get("roles")
        if isinstance(raw_groups, str):
            items = [raw_groups]
        elif isinstance(raw_groups, (list, tuple, set)):
            items = [str(x) for x in raw_groups if isinstance(x, str)]
        else:
            items = []
        best_role = self.config.default_role if self.config.default_role in ROLE_DEFAULT_SCOPES else "viewer"
        best_rank = _ROLE_PRECEDENCE.get(best_role, 1)
        for item in items:
            mapped = self.config.role_map.get(item) or self.config.role_map.get(item.lower())
            if mapped and mapped in ROLE_DEFAULT_SCOPES:
                rank = _ROLE_PRECEDENCE.get(mapped, 0)
                if rank > best_rank:
                    best_role = mapped
                    best_rank = rank
        return best_role

    def _extract_groups(self, claims: dict[str, Any]) -> list[str]:
        out: list[str] = []
        seen: set[str] = set()
        for key in dict.fromkeys((self.config.role_claim, "groups", "roles")):
            raw = claims.get(key)
            if isinstance(raw, str):
                cand = [raw]
            elif isinstance(raw, (list, tuple, set)):
                cand = [str(x) for x in raw if isinstance(x, str)]
            else:
                cand = []
            for item in cand:
                s = item.strip()
                if s and len(s) <= 128 and s not in seen:
                    seen.add(s)
                    out.append(s)
                    if len(out) >= 128:
                        return out
        try:
            from openprogram.state import org_hierarchy
            from openprogram.state.paths import get_state_dir
            from openprogram.state.relational import configured_relational_dialect

            if (
                org_hierarchy._DEFAULT_HIERARCHY is not None
                or configured_relational_dialect() == "postgres"
                or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
            ):
                verified_email = claims.get("email") if claims.get("email_verified") is True else None
                raw_org = claims.get(self.config.org_claim)
                claim_org = str(raw_org).strip() if isinstance(raw_org, str) and raw_org.strip() else None
                scim_groups = org_hierarchy.get_org_hierarchy_store().resolve_scim_user_groups(
                    external_id=claims.get("sub"),
                    email=verified_email,
                    org_id=claim_org,
                )
                for grp in scim_groups:
                    if grp not in seen:
                        seen.add(grp)
                        out.append(grp)
                        if len(out) >= 128:
                            break
        except Exception:
            _log.debug("SCIM group resolution skipped for OIDC", exc_info=True)
        return out

    def verify_jwt(self, token: str) -> dict[str, Any]:
        if not isinstance(token, str) or token.count(".") != 2:
            raise OIDCVerificationError("malformed JWT")
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError as exc:
            raise OIDCVerificationError(f"invalid JWT header: {exc}") from exc
        alg = str(header.get("alg") or "")
        if alg not in self.config.algorithms:
            raise OIDCVerificationError(f"unsupported JWT algorithm {alg!r}")
        key = self._resolve_key(header.get("kid"))
        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=list(self.config.algorithms),
                audience=self.config.audience,
                issuer=self.config.issuer,
                leeway=int(self.config.clock_skew_s),
                options={"require": ["exp", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise OIDCVerificationError(f"JWT validation failed: {exc}") from exc
        sub = str(claims.get("sub") or "").strip()
        if not sub:
            raise OIDCVerificationError("JWT missing sub claim")
        raw_ws = claims.get(self.config.workspace_claim)
        workspace_id = str(raw_ws).strip() if isinstance(raw_ws, str) and raw_ws.strip() else "default"
        raw_org = claims.get(self.config.org_claim)
        org_id = str(raw_org).strip() if isinstance(raw_org, str) and raw_org.strip() else None
        try:
            from openprogram.state import org_hierarchy
            from openprogram.state.paths import get_state_dir
            from openprogram.state.relational import configured_relational_dialect

            if (
                org_hierarchy._DEFAULT_HIERARCHY is not None
                or configured_relational_dialect() == "postgres"
                or (get_state_dir() / "identity" / "org_hierarchy.db").exists()
            ):
                verified_email = claims.get("email") if claims.get("email_verified") is True else None
                if org_hierarchy.get_org_hierarchy_store().is_scim_user_deactivated(
                    external_id=sub,
                    email=verified_email,
                    org_id=org_id or "default",
                ):
                    raise OIDCVerificationError("SCIM user deactivated")
        except OIDCVerificationError:
            raise
        except Exception:
            _log.debug("SCIM deactivation check skipped for OIDC", exc_info=True)
        role = self._resolve_role(claims)
        groups = self._extract_groups(claims)
        iss_hash = hashlib.sha256(self.config.issuer.encode("utf-8")).hexdigest()[:8]
        principal = f"oidc/{iss_hash}/{sub}"
        display = str(claims.get("email") or claims.get("name") or sub)
        return {
            "speaker_kind": "oidc",
            "speaker_id": principal,
            "speaker_display": display,
            "principal_id": principal,
            "authority_tier": "owner" if role == "owner" else "paired",
            "interaction": "non-interactive",
            "role": role,
            "groups": groups,
            "scopes": sorted(ROLE_DEFAULT_SCOPES.get(role, ())),
            "workspace_id": workspace_id,
            "tenant_id": workspace_id,
            "org_id": org_id,
            "oidc_sub": sub,
            "oidc_issuer": self.config.issuer,
        }

    def try_verify_jwt(self, token: str) -> dict[str, Any] | None:
        try:
            return self.verify_jwt(token)
        except OIDCVerificationError:
            return None


_OIDC_LOCK = threading.Lock()
_DEFAULT_VERIFIER: OIDCVerifier | None = None


def configure_oidc_verifier(config: OIDCConfig | None) -> OIDCVerifier | None:
    global _DEFAULT_VERIFIER
    with _OIDC_LOCK:
        _DEFAULT_VERIFIER = OIDCVerifier(config) if config is not None else None
        return _DEFAULT_VERIFIER


def reset_oidc_verifier() -> None:
    global _DEFAULT_VERIFIER
    with _OIDC_LOCK:
        _DEFAULT_VERIFIER = None


def get_oidc_verifier() -> OIDCVerifier | None:
    global _DEFAULT_VERIFIER
    with _OIDC_LOCK:
        if _DEFAULT_VERIFIER is not None:
            return _DEFAULT_VERIFIER
        iss = os.environ.get("OPENPROGRAM_OIDC_ISSUER", "").strip()
        aud = os.environ.get("OPENPROGRAM_OIDC_AUDIENCE", "").strip()
        jwks_url = os.environ.get("OPENPROGRAM_OIDC_JWKS_URL", "").strip()
        if iss and aud and jwks_url:
            _DEFAULT_VERIFIER = OIDCVerifier(
                OIDCConfig(
                    issuer=iss,
                    audience=aud,
                    jwks_url=jwks_url,
                    allow_private_jwks=os.environ.get("OPENPROGRAM_OIDC_ALLOW_PRIVATE", "").strip().lower()
                    in {"1", "true", "yes"},
                )
            )
        return _DEFAULT_VERIFIER


__all__ = [
    "OIDCConfig",
    "OIDCVerificationError",
    "OIDCVerifier",
    "configure_oidc_verifier",
    "get_oidc_verifier",
    "reset_oidc_verifier",
]
