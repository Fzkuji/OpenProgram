"""A boto3 Bedrock client whose every request goes through OpenProgram's managed transport.

botocore signs a request and then emits ``before-send``; a handler that
returns an ``AWSResponse`` there is the reply, and botocore's own urllib3
send is skipped (the public hook moto and others use). The handler here
sends the signed request through a managed client (consumer
``provider.amazon_bedrock.sdk``, its origin the client's endpoint), so the
transport policy, the user's proxy and the try's network timing (dns,
connect, tls, send, wait, head) hold as on every other provider, and the
reply's body streams to botocore as urllib3's would, ConverseStream's event
stream included. magpie sends Bedrock on its own traced client the same way
(yetone/magpie ``internal/provider/bedrock_sigv4.go``, MIT License).

A Bedrock API key goes as a Bearer on an unsigned request; without one an
access key signs it (``shared/bedrock_auth.py``, magpie ``bedrock_sigv4.go``),
read locally: botocore's credential chain is never asked, since its
instance-metadata, SSO and STS calls would go out on botocore's own
connections.
"""
from __future__ import annotations

import base64
from collections import OrderedDict
import contextlib
from contextvars import ContextVar
import json
import os
import socket
import threading
import weakref
from typing import Any

from ...shared import bedrock_auth

CONSUMER = "provider.amazon_bedrock.sdk"
_MAX_CACHED_CLIENTS = 32
_CLIENT_CACHE: OrderedDict[tuple[Any, ...], Any] = OrderedDict()
_CLIENT_CACHE_LOCK = threading.Lock()


NoAccessKey = bedrock_auth.NoAccessKey
access_key = bedrock_auth.access_key
region = bedrock_auth.region


_PROXY_VARS = frozenset({"HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY"})


def _env_fingerprint() -> tuple[tuple[str, str], ...]:
    """The environment a client is built from: the proxies, and every ``AWS_*``
    variable, as botocore reads the endpoint (``AWS_ENDPOINT_URL_*``), the CA
    bundle and the FIPS and dual-stack choices once, when the client is made."""
    return tuple(sorted(
        (name, value) for name, value in os.environ.items()
        if name.startswith("AWS_") or name.upper() in _PROXY_VARS
    ))


def _config_fingerprint(config: Any) -> tuple[Any, ...] | None:
    """Return a hashable cache fingerprint for a ``botocore.config.Config``, or
    ``None`` when ``config`` carries unhashable custom hooks."""
    if config is None:
        return ()
    retries = getattr(config, "retries", None)
    if isinstance(retries, dict):
        retries_fp: Any = tuple(sorted(retries.items()))
    elif retries is None:
        retries_fp = None
    else:
        return None
    fp = (
        retries_fp,
        getattr(config, "connect_timeout", None),
        getattr(config, "read_timeout", None),
        getattr(config, "max_pool_connections", None),
        getattr(config, "user_agent_extra", None),
        getattr(config, "signature_version", None),
        getattr(config, "ignore_configured_endpoint_urls", None),
        getattr(config, "use_dualstack_endpoint", None),
        getattr(config, "use_fips_endpoint", None),
    )
    try:
        hash(fp)
    except TypeError:
        return None
    return fp


def clear_bedrock_client_cache() -> None:
    """Drop cached Bedrock clients (in-flight streams finish cleanly via weakref finalizer)."""
    with _CLIENT_CACHE_LOCK:
        _CLIENT_CACHE.clear()


def bedrock_client(service: str, *, region_name: str = "", config: Any = None, profile: str = "",
                   key: str = "") -> Any:
    """A cached boto3 client for ``service`` (``bedrock-runtime`` or ``bedrock``) in
    ``region_name`` (else :func:`region`) that sends through the managed
    transport: with a Bedrock API key ``key``, unsigned and with the key as a
    Bearer; else signed with :func:`access_key`."""
    import boto3.session
    from botocore import UNSIGNED
    from botocore.config import Config

    eff_region = region_name or region()
    keys = {} if key else access_key(profile)
    cfg_fp = _config_fingerprint(config)
    auth_fp = (
        ("bearer", key)
        if key
        else (
            "sigv4",
            keys.get("aws_access_key_id", ""),
            keys.get("aws_secret_access_key", ""),
            keys.get("aws_session_token", ""),
        )
    )
    cache_key = (
        (service, eff_region, profile or "", auth_fp, cfg_fp, _env_fingerprint())
        if cfg_fp is not None
        else None
    )

    with _CLIENT_CACHE_LOCK:
        if cache_key is not None:
            cached = _CLIENT_CACHE.get(cache_key)
            if cached is not None:
                _CLIENT_CACHE.move_to_end(cache_key)
                return cached

        # Pin SigV4 as well: botocore otherwise prefers AWS_BEARER_TOKEN_BEDROCK
        # even when the caller explicitly supplies the selected AWS access keys.
        signing = Config(signature_version=UNSIGNED if key else "v4")
        merged_cfg = config.merge(signing) if config is not None else signing
        if key:
            client = boto3.session.Session().client(
                service, region_name=eff_region,
                config=merged_cfg)
        else:
            client = boto3.session.Session(profile_name=profile or None).client(
                service, region_name=eff_region, config=merged_cfg, **keys)
        route(client, key)

        if cache_key is not None:
            _CLIENT_CACHE[cache_key] = client
            while len(_CLIENT_CACHE) > _MAX_CACHED_CLIENTS:
                _CLIENT_CACHE.popitem(last=False)
        return client


_SIGNATURE_HEADERS = frozenset({"authorization", "x-amz-date", "x-amz-security-token", "x-amz-content-sha256"})


class _Body:
    """The reply's body as botocore reads urllib3's: ``stream()``, ``read(amt)``,
    ``close()``; and :meth:`abort`, which ends a read in flight at once."""

    def __init__(self, response: Any, url: str) -> None:
        self._response = response
        self._url = url
        self._chunks = response.iter_raw()
        self._left = b""

    def _next(self) -> bytes:
        import httpx
        from botocore.exceptions import ReadTimeoutError, ResponseStreamingError

        try:
            return next(self._chunks)
        except httpx.TimeoutException as exc:
            raise ReadTimeoutError(endpoint_url=self._url, error=exc) from exc
        except httpx.TransportError as exc:
            raise ResponseStreamingError(error=exc) from exc

    def stream(self, amt: int | None = None, decode_content: Any = None):
        try:
            if self._left:
                chunk, self._left = self._left, b""
                yield chunk
            while True:
                try:
                    chunk = self._next()
                except StopIteration:
                    return
                if chunk:
                    yield chunk
        finally:
            self.close()

    def read(self, amt: int | None = None) -> bytes:
        while amt is None or len(self._left) < amt:
            try:
                self._left += self._next()
            except StopIteration:
                break
        if amt is None:
            out, self._left = self._left, b""
        else:
            out, self._left = self._left[:amt], self._left[amt:]
        return out

    def readable(self) -> bool:
        return True

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self._response.close()

    def abort(self) -> None:
        """Shut the connection, so a read blocked on it ends now.

        Not of a reply that has ended: its connection is another request's by then.
        """
        if self._response.is_closed:
            return
        stream = self._response.extensions.get("network_stream")
        sock = None
        with contextlib.suppress(Exception):
            sock = stream.get_extra_info("socket") if stream is not None else None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.shutdown(socket.SHUT_RDWR)


#: The messages of the call this thread is making, for :func:`_put_messages`.
_messages: ContextVar[list | None] = ContextVar("bedrock_prebuilt_messages", default=None)


def converse_stream(client: Any, request: dict[str, Any]) -> Any:
    """``client.converse_stream(**request)`` with its messages sent as they are.

    botocore validates and serializes its parameters one by one in pure
    Python, so its cost grows with the conversation. It is handed no messages
    and serializes the rest; the finished ones go into that body before it is
    signed (the rule of ``shared.request_body``).
    """
    if "messages" not in request:
        return client.converse_stream(**request)
    token = _messages.set(request["messages"])
    try:
        return client.converse_stream(**{**request, "messages": []})
    finally:
        _messages.reset(token)


def _put_messages(params: dict[str, Any], **_: Any) -> None:
    """Put the call's messages into the body botocore wrote (``before-call``).

    Encoded as botocore encodes it, images and documents in Base64.
    """
    messages = _messages.get()
    if messages is not None:
        body = {**json.loads(params["body"]), "messages": messages}
        params["body"] = json.dumps(body, default=lambda data: base64.b64encode(data).decode("ascii")).encode()


def route(client: Any, key: str = "") -> None:
    """Send each request ``client`` makes through a managed client of its own
    endpoint's origin (botocore ``before-send``); with a Bedrock API key
    ``key``, as a Bearer and with no signature, never both (magpie #176)."""
    import httpx
    from botocore.awsrequest import AWSResponse
    from botocore.exceptions import (
        ConnectTimeoutError,
        EndpointConnectionError,
        HTTPClientError,
        ReadTimeoutError,
    )

    from openprogram.host.security.safe_http import configured_safe_client
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

    from ...http_transport import timeouts as _timeouts

    origin = normalize_origin(client.meta.endpoint_url)
    managed = configured_safe_client(
        "provider.amazon_bedrock.sdk",
        origin,
        owner_exception=OwnerURLException(consumer=CONSUMER, origin=origin),
        timeout=_timeouts.build_httpx_timeout(),
        overall_timeout=_timeouts.STREAM_TOTAL_TIMEOUT_S,
    )
    weakref.finalize(client, managed.close)

    def send(request: Any, **_: Any) -> Any:
        body = request.body
        if hasattr(body, "read"):
            body = body.read()
        if isinstance(body, str):
            body = body.encode()
        headers = [(k, v) for k, v in request.headers.items()]
        if key:
            headers = [(k, v) for k, v in headers if k.lower() not in _SIGNATURE_HEADERS]
            headers.append(("Authorization", f"Bearer {key}"))
        if not any(k.lower() == "accept-encoding" for k, _ in headers):
            headers.append(("Accept-Encoding", "identity"))
        try:
            reply = managed.send(managed.build_request(request.method, request.url, headers=headers,
                                                       content=body or b""), stream=True)
        except httpx.ConnectTimeout as exc:
            raise ConnectTimeoutError(endpoint_url=request.url, error=exc) from exc
        except httpx.ReadTimeout as exc:
            raise ReadTimeoutError(endpoint_url=request.url, error=exc) from exc
        except httpx.ConnectError as exc:
            raise EndpointConnectionError(endpoint_url=request.url, error=exc) from exc
        except httpx.TransportError as exc:
            raise HTTPClientError(error=exc) from exc
        return AWSResponse(request.url, reply.status_code, dict(reply.headers), _Body(reply, request.url))

    client.meta.events.register("before-send", send, unique_id="openprogram-managed-send")
    client.meta.events.register("before-call.bedrock-runtime.ConverseStream", _put_messages,
                                unique_id="openprogram-prebuilt-messages")


__all__ = [
    "CONSUMER",
    "NoAccessKey",
    "access_key",
    "bedrock_client",
    "clear_bedrock_client_cache",
    "converse_stream",
    "region",
    "route",
]
