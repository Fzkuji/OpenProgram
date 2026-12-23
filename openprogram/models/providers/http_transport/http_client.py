"""Managed HTTP clients for provider SDKs.

A client checks requests and sends them on the process's connections
(``connections.py``), so where and how long it lives says nothing about when a
connection closes.
"""

from __future__ import annotations

import atexit
from collections import OrderedDict
import logging
import os
import threading
from typing import Any

from openprogram.host.security.safe_http import (
    OutboundSecurityConfig,
    SafeAsyncClient,
    _configured_security,
    configured_safe_async_client,
    configured_safe_client,
    safe_async_client,
)
from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
from openprogram.state.trace_context import current_traceparent
from . import timeouts as _timeouts
from .link import socket_options

_log = logging.getLogger(__name__)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _effective_timeout(timeout: Any):
    return timeout if timeout is not None else _timeouts.build_httpx_timeout()


def _connections() -> Any:
    from .connections import connections

    return connections()


def _new_connections() -> Any:
    from .connections import NewConnections, connections

    return NewConnections(connections())


def connection_options(*, force_ipv4: bool | None = None, new_connections: bool = False) -> dict[str, Any]:
    """What puts a managed async client on the process's connections.

    Every provider client takes these, since requests share a connection only
    when their socket settings are the same.
    """
    if force_ipv4 is None:
        force_ipv4 = _env_flag("OPENPROGRAM_FORCE_IPV4", False)
    return {
        "local_address": "0.0.0.0" if force_ipv4 else None,
        "socket_options": socket_options(),
        "connections": _new_connections if new_connections else _connections,
    }


def _timeout_identity(timeout: Any) -> tuple[float | None, ...]:
    effective = _effective_timeout(timeout)
    if isinstance(effective, (int, float)):
        return (float(effective),) * 4
    return (
        effective.connect,
        effective.read,
        effective.write,
        effective.pool,
    )


def inject_trace_headers(headers: dict[str, str] | None = None) -> dict[str, str]:
    """Attach active W3C ``traceparent`` header to outbound provider headers if absent."""
    merged = dict(headers or {})
    tp = current_traceparent()
    if tp and "traceparent" not in {k.lower() for k in merged}:
        merged["traceparent"] = tp
    return merged


async def _attach_trace_hook(request: Any) -> None:
    tp = current_traceparent()
    if tp and "traceparent" not in request.headers:
        request.headers["traceparent"] = tp


def build_async_client(
    *,
    consumer: str,
    configured_origin: str,
    owner_exception: OwnerURLException | None = None,
    security: OutboundSecurityConfig | None = None,
    timeout: Any = None,
    force_ipv4: bool | None = None,
    new_connections: bool = False,
) -> SafeAsyncClient:
    """A managed provider client on the process's connections, with the stream timeouts.

    ``new_connections``: each of its requests opens one, for a retry.
    """
    options = connection_options(force_ipv4=force_ipv4, new_connections=new_connections)
    if security is not None:
        client = safe_async_client(
            consumer,
            configured_origin=normalize_origin(configured_origin),
            security=security,
            timeout=_effective_timeout(timeout),
            overall_timeout=_timeouts.STREAM_TOTAL_TIMEOUT_S,
            connections=options["connections"],
        )
    else:
        client = configured_safe_async_client(
            consumer,
            configured_origin,
            owner_exception=owner_exception,
            timeout=_effective_timeout(timeout),
            overall_timeout=_timeouts.STREAM_TOTAL_TIMEOUT_S,
            **options,
        )
    _sign_for_bedrock(client, configured_origin)
    hooks = dict(client.event_hooks)
    hooks["request"] = [*hooks.get("request", []), _attach_trace_hook]
    client.event_hooks = hooks
    return client


def _sign_for_bedrock(client: SafeAsyncClient, configured_origin: str) -> None:
    """A client at a Bedrock host (Mantle's OpenAI and Anthropic APIs) signs a
    request handed the access-key sentinel with SigV4, and sends a Bedrock
    API key with no signature; one at Mantle asks each model at the prefix
    that serves it (``shared/bedrock_auth.py``)."""
    from urllib.parse import urlsplit

    from ..shared import bedrock_auth

    region_name, service = bedrock_auth.bedrock_host_scope(urlsplit(configured_origin).netloc)
    if region_name:
        hooks = dict(client.event_hooks)
        hooks["request"] = [*hooks.get("request", []), bedrock_auth.sign_request]
        client.event_hooks = hooks
    if service == "bedrock-mantle":
        bedrock_auth.mantle_reroutes(client)


#: The managed async clients in use, the least recently used first. A client
#: holds no connection: those belong to the process (``connections.py``). It is
#: kept because making one loads the CA certificates.
_shared: OrderedDict[tuple[Any, ...], SafeAsyncClient] = OrderedDict()
_MAX_SHARED_CLIENTS = 32
_shared_lock = threading.Lock()
_shared_sync: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
_MAX_SHARED_SYNC_CLIENTS = 16
_shared_sync_lock = threading.Lock()


def get_shared_async_client(
    key: str,
    *,
    consumer: str,
    configured_origin: str,
    owner_exception: OwnerURLException | None = None,
    timeout: Any = None,
    force_ipv4: bool | None = None,
) -> SafeAsyncClient:
    """The client of one consumer and exact origin under the settings of now.

    It serves every event loop and thread. A changed proxy or policy gives
    another client; requests under way on the earlier one are not touched.
    """
    origin = normalize_origin(configured_origin)
    if force_ipv4 is None:
        force_ipv4 = _env_flag("OPENPROGRAM_FORCE_IPV4", False)
    security = _configured_security(
        consumer,
        origin,
        owner_exception,
        local_address="0.0.0.0" if force_ipv4 else None,
        socket_options=socket_options(),
    )
    cache_key = (key, consumer, origin, owner_exception, _timeout_identity(timeout), security)
    with _shared_lock:
        client = _shared.get(cache_key)
        if client is not None and not client.is_closed:
            _shared.move_to_end(cache_key)
            return client
    client = build_async_client(
        consumer=consumer,
        configured_origin=origin,
        owner_exception=owner_exception,
        security=security,
        timeout=timeout,
        force_ipv4=force_ipv4,
    )
    with _shared_lock:
        existing = _shared.get(cache_key)
        if existing is not None and not existing.is_closed:
            return existing
        _shared[cache_key] = client
        _shared.move_to_end(cache_key)
        while len(_shared) > _MAX_SHARED_CLIENTS:
            _shared.popitem(last=False)
    return client


def _close_shared_sync_clients() -> None:
    with _shared_sync_lock:
        clients = list(_shared_sync.values())
        _shared_sync.clear()
    for client in clients:
        try:
            client.close()
        except Exception:
            _log.debug("shared sync http client close failed", exc_info=True)


atexit.register(_close_shared_sync_clients)


def _get_shared_sync_client(
    *,
    consumer: str,
    configured_origin: str,
    owner_exception: OwnerURLException | None = None,
    timeout: Any = None,
    overall_timeout: float | None = None,
):
    origin = normalize_origin(configured_origin)
    security = _configured_security(consumer, origin, owner_exception)
    cache_key = (consumer, origin, owner_exception, _timeout_identity(timeout), overall_timeout, security)
    evicted = None
    with _shared_sync_lock:
        for stale_key in [
            k for k, c in _shared_sync.items() if getattr(c, "is_closed", False)
        ]:
            _shared_sync.pop(stale_key, None)
        existing = _shared_sync.get(cache_key)
        if existing is not None:
            _shared_sync.move_to_end(cache_key)
            return existing
        client = configured_safe_client(
            consumer,
            origin,
            owner_exception=owner_exception,
            timeout=timeout,
            overall_timeout=overall_timeout,
        )
        _shared_sync[cache_key] = client
        _shared_sync.move_to_end(cache_key)
        if len(_shared_sync) > _MAX_SHARED_SYNC_CLIENTS:
            _, evicted = _shared_sync.popitem(last=False)
    if evicted is not None:
        try:
            evicted.close()
        except Exception:
            _log.debug("evicted sync http client close failed", exc_info=True)
    return client


def build_google_http_options(
    configured_origin: str,
    *,
    owner_exception: OwnerURLException | None = None,
    retry_options: Any = None,
):
    """Build Google GenAI options with managed sync and async HTTPX clients."""
    from google.genai.types import HttpOptions

    timeout = _timeouts.build_httpx_timeout()
    return HttpOptions(
        base_url=configured_origin,
        retry_options=retry_options,
        httpx_client=_get_shared_sync_client(
            consumer="provider.google.sdk",
            configured_origin=configured_origin,
            owner_exception=owner_exception,
            timeout=timeout,
            overall_timeout=_timeouts.STREAM_TOTAL_TIMEOUT_S,
        ),
        httpx_async_client=get_shared_async_client(
            "google-sdk",
            consumer="provider.google.sdk",
            configured_origin=configured_origin,
            owner_exception=owner_exception,
            timeout=timeout,
        ),
    )


__all__ = [
    "build_async_client",
    "build_google_http_options",
    "connection_options",
    "get_shared_async_client",
]
