"""Shared SSRF-guarded HTTP transport, SecretVault lookup, repo allowlist & log scrubbing for Forge clients."""
from __future__ import annotations

import logging
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

from openprogram.host.security.url_policy import URLPolicyError, evaluate_url
from openprogram.runtime.execution.trajectory import redact_secrets
from openprogram.state.secrets.vault import SecretVaultStore, get_secret_vault
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_log = logging.getLogger(__name__)

MAX_FORGE_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_FORGE_LOG_BYTES = 256 * 1024
_SENSITIVE_PREVIEW_PARAMS = frozenset({
    "preview_token",
    "access_token",
    "token",
    "api_key",
    "apikey",
    "secret",
    "password",
    "auth",
    "authorization",
    "key",
    "session_token",
})


def strip_preview_url_secrets(url: str) -> str:
    """Remove credential-bearing query parameters from preview URLs before posting publicly."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if not parts.query:
        return raw
    kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() not in _SENSITIVE_PREVIEW_PARAMS]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))


def scrub_forge_text(text: str, *, workspace_id: str = "default", max_chars: int = 32_768) -> str:
    """Scrub tokens/credentials from CI logs and outbound forge comments via regex + DLP."""
    cleaned = redact_secrets(str(text or ""))
    if not isinstance(cleaned, str):
        cleaned = str(cleaned)
    try:
        from openprogram.state.safeguards import dlp as _dlp_mod

        if getattr(_dlp_mod, "_DEFAULT_DLP_ENGINE", None) is not None:
            dec = _dlp_mod.get_dlp_engine().inspect_text(
                cleaned,
                direction="tool_output",
                tool_name="forge",
                workspace_id=workspace_id,
                record_audit=False,
            )
            if dec.sanitized_text:
                cleaned = dec.sanitized_text
    except Exception:
        _log.debug("optional DLP forge scrub skipped", exc_info=True)
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars] + "\n...[truncated]"
    return cleaned


def resolve_installation_secret(
    installation: Mapping[str, Any],
    *,
    field: str = "secret_ref_id",
    vault: SecretVaultStore | None = None,
) -> str:
    """Fetch a Forge credential or webhook secret from ``SecretVaultStore`` for the installation workspace."""
    ref = str(installation.get(field) or "").strip()
    if not ref:
        raise ValueError(f"installation {installation.get('installation_id')!r} missing {field}")
    ws = str(installation.get("workspace_id") or "default").strip() or "default"
    st = vault or get_secret_vault()
    val = st.get_secret_value("workspace", ws, ref)
    if not val and installation.get("org_id"):
        val = st.get_secret_value("org", str(installation["org_id"]), ref)
    if not val:
        raise ValueError(f"secret {ref!r} not found in vault for workspace {ws!r}")
    return val


def is_repo_allowed(installation: Mapping[str, Any], repo_full_name: str) -> bool:
    """Return True when ``repo_full_name`` satisfies the installation's ``repo_allowlist``."""
    allow = [str(r).strip().lower() for r in (installation.get("repo_allowlist") or ()) if str(r).strip()]
    if not allow:
        return True
    target = str(repo_full_name or "").strip().lower()
    if not target:
        return False
    for pat in allow:
        if pat == "*" or pat == target:
            return True
        if pat.endswith("/*") and target.startswith(pat[:-1]):
            return True
    return False


def forge_http_request(
    method: str,
    url: str,
    *,
    headers: Mapping[str, str] | None = None,
    json_body: Any = None,
    transport: httpx.BaseTransport | None = None,
    max_bytes: int = MAX_FORGE_RESPONSE_BYTES,
    timeout_s: float = 20.0,
) -> tuple[int, bytes, dict[str, str]]:
    """Execute a redirect-disabled, size-bounded, SSRF-guarded HTTPS call to a Git forge API."""
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError(f"forge URL must use https://: {url!r}")
    if transport is None:
        from openprogram.host.security.safe_http import proxy_resolves

        try:
            evaluate_url(
                "forge",
                method.upper(),
                url,
                allowed_schemes=frozenset({"https"}),
                allowed_methods=frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"}),
                # The request goes through the managed client: decide as it will.
                proxy_resolves=proxy_resolves("forge.api", url),
            )
        except URLPolicyError as exc:
            raise ValueError(f"SSRF blocked forge URL {url!r}: {exc}") from exc

    req_headers = {"User-Agent": "OpenProgram-ForgePlane/1.0", **dict(headers or {})}
    if transport is None:
        # An installation's API base may come from a scoped caller: the managed
        # client dials only public https addresses, checked again per request,
        # keeps the credential on that origin and follows no redirect.
        from openprogram.host.security.safe_http import safe_client

        client = safe_client("forge.api", timeout=timeout_s)
    else:
        # Only a transport the caller passes in (tests) carries the request.
        client = httpx.Client(transport=transport, follow_redirects=False, timeout=timeout_s)
    with client:
        try:
            with client.stream(method.upper(), url, headers=req_headers, json=json_body) as resp:
                if 300 <= resp.status_code < 400:
                    raise ValueError(f"forge API returned disallowed redirect {resp.status_code}")
                buf = bytearray()
                for chunk in resp.iter_bytes():
                    if len(buf) + len(chunk) > max_bytes:
                        buf.extend(chunk[: max(0, max_bytes - len(buf))])
                        break
                    buf.extend(chunk)
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return int(resp.status_code), bytes(buf), resp_headers
        except URLPolicyError as exc:
            if exc.reason == "REDIRECT_FORBIDDEN":
                raise ValueError("forge API returned disallowed redirect") from exc
            raise ValueError(f"forge request refused by SSRF policy ({exc.reason}): {exc.safe_url}") from exc


__all__ = [
    "MAX_FORGE_LOG_BYTES",
    "MAX_FORGE_RESPONSE_BYTES",
    "forge_http_request",
    "is_repo_allowed",
    "resolve_installation_secret",
    "scrub_forge_text",
    "strip_preview_url_secrets",
]
