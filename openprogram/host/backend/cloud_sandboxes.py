"""Cloud sandbox drivers for E2B and Firecracker MicroVM control planes."""
from __future__ import annotations

import json as _json
import logging
import subprocess
from typing import Any

import httpcore
import httpx

from openprogram.host.backend.base import Backend, RunResult, running_on
from openprogram.host.backend.remote_sandbox import _NonClosingTransport, _evaluate_sandbox_url
from openprogram.host.security.safe_http_network import DecisionNetworkBackend

_log = logging.getLogger(__name__)


class _HttpCloudSandboxDriver(Backend):
    """Shared SSRF-checked HTTP control-plane helper for cloud & microVM drivers."""

    backend_id = "cloud_sandbox"

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout_s: float = 30.0,
        allow_private: bool = False,
        allowed_domains: dict[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        machine_id: str = "cloud_sandbox",
    ) -> None:
        decision = _evaluate_sandbox_url(base_url, method="POST", allow_private=allow_private)
        self.base_url = decision.normalized_url.rstrip("/")
        self.api_key = str(api_key).strip() if api_key else None
        self.timeout_s = max(1.0, float(timeout_s))
        self.allow_private = bool(allow_private)
        self.allowed_domains = dict(allowed_domains) if isinstance(allowed_domains, dict) else None
        self._transport = transport
        self.machine_id = str(machine_id or self.backend_id)
        self.forked_from_snapshot: str | None = None

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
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
                return client.request(method, path, json=json)
        decision = _evaluate_sandbox_url(
            full_url,
            method=method,
            allow_private=self.allow_private,
            allowed_methods=frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"}),
        )
        target = httpx.URL(full_url)
        req_headers = [(k.encode("ascii"), v.encode("utf-8")) for k, v in self._headers().items()]
        body = _json.dumps(json).encode("utf-8") if json is not None else b""
        with httpcore.ConnectionPool(network_backend=DecisionNetworkBackend(decision)) as pool:
            resp = pool.request(
                method,
                str(target),
                headers=req_headers,
                content=body,
                extensions={
                    "timeout": {
                        "connect": eff_timeout,
                        "read": eff_timeout,
                        "write": eff_timeout,
                        "pool": eff_timeout,
                    }
                },
            )
            return httpx.Response(status_code=int(resp.status), headers=resp.headers, content=resp.read())

    @staticmethod
    def _record_snapshot(
        *,
        snapshot_id: str,
        backend_id: str,
        source_ref: str,
        parent_snapshot_id: str | None = None,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        if not snapshot_id:
            return
        try:
            from openprogram.host.backend.sandbox_snapshots import get_sandbox_snapshot_registry

            get_sandbox_snapshot_registry().record(
                snapshot_id=snapshot_id,
                backend_id=backend_id,
                source_ref=source_ref,
                artifact_ref=snapshot_id,
                parent_snapshot_id=parent_snapshot_id,
                execution_id=execution_id,
                checkpoint_id=checkpoint_id,
                metadata=metadata,
            )
        except Exception:
            _log.debug("cloud sandbox snapshot registry skipped for %s", snapshot_id, exc_info=True)

    def spawn_spec(self, command: str, cwd: str | None = None) -> dict[str, Any]:
        del command, cwd
        raise NotImplementedError(f"use run() for {self.backend_id} sandboxes")

    def spawn(self, command: str, cwd: str | None = None) -> subprocess.Popen:
        del command, cwd
        raise NotImplementedError(f"use run() for {self.backend_id} sandboxes")


class E2BSandboxDriver(_HttpCloudSandboxDriver):
    """E2B cloud sandbox REST driver with pause-snapshot and fork lineage tracking."""

    backend_id = "e2b"

    def __init__(
        self,
        base_url: str = "https://api.e2b.dev",
        *,
        api_key: str | None = None,
        template: str = "base",
        sandbox_id: str | None = None,
        timeout_s: float = 30.0,
        allow_private: bool = False,
        allowed_domains: dict[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(
            base_url,
            api_key=api_key,
            timeout_s=timeout_s,
            allow_private=allow_private,
            allowed_domains=allowed_domains,
            transport=transport,
            machine_id="e2b",
        )
        self.template = str(template or "base").strip()
        self.sandbox_id = str(sandbox_id).strip() if sandbox_id else None

    def ensure_started(self) -> str:
        if self.sandbox_id:
            return self.sandbox_id
        payload: dict[str, Any] = {"templateID": self.template}
        if self.allowed_domains is not None:
            payload["network"] = {"allowed_domains": self.allowed_domains}
        resp = self._request("POST", "/sandboxes", json=payload)
        resp.raise_for_status()
        data = dict(resp.json()) if resp.content else {}
        sid = str(data.get("sandboxID") or data.get("sandbox_id") or data.get("id") or "").strip()
        if not sid:
            raise RuntimeError("E2B create sandbox response missing sandboxID")
        self.sandbox_id = sid
        return sid

    def run(self, command: str, timeout: float = 30.0, cwd: str | None = None) -> RunResult:
        eff_timeout = max(0.5, float(timeout or self.timeout_s))
        with running_on(self.machine_id):
            try:
                sid = self.ensure_started()
                payload: dict[str, Any] = {"cmd": command, "timeout": eff_timeout}
                if cwd:
                    payload["cwd"] = cwd
                resp = self._request(
                    "POST",
                    f"/sandboxes/{sid}/commands",
                    json=payload,
                    timeout_s=eff_timeout + 5.0,
                )
                if resp.status_code >= 400:
                    return RunResult(
                        exit_code=1,
                        stdout="",
                        stderr=f"E2B HTTP {resp.status_code}: {resp.text[:300]}",
                    )
                body = resp.json() if resp.content else {}
                return RunResult(
                    exit_code=int(body.get("exitCode", body.get("exit_code", 0))),
                    stdout=str(body.get("stdout") or ""),
                    stderr=str(body.get("stderr") or ""),
                    timed_out=bool(body.get("timedOut", body.get("timed_out", False))),
                )
            except (httpx.TimeoutException, httpcore.TimeoutException):
                return RunResult(exit_code=-1, stdout="", stderr="E2B command timed out", timed_out=True)
            except Exception as exc:
                _log.debug("E2B command failed", exc_info=True)
                return RunResult(exit_code=1, stdout="", stderr=f"{type(exc).__name__}: {exc}")

    def snapshot(
        self,
        label: str | None = None,
        *,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        sid = self.ensure_started()
        payload: dict[str, Any] = {}
        if label:
            payload["label"] = label
        resp = self._request("POST", f"/sandboxes/{sid}/pause", json=payload)
        resp.raise_for_status()
        body = dict(resp.json()) if resp.content else {}
        snap_id = str(body.get("snapshot_id") or body.get("snapshotID") or f"e2b-snap-{sid}").strip()
        body["snapshot_id"] = snap_id
        self._record_snapshot(
            snapshot_id=snap_id,
            backend_id=self.backend_id,
            source_ref=sid,
            execution_id=execution_id,
            checkpoint_id=checkpoint_id,
            metadata={"template": self.template, "base_url": self.base_url},
        )
        return body

    def fork(
        self,
        snapshot_id: str | None = None,
        *,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> "E2BSandboxDriver":
        sid = self.ensure_started()
        resolved_snap = str(snapshot_id or "").strip()
        if not resolved_snap:
            snap = self.snapshot(execution_id=execution_id, checkpoint_id=checkpoint_id)
            resolved_snap = str(snap.get("snapshot_id") or "").strip()
        resp = self._request(
            "POST",
            f"/sandboxes/{sid}/resume",
            json={"snapshot_id": resolved_snap} if resolved_snap else {},
        )
        resp.raise_for_status()
        body = dict(resp.json()) if resp.content else {}
        child_id = str(body.get("sandboxID") or body.get("sandbox_id") or body.get("id") or "").strip()
        if not child_id:
            raise RuntimeError("E2B resume/fork response missing child sandboxID")
        child = E2BSandboxDriver(
            self.base_url,
            api_key=self.api_key,
            template=self.template,
            sandbox_id=child_id,
            timeout_s=self.timeout_s,
            allow_private=self.allow_private,
            allowed_domains=self.allowed_domains,
            transport=self._transport,
        )
        child.forked_from_snapshot = resolved_snap or sid
        self._record_snapshot(
            snapshot_id=f"e2b-fork-{child_id}",
            backend_id=self.backend_id,
            source_ref=sid,
            parent_snapshot_id=resolved_snap or None,
            execution_id=execution_id,
            checkpoint_id=checkpoint_id,
            metadata={"forked": True, "child_sandbox_id": child_id},
        )
        return child

    def close(self) -> None:
        if not self.sandbox_id:
            return
        sid = self.sandbox_id
        try:
            resp = self._request("DELETE", f"/sandboxes/{sid}")
            if resp.status_code < 400 or resp.status_code == 404:
                self.sandbox_id = None
        except Exception:
            _log.debug("E2B sandbox delete failed for %s", sid, exc_info=True)


class FirecrackerMicroVMDriver(_HttpCloudSandboxDriver):
    """Firecracker MicroVM agent control-plane driver with VM snapshot/load forking."""

    backend_id = "firecracker"

    def __init__(
        self,
        control_url: str,
        *,
        api_key: str | None = None,
        vm_id: str | None = None,
        vcpu_count: int = 2,
        mem_size_mib: int = 512,
        kernel_image: str = "vmlinux",
        rootfs_image: str = "rootfs.ext4",
        network_enabled: bool = False,
        allowed_domains: dict[str, str] | None = None,
        timeout_s: float = 30.0,
        allow_private: bool = False,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        super().__init__(
            control_url,
            api_key=api_key,
            timeout_s=timeout_s,
            allow_private=allow_private,
            allowed_domains=allowed_domains,
            transport=transport,
            machine_id="firecracker",
        )
        self.vm_id = str(vm_id).strip() if vm_id else None
        self.vcpu_count = max(1, int(vcpu_count))
        self.mem_size_mib = max(128, int(mem_size_mib))
        self.kernel_image = str(kernel_image or "vmlinux")
        self.rootfs_image = str(rootfs_image or "rootfs.ext4")
        self.network_enabled = bool(network_enabled)

    def ensure_started(self) -> str:
        if self.vm_id:
            return self.vm_id
        payload: dict[str, Any] = {
            "vcpu_count": self.vcpu_count,
            "mem_size_mib": self.mem_size_mib,
            "kernel_image_path": self.kernel_image,
            "rootfs_path": self.rootfs_image,
            "network_enabled": self.network_enabled,
        }
        if self.allowed_domains is not None:
            payload["allowed_domains"] = self.allowed_domains
        resp = self._request("POST", "/vm/boot", json=payload)
        resp.raise_for_status()
        data = dict(resp.json()) if resp.content else {}
        vid = str(data.get("vm_id") or data.get("id") or "").strip()
        if not vid:
            raise RuntimeError("Firecracker boot response missing vm_id")
        self.vm_id = vid
        return vid

    def run(self, command: str, timeout: float = 30.0, cwd: str | None = None) -> RunResult:
        eff_timeout = max(0.5, float(timeout or self.timeout_s))
        with running_on(self.machine_id):
            try:
                vid = self.ensure_started()
                payload: dict[str, Any] = {"command": command, "timeout_s": eff_timeout}
                if cwd:
                    payload["cwd"] = cwd
                resp = self._request(
                    "POST",
                    f"/vm/{vid}/exec",
                    json=payload,
                    timeout_s=eff_timeout + 5.0,
                )
                if resp.status_code >= 400:
                    return RunResult(
                        exit_code=1,
                        stdout="",
                        stderr=f"Firecracker HTTP {resp.status_code}: {resp.text[:300]}",
                    )
                body = resp.json() if resp.content else {}
                return RunResult(
                    exit_code=int(body.get("exit_code", 0)),
                    stdout=str(body.get("stdout") or ""),
                    stderr=str(body.get("stderr") or ""),
                    timed_out=bool(body.get("timed_out", False)),
                )
            except (httpx.TimeoutException, httpcore.TimeoutException):
                return RunResult(exit_code=-1, stdout="", stderr="Firecracker exec timed out", timed_out=True)
            except Exception as exc:
                _log.debug("Firecracker exec failed", exc_info=True)
                return RunResult(exit_code=1, stdout="", stderr=f"{type(exc).__name__}: {exc}")

    def snapshot(
        self,
        label: str | None = None,
        *,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> dict[str, Any]:
        vid = self.ensure_started()
        payload: dict[str, Any] = {}
        if label:
            payload["label"] = label
        resp = self._request("POST", f"/vm/{vid}/snapshot/create", json=payload)
        resp.raise_for_status()
        body = dict(resp.json()) if resp.content else {}
        snap_id = str(body.get("snapshot_id") or body.get("id") or f"fc-snap-{vid}").strip()
        body["snapshot_id"] = snap_id
        self._record_snapshot(
            snapshot_id=snap_id,
            backend_id=self.backend_id,
            source_ref=vid,
            execution_id=execution_id,
            checkpoint_id=checkpoint_id,
            metadata={"vcpu_count": self.vcpu_count, "mem_size_mib": self.mem_size_mib},
        )
        return body

    def fork(
        self,
        snapshot_id: str | None = None,
        *,
        execution_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> "FirecrackerMicroVMDriver":
        vid = self.ensure_started()
        resolved_snap = str(snapshot_id or "").strip()
        if not resolved_snap:
            snap = self.snapshot(execution_id=execution_id, checkpoint_id=checkpoint_id)
            resolved_snap = str(snap.get("snapshot_id") or "").strip()
        resp = self._request(
            "POST",
            "/vm/snapshot/load",
            json={"snapshot_id": resolved_snap, "source_vm_id": vid},
        )
        resp.raise_for_status()
        body = dict(resp.json()) if resp.content else {}
        child_vid = str(body.get("vm_id") or body.get("id") or "").strip()
        if not child_vid:
            raise RuntimeError("Firecracker snapshot load response missing child vm_id")
        child = FirecrackerMicroVMDriver(
            self.base_url,
            api_key=self.api_key,
            vm_id=child_vid,
            vcpu_count=self.vcpu_count,
            mem_size_mib=self.mem_size_mib,
            kernel_image=self.kernel_image,
            rootfs_image=self.rootfs_image,
            network_enabled=self.network_enabled,
            allowed_domains=self.allowed_domains,
            timeout_s=self.timeout_s,
            allow_private=self.allow_private,
            transport=self._transport,
        )
        child.forked_from_snapshot = resolved_snap
        self._record_snapshot(
            snapshot_id=f"fc-fork-{child_vid}",
            backend_id=self.backend_id,
            source_ref=vid,
            parent_snapshot_id=resolved_snap or None,
            execution_id=execution_id,
            checkpoint_id=checkpoint_id,
            metadata={"forked": True, "child_vm_id": child_vid},
        )
        return child

    def close(self) -> None:
        if not self.vm_id:
            return
        vid = self.vm_id
        try:
            resp = self._request("POST", f"/vm/{vid}/stop", json={})
            if resp.status_code < 400 or resp.status_code == 404:
                self.vm_id = None
        except Exception:
            _log.debug("Firecracker VM stop failed for %s", vid, exc_info=True)

    def hibernate_vm(self, *, checkpoint_id: str | None = None) -> dict[str, Any]:
        """Pause Firecracker VM and capture memory + microVM state via ``PUT /vm/snapshot``."""
        import base64

        vid = self.ensure_started()
        ckpt = str(checkpoint_id or f"fc-mem-{vid}").strip()
        self._request("PATCH", f"/vm/{vid}", json={"state": "Paused"})
        resp = self._request(
            "PUT",
            "/vm/snapshot",
            json={
                "vm_id": vid,
                "snapshot_type": "Full",
                "snapshot_path": f"/snapshots/{ckpt}.vmstate",
                "mem_file_path": f"/snapshots/{ckpt}.mem",
            },
        )
        resp.raise_for_status()
        body = dict(resp.json()) if resp.content else {}
        mem_b64 = body.pop("mem_bytes_b64", None)
        mem_bytes = base64.b64decode(mem_b64) if isinstance(mem_b64, str) and mem_b64 else b""
        return {
            "vm_id": vid,
            "checkpoint_id": ckpt,
            "snapshot_path": body.get("snapshot_path") or f"/snapshots/{ckpt}.vmstate",
            "mem_file_path": body.get("mem_file_path") or f"/snapshots/{ckpt}.mem",
            "mem_bytes": mem_bytes,
        }

    def resume_vm(self, snapshot_meta: dict[str, Any], *, mem_bytes: bytes = b"") -> str:
        """Restore Firecracker VM memory & state via ``PUT /snapshot/load`` + ``PATCH /vm``."""
        import base64

        payload: dict[str, Any] = {
            "snapshot_path": snapshot_meta.get("snapshot_path") or "/snapshots/default.vmstate",
            "mem_file_path": snapshot_meta.get("mem_file_path") or "/snapshots/default.mem",
            "enable_diff_snapshots": True,
            "resume_vm": True,
        }
        if mem_bytes:
            payload["mem_bytes_b64"] = base64.b64encode(mem_bytes).decode("ascii")
        resp = self._request("PUT", "/snapshot/load", json=payload)
        resp.raise_for_status()
        body = dict(resp.json()) if resp.content else {}
        vid = str(body.get("vm_id") or snapshot_meta.get("vm_id") or self.vm_id or "fc-resumed").strip()
        self.vm_id = vid
        self._request("PATCH", f"/vm/{vid}", json={"state": "Resumed"})
        return vid


__all__ = [
    "E2BSandboxDriver",
    "FirecrackerMicroVMDriver",
]
