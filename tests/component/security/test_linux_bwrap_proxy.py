"""Component tests for Linux bwrap UDS DomainProxy and loopback TCP->UDS bridge.

Every test runs on both macOS and Linux using real Unix Domain Sockets, real
loopback TCP sockets, and real bridge subprocesses (no ``bwrap`` binary needed).
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import signal
import stat
import subprocess
import sys
import time

import pytest

from openprogram.host import sandbox
from openprogram.host.sandbox import (
    SANDBOX_PROXY_SOCKET_MOUNT,
    SandboxPolicy,
    SandboxUnavailable,
    _bwrap_args,
    _sandbox_python_executable,
)
from openprogram.host.sandbox.network_policy import parse_domains
from openprogram.host.sandbox.network_runner import (
    DomainProxy,
    LoopbackUdsBridge,
    SANDBOX_PROXY_TOKEN_ENV,
    SANDBOX_UDS_BRIDGE_SCRIPT,
    linux_proxy_bridge_argv,
    run as run_network_runner,
)


def _open_fd_count() -> int:
    for fd_dir in ("/dev/fd", "/proc/self/fd"):
        if os.path.isdir(fd_dir):
            return len(os.listdir(fd_dir))
    return -1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX Unix Domain Sockets required")
def test_domain_proxy_start_unix_permissions_and_cleanup():
    async def _scenario() -> None:
        proxy = DomainProxy(parse_domains({"example.com": "allow"}), "tok-perm")
        sock_path = await proxy.start_unix()
        sock_dir = os.path.dirname(sock_path)
        try:
            assert os.path.exists(sock_path)
            assert stat.S_ISSOCK(os.stat(sock_path).st_mode)
            assert stat.S_IMODE(os.stat(sock_path).st_mode) == 0o600
            assert stat.S_IMODE(os.stat(sock_dir).st_mode) == 0o700
        finally:
            await proxy.close()
        assert not os.path.exists(sock_path)
        assert not os.path.exists(sock_dir)
        # Idempotent close after cleanup must not raise.
        await proxy.close()

    asyncio.run(_scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX Unix Domain Sockets required")
def test_domain_proxy_start_unix_cleans_up_on_bind_failure(monkeypatch):
    async def _scenario() -> None:
        created_dirs: list[str] = []
        orig_create = __import__(
            "openprogram.host.sandbox.network_runner", fromlist=["_create_unix_socket_dir"]
        )._create_unix_socket_dir

        def _tracked_create():
            d, p = orig_create()
            created_dirs.append(d)
            return d, p

        async def _boom(*_a, **_kw):
            raise OSError("bind failed")

        monkeypatch.setattr("openprogram.host.sandbox.network_runner._create_unix_socket_dir", _tracked_create)
        monkeypatch.setattr(asyncio, "start_unix_server", _boom)
        proxy = DomainProxy(parse_domains({"example.com": "allow"}), "tok-fail")
        with pytest.raises(OSError, match="bind failed"):
            await proxy.start_unix()
        assert len(created_dirs) == 1
        assert not os.path.exists(created_dirs[0])

    asyncio.run(_scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX Unix Domain Sockets required")
def test_uds_loopback_bridge_forwards_http_and_connect_and_enforces_domain_policy():
    async def _scenario() -> None:
        origin_requests: list[bytes] = []

        async def _origin_http(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            head = await reader.readuntil(b"\r\n\r\n")
            body = await reader.readexactly(5)
            origin_requests.append(head + body)
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 7\r\nConnection: close\r\n\r\nuds-ok!")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        async def _origin_tunnel(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            payload = await reader.readexactly(9)
            writer.write(b"ECHO:" + payload)
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        http_srv = await asyncio.start_server(_origin_http, "127.0.0.1", 0)
        tunnel_srv = await asyncio.start_server(_origin_tunnel, "127.0.0.1", 0)
        http_port = http_srv.sockets[0].getsockname()[1]
        tunnel_port = tunnel_srv.sockets[0].getsockname()[1]

        rules = parse_domains({
            "*.example.com": "allow",
            "example.com": "allow",
            "blocked.example.com": "deny",
        })
        proxy = DomainProxy(rules, "bridge-secret")
        connect_targets: list[tuple[str, int]] = []

        async def _fake_connect(host: str, port: int):
            connect_targets.append((host, port))
            target_port = tunnel_port if port == 443 else http_port
            return await asyncio.open_connection("127.0.0.1", target_port)

        proxy.connect = _fake_connect
        sock_path = await proxy.start_unix()
        bridge = LoopbackUdsBridge(sock_path)
        bridge_port = await bridge.start()
        auth_hdr = "Basic " + base64.b64encode(b"openprogram:bridge-secret").decode("ascii")

        async def _send(raw: bytes) -> bytes:
            r, w = await asyncio.open_connection("127.0.0.1", bridge_port)
            try:
                w.write(raw)
                await w.drain()
                return await asyncio.wait_for(r.read(), timeout=10.0)
            finally:
                w.close()
                await w.wait_closed()

        try:
            # 1. Allowed HTTP POST forwards cleanly and strips Proxy-Authorization.
            resp_ok = await _send(
                f"POST http://api.example.com/v1 HTTP/1.1\r\n"
                f"Host: api.example.com\r\n"
                f"Proxy-Authorization: {auth_hdr}\r\n"
                f"Content-Length: 5\r\n\r\nhello".encode("iso-8859-1")
            )
            assert resp_ok.startswith(b"HTTP/1.1 200 OK")
            assert resp_ok.endswith(b"uds-ok!")
            assert len(origin_requests) == 1
            assert b"proxy-authorization" not in origin_requests[0].lower()
            assert origin_requests[0].endswith(b"hello")

            # 2. Allowed HTTPS CONNECT establishes bidirectional tunnel through bridge -> UDS -> origin.
            cr, cw = await asyncio.open_connection("127.0.0.1", bridge_port)
            try:
                cw.write(
                    f"CONNECT example.com:443 HTTP/1.1\r\n"
                    f"Host: example.com:443\r\n"
                    f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("iso-8859-1")
                )
                await cw.drain()
                established = await asyncio.wait_for(cr.readuntil(b"\r\n\r\n"), timeout=10.0)
                assert established.startswith(b"HTTP/1.1 200")
                cw.write(b"ping-data")
                await cw.drain()
                echoed = await asyncio.wait_for(cr.read(), timeout=10.0)
                assert echoed == b"ECHO:ping-data"
            finally:
                cw.close()
                await cw.wait_closed()

            before_denied = list(connect_targets)

            # 3. Explicitly denied domain -> 403 without connecting upstream.
            r_deny = await _send(
                f"GET http://blocked.example.com/ HTTP/1.1\r\n"
                f"Host: blocked.example.com\r\n"
                f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("iso-8859-1")
            )
            assert r_deny.startswith(b"HTTP/1.1 403")

            # 4. Unlisted domain -> 403 without connecting upstream.
            r_unlisted = await _send(
                f"GET http://evil.invalid/ HTTP/1.1\r\n"
                f"Host: evil.invalid\r\n"
                f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("iso-8859-1")
            )
            assert r_unlisted.startswith(b"HTTP/1.1 403")

            # 5. Missing Proxy-Authorization -> 407 without connecting upstream.
            r_unauth = await _send(
                b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n"
            )
            assert r_unauth.startswith(b"HTTP/1.1 407")

            # 6. Disallowed port -> 403 without connecting upstream.
            r_port = await _send(
                f"CONNECT example.com:22 HTTP/1.1\r\n"
                f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("iso-8859-1")
            )
            assert r_port.startswith(b"HTTP/1.1 403")

            # 7. Cloud metadata / loopback IP -> 403 without connecting upstream.
            r_meta = await _send(
                f"CONNECT 169.254.169.254:443 HTTP/1.1\r\n"
                f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("iso-8859-1")
            )
            assert r_meta.startswith(b"HTTP/1.1 403")

            assert connect_targets == before_denied
        finally:
            await bridge.close()
            await proxy.close()
            http_srv.close()
            tunnel_srv.close()
            await http_srv.wait_closed()
            await tunnel_srv.wait_closed()

        assert not bridge.tasks
        assert not proxy.tasks
        assert not os.path.exists(sock_path)

    asyncio.run(_scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX Unix Domain Sockets required")
def test_uds_bridge_and_proxy_have_zero_fd_leaks():
    async def _one_cycle() -> None:
        proxy = DomainProxy(parse_domains({"allowed.example": "allow"}), "fd-tok")
        sock_path = await proxy.start_unix()
        bridge = LoopbackUdsBridge(sock_path)
        port = await bridge.start()
        try:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            w.write(b"GET http://denied.example/ HTTP/1.1\r\nHost: denied.example\r\n\r\n")
            await w.drain()
            resp = await asyncio.wait_for(r.read(), timeout=5.0)
            assert resp.startswith(b"HTTP/1.1 407")
            w.close()
            await w.wait_closed()
        finally:
            await bridge.close()
            await proxy.close()
            assert not os.path.exists(sock_path)

    # Warm up once (event loop / thread pool FDs), then verify repeated cycles don't leak.
    asyncio.run(_one_cycle())
    before = _open_fd_count()
    for _ in range(5):
        asyncio.run(_one_cycle())
    after = _open_fd_count()
    if before >= 0 and after >= 0:
        assert after <= before


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX Unix Domain Sockets required")
def test_sandbox_uds_bridge_script_subprocess_end_to_end():
    """Run the exact isolated stdlib bridge script in a real subprocess against a real UDS DomainProxy."""
    async def _scenario() -> None:
        async def _origin(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\nConnection: close\r\n\r\nfrom-proxy")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        origin_srv = await asyncio.start_server(_origin, "127.0.0.1", 0)
        origin_port = origin_srv.sockets[0].getsockname()[1]

        rules = parse_domains({"allowed.example": "allow", "blocked.example": "deny"})
        token = "e2e-bridge-token-xyz"
        proxy = DomainProxy(rules, token)

        async def _fake_connect(host: str, port: int):
            assert host == "allowed.example" and port == 80
            return await asyncio.open_connection("127.0.0.1", origin_port)

        proxy.connect = _fake_connect
        sock_path = await proxy.start_unix()

        child_code = (
            "import json, os, sys, urllib.error, urllib.request\n"
            "stdin_payload = sys.stdin.read()\n"
            "assert 'OPENPROGRAM_SANDBOX_PROXY_TOKEN' not in os.environ\n"
            "assert os.environ['HTTP_PROXY'] == os.environ['HTTPS_PROXY'] == os.environ['ALL_PROXY']\n"
            "assert os.environ['NO_PROXY'] == '' and os.environ['no_proxy'] == ''\n"
            "with urllib.request.urlopen('http://allowed.example/ok', timeout=5) as r:\n"
            "    ok_status, ok_body = r.status, r.read().decode('utf-8')\n"
            "try:\n"
            "    urllib.request.urlopen('http://blocked.example/no', timeout=5)\n"
            "    blocked_status = 200\n"
            "except urllib.error.HTTPError as e:\n"
            "    blocked_status = e.code\n"
            "sys.stdout.write(json.dumps({'stdin': stdin_payload, 'ok': [ok_status, ok_body], 'blocked': blocked_status}))\n"
            "sys.exit(42)\n"
        )
        argv = linux_proxy_bridge_argv(sock_path, [sys.executable, "-c", child_code])
        assert token not in " ".join(argv)
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), SANDBOX_PROXY_TOKEN_ENV: token}

        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(b"mcp-stdio-frame"),
                timeout=15.0,
            )
            assert proc.returncode == 42, stderr_b.decode("utf-8", errors="replace")
            # Stdout must contain ONLY child output (zero bridge noise for MCP stdio servers).
            parsed = json.loads(stdout_b.decode("utf-8"))
            assert parsed == {
                "stdin": "mcp-stdio-frame",
                "ok": [200, "from-proxy"],
                "blocked": 403,
            }
        finally:
            await proxy.close()
            origin_srv.close()
            await origin_srv.wait_closed()
        assert not os.path.exists(sock_path)

    asyncio.run(_scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals required")
def test_sandbox_uds_bridge_script_sigterm_terminates_child_cleanly(tmp_path):
    """Sending SIGTERM to the bridge terminates its child cleanly with no leftover process."""
    async def _scenario() -> None:
        proxy = DomainProxy(parse_domains({"allowed.example": "allow"}), "sig-tok")
        sock_path = await proxy.start_unix()
        pid_file = tmp_path / "child.pid"
        ready_script = (
            f"import os, time; open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(os.getpid())); "
            "print('ready', flush=True); time.sleep(30)"
        )
        argv = linux_proxy_bridge_argv(sock_path, [sys.executable, "-c", ready_script])
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), SANDBOX_PROXY_TOKEN_ENV: "sig-tok"}
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            assert proc.stdout is not None
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=10.0)
            assert line.strip() == b"ready"
            child_pid = int(pid_file.read_text(encoding="utf-8").strip())

            proc.send_signal(signal.SIGTERM)
            rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
            assert rc == 128 + signal.SIGTERM

            # Verify child process is actually gone (no orphan/zombie).
            deadline = time.monotonic() + 2.0
            child_alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    child_alive = False
                    break
                await asyncio.sleep(0.05)
            assert not child_alive
        finally:
            await proxy.close()

    asyncio.run(_scenario())


def test_bwrap_args_mounts_uds_socket_and_unshares_network(tmp_path):
    sock_path = str(tmp_path / "p.sock")
    policy = SandboxPolicy(
        network=True,
        network_domains=parse_domains({"api.github.com": "allow", "evil.example": "deny"}),
        deny_read=(),
        deny_write=(),
    )
    # Fail closed if called with network_domains and no proxy_socket.
    with pytest.raises(SandboxUnavailable, match="managed proxy"):
        _bwrap_args("curl https://api.github.com", str(tmp_path), policy)

    args = _bwrap_args(
        "curl https://api.github.com",
        str(tmp_path),
        policy,
        proxy_socket=sock_path,
    )
    real_sock = os.path.realpath(sock_path)
    assert args[0] == "bwrap"
    assert "--unshare-net" in args
    assert "--unshare-pid" in args
    assert "--new-session" in args
    assert "--die-with-parent" in args
    assert "--cap-drop" in args

    sep = args.index("--")
    bwrap_flags = args[:sep]
    child_argv = args[sep + 1:]

    # UDS bind-mount is present after --tmpfs /tmp and before --, mounted at fixed private tmp path.
    tmpfs_idx = bwrap_flags.index("--tmpfs")
    bind_positions = [
        i for i in range(len(bwrap_flags) - 2)
        if bwrap_flags[i : i + 3] == ["--bind", real_sock, SANDBOX_PROXY_SOCKET_MOUNT]
    ]
    assert bind_positions and bind_positions[0] > tmpfs_idx

    # Child command launches isolated stdlib Python bridge with fixed sandbox path (no host TMPDIR leak).
    assert child_argv[1:3] == ["-I", "-c"]
    assert child_argv[3] == SANDBOX_UDS_BRIDGE_SCRIPT
    assert child_argv[4:6] == [SANDBOX_PROXY_SOCKET_MOUNT, "--"]
    assert child_argv[6:] == ["/bin/bash", "-c", "curl https://api.github.com"]


def test_bwrap_args_proxy_socket_under_deny_read_mounts_at_fixed_tmp_path(tmp_path):
    denied_dir = tmp_path / "denied-tmp"
    denied_dir.mkdir()
    sock_path = str(denied_dir / "p.sock")
    policy = SandboxPolicy(
        network=True,
        network_domains=parse_domains({"api.github.com": "allow"}),
        deny_read=(str(denied_dir) + "/**",),
        deny_write=(),
    )
    args = _bwrap_args("curl https://api.github.com", str(tmp_path), policy, proxy_socket=sock_path)
    real_sock = os.path.realpath(sock_path)
    sep = args.index("--")
    bwrap_flags = args[:sep]
    child_argv = args[sep + 1:]

    assert any(
        bwrap_flags[i : i + 3] == ["--bind", real_sock, SANDBOX_PROXY_SOCKET_MOUNT]
        for i in range(len(bwrap_flags) - 2)
    )
    assert child_argv[4] == SANDBOX_PROXY_SOCKET_MOUNT
    assert all(str(denied_dir) not in part for part in child_argv)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlinks required")
def test_sandbox_python_executable_skips_denied_symlink_and_uses_allowed_target(tmp_path, monkeypatch):
    denied_dir = tmp_path / "denied-venv" / "bin"
    denied_dir.mkdir(parents=True)
    allowed_dir = tmp_path / "allowed-py" / "bin"
    allowed_dir.mkdir(parents=True)
    real_target = allowed_dir / "python3"
    real_target.write_text("#!/bin/sh\n", encoding="utf-8")
    denied_link = denied_dir / "python"
    os.symlink(real_target, denied_link)

    monkeypatch.setattr(sys, "executable", str(denied_link))
    policy = SandboxPolicy(
        deny_read=(str(tmp_path / "denied-venv") + "/**",),
        deny_write=(),
    )
    chosen = _sandbox_python_executable(policy)
    assert chosen == os.path.realpath(str(real_target))
    assert not sandbox.read_is_denied(chosen, policy)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX Unix Domain Sockets required")
def test_uds_bridge_half_open_clients_after_403_do_not_leak_tasks_or_block_requests():
    async def _scenario() -> None:
        rules = parse_domains({"allowed.example": "allow", "blocked.example": "deny"})
        proxy = DomainProxy(rules, "half-open-tok")
        sock_path = await proxy.start_unix()
        bridge = LoopbackUdsBridge(sock_path, max_connections=4, half_close_grace_s=0.1)
        port = await bridge.start()
        auth_hdr = "Basic " + base64.b64encode(b"openprogram:half-open-tok").decode("ascii")
        held_writers: list[asyncio.StreamWriter] = []
        try:
            # 4 clients get 403 and deliberately keep their TCP write side open.
            for _ in range(4):
                r, w = await asyncio.open_connection("127.0.0.1", port)
                held_writers.append(w)
                w.write(
                    f"GET http://blocked.example/ HTTP/1.1\r\n"
                    f"Host: blocked.example\r\n"
                    f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("iso-8859-1")
                )
                await w.drain()
                resp = await asyncio.wait_for(r.read(), timeout=5.0)
                assert resp.startswith(b"HTTP/1.1 403")

            # Wait past the short grace window; bridge must reclaim all 4 slots.
            deadline = time.monotonic() + 2.0
            while bridge.tasks and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert not bridge.tasks

            # A 5th request must succeed cleanly (no ConnectionResetError from wedged max_connections).
            r5, w5 = await asyncio.open_connection("127.0.0.1", port)
            try:
                w5.write(
                    f"GET http://blocked.example/ HTTP/1.1\r\n"
                    f"Host: blocked.example\r\n"
                    f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("iso-8859-1")
                )
                await w5.drain()
                resp5 = await asyncio.wait_for(r5.read(), timeout=5.0)
                assert resp5.startswith(b"HTTP/1.1 403")
            finally:
                w5.close()
                await w5.wait_closed()
        finally:
            for w in held_writers:
                w.close()
            for w in held_writers:
                try:
                    await w.wait_closed()
                except OSError:
                    pass
            await bridge.close()
            await proxy.close()
        assert not bridge.tasks
        assert not proxy.tasks

    asyncio.run(_scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX Unix Domain Sockets required")
def test_uds_bridge_half_closed_connect_download_completes_beyond_grace_window():
    """Client half-close (SHUT_WR) on a CONNECT tunnel must let server finish streaming response."""
    async def _scenario() -> None:
        async def _slow_origin(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            req = await reader.read()
            assert req == b"GET-SLOW"
            # Exceed half_close_grace_s (0.1s) before responding to verify u2c is not cancelled.
            await asyncio.sleep(0.25)
            writer.write(b"COMPLETE-SLOW-RESPONSE")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        origin_srv = await asyncio.start_server(_slow_origin, "127.0.0.1", 0)
        origin_port = origin_srv.sockets[0].getsockname()[1]

        proxy = DomainProxy(parse_domains({"example.com": "allow"}), "half-close-ok")

        async def _fake_connect(host: str, port: int):
            assert host == "example.com" and port == 443
            return await asyncio.open_connection("127.0.0.1", origin_port)

        proxy.connect = _fake_connect
        sock_path = await proxy.start_unix()
        bridge = LoopbackUdsBridge(sock_path, half_close_grace_s=0.1)
        port = await bridge.start()
        auth_hdr = "Basic " + base64.b64encode(b"openprogram:half-close-ok").decode("ascii")
        try:
            r, w = await asyncio.open_connection("127.0.0.1", port)
            try:
                w.write(
                    f"CONNECT example.com:443 HTTP/1.1\r\n"
                    f"Host: example.com:443\r\n"
                    f"Proxy-Authorization: {auth_hdr}\r\n\r\n".encode("iso-8859-1")
                )
                await w.drain()
                established = await asyncio.wait_for(r.readuntil(b"\r\n\r\n"), timeout=5.0)
                assert established.startswith(b"HTTP/1.1 200")
                w.write(b"GET-SLOW")
                await w.drain()
                w.write_eof()
                body = await asyncio.wait_for(r.read(), timeout=5.0)
                assert body == b"COMPLETE-SLOW-RESPONSE"
            finally:
                w.close()
                await w.wait_closed()
        finally:
            await bridge.close()
            await proxy.close()
            origin_srv.close()
            await origin_srv.wait_closed()
        assert not bridge.tasks
        assert not proxy.tasks

    asyncio.run(_scenario())


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX Unix Domain Sockets required")
def test_network_runner_run_on_mocked_linux_uses_bwrap_uds_and_cleans_up(tmp_path, monkeypatch):
    async def _scenario() -> None:
        captured: dict[str, object] = {}

        class _FakeProc:
            returncode: int | None = None

            async def wait(self) -> int:
                # While subprocess is running, UDS socket must exist with 0o600 inside 0o700 dir.
                sock = str(captured["sock"])
                assert os.path.exists(sock)
                assert stat.S_IMODE(os.stat(sock).st_mode) == 0o600
                assert stat.S_IMODE(os.stat(os.path.dirname(sock)).st_mode) == 0o700
                self.returncode = 0
                return 0

            def terminate(self) -> None:
                self.returncode = -15

            def kill(self) -> None:
                self.returncode = -9

        async def _fake_exec(*argv, cwd=None, env=None):
            argv_list = list(argv)
            sep = argv_list.index("--")
            bwrap_flags = argv_list[:sep]
            bridge_argv = argv_list[sep + 1:]
            assert bridge_argv[4] == SANDBOX_PROXY_SOCKET_MOUNT
            bind_idx = next(
                i for i in range(len(bwrap_flags) - 2)
                if bwrap_flags[i] == "--bind" and bwrap_flags[i + 2] == SANDBOX_PROXY_SOCKET_MOUNT
            )
            sock = bwrap_flags[bind_idx + 1]
            captured["argv"] = argv_list
            captured["cwd"] = cwd
            captured["env"] = dict(env or {})
            captured["sock"] = sock
            return _FakeProc()

        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(sandbox, "bubblewrap_unavailable_reason", lambda: None)
        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

        policy = SandboxPolicy(
            network=True,
            network_domains=parse_domains({"api.github.com": "allow"}),
            deny_read=(),
            deny_write=(),
        )
        payload = {
            "command": "echo hi",
            "cwd": str(tmp_path),
            "policy": sandbox.policy_to_dict(policy),
            "read_only_roots": [],
        }
        rc = await run_network_runner(payload)
        assert rc == 0
        argv_list = captured["argv"]
        assert isinstance(argv_list, list)
        assert argv_list[0] == "bwrap"
        assert "--unshare-net" in argv_list

        # Token is ONLY in env, NEVER in argv.
        env = captured["env"]
        assert isinstance(env, dict)
        tok = env[SANDBOX_PROXY_TOKEN_ENV]
        assert isinstance(tok, str) and len(tok) >= 20
        assert all(tok not in str(arg) for arg in argv_list)

        # UDS socket and its private directory are removed after run() finishes.
        sock = str(captured["sock"])
        assert not os.path.exists(sock)
        assert not os.path.exists(os.path.dirname(sock))

    asyncio.run(_scenario())


def test_linux_mode_auto_with_network_domains_does_not_degrade_when_bwrap_missing(monkeypatch):
    state = {
        "sandbox": {
            "mode": "auto",
            "network": True,
            "network_domains": {"api.github.com": "allow"},
        }
    }
    monkeypatch.setattr("openprogram.state.user.config.read_config", lambda: state)
    monkeypatch.setattr(sandbox, "_process_policy_override", sandbox._NO_PROCESS_POLICY)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sandbox, "bubblewrap_unavailable_reason", lambda: "bwrap missing")
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: "bwrap missing")

    pol = sandbox.resolve_policy()
    assert pol is not None
    assert pol.network is True
    assert pol.network_domains == (("api.github.com", "allow"),)
    with pytest.raises(SandboxUnavailable, match="bubblewrap"):
        sandbox.wrap_command("echo hi", "/tmp", pol)
