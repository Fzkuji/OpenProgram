from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace

import openprogram.host.backend.docker as docker_mod
from openprogram.host.backend.docker import DockerBackend
from openprogram.host.sandbox.network_runner import DomainProxy


def test_wave14d_docker_proxy_exec_env(monkeypatch) -> None:
    calls: list[tuple[list[str], dict | None]] = []

    def _fake_run(argv, **kwargs):
        cmd = list(argv)
        calls.append((cmd, kwargs.get("env")))
        if cmd[:2] == ["docker", "inspect"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="No such object")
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
        hardened=True,
    )

    class _FakeProxy:
        token = "secret-prox-tok"
        port = 55123

        def start(self) -> str:
            return "http://openprogram:secret-prox-tok@host.docker.internal:55123"

        def stop(self) -> None:
            return None

    try:
        backend._managed_proxy = _FakeProxy()
        backend.egress_proxy_url = None
        res = backend.run("env", timeout=10.0)
        assert res.exit_code == 0

        # 1) The container reaches the proxy on this computer
        run_cmds = [c for c, _ in calls if c[:2] == ["docker", "run"]]
        assert len(run_cmds) == 1
        assert "host.docker.internal:host-gateway" in run_cmds[0]

        # 2) Token/URL scrubbed from stdout
        assert "secret-prox-tok" not in res.stdout

        # 3) Proxy env vars injected dynamically via subprocess env, NOT exposed inline in the exec argv
        exec_calls = [(c, env) for c, env in calls if c[:2] == ["docker", "exec"]]
        assert len(exec_calls) == 1
        exec_argv, exec_env = exec_calls[0]
        assert "-e" in exec_argv and "HTTP_PROXY" in exec_argv and "HTTPS_PROXY" in exec_argv
        assert not any("secret-prox-tok" in part for part in exec_argv)
        assert exec_env is not None
        assert exec_env["HTTP_PROXY"] == "http://openprogram:secret-prox-tok@host.docker.internal:55123"
        assert exec_env["HTTPS_PROXY"] == "http://openprogram:secret-prox-tok@host.docker.internal:55123"
    finally:
        backend.close()
        docker_mod._ready.clear()
        docker_mod._last_used.clear()


def test_wave14d_domain_proxy_refuses_ports_domains_and_metadata_addresses() -> None:
    async def _exercise_proxy() -> None:
        proxy = DomainProxy(
            domains=(("169.254.169.254", "allow"), ("allowed.example", "allow"), ("blocked.example", "deny")),
            token="tok123",
            allowed_ports=(443, 8443),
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

            # Metadata IP -> 403, even when the policy names it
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
