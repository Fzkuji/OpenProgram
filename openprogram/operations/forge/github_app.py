"""GitHub App RS256 JWT authentication, Check Runs, failed Actions logs & PR comment client."""
from __future__ import annotations

from collections import OrderedDict
import base64
from datetime import datetime
import hashlib
import json
import threading
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import quote

from openprogram.operations.forge.common import (
    MAX_FORGE_LOG_BYTES,
    forge_http_request,
    resolve_installation_secret,
    scrub_forge_text,
)
from openprogram.state.secrets.vault import SecretVaultStore
from openprogram.host._platform.lean_imports import on_use

# Imported where first used: binding the Worker's port does not load an HTTP client.
httpx = on_use("httpx")

_GLOBAL_TOKEN_LOCK = threading.Lock()
_GLOBAL_TOKEN_CACHE: OrderedDict[tuple[str, str, str, str, str], tuple[str, float]] = OrderedDict()


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def mint_github_app_jwt(
    app_id: str,
    private_key_pem: str,
    *,
    now: float | None = None,
    ttl_s: int = 540,
) -> str:
    """Create a cryptographically signed RS256 JWT for GitHub App authentication."""
    clean_app = str(app_id or "").strip()
    if not clean_app:
        raise ValueError("app_id is required to mint GitHub App JWT")
    issued = int(time.time() if now is None else now) - 30
    exp = issued + 30 + max(60, min(int(ttl_s), 600))
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url(
        json.dumps({"iat": issued, "exp": exp, "iss": clean_app}, separators=(",", ":")).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")

    # Loaded to sign, not with the forge: cryptography is about 40 modules.
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    key = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("GitHub App private key must be an RSA private key")
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{header}.{payload}.{_b64url(signature)}"


def _encode_repo(repo_full_name: str) -> str:
    parts = [p.strip() for p in str(repo_full_name or "").split("/") if p.strip()]
    if len(parts) != 2:
        raise ValueError(f"invalid GitHub repository name: {repo_full_name!r}")
    return f"{quote(parts[0], safe='')}/{quote(parts[1], safe='')}"


class GitHubAppClient:
    """GitHub App REST client with cached installation token exchange & secret scrubbing."""

    def __init__(
        self,
        installation: Mapping[str, Any],
        *,
        vault: SecretVaultStore | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.installation = dict(installation)
        self.workspace_id = str(self.installation.get("workspace_id") or "default")
        self.api_base = str(self.installation.get("api_base_url") or "https://api.github.com").rstrip("/")
        self._vault = vault
        self._transport = transport
        self._clock = clock
        self._tok_lock = threading.Lock()
        self._cached_token: str | None = None
        self._token_expires_at: float = 0.0

    def _get_token(self) -> str:
        policy = self.installation.get("policy") or {}
        auth_mode = str(policy.get("auth_mode") or "app").strip().lower()
        secret = resolve_installation_secret(self.installation, field="secret_ref_id", vault=self._vault)
        if auth_mode == "token" or "PRIVATE KEY" not in secret:
            return secret

        now = float(self._clock())
        inst_id = str(self.installation.get("installation_id") or "")
        app_id = str(policy.get("app_id") or self.installation.get("external_account") or "")
        ext_inst_id = str(policy.get("installation_external_id") or self.installation.get("external_account") or "")
        if not ext_inst_id:
            raise ValueError("GitHub App installation policy requires installation_external_id or external_account")
        cache_key = (
            inst_id,
            self.api_base,
            app_id,
            ext_inst_id,
            hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16],
        )
        with _GLOBAL_TOKEN_LOCK:
            cached = _GLOBAL_TOKEN_CACHE.get(cache_key)
            if cached is not None and now < (cached[1] - 120.0):
                _GLOBAL_TOKEN_CACHE.move_to_end(cache_key)
                return cached[0]
        with self._tok_lock:
            if self._cached_token and now < (self._token_expires_at - 120.0):
                return self._cached_token
            jwt_tok = mint_github_app_jwt(app_id, secret, now=now)
            url = f"{self.api_base}/app/installations/{quote(ext_inst_id, safe='')}/access_tokens"
            status, body, _ = forge_http_request(
                "POST",
                url,
                headers={
                    "Authorization": f"Bearer {jwt_tok}",
                    "Accept": "application/vnd.github+json",
                },
                json_body={},
                transport=self._transport,
            )
            if status < 200 or status >= 300:
                raise RuntimeError(f"GitHub installation token exchange failed ({status})")
            data = json.loads(body.decode("utf-8"))
            tok = str(data.get("token") or "")
            if not tok:
                raise RuntimeError("GitHub installation token response missing token")
            self._cached_token = tok
            exp_ts = now + 3600.0
            raw_exp = data.get("expires_at")
            if isinstance(raw_exp, str) and raw_exp.strip():
                try:
                    exp_ts = datetime.fromisoformat(raw_exp.strip().replace("Z", "+00:00")).timestamp()
                except ValueError:
                    exp_ts = now + 3600.0
            self._token_expires_at = exp_ts
            with _GLOBAL_TOKEN_LOCK:
                _GLOBAL_TOKEN_CACHE.pop(cache_key, None)
                _GLOBAL_TOKEN_CACHE[cache_key] = (tok, self._token_expires_at)
                while len(_GLOBAL_TOKEN_CACHE) > 512:
                    _GLOBAL_TOKEN_CACHE.popitem(last=False)
            return tok

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
    ) -> Any:
        tok = self._get_token()
        url = f"{self.api_base}{path}"
        status, body, _ = forge_http_request(
            method,
            url,
            headers={
                "Authorization": f"Bearer {tok}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            json_body=json_body,
            transport=self._transport,
        )
        if status < 200 or status >= 300:
            raise RuntimeError(f"GitHub API {method} {path} failed with HTTP {status}")
        return json.loads(body.decode("utf-8")) if body else {}

    def list_check_runs(self, repo_full_name: str, ref: str) -> list[dict[str, Any]]:
        repo_enc = _encode_repo(repo_full_name)
        ref_enc = quote(str(ref or "").strip(), safe="")
        data = self._request_json("GET", f"/repos/{repo_enc}/commits/{ref_enc}/check-runs")
        runs: list[dict[str, Any]] = []
        for item in data.get("check_runs") or ():
            output = item.get("output") or {}
            runs.append({
                "job_id": item.get("id"),
                "name": str(item.get("name") or "check"),
                "status": str(item.get("status") or "completed"),
                "conclusion": str(item.get("conclusion") or ""),
                "summary": scrub_forge_text(
                    str(output.get("summary") or output.get("title") or ""),
                    workspace_id=self.workspace_id,
                    max_chars=2048,
                ),
                "details_url": str(item.get("details_url") or ""),
            })
        return runs

    def fetch_job_log(
        self,
        repo_full_name: str,
        job_id: int | str,
        *,
        max_bytes: int = MAX_FORGE_LOG_BYTES,
    ) -> str:
        tok = self._get_token()
        repo_enc = _encode_repo(repo_full_name)
        url = f"{self.api_base}/repos/{repo_enc}/actions/jobs/{quote(str(job_id), safe='')}/logs"
        status, body, _ = forge_http_request(
            "GET",
            url,
            headers={
                "Authorization": f"Bearer {tok}",
                "Accept": "application/vnd.github+json",
            },
            transport=self._transport,
            max_bytes=max_bytes,
        )
        if status < 200 or status >= 300:
            raise RuntimeError(f"GitHub job log fetch failed with HTTP {status}")
        raw_text = body.decode("utf-8", errors="replace")
        return scrub_forge_text(raw_text, workspace_id=self.workspace_id)

    def create_or_update_check_run(
        self,
        repo_full_name: str,
        *,
        name: str,
        head_sha: str,
        status: str = "completed",
        conclusion: str | None = None,
        title: str = "OpenProgram PR Watchdog",
        summary: str = "",
        annotations: Sequence[Mapping[str, Any]] = (),
        details_url: str | None = None,
    ) -> dict[str, Any]:
        repo_enc = _encode_repo(repo_full_name)
        payload: dict[str, Any] = {
            "name": str(name or "openprogram/watchdog"),
            "head_sha": str(head_sha),
            "status": str(status or "completed"),
            "output": {
                "title": scrub_forge_text(title, workspace_id=self.workspace_id, max_chars=256),
                "summary": scrub_forge_text(summary, workspace_id=self.workspace_id, max_chars=8192),
            },
        }
        if conclusion is not None and payload["status"] == "completed":
            payload["conclusion"] = str(conclusion)
        if details_url:
            payload["details_url"] = str(details_url)
        if annotations:
            payload["output"]["annotations"] = [dict(a) for a in annotations[:50]]
        return self._request_json("POST", f"/repos/{repo_enc}/check-runs", json_body=payload)

    def post_pr_comment(self, repo_full_name: str, pr_number: int, body: str) -> dict[str, Any]:
        repo_enc = _encode_repo(repo_full_name)
        clean_body = scrub_forge_text(body, workspace_id=self.workspace_id, max_chars=16_384)
        return self._request_json(
            "POST",
            f"/repos/{repo_enc}/issues/{int(pr_number)}/comments",
            json_body={"body": clean_body},
        )

    def reply_review_comment(
        self,
        repo_full_name: str,
        pr_number: int,
        comment_id: int | str,
        body: str,
    ) -> dict[str, Any]:
        repo_enc = _encode_repo(repo_full_name)
        clean_body = scrub_forge_text(body, workspace_id=self.workspace_id, max_chars=16_384)
        return self._request_json(
            "POST",
            f"/repos/{repo_enc}/pulls/{int(pr_number)}/comments/{quote(str(comment_id), safe='')}/replies",
            json_body={"body": clean_body},
        )

    def create_pull_request(
        self,
        repo_full_name: str,
        *,
        title: str,
        head: str,
        base: str,
        body: str = "",
    ) -> dict[str, Any]:
        repo_enc = _encode_repo(repo_full_name)
        return self._request_json(
            "POST",
            f"/repos/{repo_enc}/pulls",
            json_body={
                "title": scrub_forge_text(title, workspace_id=self.workspace_id, max_chars=256),
                "head": str(head),
                "base": str(base),
                "body": scrub_forge_text(body, workspace_id=self.workspace_id, max_chars=16_384),
            },
        )


__all__ = ["GitHubAppClient", "mint_github_app_jwt"]
