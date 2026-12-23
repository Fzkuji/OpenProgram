from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import httpx
import pytest

import openprogram.host.backend.docker as docker_mod
import openprogram.host.backend.remote_sandbox as remote_sandbox_mod
from openprogram.host.backend.cloud_sandboxes import E2BSandboxDriver, FirecrackerMicroVMDriver
from openprogram.host.backend.docker import DockerBackend, DockerWarmPool
from openprogram.host.backend.remote_sandbox import RemoteSandboxBackend
from openprogram.host.sandbox.network_policy import EgressPolicyEvaluator
from openprogram.host.sandbox.network_runner import DomainProxy, ManagedEgressProxy
from openprogram.operations.sandbox_manager import SandboxManager, _os_sandbox_runnable


def test_wave14d_sandbox_rehydration_across_restart_and_secret_scrub(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "sandboxes.sqlite"
    root_dir = tmp_path / "sbx"

    # Allow clean in-test construction for remote/firecracker without hitting DNS/network
    dummy_transport = httpx.MockTransport(
        lambda req: httpx.Response(
            200,
            json={"exit_code": 0, "stdout": "rehydrated-ok", "stderr": "", "timed_out": False, "sandbox_id": "rmt-1", "vm_id": "vm-1"},
        )
    )
    monkeypatch.setattr(remote_sandbox_mod, "resolve_all", lambda host, port: ["93.184.216.34"])
    monkeypatch.setenv("OPENPROGRAM_E2B_API_KEY", "e2b-env-secret")
    monkeypatch.setenv("OPENPROGRAM_REMOTE_SANDBOX_API_KEY", "rmt-env-secret")
    monkeypatch.setenv("OPENPROGRAM_FIRECRACKER_API_KEY", "fc-env-secret")

    mgr1 = SandboxManager(db_path=db_path, root_dir=root_dir)
    try:
        dk = mgr1.create_sandbox(
            driver="docker",
            workspace_id="ws-1",
            image="python:3.12-slim",
            network_enabled=True,
            allowed_domains={"pypi.org": "allow"},
            allowed_ports=(443, 8443),
            driver_options={
                "internal_network": "op-strict-net",
                "strict_egress": True,
                "use_warm_pool": True,
                "read_only": True,
                "tmpfs_mb": 64,
                "api_key": "must-never-persist",
            },
        )
        assert dk["backend_ref"] == f"op-{dk['sandbox_id']}"

        rmt = mgr1.create_sandbox(
            driver="remote",
            workspace_id="ws-1",
            driver_options={
                "base_url": "https://sandbox.example.test",
                "sandbox_id": "rmt-persistent-9",
                "api_key": "must-never-persist-remote",
                "allow_private": True,
                "transport": dummy_transport,
            },
        )
        assert rmt["backend_ref"] == "rmt-persistent-9"

        e2b = mgr1.create_sandbox(
            driver="e2b",
            workspace_id="ws-1",
            driver_options={
                "base_url": "https://api.e2b.test",
                "sandbox_id": "e2b-persistent-7",
                "api_key": "must-never-persist-e2b",
                "allow_private": True,
                "transport": dummy_transport,
            },
        )
        assert e2b["backend_ref"] == "e2b-persistent-7"

        fc = mgr1.create_sandbox(
            driver="firecracker",
            workspace_id="ws-1",
            driver_options={
                "control_url": "https://fc.example.test",
                "vm_id": "fc-persistent-3",
                "api_key": "must-never-persist-fc",
                "allow_private": True,
                "transport": dummy_transport,
            },
        )
        assert fc["backend_ref"] == "fc-persistent-3"
    finally:
        mgr1.close()

    # Verify DB never persisted secret keys
    conn = sqlite3.connect(str(db_path))
    try:
        raw_rows = conn.execute("SELECT driver, driver_options_json FROM managed_sandboxes").fetchall()
        assert len(raw_rows) == 4
        for _, opts_json in raw_rows:
            assert "must-never-persist" not in (opts_json or "")
            assert "api_key" not in (opts_json or "")
    finally:
        conn.close()

    # Re-open a brand new SandboxManager instance (simulating control-plane restart)
    mgr2 = SandboxManager(db_path=db_path, root_dir=root_dir)
    try:
        dk_rec = mgr2.get_sandbox(dk["sandbox_id"])
        assert dk_rec is not None
        assert dk_rec["driver_options"]["internal_network"] == "op-strict-net"
        assert dk_rec["driver_options"]["strict_egress"] is True
        dk_drv = mgr2._get_or_rehydrate_driver(dk_rec)
        assert isinstance(dk_drv, DockerBackend)
        assert dk_drv.container == f"op-{dk['sandbox_id']}"
        assert dk_drv.use_warm_pool is True
        assert dk_drv.internal_network == "op-strict-net"
        assert dk_drv.allowed_ports == (443, 8443)

        # Execute command via rehydrated Docker driver without manually populating _drivers
        recorded_cmds: list[tuple[list[str], dict | None]] = []

        def _fake_subprocess_run(cmd, **kwargs):
            recorded_cmds.append((list(cmd), kwargs.get("env")))
            cmd_list = list(cmd)
            if cmd_list[:2] == ["docker", "inspect"]:
                # Pretend container exists and is running with matching mount key label
                return SimpleNamespace(returncode=0, stdout=f"true {dk_drv.mount_key}", stderr="")
            if cmd_list[:2] == ["docker", "exec"]:
                return SimpleNamespace(returncode=0, stdout="rehydrated-docker-ok", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(docker_mod.subprocess, "run", _fake_subprocess_run)
        monkeypatch.setattr(docker_mod, "get_docker_warm_pool", lambda: DockerWarmPool(max_warm=0))
        res_dk = mgr2.exec_command(dk["sandbox_id"], "echo hello", workspace_id="ws-1")
        assert res_dk["stdout"] == "rehydrated-docker-ok"
        assert res_dk["egress_enforcement"] == "docker_internal_proxy"

        # Rehydrate remote, e2b, firecracker drivers with exact backend refs and env API keys
        rmt_rec = mgr2.get_sandbox(rmt["sandbox_id"])
        assert rmt_rec is not None
        rmt_drv = mgr2._get_or_rehydrate_driver(rmt_rec)
        assert isinstance(rmt_drv, RemoteSandboxBackend)
        assert rmt_drv.sandbox_id == "rmt-persistent-9"
        assert rmt_drv.api_key == "rmt-env-secret"

        e2b_rec = mgr2.get_sandbox(e2b["sandbox_id"])
        assert e2b_rec is not None
        e2b_drv = mgr2._get_or_rehydrate_driver(e2b_rec)
        assert isinstance(e2b_drv, E2BSandboxDriver)
        assert e2b_drv.sandbox_id == "e2b-persistent-7"
        assert e2b_drv.api_key == "e2b-env-secret"

        fc_rec = mgr2.get_sandbox(fc["sandbox_id"])
        assert fc_rec is not None
        fc_drv = mgr2._get_or_rehydrate_driver(fc_rec)
        assert isinstance(fc_drv, FirecrackerMicroVMDriver)
        assert fc_drv.vm_id == "fc-persistent-3"
        assert fc_drv.api_key == "fc-env-secret"
    finally:
        mgr2.close()


def test_wave14d_docker_warm_pool_dynamic_proxy_exec_env_and_internal_network(monkeypatch) -> None:
    pool = DockerWarmPool(max_warm=2)
    monkeypatch.setattr(docker_mod, "get_docker_warm_pool", lambda: pool)

    calls: list[tuple[list[str], dict | None]] = []

    def _fake_run(argv, **kwargs):
        cmd = list(argv)
        calls.append((cmd, kwargs.get("env")))
        if cmd[:3] == ["docker", "network", "inspect"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="No such network")
        if cmd[:3] == ["docker", "network", "create"]:
            return SimpleNamespace(returncode=0, stdout="net-id\n", stderr="")
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(returncode=0, stdout="true\n", stderr="")
        if cmd[:2] == ["docker", "exec"]:
            return SimpleNamespace(
                returncode=0,
                stdout="leaked http://openprogram:secret-prox-tok@host.docker.internal:55123\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(docker_mod.subprocess, "run", _fake_run)

    backend = DockerBackend(
        image="ubuntu:24.04",
        container="op-work-1",
        network=True,
        allowed_domains={"pypi.org": "allow"},
        allowed_ports=(443,),
        strict_egress=True,
        use_warm_pool=True,
        hardened=True,
    )
    try:
        # 1) Pre-warm pool creates internal network + 2 warm containers, capped at max_warm=2
        warm_ids = backend.prewarm_pool(count=4, runner=_fake_run)
        assert len(warm_ids) == 2
        assert pool.stats()["warm_count"] == 2
        net_create_cmds = [c for c, _ in calls if c[:3] == ["docker", "network", "create"]]
        assert len(net_create_cmds) == 1
        assert "--internal" in net_create_cmds[0]
        assert "op-egress-internal" in net_create_cmds[0]

        warm_run_cmds = [c for c, _ in calls if c[:2] == ["docker", "run"]]
        assert len(warm_run_cmds) == 2
        for wcmd in warm_run_cmds:
            assert "--network" in wcmd and "op-egress-internal" in wcmd
            assert "host.docker.internal:host-gateway" in wcmd

        # 2) Acquiring with egress proxy active succeeds even though egress_proxy_url is set
        class _FakeProxy:
            token = "secret-prox-tok"
            port = 55123

            def start(self) -> str:
                return "http://openprogram:secret-prox-tok@host.docker.internal:55123"

            def stop(self) -> None:
                return None

        backend._managed_proxy = _FakeProxy()
        backend.egress_proxy_url = None
        res = backend.run("env", timeout=10.0)
        assert res.exit_code == 0
        # Acquired one of the warm containers
        assert backend.container in warm_ids
        assert pool.stats()["warm_count"] == 1
        # Token/URL scrubbed from stdout
        assert "secret-prox-tok" not in res.stdout

        # Proxy env vars injected dynamically via subprocess env, NOT exposed inline in argv!
        exec_calls = [(c, env) for c, env in calls if c[:2] == ["docker", "exec"]]
        assert len(exec_calls) == 1
        exec_argv, exec_env = exec_calls[0]
        assert "-e" in exec_argv and "HTTP_PROXY" in exec_argv and "HTTPS_PROXY" in exec_argv
        assert not any("secret-prox-tok" in part for part in exec_argv)
        assert exec_env is not None
        assert exec_env["HTTP_PROXY"] == "http://openprogram:secret-prox-tok@host.docker.internal:55123"
        assert exec_env["HTTPS_PROXY"] == "http://openprogram:secret-prox-tok@host.docker.internal:55123"

        # Non-warm-pool _hardening_flags enforces internal network directly
        strict_non_pool = DockerBackend(
            image="ubuntu:24.04",
            network=True,
            allowed_domains={"pypi.org": "allow"},
            strict_egress=True,
        )
        assert "--network" in strict_non_pool._hardening_flags()
        assert "op-egress-internal" in strict_non_pool._hardening_flags()
    finally:
        backend.close()
        docker_mod._ready.clear()
        docker_mod._last_used.clear()


def test_wave14d_domain_proxy_evaluator_and_local_cow_inline_egress(tmp_path: Path) -> None:
    # 1. DomainProxy wired with EgressPolicyEvaluator enforces ports, metadata host blocks & audit ring
    evaluator = EgressPolicyEvaluator(
        {"allowed.example": "allow", "blocked.example": "deny"},
        allowed_ports=(443, 8443),
        default_deny=True,
    )

    async def _exercise_proxy() -> None:
        proxy = DomainProxy(
            domains=(("allowed.example", "allow"),),
            token="tok123",
            allowed_ports=(443, 8443),
            evaluator=evaluator,
        )
        port = await proxy.start(host="127.0.0.1", port=0)
        auth_hdr = "Basic " + base64.b64encode(b"openprogram:tok123").decode("ascii")
        try:
            async def _send_req(req_text: str) -> str:
                reader, writer = await asyncio.open_connection("127.0.0.1", port)
                try:
                    writer.write(req_text.encode("iso-8859-1"))
                    await writer.drain()
                    data = await asyncio.wait_for(reader.read(4096), timeout=5.0)
                    return data.decode("iso-8859-1", errors="replace")
                finally:
                    writer.close()
                    await writer.wait_closed()

            # Missing auth -> 407
            r407 = await _send_req("CONNECT blocked.example:443 HTTP/1.1\r\nHost: blocked.example:443\r\n\r\n")
            assert r407.startswith("HTTP/1.1 407")

            # Denied domain -> 403
            r_dom = await _send_req(
                f"CONNECT blocked.example:443 HTTP/1.1\r\nHost: blocked.example:443\r\nProxy-Authorization: {auth_hdr}\r\n\r\n"
            )
            assert r_dom.startswith("HTTP/1.1 403")

            # Metadata IP -> 403
            r_meta = await _send_req(
                f"CONNECT 169.254.169.254:443 HTTP/1.1\r\nHost: 169.254.169.254:443\r\nProxy-Authorization: {auth_hdr}\r\n\r\n"
            )
            assert r_meta.startswith("HTTP/1.1 403")

            # Disallowed port 80 on CONNECT or disallowed HTTP port 8080 -> 403
            r_port = await _send_req(
                f"GET http://allowed.example:8080/test HTTP/1.1\r\nHost: allowed.example:8080\r\nProxy-Authorization: {auth_hdr}\r\n\r\n"
            )
            assert r_port.startswith("HTTP/1.1 403")
        finally:
            await proxy.close()

    asyncio.run(_exercise_proxy())
    stats = evaluator.stats()
    assert stats["denied"] >= 3
    reasons = [e["reason"] for e in evaluator.audit_log()]
    assert "metadata_host_blocked" in reasons

    # 2. local_cow real inline egress confinement on SandboxManager
    mgr = SandboxManager(root_dir=tmp_path / "sbx-root")
    try:
        # network_enabled=False blocks direct socket outbound
        sbx_none = mgr.create_sandbox(
            driver="local_cow",
            workspace_id="ws-e",
            network_enabled=False,
        )
        res_none = mgr.exec_command(
            sbx_none["sandbox_id"],
            f'"{sys.executable}" -c "import socket; s=socket.socket(); s.settimeout(0.5); s.connect((\'1.1.1.1\', 443))"',
            workspace_id="ws-e",
        )
        if _os_sandbox_runnable():
            assert res_none["egress_enforcement"] == "os_network_none"
            assert res_none["exit_code"] != 0

        # allowed_domains starts inline ManagedEgressProxy + scrubs token from stdout + cleans up proxy thread
        sbx_dom = mgr.create_sandbox(
            driver="local_cow",
            workspace_id="ws-e",
            network_enabled=True,
            allowed_domains={"api.github.com": "allow"},
        )
        res_dom = mgr.exec_command(
            sbx_dom["sandbox_id"],
            # Windows keeps one of the two spellings, the one set last.
            'printf "%s" "$http_proxy"',
            workspace_id="ws-e",
        )
        assert res_dom["exit_code"] == 0
        expected_mode = "seatbelt_proxy" if (sys.platform == "darwin" and _os_sandbox_runnable()) else "managed_proxy"
        assert res_dom["egress_enforcement"] == expected_mode
        assert "[REDACTED]" in res_dom["stdout"]
        proxy = mgr._proxies.get(sbx_dom["sandbox_id"])
        assert isinstance(proxy, ManagedEgressProxy) and proxy.running
        assert mgr.delete_sandbox(sbx_dom["sandbox_id"], workspace_id="ws-e") is True
        assert not proxy.running
    finally:
        mgr.close()
