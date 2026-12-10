"""Registry-scoped managed HTTP clients for provider SDKs."""

from __future__ import annotations

import asyncio
import atexit
from collections import OrderedDict
import logging
import os
import socket
import threading
from collections.abc import Awaitable, Callable
from typing import Any

from openprogram.host._platform.asyncio import run_in_background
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

_log = logging.getLogger(__name__)


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _keepalive_socket_options() -> tuple[tuple[int, int, int], ...]:
    if not _env_flag("OPENPROGRAM_TCP_KEEPALIVE", True):
        return ()
    idle = int(_timeouts._f("OPENPROGRAM_TCP_KEEPIDLE_S", 30.0))
    interval = int(_timeouts._f("OPENPROGRAM_TCP_KEEPINTVL_S", 10.0))
    count = int(_timeouts._f("OPENPROGRAM_TCP_KEEPCNT", 3.0))
    options = [(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)]
    keepidle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(
        socket, "TCP_KEEPALIVE", None
    )
    if keepidle is not None:
        options.append((socket.IPPROTO_TCP, keepidle, idle))
    if hasattr(socket, "TCP_KEEPINTVL"):
        options.append((socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, interval))
    if hasattr(socket, "TCP_KEEPCNT"):
        options.append((socket.IPPROTO_TCP, socket.TCP_KEEPCNT, count))
    return tuple(options)


def _effective_timeout(timeout: Any):
    return timeout if timeout is not None else _timeouts.build_httpx_timeout()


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
) -> SafeAsyncClient:
    """Create a managed provider client with bounded streaming hardening."""
    if force_ipv4 is None:
        force_ipv4 = _env_flag("OPENPROGRAM_FORCE_IPV4", False)
    if security is not None:
        client = safe_async_client(
            consumer,
            configured_origin=normalize_origin(configured_origin),
            security=security,
            timeout=_effective_timeout(timeout),
            overall_timeout=_timeouts.STREAM_TOTAL_TIMEOUT_S,
        )
    else:
        client = configured_safe_async_client(
            consumer,
            configured_origin,
            owner_exception=owner_exception,
            timeout=_effective_timeout(timeout),
            overall_timeout=_timeouts.STREAM_TOTAL_TIMEOUT_S,
            local_address="0.0.0.0" if force_ipv4 else None,
            socket_options=_keepalive_socket_options(),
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


_shared: OrderedDict[tuple[Any, ...], SafeAsyncClient] = OrderedDict()
_MAX_SHARED_CLIENTS_PER_LOOP = 32
_MAX_SHARED_CLIENTS_TOTAL = 32
_loop_cleanup_tasks: dict[asyncio.AbstractEventLoop, asyncio.Task[None]] = {}
_shared_reservations: dict[tuple[Any, ...], int] = {}
_shared_lock = threading.Lock()
_shared_sync: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
_MAX_SHARED_SYNC_CLIENTS = 16
_shared_sync_lock = threading.Lock()


async def _close_client(client: SafeAsyncClient) -> None:
    try:
        await client.aclose()
    except Exception:
        # The client is discarded either way.
        _log.debug("http client close failed", exc_info=True)


# Other per-loop connections a provider keeps (the Codex WebSocket pool)
# close with the loop's shared clients; each closer runs on the owner loop.
_loop_closers: list[Callable[[], Awaitable[None]]] = []


def register_loop_closer(closer: Callable[[], Awaitable[None]]) -> None:
    """Have ``closer()`` run on a loop whenever its shared clients are closed."""
    if closer not in _loop_closers:
        _loop_closers.append(closer)


async def _close_loop_clients(loop: asyncio.AbstractEventLoop) -> None:
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        return
    if running is not loop:
        raise RuntimeError("shared provider clients must close on their owner loop")
    with _shared_lock:
        cache_keys = [key for key in _shared if key[-1] is loop]
        clients = [_shared.pop(cache_key) for cache_key in cache_keys]
    for client in clients:
        await _close_client(client)
    for closer in list(_loop_closers):
        try:
            await closer()
        except Exception:
            _log.debug("provider connection close failed", exc_info=True)


def _evict_dead_loops_locked() -> None:
    """Drop the entries of loops that closed without reaping.

    A client bound to a closed loop can never be used or ``aclose``d
    again; left in the cache it would count against the limits forever,
    until every provider call failed with "cache limit exceeded". The
    loop's owner should have called :func:`shutdown_loop_clients` first;
    this is the backstop, so the entry's sockets go with the garbage
    collector instead of a clean close.
    """
    dead = [
        cached_key for cached_key in _shared
        if getattr(cached_key[-1], "is_closed", lambda: False)()
    ]
    for cached_key in dead:
        _shared.pop(cached_key, None)
        _loop_cleanup_tasks.pop(cached_key[-1], None)
    if dead:
        _log.warning(
            "dropped %d shared provider client(s) of event loops that closed "
            "without reaping them", len(dead),
        )


async def _cleanup_loop(loop: asyncio.AbstractEventLoop) -> None:
    try:
        await asyncio.Future()
    finally:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop and not loop.is_closed():
            await _close_loop_clients(loop)
        else:
            with _shared_lock:
                for cached_key in [k for k in _shared if k[-1] is loop]:
                    _shared.pop(cached_key, None)
                _loop_cleanup_tasks.pop(loop, None)
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        with _shared_lock:
            if current is None or _loop_cleanup_tasks.get(loop) is current:
                _loop_cleanup_tasks.pop(loop, None)


def _ensure_loop_cleanup_locked(loop: asyncio.AbstractEventLoop) -> None:
    task = _loop_cleanup_tasks.get(loop)
    if task is None or task.done():
        _loop_cleanup_tasks[loop] = loop.create_task(_cleanup_loop(loop))


def get_shared_async_client(
    key: str,
    *,
    consumer: str,
    configured_origin: str,
    owner_exception: OwnerURLException | None = None,
    timeout: Any = None,
    force_ipv4: bool | None = None,
) -> SafeAsyncClient:
    """Reuse a managed client only within one loop, consumer, and exact origin."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return build_async_client(
            consumer=consumer,
            configured_origin=configured_origin,
            owner_exception=owner_exception,
            timeout=timeout,
            force_ipv4=force_ipv4,
        )
    origin = normalize_origin(configured_origin)
    effective_force_ipv4 = (
        _env_flag("OPENPROGRAM_FORCE_IPV4", False) if force_ipv4 is None else force_ipv4
    )
    socket_options = _keepalive_socket_options()
    transport_security = _configured_security(
        consumer,
        origin,
        owner_exception,
        local_address="0.0.0.0" if effective_force_ipv4 else None,
        socket_options=socket_options,
    )
    cache_identity = (
        key,
        consumer,
        origin,
        owner_exception,
        _timeout_identity(timeout),
        effective_force_ipv4,
        socket_options,
    )
    cache_key = (
        *cache_identity,
        transport_security,
        loop,
    )
    retired_clients: list[SafeAsyncClient] = []
    with _shared_lock:
        for stale_key in [
            cached_key
            for cached_key, cached_client in _shared.items()
            if cached_client.is_closed
        ]:
            _shared.pop(stale_key, None)
        _evict_dead_loops_locked()
        for stale_policy_key in [
            cached_key
            for cached_key in _shared
            if cached_key[-1] is loop
            and cached_key[:-2] == cache_identity
            and cached_key[-2] != transport_security
        ]:
            retired_clients.append(_shared.pop(stale_policy_key))
        client = _shared.get(cache_key)
        if client is not None and not client.is_closed:
            _shared.move_to_end(cache_key)
        else:
            loop_keys = [k for k in _shared if k[-1] is loop]
            loop_reserved = sum(count for k, count in _shared_reservations.items() if k[-1] is loop)
            total_reserved = sum(_shared_reservations.values())
            if len(loop_keys) + loop_reserved >= _MAX_SHARED_CLIENTS_PER_LOOP:
                if loop_keys:
                    retired_clients.append(_shared.pop(loop_keys[0]))
                else:
                    raise RuntimeError("shared provider client cache limit exceeded")
            elif len(_shared) + total_reserved >= _MAX_SHARED_CLIENTS_TOTAL:
                if loop_keys:
                    retired_clients.append(_shared.pop(loop_keys[0]))
                else:
                    raise RuntimeError("shared provider client cache limit exceeded")
            _shared_reservations[cache_key] = _shared_reservations.get(cache_key, 0) + 1
    for retired_client in retired_clients:
        run_in_background(_close_client(retired_client), what="closing a retired http client")
    if client is not None and not client.is_closed:
        return client
    try:
        client = build_async_client(
            consumer=consumer,
            configured_origin=origin,
            owner_exception=owner_exception,
            security=transport_security,
            timeout=timeout,
            force_ipv4=effective_force_ipv4,
        )
    except BaseException:
        with _shared_lock:
            rem = _shared_reservations.get(cache_key, 0) - 1
            if rem > 0:
                _shared_reservations[cache_key] = rem
            else:
                _shared_reservations.pop(cache_key, None)
        raise
    duplicate: SafeAsyncClient | None = None
    with _shared_lock:
        rem = _shared_reservations.get(cache_key, 0) - 1
        if rem > 0:
            _shared_reservations[cache_key] = rem
        else:
            _shared_reservations.pop(cache_key, None)
        existing = _shared.get(cache_key)
        if existing is not None and not existing.is_closed:
            _shared.move_to_end(cache_key)
            duplicate = client
            client = existing
        else:
            _shared[cache_key] = client
            _shared.move_to_end(cache_key)
            _ensure_loop_cleanup_locked(loop)
    if duplicate is not None:
        run_in_background(_close_client(duplicate), what="closing duplicate shared http client")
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
        existing = _shared_sync.get(cache_key)
        if existing is not None and not getattr(existing, "is_closed", False):
            _shared_sync.move_to_end(cache_key)
            return existing
        if cache_key in _shared_sync:
            _shared_sync.pop(cache_key, None)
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


async def aclose_shared_clients() -> None:
    loop = asyncio.get_running_loop()
    with _shared_lock:
        if any(cache_key[-1] is not loop for cache_key in _shared):
            raise RuntimeError(
                "shared provider clients must close on their owner loops"
            )
    await _close_loop_clients(loop)


def shutdown_loop_clients(loop: asyncio.AbstractEventLoop) -> None:
    """Close the shared clients bound to ``loop`` right before it closes.

    For a loop driven by hand (``new_event_loop`` + ``run_until_complete``
    + ``close``): ``loop.close()`` cancels nothing, so the cleanup task
    that would reap the clients never runs and their entries outlive the
    loop. Best-effort: a failure here is logged, not raised.
    """
    if loop.is_closed():
        return
    try:
        loop.run_until_complete(aclose_current_loop_clients())
    except Exception:
        _log.debug("shared provider client shutdown failed", exc_info=True)


async def aclose_current_loop_clients() -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    with _shared_lock:
        cleanup_task = _loop_cleanup_tasks.get(loop)
    if cleanup_task is not None and cleanup_task is not asyncio.current_task():
        cleanup_task.cancel()
        await asyncio.gather(cleanup_task, return_exceptions=True)
    await _close_loop_clients(loop)
    with _shared_lock:
        if _loop_cleanup_tasks.get(loop) is cleanup_task:
            _loop_cleanup_tasks.pop(loop, None)


__all__ = [
    "register_loop_closer",
    "aclose_current_loop_clients",
    "aclose_shared_clients",
    "shutdown_loop_clients",
    "build_async_client",
    "build_google_http_options",
    "get_shared_async_client",
]
