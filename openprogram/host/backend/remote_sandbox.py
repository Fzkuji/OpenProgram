"""HTTP client backend driver for remote/cloud execution sandboxes (Modal/Firecracker/worker)."""
from __future__ import annotations

import ipaddress
import logging
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

from openprogram.host.backend.base import Backend, RunResult, running_on
from openprogram.host.security.safe_http_network import DecisionNetworkBackend
from openprogram.host.security.url_policy import (
    URLDecision,
    URLPolicyError,
    URLTrustClass,
    evaluate_url,
    resolve_all,
)

_log = logging.getLogger(__name__)
_BLOCKED_METADATA_HOSTS = frozenset({
    "169.254.169.254",
    "100.100.100.200",
    "169.254.170.2",
    "fd00:ec2::254",
    "metadata.google.internal",
    "metadata.azure.internal",
    "instance-data.ec2.internal",
})


def _is_metadata_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    unwrapped = getattr(ip_obj, "ipv4_mapped", None) or ip_obj
    if unwrapped.is_link_local or str(unwrapped) in _BLOCKED_METADATA_HOSTS:
        return True
    if isinstance(unwrapped, ipaddress.IPv4Address):
        return unwrapped in ipaddress.ip_network("169.254.0.0/16")
    return unwrapped in ipaddress.ip_network("fd00:ec2::/32")


def _check_metadata_host(raw_url: str) -> None:
    parsed = urlsplit(raw_url)
    host = (parsed.hostname or "").strip("[]").lower().rstrip(".")
    if host in _BLOCKED_METADATA_HOSTS:
        raise ValueError(f"remote sandbox url blocked (metadata host): {raw_url}")
    try:
        ip = ipaddress.ip_address(host)
        if _is_metadata_ip(ip):
            raise ValueError(f"remote sandbox url blocked (link-local/metadata): {raw_url}")
    except ValueError as exc:
        if "blocked" in str(exc):
            raise


def _evaluate_sandbox_url(
    url: str,
    *,
    method: str = "POST",
    allow_private: bool = False,
    allowed_methods: frozenset[str] = frozenset({"GET", "POST", "DELETE"}),
) -> URLDecision:
    _check_metadata_host(url)
    trust = URLTrustClass.OWNER_TOOL if allow_private else URLTrustClass.UNTRUSTED_PUBLIC
    try:
        decision = evaluate_url(
            "remote_sandbox",
            method,
            str(url or "").strip().rstrip("/"),
            trust_class=trust,
            allowed_methods=allowed_methods,
            allowed_ports=None if allow_private else frozenset({80, 443}),
            resolver=resolve_all,
        )
    except URLPolicyError as exc:
        raise ValueError(f"remote sandbox url rejected ({exc}): {url}") from exc
    for resolved_ip in decision.resolved_ips or ():
        try:
            ip_obj = ipaddress.ip_address(str(resolved_ip).split("%", 1)[0])
        except ValueError:
            continue
        if _is_metadata_ip(ip_obj):
            raise ValueError(
                f"remote sandbox url resolved to blocked metadata/link-local IP ({resolved_ip}): {url}"
            )
    return decision


class _NonClosingTransport(httpx.BaseTransport):
    """Wraps caller-supplied httpx.BaseTransport without closing it per-request."""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._inner.handle_request(request)

    def close(self) -> None:
        return None


class RemoteSandboxBackend(Backend):
    """Remote HTTP sandbox implementing the Backend execution and lifecycle contract."""

    backend_id = "remote_sandbox"

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        sandbox_id: str | None = None,
        machine_id: str = "remote_sandbox",
        timeout_s: float = 30.0,
        allow_private: bool = False,
        transport: httpx.BaseTransport | None = None,
        workspace_id: str | None = None,
        org_id: str | None = None,
        project_id: str | None = None,
        secret_env: dict[str, str] | None = None,
        inject_vault_secrets: bool = False,
    ) -> None:
        decision = _evaluate_sandbox_url(base_url, method="POST", allow_private=allow_private)
        self.base_url = decision.normalized_url.rstrip("/")
        self.api_key = str(api_key).strip() if api_key else None
        self.sandbox_id = str(sandbox_id).strip() if sandbox_id else None
        self.machine_id = str(machine_id or "remote_sandbox")
        self.timeout_s = max(1.0, float(timeout_s))
        self.allow_private = bool(allow_private)
        self._transport = transport
        self.workspace_id = str(workspace_id).strip() if workspace_id else None
        self.org_id = str(org_id).strip() if org_id else None
        self.project_id = str(project_id).strip() if project_id else None
        self.secret_env = {str(k): str(v) for k, v in (secret_env or {}).items()}
        self.inject_vault_secrets = bool(inject_vault_secrets)
        self.forked_from_snapshot: str | None = None

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.sandbox_id:
            headers["X-Sandbox-Id"] = self.sandbox_id
        if self.workspace_id:
            headers["X-OpenProgram-Workspace"] = self.workspace_id
        if self.org_id:
            headers["X-OpenProgram-Org"] = self.org_id
        return headers

    def _resolve_injected_env(self) -> dict[str, str]:
        merged: dict[str, str] = {}
        if self.inject_vault_secrets and (self.org_id or self.workspace_id or self.project_id):
            from openprogram.state.secrets.vault import get_secret_vault

            merged.update(
                get_secret_vault().resolve_env(
                    org_id=self.org_id,
                    workspace_id=self.workspace_id,
                    project_id=self.project_id,
                )
            )
        merged.update(self.secret_env)
        return merged

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> httpx.Response:
        eff_timeout = float(timeout_s or self.timeout_s)
        full_url = f"{self.base_url}{path}"
        if self._transport is not None:
            with httpx.Client(
                base_url=self.base_url,
                headers=self._headers(),
                timeout=eff_timeout,
                transport=_NonClosingTransport(self._transport),
                follow_redirects=False,
                trust_env=False,
            ) as client:
                return client.request(method, path, json=json, params=params)
        decision = _evaluate_sandbox_url(full_url, method=method, allow_private=self.allow_private)
        target = httpx.URL(full_url, params=params)
        req_headers = [(k.encode("ascii"), v.encode("utf-8")) for k, v in self._headers().items()]
        body = b""
        if json is not None:
            import json as _json

            body = _json.dumps(json).encode("utf-8")
        with httpcore.ConnectionPool(network_backend=DecisionNetworkBackend(decision)) as pool:
            resp = pool.request(
                method,
                str(target),
                headers=req_headers,
                content=body,
                extensions={"timeout": {"connect": eff_timeout, "read": eff_timeout, "write": eff_timeout, "pool": eff_timeout}},
            )
            return httpx.Response(
                status_code=int(resp.status),
                headers=resp.headers,
                content=resp.read(),
            )

    def health_check(self) -> dict[str, Any]:
        resp = self._request("GET", "/health", timeout_s=min(10.0, self.timeout_s))
        resp.raise_for_status()
        data = resp.json()
        return dict(data) if isinstance(data, dict) else {"status": "ok"}

    def run(self, command: str, timeout: float, cwd: str | None = None) -> RunResult:
        effective_timeout = max(0.5, float(timeout or self.timeout_s))
        injected = self._resolve_injected_env()
        payload: dict[str, Any] = {"command": command, "timeout_s": effective_timeout}
        if cwd:
            payload["cwd"] = cwd
        if self.sandbox_id:
            payload["sandbox_id"] = self.sandbox_id
        if injected:
            payload["env"] = injected
        with running_on(self.machine_id):
            try:
                resp = self._request("POST", "/run", json=payload, timeout_s=effective_timeout + 5.0)
                if resp.status_code >= 400:
                    err_txt = f"remote sandbox HTTP {resp.status_code}: {resp.text[:300]}"
                    if injected:
                        from openprogram.state.secrets.removal import (
                            active_secret_redaction_scope,
                            remove_secrets,
                        )

                        with active_secret_redaction_scope(injected):
                            err_txt = remove_secrets(err_txt)
                    return RunResult(exit_code=1, stdout="", stderr=err_txt)
                body = resp.json() if resp.content else {}
                out_s = str(body.get("stdout") or "")
                err_s = str(body.get("stderr") or "")
                if injected:
                    from openprogram.state.secrets.removal import (
                        active_secret_redaction_scope,
                        remove_secrets,
                    )

                    with active_secret_redaction_scope(injected):
                        out_s = remove_secrets(out_s)
                        err_s = remove_secrets(err_s)
                return RunResult(
                    exit_code=int(body.get("exit_code", 0)),
                    stdout=out_s,
                    stderr=err_s,
                    timed_out=bool(body.get("timed_out", False)),
                )
            except (httpx.TimeoutException, httpcore.TimeoutException):
                return RunResult(exit_code=-1, stdout="", stderr="remote sandbox timed out", timed_out=True)
            except Exception as exc:
                _log.debug("remote sandbox run failed", exc_info=True)
                return RunResult(exit_code=1, stdout="", stderr=f"{type(exc).__name__}: {exc}")

    def snapshot(
        self,
        name: str | None = None,
        *,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
        record_registry: bool = True,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if name:
            payload["name"] = name
        if self.sandbox_id:
            payload["sandbox_id"] = self.sandbox_id
        resp = self._request("POST", "/snapshot", json=payload)
        resp.raise_for_status()
        data = dict(resp.json())
        snap_id = str(data.get("snapshot_id") or data.get("id") or name or "").strip()
        if snap_id:
            data["snapshot_id"] = snap_id
            if record_registry:
                try:
                    from openprogram.host.backend.sandbox_snapshots import get_sandbox_snapshot_registry

                    get_sandbox_snapshot_registry().record(
                        snapshot_id=snap_id,
                        backend_id=self.backend_id,
                        source_ref=self.sandbox_id or self.base_url,
                        artifact_ref=snap_id,
                        execution_id=execution_id,
                        checkpoint_id=checkpoint_id,
                        metadata={"base_url": self.base_url, "remote": data},
                    )
                except Exception:
                    _log.debug("remote snapshot registry record skipped for %s", snap_id, exc_info=True)
        return data

    def fork(
        self,
        snapshot_id: str | None = None,
        *,
        name: str | None = None,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> "RemoteSandboxBackend":
        resolved_snap = str(snapshot_id).strip() if snapshot_id else ""
        if not resolved_snap:
            snap = self.snapshot(
                name=name,
                execution_id=execution_id,
                checkpoint_id=checkpoint_id,
            )
            resolved_snap = str(snap.get("snapshot_id") or "").strip()
            if not resolved_snap:
                raise RuntimeError("remote sandbox snapshot() did not return a snapshot_id")
        payload: dict[str, Any] = {"snapshot_id": resolved_snap}
        if name:
            payload["name"] = name
        if self.sandbox_id:
            payload["sandbox_id"] = self.sandbox_id
        resp = self._request("POST", "/fork", json=payload)
        resp.raise_for_status()
        body = dict(resp.json()) if resp.content else {}
        child_id = str(body.get("sandbox_id") or body.get("id") or "").strip() or None
        child = RemoteSandboxBackend(
            self.base_url,
            api_key=self.api_key,
            sandbox_id=child_id,
            machine_id=self.machine_id,
            timeout_s=self.timeout_s,
            allow_private=self.allow_private,
            transport=self._transport,
            workspace_id=self.workspace_id,
            org_id=self.org_id,
            project_id=self.project_id,
            secret_env=self.secret_env,
            inject_vault_secrets=self.inject_vault_secrets,
        )
        child.forked_from_snapshot = resolved_snap
        return child

    def pty_stream_spec(
        self,
        command: str = "/bin/sh",
        *,
        cols: int = 120,
        rows: int = 36,
        cwd: str | None = None,
    ) -> dict[str, Any]:
        ws_base = self.base_url
        if ws_base.startswith("https://"):
            ws_base = "wss://" + ws_base[len("https://"):]
        elif ws_base.startswith("http://"):
            ws_base = "ws://" + ws_base[len("http://"):]
        c = max(10, int(cols))
        r = max(4, int(rows))
        return {
            "mode": "remote_ws",
            "url": f"{ws_base}/pty?cols={c}&rows={r}",
            "headers": self._headers(),
            "sandbox_id": self.sandbox_id,
            "command": command,
            "cwd": cwd,
            "cols": c,
            "rows": r,
        }

    def diff(self) -> list[dict[str, str]]:
        params = {"sandbox_id": self.sandbox_id} if self.sandbox_id else None
        resp = self._request("GET", "/diff", params=params)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and isinstance(data.get("changes"), list):
            return [dict(item) for item in data["changes"] if isinstance(item, dict)]
        if isinstance(data, list):
            return [dict(item) for item in data if isinstance(item, dict)]
        return []

    def forward_port(
        self,
        container_port: int,
        host_port: int | None = None,
    ) -> dict[str, Any]:
        cport = int(container_port)
        if cport <= 0 or cport > 65535:
            raise ValueError("container_port must be 1..65535")
        payload: dict[str, Any] = {"container_port": cport}
        if host_port is not None:
            hport = int(host_port)
            if hport <= 0 or hport > 65535:
                raise ValueError("host_port must be 1..65535")
            payload["host_port"] = hport
        if self.sandbox_id:
            payload["sandbox_id"] = self.sandbox_id
        resp = self._request("POST", "/ports", json=payload)
        resp.raise_for_status()
        return dict(resp.json())


__all__ = ["RemoteSandboxBackend"]
