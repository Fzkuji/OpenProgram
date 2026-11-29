"""Network backends that only connect to the addresses a URL decision resolved."""
from __future__ import annotations

import ipaddress
import ssl
import threading
from typing import Any
import httpcore
from .url_policy import (
    URLDecision,
    URLPolicyError,
)


def _canonical_peer(stream: Any, decision: URLDecision):
    server_addr = stream.get_extra_info("server_addr")
    try:
        value = server_addr[0]
        peer = ipaddress.ip_address(value)
    except (TypeError, ValueError, IndexError) as exc:
        raise URLPolicyError("PEER_ADDRESS_MISMATCH", decision.origin) from exc
    if isinstance(peer, ipaddress.IPv6Address) and peer.ipv4_mapped is not None:
        peer = peer.ipv4_mapped
    if peer not in decision.resolved_ips:
        raise URLPolicyError("PEER_ADDRESS_MISMATCH", decision.origin)
    return peer


class _DecisionNetworkStream(httpcore.NetworkStream):
    def __init__(self, stream: httpcore.NetworkStream, decision: URLDecision):
        self._stream = stream
        self._decision = decision
        try:
            _canonical_peer(stream, decision)
        except URLPolicyError:
            stream.close()
            raise

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._stream.read(max_bytes, timeout)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, timeout)

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        stream = self._stream.start_tls(
            ssl_context, server_hostname=server_hostname, timeout=timeout
        )
        return _DecisionNetworkStream(stream, self._decision)

    def get_extra_info(self, info: str):
        value = self._stream.get_extra_info(info)
        if info == "server_addr":
            _canonical_peer(self._stream, self._decision)
        return value


class _AsyncDecisionNetworkStream(httpcore.AsyncNetworkStream):
    def __init__(self, stream: httpcore.AsyncNetworkStream, decision: URLDecision):
        self._stream = stream
        self._decision = decision
        _canonical_peer(stream, decision)

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return await self._stream.read(max_bytes, timeout)

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        await self._stream.write(buffer, timeout)

    async def aclose(self) -> None:
        await self._stream.aclose()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.AsyncNetworkStream:
        stream = await self._stream.start_tls(
            ssl_context, server_hostname=server_hostname, timeout=timeout
        )
        try:
            return _AsyncDecisionNetworkStream(stream, self._decision)
        except URLPolicyError:
            await stream.aclose()
            raise

    def get_extra_info(self, info: str):
        value = self._stream.get_extra_info(info)
        if info == "server_addr":
            _canonical_peer(self._stream, self._decision)
        return value


class DecisionNetworkBackend(httpcore.NetworkBackend):
    def __init__(
        self,
        decision: URLDecision,
        *,
        underlying: httpcore.NetworkBackend | None = None,
    ):
        self._decision = decision
        self._underlying = underlying or httpcore.SyncBackend()
        self._next_address = 0
        self._lock = threading.Lock()

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.NetworkStream:
        if host != self._decision.hostname or port != self._decision.port:
            raise URLPolicyError("DECISION_TARGET_MISMATCH", self._decision.origin)
        if self._decision.requires_proxy or not self._decision.resolved_ips:
            raise URLPolicyError("PROXY_ROUTE_REQUIRED", self._decision.origin)
        with self._lock:
            address = self._decision.resolved_ips[
                self._next_address % len(self._decision.resolved_ips)
            ]
            self._next_address += 1
        stream = self._underlying.connect_tcp(
            str(address),
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _DecisionNetworkStream(stream, self._decision)

    def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise URLPolicyError("UNIX_SOCKET_FORBIDDEN", self._decision.origin)

    def sleep(self, seconds: float) -> None:
        self._underlying.sleep(seconds)


class AsyncDecisionNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(
        self,
        decision: URLDecision,
        *,
        underlying: httpcore.AsyncNetworkBackend | None = None,
    ):
        self._decision = decision
        self._underlying = underlying or httpcore.AnyIOBackend()
        self._next_address = 0

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        if host != self._decision.hostname or port != self._decision.port:
            raise URLPolicyError("DECISION_TARGET_MISMATCH", self._decision.origin)
        if self._decision.requires_proxy or not self._decision.resolved_ips:
            raise URLPolicyError("PROXY_ROUTE_REQUIRED", self._decision.origin)
        address = self._decision.resolved_ips[
            self._next_address % len(self._decision.resolved_ips)
        ]
        self._next_address += 1
        stream = await self._underlying.connect_tcp(
            str(address),
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        try:
            return _AsyncDecisionNetworkStream(stream, self._decision)
        except URLPolicyError:
            await stream.aclose()
            raise

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise URLPolicyError("UNIX_SOCKET_FORBIDDEN", self._decision.origin)

    async def sleep(self, seconds: float) -> None:
        await self._underlying.sleep(seconds)
