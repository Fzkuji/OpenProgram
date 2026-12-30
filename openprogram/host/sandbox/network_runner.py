"""Per-command authenticated HTTP proxy with OS proxy-only child sandboxes.

macOS confines the child with Seatbelt to localhost TCP ``DomainProxy``.
Linux confines the child with ``bwrap --unshare-net``, bind-mounting a private
host Unix Domain Socket served by ``DomainProxy`` and running a stdlib Python
loopback TCP-to-UDS forwarder inside the sandbox.

No TLS interception: CONNECT authorizes a destination, not HTTPS request content.
"""
from __future__ import annotations

import asyncio
import base64
import logging
from contextlib import suppress
from dataclasses import replace
import hmac
import json
import os
import secrets
import shutil
import signal
import socket
import ssl
import sys
import tempfile
import threading
from typing import Any, Sequence
from urllib.parse import urlsplit

from .network_policy import canonical_host, permits, public_addresses

_log = logging.getLogger(__name__)
_CRED_MAX_BODY_BYTES = 8 * 1024 * 1024

#: Environment variable carrying the per-run proxy token into the Linux bwrap
#: loopback bridge. The bridge pops it before spawning the target command so it
#: never appears in host ``argv`` (``ps``) or remains as an extra env var.
SANDBOX_PROXY_TOKEN_ENV = "OPENPROGRAM_SANDBOX_PROXY_TOKEN"

#: Proxy environment variables configured for sandboxed commands.
PROXY_ENV_KEYS = (
    "http_proxy",
    "HTTP_PROXY",
    "https_proxy",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
    "ws_proxy",
    "WS_PROXY",
    "wss_proxy",
    "WSS_PROXY",
    "no_proxy",
    "NO_PROXY",
)


def proxy_env_vars(proxy_url: str) -> dict[str, str]:
    """Return canonical HTTP/HTTPS/WS proxy environment variables for ``proxy_url``."""
    return {
        "http_proxy": proxy_url,
        "HTTP_PROXY": proxy_url,
        "https_proxy": proxy_url,
        "HTTPS_PROXY": proxy_url,
        "all_proxy": proxy_url,
        "ALL_PROXY": proxy_url,
        "ws_proxy": proxy_url,
        "WS_PROXY": proxy_url,
        "wss_proxy": proxy_url,
        "WSS_PROXY": proxy_url,
        "no_proxy": "",
        "NO_PROXY": "",
    }


def _create_unix_socket_dir() -> tuple[str, str]:
    """Create a private mode-0700 temp directory for a host DomainProxy UDS."""
    sock_dir = os.path.realpath(tempfile.mkdtemp(prefix="op-np-"))
    if os.name == "posix":
        os.chmod(sock_dir, 0o700)
    sock_path = os.path.join(sock_dir, "p.sock")
    if len(sock_path.encode("utf-8")) >= 100 and os.path.isdir("/tmp"):
        from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE

        shutil.rmtree(sock_dir, ignore_errors=True)
        for _ in range(16):
            candidate = os.path.join(os.path.realpath("/tmp"), f"op-np-{secrets.token_hex(6)}")
            try:
                os.mkdir(candidate, PRIVATE_DIRECTORY_MODE)
            except FileExistsError:
                continue
            if os.name == "posix":
                os.chmod(candidate, 0o700)
            return candidate, os.path.join(candidate, "p.sock")
    return sock_dir, sock_path


def _restrict_unix_socket(path: str) -> None:
    """Restrict a bound Unix Domain Socket inode to owner read/write (0o600)."""
    if os.name == "posix":
        os.chmod(path, 0o600)


def _cleanup_unix_socket(socket_path: str | None, owned_dir: str | None) -> None:
    """Remove a DomainProxy Unix Domain Socket and its private temp dir."""
    if socket_path:
        with suppress(OSError):
            os.unlink(socket_path)
    if owned_dir:
        shutil.rmtree(owned_dir, ignore_errors=True)


#: Self-contained stdlib Python 3 asyncio loopback TCP -> UDS forwarder run
#: inside Linux ``bwrap --unshare-net``. Makes zero security decisions: all
#: authentication, domain allow/deny rules, and public-IP checks run on the
#: host ``DomainProxy`` behind the bind-mounted Unix Domain Socket.
SANDBOX_UDS_BRIDGE_SCRIPT = r"""
import asyncio
import contextlib
import os
import signal
import sys


async def _pump(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    idle_timeout: float = 60.0,
) -> None:
    while True:
        chunk = await asyncio.wait_for(reader.read(65536), timeout=idle_timeout)
        if not chunk:
            break
        writer.write(chunk)
        await writer.drain()
    if writer.can_write_eof():
        with contextlib.suppress(OSError):
            writer.write_eof()


async def _main() -> int:
    if len(sys.argv) < 4 or sys.argv[2] != "--":
        sys.stderr.write("openprogram sandbox: invalid proxy bridge arguments\n")
        return 125
    uds_path = sys.argv[1]
    cmd = sys.argv[3:]
    token = os.environ.pop("OPENPROGRAM_SANDBOX_PROXY_TOKEN", "")
    tasks: set[asyncio.Task] = set()
    closing = False
    max_conns = 64
    half_close_grace_s = 0.5

    async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if closing or len(tasks) >= max_conns:
            writer.transport.abort()
            with contextlib.suppress(OSError):
                await writer.wait_closed()
            return
        if task is not None:
            tasks.add(task)
        uds_writer = None
        force_abort = False
        try:
            uds_reader, uds_writer = await asyncio.wait_for(
                asyncio.open_unix_connection(uds_path, limit=65536),
                timeout=10.0,
            )
            c2u = asyncio.create_task(_pump(reader, uds_writer))
            u2c = asyncio.create_task(_pump(uds_reader, writer))
            pumps = (c2u, u2c)
            try:
                done, pending = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                for finished in done:
                    finished.result()
                if pending:
                    if u2c in done and c2u in pending:
                        try:
                            await asyncio.wait_for(c2u, timeout=half_close_grace_s)
                        except TimeoutError:
                            force_abort = True
                            c2u.cancel()
                            await asyncio.gather(c2u, return_exceptions=True)
                    else:
                        await asyncio.gather(*pending)
            finally:
                for p in pumps:
                    if not p.done():
                        p.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            force_abort = True
        finally:
            streams = [s for s in (uds_writer, writer) if s is not None]
            try:
                for s in streams:
                    if force_abort or closing or (task is not None and task.cancelling()):
                        s.transport.abort()
                    else:
                        s.close()
                for s in streams:
                    with contextlib.suppress(OSError, TimeoutError):
                        await asyncio.wait_for(s.wait_closed(), timeout=1.0)
            finally:
                for s in streams:
                    s.transport.abort()
                if task is not None:
                    tasks.discard(task)

    try:
        server = await asyncio.start_server(_handle, "127.0.0.1", 0, limit=65536)
    except OSError as exc:
        sys.stderr.write(f"openprogram sandbox: failed to bind proxy bridge: {exc}\n")
        return 125

    port = server.sockets[0].getsockname()[1]
    proxy_url = f"http://openprogram:{token}@127.0.0.1:{port}" if token else f"http://127.0.0.1:{port}"
    child_env = dict(os.environ)
    for key in (
        "http_proxy", "HTTP_PROXY",
        "https_proxy", "HTTPS_PROXY",
        "all_proxy", "ALL_PROXY",
        "ws_proxy", "WS_PROXY",
        "wss_proxy", "WSS_PROXY",
    ):
        child_env[key] = proxy_url
    child_env["no_proxy"] = ""
    child_env["NO_PROXY"] = ""

    proc = None
    wait_task = None
    terminated_sig: list[int] = []
    loop = asyncio.get_running_loop()

    def _on_signal(signum: int) -> None:
        if not terminated_sig:
            terminated_sig.append(signum)
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.send_signal(signum)
        if wait_task is not None and not wait_task.done():
            wait_task.cancel()

    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        with contextlib.suppress(NotImplementedError, ValueError, OSError):
            loop.add_signal_handler(sig, _on_signal, sig)

    try:
        if terminated_sig:
            return 128 + terminated_sig[0]
        try:
            proc = await asyncio.create_subprocess_exec(*cmd, env=child_env)
        except FileNotFoundError as exc:
            sys.stderr.write(f"openprogram sandbox: {exc}\n")
            return 127
        except PermissionError as exc:
            sys.stderr.write(f"openprogram sandbox: {exc}\n")
            return 126
        except OSError as exc:
            sys.stderr.write(f"openprogram sandbox: {exc}\n")
            return 125
        if terminated_sig and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.send_signal(terminated_sig[0])
        wait_task = asyncio.create_task(proc.wait())
        try:
            rc = await wait_task
            return rc if rc >= 0 else 128 + (-rc)
        except asyncio.CancelledError:
            sig_num = terminated_sig[0] if terminated_sig else signal.SIGTERM
            if proc.returncode is None:
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
            return 128 + int(sig_num)
    finally:
        try:
            if proc is not None and proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=3.0)
                except TimeoutError:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
        finally:
            closing = True
            server.close()
            pending = list(tasks)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            await server.wait_closed()


sys.exit(asyncio.run(_main()))
""".strip()


def linux_proxy_bridge_argv(
    uds_path: str,
    command_argv: Sequence[str],
    *,
    python_executable: str | None = None,
) -> list[str]:
    """Build the isolated Python argv that runs the TCP->UDS bridge inside bwrap."""
    exe = python_executable or sys.executable
    return [exe, "-I", "-c", SANDBOX_UDS_BRIDGE_SCRIPT, uds_path, "--", *command_argv]


class LoopbackUdsBridge:
    """Asyncio loopback TCP -> host Unix Domain Socket byte-stream forwarder.

    Forwards raw TCP streams from ``127.0.0.1:<ephemeral>`` to a host
    ``DomainProxy`` Unix Domain Socket without making policy decisions.
    """

    def __init__(
        self,
        uds_path: str,
        *,
        max_connections: int = 64,
        idle_timeout_s: float = 60.0,
        half_close_grace_s: float = 0.5,
    ) -> None:
        self.uds_path = uds_path
        self.max_connections = max(1, int(max_connections))
        self.idle_timeout_s = max(0.05, float(idle_timeout_s))
        self.half_close_grace_s = max(0.05, float(half_close_grace_s))
        self.tasks: set[asyncio.Task[Any]] = set()
        self.server: asyncio.AbstractServer | None = None
        self.port: int | None = None
        self.closing = False

    async def start(self, *, host: str = "127.0.0.1", port: int = 0) -> int:
        self.server = await asyncio.start_server(self._handle, host, int(port), limit=65536)
        self.port = int(self.server.sockets[0].getsockname()[1])
        return self.port

    async def close(self) -> None:
        self.closing = True
        server = self.server
        self.server = None
        self.port = None
        if server is not None:
            server.close()
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if server is not None:
            await server.wait_closed()

    @staticmethod
    async def _pump(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        idle_timeout_s: float = 60.0,
    ) -> None:
        while chunk := await asyncio.wait_for(reader.read(65536), timeout=idle_timeout_s):
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            with suppress(OSError):
                writer.write_eof()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if self.closing or len(self.tasks) >= self.max_connections:
            writer.transport.abort()
            with suppress(OSError):
                await writer.wait_closed()
            return
        if task is not None:
            self.tasks.add(task)
        uds_writer: asyncio.StreamWriter | None = None
        force_abort = False
        try:
            uds_reader, uds_writer = await asyncio.wait_for(
                asyncio.open_unix_connection(self.uds_path, limit=65536),
                timeout=10.0,
            )
            c2u = asyncio.create_task(
                self._pump(reader, uds_writer, idle_timeout_s=self.idle_timeout_s)
            )
            u2c = asyncio.create_task(
                self._pump(uds_reader, writer, idle_timeout_s=self.idle_timeout_s)
            )
            pumps = (c2u, u2c)
            try:
                done, pending = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                for finished in done:
                    finished.result()
                if pending:
                    if u2c in done and c2u in pending:
                        try:
                            await asyncio.wait_for(c2u, timeout=self.half_close_grace_s)
                        except TimeoutError:
                            force_abort = True
                            c2u.cancel()
                            await asyncio.gather(c2u, return_exceptions=True)
                    else:
                        await asyncio.gather(*pending)
            finally:
                for p in pumps:
                    if not p.done():
                        p.cancel()
                await asyncio.gather(*pumps, return_exceptions=True)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — peer disconnects and UDS errors simply close the relay
            force_abort = True
            _log.debug("loopback UDS bridge connection ended", exc_info=True)
        finally:
            streams = [s for s in (uds_writer, writer) if s is not None]
            try:
                for s in streams:
                    if force_abort or self.closing or (task is not None and task.cancelling()):
                        s.transport.abort()
                    else:
                        s.close()
                for s in streams:
                    with suppress(OSError, TimeoutError):
                        await asyncio.wait_for(s.wait_closed(), timeout=1.0)
            finally:
                for s in streams:
                    s.transport.abort()
                if task is not None:
                    self.tasks.discard(task)


class DomainProxy:
    def __init__(
        self,
        domains,
        token: str,
        *,
        allowed_ports: tuple[int, ...] = (80, 443),
        evaluator: Any | None = None,
        credential_table: Any | None = None,
        max_credential_body_bytes: int = _CRED_MAX_BODY_BYTES,
    ):
        self.domains = domains
        self.authorization = 'Basic ' + base64.b64encode(('openprogram:' + token).encode()).decode()
        self.allowed_ports = frozenset(int(p) for p in allowed_ports if 1 <= int(p) <= 65535)
        self.evaluator = evaluator
        self.credential_table = credential_table
        self.max_credential_body_bytes = max(1024, int(max_credential_body_bytes))
        self.tasks = set()
        self.server = None
        self.socket_path: str | None = None
        self._owned_socket_dir: str | None = None
        self.closing = False

    async def start(self, *, host: str = '127.0.0.1', port: int = 0) -> int:
        self.server = await asyncio.start_server(self.handle, host, int(port), limit=65536)
        return self.server.sockets[0].getsockname()[1]

    async def start_unix(self, path: str | None = None) -> str:
        """Bind the proxy on a mode-0600 Unix Domain Socket inside a private temp dir."""
        if sys.platform == 'win32' or not hasattr(asyncio, 'start_unix_server'):
            raise OSError('Unix domain sockets are unavailable on this platform')
        if path is None:
            owned_dir, sock_path = await asyncio.to_thread(_create_unix_socket_dir)
        else:
            owned_dir, sock_path = None, await asyncio.to_thread(os.path.realpath, path)
        try:
            self.server = await asyncio.start_unix_server(self.handle, path=sock_path, limit=65536)
            await asyncio.to_thread(_restrict_unix_socket, sock_path)
        except BaseException:
            server = self.server
            self.server = None
            if server is not None:
                server.close()
                with suppress(Exception):
                    await server.wait_closed()
            await asyncio.to_thread(_cleanup_unix_socket, sock_path, owned_dir)
            raise
        self.socket_path = sock_path
        self._owned_socket_dir = owned_dir
        return sock_path

    async def close(self):
        self.closing = True
        server = self.server
        self.server = None
        if server is not None:
            server.close()
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if server is not None:
            await server.wait_closed()
        sock_path = self.socket_path
        owned_dir = self._owned_socket_dir
        self.socket_path = None
        self._owned_socket_dir = None
        if sock_path is not None or owned_dir is not None:
            await asyncio.to_thread(_cleanup_unix_socket, sock_path, owned_dir)

    async def _connect_socket(self, host: str, port: int) -> socket.socket:
        records = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        records = public_addresses(records)
        if self.evaluator is not None:
            resolved_ips = [str(item[4][0]) for item in records if item and len(item) >= 5 and item[4]]
            ip_dec = self.evaluator.evaluate(host, port=port, resolved_ips=resolved_ips)
            if not ip_dec.allowed:
                raise PermissionError(ip_dec.reason)
        last = None
        for family, kind, protocol, _, address in records:
            sock = socket.socket(family, kind, protocol)
            sock.setblocking(False)
            try:
                await asyncio.wait_for(asyncio.get_running_loop().sock_connect(sock, address), 10)
                return sock
            except (OSError, TimeoutError) as exc:
                last = exc
                sock.close()
            except BaseException:
                sock.close()
                raise
        raise OSError('network connection failed') from last

    async def connect(self, host: str, port: int):
        sock = await self._connect_socket(host, port)
        return await asyncio.open_connection(sock=sock)

    async def connect_tls(self, host: str, port: int):
        sock = await self._connect_socket(host, port)
        return await asyncio.open_connection(
            sock=sock,
            ssl=ssl.create_default_context(),
            server_hostname=host,
        )

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        if self.closing or len(self.tasks) >= 32:
            writer.transport.abort()
            await writer.wait_closed()
            return
        self.tasks.add(task)
        remote_writer = None
        response_started = False
        try:
            header = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 10)
            rows = header.decode('iso-8859-1').split('\r\n')
            method, target, version = rows[0].split(' ')
            if (version not in {'HTTP/1.0', 'HTTP/1.1'} or not method.isascii() or not method.isalpha()
                    or any(ord(c) <= 32 or ord(c) == 127 for c in target)):
                raise ValueError('invalid request line')
            headers = {}
            for row in rows[1:-2]:
                name, value = row.split(':', 1)
                name = name.lower()
                if not name or any(c not in 'abcdefghijklmnopqrstuvwxyz0123456789-_' for c in name) or name in headers:
                    raise ValueError('invalid or duplicate header')
                if any((ord(c) < 32 and c != '\t') or ord(c) == 127 for c in value):
                    raise ValueError('invalid header value')
                headers[name] = value.strip()
            if not hmac.compare_digest(headers.get('proxy-authorization', ''), self.authorization):
                writer.write(b'HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm="OpenProgram"\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
                await writer.drain()
                return
            if method == 'CONNECT':
                if any(c in target for c in '/@?#\\'):
                    raise ValueError('invalid CONNECT target')
                url = urlsplit('//' + target)
                port = url.port
                if port is None or (self.evaluator is None and port not in self.allowed_ports):
                    raise PermissionError(f'CONNECT port {port} denied by policy')
            else:
                url = urlsplit(target)
                port = url.port or 80
                if url.scheme != 'http' or url.fragment or (self.evaluator is None and port not in self.allowed_ports):
                    raise PermissionError(f'plain HTTP port {port} denied by policy')
            if url.username is not None or url.password is not None or not url.hostname:
                raise ValueError('invalid proxy target')
            host = canonical_host(url.hostname)
            if self.evaluator is not None:
                try:
                    decision = self.evaluator.evaluate(host, port=port, record=False)
                except TypeError:
                    decision = self.evaluator.evaluate(host, port=port)
                if not decision.allowed or port not in self.allowed_ports:
                    try:
                        if hasattr(self.evaluator, "_record"):
                            self.evaluator._record(decision)
                    except Exception:
                        _log.debug("egress evaluator deny record failed", exc_info=True)
                    raise PermissionError(decision.reason if not decision.allowed else f'port {port} denied by policy')
            elif not permits(self.domains, host):
                raise PermissionError('domain policy denied')
            if method != 'CONNECT':
                declared = urlsplit('//' + headers.get('host', url.netloc))
                if canonical_host(declared.hostname or '') != host or (declared.port or 80) != port:
                    raise ValueError('Host header differs from destination')
                if any(key in headers for key in ('transfer-encoding', 'upgrade', 'expect')):
                    raise ValueError('chunked uploads, Upgrade and Expect are unsupported')
                raw_length = headers.get('content-length', '0')
                if not raw_length.isascii() or not raw_length.isdigit():
                    raise ValueError('invalid HTTP body length')
                length = int(raw_length)
                if length < 0 or length > 64 * 1024 * 1024:
                    raise ValueError('invalid HTTP body length')
            nominated = {item.strip().lower() for item in headers.get('connection', '').split(',')}
            if method != 'CONNECT' and nominated & {'host', 'content-length'}:
                raise ValueError('cannot remove request framing headers')
            if method != 'CONNECT' and self.credential_table is not None:
                if length > self.max_credential_body_bytes:
                    writer.write(
                        b'HTTP/1.1 413 Payload Too Large\r\n'
                        b'Connection: close\r\nContent-Length: 0\r\n\r\n'
                    )
                    await writer.drain()
                    response_started = True
                    return
                body_chunks: list[bytes] = []
                remaining = length
                while remaining:
                    chunk = await asyncio.wait_for(reader.read(min(65536, remaining)), 30)
                    if not chunk:
                        raise ValueError('incomplete request body')
                    body_chunks.append(chunk)
                    remaining -= len(chunk)
                raw_body = b''.join(body_chunks)
                path = url.path or '/'
                if url.query:
                    path += '?' + url.query
                path, headers, body_bytes, injected = await asyncio.to_thread(
                    self.credential_table.inject_http_request,
                    host,
                    path=path,
                    headers=dict(headers),
                    body=raw_body,
                )
                headers['accept-encoding'] = 'identity'
                if body_bytes or 'content-length' in headers:
                    headers['content-length'] = str(len(body_bytes))
                upgrade_tls = bool(
                    injected and port == 80 and self.credential_table.should_upgrade_https(host)
                )
                if upgrade_tls:
                    remote_reader, remote_writer = await asyncio.wait_for(self.connect_tls(host, 443), 15)
                    headers['host'] = host
                else:
                    remote_reader, remote_writer = await asyncio.wait_for(self.connect(host, port), 15)
                    headers['host'] = f'{host}:{port}' if port != 80 else host
                stripped = {'proxy-authorization', 'proxy-connection', 'connection', 'keep-alive'}
                stripped.update(nominated)
                forwarded = ''.join(f'{key}: {value}\r\n' for key, value in headers.items() if key not in stripped)
                remote_writer.write(f'{method} {path} HTTP/1.1\r\n{forwarded}Connection: close\r\n\r\n'.encode('iso-8859-1'))
                if body_bytes:
                    remote_writer.write(body_bytes)
                await remote_writer.drain()
                response_started = True
                await self.copy_scrubbed(remote_reader, writer, self.credential_table)
            else:
                remote_reader, remote_writer = await asyncio.wait_for(self.connect(host, port), 15)
                if method == 'CONNECT':
                    writer.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
                    await writer.drain()
                    response_started = True
                    pumps = [asyncio.create_task(self.copy(reader, remote_writer)),
                             asyncio.create_task(self.copy(remote_reader, writer))]
                    try:
                        await asyncio.gather(*pumps)
                    finally:
                        for pump in pumps:
                            pump.cancel()
                        await asyncio.gather(*pumps, return_exceptions=True)
                else:
                    path = url.path or '/'
                    if url.query:
                        path += '?' + url.query
                    stripped = {'proxy-authorization', 'proxy-connection', 'connection', 'keep-alive'}
                    stripped.update(nominated)
                    headers['host'] = f'{host}:{port}' if port != 80 else host
                    forwarded = ''.join(f'{key}: {value}\r\n' for key, value in headers.items() if key not in stripped)
                    remote_writer.write(f'{method} {path} HTTP/1.1\r\n{forwarded}Connection: close\r\n\r\n'.encode('iso-8859-1'))
                    await remote_writer.drain()
                    remaining = length
                    while remaining:
                        chunk = await asyncio.wait_for(reader.read(min(65536, remaining)), 30)
                        if not chunk:
                            raise ValueError('incomplete request body')
                        remote_writer.write(chunk)
                        await remote_writer.drain()
                        remaining -= len(chunk)
                    response_started = True
                    await self.copy(remote_reader, writer)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if not response_started:
                from .credential_proxy import CredentialExfiltrationError

                if isinstance(exc, CredentialExfiltrationError):
                    writer.write(
                        b'HTTP/1.1 403 Forbidden\r\n'
                        b'X-OpenProgram-Block: credential_exfiltration_blocked\r\n'
                        b'Connection: close\r\nContent-Length: 0\r\n\r\n'
                    )
                else:
                    code = 403 if isinstance(exc, PermissionError) else 400 if isinstance(exc, (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError)) else 502
                    writer.write(f'HTTP/1.1 {code} Proxy request rejected\r\nConnection: close\r\nContent-Length: 0\r\n\r\n'.encode())
                with suppress(OSError):
                    await writer.drain()
        finally:
            streams = [stream for stream in (remote_writer, writer) if stream is not None]
            try:
                for stream in streams:
                    if self.closing or task.cancelling():
                        stream.transport.abort()
                    else:
                        stream.close()
                for stream in streams:
                    with suppress(OSError):
                        await stream.wait_closed()
            finally:
                # Cancellation can arrive while normal close is flushing a
                # slow peer. Never leave either transport waiting on it.
                for stream in streams:
                    stream.transport.abort()
                self.tasks.discard(task)

    @staticmethod
    async def copy(reader, writer):
        while chunk := await asyncio.wait_for(reader.read(65536), 60):
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()

    @staticmethod
    async def copy_scrubbed(reader, writer, credential_table: Any):
        try:
            raw_head = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), 30)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            writer.write(
                b'HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n'
            )
            await writer.drain()
            return
        head_lines = raw_head[:-4].split(b'\r\n')
        status_line = head_lines[0]
        is_chunked = False
        rebuilt_headers: list[bytes] = []
        for raw_hdr in head_lines[1:]:
            if b':' not in raw_hdr:
                continue
            name_b, val_b = raw_hdr.split(b':', 1)
            lname = name_b.decode('iso-8859-1').strip().lower()
            val_text = val_b.decode('iso-8859-1').strip()
            if lname == 'content-encoding' and val_text.lower() not in {'', 'identity'}:
                writer.write(
                    b'HTTP/1.1 502 Bad Gateway\r\n'
                    b'X-OpenProgram-Block: compressed_response_rejected\r\n'
                    b'Connection: close\r\nContent-Length: 0\r\n\r\n'
                )
                await writer.drain()
                return
            if lname == 'transfer-encoding' and 'chunked' in val_text.lower():
                is_chunked = True
            if lname in {'content-length', 'transfer-encoding', 'connection'}:
                continue
            scrubbed_val, _ = credential_table.scrub_response_chunk(
                val_b.strip(),
                carry=b'',
                final=True,
            )
            rebuilt_headers.append(name_b.strip() + b': ' + scrubbed_val)

        out_head = (
            status_line
            + b'\r\n'
            + (b''.join(h + b'\r\n' for h in rebuilt_headers))
            + b'Connection: close\r\n\r\n'
        )
        writer.write(out_head)
        await writer.drain()

        carry = b''
        if is_chunked:
            while True:
                size_line = await asyncio.wait_for(reader.readuntil(b'\r\n'), 30)
                size_token = size_line[:-2].split(b';', 1)[0].strip()
                chunk_len = int(size_token, 16)
                if chunk_len == 0:
                    while True:
                        trailer = await asyncio.wait_for(reader.readuntil(b'\r\n'), 10)
                        if trailer == b'\r\n':
                            break
                    break
                payload = await asyncio.wait_for(reader.readexactly(chunk_len), 60)
                await asyncio.wait_for(reader.readexactly(2), 10)
                out, carry = credential_table.scrub_response_chunk(payload, carry=carry, final=False)
                if out:
                    writer.write(out)
                    await writer.drain()
        else:
            while chunk := await asyncio.wait_for(reader.read(65536), 60):
                out, carry = credential_table.scrub_response_chunk(chunk, carry=carry, final=False)
                if out:
                    writer.write(out)
                    await writer.drain()

        tail, _ = credential_table.scrub_response_chunk(b'', carry=carry, final=True)
        if tail:
            writer.write(tail)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()


class ManagedEgressProxy:
    """Thread-hosted asyncio DomainProxy exposing an authenticated HTTP proxy URL."""

    def __init__(
        self,
        domains,
        *,
        bind_host: str = '127.0.0.1',
        advertise_host: str | None = None,
        token: str | None = None,
        allowed_ports: tuple[int, ...] = (80, 443),
        evaluator: Any | None = None,
        credential_table: Any | None = None,
    ) -> None:
        self.domains = domains
        self.bind_host = str(bind_host or '127.0.0.1')
        self.advertise_host = str(advertise_host or self.bind_host)
        self.token = token or secrets.token_urlsafe(24)
        self.allowed_ports = tuple(int(p) for p in allowed_ports if 1 <= int(p) <= 65535)
        self.evaluator = evaluator
        self.credential_table = credential_table
        self._proxy = DomainProxy(
            self.domains,
            self.token,
            allowed_ports=self.allowed_ports,
            evaluator=self.evaluator,
            credential_table=self.credential_table,
        )
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._stop_event: asyncio.Event | None = None
        self._ready = threading.Event()
        self._start_err: BaseException | None = None
        self._port: int | None = None
        self._lock = threading.Lock()

    @property
    def port(self) -> int | None:
        return self._port

    @property
    def proxy_url(self) -> str | None:
        if self._port is None:
            return None
        return f'http://openprogram:{self.token}@{self.advertise_host}:{self._port}'

    @property
    def running(self) -> bool:
        t = self._thread
        return bool(t is not None and t.is_alive() and self._port is not None)

    def start(self, *, timeout_s: float = 5.0) -> str:
        with self._lock:
            if self._port is not None and self._thread is not None and self._thread.is_alive():
                url = self.proxy_url
                assert url is not None
                return url
            self._ready.clear()
            self._start_err = None

            def _runner() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                self._loop = loop
                stop_ev = asyncio.Event()
                self._stop_event = stop_ev

                async def _serve() -> None:
                    try:
                        self._port = await self._proxy.start(host=self.bind_host, port=0)
                    except BaseException as exc:  # noqa: BLE001
                        self._start_err = exc
                        self._ready.set()
                        return
                    self._ready.set()
                    await stop_ev.wait()
                    await self._proxy.close()

                try:
                    loop.run_until_complete(_serve())
                finally:
                    loop.run_until_complete(loop.shutdown_asyncgens())
                    loop.close()

            t = threading.Thread(target=_runner, daemon=True, name='openprogram-egress-proxy')
            self._thread = t
            t.start()

        if not self._ready.wait(timeout=max(0.5, float(timeout_s))):
            self.stop(timeout_s=1.0)
            raise TimeoutError('managed egress proxy failed to bind within timeout')
        if self._start_err is not None:
            err = self._start_err
            self.stop(timeout_s=1.0)
            raise err
        url = self.proxy_url
        assert url is not None
        return url

    def stop(self, *, timeout_s: float = 2.0) -> None:
        with self._lock:
            loop = self._loop
            stop_ev = self._stop_event
            thread = self._thread
            self._loop = None
            self._stop_event = None
            self._thread = None
            self._port = None
        if loop is not None and stop_ev is not None and not loop.is_closed():
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(stop_ev.set)
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=max(0.1, float(timeout_s)))


async def run(payload) -> int:
    from . import (
        SandboxUnavailable,
        _bwrap_args,
        _seatbelt_profile,
        bubblewrap_unavailable_reason,
        child_env as _sandbox_child_env,
        policy_from_dict,
    )

    if sys.platform == 'darwin':
        use_bwrap = False
    elif sys.platform.startswith('linux'):
        bwrap_err = bubblewrap_unavailable_reason()
        if bwrap_err is not None:
            raise SandboxUnavailable(f'network domain restrictions on Linux require bubblewrap: {bwrap_err}')
        use_bwrap = True
    else:
        raise SandboxUnavailable(
            'network domain restrictions require macOS Seatbelt or Linux bubblewrap proxy confinement'
        )
    policy = policy_from_dict(payload['policy'])
    policy = replace(
        policy,
        host_process_info=bool(payload.get('host_process_info')),
        host_services=bool(payload.get('host_services')),
    )
    if not policy.network or policy.network_domains is None:
        raise ValueError('managed proxy requires an active domain policy')

    token = secrets.token_urlsafe(32)
    proxy = DomainProxy(policy.network_domains, token)
    proc = None
    if use_bwrap:
        sock_path = await proxy.start_unix()
        try:
            read_only_roots = tuple(str(r) for r in (payload.get('read_only_roots') or ()))
            argv = _bwrap_args(
                payload['command'],
                payload['cwd'],
                policy,
                read_only_roots=read_only_roots,
                proxy_socket=sock_path,
            )
            env = _sandbox_child_env(policy, dict(os.environ))
            env[SANDBOX_PROXY_TOKEN_ENV] = token
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=payload['cwd'],
                env=env,
            )
            return await proc.wait()
        finally:
            try:
                if proc is not None and proc.returncode is None:
                    with suppress(ProcessLookupError):
                        proc.terminate()
                    try:
                        await asyncio.wait_for(proc.wait(), 3)
                    except TimeoutError:
                        with suppress(ProcessLookupError):
                            proc.kill()
                        await proc.wait()
            finally:
                await proxy.close()

    port = await proxy.start()
    try:
        proxy_url = f'http://openprogram:{token}@127.0.0.1:{port}'
        proxy_env = proxy_env_vars(proxy_url)
        profile = _seatbelt_profile(
            payload['cwd'],
            policy,
            proxy_port=port,
            private_tmp=payload.get('private_tmp', False),
            allow_subprocesses=payload.get('allow_subprocesses', True),
        )
        env = _sandbox_child_env(policy, dict(os.environ))
        env.update(proxy_env)
        proc = await asyncio.create_subprocess_exec(
            '/usr/bin/sandbox-exec', '-p', profile, '/bin/bash', '-c', payload['command'],
            cwd=payload['cwd'],
            env=env,
        )
        return await proc.wait()
    finally:
        try:
            if proc is not None and proc.returncode is None:
                with suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 3)
                except TimeoutError:
                    with suppress(ProcessLookupError):
                        proc.kill()
                    await proc.wait()
        finally:
            await proxy.close()


def main():
    async def entry():
        task = asyncio.current_task()
        loop = asyncio.get_running_loop()
        if sys.platform != 'win32':
            for sig in (signal.SIGTERM, signal.SIGINT):
                loop.add_signal_handler(sig, task.cancel)
        try:
            return await run(json.loads(sys.argv[1]))
        except asyncio.CancelledError:
            return 130
    try:
        return asyncio.run(entry())
    except Exception as exc:
        _log.error('Network sandbox failed: %s: %s', type(exc).__name__, exc)
        return 1


if __name__ == '__main__':
    sys.exit(main())
